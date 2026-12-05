"""
scripts/local_supervisor.py
───────────────────────────
Phase A Local Windows 11 Watchdog & Crash-Recovery Supervisor for ChanakyaTrade.

Capabilities:
  1. Market-Hours Windows Wake-Lock (`08:45–15:50 IST`):
     Calls `kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`
     on Windows so idle sleep never drops active WebSocket feeds or trailing SLs.
  2. AC Power / Battery Sentinel:
     Monitors `psutil.sensors_battery()`. When unplugged (`power_plugged is False`)
     AND battery `< 25%`, pauses new entries via `set_new_entries_paused(True, ...)`
     (preserving closing exits & stop-losses) and emits critical Telegram/UI alerts.
  3. Crash-Recovery FastAPI Process Watchdog:
     Supervises FastAPI (`uvicorn web.api:app --port 8765`), automatically runs
     `recover_stale_inflight_orders()` + `sync_execution_orders()` after an
     unexpected crash, and restarts with bounded exponential backoff.

Usage:
    .venv\\Scripts\\python.exe -m scripts.local_supervisor [--headless] [--port 8765] [--once]
"""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, time as dtime
import logging
import os
import subprocess
import sys
import time
from typing import Any, Callable, Optional

from config.constants import IST_ZONE
from config.runtime_profile import RuntimeProfile, is_new_entries_paused, set_new_entries_paused

logger = logging.getLogger("scripts.local_supervisor")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

MARKET_WAKE_START_IST = dtime(8, 45)
MARKET_WAKE_END_IST = dtime(15, 50)
BATTERY_LOW_THRESHOLD_PCT = 25.0
WATCHDOG_ACTOR = "LOCAL_POWER_WATCHDOG"


def is_market_wake_window(ref_dt: Optional[datetime] = None) -> bool:
    """Return True during active IST weekday market-operations window (08:45–15:50 IST)."""
    now_ist = (ref_dt or datetime.now(IST_ZONE)).astimezone(IST_ZONE)
    if now_ist.weekday() >= 5:
        return False
    return MARKET_WAKE_START_IST <= now_ist.time() <= MARKET_WAKE_END_IST


def apply_windows_wake_lock(
    enable: bool,
    *,
    execution_state_fn: Optional[Callable[[int], Any]] = None,
    platform_name: Optional[str] = None,
) -> bool:
    """Engage or clear Windows ES_SYSTEM_REQUIRED wake-lock safely."""
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "win32" and execution_state_fn is None:
        return False
    flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if enable else ES_CONTINUOUS
    try:
        fn = execution_state_fn
        if fn is None:
            fn = ctypes.windll.kernel32.SetThreadExecutionState  # type: ignore[attr-defined]
        res = fn(flags)
        return res != 0
    except Exception as exc:
        logger.debug("[local_supervisor] Windows wake-lock call skipped: %s", exc)
        return False


def _dispatch_critical_power_alert(message: str) -> None:
    """Emit critical power warning to UI SSE bus and Telegram best-effort without raising."""
    try:
        from web.sse import event_bus

        event_bus.publish_sync(
            "system",
            {"severity": "CRITICAL", "source": WATCHDOG_ACTOR, "message": message},
        )
    except Exception as exc:
        logger.debug("[local_supervisor] UI SSE alert skipped: %s", exc)

    try:
        from engine.order_lifecycle import record_risk_breach

        record_risk_breach(
            session_date=datetime.now(IST_ZONE).date().isoformat(),
            tier="POWER_WATCHDOG",
            rule_code="LAPTOP_LOW_BATTERY_AC_LOST",
            scope_level="SYSTEM",
            scope_key="HOST",
            action_taken="PAUSE_NEW_ENTRIES",
            reason=message,
            severity="CRITICAL",
        )
    except Exception as exc:
        logger.debug("[local_supervisor] Risk breach DB log skipped: %s", exc)

    try:
        from bot.telegram_bot import send_push

        send_push(f"🚨 CRITICAL HOST POWER ALERT\n{message}")
    except Exception as exc:
        logger.debug("[local_supervisor] Telegram push skipped: %s", exc)


