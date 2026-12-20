"""Wave 23 tests: Smart Exit Policy (wall/theta/IV/0DTE VWAP^3), Unified Regime Hysteresis,
Drawdown Throttle, Multi-Leg Credit Safety, Level Ladder Straddle/VA enrichment, and IV honesty.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from config.constants import IST


def test_expiry_vwap_brownian_cubic_variance_scaling():
    """Arithmetic 30m VWAP remaining variance scales as (T_rem/30)^3."""
    from engine.expiry_vwap_tracker import compute_indicative_expiry_vwap
    from engine.smart_exit_policy import evaluate_expiry_vwap_exit_tightening

    dt_15 = datetime(2026, 12, 15, 15, 15, tzinfo=IST)
    snap_15 = compute_indicative_expiry_vwap(
        "NIFTY", samples=[(24500.0, 100.0)], live_spot=24510.0, as_of_dt=dt_15, is_expiry=True
    )
    assert snap_15.effective_variance_scale == pytest.approx(0.125, abs=0.002)

    tight = evaluate_expiry_vwap_exit_tightening(
        "NIFTY",
        samples=[(24500.0, 100.0)],
        live_spot=24510.0,
        as_of_dt=dt_15,
        is_expiry=True,
        in_profit=True,
    )
    assert tight["action"] == "TIGHTEN_TRAIL"

    dt_20 = datetime(2026, 12, 15, 15, 20, tzinfo=IST)
    mon = evaluate_expiry_vwap_exit_tightening(
        "NIFTY",
        samples=[(24500.0, 100.0)],
        live_spot=24510.0,
        as_of_dt=dt_20,
        is_expiry=True,
        in_profit=True,
    )
    assert mon["action"] == "MONETIZE_PIN"
    assert mon["snapshot"]["effective_variance_scale"] == pytest.approx(
        (10.0 / 30.0) ** 3, abs=0.002
    )


def test_option_target_calibration_no_synthetic_iv():
    """Missing live IV returns None from price_option_scenario_grid (zero fabricated 0.16/0.22)."""
    from engine.option_target_calibration import (
        compute_option_adr_headroom_targets,
        price_option_scenario_grid,
    )

    assert (
        price_option_scenario_grid(
            spot=24500.0,
            strike=24500.0,
            opt_ltp=150.0,
            underlying_sl=24400.0,
            underlying_t1=24700.0,
            option_type="CE",
            dte_days=3,
            iv=None,
        )
        is None
    )
    cal = compute_option_adr_headroom_targets(
        spot=24500.0,
        opt_ltp=150.0,
        opt_sl=120.0,
        raw_t1=240.0,
        option_type="CE",
        strike=24500.0,
        dte_days=3,
        iv=None,
        spot_atr=180.0,
    )
    assert cal.theta_drag_pct is None


def test_regime_aware_wall_exit_and_mirror_symmetry():
    """Positive GEX books 50% at wall; Negative GEX + OI unwind trails through squeeze fuel."""
    from engine.smart_exit_policy import evaluate_regime_aware_wall_exit

    book_bull = evaluate_regime_aware_wall_exit(
        direction="BULLISH",
        spot=24495.0,
        wall_price=24500.0,
        atr_15m=40.0,
        net_gex_regime="POSITIVE",
        wall_oi_change=15000.0,
    )
    book_bear = evaluate_regime_aware_wall_exit(
        direction="BEARISH",
        spot=24505.0,
        wall_price=24500.0,
        atr_15m=40.0,
        net_gex_regime="POSITIVE",
        wall_oi_change=15000.0,
    )
    assert book_bull.action == "BOOK_50_AT_WALL"
    assert book_bear.action == "BOOK_50_AT_WALL"
    assert book_bull.distance_atr == book_bear.distance_atr

    trail_sq = evaluate_regime_aware_wall_exit(
        direction="BULLISH",
        spot=24495.0,
        wall_price=24500.0,
        atr_15m=40.0,
        net_gex_regime="NEGATIVE",
        wall_oi_change=-25000.0,
        mlofi_aligned=True,
    )
    assert trail_sq.action == "TRAIL_THROUGH_WALL"


def test_theta_scaled_time_stop_and_iv_crush_check():
    """Time-stop scales with spread/theta burn; IV crush warns stagnant long options."""
    from engine.smart_exit_policy import (
        compute_theta_scaled_time_stop_secs,
        evaluate_iv_crush_deterioration,
    )

    s_spread, _ = compute_theta_scaled_time_stop_secs(
        is_0dte=False, is_afternoon_0dte=False, is_spread=True
    )
    s_fast, _ = compute_theta_scaled_time_stop_secs(
        is_0dte=False,
        is_afternoon_0dte=False,
        theta_per_day=-80.0,
        unit_risk_pts=30.0,
    )
    s_0dte_pm, _ = compute_theta_scaled_time_stop_secs(is_0dte=True, is_afternoon_0dte=True)
    assert s_spread == 3600.0
    assert s_fast == 900.0
    assert s_0dte_pm == 480.0

    crush = evaluate_iv_crush_deterioration(entry_iv=22.0, current_iv=16.5, pnl_pct=-6.0)
    assert crush["triggered"] is True
    assert crush["status"] == "IV_CRUSH_EXIT"


def test_unified_regime_state_hysteresis_and_sleeve_routing():
    """Regime state requires 2-bar confirmation to flip BALANCE <-> TREND; shocks override immediately."""
    from engine.unified_regime_state import reset_all, update_unified_regime_state

    reset_all()
    s1 = update_unified_regime_state("NIFTY", cpr_type="WIDE", net_gex_regime="POSITIVE")
    assert s1.state == "BALANCE"
    assert "S3_0DTE_GEX_FLY" in s1.allowed_sleeves

    # Single trend bar holds BALANCE (1/2 hysteresis)
    s2 = update_unified_regime_state(
        "NIFTY", cpr_type="NARROW", adx_14=30.0, net_gex_regime="NEGATIVE"
    )
    assert s2.state == "BALANCE"
    assert s2.transitioned is False

    # Second consecutive trend bar transitions cleanly -> TREND
    s3 = update_unified_regime_state(
        "NIFTY", cpr_type="NARROW", adx_14=31.0, net_gex_regime="NEGATIVE"
    )
    assert s3.state == "TREND"
    assert s3.transitioned is True
    assert "S1_0DTE_BO_EMA" in s3.allowed_sleeves

    # Event shock overrides immediately (fail-safe)
    s4 = update_unified_regime_state("NIFTY", event_shield_active=True)
    assert s4.state == "SHOCK_EVENT"
    assert s4.prefer_defined_risk_spread is True
    reset_all()


def test_drawdown_throttle_and_multileg_credit_safety():
    """Drawdown step-down throttles/halts cleanly; credit safety blocks naked short gamma & wide BBO."""
    from engine.defined_risk_spreads import verify_multileg_credit_safety
    from engine.dynamic_risk import evaluate_intraday_drawdown_throttle

    assert (
        evaluate_intraday_drawdown_throttle(realized_r_today=0.0, consecutive_losses_today=0)[
            "size_multiplier"
        ]
        == 1.0
    )
    assert (
        evaluate_intraday_drawdown_throttle(realized_r_today=-1.6, consecutive_losses_today=1)[
            "action"
        ]
        == "HALF_SIZE"
    )
    assert (
        evaluate_intraday_drawdown_throttle(realized_r_today=-2.6, consecutive_losses_today=3)[
            "action"
        ]
        == "STAND_DOWN"
    )
    assert (
        evaluate_intraday_drawdown_throttle(
            realized_r_today=-0.5, consecutive_losses_today=1, same_strike_stops=2
        )["action"]
        == "BLOCK_REENTRY"
    )

    # Naked short call rejected
    bad_naked = verify_multileg_credit_safety(
        [
            {"side": "SELL", "option_type": "CE", "bid": 100.0, "ask": 101.0, "lots": 1},
            {"side": "SELL", "option_type": "PE", "bid": 95.0, "ask": 96.0, "lots": 1},
        ]
    )
    assert bad_naked["approved"] is False
    assert "Naked short gamma" in bad_naked["reason"]

    # Valid Iron Fly passes when BBO & margin clear
    ok_fly = verify_multileg_credit_safety(
        [
            {"side": "SELL", "option_type": "CE", "bid": 100.0, "ask": 101.0, "lots": 1},
            {"side": "BUY", "option_type": "CE", "bid": 40.0, "ask": 40.8, "lots": 1},
            {"side": "SELL", "option_type": "PE", "bid": 95.0, "ask": 96.0, "lots": 1},
            {"side": "BUY", "option_type": "PE", "bid": 38.0, "ask": 38.8, "lots": 1},
        ],
        broker_margin_available=150000.0,
        required_margin=95000.0,
    )
    assert ok_fly["approved"] is True


def test_level_ladder_includes_straddle_and_value_area():
    """extract_structural_levels incorporates STRADDLE_HIGH/LOW and PD_VAH/VAL cleanly."""
    from engine.level_state_machine import extract_structural_levels

    idx = pd.date_range("2026-12-18 09:15", periods=15, freq="5min")
    df = pd.DataFrame(
        {"open": 24500.0, "high": 24520.0, "low": 24480.0, "close": 24510.0, "volume": 1000.0},
        index=idx,
    )
    dl = SimpleNamespace(
        pdh=24600.0,
        pdl=24400.0,
        pdc=24500.0,
        vah=24560.0,
        val=24440.0,
        straddle={"expected_high": 24680.0, "expected_low": 24320.0},
    )
    names = {lv.name for lv in extract_structural_levels(df, daily_levels=dl)}
    assert {"PD_VAH", "PD_VAL", "STRADDLE_HIGH", "STRADDLE_LOW"}.issubset(names)
