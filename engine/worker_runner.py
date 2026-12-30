"""
engine/worker_runner.py
───────────────────────
Standalone Compute-Plane Worker Entrypoint (P1-1 Control/Compute Split).

When deployed with `CHANAKYA_PROCESS_ROLE=control` on the FastAPI web server and
`CHANAKYA_PROCESS_ROLE=compute` via `python -m engine.worker_runner`:
  - Heavy scanner loops (`auto_alert_engine`), options chain polling (`oc_manager`),
    data backfills (`data_sync_scheduler`), durable alert delivery (`outbox_worker`),
    and OMS reconciliation (`recovery_worker`) execute in this worker process so the
    GIL never delays WebSocket heartbeats, HTTP requests, or user order confirms.
  - Cross-process UI alert/system fanout flows over SQLite WAL (`alert_events`) via
    an installed WAL bridge sink tailed by `web.background_tasks._background_wal_sse_relay`.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from typing import Any, Optional

logger = logging.getLogger("engine.worker_runner")


class ComputeWorkerRunner:
    """Lifecycle coordinator for Chanakya's standalone compute-plane worker."""

    def __init__(
        self,
        *,
        poll_interval_seconds: float = 45.0,
        outbox_interval_seconds: float = 2.0,
        recovery_interval_seconds: float = 30.0,
    ) -> None:
        self.poll_interval_seconds = max(5.0, float(poll_interval_seconds))
        self.outbox_interval_seconds = max(0.5, float(outbox_interval_seconds))
        self.recovery_interval_seconds = max(5.0, float(recovery_interval_seconds))
        self._started = False
        self._stop_event = threading.Event()

    @staticmethod
    def _wal_ipc_sink(channel: str, data: dict[str, Any]) -> None:
        from engine.sqlite_store import alert_sqlite_store

        alert_payload = data.get("alert") if isinstance(data.get("alert"), dict) else data
        alert_id = str(
            (alert_payload or {}).get("alert_id") or data.get("alert_id") or f"bus-{channel}"
        )
        episode_id = str((alert_payload or {}).get("episode_id") or data.get("episode_id") or "")
        decision_version = int(
            (alert_payload or {}).get("decision_version") or data.get("decision_version") or 1
        )
        alert_sqlite_store.record_alert_event(
            alert_id=alert_id,
            episode_id=episode_id,
            decision_version=decision_version,
            event_type=f"BUS:{channel}",
            payload=dict(data),
        )

    def _install_wal_bridge(self) -> None:
        try:
            from web.sse import event_bus

            event_bus.set_wal_bridge_sink(self._wal_ipc_sink)
        except Exception as e_bridge:
            logger.debug(f"[worker_runner] WAL bridge sink attach skipped: {e_bridge}")

    @staticmethod
    def _uninstall_wal_bridge() -> None:
        try:
            from web.sse import event_bus

            event_bus.set_wal_bridge_sink(None)
        except Exception as e_bridge:
            logger.debug(f"[worker_runner] WAL bridge sink detach skipped: {e_bridge}")

    @staticmethod
    def _load_worker_env() -> None:
        """Load repo/user .env and keychain credentials before worker services initialize."""
        if (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or "PYTEST_CURRENT_TEST" in os.environ
        ):
            return
        try:
            from config.credentials import load_all as _load_credentials

            _load_credentials()
        except Exception as exc_env:
            logger.debug(f"[worker_runner] Credential/env load skipped: {exc_env}")

    def start(self) -> dict[str, bool]:
        """Start all compute-plane services and attach WAL SSE IPC sink."""
        self._load_worker_env()
        from config.paths import app_data_path, assert_single_data_root
        from config.runtime_profile import get_process_role
        from engine.file_lock import file_lock

        role = get_process_role()
        logger.info("[worker_runner] Starting compute worker (CHANAKYA_PROCESS_ROLE=%s)", role)

        # Single-leader persistent lock prevents dual compute workers (5-WS cap / duplicate scans)
        self._leader_lock_ctx = file_lock(app_data_path("compute_worker.lock"), timeout_s=0.5)
        try:
            self._leader_lock_ctx.__enter__()
        except Exception as exc_lock:
            self._leader_lock_ctx = None
            logger.critical(
                "[worker_runner] Refusing to start duplicate ComputeWorkerRunner (leader lock held): %s",
                exc_lock,
            )
            raise RuntimeError(
                f"ComputeWorkerRunner leader lock already held: {exc_lock}"
            ) from exc_lock

        report = assert_single_data_root(raise_on_shadow=False)
        if not report.get("ok", True):
            logger.critical(
                "[worker_runner] Shadow DBs detected outside canonical root %s: %s",
                report.get("canonical_root"),
                [s.get("path") for s in report.get("shadows", [])],
            )

        status: dict[str, bool] = {}
        self._install_wal_bridge()

        try:
            from web.services.broker_restore_service import (
                _auto_restore_brokers_sync,
                _restore_flattrade_sync,
                _restore_primary_brokers_sync,
            )

            _restore_primary_brokers_sync()
            try:
                from brokers.session import get_registered_brokers

                _fyers_cur = get_registered_brokers().get("fyers")
                if not (_fyers_cur and _fyers_cur.is_authenticated(headless_retry=False)):
                    # Compute worker is the single headless TOTP auth owner in split mode.
                    _auto_restore_brokers_sync()
            except Exception as e_fyers_auto:
                logger.warning(
                    "[worker_runner] Primary Fyers auto-restore deferred: %s", e_fyers_auto
                )
            status["broker_restore"] = True
            try:
                status["flattrade_restore"] = bool(_restore_flattrade_sync())
            except Exception as e_ft:
                logger.debug(f"[worker_runner] Flattrade standby restore skipped: {e_ft}")
                status["flattrade_restore"] = False
        except Exception as e_brk:
            logger.debug(f"[worker_runner] Broker restore skipped: {e_brk}")
            status["broker_restore"] = False

        try:
            from market.event_bus import get_market_event_bus

            get_market_event_bus().start()
            status["market_event_bus"] = True
        except Exception as e_mbus:
            logger.warning(f"[worker_runner] MarketEventBus start failed: {e_mbus}")
            status["market_event_bus"] = False

        try:
            from market.oc_manager import get_oc_manager

            get_oc_manager().start()
            status["oc_manager"] = True
        except Exception as e_oc:
            logger.warning(f"[worker_runner] OptionsChainManager start failed: {e_oc}")
            status["oc_manager"] = False

        try:
            from engine.data_sync_scheduler import data_sync_scheduler

            data_sync_scheduler.start()
            status["data_sync_scheduler"] = True
        except Exception as e_sync:
            logger.warning(f"[worker_runner] DataSyncScheduler start failed: {e_sync}")
            status["data_sync_scheduler"] = False

        try:
            from engine.indicator_snapshot import bootstrap_all_index_symbols

            bootstrap_all_index_symbols()
            status["indicator_bootstrap"] = True
        except Exception as e_bs:
            logger.warning(f"[worker_runner] Indicator bootstrap note: {e_bs}")
            status["indicator_bootstrap"] = False

        try:
            from engine.auto_alert_engine import auto_alert_engine

            auto_alert_engine.start_polling(interval_seconds=self.poll_interval_seconds)
            status["auto_alert_engine"] = True
        except Exception as e_ae:
            logger.warning(f"[worker_runner] AutoAlertEngine start failed: {e_ae}")
            status["auto_alert_engine"] = False

        try:
            from engine.outbox_worker import get_outbox_worker

            get_outbox_worker().start(poll_interval=self.outbox_interval_seconds)
            status["outbox_worker"] = True
        except Exception as e_ob:
            logger.warning(f"[worker_runner] OutboxWorker start failed: {e_ob}")
            status["outbox_worker"] = False

        try:
            from engine.recovery_worker import start_recovery_worker

            start_recovery_worker(interval_seconds=self.recovery_interval_seconds)
            status["recovery_worker"] = True
        except Exception as e_rec:
            logger.warning(f"[worker_runner] RecoveryWorker start failed: {e_rec}")
            status["recovery_worker"] = False

        try:
            from engine.compute_telemetry import (
                drain_and_execute_compute_commands,
                publish_compute_telemetry_snapshot,
            )

            publish_compute_telemetry_snapshot(force_disk=True)

            try:
                from engine.compute_telemetry import get_latest_published_telemetry
                from engine.telemetry_ipc import TelemetryIPCServer

                self._ipc_server = TelemetryIPCServer(get_latest_published_telemetry)
                status["telemetry_ipc"] = bool(self._ipc_server.start())
            except Exception as e_ipc:
                self._ipc_server = None
                logger.debug("[worker_runner] Telemetry IPC server skipped: %s", e_ipc)
                status["telemetry_ipc"] = False

            import time as _t_init

            last_wal_ckpt_date: Optional[str] = None
            last_maint_ts: float = _t_init.monotonic()
            last_mem_trim_ts: float = _t_init.monotonic()

            def _maybe_periodic_maintenance() -> None:
                nonlocal last_maint_ts, last_mem_trim_ts
                import time as _t_m

                now_m = _t_m.monotonic()
                if now_m - last_mem_trim_ts >= 300.0:
                    last_mem_trim_ts = now_m
                    try:
                        from engine.memory_guard import trim_memory_if_needed

                        trim_memory_if_needed()
                    except Exception as exc_tm:
                        logger.debug("[worker_runner] Memory trim skipped: %s", exc_tm)
                if now_m - last_maint_ts >= 3600.0:
                    last_maint_ts = now_m
                    try:
                        from engine.maintenance import run_maintenance_purge

                        run_maintenance_purge()
                    except Exception as exc_mp:
                        logger.warning(
                            "[worker_runner] Scheduled maintenance purge error: %s", exc_mp
                        )

            def _maybe_eod_wal_checkpoint() -> None:
                nonlocal last_wal_ckpt_date
                from datetime import datetime, time as dt_time
                from config.constants import IST

                now_ist = datetime.now(IST)
                today_str = now_ist.strftime("%Y-%m-%d")
                if last_wal_ckpt_date == today_str or now_ist.time() < dt_time(15, 50):
                    return
                last_wal_ckpt_date = today_str
                try:
                    from config.paths import app_data_path
                    from engine.db_pool import managed_sqlite_connection

                    for db_name in (
                        "instrument_master.db",
                        "learning_memory.db",
                        "chanakya_ledger.db",
                        "market_data.db",
                        "analysis_cache.db",
                        "analysis_search.db",
                        "iv_history.db",
                        "audit.db",
                        "users.db",
                        "orders.db",
                        "oms.db",
                        "alerts.db",
                        "platform.db",
                    ):
                        db_p = app_data_path(db_name)
                        if not db_p.exists():
                            continue
                        with managed_sqlite_connection(db_p, timeout_sec=5.0) as conn:
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    logger.info(
                        "[worker_runner] Completed daily EOD SQLite WAL TRUNCATE checkpoint (%s)",
                        today_str,
                    )
                except Exception as exc_wal:
                    logger.warning("[worker_runner] EOD WAL checkpoint skipped: %s", exc_wal)

            def _telemetry_loop() -> None:
                while not self._stop_event.wait(timeout=2.0):
                    try:
                        publish_compute_telemetry_snapshot()
                    except Exception as exc_pub:
                        logger.warning(
                            "[worker_runner] Telemetry publish iteration error: %s",
                            exc_pub,
                        )
                    try:
                        drain_and_execute_compute_commands()
                    except Exception as exc_cmd:
                        logger.warning(
                            "[worker_runner] Compute command drain error: %s",
                            exc_cmd,
                        )

            def _maybe_recover_primary_broker() -> None:
                """Keep compute worker primary Fyers session & WS/TBT synchronized (single auth owner)."""
                try:
                    from brokers.session import get_registered_brokers
                    from web.services.auth_oauth_service import _has_fyers
                    from web.services.broker_restore_service import (
                        _auto_restore_brokers_sync,
                        _restore_primary_brokers_sync,
                    )

                    if not _has_fyers():
                        return
                    fyers_brk = get_registered_brokers().get("fyers")
                    if fyers_brk and fyers_brk.is_authenticated(headless_retry=False):
                        return
                    _restore_primary_brokers_sync()
                    fyers_brk = get_registered_brokers().get("fyers")
                    if fyers_brk and fyers_brk.is_authenticated(headless_retry=False):
                        return
                    from brokers.fyers import _get_auth_backoff_remaining

                    if _get_auth_backoff_remaining() == 0:
                        logger.info(
                            "[worker_runner] Fyers unauthenticated with backoff cleared; attempting locked recovery..."
                        )
                        _auto_restore_brokers_sync()
                except Exception as exc_br:
                    logger.debug("[worker_runner] Primary broker recovery note: %s", exc_br)

            def _maintenance_loop() -> None:
                while not self._stop_event.wait(timeout=60.0):
                    try:
                        _maybe_recover_primary_broker()
                        _maybe_periodic_maintenance()
                        _maybe_eod_wal_checkpoint()
                    except Exception as exc_maint:
                        logger.warning(
                            "[worker_runner] Maintenance loop iteration error: %s",
                            exc_maint,
                        )

            t_tel = threading.Thread(
                target=_telemetry_loop,
                daemon=True,
                name="Compute-TelemetryPublisher",
            )
            t_tel.start()
            t_maint = threading.Thread(
                target=_maintenance_loop,
                daemon=True,
                name="Compute-Maintenance",
            )
            t_maint.start()
            status["telemetry_publisher"] = True
        except Exception as e_tel:
            logger.debug(f"[worker_runner] Telemetry publisher note: {e_tel}")
            status["telemetry_publisher"] = False

        self._started = True
        return status

    def stop(self, *, close_pools: bool = False) -> None:
        """Stop compute-plane workers cleanly in reverse dependency order."""
        self._stop_event.set()
        try:
            from engine.compute_telemetry import publish_compute_telemetry_snapshot

            publish_compute_telemetry_snapshot(force_disk=True)
        except Exception as e_tel_stop:
            logger.debug(f"[worker_runner] Final telemetry flush note: {e_tel_stop}")
        if getattr(self, "_ipc_server", None) is not None:
            try:
                self._ipc_server.stop()
            except Exception as e_ipc_stop:
                logger.debug(f"[worker_runner] IPC server stop note: {e_ipc_stop}")
            self._ipc_server = None

        def _stop_recovery_worker() -> None:
            from engine.recovery_worker import stop_recovery_worker

            stop_recovery_worker()

        def _stop_outbox_worker() -> None:
            from engine.outbox_worker import get_outbox_worker

            get_outbox_worker().stop()

        def _stop_auto_alert_engine() -> None:
            from engine.auto_alert_engine import auto_alert_engine

            auto_alert_engine.stop_polling()

        def _stop_data_sync_scheduler() -> None:
            from engine.data_sync_scheduler import data_sync_scheduler

            data_sync_scheduler.stop()

        def _stop_oc_manager() -> None:
            from market.oc_manager import get_oc_manager

            get_oc_manager().stop()

        def _stop_market_event_bus() -> None:
            from market.event_bus import get_market_event_bus

            get_market_event_bus().stop()

        def _flush_fyers_rate_gate() -> None:
            from market.fyers_rate_gate import get_fyers_rate_gate

            get_fyers_rate_gate().flush_quota()

        steps: list[tuple[str, Any]] = [
            ("recovery_worker", _stop_recovery_worker),
            ("outbox_worker", _stop_outbox_worker),
            ("auto_alert_engine", _stop_auto_alert_engine),
            ("data_sync_scheduler", _stop_data_sync_scheduler),
            ("oc_manager", _stop_oc_manager),
            ("market_event_bus", _stop_market_event_bus),
            ("wal_bridge", self._uninstall_wal_bridge),
            ("fyers_rate_gate", _flush_fyers_rate_gate),
        ]
        if close_pools:

            def _shutdown_executors() -> None:
                from engine.shared_executors import shutdown_shared_executors

                shutdown_shared_executors(wait=False)

            def _close_orders() -> None:
                from engine.order_lifecycle import close_orders_db

                close_orders_db()

            def _close_pools() -> None:
                from engine.db_pool import close_all_sqlite_pools

                close_all_sqlite_pools()

            steps.extend(
                [
                    ("shared_executors", _shutdown_executors),
                    ("orders_db", _close_orders),
                    ("sqlite_pools", _close_pools),
                ]
            )

        for label, fn in steps:
            try:
                fn()
            except Exception as exc:
                logger.debug(f"[worker_runner] Stop {label} note: {exc}")

        if getattr(self, "_leader_lock_ctx", None) is not None:
            try:
                self._leader_lock_ctx.__exit__(None, None, None)
            except Exception as exc_ul:
                logger.debug(f"[worker_runner] Leader lock release note: {exc_ul}")
            self._leader_lock_ctx = None
        self._started = False
        logger.info("[worker_runner] Compute worker stopped cleanly")

    def request_stop(self) -> None:
        self._stop_event.set()

    def run_forever(
        self,
        *,
        stop_event: Optional[threading.Event] = None,
        max_seconds: Optional[float] = None,
        close_pools: bool = False,
    ) -> dict[str, bool]:
        """Run compute services until signaled or max_seconds elapses."""
        wait_ev = stop_event or self._stop_event
        status = self.start()
        try:
            wait_ev.wait(timeout=max_seconds)
        finally:
            self.stop(close_pools=close_pools)
        return status


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ChanakyaTrade standalone compute worker")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Initialize compute services cleanly and exit immediately (smoke probe).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=45.0,
        help="AutoAlertEngine polling cadence in seconds (default: 45.0).",
    )
    args = parser.parse_args(argv)

    os.environ.setdefault("CHANAKYA_PROCESS_ROLE", "compute")
    from config.encoding import fix_windows_console

    fix_windows_console()
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
            stream=sys.stdout,
        )

    runner = ComputeWorkerRunner(poll_interval_seconds=args.poll_interval)
    if args.once:
        runner.run_forever(max_seconds=0.05, close_pools=False)
        return 0

    def _on_signal(_signum: int, _frame: Any) -> None:
        runner.request_stop()

    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                signal.signal(sig, _on_signal)

    runner.run_forever(close_pools=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
