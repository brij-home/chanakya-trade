"""Wave 16 P0 correctness & safety regression tests.

Covers the 20 code-verified defects remediated from the Dec 19, 2026
calibration, confluence, pricing, GEX, sizing, and admission audit.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd


def test_options_chain_integrity_0dte_intraday_is_valid(monkeypatch):
    """0DTE expiry-day chain during IST market hours must NOT be flagged EXPIRED."""
    from engine.options_chain_integrity import validate_options_chain
    import market.clock_sync as cs_mod

    # 2026-12-15 (Tuesday NIFTY weekly expiry) at 11:00 IST (05:30 UTC)
    monkeypatch.setattr(
        cs_mod,
        "exchange_now_utc",
        lambda: datetime(2026, 12, 15, 5, 30, tzinfo=timezone.utc),
    )
    rows = [
        {
            "strike": 24450.0 + i * 50.0,
            "option_type": opt,
            "bid": 100.0,
            "ask": 101.0,
            "iv_pct": 14.0,
            "oi": 50000,
            "volume": 10000,
        }
        for i in range(-3, 4)
        for opt in ("CE", "PE")
    ]
    report = validate_options_chain(
        "NIFTY",
        expiry="2026-12-15",
        underlying_price=24500.0,
        chain_rows=rows,
    )
    assert report.gate_results["expiry_in_future"] is True

    # Same expiry AFTER 15:30 IST (10:05 UTC) MUST be expired
    monkeypatch.setattr(
        cs_mod,
        "exchange_now_utc",
        lambda: datetime(2026, 12, 15, 10, 5, tzinfo=timezone.utc),
    )
    expired_report = validate_options_chain(
        "NIFTY",
        expiry="2026-12-15",
        underlying_price=24500.0,
        chain_rows=rows,
    )
    assert expired_report.gate_results["expiry_in_future"] is False


def test_black76_theta_sign_and_0dte_iv_solver():
    """Black-76 deep-ITM theta carries +r * price (positive discounting unwind) and solves 0DTE IV."""
    from market.option_pricing_kernel import black76_greeks_raw, solve_implied_vol_black76

    res = black76_greeks_raw(
        forward=30000.0,
        strike=20000.0,
        t_years=0.5,
        sigma=0.05,
        rate=0.06,
        option_type="CE",
        theta_days_basis=365.0,
    )
    assert res["theta"] > 0.0
    expected_daily = (0.06 * res["price"]) / 365.0
    assert abs(res["theta"] - expected_daily) < 1e-3

    # 0DTE IV solver accepts sub-day dte_days > 0 (e.g., 3 hours left)
    dte_3h = 3.0 / 24.0
    theo = black76_greeks_raw(
        forward=24500.0,
        strike=24500.0,
        t_years=dte_3h / 365.0,
        sigma=0.18,
        rate=0.06,
        option_type="CE",
    )["price"]
    solved = solve_implied_vol_black76(
        market_price=theo,
        forward=24500.0,
        strike=24500.0,
        dte_days=dte_3h,
        risk_free_rate=0.06,
        option_type="CE",
    )
    assert solved is not None
    assert abs(solved - 0.18) < 0.002


def test_gex_dex_vex_cex_sign_and_unit_consistency():
    """Put DEX uses -delta (not 1-delta); GEX matches vectorized 0.01 scale; VEX/CEX match call/put."""
    from analysis.gex import (
        compute_cex_at_strike,
        compute_dex_at_strike,
        compute_gex_at_strike,
        compute_vex_at_strike,
    )

    dex_put = compute_dex_at_strike(oi=1000, delta=-0.40, spot=24500.0, lot_size=65, is_call=False)
    expected_dex = round(0.40 * 24500.0 * 1000 * 65 / 1e7, 2)
    assert dex_put == expected_dex

    gex_call = compute_gex_at_strike(oi=1000, gamma=0.001, spot=24500.0, lot_size=65, is_call=True)
    expected_gex = round(0.001 * (24500.0**2) * 0.01 * 1000 * 65 / 1e7, 2)
    assert gex_call == expected_gex

    vex_c = compute_vex_at_strike(oi=1000, vanna=0.5, spot=24500.0, lot_size=65, is_call=True)
    vex_p = compute_vex_at_strike(oi=1000, vanna=0.5, spot=24500.0, lot_size=65, is_call=False)
    assert vex_c == vex_p < 0

    cex_c = compute_cex_at_strike(
        oi=1000, charm_daily=0.02, spot=24500.0, lot_size=65, is_call=True
    )
    cex_p = compute_cex_at_strike(
        oi=1000, charm_daily=0.02, spot=24500.0, lot_size=65, is_call=False
    )
    assert cex_c == cex_p < 0


def test_fit_sabr_smile_for_surface_works_with_real_api():
    """iv_surface_store.fit_sabr_smile_for_surface calls real analysis.vol_surface.calibrate_sabr."""
    from engine.iv_surface_store import fit_sabr_smile_for_surface

    chain = [
        SimpleNamespace(strike=24200.0, option_type="PE", iv=17.5),
        SimpleNamespace(strike=24350.0, option_type="PE", iv=16.0),
        SimpleNamespace(strike=24500.0, option_type="PE", iv=14.8),
        SimpleNamespace(strike=24650.0, option_type="CE", iv=14.2),
        SimpleNamespace(strike=24800.0, option_type="CE", iv=14.6),
    ]
    fit = fit_sabr_smile_for_surface(chain, spot=24500.0, dte_days=5.0, underlying="NIFTY")
    assert fit is not None
    assert fit["strikes_used"] == 5
    assert fit["alpha"] > 0
    assert fit["provenance"] == "HAGAN_SABR_2002"
    assert math.isfinite(fit["rmse_vol_pts"])


def test_defined_risk_spread_has_flow_type_property():
    """DefinedRiskSpread exposes flow_type matching to_dict()."""
    from engine.defined_risk_spreads import DefinedRiskSpread, SpreadLeg

    leg_l = SpreadLeg("NIFTY24500CE", "CE", 24500.0, "BUY", 150.0, 65, 65, dte=5)
    leg_s = SpreadLeg("NIFTY24600CE", "CE", 24600.0, "SELL", 100.0, 65, 65, dte=5)
    sp = DefinedRiskSpread(
        strategy_name="BULL_CALL_SPREAD",
        underlying="NIFTY",
        spot_price=24500.0,
        lot_size=65,
        legs=[leg_l, leg_s],
        net_debit_or_credit=3250.0,
        max_profit=3250.0,
        max_loss=3250.0,
        risk_reward_ratio=1.0,
        breakeven_points=[24550.0],
        capital_required=3250.0,
        sentiment="BULLISH",
        thesis="Test debit spread",
    )
    assert sp.flow_type == "NET_DEBIT"
    assert sp.to_dict()["flow_type"] == "NET_DEBIT"


def test_dynamic_risk_beta_does_not_inflate_and_handles_none_capital():
    """Beta <= 1.0 must never inflate target_risk_pct; capital=None returns 0 qty cleanly."""
    from engine.dynamic_risk import calculate_hierarchical_position_size

    res_none = calculate_hierarchical_position_size(
        symbol="NIFTY",
        entry_price=24500.0,
        stop_loss=24450.0,
        capital=None,
        target_risk_pct=1.5,
    )
    assert res_none["shares"] == 0
    assert res_none["lots"] == 0
    assert res_none["risk_pct"] <= 1.5

    res_bench = calculate_hierarchical_position_size(
        symbol="NIFTY",
        entry_price=24500.0,
        stop_loss=24450.0,
        capital=500000.0,
        target_risk_pct=1.5,
    )
    assert res_bench["risk_pct"] <= 1.5


def test_episodic_kelly_requires_50_samples_and_caps_quarter_kelly(monkeypatch):
    """calculate_episodic_kelly_position_size never applies >1.0x Kelly or N<50 empirical edge."""
    from engine.position_sizer import calculate_episodic_kelly_position_size
    import engine.episodic_memory as em_mod

    store = em_mod.get_episodic_memory_store()
    monkeypatch.setattr(
        store,
        "query_analogous_episodes",
        lambda *a, **k: SimpleNamespace(
            sample_size=10,
            win_rate_pct=90.0,
            avg_mfe_r=3.0,
            avg_mae_r=0.5,
            confidence_calibration="HIGH_EDGE",
            heuristic_recommendation="Test",
        ),
    )
    res_small = calculate_episodic_kelly_position_size(
        symbol="NIFTY",
        direction="BULLISH",
        entry_price=150.0,
        stop_loss=120.0,
        capital=200000.0,
    )
    assert res_small.quarter_kelly_multiplier == 1.0
    assert res_small.raw_kelly_fraction == 0.0

    monkeypatch.setattr(
        store,
        "query_analogous_episodes",
        lambda *a, **k: SimpleNamespace(
            sample_size=80,
            win_rate_pct=85.0,
            avg_mfe_r=3.0,
            avg_mae_r=0.5,
            confidence_calibration="HIGH_EDGE",
            heuristic_recommendation="Test",
        ),
    )
    res_large = calculate_episodic_kelly_position_size(
        symbol="NIFTY",
        direction="BULLISH",
        entry_price=150.0,
        stop_loss=120.0,
        capital=200000.0,
    )
    assert 0.0 < res_large.quarter_kelly_multiplier <= 0.25


def test_regime_shift_event_alert_id_and_optional_vix():
    """create_regime_shift_event puts symbol before alert_type and allows vix_level=None."""
    from web.domain_events import create_regime_shift_event

    evt = create_regime_shift_event(
        from_regime="BALANCED_RANGE",
        to_regime="VOLATILE_EXPANSION",
        vix_level=None,
        reason="MCX CHOP test",
    )
    assert evt.alert_id.lower().startswith("aa-regime-shift-india_vix")
    assert evt.metrics["vix"] is None
    assert "UNAVAILABLE" in evt.headline


def test_order_flow_computes_real_vpin_not_default_050(monkeypatch):
    """analyze_order_flow populates VPIN from compute_vpin (or UNAVAILABLE when empty)."""
    import analysis.order_flow as of_mod
    import market.history as mh_mod
    import market.quotes as mq_mod

    idx = pd.date_range("2026-12-18 09:15", periods=40, freq="5min")
    df = pd.DataFrame(
        {
            "open": np.linspace(100, 105, 40),
            "high": np.linspace(100.5, 105.5, 40),
            "low": np.linspace(99.5, 104.5, 40),
            "close": np.linspace(100.2, 105.2, 40),
            "volume": np.full(40, 10000.0),
        },
        index=idx,
    )
    monkeypatch.setattr(mh_mod, "get_historical_data", lambda *a, **k: df)
    monkeypatch.setattr(mq_mod, "get_ltp", lambda *a, **k: 105.2)

    snap = of_mod.analyze_order_flow("RELIANCE")
    assert snap.toxicity_regime != ""
    assert snap.vpin != 0.50 or snap.toxicity_regime == "UNAVAILABLE"
