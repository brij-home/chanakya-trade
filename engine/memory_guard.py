"""
engine/memory_guard.py
──────────────────────
Institutional Memory Guard & Resource Sentinel for ChanakyaTrade.

Tailored for laptop environments with 8 GB RAM DDR4-3200:
  - System budget: Windows OS (~3.8 GB) + Chromium/Electron (~1.5 GB) = ~5.3 GB.
  - ChanakyaTrade target: < 1.2 GB RSS.
  - Soft threshold: Process RSS > 1.2 GB or Available System Memory < 600 MB.
  - Proactively triggers cache trimming, DataFrame eviction, and garbage collection.
"""

from __future__ import annotations

import gc
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional

logger = logging.getLogger(__name__)

# Registered cache purge callbacks
_trim_callbacks: List[Callable[[], int]] = []
_callbacks_lock = threading.Lock()
_mem_status_lock = threading.Lock()
_mem_status_refresh_lock = threading.Lock()
_MEM_STATUS_TTL_SEC = 30.0
_mem_status_cache: tuple[float, Optional["MemoryStatus"]] = (0.0, None)
_cached_proc = None
_has_psutil: Optional[bool] = None
_last_hygiene_trim_ts = 0.0
_hygiene_lock = threading.Lock()


@dataclass
class MemoryStatus:
    total_ram_mb: float
    available_ram_mb: float
    used_ram_pct: float
    process_rss_mb: float
    pressure_level: str  # "NORMAL", "MODERATE", "CRITICAL"
    recommendation: str

    def to_dict(self) -> dict:
        return {
            "total_ram_mb": round(self.total_ram_mb, 1),
            "available_ram_mb": round(self.available_ram_mb, 1),
            "used_ram_pct": round(self.used_ram_pct, 1),
            "system_ram_pct": round(self.used_ram_pct, 1),
            "process_rss_mb": round(self.process_rss_mb, 1),
            "pressure_level": self.pressure_level,
            "recommendation": self.recommendation,
        }


def register_trim_callback(callback: Callable[[], int]) -> None:
    """Register a callable that frees in-memory caches and returns count of items evicted."""
    with _callbacks_lock:
        if callback not in _trim_callbacks:
            _trim_callbacks.append(callback)


def unregister_trim_callback(callback: Callable[[], int]) -> None:
    """Remove a previously registered cache trim callback."""
    with _callbacks_lock:
        if callback in _trim_callbacks:
            _trim_callbacks.remove(callback)


def _get_process_rss_mb() -> float:
    """Return current process RSS memory in MB."""
    global _cached_proc, _has_psutil
    # 1. Try psutil if available (reuse Process handle and cache absence to avoid repeated import fails)
    if _has_psutil is not False:
        try:
            import psutil

            _has_psutil = True
            if _cached_proc is None:
                _cached_proc = psutil.Process(os.getpid())
            return _cached_proc.memory_info().rss / (1024 * 1024)
        except ImportError:
            _has_psutil = False
        except Exception as e_suppressed:
            _cached_proc = None
            logger.debug(f"[engine.memory_guard] Non-fatal exception suppressed: {e_suppressed}")

    # 2. Windows ctypes fallback
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            fn = ctypes.windll.psapi.GetProcessMemoryInfo
            fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
            fn.restype = wintypes.BOOL
            if fn(handle, ctypes.byref(pmc), pmc.cb):
                return pmc.WorkingSetSize / (1024 * 1024)
        except Exception as e_suppressed:
            logger.debug(f"[engine.memory_guard] Non-fatal exception suppressed: {e_suppressed}")

    # 2b. Linux/Docker /proc/self/status VmRSS fallback (zero external deps)
    if sys.platform != "win32":
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        kb = float(line.split()[1])
                        return kb / 1024.0
        except OSError as exc_proc:
            logger.debug(f"[engine.memory_guard] /proc/self/status unavailable: {exc_proc}")

    return 0.0


