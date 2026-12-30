"""
engine/constituent_lead_lag.py
────────────────────────────
Read-only heavyweight constituent impulse & VWAP leadership analytics for NSE/BSE index options,
plus canonical 7-archetype setup lifecycle classifier (`STALK -> PRIMED -> IGNITED -> EXPIRED_STALK`).
"""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any, Optional

from engine.alert_identity import canonical_alert_symbol

logger = logging.getLogger("engine.feature_bus")

INDEX_CONSTITUENT_WEIGHTS: dict[str, dict[str, float]] = {
    "NIFTY": {
        "HDFCBANK": 0.125,
        "RELIANCE": 0.088,
        "ICICIBANK": 0.085,
        "INFY": 0.058,
        "BHARTIARTL": 0.044,
        "LT": 0.042,
        "TCS": 0.039,
        "ITC": 0.038,
        "AXISBANK": 0.031,
        "SBIN": 0.031,
    },
    "BANKNIFTY": {
        "HDFCBANK": 0.285,
        "ICICIBANK": 0.240,
        "SBIN": 0.105,
        "AXISBANK": 0.095,
        "KOTAKBANK": 0.090,
        "INDUSINDBK": 0.045,
    },
    "MIDCPNIFTY": {
        "PERSISTENT": 0.078,
        "FEDERALBNK": 0.069,
        "DIXON": 0.064,
        "POLYCAB": 0.061,
        "COFORGE": 0.058,
        "AUBANK": 0.055,
        "HDFCAMC": 0.052,
        "ASHOKLEY": 0.049,
        "MAXHEALTH": 0.047,
        "CONCOR": 0.044,
    },
    "SENSEX": {
        "HDFCBANK": 0.148,
        "RELIANCE": 0.122,
        "ICICIBANK": 0.105,
        "INFY": 0.072,
        "TCS": 0.052,
        "LT": 0.049,
        "BHARTIARTL": 0.045,
        "SBIN": 0.039,
        "AXISBANK": 0.038,
        "KOTAKBANK": 0.032,
    },
    "FINNIFTY": {
        "HDFCBANK": 0.280,
        "ICICIBANK": 0.220,
        "BAJFINANCE": 0.095,
        "SBIN": 0.075,
        "AXISBANK": 0.070,
        "KOTAKBANK": 0.065,
    },
}


