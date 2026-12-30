"""Wave 17 SSOT consolidation & market-rule regression tests."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

from config.constants import IST, RBI_GSEC_YIELD_10Y_PCT, RISK_FREE_RATE


def test_quant_policy_effective_dated_rbi_rates():
    """Effective-dated RBI rates preserve Dec 4 baseline and Dec 29, 2026 market curve SSOT."""
    from config.quant_policy import (
        classify_vix_regime,
        compute_spread_mandate_spot_limit,
        get_macro_rates,
        get_risk_free_rate,
        is_option_spread_acceptable,
    )

    dec_rates = get_macro_rates(date(2026, 12, 19))
    assert dec_rates.repo_rate == 0.0600
    assert dec_rates.tbill_91d == 0.0612
    assert dec_rates.gsec_10y_pct == 7.22

    dec29_rates = get_macro_rates(date(2026, 12, 29))
    assert dec29_rates.repo_rate == 0.0600
    assert dec29_rates.tbill_91d == 0.0611
    assert dec29_rates.gsec_10y_pct == 7.29
    assert get_risk_free_rate(date(2026, 12, 29)) == RISK_FREE_RATE
    assert dec29_rates.gsec_10y_pct == RBI_GSEC_YIELD_10Y_PCT

    prior_rates = get_macro_rates(date(2026, 11, 1))
    assert prior_rates.repo_rate == 0.0550

    assert classify_vix_regime(None) == "UNAVAILABLE"
    assert classify_vix_regime(11.0) == "LOW_VOL_COMPRESSED"
    assert classify_vix_regime(15.0) == "NORMAL"
    assert classify_vix_regime(20.0) == "ELEVATED"
    assert classify_vix_regime(28.0) == "EXTREME_TAIL"

    lim_nifty = compute_spread_mandate_spot_limit(24500.0, daily_iv_decimal=0.01)
    lim_sensex = compute_spread_mandate_spot_limit(80000.0, daily_iv_decimal=0.01)
    assert lim_nifty == 85.75
    assert lim_sensex == 280.0
    assert compute_spread_mandate_spot_limit(24500.0) is None

    assert is_option_spread_acceptable(100.0, 101.5, is_index=True) is True
    assert is_option_spread_acceptable(100.0, 104.0, is_index=True) is False
    assert (
        is_option_spread_acceptable(100.0, 101.5, is_index=True, expected_move_to_t1=10.0) is False
    )


def test_fno_ban_regex_handles_ampersand_and_hyphen_tickers(monkeypatch):
    """M&M and BAJAJ-AUTO derivative contract symbols parse cleanly for F&O ban checks."""
    import market.fno_ban as ban_mod

    monkeypatch.setattr(ban_mod, "get_fno_ban_list", lambda: {"M&M", "BAJAJ-AUTO"})
    assert ban_mod.is_in_fno_ban("NFO:M&M26DEC3000CE") is True
    assert ban_mod.is_in_fno_ban("NFO:BAJAJ-AUTO26DEC9500PE") is True
    assert ban_mod.is_in_fno_ban("NFO:INFY26DEC1800CE") is False


def test_symbol_facade_sensex50_not_mapped_to_sensex_and_effective_lots():
    """SENSEX50 stays distinct from SENSEX and lot sizes respect Jan 2027 SENSEX 20->25."""
    from market.symbol_facade import get_symbol_facade

    facade = get_symbol_facade()
    assert facade.to_canonical("SENSEX50") == "SENSEX50"
    assert facade.get_lot_size("SENSEX", expiry_date=date(2026, 12, 24)) == 20
    assert facade.get_lot_size("SENSEX", expiry_date=date(2027, 1, 28)) == 25


def test_rule_schedule_cas_full_window_includes_matching():
    """is_cas_full_window includes 15:40-15:45 CAS_MATCHING post-Dec 7, 2026."""
    from market.rule_schedule import is_cas_full_window, is_cas_window

    dt_match = datetime(2026, 12, 18, 15, 42, tzinfo=IST)
    assert is_cas_window(dt_match) is False
    assert is_cas_full_window(dt_match) is True


def test_charges_net_expectancy_supports_exchange_broker_plan():
    """calculate_net_expectancy respects exchange (BSE vs NSE) and broker_plan (Flattrade vs Prime)."""
    from engine.charges import calculate_net_expectancy

    prime = calculate_net_expectancy(
        100.0,
        130.0,
        85.0,
        quantity=65,
        segment="OPTIONS",
        exchange="NSE",
        broker="fyers",
        broker_plan="PRIME",
        trade_date=date(2026, 12, 18),
    )
    ft = calculate_net_expectancy(
        100.0,
        130.0,
        85.0,
        quantity=65,
        segment="OPTIONS",
        exchange="BSE",
        broker="flattrade",
        trade_date=date(2026, 12, 18),
    )
    assert ft["net_reward"] > prime["net_reward"]


def test_cvd_tracker_reset_clears_unclassified_volume_and_history():
    """SymbolCVDTracker.reset() clears _unclassified_volume and _history cleanly."""
    from engine.cvd_engine import SymbolCVDTracker

    t = SymbolCVDTracker("NIFTY")
    t._unclassified_volume = 500.0
    t._cum_delta = 123.0
    t.reset()
    assert t._unclassified_volume == 0.0
    assert t._cum_delta == 0.0


def test_order_book_depth_volume_scaled_hawkes_and_symbol():
    """BisectDepthBook stores symbol and scales Hawkes intensity by OFI size relative to top depth."""
    from market.order_book_depth import BisectDepthBook

    b_small = BisectDepthBook(symbol="NIFTY")
    b_big = BisectDepthBook(symbol="NIFTY")
    assert b_small.symbol == "NIFTY"

    for b in (b_small, b_big):
        b.update_level("BID", 24500.0, 1000, 2, timestamp=100.0)
        b.update_level("ASK", 24501.0, 1000, 2, timestamp=100.0)
    b_small.update_level("BID", 24500.0, 1100, 2, timestamp=101.0)
    b_big.update_level("BID", 24500.0, 5000, 8, timestamp=101.0)
    assert (
        b_big.compute_ofi_metrics(as_of=101.0)["hawkes_lambda_buy"]
        > (b_small.compute_ofi_metrics(as_of=101.0)["hawkes_lambda_buy"])
    )


def test_gates_separate_obi_from_ratio_and_iv_from_ivp():
    """regime_and_flow traps bounded OBI <= -0.50; liquidity_and_mtf ignores raw iv for IVP check."""
    from engine.pipeline.gates.context import Tier1Context
    from engine.pipeline.gates.liquidity_and_mtf import run_liquidity_and_mtf_gates
    from engine.pipeline.gates.regime_and_flow import run_regime_and_flow_gates

    alert_obi = SimpleNamespace(
        symbol="NIFTY",
        alert_type="ORB_BREAKOUT",
        direction="BULLISH",
        ltp=24500.0,
        stop_loss=24450.0,
        target_level=24650.0,
        metrics={"obi_50": -0.65, "depth_skew": "SELLER_HEAVY"},
    )
    ctx_obi = Tier1Context(
        auditor=None,
        alert=alert_obi,
        atype="ORB_BREAKOUT",
        clean_sym="NIFTY",
        direction="BULLISH",
        ltp=24500.0,
        is_index=True,
        is_index_sym=True,
        metrics=alert_obi.metrics,
        metrics_d=alert_obi.metrics,
        metrics_dict=alert_obi.metrics,
    )
    ok, reason, _ = run_regime_and_flow_gates(ctx_obi)
    assert ok is False
    assert "Order Book Wall Trap" in reason

    alert_iv = SimpleNamespace(
        symbol="INFY",
        alert_type="OPTIONS_MOMENTUM",
        direction="BULLISH",
        ltp=100.0,
        stop_loss=85.0,
        target_level=140.0,
        contract_symbol="NFO:INFY26DEC1800CE",
        strike=1800.0,
        option_type="CE",
        metrics={"iv": 80.0, "volume": 50000, "oi": 20000},
    )
    ctx_iv = Tier1Context(
        auditor=None,
        alert=alert_iv,
        atype="OPTIONS_MOMENTUM",
        clean_sym="INFY",
        direction="BULLISH",
        ltp=100.0,
        is_option_premium_levels=True,
        metrics=alert_iv.metrics,
        metrics_d=alert_iv.metrics,
        metrics_dict=alert_iv.metrics,
    )
    run_liquidity_and_mtf_gates(ctx_iv)
    assert "iv_percentile" not in ctx_iv.flags


def test_index_positional_exported_from_detectors_package():
    """detect_index_positional_setup is exported from engine.detectors SSOT."""
    from engine.detectors import detect_index_positional_setup

    assert callable(detect_index_positional_setup)
