"""
tests/test_signal_validity_and_pullback_rca.py
──────────────────────────────────────────────
Regression tests for signal validity & coherence RCA (2026-12-07):
  1. Liquidity Inversion isolates today's session bars (rejects 09:27 15m triggers built on prior-day bars)
     and requires actual pullback/wick absorption when failed_sweep_type is omitted.
  2. Liquidity Inversion separates daily change_pct from VWAP distance in headlines, propagates
     structural_spot_sl strictly below the limit entry zone, stages PRIMED when spot is extended above
     the pullback zone, and never leaks estimated 3-DTE fallback option prices.
  3. PullbackLevelResolver keeps structural SL strictly outside the limit entry band (bull & bear).
  4. OptionResolver single-stock fallback respects intrinsic value + monthly DTE/stock IV.
  5. AlertModel.is_do_not_miss rejects low-EV (< +0.50R), estimated option plans, and unconstructed
     mandatory hedged spreads.
"""

from datetime import datetime
from unittest.mock import patch

import pandas as pd

from config.constants import IST
from engine.alert_model import AutoAlert
from engine.detectors.liquidity_inversion import detect_liquidity_inversion
from engine.option_resolver import resolve_option_contract
from engine.pullback_level_resolver import resolve_pullback_entry


def test_liquidity_inversion_rejects_prior_day_bars_at_open():
    """At 09:27 IST with only 1 today 15m bar and prior-day bars, liquidity inversion must return None."""
    idx = pd.to_datetime(
        [
            "2026-12-04 15:00:00",
            "2026-12-04 15:15:00",
            "2026-12-07 09:15:00",
        ]
    ).tz_localize(IST)
    df = pd.DataFrame(
        {
            "open": [370.0, 372.0, 375.0],
            "high": [373.0, 375.0, 379.0],
            "low": [369.5, 371.5, 374.0],
            "close": [372.0, 374.5, 378.3],
            "volume": [100000.0, 120000.0, 280000.0],
        },
        index=idx,
    )
    res = detect_liquidity_inversion(
        symbol="ETERNAL",
        df=df,
        ltp=378.3,
        vwap=376.7,
        change_pct=1.8,
        rvol=2.7,
        now_dt=datetime(2026, 12, 7, 9, 27, 5, tzinfo=IST),
    )
    assert res is None


def test_liquidity_inversion_headline_vwap_coherence_and_no_estimated_option():
    """Verify real session bars with absorption emit coherent VWAP tag, valid spot SL, and no synthetic option."""
    idx = pd.to_datetime(
        [
            "2026-12-07 09:15:00",
            "2026-12-07 09:20:00",
            "2026-12-07 09:25:00",
        ]
    ).tz_localize(IST)
    # Bar 1 sweeps below open and closes strong near high (lower-wick bear-trap absorption)
    df = pd.DataFrame(
        {
            "open": [3920.0, 3935.0, 3938.0],
            "high": [3940.0, 3948.0, 3960.0],
            "low": [3918.0, 3926.0, 3935.0],
            "close": [3936.0, 3945.0, 3957.0],
            "volume": [100000.0, 150000.0, 260000.0],
        },
        index=idx,
    )
    with patch("market.options.get_options_chain", return_value=[]):
        alert = detect_liquidity_inversion(
            symbol="TATAELXSI",
            df=df,
            ltp=3957.0,
            vwap=3929.0,
            change_pct=3.9,
            rvol=3.5,
            now_dt=datetime(2026, 12, 7, 9, 30, 0, tzinfo=IST),
            day_high=3960.0,
            day_low=3918.0,
        )

    assert alert is not None
    # Must never mislabel daily +3.9% as "+3.9% above VWAP"
    assert "+3.9% above VWAP" not in alert.headline
    assert "Day +3.9%" in alert.headline
    assert "+0.7% vs VWAP" in alert.headline
    # Must NOT attach synthetic/estimated option contract
    assert alert.contract_symbol is None
    # Structural spot SL must sit strictly below the pullback entry zone and below spot
    ez_min = alert.metrics["entry_zone_min"]
    assert alert.structural_spot_sl is not None
    assert alert.structural_spot_sl < ez_min
    assert alert.structural_spot_sl < alert.underlying_spot
    assert alert.actionable_plan.get("spot_invalidation_anchor") is not None
    # Spot (3957) is above pullback entry_zone_max, so alert is staged PRIMED (do-not-chase watch)
    ez_max = alert.metrics["entry_zone_max"]
    if 3957.0 > ez_max:
        assert alert.stage == "PRIMED"
        assert "[PRIMED WAIT-PULLBACK]" in alert.headline