def compute_constituent_lead_lag(
    index_symbol: str,
    quotes_map: Optional[dict[str, Any]] = None,
    *,
    as_of_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """Compute read-only constituent-weighted impulse & VWAP leadership for index derivatives."""
    clean_idx = canonical_alert_symbol(index_symbol).upper()
    weights = INDEX_CONSTITUENT_WEIGHTS.get(clean_idx)
    if not weights:
        return {"index": clean_idx, "status": "UNSUPPORTED", "lead_bias": "NEUTRAL"}

    try:
        from config.constants import IST as _IST
        from market.rule_schedule import (
            cash_continuous_close,
            derivative_close,
            is_cas_derivative_dispersion_window,
            is_cas_window,
        )

        ref_dt = as_of_dt if as_of_dt is not None else datetime.now(_IST)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=_IST)
        else:
            ref_dt = ref_dt.astimezone(_IST)
        cash_close_t = cash_continuous_close(ref_dt.date(), cas_eligible=True)
        deriv_close_t = derivative_close(ref_dt.date())
        if (
            is_cas_window(ref_dt)
            or is_cas_derivative_dispersion_window(ref_dt)
            or (cash_close_t <= ref_dt.time() <= deriv_close_t)
        ):
            return {
                "index": clean_idx,
                "status": "CAS_FROZEN",
                "cas_frozen": True,
                "lead_bias": "NEUTRAL",
                "constituents_reporting": 0,
                "reason": "Cash constituents frozen during CAS / post-cash-close derivative window",
            }
    except Exception as exc_cas:
        logger.debug("[FeatureBus] CAS constituent freeze check skipped: %s", exc_cas)

    q_source = quotes_map
    if q_source is None:
        try:
            from market.quotes import get_quote

            req = [f"NSE:{sym}" for sym in weights]
            q_source = get_quote(req, ws_only=True) or {}
        except Exception as exc_q:
            logger.debug("[FeatureBus] Constituent WS quote lookup unavailable: %s", exc_q)
            q_source = {}

    total_w = 0.0
    weighted_chg = 0.0
    bullish_vwap_w = 0.0
    bearish_vwap_w = 0.0
    recent_5m_w = 0.0
    recent_5m_ret_sum = 0.0
    reporting = 0

    mm = None
    try:
        from engine.market_matrix import get_market_matrix

        mm = get_market_matrix()
    except Exception as exc_mm:
        logger.debug("[FeatureBus] MarketMatrix unavailable for lead-lag: %s", exc_mm)

    for sym, w in weights.items():
        q = q_source.get(f"NSE:{sym}") or q_source.get(sym)
        if q is None:
            continue
        if isinstance(q, dict):
            ltp = float(q.get("last_price") or q.get("ltp") or 0.0)
            vwap = float(q.get("vwap") or 0.0)
            chg = float(q.get("change_pct") or 0.0)
        else:
            ltp = float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
            vwap = float(getattr(q, "vwap", 0.0) or 0.0)
            chg = float(getattr(q, "change_pct", 0.0) or 0.0)

        if ltp <= 0:
            continue
        reporting += 1
        total_w += w
        weighted_chg += w * chg
        if vwap > 0:
            if ltp > vwap:
                bullish_vwap_w += w
            elif ltp < vwap:
                bearish_vwap_w += w

        if mm is not None:
            try:
                mm_df = mm.get_candles_df(sym, timeframe="5m", limit=4)
                if mm_df is not None and len(mm_df) >= 2:
                    col_c = "close" if "close" in mm_df.columns else "Close"
                    col_o = "open" if "open" in mm_df.columns else "Open"
                    last_c = float(mm_df[col_c].iloc[-1])
                    base_o = float(mm_df[col_o].iloc[max(-len(mm_df), -3)])
                    # Guard against contaminating mock quote unit tests with mismatched live MarketMatrix
                    if base_o > 0 and last_c > 0 and abs(ltp - last_c) / max(1.0, ltp) < 0.025:
                        recent_5m_w += w
                        recent_5m_ret_sum += w * ((last_c - base_o) / base_o * 100.0)
            except Exception as exc_rc:
                logger.debug(
                    "[FeatureBus] Recent 5m constituent return skipped for %s: %s", sym, exc_rc
                )

    if reporting == 0 or total_w <= 0.0:
        return {
            "index": clean_idx,
            "status": "UNAVAILABLE",
            "lead_bias": "NEUTRAL",
            "constituents_reporting": 0,
        }

    norm_impulse = weighted_chg / total_w
    bull_pct = (bullish_vwap_w / total_w) * 100.0
    bear_pct = (bearish_vwap_w / total_w) * 100.0
    recent_imp = (recent_5m_ret_sum / recent_5m_w) if recent_5m_w > 0 else None

    if norm_impulse >= 0.25 and bull_pct >= 60.0:
        bias = "BULLISH_LEAD"
    elif norm_impulse <= -0.25 and bear_pct >= 60.0:
        if recent_imp is not None and recent_imp >= 0.08:
            bias = "NEUTRAL"
        else:
            bias = "BEARISH_LEAD"
    else:
        bias = "NEUTRAL"

    conc_payload: dict[str, Any] = {"status": "UNAVAILABLE", "concentrated_distortion": False}
    try:
        from engine.expiry_distortion_shield import evaluate_heavyweight_concentration

        conc_payload = evaluate_heavyweight_concentration(clean_idx, q_source).to_dict()
    except Exception as exc_conc:
        logger.debug(
            "[FeatureBus] Heavyweight concentration skipped for %s: %s", clean_idx, exc_conc
        )

    return {
        "index": clean_idx,
        "status": "AVAILABLE",
        "constituents_reporting": reporting,
        "coverage_weight_pct": round(total_w * 100.0, 1),
        "weighted_impulse_pct": round(norm_impulse, 3),
        "recent_5m_impulse_pct": round(recent_imp, 3) if recent_imp is not None else None,
        "bullish_vwap_weight_pct": round(bull_pct, 1),
        "bearish_vwap_weight_pct": round(bear_pct, 1),
        "lead_bias": bias,
        "expiry_distortion": conc_payload,
    }


