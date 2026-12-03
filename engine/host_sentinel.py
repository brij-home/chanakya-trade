"""
engine/host_sentinel.py
───────────────────────
Host Machine Resource Sentinel & Hardware Governor for ChanakyaTrade.

Optimized specifically for Windows 10/11 on Intel 12th+ Gen Hybrid Architectures
(Performance Cores + Efficient Cores) and High-RAM (16GB-32GB) laptops.

Responsibilities:
  1. Windows Modern Standby / Sleep Prevention (Anti-Sleep API):
     Prevents Windows from suspending WebSocket ingestion, order monitoring,
     and background timers during active Indian Market Hours (09:00 - 15:35 IST).
  2. Thread & Process Priority Governor:
     Elevates live trading execution and WebSocket processing priority
     (ABOVE_NORMAL_PRIORITY_CLASS) to prevent audio/video or browser apps
     from starving the trading engine of CPU cycles.
  3. CPU Core Affinity Routing:
     Pins latency-critical threads (order execution, tick dispatch) to Intel P-Cores,
     while routing background scanners and postmortems to E-Cores.
  4. Non-Windows / Degraded OS Fallback:
     Safely degrades to standard threading without throwing exceptions if running
     on Linux/macOS or if platform-specific API privileges are unavailable.
"""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import threading
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger("engine.host_sentinel")
IST = ZoneInfo("Asia/Kolkata")

# Windows Kernel32 Execution State Flags
# Reference: https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-setthreadexecutionstate
ES_CONTINUOUS: int = 0x80000000
ES_SYSTEM_REQUIRED: int = 0x00000001
ES_DISPLAY_REQUIRED: int = 0x00000002
ES_AWAYMODE_REQUIRED: int = 0x00000040  # Legacy S3 only; avoided on Modern Standby (S0ix)

# Windows Power Request API Constants (Effective across threads & Modern Standby S0ix)
POWER_REQUEST_CONTEXT_VERSION: int = 0
POWER_REQUEST_CONTEXT_SIMPLE_STRING: int = 0x00000001
POWER_REQUEST_DISPLAY_REQUIRED: int = 0
POWER_REQUEST_SYSTEM_REQUIRED: int = 1
POWER_REQUEST_EXECUTION_REQUIRED: int = 3
_INVALID_HANDLE_VALUES = (0, -1, 0xFFFFFFFFFFFFFFFF)


