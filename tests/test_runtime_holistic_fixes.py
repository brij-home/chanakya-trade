"""Regression tests for holistic runtime fixes (TBT standby, split WS ownership, /ws/stream replay, TZ SSOT)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
from fastapi.testclient import TestClient


def test_tbt_manager_enter_standby_closes_idle_workers_and_releases_slots():
    from market.fyers_tbt_manager import FyersTbtManager, TbtSocketWorker
    from market.fyers_ws_arbiter import get_fyers_ws_arbiter

    mgr = FyersTbtManager()
    arbiter = get_fyers_ws_arbiter()
    for wid in range(3):
        arbiter.acquire_slot(f"TBT_{wid}")
        w = TbtSocketWorker(
            worker_id=wid,
            auth_token_getter=lambda: "app:tok",
            on_depth=lambda _s, _d: None,
            on_status=lambda _w, _st: None,
        )
        w.connected = True
        w.status = "CONNECTED"
        mgr._workers.append(w)

    mgr._connected = True
    with patch.object(mgr, "refresh_grid"):
        mgr.switch_session("COMMODITY_CDS")

    assert all(not w.connected and w.status == "DISCONNECTED" for w in mgr._workers)
    assert not mgr.is_connected
    for wid in range(3):
        assert not arbiter.has_slot(f"TBT_{wid}")


def test_tbt_manager_start_is_idempotent_while_guardian_alive():
    from market.fyers_tbt_manager import FyersTbtManager

    mgr = FyersTbtManager()
    mgr._access_token = "tok1"
    mgr._app_id = "app1"
    mgr._stop_event.clear()
    mgr._guardian_thread = MagicMock()
    mgr._guardian_thread.is_alive.return_value = True

    with patch("market.fyers_tbt_manager.threading.Thread") as mock_thread:
        mgr.start("tok1", "app1")
        mock_thread.assert_not_called()


def test_split_worker_websocket_ownership(monkeypatch):
    import importlib
    import brokers.session as sess

    importlib.reload(sess)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("DEPLOY_MODE", raising=False)

    fake_fyers = SimpleNamespace(name="fyers", _access_token="tok", _app_id="app")
    ws_mock = MagicMock()
    tbt_mock = MagicMock()
    sub_mock = MagicMock()
    arb_mock = MagicMock()

    with (
        patch("market.fyers_sdk_hardening.install_fyers_sdk_hardening"),
        patch("market.websocket.ws_manager", ws_mock),
        patch("market.fyers_tbt_manager.fyers_tbt_manager", tbt_mock),
        patch("market.ws_subscription_manager.get_ws_subscription_manager", return_value=sub_mock),
        patch("market.fyers_ws_arbiter.get_fyers_ws_arbiter", return_value=arb_mock),
        patch("market.fyers_ws_arbiter.should_run_fyers_order_socket", return_value=False),
    ):
        monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "control")
        sess._start_websocket(fake_fyers)
        ws_mock.start.assert_not_called()
        tbt_mock.start.assert_not_called()

        monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "compute")
        with patch(
            "socket.create_connection", side_effect=AssertionError("compute must not probe 8765")
        ):
            sess._start_websocket(fake_fyers)
        ws_mock.start.assert_called_once_with(access_token="tok", app_id="app")
        tbt_mock.start.assert_called_once_with(access_token="tok", app_id="app")


def test_multiplex_ws_replays_missed_alerts_from_last_seq_query():
    from web.api import app
    from web.sse import event_bus

    # Publish two alert events onto replay buffer while disconnected
    _, env1, _ = event_bus._record_and_snapshot(
        "alert", {"alert_id": "missed-0", "stage": "CONFIRMED"}
    )
    seq1 = env1["_sse_seq"]
    _, env2, _ = event_bus._record_and_snapshot(
        "alert", {"alert_id": "missed-1", "stage": "CONFIRMED"}
    )
    seq2 = env2["_sse_seq"]

    client = TestClient(app)
    last_seq_param = json.dumps({"alerts": seq1})
    with client.websocket_connect(f"/ws/stream?channels=alerts&last_seq={last_seq_param}") as ws:
        frame = ws.receive_json()
        assert frame["channel"] == "alerts"
        assert frame["seq"] == seq2
        assert frame["data"]["alert_id"] == "missed-1"


def test_index_positional_norm_df_converts_utc_to_ist():
    from engine.detectors.index_positional import _norm_df_cols

    idx = pd.date_range("2026-12-15 03:45:00", periods=30, freq="1D", tz="UTC")
    df = pd.DataFrame(
        {"Open": 100.0, "High": 102.0, "Low": 99.0, "Close": 101.0},
        index=idx,
    )
    norm = _norm_df_cols(df)
    assert norm is not None
    assert norm.index.tz is None
    # 03:45 UTC == 09:15 IST
    assert norm.index[0].hour == 9
    assert norm.index[0].minute == 15


def test_depth_radar_does_not_emit_per_symbol_ws_subscribes():
    from market.order_book_analytics import analyze_symbol_order_book

    with patch("market.quotes.get_quote", return_value={}) as mock_gq:
        snap = analyze_symbol_order_book("RELIANCE", allow_rest_fallback=False)
    assert snap.provenance == "DISCONNECTED"
    mock_gq.assert_called_once()
    _, kwargs = mock_gq.call_args
    assert kwargs["ws_only"] is True
    assert kwargs["auto_subscribe"] is False


def test_feed_watchdog_single_flight_deduplicates_burst():
    from market.feed_watchdog import check_feed_watchdog, reset_watchdog_state

    reset_watchdog_state()
    pri = SimpleNamespace(
        get_quote=MagicMock(return_value={"NSE:NIFTY 50": {"last_price": 25000.0}})
    )
    sec = SimpleNamespace(
        _is_mock=False,
        is_authenticated=lambda: True,
        get_quote=MagicMock(return_value={"NSE:NIFTY 50": {"last_price": 25001.0}}),
    )

    with (
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("brokers.session.get_data_broker", return_value=pri),
        patch("brokers.session.get_all_brokers", return_value={"fyers": pri, "flattrade": sec}),
    ):
        r1 = check_feed_watchdog(["NSE:NIFTY 50"], use_cache=True)
        r2 = check_feed_watchdog(["NSE:NIFTY 50"], use_cache=True)

    assert r1["status"] == "HEALTHY"
    assert r2["status"] == "HEALTHY"
    assert pri.get_quote.call_count == 1
    assert sec.get_quote.call_count == 1
    reset_watchdog_state()


def test_portfolio_single_flight_coalesces_and_invalidates():
    from web.services.portfolio_service import compute_portfolio_sync, invalidate_portfolio_cache

    invalidate_portfolio_cache()
    fake_payload = {
        "source": "paper",
        "funds": {"available_cash": 100000.0},
        "holdings": [],
        "positions": [],
    }
    with patch(
        "web.services.portfolio_service._compute_portfolio_uncached", return_value=fake_payload
    ) as mock_p:
        p1 = compute_portfolio_sync("paper", use_cache=True)
        p2 = compute_portfolio_sync("paper", use_cache=True)
        assert p1 == p2
        assert mock_p.call_count == 1
        invalidate_portfolio_cache()
        p3 = compute_portfolio_sync("paper", use_cache=True)
        assert p3 == fake_payload
        assert mock_p.call_count == 2
    invalidate_portfolio_cache()