def _read_cgroup_memory_mb() -> Optional[tuple[float, float, float]]:
    """Read container memory (limit_mb, avail_mb, used_pct) from cgroup v2 or v1 if present."""
    if sys.platform == "win32":
        return None
    for max_p, cur_p in (
        ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
        (
            "/sys/fs/cgroup/memory/memory.limit_in_bytes",
            "/sys/fs/cgroup/memory/memory.usage_in_bytes",
        ),
    ):
        try:
            raw_max = open(max_p, "r", encoding="utf-8").read().strip()
            if not raw_max or raw_max == "max":
                continue
            lim_bytes = int(raw_max)
            # Ignore uncapped huge sentinel values (> 1 TiB)
            if lim_bytes <= 0 or lim_bytes > (1 << 40):
                continue
            cur_bytes = int(open(cur_p, "r", encoding="utf-8").read().strip())
            total_mb = lim_bytes / (1024 * 1024)
            used_mb = cur_bytes / (1024 * 1024)
            avail_mb = max(0.0, total_mb - used_mb)
            used_pct = min(100.0, max(0.0, (used_mb / total_mb) * 100.0)) if total_mb > 0 else 0.0
            return total_mb, avail_mb, used_pct
        except (OSError, ValueError):
            continue
    return None


def _get_system_ram_mb() -> tuple[float, float, float]:
    """Return (total_mb, available_mb, used_pct), honoring Docker cgroup memory limits first."""
    global _has_psutil
    cg = _read_cgroup_memory_mb()
    if cg is not None:
        return cg
    # 1. Try psutil if available
    if _has_psutil is not False:
        try:
            import psutil

            _has_psutil = True
            vm = psutil.virtual_memory()
            total_mb = vm.total / (1024 * 1024)
            avail_mb = vm.available / (1024 * 1024)
            return total_mb, avail_mb, vm.percent
        except ImportError:
            _has_psutil = False
        except Exception as e_suppressed:
            logger.debug(f"[engine.memory_guard] Non-fatal exception suppressed: {e_suppressed}")

    # 2. Windows ctypes GlobalMemoryStatusEx fallback
    if sys.platform == "win32":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(stat)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_mb = stat.ullTotalPhys / (1024 * 1024)
                avail_mb = stat.ullAvailPhys / (1024 * 1024)
                used_pct = float(stat.dwMemoryLoad)
                return total_mb, avail_mb, used_pct
        except Exception as e_suppressed:
            logger.debug(f"[engine.memory_guard] Non-fatal exception suppressed: {e_suppressed}")

    # Default fallback assumption for 8 GB system
    return 8192.0, 2048.0, 75.0


def get_memory_budget_mb(total_ram_mb: float) -> tuple[float, float, float, float]:
    """
    Computes dynamic process RSS budget and warning thresholds aligned with RuntimeProfile.
    Returns: (target_budget_mb, moderate_rss_mb, critical_rss_mb, min_avail_mb)
    """
    env_override = os.environ.get("CHANAKYA_MEM_BUDGET_MB", "").strip()
    critical_rss = 0.0
    if env_override:
        try:
            critical_rss = max(512.0, float(env_override))
        except ValueError:
            critical_rss = 0.0
    if critical_rss <= 0.0:
        try:
            from config.runtime_profile import RuntimeProfile

            critical_rss = float(RuntimeProfile.detect().process_rss_warn_mb)
        except Exception:
            critical_rss = min(8192.0, max(1024.0, total_ram_mb * 0.25))
    target_budget = critical_rss * 0.85
    moderate_rss = critical_rss * 0.75
    min_avail_mb = min(2000.0, max(500.0, total_ram_mb * 0.06))
    return target_budget, moderate_rss, critical_rss, min_avail_mb


_STATIC_PROFILE_LOCK = threading.Lock()
_STATIC_PROFILE_CACHE: Optional[tuple[float, float, float]] = None


