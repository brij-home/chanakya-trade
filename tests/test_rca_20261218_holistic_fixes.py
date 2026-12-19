"""Regression tests for 2026-12-18 RCA holistic fixes."""

from __future__ import annotations

import threading
from unittest.mock import patch


def test_control_role_delegates_fyers_sockets(monkeypatch):
    from brokers.fyers import FyersAPI
    from config.runtime_profile import is_broker_ws_delegated_to_compute
    from market.fyers_order_stream import fyers_order_stream
    from market.fyers_tbt_manager import fyers_tbt_manager
    from market.websocket import ws_manager

    monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "control")
    assert is_broker_ws_delegated_to_compute() is True

    api = FyersAPI(app_id="app-100", secret_key="sec")
    with (
        patch("market.websocket.ws_manager") as mock_ws,
        patch("market.fyers_order_stream.fyers_order_stream") as mock_ord,
        patch("market.fyers_tbt_manager.fyers_tbt_manager") as mock_tbt,
    ):
        api._notify_sockets_token_updated("tok-123")
        mock_ws.update_token.assert_not_called()
        mock_tbt.update_token.assert_not_called()
        mock_ord.update_token.assert_not_called()

    # Defense-in-depth: direct .start() calls in control role must not connect
    with patch.object(ws_manager, "_connect") as mock_ws_conn:
        ws_manager.start("tok-123", "app-100")
        mock_ws_conn.assert_not_called()
    with patch.object(fyers_tbt_manager, "_connect") as mock_tbt_conn:
        fyers_tbt_manager.start("tok-123", "app-100")
        mock_tbt_conn.assert_not_called()
    with patch.object(fyers_order_stream, "_connect") as mock_ord_conn:
        fyers_order_stream.start("tok-123", "app-100")
        mock_ord_conn.assert_not_called()


def test_compute_telemetry_collect_tbt_releases_depth_lock_before_quote():
    from engine.compute_telemetry import _collect_tbt_snapshot
    from market.fyers_tbt_manager import fyers_tbt_manager

    orig_cache = dict(fyers_tbt_manager._depth_cache)
    lock_states: list[bool] = []

    def _fake_get_quote(syms, **_kwargs):
        # _depth_lock must NOT be held while calling market.quotes.get_quote
        acq = fyers_tbt_manager._depth_lock.acquire(blocking=False)
        lock_states.append(acq)
        if acq:
            fyers_tbt_manager._depth_lock.release()
        return {}

    try:
        with fyers_tbt_manager._depth_lock:
            fyers_tbt_manager._depth_cache["NSE:NIFTY26DECFUT"] = {
                "bids": [],
                "asks": [],
                "ltp": None,
            }
        with (
            patch.object(
                fyers_tbt_manager, "get_active_slots_status", return_value={"active_total": 1}
            ),
            patch("market.quotes.get_quote", side_effect=_fake_get_quote),
        ):
            status, books = _collect_tbt_snapshot()
        assert status == {"active_total": 1}
        assert "NSE:NIFTY26DECFUT" in books
        assert lock_states == [True]
    finally:
        with fyers_tbt_manager._depth_lock:
            fyers_tbt_manager._depth_cache.clear()
            fyers_tbt_manager._depth_cache.update(orig_cache)


def test_health_hub_status_diagnostics_surfaces_compute_queue_and_tbt_429():
    from web.services.health_hub_service import _build_status_diagnostics

    base_cb = {"state": "CLOSED"}
    base_prov = {"overall_health": "HEALTHY", "providers": {}}
    base_rg = {"status": "HEALTHY"}
    base_slo = {"overall_status": "OK", "journeys": {}}

    status, diags, _ = _build_status_diagnostics(
        incidents=[],
        active_counts={"P0": 0, "P1": 0, "P2": 0, "P3": 0},
        cb_diag=base_cb,
        provider_health=base_prov,
        rate_gate_diag=base_rg,
        slo_report=base_slo,
        queue_alerts=[
            {
                "queue_name": "market_event_bus",
                "depth": 16384,
                "capacity": 16384,
                "utilization_pct": 100.0,
                "queue_age_breach": True,
            }
        ],
        compute_stale=True,
        tbt_diag={"pool_status": [{"worker_id": 0, "status": "DEGRADED_429"}]},
    )

    assert status == "DEGRADED"
    codes = {d["code"] for d in diags}
    assert {"COMPUTE_TELEMETRY_STALE", "QUEUE_AGE_BREACH", "TBT_429_DEGRADED"} <= codes


