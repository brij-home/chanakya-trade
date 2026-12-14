"""Phase I regression tests: GG4 PaperShadow/CUSUM isolation, INDEX_GG4_DESK focus & EOD SSOT."""

from __future__ import annotations

import time
from unittest.mock import patch

from config.discovery_policy import allows_context_symbol, get_discovery_policy
from engine.alert_model import AutoAlert
import engine.cusum_watchdog as cw_mod
import engine.order_lifecycle as ol
import engine.paper_shadow_executor as pse_mod
from engine.eod_report_generator import EODReportGenerator
from engine.sqlite_store import SQLiteAlertStore
from market.fyers_circuit_breaker import (
    CircuitPlane,
    get_fyers_circuit_breaker,
    is_fyers_prime_healthy,
)


def test_paper_shadow_executor_blocks_non_gg4_and_partitions_cusum(tmp_path, monkeypatch):
    """Non-GG4 single-leg stock options never pollute PAPER TCO or trigger GLOBAL CUSUM halt."""
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_i_tco"))
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    monkeypatch.delenv("PAPER_SHADOW_ALLOW_NON_GG4", raising=False)
    ol.close_orders_db()
    cw_mod._DEFAULT_WATCHDOG = None
    try:
        ex = pse_mod.PaperShadowExecutor()
        stock_alert = AutoAlert(
            alert_id="aa-options_momentum-RELIANCE-20261208",
            symbol="NFO:RELIANCE26DEC1300CE",
            exchange="NFO",
            alert_type="OPTIONS_MOMENTUM",
            stage="IGNITED",
            direction="BULLISH",
            headline="Test non-GG4 stock option",
            summary="Test allowlist rejection for non-GG4 setup",
            segment="FNO",
            ltp=25.0,
            trigger_level=25.0,
            stop_loss=18.0,
            target_level=39.0,
            lot_size=500,
        )
        assert ex._is_eligible_alert(stock_alert) is False
        assert ex.maybe_execute_entry(stock_alert) is None
        assert (
            ol.summarize_execution_tco(mode="PAPER", sleeve_groups=("GG4_INDEX",))["trade_count"]
            == 0
        )

        # Partitioned CUSUM isolation: NON_GG4_STOCK alarm must NOT poison GG4_INDEX or GLOBAL
        ol.record_execution_tco(
            order_id="TCO-NON-GG4-1",
            symbol="NFO:RELIANCE26DEC1300CE",
            exchange="NFO",
            segment="OPTIONS",
            side="BUY",
            quantity=500,
            arrival_price=20.0,
            fill_price=24.0,
            mode="PAPER",
            sleeve_group="NON_GG4_STOCK",
        )
        wd = cw_mod.get_cusum_watchdog()
        for idx_u in range(20):
            wd.update("NON_GG4_STOCK", cw_mod.STREAM_EXECUTION_SLIPPAGE_DRAG, 120.0 + idx_u)
        rep = wd.get_status_report()
        non_gg4_streams = [s for s in rep["streams"] if s["detector"] == "NON_GG4_STOCK"]
        assert non_gg4_streams and non_gg4_streams[0]["state"] != "NORMAL"
        assert (
            cw_mod.classify_cusum_asset_group("NSE:RELIANCE-EQ", sleeve="OPTIONS_MOMENTUM")
            == "NON_GG4_STOCK"
        )
        gov_non_gg4 = wd.get_detector_governance(
            "OPTIONS_MOMENTUM", sleeve="OPTIONS_MOMENTUM", symbol="NSE:RELIANCE-EQ"
        )
        assert gov_non_gg4["state"] != "NORMAL"
        assert gov_non_gg4["demote_to_shadow"] is True
        assert cw_mod.classify_cusum_asset_group("NIFTY", sleeve="S1_0DTE_BO_EMA") == "GG4_INDEX"
        gov_gg4 = wd.get_detector_governance(
            "S1_0DTE_BO_EMA", sleeve="S1_0DTE_BO_EMA", symbol="NIFTY"
        )
        assert gov_gg4["state"] == "NORMAL"
        assert gov_gg4["demote_to_shadow"] is False
    finally:
        ol.close_orders_db()
        cw_mod._DEFAULT_WATCHDOG = None