def test_pullback_level_resolver_sl_strictly_outside_entry_zone():
    """Structural SL must never lie inside or above a bullish limit entry zone (or below a bearish one)."""
    bull_plan = resolve_pullback_entry(
        symbol="ETERNAL",
        direction="BULLISH",
        spot=378.3,
        vwap=376.7,
        day_high=379.0,
        day_low=373.0,
        prefer_options=False,
    )
    assert bull_plan.stop_loss < bull_plan.entry_zone_min <= bull_plan.entry_zone_max

    bear_plan = resolve_pullback_entry(
        symbol="ETERNAL",
        direction="BEARISH",
        spot=372.0,
        vwap=374.5,
        day_high=377.0,
        day_low=371.5,
        prefer_options=False,
    )
    assert bear_plan.stop_loss > bear_plan.entry_zone_max >= bear_plan.entry_zone_min


def test_option_resolver_stock_fallback_respects_intrinsic_value():
    """Research/test fallback for ITM stock option must exceed intrinsic value (never below spot-strike)."""
    with patch("market.options.get_options_chain", return_value=[]):
        res = resolve_option_contract(
            symbol="TATAELXSI",
            spot=3941.0,
            direction="BULLISH",
            prefer_options=True,
            india_vix=14.5,
            strike_tier="DEEP_ITM",
            require_listed_contract=False,
            ref_time=datetime(2026, 12, 7, 9, 27, 0, tzinfo=IST),
        )
    assert res is not None
    assert res.is_estimated is True
    intrinsic = max(0.0, 3941.0 - res.strike)
    assert res.entry_premium > intrinsic


def test_is_do_not_miss_blocks_low_ev_estimated_and_unhedged_spread():
    """Low EV, estimated options, and missing mandatory spread legs must never receive DO NOT MISS."""
    low_ev = AutoAlert(
        alert_id="aa-liqinv-test-20261207",
        alert_type="LIQUIDITY_INVERSION",
        stage="IGNITED",
        symbol="ETERNAL",
        exchange="NFO",
        direction="BULLISH",
        headline="Test",
        summary="Test",
        ltp=5.0,
        trigger_level=5.0,
        target_level=7.75,
        stop_loss=3.9,
        confidence=90,
        metrics={"expected_value_r": 0.25},
        actionable_plan={"risk_reward": "1:2.5"},
    )
    assert low_ev.is_do_not_miss is False

    est_opt = AutoAlert(
        alert_id="aa-est-test-20261207",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="TATAELXSI",
        exchange="NFO",
        direction="BULLISH",
        headline="Test",
        summary="Test",
        ltp=24.1,
        trigger_level=24.1,
        target_level=37.36,
        stop_loss=18.8,
        confidence=90,
        actionable_plan={"risk_reward": "1:2.5", "option_plan": {"is_estimated": True}},
    )
    assert est_opt.is_do_not_miss is False

    unhedged_mandate = AutoAlert(
        alert_id="aa-od-hindzinc-20261207",
        alert_type="OPENING_DRIVE_IGNITION",
        stage="PRIMED",
        symbol="HINDZINC",
        exchange="NFO",
        direction="BULLISH",
        headline="Test",
        summary="Test",
        ltp=14.4,
        trigger_level=12.66,
        target_level=22.3,
        stop_loss=10.4,
        confidence=96,
        metrics={"execution_style_mandate": "HEDGED_SPREAD_MANDATORY"},
        actionable_plan={
            "risk_reward": "1:4.3",
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
        },
    )
    assert unhedged_mandate.is_do_not_miss is False