def _read_windows_battery_status() -> Optional[Any]:
    """Read AC/battery telemetry on Windows via GetSystemPowerStatus when psutil is absent."""
    if sys.platform != "win32":
        return None
    from types import SimpleNamespace

    class _SystemPowerStatus(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_byte),
            ("BatteryFlag", ctypes.c_byte),
            ("BatteryLifePercent", ctypes.c_byte),
            ("SystemStatusFlag", ctypes.c_byte),
            ("BatteryLifeTime", ctypes.c_ulong),
            ("BatteryFullLifeTime", ctypes.c_ulong),
        ]

    sps = _SystemPowerStatus()
    ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps))  # type: ignore[attr-defined]
    if not ok:
        return None
    # BatteryFlag 128 = no system battery; BatteryLifePercent 255 = unknown
    if int(sps.BatteryFlag) & 128 or int(sps.BatteryLifePercent) == 255:
        return None
    plugged = True if sps.ACLineStatus == 1 else (False if sps.ACLineStatus == 0 else None)
    return SimpleNamespace(power_plugged=plugged, percent=float(sps.BatteryLifePercent))


def evaluate_battery_power_guard(
    *,
    battery_reader: Optional[Callable[[], Any]] = None,
    threshold_pct: float = BATTERY_LOW_THRESHOLD_PCT,
    alert_fn: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Check laptop AC power & battery percentage; pause new entries if unplugged and < 25%.

    Protective exits & stop-losses remain permitted cleanly by `pretrade.py`.
    Clears its own entry pause once AC power returns.
    """
    try:
        if battery_reader is not None:
            bat = battery_reader()
        else:
            try:
                import psutil

                bat = psutil.sensors_battery()
            except ImportError:
                bat = _read_windows_battery_status()
    except Exception as exc:
        logger.debug("[local_supervisor] Battery sensor unavailable: %s", exc)
        return {"status": "UNAVAILABLE", "entry_paused": False, "error": str(exc)}

    if bat is None:
        return {"status": "DESKTOP_OR_UNAVAILABLE", "entry_paused": False}

    plugged = getattr(bat, "power_plugged", True)
    pct = float(getattr(bat, "percent", 100.0) or 0.0)
    low_battery = (plugged is False) and (pct < float(threshold_pct))

    already_paused, _, actor = is_new_entries_paused()
    if low_battery:
        msg = (
            f"AC power lost & battery {pct:.1f}% < {threshold_pct:.0f}%; "
            "new entries PAUSED (protective exits remain active)."
        )
        if not (already_paused and actor == WATCHDOG_ACTOR):
            set_new_entries_paused(True, reason=msg, actor=WATCHDOG_ACTOR)
            logger.critical("[local_supervisor] %s", msg)
            notifier = alert_fn or _dispatch_critical_power_alert
            notifier(msg)
        return {
            "status": "LOW_BATTERY_PAUSED",
            "power_plugged": False,
            "battery_pct": round(pct, 1),
            "entry_paused": True,
            "reason": msg,
        }

    if (plugged is True) and already_paused and actor == WATCHDOG_ACTOR:
        set_new_entries_paused(
            False,
            reason=f"AC power restored (battery {pct:.1f}%); watchdog pause cleared.",
            actor=WATCHDOG_ACTOR,
        )
    return {
        "status": "OK",
        "power_plugged": plugged,
        "battery_pct": round(pct, 1),
        "entry_paused": False,
    }


def compute_restart_backoff(
    crash_count: int, *, base_seconds: float = 2.0, max_seconds: float = 60.0
) -> float:
    """Compute bounded exponential restart delay after unexpected FastAPI crashes."""
    n = max(1, int(crash_count))
    return min(float(max_seconds), float(base_seconds) * (2.0 ** (n - 1)))


def run_post_crash_recovery() -> dict[str, Any]:
    """Run immediate OMS stale-order & broker-state reconciliation after crash recovery."""
    from engine.order_lifecycle import recover_stale_inflight_orders, sync_execution_orders

    try:
        sync_res = sync_execution_orders()
    except Exception as exc_sync:
        logger.warning(
            "[local_supervisor] Broker sync skipped during recovery (non-live or unauthenticated): %s",
            exc_sync,
        )
        sync_res = {"status": "SKIPPED", "reason": str(exc_sync), "ledger_orders_updated": 0}
    rec_res = recover_stale_inflight_orders()
    logger.warning(
        "[local_supervisor] Post-crash recovery complete: sync_updated=%s, remaining_frozen=%s",
        sync_res.get("ledger_orders_updated", 0),
        len(rec_res.get("remaining_unknown_freeze", [])),
    )
    return {"sync": sync_res, "recovery": rec_res}


class SupervisorWatchdog:
    """Stateful cross-platform supervisor coordinating wake-locks, battery guard & FastAPI restarts."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        headless: Optional[bool] = None,
        poll_interval_sec: float = 15.0,
        profile: Optional[RuntimeProfile] = None,
    ) -> None:
        self.profile = profile or RuntimeProfile.detect(mode="LIVE")
        self.host = host
        self.port = int(port)
        self.headless = self.profile.default_headless_ui if headless is None else bool(headless)
        self.poll_interval_sec = max(1.0, float(poll_interval_sec))
        self.crash_count = 0
        self._wake_active = False

    def build_server_command(self) -> list[str]:
        return [
            sys.executable,
            "-m",
            "uvicorn",
            "web.api:app",
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--log-level",
            "info",
        ]

    def build_server_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.headless:
            env["HEADLESS_DESK_MODE"] = "1"
        return env

    def tick_maintenance(
        self,
        *,
        ref_dt: Optional[datetime] = None,
        battery_reader: Optional[Callable[[], Any]] = None,
        wake_fn: Optional[Callable[[int], Any]] = None,
        alert_fn: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        """Run one deterministic wake-lock + battery watchdog cycle gated by RuntimeProfile."""
        should_wake = is_market_wake_window(ref_dt)
        if self.profile.enable_windows_wakelock:
            wake_ok = apply_windows_wake_lock(should_wake, execution_state_fn=wake_fn)
            self._wake_active = should_wake and wake_ok
        else:
            self._wake_active = False

        if self.profile.enable_battery_watchdog:
            power_state = evaluate_battery_power_guard(
                battery_reader=battery_reader,
                alert_fn=alert_fn,
            )
        else:
            power_state = {"status": "DISABLED_NO_BATTERY", "entry_paused": False}
        return {
            "wake_window": should_wake,
            "wake_lock_active": self._wake_active,
            "wake_lock_enabled": self.profile.enable_windows_wakelock,
            "battery_watchdog_enabled": self.profile.enable_battery_watchdog,
            "power": power_state,
        }

    def run_forever(self, *, max_restarts: Optional[int] = None) -> int:
        """Spawn and supervise FastAPI process until interrupted or max_restarts reached."""
        proc: Optional[subprocess.Popen[Any]] = None
        try:
            while True:
                self.tick_maintenance()
                if proc is None:
                    proc = subprocess.Popen(
                        self.build_server_command(),
                        env=self.build_server_env(),
                    )
                    logger.info(
                        "[local_supervisor] Started FastAPI pid=%s headless=%s port=%s",
                        proc.pid,
                        self.headless,
                        self.port,
                    )

                ret = proc.poll()
                if ret is not None:
                    self.crash_count += 1
                    logger.error(
                        "[local_supervisor] FastAPI exited unexpectedly code=%s (crash #%d)",
                        ret,
                        self.crash_count,
                    )
                    proc = None
                    try:
                        run_post_crash_recovery()
                    except Exception as exc_rec:
                        logger.error("[local_supervisor] Crash recovery failed: %s", exc_rec)
                    if max_restarts is not None and self.crash_count >= max_restarts:
                        return ret
                    delay = compute_restart_backoff(self.crash_count)
                    time.sleep(delay)
                    continue

                time.sleep(self.poll_interval_sec)
        except KeyboardInterrupt:
            logger.info("[local_supervisor] Shutdown requested.")
            return 0
        finally:
            if self.profile.enable_windows_wakelock:
                apply_windows_wake_lock(False)
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ChanakyaTrade Local Laptop Supervisor")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--headless", action="store_true", help="Enable HEADLESS_DESK_MODE=1")
    parser.add_argument("--once", action="store_true", help="Run one maintenance tick and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    sup = SupervisorWatchdog(
        host=args.host,
        port=args.port,
        headless=True if args.headless else None,
    )
    if args.once:
        res = sup.tick_maintenance()
        print(res)
        return 0
    return sup.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