def test_index_gg4_desk_focus_policy_and_fyers_prime_bypass(monkeypatch):
    """INDEX_GG4_DESK restricts targets to NIFTY/BANKNIFTY/SENSEX and bypasses Flattrade when Fyers Prime is healthy."""
    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_GG4_DESK")
    policy = get_discovery_policy()
    assert policy.index_gg4_desk is True
    assert policy.allows("FNO_INDEX") is True
    assert policy.allows("FNO_STOCK") is False
    assert policy.allows("EQUITY_INTRADAY") is False
    assert allows_context_symbol("NSE:NIFTY50-INDEX") is True
    assert allows_context_symbol("BSE:SENSEX-INDEX") is True
    assert allows_context_symbol("NSE:SBIN-EQ") is False

    monkeypatch.setenv("FYERS_PLAN", "PRIME")
    monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
    from engine.observability import get_registry

    get_registry().clear_metrics()
    cb = get_fyers_circuit_breaker()
    cb.reset()
    assert is_fyers_prime_healthy(CircuitPlane.DATA_QUOTES) is True

    cb.record_failure(429, "test_error", is_429=True, plane=CircuitPlane.DATA_QUOTES)
    cb.reset()
    get_registry().record_provider_error("fyers")
    assert is_fyers_prime_healthy(CircuitPlane.DATA_QUOTES) is False
    get_registry().clear_metrics()
    cb.reset()


def test_eod_report_uses_chanakya_ledger_and_orders_db_ssot(tmp_path, monkeypatch):
    """EODReportGenerator prioritizes chanakya_ledger.db + orders.db over empty auto_alerts.json."""
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_i_eod"))
    ol.close_orders_db()
    try:
        # Leave auto_alerts.json missing/empty, write 1 alert into chanakya_ledger.db
        store = SQLiteAlertStore(tmp_path / "p_i_eod" / "chanakya_ledger.db")
        store.save_alert(
            {
                "alert_id": "aa-s1_0dte_bo_ema-NIFTY-20261208",
                "symbol": "NFO:NIFTY26D0824500CE",
                "exchange": "NFO",
                "segment": "FNO",
                "alert_type": "S1_0DTE_BO_EMA",
                "stage": "IGNITED",
                "direction": "BULLISH",
                "ltp": 140.0,
                "trigger_level": 100.0,
                "stop_loss": 80.0,
                "target_level": 160.0,
                "achieved_milestones": ["T1"],
                "target_status": "T1_ACHIEVED",
                "created_at": "2026-12-08 11:50:00 IST",
            }
        )
        # Write 1 GG4_INDEX PAPER leg into orders.db for 2026-12-08
        ol.record_execution_tco(
            order_id="TCO-GG4-EOD-1",
            symbol="NFO:NIFTY26D0824500CE",
            exchange="NFO",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=100.0,
            fill_price=100.1,
            mode="PAPER",
            sleeve_group="GG4_INDEX",
            recorded_at="2026-12-08T06:20:00+00:00",
        )

        gen = EODReportGenerator()
        with patch.object(
            gen,
            "_get_market_context",
            return_value={
                "nifty_ltp": 24500.0,
                "nifty_change_pct": 0.2,
                "banknifty_ltp": 52000.0,
                "banknifty_change_pct": 0.1,
                "sensex_ltp": 81000.0,
                "sensex_change_pct": 0.2,
                "vix_ltp": 13.5,
                "market_posture": "NEUTRAL",
                "fii_net_cr": 0.0,
                "dii_net_cr": 0.0,
                "provenance": "TEST",
            },
        ):
            rep = gen.generate(target_date="2026-12-08", use_ai=False)

        assert rep.alerts_ssot_source == "chanakya_ledger.db"
        assert rep.total_alerts == 1
        assert rep.ignited_trades == 1
        assert rep.win_count == 1
        assert rep.execution_tco_summary["gg4_index"]["trade_count"] == 1
        md = rep.to_markdown()
        assert "Execution TCO Ledger" in md
    finally:
        ol.close_orders_db()


