"""Regression tests for Round-2 live-readiness, enrichment, DAG weight, and OpenClaw fixes."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest


def test_signal_enrichment_populates_vwap_rvol_obi_poc_and_tbt_provenance():
    from engine.alert_model import AutoAlert
    from engine.signal_enrichment import enrich_alert_with_feature_bus

    # Build deterministic 30-bar rising 5m DataFrame with strong trailing volume surge
    idx = [datetime(2026, 12, 2, 9, 15) + timedelta(minutes=5 * i) for i in range(30)]
    closes = np.linspace(25500.0, 25620.0, 30)
    vols = np.full(30, 10000.0)
    vols[-1] = 28000.0
    df_5m = pd.DataFrame(
        {
            "open": closes - 5.0,
            "high": closes + 8.0,
            "low": closes - 10.0,
            "close": closes,
            "volume": vols,
        },
        index=pd.DatetimeIndex(idx),
    )

    alert = AutoAlert(
        alert_id="aa-smt-sweep-nifty-ce-20261202",
        alert_type="SMT_SWEEP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="NFO",
        direction="BULLISH",
        headline="test",
        summary="test",
        ltp=25620.0,
        trigger_level=25620.0,
        target_level=25700.0,
        stop_loss=25580.0,
        metrics={"vwap": 0.0, "data_provenance": "UNKNOWN_PROVENANCE"},
    )

    fake_book = SimpleNamespace(
        total_bid_qty=12000,
        total_ask_qty=6000,
        best_bid=25619.5,
        best_ask=25620.5,
        provenance="LIVE_FYERS_TBT_50",
        obi=lambda n=5: 0.3333,
    )

    with patch("market.order_book.get_depth_book", return_value=fake_book):
        enrich_alert_with_feature_bus(
            alert, df_5m=df_5m, quotes_map={"NIFTY": {"prev_close": 25500.0}}
        )

    assert float(alert.metrics.get("vwap") or 0.0) > 0
    assert float(alert.metrics.get("rvol") or 0.0) > 1.0
    assert alert.metrics.get("obi") == 0.3333
    assert alert.metrics.get("tbt_verified") is True
    assert alert.metrics.get("spread_pct") is not None
    assert alert.metrics.get("data_provenance") == "REAL_LIVE_TBT"


def test_order_book_skips_flattrade_secondary_when_primary_healthy_and_fails_over_on_error():
    from market.order_book import analyze_symbol_order_book

    fake_fyers = MagicMock()
    fake_fyers.name = "fyers"
    fake_fyers._is_mock = False
    fake_fyers._depth_cache = {}
    fake_fyers.get_market_depth.return_value = {}
    fake_fyers.get_quote.return_value = None

    fake_flattrade = MagicMock()
    fake_flattrade.name = "flattrade"
    fake_flattrade._is_mock = False
    fake_flattrade.get_market_depth.return_value = {}

    with (
        patch("brokers.session.get_data_broker", return_value=fake_fyers),
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch(
            "brokers.session.get_all_brokers",
            return_value={"fyers": fake_fyers, "flattrade": fake_flattrade},
        ),
        patch("market.quotes.get_quote", return_value={}),
    ):
        analyze_symbol_order_book("RELIANCE", allow_rest_fallback=True)
    fake_flattrade.get_market_depth.assert_not_called()

    fake_fyers.get_market_depth.side_effect = RuntimeError("Fyers timeout")
    fake_book_empty = MagicMock(best_bid=0.0, best_ask=0.0)
    with (
        patch("market.order_book.get_depth_book", return_value=fake_book_empty),
        patch("brokers.session.get_data_broker", return_value=fake_fyers),
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch(
            "brokers.session.get_all_brokers",
            return_value={"fyers": fake_fyers, "flattrade": fake_flattrade},
        ),
        patch("market.quotes.get_quote", return_value={}),
    ):
        analyze_symbol_order_book("RELIANCE", allow_rest_fallback=True)
    fake_flattrade.get_market_depth.assert_called_once()


def test_dag_orchestrator_applies_node_weights():
    from agent.dag_orchestrator import ANALYST_REGISTRY, run_dag
    from agent.multi_agent import AnalystReport

    cfg = {
        "analysts": ["Technical", "Sentiment"],
        "dependencies": {},
        "weights": {"Technical": 3.0, "Sentiment": 1.0},
    }

    class _FakeTech:
        name = "Technical"

        def __init__(self, registry=None):
            pass

        def analyze(self, symbol, exchange="NSE"):
            return AnalystReport(analyst="Technical", verdict="BULLISH", confidence=80, score=50)

    class _FakeSent:
        name = "Sentiment"

        def __init__(self, registry=None):
            pass

        def analyze(self, symbol, exchange="NSE"):
            return AnalystReport(analyst="Sentiment", verdict="BEARISH", confidence=60, score=-10)

    with patch.dict(ANALYST_REGISTRY, {"Technical": _FakeTech, "Sentiment": _FakeSent}):
        res = run_dag("NIFTY", dag_config=cfg, parallel=False)

    assert abs(res.scorecard.weights["Technical"] - 0.75) < 1e-6
    assert abs(res.scorecard.weights["Sentiment"] - 0.25) < 1e-6
    assert abs(res.scorecard.weighted_total - 35.0) < 0.2


def test_openclaw_manifest_and_alerts_scan_swing_method():
    from web.openclaw import MANIFEST
    from web.routers.alerts_api import router as alerts_router

    skills = {s["name"]: s for s in MANIFEST["skills"]}
    for required_name in (
        "security_360",
        "gex_snapshot",
        "market_structure",
        "volume_profile",
        "reconcile",
        "execution_gate",
    ):
        assert required_name in skills
        assert skills[required_name]["method"] == "POST"

    p_enum = skills["persona_analyze"]["input_schema"]["properties"]["persona_id"]["enum"]
    assert len(p_enum) == 13

    swing_methods: set[str] = set()
    for route in alerts_router.routes:
        if getattr(route, "path", "") == "/api/alerts/scan/swing":
            swing_methods.update(getattr(route, "methods", set()) or set())
    assert "POST" in swing_methods
    assert "GET" not in swing_methods


def test_web_skills_no_pure_sync_async_handlers():
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "web" / "skills.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    pure_sync = [
        n.name
        for n in tree.body
        if isinstance(n, ast.AsyncFunctionDef)
        and n.name.startswith("skill_")
        and not any(isinstance(s, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for s in ast.walk(n))
    ]
    assert pure_sync == [], f"Pure-sync async def handlers block event loop: {pure_sync}"


def test_options_skips_flattrade_when_primary_healthy_empty():
    from market.options import _CHAIN_CACHE, get_options_chain

    _CHAIN_CACHE.clear()
    fake_fyers = MagicMock()
    fake_fyers.name = "fyers"
    fake_fyers._is_mock = False
    fake_fyers.get_options_chain.return_value = []

    fake_flattrade = MagicMock()
    fake_flattrade.name = "flattrade"
    fake_flattrade._is_mock = False
    fake_flattrade.get_options_chain.return_value = []

    with (
        patch("market.options.get_data_broker", return_value=fake_fyers),
        patch("brokers.session.get_data_broker", return_value=fake_fyers),
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch(
            "brokers.session.get_all_brokers",
            return_value={"fyers": fake_fyers, "flattrade": fake_flattrade},
        ),
        patch("market.nse_scraper.nse_get_options_chain", return_value=[]),
        patch("market.options.nse_get_options_chain", return_value=[]),
    ):
        get_options_chain("NIFTY")
    fake_flattrade.get_options_chain.assert_not_called()


def test_fyers_socket_patch_skips_versova_tbt_ping_injection():
    websocket = pytest.importorskip("websocket", reason="websocket-client is an optional SDK")
    pytest.importorskip("fyers_apiv3", reason="fyers_apiv3 is an optional broker SDK")
    from market.fyers_socket_patch import patch_fyers_websocket_daemon_threads

    patch_fyers_websocket_daemon_threads()

    orig = websocket.WebSocketApp.run_forever
    import inspect

    src_patched = inspect.getsource(orig)
    assert "versova" in src_patched and "rtsocket" in src_patched
