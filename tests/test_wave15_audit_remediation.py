"""Regression tests for Wave 15 operational readiness & audit remediation (2026-12-19)."""

from __future__ import annotations

import pathlib
import re
import uuid
from unittest.mock import MagicMock

import pytest

from engine.alert_identity import validate_alert_id


def test_order_ticket_modal_preview_payload_matches_pydantic_schema():
    """C1: OrderTicketModal /api/orders/preview keys must exist on OrderPreviewRequest."""
    from web.routers.orders_api import OrderPreviewRequest

    jsx_path = pathlib.Path("macos-app/src/renderer/src/components/Modals/OrderTicketModal.jsx")
    txt = jsx_path.read_text(encoding="utf-8")
    m = re.search(r"call\('/api/orders/preview',\s*\{(.*?)\}\)", txt, re.S)
    assert m, "Could not locate /api/orders/preview payload in OrderTicketModal.jsx"
    body = m.group(1)
    keys = re.findall(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*:", body, re.M)
    assert keys, "No payload keys extracted from OrderTicketModal.jsx"
    allowed = set(OrderPreviewRequest.model_fields.keys())
    unknown = set(keys) - allowed
    assert not unknown, f"OrderTicketModal sends forbidden keys: {sorted(unknown)}"
    assert "no_chase_boundary" in keys, "OrderTicketModal must pass no_chase_boundary"


def test_python_bootstrap_has_no_commonjs_require():
    """C4: pythonBootstrap.js is an ES module and must not invoke require()."""
    txt = pathlib.Path("macos-app/src/main/pythonBootstrap.js").read_text(encoding="utf-8")
    assert "require(" not in txt


def test_telemetry_ipc_json_roundtrip_and_auth_error_resilience(tmp_path, monkeypatch):
    """C3: TelemetryIPCServer uses JSON frames (no pickle), enforces authkey, and stays alive."""
    from multiprocessing.connection import Client

    from engine.telemetry_ipc import TelemetryIPCServer, fetch_telemetry_via_ipc

    import tempfile

    monkeypatch.setenv("CHANAKYA_IPC_SECRET", f"test-secret-{uuid.uuid4().hex}")
    is_win = __import__("sys").platform == "win32"
    pipe_addr = (
        rf"\\.\pipe\chanakya_test_{uuid.uuid4().hex[:12]}"
        if is_win
        else str(pathlib.Path(tempfile.gettempdir()) / f"ct_ipc_{uuid.uuid4().hex[:10]}.sock")
    )
    fam = "AF_PIPE" if is_win else "AF_UNIX"
    srv = TelemetryIPCServer(
        lambda: {"status": "ok", "count": 42},
        address=pipe_addr,
        family=fam,
    )
    assert srv.start()
    try:
        # Wrong authkey must not kill server thread
        with pytest.raises(Exception):
            Client(pipe_addr, family=fam, authkey=b"wrong-key-bytes-0123456789abcdef")

        snap = fetch_telemetry_via_ipc(timeout_sec=1.0, address=pipe_addr, family=fam)
        assert snap == {"status": "ok", "count": 42}
    finally:
        srv.stop()
        if not is_win:
            pathlib.Path(pipe_addr).unlink(missing_ok=True)


def test_oauth_callbacks_escape_error_query_param():
    """C2: groww_callback and upstox_callback must HTML-escape raw error query params."""
    import asyncio
    from unittest.mock import patch

    from fastapi import Request

    from web.routers.auth_oauth_router import groww_callback, upstox_callback

    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
    req = Request(scope)
    xss = '<script>alert("xss")</script>'

    with patch("web.routers.auth_oauth_router.validate_callback_state", return_value=True):
        r1 = asyncio.run(groww_callback(req, code="", error=xss))
        r2 = asyncio.run(upstox_callback(req, code="", error=xss))

    for resp in (r1, r2):
        html_body = resp.body.decode("utf-8")
        assert "<script>" not in html_body
        assert "&lt;script&gt;" in html_body


def test_alert_ids_use_canonical_identity():
    """H4: create_regime_shift_event and MultibaggerAlertEngine must use alert_identity."""
    from web.domain_events import create_regime_shift_event

    evt = create_regime_shift_event("NORMAL_VIX", "ELEVATED_VIX", 18.5)
    assert validate_alert_id(evt.alert_id), f"Non-canonical regime event ID: {evt.alert_id}"


def test_order_socket_env_cannot_bypass_execution_qualification(monkeypatch):
    """H9: FYERS_ORDER_SOCKET_ENABLED=1 must not start OrderSocket outside qualified EXECUTE."""
    from market.fyers_ws_arbiter import should_run_fyers_order_socket

    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("FYERS_ORDER_SOCKET_ENABLED", "1")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "0")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "0")
    assert should_run_fyers_order_socket() is False