def get_memory_status(force: bool = False, stale_ok: bool = False) -> MemoryStatus:
    """Evaluate current host and process memory metrics dynamically (cached 15s, single-flight)."""
    global _mem_status_cache, _STATIC_PROFILE_CACHE
    now = time.monotonic()
    effective_ttl = 90.0 if stale_ok else _MEM_STATUS_TTL_SEC
    if not force:
        with _mem_status_lock:
            cached_at, cached_val = _mem_status_cache
            if cached_val is not None and (now - cached_at) < effective_ttl:
                return cached_val

    acquired = _mem_status_refresh_lock.acquire(blocking=not stale_ok)
    if not acquired:
        with _mem_status_lock:
            _, cached_val = _mem_status_cache
            if cached_val is not None:
                return cached_val
        _mem_status_refresh_lock.acquire()

    try:
        if not force:
            with _mem_status_lock:
                cached_at, cached_val = _mem_status_cache
                if cached_val is not None and (time.monotonic() - cached_at) < _MEM_STATUS_TTL_SEC:
                    return cached_val
        total_mb, avail_mb, used_pct = _get_system_ram_mb()
        rss_mb = _get_process_rss_mb()
        target_budget, moderate_rss, critical_rss, min_avail = get_memory_budget_mb(total_mb)

        # Unify classification with RuntimeProfile (`ram_warn_pct`, `process_rss_warn_mb`)
        try:
            from config.runtime_profile import RuntimeProfile, classify_memory_pressure

            is_test = bool(
                os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CHANAKYA_TESTING") == "1"
            )
            prof = None
            if not is_test:
                with _STATIC_PROFILE_LOCK:
                    if (
                        _STATIC_PROFILE_CACHE is not None
                        and (time.monotonic() - _STATIC_PROFILE_CACHE[0]) < 600.0
                    ):
                        eff_warn_pct, eff_crit_rss = (
                            _STATIC_PROFILE_CACHE[1],
                            _STATIC_PROFILE_CACHE[2],
                        )
                        prof = False  # Sentinel for cached bounds
            if prof is None:
                prof_obj = RuntimeProfile.detect()
                level, _ = classify_memory_pressure(used_pct, rss_mb, prof_obj)
                eff_warn_pct = prof_obj.ram_warn_pct
                eff_crit_rss = float(prof_obj.process_rss_warn_mb)
                if not is_test:
                    with _STATIC_PROFILE_LOCK:
                        _STATIC_PROFILE_CACHE = (time.monotonic(), eff_warn_pct, eff_crit_rss)
            elif prof is False:
                if used_pct > eff_warn_pct or rss_mb > eff_crit_rss:
                    level = "CRITICAL"
                elif used_pct >= (eff_warn_pct * 0.90) or rss_mb >= moderate_rss:
                    level = "MODERATE"
                else:
                    level = "NORMAL"
        except Exception:
            eff_warn_pct = 85.0
            eff_crit_rss = critical_rss
            if used_pct > eff_warn_pct or rss_mb > eff_crit_rss:
                level = "CRITICAL"
            elif used_pct >= (eff_warn_pct * 0.90) or rss_mb >= moderate_rss:
                level = "MODERATE"
            else:
                level = "NORMAL"

        if level == "CRITICAL":
            rec = (
                f"Memory pressure is CRITICAL (RSS {rss_mb:.0f} MB / {eff_crit_rss:.0f} MB, "
                f"RAM {used_pct:.1f}% / {eff_warn_pct:.1f}%). Aggressive cache trimming and GC required."
            )
        elif level == "MODERATE":
            rec = (
                f"Memory usage elevated for {total_mb / 1024:.1f} GB RAM profile "
                f"(RSS {rss_mb:.0f} MB, RAM {used_pct:.1f}%). Trimming expired in-memory items."
            )
        else:
            rec = f"Memory consumption optimal within {total_mb / 1024:.1f} GB RAM / {eff_crit_rss:.0f} MB process ceiling."

        status = MemoryStatus(
            total_ram_mb=total_mb,
            available_ram_mb=avail_mb,
            used_ram_pct=used_pct,
            process_rss_mb=rss_mb,
            pressure_level=level,
            recommendation=rec,
        )
        with _mem_status_lock:
            _mem_status_cache = (time.monotonic(), status)
        return status
    finally:
        _mem_status_refresh_lock.release()


