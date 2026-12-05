"""Phase A tests: local laptop 8 GB runtime profile, split-tunnel TX proxy & power supervisor."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from config.constants import IST_ZONE
from config.runtime_profile import (
    RuntimeProfile,
    get_memory_pressure_snapshot,
    is_new_entries_paused,
    set_new_entries_paused,
)
from engine.pretrade import validate_pretrade
from market.compliance import verify_egress_static_ip
import scripts.local_supervisor as sup
from storage.market_lake import DuckDBMarketLake
from web.api import app


def test_runtime_profile_duckdb_limits_headless_and_memory_telemetry(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_a_data"))
    monkeypatch.setenv("CHANAKYA_HEADLESS_DESK", "1")
    expected_profile = RuntimeProfile.detect(mode="LIVE", data_root=tmp_path / "p_a_lake")
    lake = DuckDBMarketLake(base_dir=tmp_path / "p_a_lake", mode="LIVE")
    con = lake._open_duckdb()
    try:
        threads_val = con.execute("SELECT current_setting('threads')").fetchone()[0]
        temp_val = str(con.execute("SELECT current_setting('temp_directory')").fetchone()[0])
        mem_val = str(con.execute("SELECT current_setting('memory_limit')").fetchone()[0])
        preserve_val = con.execute("SELECT current_setting('preserve_insertion_order')").fetchone()[
            0
        ]
        assert int(threads_val) == expected_profile.duckdb_threads
        assert preserve_val is False
        assert "duckdb_tmp" in temp_val
        assert any(u in mem_val.upper() for u in ("MIB", "MB", "GIB", "GB"))
    finally:
        con.close()

    from engine.memory_guard import MemoryStatus

    with patch(
        "engine.memory_guard.get_memory_status",
        return_value=MemoryStatus(
            total_ram_mb=8192.0,
            available_ram_mb=1024.0,
            used_ram_pct=86.5,
            process_rss_mb=320.0,
            pressure_level="CRITICAL",
            recommendation="High RAM pressure",
        ),
    ):
        snap = get_memory_pressure_snapshot()
        assert snap["headless_desk_mode"] is True
        assert snap["system_ram_pct"] == 86.5
        assert snap["high_pressure_warning"] is True

    client = TestClient(app, raise_server_exceptions=False)
    res = client.get("/api/system/telemetry-red")
    assert res.status_code == 200
    body = res.json()
    assert "memory_pressure" in body
    assert "runtime_profile" in body
    assert body["memory_pressure"]["headless_desk_mode"] is True
    assert (
        body["memory_pressure"]["duckdb_memory_limit_mb"] == expected_profile.duckdb_memory_limit_mb
    )
    assert body["memory_pressure"]["duckdb_threads"] == expected_profile.duckdb_threads
    assert body["runtime_profile"]["duckdb_mem_limit_mb"] == expected_profile.duckdb_memory_limit_mb
    assert body["runtime_profile"]["mode"] == "LIVE"


def test_fyers_split_tunnel_order_proxy_enforces_sync_tx_client(monkeypatch):
    from brokers.fyers import FyersAPI

    monkeypatch.setenv("FYERS_ORDER_PROXY_URL", "socks5h://127.0.0.1:1080")
    created_calls: list[dict] = []

    class _FakeSession:
        def __init__(self):
            self.proxies = {}
            self.trust_env = True

    class _FakeService:
        def __init__(self):
            self.session = _FakeSession()
            self.error_resp = {"s": "error"}

        def get_call(self, *a, **kw):
            return {}

        def post_call(self, *a, **kw):
            return {}

        def delete_call(self, *a, **kw):
            return {}

        def patch_call(self, *a, **kw):
            return {}

    def _fake_fyers_model(
        *, is_async=False, log_path=None, client_id="", token="", log_level="ERROR"
    ):
        created_calls.append({"is_async": is_async, "client_id": client_id, "token": token})
        obj = SimpleNamespace(service=_FakeService())
        return obj

    fake_sdk = SimpleNamespace(FyersModel=_fake_fyers_model)
    monkeypatch.setattr("brokers.fyers._get_sdk", lambda: fake_sdk)
    monkeypatch.setattr("brokers.fyers.FyersAPI._load_token", lambda self: None)

    brk = FyersAPI(app_id="TESTAPP-200", secret_key="sec", fy_id="FY001")
    brk._access_token = "tok-123"
    brk._token_ts = 9999999999.0

    data_client = brk._get_fyers()
    order_client = brk._get_order_fyers()

    assert data_client is not order_client
    assert data_client.service.session.proxies == {}
    assert order_client.service.session.proxies == {
        "http": "socks5h://127.0.0.1:1080",
        "https": "socks5h://127.0.0.1:1080",
    }
    assert order_client.service.session.trust_env is False
    assert created_calls[-1]["is_async"] is False


def test_compliance_static_ip_with_backup_and_split_tunnel_proxy(monkeypatch):
    monkeypatch.setenv("FYERS_ORDER_PROXY_URL", "http://13.200.10.20:3128")
    monkeypatch.setenv("FYERS_STATIC_IP", "13.200.10.20")
    monkeypatch.setenv("FYERS_BACKUP_STATIC_IP", "13.200.10.21")

    captured_kwargs: list[dict] = []

    class _FakeClient:
        def __init__(self, **kwargs):
            captured_kwargs.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            return SimpleNamespace(text="13.200.10.21\n", raise_for_status=lambda: None)

    with patch("httpx.Client", side_effect=lambda **kw: _FakeClient(**kw)):
        res_backup = verify_egress_static_ip(trading_mode="EXECUTE")
    assert res_backup.passed is True
    assert res_backup.status == "PASS"
    assert res_backup.details["matched_ip_role"] == "BACKUP"
    assert res_backup.details["egress_transport"] == "SPLIT_TUNNEL_PROXY"
    assert captured_kwargs[0]["proxy"] == "http://13.200.10.20:3128"
    assert captured_kwargs[0]["trust_env"] is False

    # Mismatch permits SHADOW/SIMULATE (WARN) while blocking EXECUTE/LIVE (FAIL)
    res_shadow = verify_egress_static_ip(
        configured_ip="13.200.10.20",
        fetcher=lambda: "49.36.1.2",
        trading_mode="SIMULATE",
    )
    assert res_shadow.passed is True
    assert res_shadow.status == "WARN"

    res_live = verify_egress_static_ip(
        configured_ip="13.200.10.20",
        fetcher=lambda: "49.36.1.2",
        trading_mode="EXECUTE",
    )
    assert res_live.passed is False
    assert res_live.status == "FAIL"


def test_windows_wake_lock_battery_power_guard_and_crash_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_a_sup"))
    assert sup.is_market_wake_window(datetime(2026, 12, 7, 9, 30, tzinfo=IST_ZONE)) is True
    assert sup.is_market_wake_window(datetime(2026, 12, 7, 16, 10, tzinfo=IST_ZONE)) is False
    assert sup.is_market_wake_window(datetime(2026, 12, 5, 11, 0, tzinfo=IST_ZONE)) is False

    exec_flags: list[int] = []
    assert (
        sup.apply_windows_wake_lock(
            True, execution_state_fn=lambda f: exec_flags.append(f) or 1, platform_name="win32"
        )
        is True
    )
    assert exec_flags[-1] == (sup.ES_CONTINUOUS | sup.ES_SYSTEM_REQUIRED)
    sup.apply_windows_wake_lock(
        False, execution_state_fn=lambda f: exec_flags.append(f) or 1, platform_name="win32"
    )
    assert exec_flags[-1] == sup.ES_CONTINUOUS

    # Battery < 25% & unplugged -> pauses new entries, alerts, while allowing protective exits & SL
    alerts: list[str] = []
    low_bat = sup.evaluate_battery_power_guard(
        battery_reader=lambda: SimpleNamespace(power_plugged=False, percent=22.0),
        alert_fn=alerts.append,
    )
    assert low_bat["status"] == "LOW_BATTERY_PAUSED"
    assert low_bat["entry_paused"] is True
    assert len(alerts) == 1
    assert is_new_entries_paused()[0] is True

    # New BUY entry is blocked by power_entry_pause
    pre_buy = validate_pretrade(
        symbol="RELIANCE",
        side="BUY",
        quantity=10,
        order_type="LIMIT",
        price=1300.0,
        segment="EQ",
        ltp=1300.0,
        skip_session_check=True,
        available_cash=50_000.0,
    )
    assert pre_buy.is_eligible is False
    assert pre_buy.gate_results["power_entry_pause"].passed is False

    # Closing SELL exit & SL remain permitted!
    pre_exit = validate_pretrade(
        symbol="RELIANCE",
        side="SELL",
        quantity=10,
        order_type="LIMIT",
        price=1300.0,
        segment="EQ",
        ltp=1300.0,
        held_quantity=10,
        skip_session_check=True,
        available_cash=50_000.0,
    )
    assert pre_exit.gate_results["power_entry_pause"].passed is True

    # AC power restored -> pause clears cleanly
    restored = sup.evaluate_battery_power_guard(
        battery_reader=lambda: SimpleNamespace(power_plugged=True, percent=24.0),
        alert_fn=alerts.append,
    )
    assert restored["entry_paused"] is False
    assert is_new_entries_paused()[0] is False
    set_new_entries_paused(False, reason="test cleanup", actor="TEST")

    # Watchdog crash recovery executes on unexpected FastAPI crash
    assert sup.compute_restart_backoff(1) == 2.0
    assert sup.compute_restart_backoff(3) == 8.0
    assert sup.compute_restart_backoff(10) == 60.0

    rec_mock = MagicMock(return_value={"sync": {}, "recovery": {}})
    proc_mock = MagicMock()
    proc_mock.pid = 99999
    proc_mock.poll.return_value = 1

    watchdog = sup.SupervisorWatchdog(headless=True, poll_interval_sec=1.0)
    assert watchdog.build_server_env()["HEADLESS_DESK_MODE"] == "1"
    with (
        patch("subprocess.Popen", return_value=proc_mock),
        patch("scripts.local_supervisor.run_post_crash_recovery", rec_mock),
        patch("scripts.local_supervisor.apply_windows_wake_lock", return_value=True),
        patch(
            "scripts.local_supervisor.evaluate_battery_power_guard", return_value={"status": "OK"}
        ),
    ):
        rc = watchdog.run_forever(max_restarts=1)
    assert rc == 1
    assert rec_mock.call_count == 1