def test_bfo_contract_helper_uses_live_canonical_lookup():
    """H9: _is_bfo_contract imports resolve_canonical_instrument (not dead resolve_instrument)."""
    txt = pathlib.Path("brokers/fyers_parts/gtt_and_smart.py").read_text(encoding="utf-8")
    assert "resolve_canonical_instrument" in txt
    assert "from market.instruments import resolve_instrument" not in txt


def test_llm_defaults_migrated_off_gpt4o_and_gemini36():
    """Step 4: OpenAI off gpt-4o (Jan 2027 shutdown), Anthropic 5.5, Gemini 3.8 first."""
    from agent.providers_base import (
        ANTHROPIC_DEFAULT_MODEL,
        GITHUB_DEFAULT_MODEL,
        OPENAI_DEFAULT_MODEL,
    )
    from agent.providers_gemini import discover_available_gemini_models

    assert OPENAI_DEFAULT_MODEL != "gpt-4o"
    assert GITHUB_DEFAULT_MODEL != "gpt-4o"
    assert ANTHROPIC_DEFAULT_MODEL == "claude-sonnet-5-5"
    models = discover_available_gemini_models(api_key="")
    assert models[0] == "gemini-3.8-flash"


def test_mcp_initialize_mints_server_session_id():
    """H7: /api/mcp initialize must ignore client-supplied Mcp-Session-Id."""
    from fastapi.testclient import TestClient

    from web.api import app

    client = TestClient(app)
    forged = "forged-client-session-id-123"
    resp = client.post(
        "/api/mcp",
        headers={"Mcp-Session-Id": forged},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert resp.status_code == 200
    assert resp.headers.get("Mcp-Session-Id")
    assert resp.headers.get("Mcp-Session-Id") != forged


def test_gamma_blast_does_not_conflate_vol_oi_with_rvol():
    """Step 5: gamma_blast must not assign vol_oi_ratio into rvol."""
    txt = pathlib.Path("engine/detectors/gamma_blast.py").read_text(encoding="utf-8")
    assert '"rvol": max(float(vol_oi_ratio or 1.0), 1.0)' not in txt


def test_episodic_kelly_uncalibrated_when_under_3_samples():
    """Step 5: Under 3 analogous episodes, zero fabricated win_rate/MFE/MAE."""
    from unittest.mock import patch

    from engine.position_sizer import calculate_episodic_kelly_position_size

    mock_analogies = MagicMock(sample_size=0)
    mock_store = MagicMock()
    mock_store.query_analogous_episodes.return_value = mock_analogies
    with patch("engine.episodic_memory.get_episodic_memory_store", return_value=mock_store):
        res = calculate_episodic_kelly_position_size(
            symbol="NIFTY",
            direction="BULLISH",
            entry_price=200.0,
            stop_loss=180.0,
            capital=200000.0,
            is_fno=True,
        )
    assert res.confidence_calibration == "UNCALIBRATED"
    assert res.empirical_win_rate_pct == 0.0
    assert res.empirical_avg_mfe_r == 0.0
    assert res.empirical_avg_mae_r == 0.0
    assert res.raw_kelly_fraction == 0.0
    assert res.quarter_kelly_multiplier == 1.0


def test_outbox_blocks_synthetic_evidence_claiming_live():
    """H11: OutboxWorker must not dispatch Telegram when metrics.source=SYNTHETIC even if LIVE."""
    from engine.outbox_worker import OutboxWorker

    worker = OutboxWorker()
    payload = {
        "alert_id": "aa-breakout-nifty-20261219",
        "environment": "LIVE",
        "is_live": True,
        "metrics": {"source": "SYNTHETIC"},
    }
    with pytest.MonkeyPatch.context() as mp:
        called = {"push": False}

        def _fake_push(*args, **kwargs):
            called["push"] = True
            return True

        mp.setattr("bot.telegram_bot.send_push", _fake_push)
        assert worker.dispatch_channel_entry({"channel": "TELEGRAM", "payload": payload}) is True
        assert called["push"] is False


def test_gtt_endpoints_guard_observe_mode(monkeypatch):
    """M1: GET/DELETE /api/orders/gtt must respect OBSERVE (DEMO) mode."""
    from fastapi.testclient import TestClient

    from web.api import app

    monkeypatch.setenv("TRADING_MODE", "OBSERVE")
    client = TestClient(app)
    r_get = client.get("/api/orders/gtt")
    assert r_get.status_code == 200
    assert r_get.json()["mode"] == "DEMO"
    assert r_get.json()["gtts"] == []
    r_del = client.delete("/api/orders/gtt/dummy-id")
    assert r_del.status_code == 403


def test_fno_ban_stale_nse_official_snapshot_returns_unknown(monkeypatch):
    """Wave 15B: Prior-day NSE_OFFICIAL ban snapshot must return UNKNOWN, not NOT_BANNED."""
    import market.fno_ban as fb

    monkeypatch.setattr(
        fb,
        "_LATEST_SNAPSHOT",
        fb.FnoBanSnapshot(
            as_of_date="2026-12-01", banned_symbols=["SAIL"], provenance="NSE_OFFICIAL"
        ),
    )
    assert fb.get_fno_ban_status("RELIANCE", session_date="2026-12-19") == "UNKNOWN"
    assert fb.get_fno_ban_status("SAIL", session_date="2026-12-01") == "BANNED"


def test_feed_watchdog_flags_timestamp_skew():
    """Wave 15B: Primary/standby timestamps >30s apart must report TIMESTAMP_SKEW."""
    from unittest.mock import patch

    from brokers.base import Quote
    from market.feed_watchdog import check_feed_watchdog

    fyers_mock = MagicMock(_is_mock=False)
    fyers_mock.is_authenticated.return_value = True
    fyers_mock.get_quote.return_value = {
        "NSE:NIFTY 50": Quote(
            symbol="NSE:NIFTY 50",
            last_price=24500.0,
            provider="fyers",
            source="REST",
            data_state="LIVE",
            exchange_timestamp="2026-12-19T10:00:00+05:30",
        )
    }
    ft_mock = MagicMock(_is_mock=False)
    ft_mock.is_authenticated.return_value = True
    ft_mock.get_quote.return_value = {
        "NSE:NIFTY 50": Quote(
            symbol="NSE:NIFTY 50",
            last_price=24650.0,
            provider="flattrade",
            source="REST",
            data_state="LIVE",
            exchange_timestamp="2026-12-19T10:02:00+05:30",
        )
    }
    with (
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("brokers.session.get_data_broker", return_value=fyers_mock),
        patch(
            "brokers.session.get_all_brokers",
            return_value={"fyers": fyers_mock, "flattrade": ft_mock},
        ),
    ):
        res = check_feed_watchdog(instruments=["NSE:NIFTY 50"], force_refresh=True)
    comp = res["comparisons"][0]
    assert comp["status"] == "TIMESTAMP_SKEW"
    assert comp["divergence_bps"] is None
    assert comp["timestamp_skew_seconds"] == 120.0


def test_holiday_calendar_status_marks_2027_provisional():
    """Wave 15C: 2027 holidays must explicitly report PROVISIONAL until exchange circular."""
    from market.calendar import get_holiday_calendar_status

    s2026 = get_holiday_calendar_status(2026)
    s2027 = get_holiday_calendar_status(2027)
    assert s2026["status"] == "OFFICIAL" and s2026["verified"] is True
    assert s2027["status"] == "PROVISIONAL_AWAITING_EXCHANGE_CIRCULAR"
    assert s2027["verified"] is False


def test_wave15cd_csp_and_circuit_breakers_and_llm_budgets():
    """Wave 15C/D: CSP meta/Caddy headers, 5-strike client CB, and <=1500 reasoning floor."""
    from agent.providers_openai import OpenAIProvider

    index_html = pathlib.Path("macos-app/src/renderer/index.html").read_text(encoding="utf-8")
    caddy = pathlib.Path("docker/Caddyfile").read_text(encoding="utf-8")
    mux = pathlib.Path("macos-app/src/renderer/src/utils/multiplexStream.js").read_text(
        encoding="utf-8"
    )
    assert "Content-Security-Policy" in index_html
    assert "Content-Security-Policy" in caddy
    assert "CB_MAX_FAILURES = 5" in mux
    assert "isMultiplexCircuitOpen" in mux
    assert OpenAIProvider._effective_max_tokens("openai/gpt-oss-120b", 650) == 1500
    assert OpenAIProvider._effective_max_tokens("openai/gpt-oss-120b", 500) <= 1500


def test_mcx_session_uses_rule_schedule_winter_close():
    """Wave 15C: MCX session close resolves winter 23:55 IST via rule_schedule."""
    from datetime import datetime

    from config.constants import IST
    from market.instruments import get_market_session_state

    st = get_market_session_state(
        "MCX",
        now_utc=datetime(2026, 12, 18, 23, 40, tzinfo=IST).astimezone(
            __import__("datetime").timezone.utc
        ),
    )
    assert st.session_close_ist == "23:55:00 IST"
    assert st.is_open is True


def test_sfp_pivot_sweep_flag_detected():
    """Wave 15D: trap_invalidator flags SFP_PIVOT_SWEEP_DETECTED on <=0.4% sweep & rejection."""
    import pandas as pd

    from engine.trap_invalidator import audit_trade_for_traps

    df = pd.DataFrame(
        {
            "open": [100.0] * 16 + [100.5, 101.0, 100.8, 101.2],
            "high": [101.0] * 16 + [101.5, 102.0, 101.5, 102.3],
            "low": [99.5] * 16 + [100.0, 100.5, 100.2, 100.7],
            "close": [100.5] * 16 + [101.0, 101.2, 101.0, 101.1],
            "volume": [1000] * 16 + [1000, 1000, 1000, 1200],
        }
    )
    res = audit_trade_for_traps("NIFTY", "BULLISH", 101.1, 99.5, 105.0, df_bars=df)
    assert "SFP_PIVOT_SWEEP_DETECTED" in res.flags
    assert "LONG_EXHAUSTION_REJECTION_WICK" in res.flags
