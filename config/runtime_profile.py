"""
config/runtime_profile.py
─────────────────────────
Portable, auto-detecting hardware profiler & dynamic runtime budget manager.

Zero hardcoded machine-specific RAM, CPU, disk, or GPU assumptions:
  - Probes host/container effective RAM (psutil / native OS, capped by Linux
    cgroup v2/v1 limits), affinity/cgroup-aware CPUs, disk headroom under
    DATA_ROOT, host OS, battery presence, and headless display state.
  - Computes bounded operational budgets per mode (`LIVE` vs `RESEARCH`).
  - Supports `CHANAKYA_*` env overrides for every computed budget, logging active
    overrides cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import threading
from typing import Any, Literal, Optional

from config.paths import app_data_dir, app_data_path

logger = logging.getLogger("config.runtime_profile")

RuntimeMode = Literal["LIVE", "RESEARCH"]
ProcessRole = Literal["all", "control", "compute"]

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}
_CGROUP_V2_MEM_MAX = Path("/sys/fs/cgroup/memory.max")
_CGROUP_V1_MEM_LIMIT = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")

_OVERRIDE_LOG_LOCK = threading.Lock()
_LAST_LOGGED_OVERRIDES: Optional[tuple[str, ...]] = None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _positive_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = int(val)
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _import_psutil() -> Any:
    """Import psutil lazily when installed or mocked in sys.modules."""
    try:
        import psutil  # type: ignore[import-not-found]

        return psutil
    except ImportError:
        return None


def _parse_bool_env(name: str) -> Optional[bool]:
    raw = os.environ.get(name)
    if raw is None:
        return None
    norm = raw.strip().lower()
    if not norm:
        return None
    if norm in _TRUTHY:
        return True
    if norm in _FALSY:
        return False
    logger.warning("[runtime_profile] Ignoring invalid boolean override %s=%r", name, raw)
    return None


def _parse_memory_limit_mb(raw: str) -> Optional[int]:
    text = str(raw or "").strip().upper()
    if not text:
        return None
    try:
        if text.endswith("GIB") or text.endswith("GB"):
            num = float(text.removesuffix("GIB").removesuffix("GB").strip())
            return max(1, int(round(num * 1024.0)))
        if text.endswith("MIB") or text.endswith("MB"):
            num = float(text.removesuffix("MIB").removesuffix("MB").strip())
            return max(1, int(round(num)))
        return max(1, int(round(float(text))))
    except ValueError:
        return None


def _read_cgroup_memory_limit_bytes(
    *,
    v2_path: Optional[Path] = None,
    v1_path: Optional[Path] = None,
) -> Optional[int]:
    """Read Linux cgroup v2 or v1 memory ceiling in bytes if finite and positive."""
    eff_v2 = v2_path if v2_path is not None else _CGROUP_V2_MEM_MAX
    eff_v1 = v1_path if v1_path is not None else _CGROUP_V1_MEM_LIMIT
    for candidate in (eff_v2, eff_v1):
        try:
            if not candidate.exists():
                continue
            raw = candidate.read_text(encoding="utf-8").strip().lower()
            if not raw or raw == "max":
                continue
            limit_bytes = int(raw)
            # Cgroup v1 uses near-PAGE_COUNTER_MAX (~2^63) for unlimited
            if 0 < limit_bytes < (1 << 60):
                return limit_bytes
        except Exception as exc:
            logger.debug("[runtime_profile] Could not read cgroup limit %s: %s", candidate, exc)
    return None


def _probe_total_ram_bytes(os_name: str) -> int:
    """Detect physical host RAM in bytes and apply Linux cgroup ceiling when lower."""
    host_bytes: Optional[int] = None
    ps = _import_psutil()
    if ps is not None:
        try:
            host_bytes = _positive_int(ps.virtual_memory().total)
        except Exception as exc:
            logger.debug("[runtime_profile] psutil.virtual_memory failed: %s", exc)

    if host_bytes is None and os_name == "Windows" and sys.platform == "win32":
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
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

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(stat)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                host_bytes = _positive_int(stat.ullTotalPhys)
        except Exception as exc:
            logger.debug("[runtime_profile] GlobalMemoryStatusEx probe failed: %s", exc)

    if host_bytes is None and os_name == "Linux":
        try:
            meminfo = Path("/proc/meminfo")
            if meminfo.exists():
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    if line.startswith("MemTotal:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            host_bytes = int(parts[1]) * 1024
                            break
        except Exception as exc:
            logger.debug("[runtime_profile] /proc/meminfo probe failed: %s", exc)

    if host_bytes is None and os_name == "Darwin":
        try:
            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=2.0)
            host_bytes = _positive_int(out.strip())
        except Exception as exc:
            logger.debug("[runtime_profile] macOS sysctl hw.memsize failed: %s", exc)

    eff_bytes = host_bytes if host_bytes is not None else int(8 * (1024**3))
    if os_name == "Linux":
        cgroup_bytes = _read_cgroup_memory_limit_bytes()
        if cgroup_bytes is not None and cgroup_bytes < eff_bytes:
            eff_bytes = cgroup_bytes
    return max(256 * 1024 * 1024, eff_bytes)


def _probe_cpu_counts() -> tuple[int, int]:
    """Return `(physical_cores, logical_cpus)` combining process affinity/cgroups and psutil."""
    proc_fn = getattr(os, "process_cpu_count", None)
    proc_cpus = _positive_int(proc_fn() if callable(proc_fn) else None)
    os_cpus = _positive_int(os.cpu_count())

    ps = _import_psutil()
    ps_logical: Optional[int] = None
    ps_physical: Optional[int] = None
    if ps is not None:
        try:
            ps_logical = _positive_int(ps.cpu_count(logical=True))
            ps_physical = _positive_int(ps.cpu_count(logical=False))
        except Exception as exc:
            logger.debug("[runtime_profile] psutil.cpu_count failed: %s", exc)

    # Prefer affinity/cgroup-restricted process count when smaller than total host logical CPUs.
    affinity_constrained = proc_cpus is not None and os_cpus is not None and proc_cpus < os_cpus
    if affinity_constrained:
        logical = min(proc_cpus, ps_logical) if ps_logical is not None else proc_cpus
    elif ps_logical is not None:
        logical = ps_logical
    else:
        logical = proc_cpus or os_cpus or 2

    if ps_physical is not None:
        physical = min(ps_physical, logical) if affinity_constrained else ps_physical
    elif logical >= 4:
        physical = max(2, logical // 2)
    else:
        physical = logical or 2

    return max(1, int(physical)), max(1, int(logical))


def _probe_disk_gb(data_root: Path) -> tuple[float, float]:
    """Return `(disk_total_gb, disk_free_gb)` for the filesystem backing `data_root`."""
    probe = Path(data_root)
    try:
        probe = probe.resolve()
    except OSError:
        probe = Path(os.path.abspath(str(probe)))

    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    total_gb = round(usage.total / (1024**3), 2)
    free_gb = round(usage.free / (1024**3), 2)
    return max(0.0, total_gb), max(0.0, free_gb)


def _probe_has_battery(os_name: str) -> bool:
    """Detect whether the host has a physical battery (UPS/laptop vs server/desktop)."""
    ps = _import_psutil()
    if ps is not None:
        try:
            return ps.sensors_battery() is not None
        except Exception as exc:
            logger.debug("[runtime_profile] psutil.sensors_battery failed: %s", exc)

    if os_name == "Windows" and sys.platform == "win32":
        try:
            import ctypes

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
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):  # type: ignore[attr-defined]
                return not (int(sps.BatteryFlag) & 128 or int(sps.BatteryLifePercent) == 255)
        except Exception as exc:
            logger.debug("[runtime_profile] Win32 battery probe failed: %s", exc)
        return False

    if os_name == "Linux":
        try:
            ps_dir = Path("/sys/class/power_supply")
            if ps_dir.exists():
                return any(ps_dir.glob("BAT*"))
        except Exception as exc:
            logger.debug("[runtime_profile] Linux battery sysfs probe failed: %s", exc)
    return False


@dataclass(frozen=True)
class RuntimeProfile:
    """Auto-detected hardware capacities and mode-scoped resource budgets."""

    mode: RuntimeMode
    os_name: str
    total_ram_gb: float
    physical_cores: int
    logical_cpus: int
    disk_total_gb: float
    disk_free_gb: float
    has_battery: bool
    is_headless_env: bool
    duckdb_memory_limit_mb: int
    duckdb_threads: int
    duckdb_max_temp_gb: float
    min_free_disk_gb: float
    lgbm_n_jobs: int
    lgbm_device_type: str
    ram_warn_pct: float
    process_rss_warn_mb: int
    default_headless_ui: bool
    enable_battery_watchdog: bool
    enable_windows_wakelock: bool
    pytest_workers: int
    overrides_active: tuple[str, ...] = ()
    combined_rss_warn_mb: int = 2048

    @classmethod
    def detect(
        cls,
        mode: RuntimeMode = "LIVE",
        data_root: Path | None = None,
    ) -> "RuntimeProfile":
        """Probe hardware/container bounds and compute dynamic budgets with env overrides."""
        eff_mode_raw = (
            str(mode or os.environ.get("CHANAKYA_RUNTIME_MODE") or "LIVE").strip().upper()
        )
        if eff_mode_raw not in ("LIVE", "RESEARCH"):
            raise ValueError(
                f"Invalid RuntimeProfile mode {mode!r}; expected 'LIVE' or 'RESEARCH'."
            )
        eff_mode: RuntimeMode = eff_mode_raw  # type: ignore[assignment]

        os_name = platform.system() or "Unknown"
        ram_bytes = _probe_total_ram_bytes(os_name)
        total_ram_mb = ram_bytes / (1024**2)
        total_ram_gb = round(ram_bytes / (1024**3), 2)

        physical_cores, logical_cpus = _probe_cpu_counts()
        resolved_root = Path(data_root) if data_root is not None else app_data_dir()
        disk_total_gb, disk_free_gb = _probe_disk_gb(resolved_root)
        has_battery = _probe_has_battery(os_name)
        is_headless_env = (
            os_name not in ("Windows", "Darwin")
            and not os.environ.get("DISPLAY", "").strip()
            and not os.environ.get("WAYLAND_DISPLAY", "").strip()
        )

        # Computed dynamic baseline budgets
        if eff_mode == "LIVE":
            duckdb_mem_mb = int(round(_clamp(total_ram_mb * 0.25, 512.0, 8192.0)))
            duckdb_threads = int(_clamp(physical_cores // 3, 1, 4))
            lgbm_n_jobs = int(_clamp(physical_cores // 6, 1, 2))
        else:
            duckdb_mem_mb = int(round(_clamp(total_ram_mb * 0.50, 1024.0, 24576.0)))
            duckdb_threads = int(_clamp(round(physical_cores * 0.65), 2, 12))
            lgbm_n_jobs = int(_clamp(round(physical_cores * 0.70), 2, 12))

        duckdb_max_temp_gb = round(_clamp(disk_free_gb * 0.20, 2.0, 50.0), 2)
        min_free_disk_gb = max(15.0, round(disk_total_gb * 0.10, 1))
        lgbm_device_type = "cpu"
        ram_warn_pct = 85.0
        process_rss_warn_mb = int(round(_clamp(total_ram_mb * 0.25, 1024.0, 8192.0)))
        # Combined Control + Compute ceiling avoids OOM/swap on laptops with browsers/Electron open.
        combined_rss_warn_mb = int(round(_clamp(total_ram_mb * 0.18, 1024.0, 4096.0)))
        default_headless_ui = bool(is_headless_env or total_ram_gb < 12.0)
        enable_battery_watchdog = bool(has_battery)
        enable_windows_wakelock = bool(os_name == "Windows")
        pytest_workers = int(_clamp(logical_cpus // 2, 2, 8))

        overrides: list[str] = []

        # Apply explicit CHANAKYA_* env overrides cleanly
        raw_mem = os.environ.get("CHANAKYA_DUCKDB_MEM_MB", "").strip()
        if raw_mem:
            try:
                duckdb_mem_mb = max(64, int(round(float(raw_mem))))
                overrides.append("CHANAKYA_DUCKDB_MEM_MB")
            except ValueError:
                logger.warning("[runtime_profile] Invalid CHANAKYA_DUCKDB_MEM_MB=%r", raw_mem)
        else:
            legacy_mem = os.environ.get("CHANAKYA_DUCKDB_MEMORY_LIMIT", "").strip()
            if legacy_mem:
                parsed_mb = _parse_memory_limit_mb(legacy_mem)
                if parsed_mb is not None:
                    duckdb_mem_mb = max(64, parsed_mb)
                    overrides.append("CHANAKYA_DUCKDB_MEMORY_LIMIT")

        raw_threads = os.environ.get("CHANAKYA_DUCKDB_THREADS", "").strip()
        if raw_threads:
            try:
                duckdb_threads = max(1, int(raw_threads))
                overrides.append("CHANAKYA_DUCKDB_THREADS")
            except ValueError:
                logger.warning("[runtime_profile] Invalid CHANAKYA_DUCKDB_THREADS=%r", raw_threads)

        raw_temp = os.environ.get("CHANAKYA_DUCKDB_MAX_TEMP_GB", "").strip()
        if raw_temp:
            try:
                duckdb_max_temp_gb = max(1.0, round(float(raw_temp), 2))
                overrides.append("CHANAKYA_DUCKDB_MAX_TEMP_GB")
            except ValueError:
                logger.warning("[runtime_profile] Invalid CHANAKYA_DUCKDB_MAX_TEMP_GB=%r", raw_temp)

        raw_disk = os.environ.get("CHANAKYA_MIN_FREE_DISK_GB", "").strip()
        if raw_disk:
            try:
                min_free_disk_gb = max(0.5, round(float(raw_disk), 2))
                overrides.append("CHANAKYA_MIN_FREE_DISK_GB")
            except ValueError:
                logger.warning("[runtime_profile] Invalid CHANAKYA_MIN_FREE_DISK_GB=%r", raw_disk)

        raw_jobs = os.environ.get("CHANAKYA_LGBM_N_JOBS", "").strip()
        if raw_jobs:
            try:
                lgbm_n_jobs = max(1, int(raw_jobs))
                overrides.append("CHANAKYA_LGBM_N_JOBS")
            except ValueError:
                logger.warning("[runtime_profile] Invalid CHANAKYA_LGBM_N_JOBS=%r", raw_jobs)

        raw_dev = os.environ.get("CHANAKYA_LGBM_DEVICE_TYPE", "").strip()
        if raw_dev:
            lgbm_device_type = raw_dev.lower()
            overrides.append("CHANAKYA_LGBM_DEVICE_TYPE")

        raw_warn_pct = os.environ.get("CHANAKYA_RAM_WARN_PCT", "").strip()
        if raw_warn_pct:
            try:
                ram_warn_pct = _clamp(float(raw_warn_pct), 1.0, 99.9)
                overrides.append("CHANAKYA_RAM_WARN_PCT")
            except ValueError:
                logger.warning("[runtime_profile] Invalid CHANAKYA_RAM_WARN_PCT=%r", raw_warn_pct)

        raw_rss_warn = os.environ.get("CHANAKYA_PROCESS_RSS_WARN_MB", "").strip()
        if raw_rss_warn:
            try:
                process_rss_warn_mb = max(128, int(round(float(raw_rss_warn))))
                overrides.append("CHANAKYA_PROCESS_RSS_WARN_MB")
            except ValueError:
                logger.warning(
                    "[runtime_profile] Invalid CHANAKYA_PROCESS_RSS_WARN_MB=%r", raw_rss_warn
                )

        ovr_headless = _parse_bool_env("CHANAKYA_HEADLESS_DESK")
        if ovr_headless is not None:
            default_headless_ui = ovr_headless
            overrides.append("CHANAKYA_HEADLESS_DESK")
        else:
            legacy_headless = _parse_bool_env("HEADLESS_DESK_MODE")
            if legacy_headless is not None:
                default_headless_ui = legacy_headless
                overrides.append("HEADLESS_DESK_MODE")

        ovr_bat = _parse_bool_env("CHANAKYA_BATTERY_WATCHDOG")
        if ovr_bat is not None:
            enable_battery_watchdog = ovr_bat
            overrides.append("CHANAKYA_BATTERY_WATCHDOG")

        ovr_wake = _parse_bool_env("CHANAKYA_WINDOWS_WAKELOCK")
        if ovr_wake is not None:
            enable_windows_wakelock = ovr_wake
            overrides.append("CHANAKYA_WINDOWS_WAKELOCK")

        raw_workers = os.environ.get("CHANAKYA_PYTEST_WORKERS", "").strip()
        if raw_workers:
            try:
                pytest_workers = max(1, int(raw_workers))
                overrides.append("CHANAKYA_PYTEST_WORKERS")
            except ValueError:
                logger.warning("[runtime_profile] Invalid CHANAKYA_PYTEST_WORKERS=%r", raw_workers)

        ov_tuple = tuple(overrides)
        if ov_tuple:
            global _LAST_LOGGED_OVERRIDES
            with _OVERRIDE_LOG_LOCK:
                if _LAST_LOGGED_OVERRIDES != ov_tuple:
                    _LAST_LOGGED_OVERRIDES = ov_tuple
                    logger.info(
                        "[runtime_profile] Active CHANAKYA overrides (%s mode): %s",
                        eff_mode,
                        ", ".join(ov_tuple),
                    )

        return cls(
            mode=eff_mode,
            os_name=os_name,
            total_ram_gb=total_ram_gb,
            physical_cores=physical_cores,
            logical_cpus=logical_cpus,
            disk_total_gb=disk_total_gb,
            disk_free_gb=disk_free_gb,
            has_battery=has_battery,
            is_headless_env=is_headless_env,
            duckdb_memory_limit_mb=duckdb_mem_mb,
            duckdb_threads=duckdb_threads,
            duckdb_max_temp_gb=duckdb_max_temp_gb,
            min_free_disk_gb=min_free_disk_gb,
            lgbm_n_jobs=lgbm_n_jobs,
            lgbm_device_type=lgbm_device_type,
            ram_warn_pct=ram_warn_pct,
            process_rss_warn_mb=process_rss_warn_mb,
            combined_rss_warn_mb=combined_rss_warn_mb,
            default_headless_ui=default_headless_ui,
            enable_battery_watchdog=enable_battery_watchdog,
            enable_windows_wakelock=enable_windows_wakelock,
            pytest_workers=pytest_workers,
            overrides_active=ov_tuple,
        )

    @property
    def duckdb_memory_limit(self) -> str:
        return f"{self.duckdb_memory_limit_mb}MB"

    def disk_headroom_ok(self) -> bool:
        """Return True when available free disk meets `min_free_disk_gb`."""
        return self.disk_free_gb >= self.min_free_disk_gb

    def to_summary_dict(self, *, process_rss_mb: Optional[float] = None) -> dict[str, Any]:
        """Return structured runtime posture summary for `/api/system/telemetry-red`."""
        return {
            "mode": self.mode,
            "os_name": self.os_name,
            "host_ram_gb": self.total_ram_gb,
            "physical_cores": self.physical_cores,
            "logical_cpus": self.logical_cpus,
            "duckdb_mem_limit_mb": self.duckdb_memory_limit_mb,
            "duckdb_threads": self.duckdb_threads,
            "duckdb_max_temp_gb": self.duckdb_max_temp_gb,
            "disk_total_gb": self.disk_total_gb,
            "disk_free_gb": self.disk_free_gb,
            "min_free_disk_gb": self.min_free_disk_gb,
            "disk_headroom_ok": self.disk_headroom_ok(),
            "lgbm_n_jobs": self.lgbm_n_jobs,
            "lgbm_device_type": self.lgbm_device_type,
            "ram_warn_pct": self.ram_warn_pct,
            "process_rss_warn_mb": self.process_rss_warn_mb,
            "combined_rss_warn_mb": self.combined_rss_warn_mb,
            "process_rss_mb": process_rss_mb,
            "default_headless_ui": self.default_headless_ui,
            "enable_battery_watchdog": self.enable_battery_watchdog,
            "enable_windows_wakelock": self.enable_windows_wakelock,
            "pytest_workers": self.pytest_workers,
            "overrides_active": list(self.overrides_active),
        }


def _entry_pause_state_file() -> Path:
    p = app_data_path("oms", "entry_pause_state.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def set_new_entries_paused(
    paused: bool, *, reason: str = "", actor: str = "SUPERVISOR"
) -> dict[str, Any]:
    """Persist new-entry pause state (protective exits remain permitted)."""
    payload = {
        "paused": bool(paused),
        "reason": str(reason or "").strip(),
        "actor": str(actor or "SUPERVISOR").strip(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    target = _entry_pause_state_file()
    from engine.storage.atomic_json import atomic_write_json

    atomic_write_json(target, payload, compact=True, sort_keys=True, default=None)
    return payload


def is_new_entries_paused() -> tuple[bool, str, str]:
    """Return `(paused, reason, actor)` from disk, failing closed on read/parse errors."""
    target = _entry_pause_state_file()
    if not target.exists():
        return False, "", ""
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return (
            bool(raw.get("paused", False)),
            str(raw.get("reason") or ""),
            str(raw.get("actor") or ""),
        )
    except FileNotFoundError:
        return False, "", ""
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.error("[runtime_profile] Failed reading entry pause state (FAIL-CLOSED): %s", exc)
        return True, f"ENTRY_PAUSE_STATE_UNREADABLE: {exc}", "FAIL_CLOSED"


def is_headless_desk_mode(mode: RuntimeMode = "LIVE") -> bool:
    """Return True when headless/lightweight UI mode is active per dynamic profile or env."""
    return RuntimeProfile.detect(mode=mode).default_headless_ui


def get_duckdb_memory_limit(mode: RuntimeMode = "LIVE") -> str:
    """Resolve dynamic DuckDB memory ceiling string (`'<MB>MB'`)."""
    return RuntimeProfile.detect(mode=mode).duckdb_memory_limit


def get_duckdb_threads(mode: RuntimeMode = "LIVE") -> int:
    """Resolve dynamic DuckDB worker thread count."""
    return RuntimeProfile.detect(mode=mode).duckdb_threads


def get_duckdb_temp_dir(data_root: Path | None = None) -> Path:
    """Return and initialize canonical DuckDB spill directory inside DATA_ROOT."""
    if data_root is not None:
        base = Path(data_root)
        tmp_dir = base if base.name == "duckdb_tmp" else (base / "duckdb_tmp")
    else:
        tmp_dir = app_data_path("duckdb_tmp")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir


def apply_duckdb_runtime_pragmas(
    con: Any,
    *,
    mode: RuntimeMode = "LIVE",
    data_root: Path | None = None,
    profile: Optional[RuntimeProfile] = None,
) -> dict[str, Any]:
    """Apply dynamic memory, thread, insertion-order, and spill PRAGMAs on a DuckDB connection."""
    eff_profile = profile or RuntimeProfile.detect(mode=mode, data_root=data_root)
    mem_limit = eff_profile.duckdb_memory_limit
    threads = eff_profile.duckdb_threads
    max_temp_str = f"{eff_profile.duckdb_max_temp_gb:g}GB"
    tmp_dir = get_duckdb_temp_dir(data_root=data_root)
    safe_mem = mem_limit.replace("'", "''")
    safe_tmp = str(tmp_dir).replace("'", "''")
    safe_max_tmp = max_temp_str.replace("'", "''")

    con.execute(f"SET memory_limit='{safe_mem}'")
    con.execute(f"SET threads={int(threads)}")
    con.execute("SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory='{safe_tmp}'")
    con.execute(f"SET max_temp_directory_size='{safe_max_tmp}'")
    return {
        "mode": eff_profile.mode,
        "memory_limit": mem_limit,
        "memory_limit_mb": eff_profile.duckdb_memory_limit_mb,
        "threads": threads,
        "preserve_insertion_order": False,
        "temp_directory": str(tmp_dir),
        "max_temp_directory_size": max_temp_str,
    }


def classify_memory_pressure(
    system_ram_pct: float,
    process_rss_mb: float,
    profile: RuntimeProfile,
) -> tuple[str, bool]:
    """
    Single source of truth for memory pressure classification.
    Both `pressure_level` and `high_pressure_warning` derive strictly from
    the same `RuntimeProfile` thresholds (`ram_warn_pct`, `process_rss_warn_mb`).
    """
    sys_pct = float(system_ram_pct)
    rss_mb = float(process_rss_mb)
    if (sys_pct > profile.ram_warn_pct) or (rss_mb > profile.process_rss_warn_mb):
        return "CRITICAL", True
    if (sys_pct >= (profile.ram_warn_pct * 0.90)) or (
        rss_mb >= (profile.process_rss_warn_mb * 0.75)
    ):
        return "MODERATE", False
    return "NORMAL", False


def get_memory_pressure_snapshot(
    *,
    mode: RuntimeMode = "LIVE",
    data_root: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Collect current process RSS MB, host RAM %, and dynamic RuntimeProfile budgets."""
    profile = RuntimeProfile.detect(mode=mode, data_root=data_root)
    tmp_dir = str(get_duckdb_temp_dir(data_root=data_root))
    try:
        from engine.memory_guard import get_memory_status

        st = get_memory_status(force=force, stale_ok=not force)
        sys_pct = round(float(st.used_ram_pct), 2)
        rss_mb = round(float(st.process_rss_mb), 2)
        pressure_level, high_warn = classify_memory_pressure(sys_pct, rss_mb, profile)
        return {
            "telemetry_source": "engine.memory_guard",
            "process_rss_mb": rss_mb,
            "system_total_mb": round(float(st.total_ram_mb), 1),
            "system_available_mb": round(float(st.available_ram_mb), 1),
            "system_ram_pct": sys_pct,
            "warning_threshold_pct": profile.ram_warn_pct,
            "process_rss_warn_mb": profile.process_rss_warn_mb,
            "high_pressure_warning": high_warn,
            "pressure_level": pressure_level,
            "headless_desk_mode": profile.default_headless_ui,
            "duckdb_memory_limit": profile.duckdb_memory_limit,
            "duckdb_memory_limit_mb": profile.duckdb_memory_limit_mb,
            "duckdb_threads": profile.duckdb_threads,
            "duckdb_max_temp_gb": profile.duckdb_max_temp_gb,
            "duckdb_temp_dir": tmp_dir,
            "disk_free_gb": profile.disk_free_gb,
            "min_free_disk_gb": profile.min_free_disk_gb,
            "runtime_profile": profile.to_summary_dict(process_rss_mb=rss_mb),
        }
    except Exception as exc:
        logger.debug("[runtime_profile] Memory status telemetry fallback: %s", exc)
        return {
            "telemetry_source": "UNAVAILABLE",
            "process_rss_mb": None,
            "system_total_mb": None,
            "system_available_mb": None,
            "system_ram_pct": None,
            "warning_threshold_pct": profile.ram_warn_pct,
            "process_rss_warn_mb": profile.process_rss_warn_mb,
            "high_pressure_warning": False,
            "pressure_level": "UNKNOWN",
            "headless_desk_mode": profile.default_headless_ui,
            "duckdb_memory_limit": profile.duckdb_memory_limit,
            "duckdb_memory_limit_mb": profile.duckdb_memory_limit_mb,
            "duckdb_threads": profile.duckdb_threads,
            "duckdb_max_temp_gb": profile.duckdb_max_temp_gb,
            "duckdb_temp_dir": tmp_dir,
            "disk_free_gb": profile.disk_free_gb,
            "min_free_disk_gb": profile.min_free_disk_gb,
            "runtime_profile": profile.to_summary_dict(process_rss_mb=None),
        }