class _POWER_REQUEST_CONTEXT(ctypes.Structure):
    _fields_ = [
        ("Version", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
        ("SimpleReasonString", ctypes.c_wchar_p),
    ]


# Windows Process Priority Constants
ABOVE_NORMAL_PRIORITY_CLASS: int = 0x00008000
NORMAL_PRIORITY_CLASS: int = 0x00000020


@dataclass
class HostSystemCapabilities:
    os_name: str
    is_windows: bool
    logical_cores: int
    physical_cores: int
    has_hybrid_cores: bool
    sleep_prevention_active: bool = False
    priority_elevated: bool = False


class HostSentinel:
    """
    Singleton Host Machine Resource & Power Sentinel.
    Safely controls execution state, CPU affinity, and power states.
    """

    _instance: Optional[HostSentinel] = None
    _lock = threading.Lock()

    def __new__(cls) -> HostSentinel:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self) -> None:
        if getattr(self, "_initialized", False):
            return

        self.os_name = platform.system()
        self.is_windows = self.os_name == "Windows"
        self.logical_cores = os.cpu_count() or 4
        self.physical_cores = max(1, self.logical_cores // 2)
        # Intel 12th Gen+ typically has >= 8 logical cores with asymmetric P/E allocation
        self.has_hybrid_cores = self.logical_cores >= 8
        self._sleep_prevention_active = False
        self._priority_elevated = False
        self._power_request_handle: Any = None
        self._power_request_types: list[int] = []
        self._state_lock = threading.Lock()
        self._initialized = True

    def get_capabilities(self) -> HostSystemCapabilities:
        """Return the current capabilities and host status."""
        return HostSystemCapabilities(
            os_name=self.os_name,
            is_windows=self.is_windows,
            logical_cores=self.logical_cores,
            physical_cores=self.physical_cores,
            has_hybrid_cores=self.has_hybrid_cores,
            sleep_prevention_active=self._sleep_prevention_active,
            priority_elevated=self._priority_elevated,
        )

    def _acquire_power_request(self, kernel32: Any, keep_display_on: bool = False) -> bool:
        """
        Acquire a process-wide Windows Power Request (System + Execution Required)
        so Modern Standby (S0ix) does not suspend background threads or WebSockets.
        """
        if getattr(self, "_power_request_handle", None) is not None:
            return True
        if not hasattr(kernel32, "PowerCreateRequest") or not hasattr(kernel32, "PowerSetRequest"):
            return False

        try:
            create_fn = kernel32.PowerCreateRequest
            set_fn = kernel32.PowerSetRequest
            # Ensure 64-bit HANDLE safety when binding to real ctypes _FuncPtr
            if type(create_fn).__name__ == "_FuncPtr":
                create_fn.argtypes = [ctypes.POINTER(_POWER_REQUEST_CONTEXT)]
                create_fn.restype = ctypes.c_void_p
            if type(set_fn).__name__ == "_FuncPtr":
                set_fn.argtypes = [ctypes.c_void_p, ctypes.c_int]
                set_fn.restype = ctypes.c_int

            ctx = _POWER_REQUEST_CONTEXT(
                Version=POWER_REQUEST_CONTEXT_VERSION,
                Flags=POWER_REQUEST_CONTEXT_SIMPLE_STRING,
                SimpleReasonString="ChanakyaTrade active market session",
            )
            handle = create_fn(ctypes.byref(ctx))
            if handle is None or (isinstance(handle, int) and handle in _INVALID_HANDLE_VALUES):
                return False

            req_types = [POWER_REQUEST_SYSTEM_REQUIRED, POWER_REQUEST_EXECUTION_REQUIRED]
            if keep_display_on:
                req_types.append(POWER_REQUEST_DISPLAY_REQUIRED)

            acquired: list[int] = []
            for req_type in req_types:
                if set_fn(handle, req_type):
                    acquired.append(req_type)

            if not acquired:
                try:
                    if hasattr(kernel32, "CloseHandle"):
                        kernel32.CloseHandle(handle)
                except Exception as e_suppressed:
                    logger.debug(f"[host_sentinel] Non-fatal exception suppressed: {e_suppressed}")
                return False

            self._power_request_handle = handle
            self._power_request_types = acquired
            return True
        except Exception as e_pwr:
            logger.debug(f"[host_sentinel] PowerCreateRequest fallback note: {e_pwr}")
            return False

    def _release_power_request(self, kernel32: Any) -> None:
        """Clear and close any active Windows Power Request handle."""
        handle = getattr(self, "_power_request_handle", None)
        if handle is None:
            return
        try:
            clear_fn = getattr(kernel32, "PowerClearRequest", None)
            if clear_fn is not None:
                if type(clear_fn).__name__ == "_FuncPtr":
                    clear_fn.argtypes = [ctypes.c_void_p, ctypes.c_int]
                    clear_fn.restype = ctypes.c_int
                for req_type in list(getattr(self, "_power_request_types", []) or []):
                    try:
                        clear_fn(handle, req_type)
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[host_sentinel] Non-fatal exception suppressed: {e_suppressed}"
                        )
            close_fn = getattr(kernel32, "CloseHandle", None)
            if close_fn is not None:
                if type(close_fn).__name__ == "_FuncPtr":
                    close_fn.argtypes = [ctypes.c_void_p]
                    close_fn.restype = ctypes.c_int
                close_fn(handle)
        except Exception as e_rel:
            logger.debug(f"[host_sentinel] PowerRequest release note: {e_rel}")
        finally:
            self._power_request_handle = None
            self._power_request_types = []

    def prevent_sleep(self, keep_display_on: bool = False) -> bool:
        """
        Prevent the host OS from entering system sleep or Windows Modern Standby (S0ix).
        Essential during active Indian market hours to keep WebSockets and monitors active.
        """
        if not self.is_windows:
            logger.debug("[host_sentinel] Sleep prevention is only applicable on Windows host.")
            return False

        lock = getattr(self, "_state_lock", None) or threading.Lock()
        with lock:
            was_active = bool(self._sleep_prevention_active)
            try:
                kernel32 = ctypes.windll.kernel32
                flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
                if keep_display_on:
                    flags |= ES_DISPLAY_REQUIRED

                exec_result = kernel32.SetThreadExecutionState(flags)
                pwr_ok = self._acquire_power_request(kernel32, keep_display_on=keep_display_on)
                if exec_result != 0 or pwr_ok:
                    self._sleep_prevention_active = True
                    if not was_active:
                        logger.info(
                            "[host_sentinel] Windows Modern Standby sleep prevention ACTIVE "
                            "(PowerRequest=%s, ES_SYSTEM_REQUIRED=%s).",
                            pwr_ok,
                            exec_result != 0,
                        )
                    return True

                logger.warning(
                    "[host_sentinel] Sleep prevention failed: SetThreadExecutionState=0 and PowerRequest=False."
                )
                return False
            except Exception as e:
                logger.warning(f"[host_sentinel] Failed to set Windows sleep prevention: {e}")
                return False

    def allow_sleep(self) -> bool:
        """
        Restore normal OS power management behavior (allows PC to sleep normally).
        Should be called after market close or on clean shutdown.
        """
        if not self.is_windows:
            return False

        lock = getattr(self, "_state_lock", None) or threading.Lock()
        with lock:
            was_active = bool(self._sleep_prevention_active)
            try:
                kernel32 = ctypes.windll.kernel32
                self._release_power_request(kernel32)
                result = kernel32.SetThreadExecutionState(ES_CONTINUOUS)
                if result != 0:
                    self._sleep_prevention_active = False
                    if was_active:
                        logger.info(
                            "[host_sentinel] Windows sleep prevention RELEASED (restored default power management)."
                        )
                    return True
                return False
            except Exception as e:
                logger.warning(f"[host_sentinel] Failed to restore normal Windows sleep state: {e}")
                return False

    def is_active_market_window(
        self, now_ist: Optional[datetime] = None, include_mcx: bool = False
    ) -> bool:
        """
        Return True during active Indian market hours (pre-open 08:55 IST through
        effective-dated derivative close + 5m grace buffer, plus MCX if enabled).
        """
        if os.environ.get("CHANAKYA_KEEP_AWAKE", "").strip() == "1":
            return True

        dt = now_ist or datetime.now(IST)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        else:
            dt = dt.astimezone(IST)

        session_date = dt.date()
        is_trading = session_date.weekday() < 5
        try:
            from market.calendar import is_trading_day

            is_trading = bool(is_trading_day(session_date))
        except Exception as e_suppressed:
            logger.debug(f"[host_sentinel] Non-fatal exception suppressed: {e_suppressed}")

        if not is_trading:
            return False

        close_t = dtime(15, 45)
        try:
            from market.rule_schedule import derivative_close

            close_t = derivative_close(session_date)
        except Exception as e_suppressed:
            logger.debug(f"[host_sentinel] Non-fatal exception suppressed: {e_suppressed}")

        close_dt = datetime.combine(session_date, close_t, tzinfo=IST) + timedelta(minutes=5)
        now_t = dt.time()
        if dtime(8, 55) <= now_t <= close_dt.time():
            return True

        if include_mcx and dtime(9, 0) <= now_t <= dtime(23, 55):
            return True

        return False

    def sync_market_hours_sleep_guard(
        self,
        now_ist: Optional[datetime] = None,
        keep_display_on: bool = False,
        include_mcx: bool = False,
    ) -> bool:
        """
        Synchronize Windows Modern Standby guard and process priority with live market hours.
        Safe and idempotent to call repeatedly from a persistent polling thread.
        """
        if not self.is_windows:
            return False

        if self.is_active_market_window(now_ist=now_ist, include_mcx=include_mcx):
            ok = self.prevent_sleep(keep_display_on=keep_display_on)
            if not self._priority_elevated:
                self.elevate_process_priority()
            return ok

        if self._sleep_prevention_active:
            self.allow_sleep()
        if self._priority_elevated:
            self.restore_process_priority()
        return False

    def elevate_process_priority(self) -> bool:
        """
        Elevate the trading process to ABOVE_NORMAL_PRIORITY_CLASS on Windows.
        Ensures market data ingestion and order gates are not pre-empted by heavy background apps.
        """
        if not self.is_windows:
            return False

        try:
            k32 = ctypes.windll.kernel32
            get_proc = k32.GetCurrentProcess
            set_pri = k32.SetPriorityClass
            if type(get_proc).__name__ == "_FuncPtr":
                get_proc.restype = ctypes.c_void_p
            if type(set_pri).__name__ == "_FuncPtr":
                set_pri.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                set_pri.restype = ctypes.c_int
            handle = get_proc()
            success = set_pri(handle, ABOVE_NORMAL_PRIORITY_CLASS)
            if success:
                self._priority_elevated = True
                logger.info(
                    "[host_sentinel] Process priority elevated to ABOVE_NORMAL_PRIORITY_CLASS."
                )
                return True
            else:
                logger.warning("[host_sentinel] Failed to set priority class.")
                return False
        except Exception as e:
            logger.warning(f"[host_sentinel] Exception setting process priority: {e}")
            return False

    def restore_process_priority(self) -> bool:
        """Restore process priority back to normal."""
        if not self.is_windows:
            return False

        try:
            k32 = ctypes.windll.kernel32
            get_proc = k32.GetCurrentProcess
            set_pri = k32.SetPriorityClass
            if type(get_proc).__name__ == "_FuncPtr":
                get_proc.restype = ctypes.c_void_p
            if type(set_pri).__name__ == "_FuncPtr":
                set_pri.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                set_pri.restype = ctypes.c_int
            handle = get_proc()
            success = set_pri(handle, NORMAL_PRIORITY_CLASS)
            if success:
                self._priority_elevated = False
                logger.info("[host_sentinel] Process priority restored to NORMAL_PRIORITY_CLASS.")
                return True
            return False
        except Exception as e:
            logger.warning(f"[host_sentinel] Exception restoring process priority: {e}")
            return False

    def get_recommended_cpu_affinity(self, role: str) -> Optional[list[int]]:
        """
        Provides recommended CPU core indices for specific workloads on hybrid CPUs:
          - 'EXECUTION' / 'LIVE_FEED': Performance Cores (typically lower core indices 0..3 or 0..7)
          - 'BACKGROUND_SCANNER' / 'BACKTEST': Efficiency Cores (higher core indices)
        """
        total = self.logical_cores
        if total < 6:
            # Symmetrical quad-core or dual-core: use all cores
            return list(range(total))

        # Hybrid 12th Gen i5 (e.g., 4 P-cores hyperthreaded = 8 threads, + 4 or 8 E-cores = 12-16 total)
        p_core_count = min(8, max(4, total // 2))

        if role.upper() in ("EXECUTION", "LIVE_FEED", "RISK_GATE", "OMS"):
            return list(range(0, p_core_count))
        elif role.upper() in ("BACKGROUND_SCANNER", "BACKTEST", "POSTMORTEM", "EOD"):
            return list(range(p_core_count, total))
        else:
            return list(range(total))


# Global singleton access
host_sentinel = HostSentinel()