def test_symbol_master_trim_releases_contract_selection_bucket_cache():
    """trim_symbol_master_cache clears both _IN_MEMORY_CACHE and _UNDERLYING_BUCKET_CACHE."""
    from market.contract_selection import _UNDERLYING_BUCKET_CACHE, _get_underlying_records_index
    from market.symbol_master import (
        _IN_MEMORY_CACHE,
        _UNDERLYING_ROWS_INDEX,
        trim_symbol_master_cache,
    )

    fake_records = {f"NFO:SYM{i}CE": {"underSym": "NIFTY"} for i in range(5)}
    _IN_MEMORY_CACHE["NSE_FO"] = fake_records
    _UNDERLYING_ROWS_INDEX["NSE_FO"] = (id(fake_records), {"NIFTY": []})
    _ = _get_underlying_records_index(fake_records)
    assert len(_UNDERLYING_BUCKET_CACHE) >= 1
    evicted = trim_symbol_master_cache()
    assert evicted >= 2
    assert "NSE_FO" not in _IN_MEMORY_CACHE
    assert "NSE_FO" not in _UNDERLYING_ROWS_INDEX
    assert len(_UNDERLYING_BUCKET_CACHE) == 0


def test_index_gg4_desk_skips_214_stock_universe_and_scans_under_5s(monkeypatch):
    """INDEX_GG4_DESK restricts AutoAlertEngine scan targets strictly to GG4 index roots and runs < 5s."""
    from engine.auto_alert_engine import AutoAlertEngine

    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_GG4_DESK")
    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    targets = eng._get_prioritized_targets()
    assert targets == ["NIFTY", "BANKNIFTY", "SENSEX"]
    assert "RELIANCE" not in targets

    t0 = time.perf_counter()
    selected = eng._select_staggered_focused(targets, {}, counter_attr="_stagger_index_idx")
    elapsed = time.perf_counter() - t0
    assert selected == ["NIFTY", "BANKNIFTY", "SENSEX"]
    assert elapsed < 5.0


def test_index_screener_desk_scope_constituents_and_screener_cap(monkeypatch):
    """Option B (INDEX_SCREENER_DESK) restricts scope to 4 indices + constituents + capped Fyers screener F&O movers."""
    from types import SimpleNamespace
    from config.constants import INDEX_SCREENER_DESK_ROOTS, INDEX_SCREENER_SCREENER_CAP
    from config.discovery_policy import get_screener_desk_equities
    from engine.auto_alert_engine import AutoAlertEngine

    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_SCREENER_DESK")
    policy = get_discovery_policy()
    assert policy.index_screener_desk is True
    assert policy.fno_only is True
    assert policy.allows("FNO_INDEX") is True
    assert policy.allows("FNO_STOCK") is True
    assert policy.allows("CASH") is False
    assert policy.allows("COMMODITY") is False
    assert allows_context_symbol("NSE:MIDCPNIFTY-INDEX") is True
    assert allows_context_symbol("NSE:HDFCBANK-EQ") is True
    assert allows_context_symbol("MCX:CRUDEOIL") is False

    fake_snap = SimpleNamespace(
        provenance="LIVE",
        intraday_movers=["TATAMOTORS", "SBIN", "PERSISTENT", "DIXON"],
        derivatives_oi_leaders=["HDFCBANK", "ICICIBANK"],
        options_hot_underlyings=["INFY"],
        liquid_leaders=["RELIANCE", "TCS"],
        coiling_near_pivot=["BAJFINANCE"],
    )
    with patch(
        "market.fyers_screener_funnel.get_fyers_screener_focus_snapshot",
        return_value=fake_snap,
    ):
        eq_list = get_screener_desk_equities(
            cap=INDEX_SCREENER_SCREENER_CAP, include_constituents=True, non_blocking=True
        )
        assert "SBIN" in eq_list
        assert "HDFCBANK" in eq_list
        assert "PERSISTENT" in eq_list
        # Strictly bounded far below the 214-stock F&O universe
        assert len(eq_list) <= 50

        eng = AutoAlertEngine.__new__(AutoAlertEngine)
        assert set(eng.watched_equities) == set(eq_list)
        t0 = time.perf_counter()
        targets = eng._get_prioritized_targets()
        elapsed = time.perf_counter() - t0
        for root in INDEX_SCREENER_DESK_ROOTS:
            assert root in targets
        assert "FINNIFTY" not in targets
        assert elapsed < 5.0