def test_preflight_stale_ok_handles_large_db_without_blocking(monkeypatch, tmp_path):
    import engine.preflight as pf

    pf._last_db_integrity_check = (0.0, [])
    with pf._preflight_cache_lock:
        pf._last_preflight_cache = None

    # Simulate preflight run with stale_ok=True
    rep = pf.run_preflight(verbose=False, stale_ok=True)
    assert rep.healthy is True
    db_check = next((c for c in rep.checks if c.name == "Database Integrity"), None)
    assert db_check is not None
    # Wait briefly if background quickcheck thread started so test leaves no dangling files
    for t in threading.enumerate():
        if t.name == "preflight-db-quickcheck":
            t.join(timeout=2.0)


def test_evaluate_alert_invalidation_catches_expired_spread_leg():
    from types import SimpleNamespace
    from engine.alert_evaluator import evaluate_alert_invalidation

    alert = SimpleNamespace(
        alert_id="aa-test-expired-spread",
        symbol="SENSEX",
        exchange="BFO",
        stage="CONFIRMED",
        is_invalidated=False,
        time_horizon="SWING_SHORT",
        created_at="2026-12-15 19:05:55 IST",
        environment="LIVE",
        is_live=True,
        _force_test_expiry=True,
        metrics={
            "hedged_spread": {
                "legs": [
                    {"symbol": "BSE:SENSEX26D1784500PE"},
                ]
            }
        },
    )
    reason = evaluate_alert_invalidation(alert)
    assert reason is not None
    assert "expired" in reason.lower()


def test_control_role_syncs_alerts_from_wal_when_watermark_changes(monkeypatch):
    from types import SimpleNamespace
    from engine.auto_alert_engine import AutoAlertEngine

    monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "control")
    monkeypatch.setenv("CHANAKYA_FORCE_WAL_SYNC_TEST", "1")

    fake_alert = SimpleNamespace(
        alert_id="aa-wal-sync-test-20261218",
        symbol="NIFTY",
        is_active=True,
        is_invalidated=False,
        metrics={},
    )
    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    eng._lock = threading.RLock()
    eng._alerts = []
    eng._max_buffer = 100
    eng._repository = SimpleNamespace(load=lambda: [fake_alert])
    eng._wal_sync_lock = threading.Lock()
    eng._last_wal_sync_check_mono = 0.0
    eng._last_wal_watermark = None

    with patch(
        "engine.sqlite_store.alert_sqlite_store.get_alerts_watermark",
        return_value=(1, "2026-12-18 10:55:00 IST"),
    ):
        assert eng.sync_from_wal_if_stale(min_interval_sec=0.0) is True
        assert len(eng._alerts) == 1
        assert eng._alerts[0].alert_id == "aa-wal-sync-test-20261218"
        # Same watermark does not reload unnecessarily
        assert eng.sync_from_wal_if_stale(min_interval_sec=0.0) is False


