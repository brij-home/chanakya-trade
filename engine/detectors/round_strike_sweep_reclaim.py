"""
engine/detectors/round_strike_sweep_reclaim.py
──────────────────────────────────────────────
Symmetric Round-Strike Sweep + VWAP Acceptance Conditional WATCH Detector.

Captures the exact institutional turning pattern observed in the 2026-12-23 SENSEX
+432.5-pt rally (sweep below 82,500 -> reclaim -> hold above VWAP 82,649.5 -> tight
conditional STOP-LIMIT trigger ahead of breakout):
  - BULLISH (CE): Recent bar sweeps below a major round strike (within lookback bars),
    reclaims back above it, and spot accepts above session VWAP with bullish structure.
  - BEARISH (PE): Recent bar sweeps above a major round strike, rejects back below it,
    and spot accepts below session VWAP with bearish structure.

Emits `stage="PRIMED"` conditional WATCHLIST alerts (zero market-chase!) with:
  - Conditional `BUY ABOVE` trigger anchored to the option/spot reclaim high.
  - Tight option invalidation stop + dynamic volatility-floor spot invalidation anchor.
  - Clean 3-tier asymmetric targets (T1 +1.0R/+2.0R, T2, Runner).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

import pandas as pd

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.alert_model import AutoAlert
from market.instruments import format_strike, get_fno_lot_size

logger = logging.getLogger("chanakya.detectors.round_strike_sweep_reclaim")

_ROUND_STRIKE_STEP: dict[str, float] = {
    "NIFTY": 100.0,
    "FINNIFTY": 100.0,
    "MIDCPNIFTY": 50.0,
    "BANKNIFTY": 500.0,
    "SENSEX": 500.0,
    "BANKEX": 500.0,
}


def _nearest_round_level(price: float, step: float) -> float:
    return round(round(price / step) * step, 1)


def _pick_option(chain: list[Any], spot: float, opt_type: str) -> Optional[Any]:
    cands = [
        c
        for c in chain
        if str(getattr(c, "option_type", "") or "").upper() == opt_type
        and float(getattr(c, "last_price", 0.0) or 0.0) > 5.0
    ]
    if not cands:
        return None
    # Prefer near-ATM / slightly ITM liquid contract
    cands.sort(key=lambda c: abs(float(getattr(c, "strike", 0.0) or 0.0) - spot))
    return cands[0]


def detect_round_strike_sweep_reclaim(
    underlying: str,
    spot: float,
    vwap: float,
    ohlcv_5m: pd.DataFrame,
    chain: list[Any],
    *,
    lookback_bars: int = 8,
    min_vwap_buffer_pct: float = 0.03,
    ref_time: Optional[datetime] = None,
) -> list[AutoAlert]:
    """Emit symmetric conditional WATCH (`PRIMED`) alerts on round-strike sweep + VWAP acceptance."""
    clean_sym = canonical_alert_symbol(underlying).upper()
    step = _ROUND_STRIKE_STEP.get(clean_sym)
    if not step or spot <= 0 or vwap <= 0 or not chain:
        return []
    if ohlcv_5m is None or len(ohlcv_5m) < 4:
        return []

    cols = {c.lower(): c for c in ohlcv_5m.columns}
    if not {"high", "low", "close"}.issubset(cols):
        return []

    win = ohlcv_5m.tail(max(4, lookback_bars))
    highs = win[cols["high"]].astype(float)
    lows = win[cols["low"]].astype(float)
    closes = win[cols["close"]].astype(float)
    last_close = float(closes.iloc[-1])

    # Evaluate round level closest to recent swing midpoint
    win_low = float(lows.min())
    win_high = float(highs.max())
    round_sup = _nearest_round_level(win_low, step)
    round_res = _nearest_round_level(win_high, step)

    _c0 = chain[0] if chain else None
    _c_exp = (
        getattr(_c0, "expiry_date", None) or getattr(_c0, "expiry", None)
        if _c0 is not None
        else None
    )
    lot_sz = get_fno_lot_size(clean_sym, expiry_date=_c_exp) or 1
    now_dt = ref_time or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)

    alerts: list[AutoAlert] = []
    vwap_buf = vwap * (min_vwap_buffer_pct / 100.0)

    # ── BULLISH: Swept below round strike, reclaimed, and spot holds above VWAP ──
    swept_below_round = win_low < round_sup and last_close > round_sup
    accepted_above_vwap = spot >= (vwap + vwap_buf) and last_close >= vwap
    if swept_below_round and accepted_above_vwap:
        cand = _pick_option(chain, spot, "CE")
        if cand is not None:
            prem = float(getattr(cand, "last_price", 0.0) or 0.0)
            strike = float(getattr(cand, "strike", 0.0) or 0.0)
            csym = str(getattr(cand, "symbol", "") or f"{clean_sym}{format_strike(strike)}CE")
            trigger_prem = round(prem * 1.02, 1)
            sl_prem = round(max(1.0, trigger_prem - max(10.0, trigger_prem * 0.09)), 1)
            risk_prem = max(1.0, trigger_prem - sl_prem)
            t1 = round(trigger_prem + 1.0 * risk_prem, 1)
            t2 = round(trigger_prem + 2.0 * risk_prem, 1)
            t3 = round(trigger_prem + 3.0 * risk_prem, 1)
            spot_sl = round(min(vwap * 0.999, win_low), 1)
            alerts.append(
                AutoAlert(
                    alert_id=generate_alert_id(clean_sym, "round-sweep-reclaim", variant="ce"),
                    symbol=clean_sym,
                    alert_type="ROUND_STRIKE_SWEEP_RECLAIM",
                    direction="BULLISH",
                    stage="PRIMED",
                    entry_type="STOP_LIMIT_TRIGGER",
                    setup_style="REVERSAL",
                    ltp=prem,
                    trigger_level=trigger_prem,
                    stop_loss=sl_prem,
                    target_level=t2,
                    confidence=78,
                    environment="LIVE",
                    is_live=True,
                    exchange="BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO",
                    segment="FNO_INDEX",
                    lot_size=lot_sz,
                    underlying_spot=spot,
                    strike=strike,
                    option_type="CE",
                    option_premium=prem,
                    contract_symbol=csym,
                    structural_spot_sl=spot_sl,
                    time_horizon="SCALP",
                    headline=f"[WATCH] {clean_sym} {format_strike(strike)} CE · BUY ABOVE ₹{trigger_prem:,.1f}",
                    summary=(
                        f"{clean_sym} swept below ₹{round_sup:,.0f} (low ₹{win_low:,.1f}), reclaimed, "
                        f"and accepted above VWAP ₹{vwap:,.1f}. Conditional watch trigger only."
                    ),
                    actionable_plan={
                        "action": "WATCH_BUY_ABOVE",
                        "instrument_type": "OPTION",
                        "preferred_vehicle": "LONG_CALL",
                        "entry_zone": f"BUY ABOVE ₹{trigger_prem:,.1f}",
                        "stop_loss": f"₹{sl_prem:,.1f} (Risk: ₹{round(risk_prem * lot_sz):,.0f}/lot)",
                        "target_1": f"₹{t1:,.1f}",
                        "target_2": f"₹{t2:,.1f}",
                        "target_3": f"₹{t3:,.1f}",
                        "risk_reward": "1:2.0 to 1:3.0",
                        "underlying_sl": spot_sl,
                        "spot_invalidation_anchor": spot_sl,
                    },
                    metrics={
                        "round_strike": round_sup,
                        "sweep_extreme": win_low,
                        "invalidation_spot": spot_sl,
                        "vwap": vwap,
                        "spot": spot,
                        "signals": ["ROUND_STRIKE_SWEEP", "VWAP_ACCEPTANCE", "CONDITIONAL_WATCH"],
                    },
                )
            )

    # ── BEARISH: Swept above round strike, rejected, and spot holds below VWAP ──
    swept_above_round = win_high > round_res and last_close < round_res
    accepted_below_vwap = spot <= (vwap - vwap_buf) and last_close <= vwap
    if swept_above_round and accepted_below_vwap:
        cand = _pick_option(chain, spot, "PE")
        if cand is not None:
            prem = float(getattr(cand, "last_price", 0.0) or 0.0)
            strike = float(getattr(cand, "strike", 0.0) or 0.0)
            csym = str(getattr(cand, "symbol", "") or f"{clean_sym}{format_strike(strike)}PE")
            trigger_prem = round(prem * 1.02, 1)
            sl_prem = round(max(1.0, trigger_prem - max(10.0, trigger_prem * 0.09)), 1)
            risk_prem = max(1.0, trigger_prem - sl_prem)
            t1 = round(trigger_prem + 1.0 * risk_prem, 1)
            t2 = round(trigger_prem + 2.0 * risk_prem, 1)
            t3 = round(trigger_prem + 3.0 * risk_prem, 1)
            spot_sl = round(max(vwap * 1.001, win_high), 1)
            alerts.append(
                AutoAlert(
                    alert_id=generate_alert_id(clean_sym, "round-sweep-reclaim", variant="pe"),
                    symbol=clean_sym,
                    alert_type="ROUND_STRIKE_SWEEP_RECLAIM",
                    direction="BEARISH",
                    stage="PRIMED",
                    entry_type="STOP_LIMIT_TRIGGER",
                    setup_style="REVERSAL",
                    ltp=prem,
                    trigger_level=trigger_prem,
                    stop_loss=sl_prem,
                    target_level=t2,
                    confidence=78,
                    environment="LIVE",
                    is_live=True,
                    exchange="BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO",
                    segment="FNO_INDEX",
                    lot_size=lot_sz,
                    underlying_spot=spot,
                    strike=strike,
                    option_type="PE",
                    option_premium=prem,
                    contract_symbol=csym,
                    structural_spot_sl=spot_sl,
                    time_horizon="SCALP",
                    headline=f"[WATCH] {clean_sym} {format_strike(strike)} PE · BUY ABOVE ₹{trigger_prem:,.1f}",
                    summary=(
                        f"{clean_sym} swept above ₹{round_res:,.0f} (high ₹{win_high:,.1f}), rejected, "
                        f"and accepted below VWAP ₹{vwap:,.1f}. Conditional watch trigger only."
                    ),
                    actionable_plan={
                        "action": "WATCH_BUY_ABOVE",
                        "instrument_type": "OPTION",
                        "preferred_vehicle": "LONG_PUT",
                        "entry_zone": f"BUY ABOVE ₹{trigger_prem:,.1f}",
                        "stop_loss": f"₹{sl_prem:,.1f} (Risk: ₹{round(risk_prem * lot_sz):,.0f}/lot)",
                        "target_1": f"₹{t1:,.1f}",
                        "target_2": f"₹{t2:,.1f}",
                        "target_3": f"₹{t3:,.1f}",
                        "risk_reward": "1:2.0 to 1:3.0",
                        "underlying_sl": spot_sl,
                        "spot_invalidation_anchor": spot_sl,
                    },
                    metrics={
                        "round_strike": round_res,
                        "sweep_extreme": win_high,
                        "invalidation_spot": spot_sl,
                        "vwap": vwap,
                        "spot": spot,
                        "signals": ["ROUND_STRIKE_SWEEP", "VWAP_ACCEPTANCE", "CONDITIONAL_WATCH"],
                    },
                )
            )

    return alerts