def test_gamma_unpin_skips_sub4_rupee_illiquid_strikes_and_picks_nearest_liquid():
    """0DTE_GAMMA_UNPIN_SQUEEZE skips Rs 0.15 deep-OTM strikes so SL never exceeds premium."""
    from datetime import datetime
    from config.constants import IST
    from engine.detection_context import DetectionContext
    from engine.detectors.gamma_unpin_squeezer import detect_0dte_gamma_unpin

    # Ascending strikes where deepest OTM PE (25000PE @ 0.15) comes first in chain
    chain = [
        {"option_type": "PE", "strike": 25000.0, "ltp": 0.15, "oi": 500000, "delta": -0.01},
        {"option_type": "PE", "strike": 25850.0, "ltp": 48.0, "oi": 800000, "delta": -0.35},
        {"option_type": "CE", "strike": 25950.0, "ltp": 52.0, "oi": 900000, "delta": 0.40},
        {"option_type": "CE", "strike": 26500.0, "ltp": 0.10, "oi": 600000, "delta": 0.01},
    ]
    ctx = DetectionContext(
        symbol="NSE:NIFTY",
        canonical_symbol="NIFTY",
        exchange="NSE",
        segment="FNO_INDEX",
        ltp=25880.0,
        vwap=25950.0,
        option_chain=chain,
        timestamp=datetime(2026, 12, 8, 14, 15, tzinfo=IST),
        environment="TEST",
        extra_metrics={"depth_50": {"obi_50": -0.25, "micro_price_skew_bps": -0.35}},
    )
    with patch(
        "market.options.compute_chain_gex",
        return_value={
            "gex_flip_strike": 25950.0,
            "net_gex": -1000.0,
            "gamma_regime": "NEGATIVE_GAMMA_ACCELERATION",
        },
    ):
        alerts = detect_0dte_gamma_unpin(ctx)
        assert len(alerts) == 1
        a = alerts[0]
        assert a.strike == 25850.0
        assert a.option_premium == 48.0
        assert a.stop_loss < a.option_premium
        valid, reason = a.validate_data_integrity()
        assert valid is True, reason


def test_ribbon_tickers_allowed_under_index_gg4_and_screener_desk(monkeypatch):
    """Canonical index benchmarks in RIBBON_SPEC survive INDEX_GG4_DESK & INDEX_SCREENER_DESK."""
    from types import SimpleNamespace
    from market.ticker_stream import compute_ribbon_tickers

    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_GG4_DESK")
    assert allows_context_symbol("NSE:NIFTY 50") is True
    assert allows_context_symbol("NSE:NIFTY BANK") is True
    assert allows_context_symbol("BSE:SENSEX") is True
    assert allows_context_symbol("NSE:INDIA VIX") is True
    assert allows_context_symbol("NSE:NIFTY MID SELECT") is False
    assert allows_context_symbol("NSE:SBIN-EQ") is False
    assert allows_context_symbol("MCX:CRUDEOIL") is False

    requested = []
    monkeypatch.setattr(
        "market.quotes.get_quote",
        lambda syms: (
            requested.extend(syms)
            or {s: SimpleNamespace(last_price=25000.0, change=100.0, change_pct=0.4) for s in syms}
        ),
    )
    gg4_tickers = compute_ribbon_tickers()
    assert [t["symbol"] for t in gg4_tickers] == ["NIFTY", "BANKNIFTY", "SENSEX", "INDIA VIX"]
    assert all(t["ltp"] == 25000.0 for t in gg4_tickers)

    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_SCREENER_DESK")
    assert allows_context_symbol("NSE:NIFTY MID SELECT") is True
    scr_tickers = compute_ribbon_tickers()
    assert "MIDCPNIFTY" in [t["symbol"] for t in scr_tickers]