def test_terminal_and_archived_alerts_skip_data_sanity_warning_spam():
    from engine.alert_model import AutoAlert

    runner_exit_alert = AutoAlert(
        alert_id="aa-option-scalp-nifty-20261218",
        alert_type="OPTION_SCALP",
        stage="RUNNER_EXIT",
        symbol="NIFTY26DEC24500CE",
        exchange="NFO",
        direction="BULLISH",
        headline="Runner Exit",
        summary="Completed runner",
        ltp=0.0,
        trigger_level=100.0,
        target_level=150.0,
        stop_loss=0.0,
        confidence=82,
    )
    assert not any(
        e.get("event_type") == "DATA_SANITY_WARNING" for e in (runner_exit_alert.audit_trail or [])
    )

    archived_alert = AutoAlert(
        alert_id="aa-option-scalp-banknifty-20261218",
        alert_type="OPTION_SCALP",
        stage="IGNITED",
        symbol="BANKNIFTY26DEC52000CE",
        exchange="NFO",
        direction="BULLISH",
        headline="Archived Ignited",
        summary="Archived state",
        ltp=0.0,
        trigger_level=200.0,
        target_level=300.0,
        stop_loss=0.0,
        confidence=78,
        is_archived=True,
    )
    assert not any(
        e.get("event_type") == "DATA_SANITY_WARNING" for e in (archived_alert.audit_trail or [])
    )


def test_shadow_evaluator_reloads_when_disk_changes(tmp_path):
    import json
    from engine.shadow_evaluator import ShadowCandidateEvaluator

    path = tmp_path / "shadow_candidates.json"
    path.write_text("[]", encoding="utf-8")
    ev = ShadowCandidateEvaluator(storage_path=path)
    assert len(ev._candidates) == 0

    payload = [
        {
            "candidate_id": "cand-1",
            "symbol": "NIFTY",
            "canonical_symbol": "NIFTY",
            "direction": "BULLISH",
            "alert_type": "SMT_SWEEP",
            "entry_level": 24000.0,
            "stop_loss": 23940.0,
            "target_level": 24120.0,
            "underlying_spot": 24005.0,
            "suppressed_by_gate": "DMI_VETO",
            "suppression_reason": "ADX < 18",
            "session_id": "2026-12-18",
            "recorded_at": "2026-12-18 10:00:00 IST",
            "recorded_ts": 1766032200.0,
            "episode_id": "ep-1",
        }
    ]
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert ev.reload_if_changed_on_disk() is True
    assert len(ev._candidates) == 1
    assert ev._candidates[0].candidate_id == "cand-1"
    assert ev.reload_if_changed_on_disk() is False


def test_enqueue_compute_command_if_delegated_checks_role(monkeypatch):
    from engine.compute_telemetry import enqueue_compute_command_if_delegated

    monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "compute")
    assert enqueue_compute_command_if_delegated("ws_cleanse") is False

    monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "control")
    with patch("engine.compute_telemetry.enqueue_compute_command", return_value=True) as mock_enq:
        assert enqueue_compute_command_if_delegated("ws_cleanse", {"a": 1}) is True
        mock_enq.assert_called_once_with("ws_cleanse", {"a": 1})


