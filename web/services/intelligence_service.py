"""
web/services/intelligence_service.py
────────────────────────────────────
Synchronous service helpers extracted from ``web/routers/intelligence_api.py``
so FastAPI handlers offload cleanly via ``asyncio.to_thread``.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("chanakya.web.services.intelligence")


def build_terminal_target_setup(
    clean_sym: str,
    exch: str,
    timeframe: str,
) -> dict[str, Any]:
    """Compute grounded Volume Profile, Order Block & ATR setup context for ChartStudio."""
    from analysis.market_structure import analyze_market_structure
    from analysis.volume_profile import analyze_volume_profile
    from market.history import get_ohlcv
    from market.quotes import get_quote

    quotes = get_quote([f"{exch}:{clean_sym}"])
    q_val = next(iter(quotes.values()), None) if isinstance(quotes, dict) else None
    if isinstance(q_val, dict):
        ltp = float(q_val.get("ltp") or q_val.get("last_price") or 0.0)
        chg_pct = float(q_val.get("change_pct") or 0.0)
    elif q_val is not None:
        ltp = float(getattr(q_val, "ltp", 0.0) or 0.0)
        chg_pct = float(getattr(q_val, "change_pct", 0.0) or 0.0)
    else:
        ltp, chg_pct = 0.0, 0.0

    tf_map = {"1m": "1m", "5m": "5m", "15m": "15m", "1h": "1h", "1D": "day", "1W": "week"}
    hist_tf = tf_map.get(timeframe, "day")
    df = get_ohlcv(clean_sym, exchange=exch, interval=hist_tf, days=20)
    atr_val = None
    if df is not None and not df.empty and len(df) >= 14:
        highs = df["high"].astype(float)
        lows = df["low"].astype(float)
        closes = df["close"].astype(float)
        prev_c = closes.shift(1).fillna(closes)
        tr = (highs - lows).combine((highs - prev_c).abs(), max).combine((lows - prev_c).abs(), max)
        raw_atr = float(tr.tail(14).mean())
        if raw_atr > 0:
            atr_val = round(raw_atr, 2)

    vp_data: dict[str, Any] = {}
    try:
        vp = analyze_volume_profile(clean_sym, df=df, exchange=exch, timeframe=hist_tf)
        if vp:
            vp_data = {
                "poc": round(float(vp.poc_price), 2) if getattr(vp, "poc_price", 0) else None,
                "vah": round(float(vp.vah_price), 2) if getattr(vp, "vah_price", 0) else None,
                "val": round(float(vp.val_price), 2) if getattr(vp, "val_price", 0) else None,
            }
    except Exception as e_vp:
        logger.debug(f"[intelligence_service] Volume profile skipped for {clean_sym}: {e_vp}")

    ob_data = None
    try:
        smc = analyze_market_structure(clean_sym, df=df, exchange=exch, timeframe=hist_tf)
        obs = getattr(smc, "order_blocks", None) or []
        if obs:
            ob = obs[-1]
            top = getattr(ob, "top", None) or (ob.get("top") if isinstance(ob, dict) else None)
            bot = getattr(ob, "bottom", None) or (
                ob.get("bottom") if isinstance(ob, dict) else None
            )
            if top and bot:
                ob_data = {"top": round(float(top), 2), "bottom": round(float(bot), 2)}
    except Exception as e_smc:
        logger.debug(f"[intelligence_service] Order block skipped for {clean_sym}: {e_smc}")

    stop_loss = round(ltp - 1.5 * atr_val, 2) if (ltp > 0 and atr_val) else None
    target_1 = round(ltp + 3.0 * atr_val, 2) if (ltp > 0 and atr_val) else None
    return {
        "symbol": clean_sym,
        "exchange": exch,
        "timeframe": timeframe,
        "live_quote": {"ltp": ltp if ltp > 0 else None, "change_pct": round(chg_pct, 2)},
        "volume_profile": vp_data,
        "order_block": ob_data,
        "atr": atr_val,
        "stop_loss": stop_loss,
        "target_1": target_1,
    }
