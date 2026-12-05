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

    return 0.0


def _get_system_ram_mb() -> tuple[float, float, float]:
    """Return (total_mb, available_mb, used_pct)."""
    global _has_psutil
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
    Computes dynamic process RSS budget and warning thresholds based on total host physical RAM.
    Returns: (target_budget_mb, moderate_rss_mb, critical_rss_mb, min_avail_mb)
    """
    # Dynamically scales process budget while keeping sidecar RSS disciplined on developer laptops:
    # 8 GB RAM   -> ~1,000 MB target budget, moderate ~850 MB, critical ~1,200 MB
    # 16-32 GB   -> capped at 1,500 MB default (moderate ~1,275 MB; override via CHANAKYA_MEM_BUDGET_MB)
    env_override = os.environ.get("CHANAKYA_MEM_BUDGET_MB", "").strip()
    target_budget = 0.0
    if env_override:
        try:
            target_budget = max(512.0, float(env_override))
        except ValueError:
            target_budget = 0.0
    if target_budget <= 0.0:
        target_budget = min(1500.0, max(1000.0, total_ram_mb * 0.12))
    moderate_rss = target_budget * 0.85
    critical_rss = target_budget * 1.20
    min_avail_mb = min(2000.0, max(500.0, total_ram_mb * 0.06))
    return target_budget, moderate_rss, critical_rss, min_avail_mb


def get_memory_status(force: bool = False, stale_ok: bool = False) -> MemoryStatus:
    """Evaluate current host and process memory metrics dynamically (cached 15s, single-flight)."""
    global _mem_status_cache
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

        # Dynamic classification boundaries adapting to detected host RAM
        if avail_mb < (min_avail * 0.6) or rss_mb > critical_rss:
            level = "CRITICAL"
            rec = (
                f"Memory pressure is severe (RSS {rss_mb:.0f} MB > {critical_rss:.0f} MB or available < {min_avail * 0.6:.0f} MB). "
                f"Aggressive cache trimming and garbage collection required."
            )
        elif avail_mb < min_avail or rss_mb > moderate_rss:
            level = "MODERATE"
            rec = (
                f"Memory usage approaching limits for {total_mb / 1024:.1f} GB RAM profile "
                f"(RSS {rss_mb:.0f} MB > {moderate_rss:.0f} MB). Trimming expired in-memory items."
            )
        else:
            level = "NORMAL"
            rec = f"Memory consumption optimal within {total_mb / 1024:.1f} GB RAM / {target_budget:.0f} MB process budget."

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


def trim_memory_if_needed(force: bool = False) -> dict:
    """
    Check memory pressure and invoke registered trim callbacks if under pressure.
    Returns audit details of actions taken.
    """
    status = get_memory_status(force=force)
    evicted_total = 0
    triggered = force or status.pressure_level in ("MODERATE", "CRITICAL")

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

        # Explicit garbage collection pass
        gc.collect()

    return {
        "triggered": triggered,
        "pressure_level": status.pressure_level,
        "items_evicted": evicted_total,
        "process_rss_mb_after": round(_get_process_rss_mb(), 1),
    }