def test_compute_command_queue_executes_ws_fyers_and_alert_actions(tmp_path):
    from types import SimpleNamespace
    from engine import compute_telemetry as ct

    cmd_file = tmp_path / "compute_commands.json"
    fake_target = SimpleNamespace(metrics={}, confidence=70)

    def _fake_rescrutiny(aid, *, scrutiny=None, confidence=None):
        if aid != "a1":
            return False
        if isinstance(scrutiny, dict):
            fake_target.metrics["scrutiny"] = dict(scrutiny)
        if confidence is not None:
            fake_target.confidence = int(confidence)
        return True

    fake_engine = SimpleNamespace(
        invalidate_alert_by_id=lambda *a, **kw: None,
        archive_alert_by_id=lambda *a, **kw: None,
        record_manual_telegram_dispatch=lambda *a, **kw: True,
        apply_rescrutiny_result=_fake_rescrutiny,
    )
    fake_sub_mgr = SimpleNamespace(
        cleanse_expired_derivatives=lambda **kw: [],
        revolve_active_derivatives=lambda **kw: {},
        recalibrate_capacity=lambda: None,
        get_diagnostics=lambda: {"total_subscribed": 0, "utilization_pct": 0.0},
    )
    fake_ws = SimpleNamespace(cleanse_stale_ticks=lambda: 0)
    fake_gate = SimpleNamespace(
        plan="PRIME",
        _max_per_sec=8,
        _max_per_min=360,
        _max_per_day=480000,
        quotes_chunk_size=1000,
        data_socket_symbols=5000,
        tbt_socket_symbols=15,
        recalibrate=lambda plan="PRIME": None,
        reset_daily_quota=lambda requests=0: None,
    )
    fake_cb = SimpleNamespace(reset=lambda: None, state=SimpleNamespace(value="CLOSED"))

    with (
        patch.object(ct, "compute_commands_path", return_value=cmd_file),
        patch("engine.auto_alert_engine.auto_alert_engine", fake_engine),
        patch(
            "market.ws_subscription_manager.get_ws_subscription_manager", return_value=fake_sub_mgr
        ),
        patch("market.websocket.ws_manager", fake_ws),
        patch("market.fyers_rate_gate.get_fyers_rate_gate", return_value=fake_gate),
        patch("market.fyers_circuit_breaker.get_fyers_circuit_breaker", return_value=fake_cb),
        patch.object(fake_engine, "invalidate_alert_by_id") as mock_inv,
    ):
        ct.enqueue_compute_command("ws_cleanse")
        ct.enqueue_compute_command("ws_revolve", {"drift_pct": 1.2})
        ct.enqueue_compute_command("fyers_recalibrate", {"plan": "PRIME", "reset_exhaustion": True})
        ct.enqueue_compute_command("alert_invalidate", {"alert_id": "a1", "reason": "Manual test"})
        ct.enqueue_compute_command("alert_archive", {"alert_id": "a1", "archive": True})
        ct.enqueue_compute_command(
            "alert_rescrutiny",
            {"alert_id": "a1", "scrutiny": {"status": "APPROVED", "score": 88}, "confidence": 88},
        )
        ct.enqueue_compute_command("alert_telegram_sent", {"alert_id": "a1", "chat_id": "c1"})

        ran = ct.drain_and_execute_compute_commands()
        assert ran == 7
        mock_inv.assert_called_once_with("a1", reason="Manual test", dispatch=False)
        assert fake_target.confidence == 88
        assert fake_target.metrics["scrutiny"]["status"] == "APPROVED"


def test_telemetry_sync_events_from_disk_tails_compute_events(tmp_path, monkeypatch):
    import json
    from engine import telemetry

    events_file = tmp_path / "events.jsonl"
    monkeypatch.setenv("CHANAKYA_FORCE_TELEMETRY_DISK_SYNC_TEST", "1")
    with patch.object(telemetry, "_get_telemetry_file", return_value=events_file):
        telemetry.clear_telemetry()
        # Simulate Compute appending a P1 error after boot
        ev_line = json.dumps(
            {
                "event_type": "EXCEPTION",
                "component": "ComputeTestWorker",
                "action_taken": "LOG_RECORDED",
                "reason": "Simulated Compute error visible in OpsDeck",
                "timestamp": "2099-01-01T00:00:00+00:00",
                "details": {},
                "severity": "ERROR",
                "incident_id": "INC-TEST-1",
                "priority": "P1",
            }
        )
        events_file.write_text(ev_line + "\n", encoding="utf-8")

        added = telemetry.sync_events_from_disk(min_interval_sec=0.0)
        assert added == 1
        totals, active, listed = telemetry.get_health_incidents_snapshot(
            since_timestamp="2099-01-01T00:00:00+00:00"
        )
        assert totals["P1"] == 1
        assert len(listed) == 1
        assert listed[0]["component"] == "ComputeTestWorker"
        # Calling again with no new disk bytes adds 0 and does not duplicate
        assert telemetry.sync_events_from_disk(min_interval_sec=0.0) == 0
        telemetry.clear_telemetry()