def get_process_role() -> ProcessRole:
    """Return active process role (`all`, `control`, or `compute`) from `CHANAKYA_PROCESS_ROLE`."""
    raw = str(os.environ.get("CHANAKYA_PROCESS_ROLE", "all") or "all").strip().lower()
    if raw in ("all", "control", "compute"):
        return raw  # type: ignore[return-value]
    logger.warning(
        "[runtime_profile] Invalid CHANAKYA_PROCESS_ROLE=%r; falling back to 'all'",
        raw,
    )
    return "all"


def should_run_control_plane() -> bool:
    """Return True when this process serves FastAPI/WS/SSE control-plane duties."""
    return get_process_role() in ("all", "control")


def should_run_compute_plane() -> bool:
    """Return True when this process executes scanner, backfill, and OMS worker duties."""
    return get_process_role() in ("all", "compute")


def is_broker_ws_delegated_to_compute() -> bool:
    """Return True when control plane delegates broker WebSocket/TBT ownership to compute."""
    return get_process_role() == "control"


def check_host_readiness(
    *,
    min_free_ram_gb: float = 3.0,
    min_free_disk_gb: float = 20.0,
    data_root: Path | None = None,
) -> dict[str, Any]:
    """Portable pre-session host check (AC power, free RAM, free disk, CPU topology)."""
    profile = RuntimeProfile.detect(mode="LIVE", data_root=data_root)
    free_ram_gb: Optional[float] = None
    on_ac_power: Optional[bool] = None
    battery_pct: Optional[float] = None
    ps = _import_psutil()
    if ps is not None:
        try:
            vm = ps.virtual_memory()
            free_ram_gb = round(float(vm.available) / (1024**3), 2)
        except Exception as exc_vm:
            logger.debug("[runtime_profile] Host readiness RAM probe skipped: %s", exc_vm)
        try:
            bat = ps.sensors_battery()
            if bat is not None:
                on_ac_power = bool(bat.power_plugged)
                battery_pct = round(float(bat.percent), 1)
        except Exception as exc_bat:
            logger.debug("[runtime_profile] Host readiness battery probe skipped: %s", exc_bat)

    warnings: list[str] = []
    if free_ram_gb is not None and free_ram_gb < float(min_free_ram_gb):
        warnings.append(f"LOW_FREE_RAM: {free_ram_gb:.2f} GB < {min_free_ram_gb:.1f} GB")
    if profile.disk_free_gb < float(min_free_disk_gb):
        warnings.append(f"LOW_FREE_DISK: {profile.disk_free_gb:.1f} GB < {min_free_disk_gb:.1f} GB")
    if on_ac_power is False and (battery_pct is None or battery_pct < 50.0):
        warnings.append(f"ON_BATTERY: {battery_pct}% (plug in AC to avoid sleep/throttle)")
    return {
        "ok": len(warnings) == 0,
        "warnings": warnings,
        "os_name": profile.os_name,
        "total_ram_gb": profile.total_ram_gb,
        "free_ram_gb": free_ram_gb,
        "combined_rss_warn_mb": profile.combined_rss_warn_mb,
        "physical_cores": profile.physical_cores,
        "logical_cpus": profile.logical_cpus,
        "disk_free_gb": profile.disk_free_gb,
        "on_ac_power": on_ac_power,
        "battery_pct": battery_pct,
    }