def _soft_hygiene_rss_ceiling_mb() -> float:
    """Return bounded RSS ceiling for proactive idle cache trimming on multi-10GB machines."""
    env_override = os.environ.get("CHANAKYA_MEM_BUDGET_MB", "").strip()
    if env_override:
        try:
            return max(512.0, float(env_override) * 0.85)
        except ValueError as exc_env:
            logger.debug(
                "[engine.memory_guard] Invalid CHANAKYA_MEM_BUDGET_MB %r: %s", env_override, exc_env
            )
    try:
        from config.discovery_policy import get_discovery_policy

        _pol_mg = get_discovery_policy()
        if _pol_mg.index_gg4_desk or _pol_mg.index_screener_desk:
            total_mb, _, _ = _get_system_ram_mb()
            # Keep desk hygiene proportional to host RAM so 16-24 GB machines do not thrash live caches.
            if total_mb >= 16384.0:
                return min(2800.0, max(2000.0, total_mb * 0.10))
            return 1650.0
    except Exception as exc_pol:
        logger.debug("[engine.memory_guard] Discovery policy check skipped: %s", exc_pol)
    return 2400.0


def trim_memory_if_needed(force: bool = False) -> dict:
    """
    Check memory pressure and invoke registered trim callbacks under pressure or soft hygiene limits.
    Returns audit details of actions taken.
    """
    global _last_hygiene_trim_ts
    status = get_memory_status(force=force)
    evicted_total = 0
    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    soft_ceiling_mb = _soft_hygiene_rss_ceiling_mb()
    now_mono = time.monotonic()
    with _hygiene_lock:
        elapsed = (now_mono - _last_hygiene_trim_ts) if _last_hygiene_trim_ts > 0.0 else 9999.0
        hygiene_interval_due = (
            not is_test_runner and status.process_rss_mb >= 750.0 and elapsed >= 180.0
        )
        soft_rss_exceeded = (
            not is_test_runner and status.process_rss_mb >= soft_ceiling_mb and elapsed >= 120.0
        )
        moderate_due = status.pressure_level == "MODERATE" and elapsed >= 180.0
        critical_due = status.pressure_level == "CRITICAL" and (is_test_runner or elapsed >= 45.0)
        triggered = (
            force or critical_due or moderate_due or soft_rss_exceeded or hygiene_interval_due
        )
        if triggered:
            _last_hygiene_trim_ts = now_mono

    if triggered:
        with _callbacks_lock:
            callbacks = list(_trim_callbacks)

        for cb in callbacks:
            try:
                res = cb()
                if isinstance(res, (int, float)):
                    evicted_total += int(res)
            except Exception as e:
                logger.warning(f"Error in memory trim callback: {e}")

        # Trim registered SingleFlightCache / BoundedTTLCache instances proportionally to pressure
        try:
            from market.single_flight_cache import trim_registered_caches

            evicted_total += trim_registered_caches(
                expired_only=(status.pressure_level == "NORMAL"),
                keep_fraction=0.25 if status.pressure_level == "CRITICAL" else 0.5,
            )
        except Exception as exc_reg_trim:
            logger.debug(f"Registry cache trim skipped: {exc_reg_trim}")

        # Explicit garbage collection pass + native PyArrow arena release
        gc.collect()
        try:
            import pyarrow as pa

            pa.default_memory_pool().release_unused()
        except Exception as exc_pa:
            logger.debug(f"PyArrow memory pool release skipped: {exc_pa}")

    return {
        "triggered": triggered,
        "pressure_level": status.pressure_level,
        "items_evicted": evicted_total,
        "process_rss_mb_after": round(_get_process_rss_mb(), 1),
    }