def test_health_hub_since_today_filters_to_ist_midnight():
    import asyncio
    import json
    from datetime import datetime, timezone
    from config.constants import IST
    from web.services.health_hub_service import build_health_hub_response

    captured_since: list[str | None] = []

    def _fake_snapshot(
        limit=100, priority=None, component=None, since_timestamp=None, active_window_minutes=15
    ):
        captured_since.append(since_timestamp)
        return ({"P0": 0, "P1": 0, "P2": 1, "P3": 0}, {"P0": 0, "P1": 0, "P2": 1, "P3": 0}, [])

    expected_since = (
        datetime.now(IST)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
        .isoformat()
    )
    with patch("engine.telemetry.get_health_incidents_snapshot", side_effect=_fake_snapshot):
        resp = asyncio.run(build_health_hub_response(request=None, since_today=True))
    assert resp.status_code == 200
    assert json.loads(resp.body.decode())["overall_status"] in ("HEALTHY", "DEGRADED", "CRITICAL")
    assert len(captured_since) == 1
    assert captured_since[0] is not None
    # Prefix down to minute matches exact IST midnight UTC conversion
    assert captured_since[0][:16] == expected_since[:16]


def test_normalize_flattrade_ws_state_marks_eod_standby():
    from engine.compute_telemetry import normalize_flattrade_ws_state

    with patch("market.calendar.is_market_open", return_value=False):
        assert normalize_flattrade_ws_state(True, "DEGRADED") == "STANDBY_EOD"
    with patch("market.calendar.is_market_open", return_value=True):
        assert normalize_flattrade_ws_state(True, "DEGRADED") == "DEGRADED"
    assert normalize_flattrade_ws_state(False, "DEGRADED") == "DEGRADED"


def test_health_hub_bridges_compute_ws_diagnostics_and_flattrade_eod():
    import asyncio
    import json
    from web.services.health_hub_service import build_health_hub_response

    fake_compute = {
        "pid": 99999,
        "age_sec": 0.5,
        "ws_diagnostics": {
            "total_subscribed": 229,
            "max_capacity": 4999,
            "by_purpose": {"OPTION_GRID": 204, "INDEX": 13},
        },
        "flattrade_ws": {
            "connected": True,
            "state": "DEGRADED",
            "subscriptions_count": 8,
            "depth_subscriptions_count": 0,
        },
    }
    with (
        patch("config.runtime_profile.get_process_role", return_value="control"),
        patch("engine.compute_telemetry.read_fresh_compute_telemetry", return_value=fake_compute),
        patch("market.calendar.is_market_open", return_value=False),
    ):
        resp = asyncio.run(build_health_hub_response(request=None, since_today=True))
    body = json.loads(resp.body.decode())
    assert body["websocket"]["total_subscribed"] == 229
    assert body["websocket"]["telemetry_source"] == "SPLIT_COMPUTE"
    assert body["flattrade"]["websocket"]["state"] == "STANDBY_EOD"


def test_websocket_dns_error_applies_exponential_backoff_and_resets():
    from market.websocket import WebSocketManager

    client = WebSocketManager(lite_mode=True)
    client._running = True
    client._connected = False
    client._access_token = "tok"

    assert client._consecutive_net_failures == 0
    client._on_error("[Errno 11001] getaddrinfo failed - goodbye")
    assert client._consecutive_net_failures == 1

    captured_delays: list[float] = []

    class _DummyThread:
        def __init__(self, target=None, daemon=None, name=None):
            self._alive = False

        def start(self):
            captured_delays.append(1.0)

        def is_alive(self):
            return self._alive

    with (
        patch.object(client, "_is_any_market_or_preopen_active", return_value=True),
        patch("market.websocket.threading.Thread", _DummyThread),
        patch("market.websocket.logger") as mock_log,
    ):
        client._schedule_proactive_reconnect()
        assert client._is_reconnecting is True
        info_msg = mock_log.info.call_args[0][0]
        assert "6.0s" in info_msg

        client._is_reconnecting = False
        client._on_error("[Errno 11001] getaddrinfo failed")
        assert client._consecutive_net_failures == 2
        client._schedule_proactive_reconnect()
        info_msg2 = mock_log.info.call_args[0][0]
        assert "12.0s" in info_msg2

    client._on_message([])
    assert client._consecutive_net_failures == 0


