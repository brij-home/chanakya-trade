"""
tests/test_exchange_hybrid_and_watchdog.py
──────────────────────────────────────────
Regression tests for the Fyers-Primary + Thin Free Official-Exchange Hybrid layer:
  1. NSE F&O ban empty-list preservation against prior-EOD combineoi zip
  2. RBI RSS RFC-822 date parsing into clean ISO dates + publication timestamps
  3. Event & Regulatory Risk Shield (ban, unknown ban, quarantine, confirmed NSE events)
  4. Cross-Feed Outage & Reference-Price Divergence Watchdog (no averaging / failover)
  5. Integration into F&O edge synthesis, DataSyncScheduler, MCP, OpenClaw, and REST API
"""

from __future__ import annotations

import io
import zipfile
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from config.constants import IST
from web.api import app


@pytest.fixture
def client():
    return TestClient(app)


def test_mwpl_limits_fetch_preserves_authoritative_empty_secban(monkeypatch):
    import market.fno_ban as fb

    # Reset singleton and record an authoritative empty NSE_OFFICIAL ban list for 2026-12-02
    monkeypatch.setattr(fb, "_LATEST_SNAPSHOT", None)
    fb.record_fno_ban_update(
        banned_symbols=[],
        mwpl_map={},
        as_of_date="2026-12-02",
        source="NSE_OFFICIAL",
    )

    csv_body = (
        "Date,NSE Symbol,MWPL,Open Interest\n"
        "01-Dec-2026,SAIL,100000,96000\n"
        "01-Dec-2026,RELIANCE,500000,120000\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("combineoi_01122026.csv", csv_body)
    zip_bytes = buf.getvalue()

    fake_resp = MagicMock()
    fake_resp.read.return_value = zip_bytes
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False

    with patch("urllib.request.urlopen", return_value=fake_resp):
        snap = fb.fetch_and_record_nse_mwpl_limits(
            ref_date=datetime(2026, 12, 2, 18, 30, tzinfo=IST)
        )

    assert snap is not None
    # Authoritative empty ban list & newer 2026-12-02 date must NOT be clobbered by prior-EOD combineoi
    assert snap.banned_symbols == []
    assert snap.as_of_date == "2026-12-02"
    assert snap.mwpl_limits["SAIL"] == 100000.0
    assert snap.mwpl_limits["RELIANCE"] == 500000.0


def test_combineoi_futeq_parsing_and_weekday_lookback(monkeypatch):
    import market.fno_ban as fb
    from urllib.error import HTTPError

    monkeypatch.setattr(fb, "_LATEST_SNAPSHOT", None)
    fb.record_fno_ban_update(
        banned_symbols=["APLAPOLLO"],
        mwpl_map={},
        as_of_date="2026-12-02",
        source="NSE_OFFICIAL",
    )

    csv_body = (
        "Date, ISIN, Scrip Name, NSE Symbol, MWPL, Open Interest, Future Equivalent Open Interest, Limit for Next Day\n"
        "01-DEC-2026,INE079A01024,AMBUJA CEMENTS LTD,AMBUJACEM,102300439,113620800,97775931.40,No Fresh Positions\n"
        "01-DEC-2026,INE702C01027,APL APOLLO TUBES LTD,APLAPOLLO,22910401,49332150,20124185.06,No Fresh Positions\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("combineoi_01122026.csv", csv_body)
    zip_bytes = buf.getvalue()

    def _fake_urlopen(req, timeout=10):
        url = getattr(req, "full_url", str(req))
        if "02122026" in url:
            raise HTTPError(url, 404, "Not Found", {}, None)
        resp = MagicMock()
        resp.read.return_value = zip_bytes
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        snap = fb.fetch_and_record_nse_mwpl_limits(
            ref_date=datetime(2026, 12, 2, 13, 30, tzinfo=IST)
        )

    assert snap is not None
    assert snap.banned_symbols == ["APLAPOLLO"]
    assert snap.as_of_date == "2026-12-02"
    assert snap.mwpl_limits["AMBUJACEM"] == 102300439.0
    assert snap.mwpl_utilization["AMBUJACEM"] == pytest.approx(95.58, abs=0.05)
    assert snap.mwpl_utilization["APLAPOLLO"] == pytest.approx(87.84, abs=0.05)


def test_cas_2026_12_07_constituent_lead_lag_freeze():
    from engine.feature_bus import compute_constituent_lead_lag

    # During post-Dec 7 CAS / post-cash-close derivative window (15:35 IST), cash constituents MUST freeze
    cas_dt = datetime(2026, 12, 7, 15, 35, tzinfo=IST)
    frozen = compute_constituent_lead_lag(
        "NIFTY",
        quotes_map={"NSE:RELIANCE": {"last_price": 3000.0, "vwap": 2950.0, "change_pct": 2.0}},
        as_of_dt=cas_dt,
    )
    assert frozen["status"] == "CAS_FROZEN"
    assert frozen["cas_frozen"] is True
    assert frozen["lead_bias"] == "NEUTRAL"

    # During normal intraday hours (11:00 IST), constituent lead-lag computes normally
    normal_dt = datetime(2026, 12, 7, 11, 0, tzinfo=IST)
    live = compute_constituent_lead_lag(
        "NIFTY",
        quotes_map={
            "NSE:HDFCBANK": {"last_price": 1800.0, "vwap": 1780.0, "change_pct": 1.1},
            "NSE:RELIANCE": {"last_price": 3000.0, "vwap": 2950.0, "change_pct": 1.4},
            "NSE:ICICIBANK": {"last_price": 1350.0, "vwap": 1330.0, "change_pct": 0.9},
        },
        as_of_dt=normal_dt,
    )
    assert live["status"] == "AVAILABLE"
    assert live["lead_bias"] == "BULLISH_LEAD"


def test_rbi_calendar_parses_rfc822_published_dates():
    from market.events import get_rbi_calendar

    fake_feed = MagicMock()
    fake_feed.entries = [
        {
            "title": "Monetary Policy Statement, 2026-27",
            "published": "Wed, 02 Dec 2026 10:00:00 +0530",
        }
    ]
    with (
        patch("market.events._FEEDPARSER_AVAILABLE", True),
        patch("market.events.RBI_OFFICIAL_MPC_SCHEDULE", ()),
        patch("market.events.feedparser.parse", return_value=fake_feed),
    ):
        items = get_rbi_calendar()

    assert len(items) == 1
    assert items[0].date == "2026-12-02"
    assert items[0].published_at is not None
    assert items[0].first_seen_at == items[0].published_at


def test_event_risk_shield_blocks_banned_and_flags_unknown_and_events(monkeypatch):
    import market.fno_ban as fb
    from engine.event_risk_shield import evaluate_symbol_event_shield
    from market.events import EarningsEvent

    ref_dt = datetime(2026, 12, 2, 10, 0, tzinfo=IST)

    # 1. Unknown snapshot -> stock is PARTIAL_UNKNOWN, index stays NORMAL
    monkeypatch.setattr(
        fb,
        "_LATEST_SNAPSHOT",
        fb.FnoBanSnapshot(as_of_date="2026-12-02", banned_symbols=[], provenance="EMPTY_DEFAULT"),
    )
    unk = evaluate_symbol_event_shield("RELIANCE", as_of_dt=ref_dt, include_network_calendar=False)
    assert unk["shield_level"] == "PARTIAL_UNKNOWN"
    assert "NSE_FNO_BAN_STATUS_UNKNOWN" in unk["reasons"]

    idx = evaluate_symbol_event_shield("NIFTY", as_of_dt=ref_dt, include_network_calendar=False)
    assert idx["fno_ban"]["status"] == "NOT_BANNED"
    assert idx["fno_ban"]["mwpl_tier"] == "INDEX_EXEMPT"

    # 2. Active ban -> BLOCK_FRESH_ENTRY
    monkeypatch.setattr(
        fb,
        "_LATEST_SNAPSHOT",
        fb.FnoBanSnapshot(
            as_of_date="2026-12-02", banned_symbols=["SAIL"], provenance="NSE_OFFICIAL"
        ),
    )
    banned = evaluate_symbol_event_shield("SAIL", as_of_dt=ref_dt, include_network_calendar=False)
    assert banned["shield_level"] == "BLOCK_FRESH_ENTRY"
    assert banned["allow_fresh_entry"] is False
    assert banned["lot_scale"] == 0.0

    # 3. Confirmed NSE corporate event D+1 -> ELEVATED_EVENT_RISK
    with (
        patch(
            "market.events.get_earnings_calendar",
            return_value=[
                EarningsEvent(
                    symbol="INFY", company="Infosys", date="2026-12-03", purpose="Financial Results"
                )
            ],
        ),
        patch("market.events.get_corporate_actions", return_value=[]),
    ):
        ev_res = evaluate_symbol_event_shield(
            "INFY", as_of_dt=ref_dt, include_network_calendar=True
        )
    assert ev_res["shield_level"] == "ELEVATED_EVENT_RISK"
    assert "CONFIRMED_NSE_EVENT_D+1" in ev_res["reasons"]


def test_feed_watchdog_detects_healthy_divergence_and_outage():
    from brokers.base import Quote
    from market.feed_watchdog import check_feed_watchdog

    fyers_mock = MagicMock(_is_mock=False)
    fyers_mock.is_authenticated.return_value = True
    ft_mock = MagicMock(_is_mock=False)
    ft_mock.is_authenticated.return_value = True

    # 1. Healthy match
    fyers_mock.get_quote.return_value = {
        "NSE:NIFTY 50": Quote(
            symbol="NSE:NIFTY 50",
            last_price=24500.0,
            provider="fyers",
            source="REST",
            data_state="LIVE",
            exchange_timestamp="2026-12-02T10:00:00+05:30",
        ),
    }
    ft_mock.get_quote.return_value = {
        "NSE:NIFTY 50": Quote(
            symbol="NSE:NIFTY 50",
            last_price=24505.0,
            provider="flattrade",
            source="REST",
            data_state="LIVE",
            exchange_timestamp="2026-12-02T10:00:01+05:30",
        ),
    }
    with (
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("brokers.session.get_data_broker", return_value=fyers_mock),
        patch(
            "brokers.session.get_all_brokers",
            return_value={"fyers": fyers_mock, "flattrade": ft_mock},
        ),
    ):
        res_ok = check_feed_watchdog(instruments=["NSE:NIFTY 50"])
    assert res_ok["status"] == "HEALTHY"
    assert res_ok["auto_execution_failover"] is False
    assert res_ok["comparisons"][0]["primary"]["price"] == 24500.0
    assert res_ok["comparisons"][0]["standby"]["price"] == 24505.0

    # 2. Divergence (>25 bps)
    ft_mock.get_quote.return_value = {
        "NSE:NIFTY 50": Quote(
            symbol="NSE:NIFTY 50",
            last_price=24700.0,
            provider="flattrade",
            source="REST",
            data_state="LIVE",
            exchange_timestamp="2026-12-02T10:00:01+05:30",
        ),
    }
    with (
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("brokers.session.get_data_broker", return_value=fyers_mock),
        patch(
            "brokers.session.get_all_brokers",
            return_value={"fyers": fyers_mock, "flattrade": ft_mock},
        ),
    ):
        res_div = check_feed_watchdog(instruments=["NSE:NIFTY 50"])
    assert res_div["status"] == "DIVERGENCE_WARNING"
    assert res_div["comparisons"][0]["divergence_bps"] > 25.0

    # 3. Primary outage while standby live
    fyers_mock.get_quote.return_value = {}
    with (
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("brokers.session.get_data_broker", return_value=fyers_mock),
        patch(
            "brokers.session.get_all_brokers",
            return_value={"fyers": fyers_mock, "flattrade": ft_mock},
        ),
    ):
        res_out = check_feed_watchdog(instruments=["NSE:NIFTY 50"])
    assert res_out["status"] == "PRIMARY_OUTAGE_DETECTED"
    assert res_out["comparisons"][0]["status"] == "PRIMARY_STALE_OR_OUTAGE"


def test_fno_edge_synthesis_blocks_banned_stock_and_scheduler_syncs_poi(monkeypatch):
    import market.fno_ban as fb
    from engine.data_sync_scheduler import DataSyncScheduler
    from engine.fno_edge_synthesis import synthesize_fno_desk_edge

    today_iso = datetime.now(IST).strftime("%Y-%m-%d")
    monkeypatch.setattr(
        fb,
        "_LATEST_SNAPSHOT",
        fb.FnoBanSnapshot(as_of_date=today_iso, banned_symbols=["SAIL"], provenance="NSE_OFFICIAL"),
    )
    with (
        patch("engine.fno_edge_synthesis._read_live_vix_honest") as mock_vix,
        patch("market.fyers_screener_funnel.get_fyers_screener_focus_snapshot", return_value=None),
        patch(
            "market.fyers_tbt_manager.fyers_tbt_manager.get_50_depth",
            return_value={"status": "UNAVAILABLE"},
        ),
        patch("engine.iv_surface.build_iv_surface_from_warehouse") as mock_iv,
    ):
        mock_vix.return_value = {"vix": 14.2, "status": "LIVE", "provenance": "LIVE"}
        mock_iv.return_value = MagicMock(status="UNAVAILABLE", unavailability_reason="none")
        brief = synthesize_fno_desk_edge(symbols=["SAIL"], top_n=5)

    assert brief["candidates"][0]["gate_status"] == "BLOCKED_FNO_BAN"
    assert brief["candidates"][0]["event_shield"]["allow_fresh_entry"] is False

    sched = DataSyncScheduler()
    fake_poi = MagicMock(
        status="AVAILABLE", as_of_date="2026-12-02", provenance="LIVE_NSE", market_bias="BULLISH"
    )
    with patch("market.participant_oi.get_latest_participant_oi", return_value=fake_poi):
        poi_res = sched.sync_daily_participant_oi(force=True)
    assert poi_res["status"] == "SUCCESS"
    assert sched.get_sync_status()["last_participant_oi_sync_date"] is not None


def test_shield_and_watchdog_exposed_across_rest_openclaw_and_mcp(client):
    assert client.get("/api/market/event-shield").status_code == 200
    assert client.get("/api/market/feed-watchdog").status_code == 200
    assert client.post("/skills/event_risk_shield", json={}).status_code == 200
    assert client.post("/skills/feed_watchdog", json={}).status_code == 200

    manifest_skills = {s["name"] for s in client.get("/.well-known/openclaw.json").json()["skills"]}
    assert "event_risk_shield" in manifest_skills
    assert "feed_watchdog" in manifest_skills

    r_res = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
    uris = {r["uri"] for r in r_res.json()["result"]["resources"]}
    assert "chanakya://market/event-shield" in uris
    assert "chanakya://market/feed-watchdog" in uris

    r_read = client.post(
        "/api/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "resources/read",
            "params": {"uri": "chanakya://market/event-shield"},
        },
    )
    assert r_read.status_code == 200
    assert "fno_ban_overview" in r_read.json()["result"]["contents"][0]["text"]


def test_feed_watchdog_falls_back_to_received_at_on_midnight_utc_sentinel():
    """Fyers REST returns midnight UTC (`00:00:00+00:00`) as `tt` for indices; watchdog must compare live `received_at`."""
    from brokers.base import Quote
    from market.feed_watchdog import check_feed_watchdog

    fyers_mock = MagicMock(_is_mock=False)
    fyers_mock.is_authenticated.return_value = True
    ft_mock = MagicMock(_is_mock=False)
    ft_mock.is_authenticated.return_value = True

    fyers_mock.get_quote.return_value = {
        "NSE:NIFTY 50": Quote(
            symbol="NSE:NIFTY 50",
            last_price=25683.45,
            provider="fyers",
            source="REST",
            data_state="LIVE",
            exchange_timestamp="2026-12-21T00:00:00+00:00",
            received_at="2026-12-21T03:45:12.100000+00:00",
        ),
    }
    ft_mock.get_quote.return_value = {
        "NSE:NIFTY 50": Quote(
            symbol="NSE:NIFTY 50",
            last_price=25683.45,
            provider="flattrade",
            source="REST",
            data_state="LIVE",
            received_at="2026-12-21T03:45:12.150000+00:00",
        ),
    }
    with (
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("brokers.session.get_data_broker", return_value=fyers_mock),
        patch(
            "brokers.session.get_all_brokers",
            return_value={"fyers": fyers_mock, "flattrade": ft_mock},
        ),
    ):
        res = check_feed_watchdog(instruments=["NSE:NIFTY 50"])
    comp = res["comparisons"][0]
    assert res["status"] == "HEALTHY"
    assert comp["status"] == "HEALTHY"
    assert comp["divergence_bps"] == 0.0
    assert comp["timestamp_skew_seconds"] < 1.0
