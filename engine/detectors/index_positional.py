"""
engine/detectors/index_positional.py
────────────────────────────────────
Non-Intraday / Positional & Multi-Day Index Strategy Detector
for NIFTY, BANKNIFTY, SENSEX, and MIDCPNIFTY.

Design & Alpha Grounding:
  - Expresses multi-day (2–30 session, NRML) index views exclusively through
    defined-risk hedged structures (`BULL_CALL_SPREAD`, `BEAR_PUT_SPREAD`,
    `BULL_PUT_SPREAD`, `BEAR_CALL_SPREAD`, `CALENDAR_SPREAD`, `IRON_CONDOR`,
    `IRON_FLY`) via `index_payoff_router.select_optimal_index_payoff()`.
  - Focuses on causally verified multi-day setups proven positive in warehouse
    replay (`DARVAS_BOX_BREAKOUT`, `THREE_CANDLE_HTF_LTF`, `FAILED_SWEEP_REVERSAL`),
    enriched strictly fail-honest with EOD Participant OI and constant-tenor IV/VRP.
  - Respects effective-dated SEBI Dec-7, 2026 CAS Dispersion windows (`15:25-15:45 IST`)
    and non-expiring derivative schedules without fabricating unavailable feeds.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta
from typing import Any, Optional

import pandas as pd

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.detectors.index_positional")

CORE_INDICES: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY")


def _norm_df_cols(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    if df is None or getattr(df, "empty", True) or len(df) < 25:
        return None
    out = df.copy()
    col_map = {str(c).lower(): c for c in out.columns}
    req = {"open", "high", "low", "close"}
    if not req.issubset(col_map.keys()):
        return None
    from market.ohlcv_utils import ensure_tz_naive_index

    renamed = out.rename(columns={col_map[k]: k for k in req})
    return ensure_tz_naive_index(renamed, tz_convert="Asia/Kolkata")


def _resolve_positional_expiry(clean_sym: str, ref_dt: datetime) -> tuple[str, int]:
    """Resolve an unexpired >= 7 DTE weekly/monthly expiry date string and DTE."""
    from market.calendar import get_nearest_monthly_expiry, get_nearest_weekly_expiry

    ref_date = ref_dt.date()
    try:
        wk = get_nearest_weekly_expiry(clean_sym, ref_date=ref_date, ref_time=ref_dt.time())
        dte_wk = (wk - ref_date).days
        if dte_wk >= 7:
            return wk.strftime("%Y-%m-%d"), dte_wk
    except Exception as exc_wk:
        logger.debug("[IndexPositional] Weekly expiry lookup note for %s: %s", clean_sym, exc_wk)

    try:
        mo = get_nearest_monthly_expiry(clean_sym, ref_date=ref_date, ref_time=ref_dt.time())
        dte_mo = (mo - ref_date).days
        if dte_mo >= 5:
            return mo.strftime("%Y-%m-%d"), dte_mo
        next_month_ref = ref_date.replace(day=28) + timedelta(days=5)
        mo2 = get_nearest_monthly_expiry(clean_sym, ref_date=next_month_ref)
        return mo2.strftime("%Y-%m-%d"), max(5, (mo2 - ref_date).days)
    except Exception:
        fallback_dt = ref_date + timedelta(days=14)
        return fallback_dt.strftime("%Y-%m-%d"), 14


def _read_iv_vrp_context(clean_sym: str) -> dict[str, Any]:
    try:
        from engine.iv_surface import build_iv_surface_snapshot

        snap = build_iv_surface_snapshot(clean_sym)
        if snap and getattr(snap, "status", "UNAVAILABLE") != "UNAVAILABLE":
            return snap.to_dict()
    except Exception as exc_iv:
        logger.debug("[IndexPositional] IV surface unavailable for %s: %s", clean_sym, exc_iv)
    return {"status": "UNAVAILABLE", "vrp": None, "term_structure_slope": None, "skew_25d": None}


def _read_participant_oi_bias() -> dict[str, Any]:
    try:
        from market.participant_oi import get_latest_participant_oi

        poi = get_latest_participant_oi(force_refresh=False)
        if poi is not None:
            ratio = float(getattr(poi, "fii_index_long_ratio", 0.5) or 0.5)
            return {
                "status": "AVAILABLE",
                "as_of_date": getattr(poi, "as_of_date", None),
                "fii_index_long_ratio": ratio,
                "fii_net_index_futures": int(getattr(poi, "fii_net_index_futures", 0) or 0),
                "pro_net_index_futures": int(getattr(poi, "pro_net_index_futures", 0) or 0),
                "bias": "BULLISH" if ratio >= 0.58 else ("BEARISH" if ratio <= 0.35 else "NEUTRAL"),
            }
    except Exception as exc_poi:
        logger.debug("[IndexPositional] Participant OI unavailable: %s", exc_poi)
    return {"status": "UNAVAILABLE", "bias": "NEUTRAL"}


def detect_index_positional_setup(
    symbol: str,
    df_daily: pd.DataFrame,
    *,
    ltp: float = 0.0,
    df_hourly: Optional[pd.DataFrame] = None,
    vix: Optional[float] = None,
    option_chain: Optional[list[Any]] = None,
    as_of_dt: Optional[datetime] = None,
    participant_oi: Optional[dict[str, Any]] = None,
    iv_context: Optional[dict[str, Any]] = None,
) -> Optional[AutoAlert]:
    """Detect causal non-intraday (2–30 session, NRML) defined-risk index setups."""
    clean_sym = canonical_alert_symbol(symbol).upper()
    if clean_sym not in CORE_INDICES:
        return None

    df = _norm_df_cols(df_daily)
    if df is None or len(df) < 25:
        return None

    ref_dt = as_of_dt or datetime.now(IST)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=IST)
    else:
        ref_dt = ref_dt.astimezone(IST)

    closes = df["close"].astype(float)
    highs = df["high"].astype(float)
    lows = df["low"].astype(float)
    opens = df["open"].astype(float)

    spot = float(ltp) if ltp and ltp > 0 else float(closes.iloc[-1])
    if spot <= 0:
        return None

    from engine.feature_store import ema_series, rolling_mean_last

    ema10 = ema_series(closes, span=10)
    ema20 = ema_series(closes, span=20)
    ema50 = ema_series(closes, span=min(50, len(closes)))

    tr = pd.concat(
        [
            highs - lows,
            (highs - closes.shift(1)).abs(),
            (lows - closes.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    tr_np = tr.to_numpy(dtype=float)
    atr14_v = rolling_mean_last(tr_np, window=14, min_periods=5, default=0.0)
    atr5_v = rolling_mean_last(tr_np, window=5, min_periods=3, default=0.0)
    atr14 = atr14_v if atr14_v > 0 else spot * 0.01
    atr5 = atr5_v if atr5_v > 0 else atr14
    atr14 = max(spot * 0.0025, atr14)
    compression_ratio = float(atr5 / max(1e-6, atr14))

    c_last = float(closes.iloc[-1])
    o_last = float(opens.iloc[-1])
    h_last = float(highs.iloc[-1])
    l_last = float(lows.iloc[-1])
    e10 = float(ema10.iloc[-1])
    e20 = float(ema20.iloc[-1])
    e50 = float(ema50.iloc[-1])

    # Causal lookback windows ending STRICTLY before the current bar [-21:-1]
    prior_10_hi = float(highs.iloc[-11:-1].max())
    prior_10_lo = float(lows.iloc[-11:-1].min())
    prior_20_hi = float(highs.iloc[-21:-1].max())
    prior_20_lo = float(lows.iloc[-21:-1].min())
    prior_10_range_pct = ((prior_10_hi - prior_10_lo) / max(1.0, spot)) * 100.0
    is_coiled = compression_ratio <= 0.85 or prior_10_range_pct <= 2.8

    # Optional hourly alignment when supplied
    htf_1h_bull = True
    htf_1h_bear = True
    df_h = _norm_df_cols(df_hourly)
    if df_h is not None and len(df_h) >= 20:
        h_c = df_h["close"].astype(float)
        from engine.feature_store import ema_last

        h_e20 = ema_last(h_c.to_numpy(dtype=float), span=20)
        htf_1h_bull = float(h_c.iloc[-1]) >= h_e20 * 0.9985
        htf_1h_bear = float(h_c.iloc[-1]) <= h_e20 * 1.0015

    # Causal Setup Discovery (Darvas Breakout | 3-Candle HTF-LTF Reclaim | Failed Sweep Reversal | Range Coil)
    setup_archetype = ""
    direction = ""
    time_horizon = "SWING_SHORT"
    expected_duration = "2–5 Sessions"
    spot_sl = 0.0
    confidence = 72

    # 1. Bullish Darvas Box / Coil Breakout
    if c_last > prior_10_hi and c_last > e20 and e20 >= e50 * 0.995 and htf_1h_bull:
        setup_archetype = "DARVAS_BOX_BREAKOUT"
        direction = "BULLISH"
        time_horizon = "SWING_MID" if (c_last > prior_20_hi and e10 > e20 > e50) else "SWING_SHORT"
        expected_duration = "1–3 Weeks" if time_horizon == "SWING_MID" else "2–5 Sessions"
        spot_sl = round(max(prior_10_lo, e20 - 0.8 * atr14), 1)
        confidence = 84 if is_coiled else 78

    # 2. Bearish Darvas Box Breakdown
    elif c_last < prior_10_lo and c_last < e20 and e20 <= e50 * 1.005 and htf_1h_bear:
        setup_archetype = "DARVAS_BOX_BREAKOUT"
        direction = "BEARISH"
        time_horizon = "SWING_MID" if (c_last < prior_20_lo and e10 < e20 < e50) else "SWING_SHORT"
        expected_duration = "1–3 Weeks" if time_horizon == "SWING_MID" else "2–5 Sessions"
        spot_sl = round(min(prior_10_hi, e20 + 0.8 * atr14), 1)
        confidence = 84 if is_coiled else 78

    # 3. Three-Candle Trend Pullback & Reclaim (proven positive expectancy across options matrix)
    elif len(df) >= 25:
        c_m1, c_m2 = float(closes.iloc[-2]), float(closes.iloc[-3])
        l_m1 = float(lows.iloc[-2])
        h_m1 = float(highs.iloc[-2])
        # Bullish uptrend + pullback into EMA10/EMA20 + reclaim bar closing strong
        if (
            e10 > e20 > e50
            and htf_1h_bull
            and min(l_last, l_m1) <= e10 * 1.003
            and c_last > o_last
            and c_last > c_m1
            and c_m1 <= c_m2 * 1.002
        ):
            setup_archetype = "THREE_CANDLE_HTF_LTF"
            direction = "BULLISH"
            time_horizon = "SWING_SHORT"
            expected_duration = "2–5 Sessions"
            spot_sl = round(min(l_last, l_m1) - 0.4 * atr14, 1)
            confidence = 81
        elif (
            e10 < e20 < e50
            and htf_1h_bear
            and max(h_last, h_m1) >= e10 * 0.997
            and c_last < o_last
            and c_last < c_m1
            and c_m1 >= c_m2 * 0.998
        ):
            setup_archetype = "THREE_CANDLE_HTF_LTF"
            direction = "BEARISH"
            time_horizon = "SWING_SHORT"
            expected_duration = "2–5 Sessions"
            spot_sl = round(max(h_last, h_m1) + 0.4 * atr14, 1)
            confidence = 81

    # 4. Failed Multi-Day Sweep Reversal
    if not setup_archetype:
        low_sweep_reclaim = l_last < prior_10_lo and c_last > prior_10_lo and c_last > o_last
        high_sweep_reject = h_last > prior_10_hi and c_last < prior_10_hi and c_last < o_last
        if low_sweep_reclaim and htf_1h_bull:
            setup_archetype = "FAILED_SWEEP_REVERSAL"
            direction = "BULLISH"
            time_horizon = "SWING_SHORT"
            expected_duration = "2–5 Sessions"
            spot_sl = round(l_last - 0.35 * atr14, 1)
            confidence = 80
        elif high_sweep_reject and htf_1h_bear:
            setup_archetype = "FAILED_SWEEP_REVERSAL"
            direction = "BEARISH"
            time_horizon = "SWING_SHORT"
            expected_duration = "2–5 Sessions"
            spot_sl = round(h_last + 0.35 * atr14, 1)
            confidence = 80

    iv_meta = iv_context if iv_context is not None else _read_iv_vrp_context(clean_sym)
    vrp_val = iv_meta.get("vrp")
    ts_slope = iv_meta.get("term_structure_slope")

    # 5. Neutral Range-Bound Compression (Multi-day Iron Condor / Iron Fly)
    if not setup_archetype and is_coiled and abs(c_last - e20) / max(1.0, spot) <= 0.008:
        if vrp_val is not None and float(vrp_val) >= 0.5:
            setup_archetype = "POSITIONAL_RANGE_INCOME"
            direction = "NEUTRAL"
            time_horizon = "SWING_MID"
            expected_duration = "1–2 Weeks"
            spot_sl = round(prior_10_hi + 0.5 * atr14, 1)
            confidence = 75

    if not setup_archetype:
        return None

    poi_meta = participant_oi if participant_oi is not None else _read_participant_oi_bias()
    if poi_meta.get("status") == "AVAILABLE":
        if direction == poi_meta.get("bias"):
            confidence = min(92, confidence + 4)
        elif poi_meta.get("bias") not in ("NEUTRAL", direction) and direction != "NEUTRAL":
            confidence = max(62, confidence - 5)

    exp_date, dte_days = _resolve_positional_expiry(clean_sym, ref_dt)
    exch_spot = "BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"
    exch_opt = "BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO"

    # Effective-dated CAS derivative dispersion context (active post-Dec-7, 2026)
    cas_info: dict[str, Any] = {}
    try:
        from engine.cas_dispersion import assess_cas_dispersion_regime

        cas_info = assess_cas_dispersion_regime(clean_sym, spot=spot, as_of=ref_dt, is_expiry=False)
    except Exception as exc_cas:
        logger.debug("[IndexPositional] CAS check skipped for %s: %s", clean_sym, exc_cas)

    from engine.index_payoff_router import select_optimal_index_payoff

    payoff = select_optimal_index_payoff(
        symbol=clean_sym,
        direction=direction,
        alert_type=setup_archetype,
        spot=spot,
        vix=vix,
        vrp=float(vrp_val) if vrp_val is not None else None,
        term_structure_slope=float(ts_slope) if ts_slope is not None else None,
        dte=dte_days,
        is_compressed=is_coiled,
        expiry_date=exp_date,
        mandate_spread=True,
        build_spread_preview=True,
    )
    spread_d = payoff.spread_payload or {}
    if not spread_d:
        return None

    # Leg-expiry truth invariant: alert expiry_date MUST match actual resolved leg expiries
    spread_legs = spread_d.get("legs") or []
    leg_expiries = sorted(
        {
            str(lg.get("expiry") or lg.get("expiry_date") or "").strip()[:10]
            for lg in spread_legs
            if isinstance(lg, dict) and str(lg.get("expiry") or lg.get("expiry_date") or "").strip()
        }
    )
    if len(leg_expiries) > 1 and str(payoff.structure or "").upper() != "CALENDAR_SPREAD":
        logger.warning(
            "[IndexPositional] Rejected mixed-expiry non-calendar spread for %s (%s): %s",
            clean_sym,
            payoff.structure,
            leg_expiries,
        )
        return None
    if len(leg_expiries) == 1:
        if exp_date and leg_expiries[0] != exp_date:
            logger.info(
                "[IndexPositional] Synced alert expiry_date for %s from %s to actual leg expiry %s",
                clean_sym,
                exp_date,
                leg_expiries[0],
            )
        exp_date = leg_expiries[0]
        try:
            dte_days = max(0, (date.fromisoformat(exp_date) - ref_dt.date()).days)
        except ValueError as exc_dte:
            logger.debug("[IndexPositional] Could not parse leg expiry %s: %s", exp_date, exc_dte)

    try:
        from market.instruments import get_fno_lot_size

        lot_sz = int(get_fno_lot_size(clean_sym, expiry_date=exp_date) or 1)
    except Exception:
        lot_sz = 1

    risk_pts_spot = max(atr14 * 0.5, abs(spot - spot_sl))
    if direction == "BULLISH":
        t1_spot = round(spot + risk_pts_spot * 2.0, 1)
        t2_spot = round(spot + risk_pts_spot * 3.5, 1)
    elif direction == "BEARISH":
        t1_spot = round(max(1.0, spot - risk_pts_spot * 2.0), 1)
        t2_spot = round(max(1.0, spot - risk_pts_spot * 3.5), 1)
    else:
        t1_spot = round(spot, 1)
        t2_spot = round(spot, 1)

    max_loss = float(spread_d.get("max_loss", 0.0) or 0.0)
    max_profit = float(spread_d.get("max_profit", 0.0) or 0.0)
    rr_ratio = float(spread_d.get("risk_reward_ratio", 0.0) or 0.0)
    net_cashflow = float(spread_d.get("net_cashflow", 0.0) or 0.0)
    flow_type = str(spread_d.get("flow_type", "") or "").upper()
    net_debit_unit = float(spread_d.get("net_debit_per_unit", 0.0) or 0.0)
    strike_width = 0.0
    if len(spread_legs) >= 2:
        try:
            k0 = float(spread_legs[0].get("strike", 0.0) or 0.0)
            k1 = float(spread_legs[1].get("strike", 0.0) or 0.0)
            if k0 > 0 and k1 > 0:
                strike_width = abs(k1 - k0)
        except Exception:
            strike_width = 0.0

    spread_unit_plan: dict[str, Any] = {}
    if flow_type == "NET_DEBIT" and net_debit_unit > 0:
        spread_sl_unit = round(max(1.0, net_debit_unit * 0.5), 2)
        spread_unit_plan = {
            "entry_price": round(net_debit_unit, 2),
            "stop_loss": spread_sl_unit,
            "net_debit_per_unit": round(net_debit_unit, 2),
        }
        if strike_width > net_debit_unit:
            max_gain_unit = strike_width - net_debit_unit
            spread_unit_plan.update(
                {
                    "strike_width": round(strike_width, 2),
                    "target_1": round(net_debit_unit + max_gain_unit * 0.50, 2),
                    "target_2": round(net_debit_unit + max_gain_unit * 0.75, 2),
                    "target_3": round(strike_width, 2),
                }
            )
    elif flow_type == "NET_CREDIT":
        net_credit_unit = (
            abs(net_debit_unit) if net_debit_unit != 0 else (abs(net_cashflow) / max(1, lot_sz))
        )
        if net_credit_unit > 0:
            max_loss_unit = (
                round(max(1.0, max_loss / max(1, lot_sz)), 2)
                if max_loss > 0
                else round(net_credit_unit * 2.0, 2)
            )
            spread_unit_plan = {
                "entry_price": round(net_credit_unit, 2),
                "stop_loss": max_loss_unit,
                "net_credit": round(net_credit_unit, 2),
                "target_1": round(net_credit_unit * 0.50, 2),
                "target_2": round(net_credit_unit * 0.20, 2),
                "target_3": 0.0,
            }

    is_test_env = bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )
    has_live_chain = str(payoff.pricing_provenance) == "LIVE_CHAIN"
    is_live_alert = bool(has_live_chain and not is_test_env)
    env_label = "LIVE" if is_live_alert else ("TEST" if is_test_env else "RESEARCH_ONLY")

    variant_slug = f"{direction.lower()}-{payoff.structure.lower().replace('_', '-')}"
    alert_id = generate_alert_id(
        clean_sym,
        "INDEX_POSITIONAL_SPREAD",
        session_date=ref_dt.date(),
        variant=variant_slug,
    )

    legs_summary = " / ".join(
        f"{lg.get('side')} {int(float(lg.get('strike', 0)))}{lg.get('option_type')}"
        for lg in (spread_d.get("legs") or [])
    )
    headline = (
        f"📅 POSITIONAL {clean_sym} {payoff.structure.replace('_', ' ')} "
        f"[{time_horizon}] ({exp_date})"
    )
    summary = (
        f"{setup_archetype.replace('_', ' ')} on {clean_sym} @ ₹{spot:,.1f} ({expected_duration}). "
        f"Legs: {legs_summary}. Max Profit ₹{max_profit:,.0f} / Max Risk ₹{max_loss:,.0f} "
        f"(R:R 1:{rr_ratio:.2f})."
    )

    return AutoAlert(
        alert_id=alert_id,
        alert_type="INDEX_POSITIONAL_SPREAD",
        stage="CONFIRMED"
        if payoff.pricing_provenance in ("LIVE_CHAIN", "MIXED_CHAIN_AND_BS")
        else "STALK",
        symbol=clean_sym,
        exchange=exch_opt,
        segment="FNO_INDEX",
        direction=direction,
        derivative_type="SPREAD",
        preferred_vehicle="DEFINED_RISK_SPREAD",
        time_horizon=time_horizon,
        headline=headline,
        summary=summary,
        ltp=spot,
        trigger_level=spot,
        target_level=t1_spot,
        stop_loss=spot_sl,
        underlying_spot=spot,
        underlying_sl=spot_sl,
        structural_spot_sl=spot_sl,
        expiry_date=exp_date,
        expiry_type="MONTHLY" if clean_sym in ("BANKNIFTY", "MIDCPNIFTY") else "WEEKLY_PLUS",
        lot_size=lot_sz,
        confidence=confidence,
        is_live=is_live_alert,
        environment=env_label,
        market_status="CAS_DISPERSION"
        if cas_info.get("is_cas_dispersion_window")
        else "POSITIONAL",
        created_at=ref_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        metrics={
            "strategy": payoff.structure,
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "archetype": setup_archetype,
            "product": "NRML",
            "expected_duration": expected_duration,
            "dte": dte_days,
            "vrp": vrp_val,
            "term_structure_slope": ts_slope,
            "compression_ratio": round(compression_ratio, 3),
            "atr_daily": round(atr14, 2),
            "atr_timeframe": "day",
            "spot": spot,
            "spot_invalidation_anchor": spot_sl,
            "underlying_sl": spot_sl,
            "structural_spot_sl": spot_sl,
            "target_1_spot": t1_spot,
            "target_2_spot": t2_spot,
            "hedged_spread": spread_d,
            "optimal_payoff": payoff.to_dict(),
            "spread_pricing_provenance": payoff.pricing_provenance,
            "participant_oi": poi_meta,
            "iv_surface": iv_meta,
            "cas_dispersion": cas_info,
            "spot_exchange": exch_spot,
            "max_profit_rupees": max_profit,
            "max_loss_rupees": max_loss,
            "net_cashflow_rupees": net_cashflow,
            "net_credit": round(max(0.0, -net_cashflow), 2),
            "risk_reward_ratio": rr_ratio,
        },
        actionable_plan={
            "action": payoff.structure,
            "product": "NRML",
            "expected_duration": expected_duration,
            "expiry_date": exp_date,
            "instrument_type": "OPTION_SPREAD",
            "preferred_vehicle": "DEFINED_RISK_SPREAD",
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "hedged_spread_required": True,
            "hedged_spread": spread_d,
            "spot_invalidation_anchor": spot_sl,
            "underlying_sl": spot_sl,
            "structural_spot_sl": spot_sl,
            "target_1_spot": t1_spot,
            "target_2_spot": t2_spot,
            **spread_unit_plan,
            "recommended_action": f"Positional NRML {payoff.structure}: {legs_summary}",
            "profit_rule": "Take 60–75% max profit on spreads or roll before expiry week; honor EOD spot invalidation.",
        },
    )
