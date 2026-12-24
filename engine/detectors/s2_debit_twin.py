"""
engine/detectors/s2_debit_twin.py
─────────────────────────────────
SHADOW-only mirror sleeve (`S2_PM_PB_DR`) for `S2_PM_PB_CR` when VRP is negative
(`IV_ATM - RV20 <= -0.30 pts`).

When implied volatility is cheap relative to realized volatility, selling a credit
spread (`S2_PM_PB_CR`) gets skipped by `VRP_NON_POSITIVE`. This default-OFF shadow
twin expresses the same EMA20 + VWAP pullback outside Initial Balance via a
defined-risk vertical DEBIT spread (`BULL_CALL_SPREAD` / `BEAR_PUT_SPREAD`,
0.55 long delta / 0.25 short delta) on LIVE_CHAIN L2-verified quotes only.

Safety contracts:
  - Default-OFF feature flag (`S2_PM_PB_DR_SHADOW_ENABLED=1` to emit).
  - Strictly `is_live=False`, `environment="PAPER"`, `calibration_tier="SHADOW_RESEARCH_ONLY"`.
  - Uses expiry-dated `get_lot_size()` (Jan 2027 SENSEX 20->25 safe).
  - Zero fabricated IV, premiums, or fills.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Optional

import numpy as np
import pandas as pd

from engine.alert_identity import generate_alert_id
from engine.alert_model import AutoAlert
from engine.feature_store import ema_values
from engine.position_sizer import get_lot_size

logger = logging.getLogger("chanakya.detectors.s2_debit_twin")

_S2_DR_ALLOWED_INDICES = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"})


def is_s2_pm_pb_dr_shadow_enabled() -> bool:
    """Default-OFF opt-in flag for SHADOW-only `S2_PM_PB_DR` emission."""
    return str(os.environ.get("S2_PM_PB_DR_SHADOW_ENABLED", "")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def evaluate_s2_pm_pb_dr_shadow(
    *,
    clean_sym: str,
    spot: float,
    df_today: Optional[pd.DataFrame],
    ib_data: Any,
    chain_list: Optional[list[Any]],
    eff_iv: Optional[float],
    rv20: Optional[float],
    dte_val: int,
    exp_date_str: str,
    now_dt: datetime,
    slot: str,
    force_enable: bool = False,
) -> Optional[AutoAlert]:
    """Build a SHADOW-only vertical debit spread when EMA20/VWAP pullback occurs under VRP <= -0.30."""
    if not (force_enable or is_s2_pm_pb_dr_shadow_enabled()):
        return None
    if clean_sym not in _S2_DR_ALLOWED_INDICES:
        return None
    if eff_iv is None or rv20 is None or df_today is None or len(df_today) < 6:
        return None
    vrp_val = round(float(eff_iv) - float(rv20), 2)
    if vrp_val > -0.30:
        return None
    if not chain_list:
        return None

    col_o = "open" if "open" in df_today.columns else "Open"
    col_h = "high" if "high" in df_today.columns else "High"
    col_l = "low" if "low" in df_today.columns else "Low"
    col_c = "close" if "close" in df_today.columns else "Close"
    col_v = (
        "volume"
        if "volume" in df_today.columns
        else ("Volume" if "Volume" in df_today.columns else None)
    )

    closes = df_today[col_c].astype(float).to_numpy()
    highs = df_today[col_h].astype(float).to_numpy()
    lows = df_today[col_l].astype(float).to_numpy()
    opens = df_today[col_o].astype(float).to_numpy()
    vols = (
        df_today[col_v].astype(float).clip(lower=1.0).to_numpy() if col_v else np.ones(len(closes))
    )

    ema20 = ema_values(closes, span=20)
    ema_cur = float(ema20[-1])
    ema_prev3 = float(ema20[-4] if len(ema20) >= 4 else ema20[0])
    tp = (highs + lows + closes) / 3.0
    vwap_cur = float(np.sum(tp * vols) / max(1.0, float(np.sum(vols))))
    c_cur = float(spot or closes[-1])
    h_cur, l_cur, o_cur = float(highs[-1]), float(lows[-1]), float(opens[-1])

    bull_pb = (
        c_cur > float(ib_data.ib_high)
        and c_cur > vwap_cur
        and ema_cur > ema_prev3
        and l_cur <= ema_cur * 1.0015
        and c_cur >= ema_cur
        and c_cur >= o_cur
    )
    bear_pb = (
        c_cur < float(ib_data.ib_low)
        and c_cur < vwap_cur
        and ema_cur < ema_prev3
        and h_cur >= ema_cur * 0.9985
        and c_cur <= ema_cur
        and c_cur <= o_cur
    )
    if bull_pb == bear_pb:
        return None

    is_bull = bull_pb
    direction = "BULLISH" if is_bull else "BEARISH"
    strat_name = "BULL_CALL_SPREAD" if is_bull else "BEAR_PUT_SPREAD"
    opt_type = "CE" if is_bull else "PE"

    from engine.defined_risk_spreads import build_defined_risk_spread, verify_spread_l2_quotes
    from engine.spread_tco_gate import estimate_spread_roundtrip_tco_inr

    lot_sz = max(1, int(get_lot_size(clean_sym, expiry_date=exp_date_str) or 1))
    spread = build_defined_risk_spread(
        underlying=clean_sym,
        spot_price=c_cur,
        strategy=strat_name,
        iv=max(0.10, min(0.60, float(eff_iv) / 100.0)),
        dte=max(0, int(dte_val)),
        lot_size=lot_sz,
        num_lots=1,
        expiry_date=exp_date_str,
        long_delta=0.55,
        wing_delta=0.25,
        chain_contracts=chain_list,
    )
    if len(spread.legs) < 2 or spread.net_debit_or_credit <= 0:
        return None
    if spread.pricing_provenance != "LIVE_CHAIN" or spread.quoted_legs_count < 2:
        return None
    l2_ok, _ = verify_spread_l2_quotes(spread, chain_list, legs_filter="ALL")
    if not l2_ok:
        return None

    exch = "BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO"
    est_tco = estimate_spread_roundtrip_tco_inr(
        [(float(leg.ltp), int(leg.qty), leg.side) for leg in spread.legs],
        exchange=exch,
        trade_date=now_dt.date(),
    )
    debit_tot = float(spread.net_debit_or_credit)
    max_profit = max(0.0, float(spread.max_profit) - est_tco)
    max_loss = max(1.0, debit_tot + est_tco)
    net_rr = round(max_profit / max_loss, 2)
    if net_rr < 1.25:
        return None

    debit_per_unit = round(debit_tot / lot_sz, 2)
    long_leg = next((leg for leg in spread.legs if leg.side == "BUY"), spread.legs[0])
    spot_sl = (
        round(min(vwap_cur, ema_cur * 0.997, c_cur * 0.996), 2)
        if is_bull
        else round(max(vwap_cur, ema_cur * 1.003, c_cur * 1.004), 2)
    )
    spot_t1 = round(
        c_cur + (abs(c_cur - float(ib_data.ib_midpoint)) * (1.5 if is_bull else -1.5)), 2
    )
    no_chase_spot = round(c_cur + (abs(c_cur - ema_cur) * (0.35 if is_bull else -0.35)), 2)

    spread_dict = spread.to_dict()
    spread_dict["golden_goose_sleeve"] = "S2_PM_PB_DR"
    spread_dict["est_roundtrip_tco_inr"] = est_tco

    alert = AutoAlert(
        alert_id=generate_alert_id(
            clean_sym,
            "INITIAL_BALANCE_BREAKOUT",
            variant=f"pm_pb_dr_{direction.lower()[:4]}_{slot}",
        ),
        alert_type="INITIAL_BALANCE_BREAKOUT",
        stage="EARLY_WARNING",
        symbol=clean_sym,
        exchange=exch,
        direction=direction,
        derivative_type="SPREAD",
        preferred_vehicle="DEFINED_RISK_SPREAD",
        headline=f"[SHADOW S2_PM_PB_DR] {clean_sym} {strat_name} @ {long_leg.strike:.0f} {opt_type} (Debit ₹{debit_tot:,.0f}, net R:R 1:{net_rr:.2f})",
        summary=(
            f"SHADOW-only debit twin under negative VRP ({vrp_val:+.2f} pts): spot holding "
            f"{'above' if is_bull else 'below'} EMA20 (₹{ema_cur:,.1f}) & VWAP (₹{vwap_cur:,.1f}). "
            f"Est round-trip TCO ₹{est_tco:.0f}; net R:R 1:{net_rr:.2f}."
        ),
        ltp=c_cur,
        trigger_level=c_cur,
        target_level=spot_t1,
        stop_loss=spot_sl,
        no_chase_boundary=no_chase_spot,
        strike=float(long_leg.strike),
        option_type=opt_type,
        contract_symbol=long_leg.symbol,
        expiry_date=exp_date_str,
        segment="FNO_INDEX",
        lot_size=lot_sz,
        option_premium=debit_per_unit,
        underlying_spot=c_cur,
        confidence=78,
        created_at=now_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        is_live=False,
        environment="PAPER",
        actionable_plan={
            "action": f"SHADOW_{strat_name}",
            "preferred_vehicle": "DEFINED_RISK_SPREAD",
            "strategy": strat_name,
            "golden_goose_sleeve": "S2_PM_PB_DR",
            "hedged_spread": spread_dict,
            "entry_price": debit_per_unit,
            "stop_loss": round(debit_per_unit * 0.50, 2),
            "target_1": round(debit_per_unit * (1.0 + min(2.0, net_rr)), 2),
            "spot_stop_loss": spot_sl,
            "spot_target_1": spot_t1,
            "no_chase_boundary": no_chase_spot,
            "risk_reward": f"1:{net_rr:.2f}",
        },
        metrics={
            "strategy": strat_name,
            "golden_goose_sleeve": "S2_PM_PB_DR",
            "calibration_tier": "SHADOW_RESEARCH_ONLY",
            "dte": int(dte_val),
            "iv_atm": round(float(eff_iv), 2),
            "rv20": round(float(rv20), 2),
            "vrp": vrp_val,
            "est_roundtrip_tco_inr": est_tco,
            "net_debit": round(debit_tot, 2),
            "net_rr": net_rr,
            "lot_size": lot_sz,
            "hedged_spread": spread_dict,
        },
    )
    alert.hedged_spread = spread_dict
    return alert
