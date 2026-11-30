"""
tests/test_p6_horizon_and_option_calibration.py — Phase P6 Verification Suite
=============================================================================
Validates:
  1. Single-authority HorizonSpec separation (SCALP/INTRADAY vs SWING/POSITIONAL).
  2. Honest UNAVAILABLE overnight gap statistics on <20 daily rows; valid p95/haircut on >=20 rows.
  3. Black-76 scenario pricing grid (theta_drag_pct, scenario_rr) & Swing ADR bypass.
  4. OptionResolver Black-76 fallback + Swing DTE/delta preference + VIX spread compatibility.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import pandas as pd

from engine.horizon_policy import compute_overnight_gap_risk, resolve_horizon_spec
from engine.option_resolver import resolve_option_contract
from engine.option_target_calibration import (
    compute_option_adr_headroom_targets,
    price_option_scenario_grid,
)


@dataclass
class _StubContract:
    symbol: str
    strike: float
    option_type: str
    last_price: float
    expiry: str
    delta: float
    iv: float = 16.0
    bid: float = 0.0
    ask: float = 0.0


def test_p6_horizon_policy_separation_and_gap_risk():
    scalp = resolve_horizon_spec(timeframe="5m")
    intra = resolve_horizon_spec(horizon="INTRADAY")
    swing = resolve_horizon_spec(horizon="SWING_SHORT")
    pos = resolve_horizon_spec(horizon="POSITIONAL")

    assert scalp.is_intraday is True and intra.is_intraday is True
    assert swing.is_intraday is False and pos.is_intraday is False
    assert swing.min_dte >= 5 and pos.min_dte >= 15
    assert swing.target_cap_mode == "MULTI_DAY_ATR"
    assert intra.target_cap_mode == "SESSION_ADR_CAPPED"
    assert pos.overnight_gap_haircut < swing.overnight_gap_haircut < intra.overnight_gap_haircut

    # Short frame -> honest UNAVAILABLE
    short_df = pd.DataFrame({"open": [100.0] * 10, "close": [100.0] * 10})
    assert compute_overnight_gap_risk(short_df)["status"] == "UNAVAILABLE"

    # Large overnight gap sample -> size haircut < 1.0
    rows = []
    px = 100.0
    for i in range(30):
        gap = 3.2 if i in (5, 15, 25) else 0.4
        o = px * (1.0 + gap / 100.0)
        c = o + 0.5
        rows.append((o, c))
        px = c
    gap_df = pd.DataFrame(rows, columns=["open", "close"])
    gr = compute_overnight_gap_risk(gap_df)
    assert gr["status"] == "AVAILABLE"
    assert gr["gap_p95_pct"] >= 3.0
    assert gr["recommended_size_scale"] < 1.0


def test_p6_black76_scenario_and_swing_vs_intraday_calibration():
    scen = price_option_scenario_grid(
        spot=25000.0,
        strike=25000.0,
        opt_ltp=150.0,
        underlying_sl=24880.0,
        underlying_t1=25240.0,
        option_type="CE",
        dte_days=4,
        iv=15.5,
        horizon="INTRADAY",
    )
    assert scen.scenario_t1_premium > 150.0
    assert scen.scenario_sl_premium < 150.0
    assert scen.theta_drag_pct >= 0.0
    assert scen.scenario_rr > 1.0

    # Swing target must NOT be capped down by intraday ADR limit
    intra_cal = compute_option_adr_headroom_targets(
        spot=25000.0,
        opt_ltp=180.0,
        opt_sl=135.0,
        raw_t1=420.0,
        option_type="CE",
        strike=25000.0,
        dte_days=7,
        iv=16.0,
        spot_atr=180.0,
        horizon="INTRADAY",
    )
    swing_cal = compute_option_adr_headroom_targets(
        spot=25000.0,
        opt_ltp=180.0,
        opt_sl=135.0,
        raw_t1=420.0,
        option_type="CE",
        strike=25000.0,
        dte_days=14,
        iv=16.0,
        spot_atr=180.0,
        horizon="SWING_SHORT",
    )
    assert intra_cal.was_adr_capped is True
    assert swing_cal.was_adr_capped is False
    assert swing_cal.calibrated_t1 > intra_cal.calibrated_t1


def test_p6_option_resolver_swing_dte_selection_and_scenario():
    near_exp = (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")
    far_exp = (date.today() + timedelta(days=14)).strftime("%Y-%m-%d")
    chain = [
        _StubContract(
            "NSE:NIFTY_NEAR_25000CE", 25000.0, "CE", 90.0, near_exp, delta=0.50, bid=89.5, ask=90.5
        ),
        _StubContract(
            "NSE:NIFTY_FAR_24900CE", 24900.0, "CE", 295.0, far_exp, delta=0.64, bid=294.0, ask=296.0
        ),
        _StubContract(
            "NSE:NIFTY_FAR_25000CE", 25000.0, "CE", 220.0, far_exp, delta=0.52, bid=219.0, ask=221.0
        ),
    ]
    plan = resolve_option_contract(
        symbol="NIFTY",
        spot=25000.0,
        direction="BULLISH",
        underlying_sl=24850.0,
        underlying_target=25400.0,
        india_vix=14.5,
        contracts_override=chain,
        horizon="SWING_SHORT",
        dte_days=14,
    )
    assert plan is not None
    assert plan.horizon == "SWING_SHORT"
    assert plan.expiry == far_exp
    assert plan.strike == 24900.0  # Swing prefers higher-delta ITM contract over near 0DTE
    assert plan.theta_drag_pct is not None
    assert plan.scenario_rr is not None and plan.scenario_rr > 0