def evaluate_index_constituent_confluence(
    index_symbol: str,
    direction: str,
    quotes_map: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Evaluate whether index heavyweight constituents lead or oppose a directional thesis."""
    ll = compute_constituent_lead_lag(index_symbol, quotes_map=quotes_map)
    if ll.get("status") != "AVAILABLE":
        return {
            **ll,
            "aligned": False,
            "strongly_aligned": False,
            "opposed": False,
        }

    is_bull = str(direction or "BULLISH").upper() in ("BULLISH", "BUY", "LONG", "CE")
    lb = ll.get("lead_bias", "NEUTRAL")
    w_imp = float(ll.get("weighted_impulse_pct", 0.0) or 0.0)
    bull_w = float(ll.get("bullish_vwap_weight_pct", 0.0) or 0.0)
    bear_w = float(ll.get("bearish_vwap_weight_pct", 0.0) or 0.0)

    recent_imp = ll.get("recent_5m_impulse_pct")
    if is_bull:
        aligned = lb == "BULLISH_LEAD" or (w_imp >= 0.20 and bull_w >= 60.0)
        strongly_aligned = lb == "BULLISH_LEAD" and w_imp >= 0.35 and bull_w >= 65.0
        opposed = (
            lb == "BEARISH_LEAD"
            and w_imp <= -0.30
            and bear_w >= 65.0
            and not (recent_imp is not None and float(recent_imp) >= 0.08)
        )
    else:
        aligned = lb == "BEARISH_LEAD" or (w_imp <= -0.20 and bear_w >= 60.0)
        strongly_aligned = lb == "BEARISH_LEAD" and w_imp <= -0.35 and bear_w >= 65.0
        opposed = (
            lb == "BULLISH_LEAD"
            and w_imp >= 0.30
            and bull_w >= 65.0
            and not (recent_imp is not None and float(recent_imp) <= -0.08)
        )

    return {
        **ll,
        "aligned": aligned,
        "strongly_aligned": strongly_aligned,
        "opposed": opposed,
    }


def classify_setup_lifecycle(
    shared_features: Optional[dict[str, Any]],
    *,
    distance_atr: Optional[float] = None,
    extension_atr: Optional[float] = None,
    breakout_confirmed: bool = False,
    lead_aligned: bool = False,
    no_chase_atr: float = 0.35,
) -> str:
    """Universal 7-archetype staging classifier: STALK -> PRIMED -> IGNITED -> EXPIRED_STALK."""
    if extension_atr is not None and extension_atr > no_chase_atr:
        return "EXPIRED_STALK"

    feats = shared_features or {}
    coiling = bool(feats.get("kc_squeeze_on") or feats.get("nr7"))
    vol_ratio = float(feats.get("vol_ratio") or 0.0)

    if breakout_confirmed:
        return "IGNITED"
    if distance_atr is not None:
        d_abs = abs(float(distance_atr))
        if d_abs <= 0.35 and (coiling or lead_aligned or vol_ratio >= 1.15):
            return "PRIMED"
        if d_abs <= 0.80:
            return "STALK"
    hint = str(feats.get("pre_breakout_stage") or "").upper()
    if hint in ("STALK", "PRIMED", "IGNITED"):
        return hint
    return "STALK"
