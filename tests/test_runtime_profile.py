"""Dynamic RuntimeProfile tests across 4 mocked host classes, guards, subsystems, and env overrides."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import pandas as pd
import pyarrow.parquet as pq
import pytest

import config.runtime_profile as rp
from config.runtime_profile import RuntimeProfile
from scripts.local_supervisor import SupervisorWatchdog
from storage.market_lake import DuckDBMarketLake
from web.api import app


def _clear_runtime_overrides(monkeypatch) -> None:
    for key in (
        "CHANAKYA_RUNTIME_MODE",
        "CHANAKYA_DUCKDB_MEM_MB",
        "CHANAKYA_DUCKDB_MEMORY_LIMIT",
        "CHANAKYA_DUCKDB_THREADS",
        "CHANAKYA_DUCKDB_MAX_TEMP_GB",
        "CHANAKYA_MIN_FREE_DISK_GB",
        "CHANAKYA_LGBM_N_JOBS",
        "CHANAKYA_LGBM_DEVICE_TYPE",
        "CHANAKYA_RAM_WARN_PCT",
        "CHANAKYA_PROCESS_RSS_WARN_MB",
        "CHANAKYA_HEADLESS_DESK",
        "HEADLESS_DESK_MODE",
        "CHANAKYA_BATTERY_WATCHDOG",
        "CHANAKYA_WINDOWS_WAKELOCK",
        "CHANAKYA_PYTEST_WORKERS",
        "CHANAKYA_TBT_RETENTION_DAYS",
    ):
        monkeypatch.delenv(key, raising=False)


def _mock_hardware(
    monkeypatch,
    tmp_path,
    *,
    os_name: str,
    host_ram_gb: float,
    physical_cores: int,
    logical_cpus: int,
    disk_total_gb: float,
    disk_free_gb: float,
    has_battery: bool,
    display: str = "",
    cgroup_ram_gb: float | None = None,
) -> None:
    _clear_runtime_overrides(monkeypatch)
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "data_root"))
    if display:
        monkeypatch.setenv("DISPLAY", display)
    else:
        monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    fake_psutil = SimpleNamespace(
        virtual_memory=lambda: SimpleNamespace(total=int(host_ram_gb * (1024**3))),
        cpu_count=lambda logical=True: logical_cpus if logical else physical_cores,
        sensors_battery=(
            (lambda: SimpleNamespace(power_plugged=True, percent=88.0))
            if has_battery
            else (lambda: None)
        ),
    )
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)
    monkeypatch.setattr("platform.system", lambda: os_name)
    monkeypatch.setattr("os.cpu_count", lambda: logical_cpus)
    if hasattr(os, "process_cpu_count"):
        monkeypatch.setattr("os.process_cpu_count", lambda: logical_cpus)
    monkeypatch.setattr(
        "shutil.disk_usage",
        lambda _p: SimpleNamespace(
            total=int(disk_total_gb * (1024**3)),
            used=int((disk_total_gb - disk_free_gb) * (1024**3)),
            free=int(disk_free_gb * (1024**3)),
        ),
    )

    v2_file = tmp_path / "cgroup_v2_memory.max"
    v1_file = tmp_path / "cgroup_v1_memory.limit"
    if cgroup_ram_gb is not None:
        v2_file.write_text(str(int(cgroup_ram_gb * (1024**3))), encoding="utf-8")
    else:
        v2_file.write_text("max", encoding="utf-8")
    monkeypatch.setattr(rp, "_CGROUP_V2_MEM_MAX", v2_file)
    monkeypatch.setattr(rp, "_CGROUP_V1_MEM_LIMIT", v1_file)


def test_profile_linux_docker_4gb_2core_cgroup_capped(tmp_path, monkeypatch):
    # Host has 16 GB physically, Linux cgroup v2 caps container cleanly at 4 GB / 2 cores
    _mock_hardware(
        monkeypatch,
        tmp_path,
        os_name="Linux",
        host_ram_gb=16.0,
        cgroup_ram_gb=4.0,
        physical_cores=2,
        logical_cpus=2,
        disk_total_gb=100.0,
        disk_free_gb=40.0,
        has_battery=False,
        display="",
    )

    live = RuntimeProfile.detect(mode="LIVE", data_root=tmp_path)
    assert live.total_ram_gb == 4.0
    assert live.physical_cores == 2
    assert live.logical_cpus == 2
    assert live.duckdb_memory_limit_mb == 1024
    assert live.duckdb_threads == 1
    assert live.duckdb_max_temp_gb == 8.0
    assert live.min_free_disk_gb == 15.0
    assert live.lgbm_n_jobs == 1
    assert live.lgbm_device_type == "cpu"
    assert live.ram_warn_pct == 85.0
    assert live.process_rss_warn_mb == 1024
    assert live.default_headless_ui is True
    assert live.enable_battery_watchdog is False
    assert live.enable_windows_wakelock is False
    assert live.pytest_workers == 2

    res = RuntimeProfile.detect(mode="RESEARCH", data_root=tmp_path)
    assert res.duckdb_memory_limit_mb == 2048
    assert res.duckdb_threads == 2
    assert res.lgbm_n_jobs == 2

    # Supervisor disables both Windows wake-lock & battery watchdog on Linux Docker VPS
    wake_mock = MagicMock(return_value=1)
    bat_mock = MagicMock()
    sup = SupervisorWatchdog(profile=live, poll_interval_sec=1.0)
    tick = sup.tick_maintenance(wake_fn=wake_mock, battery_reader=bat_mock)
    assert tick["wake_lock_active"] is False
    assert tick["wake_lock_enabled"] is False
    assert tick["battery_watchdog_enabled"] is False
    assert tick["power"]["status"] == "DISABLED_NO_BATTERY"
    assert wake_mock.call_count == 0
    assert bat_mock.call_count == 0


def test_profile_windows_laptop_8gb_4core(tmp_path, monkeypatch):
    _mock_hardware(
        monkeypatch,
        tmp_path,
        os_name="Windows",
        host_ram_gb=8.0,
        physical_cores=4,
        logical_cpus=8,
        disk_total_gb=400.0,
        disk_free_gb=100.0,
        has_battery=True,
    )

    live = RuntimeProfile.detect(mode="LIVE", data_root=tmp_path)
    assert live.duckdb_memory_limit_mb == 2048
    assert live.duckdb_threads == 1
    assert live.duckdb_max_temp_gb == 20.0
    assert live.min_free_disk_gb == 40.0
    assert live.lgbm_n_jobs == 1
    assert live.process_rss_warn_mb == 2048
    assert live.default_headless_ui is True  # < 12 GB triggers headless UI default
    assert live.enable_battery_watchdog is True
    assert live.enable_windows_wakelock is True
    assert live.pytest_workers == 4

    res = RuntimeProfile.detect(mode="RESEARCH", data_root=tmp_path)
    assert res.duckdb_memory_limit_mb == 4096
    assert res.duckdb_threads == 3
    assert res.lgbm_n_jobs == 3


def test_profile_windows_laptop_24gb_12core(tmp_path, monkeypatch):
    _mock_hardware(
        monkeypatch,
        tmp_path,
        os_name="Windows",
        host_ram_gb=24.0,
        physical_cores=12,
        logical_cpus=16,
        disk_total_gb=1000.0,
        disk_free_gb=400.0,
        has_battery=True,
    )

    live = RuntimeProfile.detect(mode="LIVE", data_root=tmp_path)
    assert live.duckdb_memory_limit_mb == 6144
    assert live.duckdb_threads == 4
    assert live.duckdb_max_temp_gb == 50.0
    assert live.min_free_disk_gb == 100.0
    assert live.lgbm_n_jobs == 2
    assert live.process_rss_warn_mb == 6144
    assert live.default_headless_ui is False
    assert live.enable_battery_watchdog is True
    assert live.enable_windows_wakelock is True
    assert live.pytest_workers == 8

    res = RuntimeProfile.detect(mode="RESEARCH", data_root=tmp_path)
    assert res.duckdb_memory_limit_mb == 12288
    assert res.duckdb_threads == 8
    assert res.lgbm_n_jobs == 8


def test_profile_workstation_64gb_16core_linux_desktop(tmp_path, monkeypatch):
    _mock_hardware(
        monkeypatch,
        tmp_path,
        os_name="Linux",
        host_ram_gb=64.0,
        physical_cores=16,
        logical_cpus=32,
        disk_total_gb=2000.0,
        disk_free_gb=500.0,
        has_battery=False,
        display=":0",
    )

    live = RuntimeProfile.detect(mode="LIVE", data_root=tmp_path)
    assert live.duckdb_memory_limit_mb == 8192
    assert live.duckdb_threads == 4
    assert live.duckdb_max_temp_gb == 50.0
    assert live.min_free_disk_gb == 200.0
    assert live.lgbm_n_jobs == 2
    assert live.process_rss_warn_mb == 8192
    assert live.default_headless_ui is False
    assert live.enable_battery_watchdog is False
    assert live.enable_windows_wakelock is False
    assert live.pytest_workers == 8

    res = RuntimeProfile.detect(mode="RESEARCH", data_root=tmp_path)
    assert res.duckdb_memory_limit_mb == 24576
    assert res.duckdb_threads == 10
    assert res.lgbm_n_jobs == 11


def test_chanakya_env_overrides_always_win_and_surface_in_telemetry(tmp_path, monkeypatch):
    _mock_hardware(
        monkeypatch,
        tmp_path,
        os_name="Windows",
        host_ram_gb=24.0,
        physical_cores=12,
        logical_cpus=16,
        disk_total_gb=500.0,
        disk_free_gb=200.0,
        has_battery=True,
    )
    monkeypatch.setenv("CHANAKYA_DUCKDB_MEM_MB", "3072")
    monkeypatch.setenv("CHANAKYA_DUCKDB_THREADS", "6")
    monkeypatch.setenv("CHANAKYA_DUCKDB_MAX_TEMP_GB", "12.5")
    monkeypatch.setenv("CHANAKYA_MIN_FREE_DISK_GB", "22.0")
    monkeypatch.setenv("CHANAKYA_LGBM_N_JOBS", "5")
    monkeypatch.setenv("CHANAKYA_LGBM_DEVICE_TYPE", "cpu")
    monkeypatch.setenv("CHANAKYA_RAM_WARN_PCT", "90.0")
    monkeypatch.setenv("CHANAKYA_PROCESS_RSS_WARN_MB", "4096")
    monkeypatch.setenv("CHANAKYA_HEADLESS_DESK", "true")
    monkeypatch.setenv("CHANAKYA_BATTERY_WATCHDOG", "false")
    monkeypatch.setenv("CHANAKYA_WINDOWS_WAKELOCK", "false")
    monkeypatch.setenv("CHANAKYA_PYTEST_WORKERS", "6")

    prof = RuntimeProfile.detect(mode="LIVE", data_root=tmp_path)
    assert prof.duckdb_memory_limit_mb == 3072
    assert prof.duckdb_threads == 6
    assert prof.duckdb_max_temp_gb == 12.5
    assert prof.min_free_disk_gb == 22.0
    assert prof.lgbm_n_jobs == 5
    assert prof.lgbm_device_type == "cpu"
    assert prof.ram_warn_pct == 90.0
    assert prof.process_rss_warn_mb == 4096
    assert prof.default_headless_ui is True
    assert prof.enable_battery_watchdog is False
    assert prof.enable_windows_wakelock is False
    assert prof.pytest_workers == 6
    assert "CHANAKYA_DUCKDB_MEM_MB" in prof.overrides_active
    assert "CHANAKYA_HEADLESS_DESK" in prof.overrides_active

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/api/system/telemetry-red")
    assert resp.status_code == 200
    rt = resp.json()["runtime_profile"]
    assert rt["duckdb_mem_limit_mb"] == 3072
    assert rt["min_free_disk_gb"] == 22.0
    assert rt["mode"] == "LIVE"
    assert "CHANAKYA_DUCKDB_MEM_MB" in rt["overrides_active"]


def test_market_lake_zstd_disk_guard_tbt_prune_and_meta_model_lgbm_wiring(tmp_path, monkeypatch):
    _mock_hardware(
        monkeypatch,
        tmp_path,
        os_name="Windows",
        host_ram_gb=24.0,
        physical_cores=12,
        logical_cpus=16,
        disk_total_gb=500.0,
        disk_free_gb=120.0,
        has_battery=True,
    )
    lake = DuckDBMarketLake(base_dir=tmp_path / "lake", mode="RESEARCH")

    # 1. Parquet writes must use ZSTD compression
    df = pd.DataFrame(
        {
            "ts": [datetime(2026, 12, 1, 9, 15)],
            "open": [100.0],
            "high": [105.0],
            "low": [99.0],
            "close": [104.0],
            "volume": [1000.0],
        }
    )
    lake.upsert_bars(df, symbol="NIFTY", exchange="NSE", instrument="INDEX", interval="day")
    pq_files = list((tmp_path / "lake").rglob("*.parquet"))
    assert len(pq_files) == 1
    assert pq.ParquetFile(pq_files[0]).metadata.row_group(0).column(0).compression == "ZSTD"

    # 2. TBT raw depth pruning removes old files beyond CHANAKYA_TBT_RETENTION_DAYS
    tbt_dir = tmp_path / "lake" / "tbt_depth" / "2026"
    tbt_dir.mkdir(parents=True, exist_ok=True)
    old_file = tbt_dir / "old_depth.parquet"
    new_file = tbt_dir / "new_depth.parquet"
    old_file.write_bytes(b"old-tbt")
    new_file.write_bytes(b"new-tbt")
    now_utc = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    old_ts = (now_utc - timedelta(days=45)).timestamp()
    new_ts = (now_utc - timedelta(days=5)).timestamp()
    os.utime(old_file, (old_ts, old_ts))
    os.utime(new_file, (new_ts, new_ts))
    monkeypatch.setenv("CHANAKYA_TBT_RETENTION_DAYS", "30")
    prune_res = lake.prune_raw_tbt_depth_files(now=now_utc)
    assert prune_res["retention_days"] == 30
    assert prune_res["pruned_files"] == 1
    assert not old_file.exists()
    assert new_file.exists()

    # 3. Disk headroom guard blocks bulk backfill when disk_free_gb < min_free_disk_gb
    monkeypatch.setenv("CHANAKYA_MIN_FREE_DISK_GB", "200.0")
    df_batch = df.copy()
    df_batch["symbol"] = "NIFTY"
    with pytest.raises(RuntimeError, match="DISK_HEADROOM_LOW"):
        lake.upsert_bars_batch(df_batch, exchange="NSE", instrument="INDEX")

    # 4. MetaModel pulls LGBM n_jobs & device_type dynamically from RuntimeProfile
    _clear_runtime_overrides(monkeypatch)
    monkeypatch.setenv("CHANAKYA_LGBM_N_JOBS", "5")
    from alpha.meta_model import train_lgbm_purged_meta_model
    from engine.meta_labeler import META_FEATURE_NAMES

    records = [
        {
            "trigger_time": f"2026-10-{(i % 28) + 1:02d}T10:00:00+05:30",
            "status": "CLOSED",
            "net_r": 1.4 if i % 2 == 0 else -0.8,
            "features": {k: float((i % 7) * 0.1) for k in META_FEATURE_NAMES},
        }
        for i in range(40)
    ]
    captured_kwargs: list[dict] = []

    class _FakeLGBM:
        def __init__(self, **kwargs):
            captured_kwargs.append(kwargs)

        def fit(self, X, y):
            return self

        def predict_proba(self, X):
            import numpy as np

            return np.column_stack([np.full(len(X), 0.4), np.full(len(X), 0.6)])

    with patch("alpha.meta_model.lgb.LGBMClassifier", _FakeLGBM):
        art = train_lgbm_purged_meta_model(records, min_samples=30, runtime_mode="RESEARCH")
    # Constant 0.6 mock prediction on 50/50 labels has Brier 0.26 > 0.25 so honest status is UNQUALIFIED_NO_EDGE
    assert art.status in ("CALIBRATED", "UNQUALIFIED_NO_EDGE")
    assert len(captured_kwargs) >= 2
    assert all(kw["n_jobs"] == 5 and kw["device_type"] == "cpu" for kw in captured_kwargs)