def test_websocket_evening_mcx_uses_30s_zombie_threshold():
    import time
    from market.websocket import WebSocketManager

    client = WebSocketManager(lite_mode=True)
    client._running = True
    client._connected = True
    client._access_token = "tok"
    client._subscribed = {"MCX:CRUDEOIL26DECFUT", "NSE:NIFTY26DEC25700CE"}
    client._last_packet_at = time.time() - 20.0

    def _mcx_only(exch="NSE", **_kw):
        return str(exch).upper() == "MCX"

    with (
        patch("market.calendar.is_market_open", side_effect=_mcx_only),
        patch("market.calendar.is_trading_day", return_value=True),
    ):
        # 20s silence during MCX-only evening stays under 30s threshold -> healthy
        assert client._check_connection_health() is True

    def _nse_active(exch="NSE", **_kw):
        return str(exch).upper() in ("NSE", "NFO")

    with (
        patch("market.calendar.is_market_open", side_effect=_nse_active),
        patch("market.calendar.is_trading_day", return_value=True),
        patch.object(client, "_schedule_proactive_reconnect") as mock_recon,
    ):
        # 20s silence during peak NSE/NFO trips 15s threshold -> reconnect
        assert client._check_connection_health() is False
        mock_recon.assert_called_once_with(delay_sec=1.0)


def test_compute_vix_regime_scalar_strip_prefix_and_mcx_winter_close():
    from datetime import datetime
    from analysis.dmi_filter import compute_vix_regime_scalar
    from config.constants import IST
    from engine.quality_gate import is_mcx_active_session_window
    from market.instruments import strip_exchange_prefix

    assert compute_vix_regime_scalar(None) == 1.0
    assert compute_vix_regime_scalar(0.0) == 1.0
    assert compute_vix_regime_scalar(15.0) == 1.0
    assert round(compute_vix_regime_scalar(60.0), 4) == 2.0
    assert compute_vix_regime_scalar(5.0) == 0.75

    assert strip_exchange_prefix("nse:nifty26dec25700ce") == "NIFTY26DEC25700CE"
    assert strip_exchange_prefix("BFO:SENSEX26DEC84000PE") == "SENSEX26DEC84000PE"
    assert strip_exchange_prefix("MCX:CRUDEOIL26DECFUT") == "CRUDEOIL26DECFUT"

    # Winter MCX runs until 23:55 IST (23:45 on Friday Dec 18 must be active)
    assert is_mcx_active_session_window(datetime(2026, 12, 18, 23, 45, tzinfo=IST)) is True


def test_split_plane_alert_mutation_parity_in_control_role(monkeypatch):
    from types import SimpleNamespace
    from engine.auto_alert_engine import AutoAlertEngine

    monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "control")
    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    eng._lock = threading.RLock()
    eng._directional_quarantine = {}
    eng._alerts = [
        SimpleNamespace(
            alert_id="aa-parity-1",
            symbol="NIFTY",
            exchange="NFO",
            alert_type="INDEX_MICRO_SCALP",
            direction="BULLISH",
            stage="IGNITED",
            is_live=True,
            environment="LIVE",
            is_invalidated=False,
            is_archived=False,
            ltp=150.0,
            confidence=85,
            achieved_milestones=[],
            dispatched_channels=[],
            metrics={},
        )
    ]
    eng._active_by_id = {"aa-parity-1": eng._alerts[0]}
    eng._active_by_symbol = {}
    eng._active_by_underlying = {}
    eng._save = lambda: None
    eng._dispatch = lambda a: None
    eng._get_alert_by_id_unlocked = lambda aid: eng._active_by_id.get(aid)
    eng._clean_sym = lambda s: s

    with patch("engine.compute_telemetry.enqueue_compute_command", return_value=True) as mock_enq:
        assert eng.record_manual_telegram_dispatch("aa-parity-1", chat_id="c1") is True
        assert eng.archive_alert_by_id("aa-parity-1", archive=True, reason="Clean") is not None
        assert eng.invalidate_alert_by_id("aa-parity-1", reason="Test", dispatch=False) is not None
        actions = [c.args[0] for c in mock_enq.call_args_list]
        assert actions == ["alert_telegram_sent", "alert_archive", "alert_invalidate"]
