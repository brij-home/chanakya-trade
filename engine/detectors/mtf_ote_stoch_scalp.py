"""
engine/detectors/mtf_ote_stoch_scalp.py
─────────────────────────────────────────
Causal 1m / 3m / 5m (+ optional 15m HTF) Trend-Pullback OTE + StochRSI + Free-Runaway Detector.

Covers all three intraday market conditions symmetrically:
  1. BULLISH Trend: 5m HH+HL / EMA-VWAP trend -> 3m/5m pullback into Demand OB / FVG / OTE ->
     1m StochRSI oversold reversal + closed-bar price reclaim + verified free runway (>= 2.0R).
  2. BEARISH Trend: 5m LH+LL / EMA-VWAP trend -> 3m/5m bounce into Supply OB / FVG / OTE ->
     1m StochRSI overbought reversal + closed-bar price rejection + verified free runway (>= 2.0R).
  3. NEUTRAL Range / Chop:
     - Mid-range chop stands down cleanly (`NEUTRAL_CHOP_HANDOFF`) -> lets `DEFINED_RISK_NEUTRAL` harvest theta.
     - Verified range-extreme liquidity sweep (`NEUTRAL_RANGE_EXTREME`) fires only at major support/resistance
       with StochRSI extreme reversal and >= 2.0R runway strictly inside the range.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime
from typing import TYPE_CHECKING, Any, Optional, Union

import pandas as pd

from analysis.mtf_ote_stoch import MTFOTEStochEvaluation, evaluate_mtf_ote_stoch_setup
from config.constants import IST
from engine.alert_identity import canonical_alert_symbol
from engine.alert_model import AutoAlert
from engine.detectors.index_directional_core import (
    check_constituent_lead_alignment,
    check_futures_basis_directional_gate,
    check_tbt_obi_directional_gate,
)
from engine.detectors.index_option_common import (
    detect_wall_collision_and_squeeze,
    has_sufficient_adr_runway,
)
from engine.detectors.mtf_ote_stoch_payload import (
    build_mtf_ote_stoch_alert,
    build_option_overlay_from_chain,
    extract_option_walls,
)
from engine.option_resolver import is_index_symbol, resolve_option_contract
from engine.position_sizer import get_lot_size
from market.rule_schedule import intraday_entry_cutoff, is_expiring_index_contract

if TYPE_CHECKING:
    from engine.detection_context import DetectionContext

logger = logging.getLogger("chanakya.detectors.mtf_ote_stoch_scalp")


def _is_test_runner() -> bool:
    return bool(
        "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
    )


def _extract_daily_levels_dict(
    clean_sym: str, supplied: Optional[dict[str, Any]]
) -> Optional[dict[str, Any]]:
    if isinstance(supplied, dict) and supplied:
        return supplied
    try:
        from engine.daily_levels import get_daily_levels

        dl = get_daily_levels(clean_sym)
        if dl is not None:
            return {
                "pdh": getattr(dl, "pdh", 0.0),
                "pdl": getattr(dl, "pdl", 0.0),
                "pdc": getattr(dl, "pdc", 0.0),
                "atr_14": getattr(dl, "atr_14", 0.0),
                "cpr": getattr(dl, "cpr", None) or {},
                "camarilla": getattr(dl, "camarilla", None) or {},
            }
    except Exception as exc_dl:
        logger.debug("[mtf_ote_stoch_scalp] Daily levels unavailable for %s: %s", clean_sym, exc_dl)
    return None


def _check_fresh_1m_feed(df_1m: Optional[pd.DataFrame], now_dt: datetime, exchange: str) -> bool:
    if df_1m is None or len(df_1m) == 0 or _is_test_runner():
        return True
    try:
        from market.calendar import is_market_open

        if not is_market_open(exchange=exchange, ref_dt=now_dt):
            return True
        last_idx = df_1m.index[-1]
        last_dt = last_idx.to_pydatetime() if hasattr(last_idx, "to_pydatetime") else last_idx
        if getattr(last_dt, "tzinfo", None) is not None:
            last_dt = last_dt.astimezone(IST).replace(tzinfo=None)
        now_naive = now_dt.astimezone(IST).replace(tzinfo=None) if now_dt.tzinfo else now_dt
        age_min = (now_naive - last_dt).total_seconds() / 60.0
        if age_min > 15.0:
            logger.warning("[mtf_ote_stoch_scalp] Stale 1m feed (%.1fm old); aborting.", age_min)
            return False
    except Exception as exc_fresh:
        logger.debug("[mtf_ote_stoch_scalp] Freshness check skipped: %s", exc_fresh)
    return True


def _reject_ev(symbol: str, status: str, reason: str) -> MTFOTEStochEvaluation:
    return MTFOTEStochEvaluation(
        symbol=symbol,
        status=status,
        market_regime="NEUTRAL",
        htf_regime="UNAVAILABLE",
        direction="NEUTRAL",
        setup_mode="NONE",
        capture_profile="NONE",
        reject_reasons=[reason],
    )


def evaluate_mtf_ote_stoch_with_neutral_diagnostic(
    ctx_or_symbol: Union[DetectionContext, str],
    *,
    df_1m: Optional[pd.DataFrame] = None,
    df_3m: Optional[pd.DataFrame] = None,
    df_5m: Optional[pd.DataFrame] = None,
    df_15m: Optional[pd.DataFrame] = None,
    ltp: float = 0.0,
    exchange: str = "NSE",
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    chain: Optional[list[Any]] = None,
    quotes_map: Optional[dict[str, Any]] = None,
    daily_levels: Optional[dict[str, Any]] = None,
    vix: Optional[float] = None,
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
) -> tuple[list[AutoAlert], MTFOTEStochEvaluation]:
    """
    Evaluate Bullish, Bearish, and Neutral setups and return `(alerts, raw_evaluation)`.
    Exposes explicit `NEUTRAL_CHOP_HANDOFF` vs `BLOCKED_NO_FREE_RUNAWAY` diagnostics cleanly.
    """
    if not isinstance(ctx_or_symbol, str):
        ctx = ctx_or_symbol
        symbol = ctx.canonical_symbol or ctx.symbol
        exchange = ctx.exchange
        ltp = float(ctx.ltp or 0.0)
        vwap, day_high, day_low = ctx.vwap, ctx.day_high, ctx.day_low
        chain, vix, ref_time = ctx.option_chain, ctx.vix, ctx.timestamp
        df_1m = getattr(ctx, "candles_1m", None) if df_1m is None else df_1m
        df_3m = getattr(ctx, "candles_3m", None) if df_3m is None else df_3m
        df_5m = ctx.candles_5m if df_5m is None else df_5m
        df_15m = ctx.candles_15m if df_15m is None else df_15m
    else:
        symbol = ctx_or_symbol

    clean_sym = canonical_alert_symbol(symbol)
    exch_u = "BSE" if clean_sym in ("SENSEX", "BANKEX") else str(exchange or "NSE").upper()
    now_dt = ref_time or datetime.now(IST)
    now_dt = now_dt.replace(tzinfo=IST) if now_dt.tzinfo is None else now_dt.astimezone(IST)
    curr_t = now_dt.time()
    is_test = _is_test_runner()

    # 1. Discovery scope gate (FNO_ONLY default)
    try:
        from config.discovery_policy import allows_context_symbol, get_discovery_policy

        if get_discovery_policy().fno_only and not allows_context_symbol(f"{exch_u}:{clean_sym}"):
            return [], _reject_ev(
                clean_sym, "NO_TRADE", "FILTERED_BY_FOCUS: outside FNO_ONLY scope"
            )
    except Exception as exc_pol:
        logger.debug("[mtf_ote_stoch_scalp] Discovery policy lookup skipped: %s", exc_pol)

    # 2. Effective-dated market session gate (tighter 14:45 cutoff for Index scalps)
    is_idx = is_index_symbol(clean_sym)
    if not ignore_time_gate and not is_test:
        is_exp_idx = is_expiring_index_contract(clean_sym, now_dt.date())
        sched_cutoff = intraday_entry_cutoff(
            now_dt.date(), is_derivative=True, expiring_index=is_exp_idx
        )
        cutoff_t = min(dtime(14, 45), sched_cutoff) if is_idx else sched_cutoff
        if curr_t < dtime(9, 18) or curr_t > cutoff_t:
            return [], _reject_ev(
                clean_sym,
                "NO_TRADE",
                f"Outside intraday window (09:18 - {cutoff_t.strftime('%H:%M')} IST)",
            )

    # 3. F&O ban gate for stock derivatives
    if not is_idx:
        try:
            from market.fno_ban import is_in_fno_ban

            if is_in_fno_ban(clean_sym):
                return [], _reject_ev(
                    clean_sym, "NO_TRADE", f"{clean_sym} is in NSE F&O Ban Period"
                )
        except Exception as exc_ban:
            logger.debug("[mtf_ote_stoch_scalp] Ban check skipped for %s: %s", clean_sym, exc_ban)

    # 4. Feed freshness guard
    if not _check_fresh_1m_feed(df_1m, now_dt, exch_u):
        return [], _reject_ev(clean_sym, "UNAVAILABLE", "DATA_FEED_STALE")

    dl_dict = _extract_daily_levels_dict(clean_sym, daily_levels)
    opt_walls = extract_option_walls(chain, ltp, session_date=now_dt.strftime("%Y%m%d"))
    ev = evaluate_mtf_ote_stoch_setup(
        clean_sym,
        ohlcv_1m=df_1m,
        ohlcv_3m=df_3m,
        ohlcv_5m=df_5m,
        ohlcv_15m=df_15m,
        ltp=ltp,
        vwap=vwap,
        daily_levels=dl_dict,
        option_walls=opt_walls,
        min_runway_rr=2.0,
    )
    if ev.status != "SIGNAL" or ev.direction not in ("BULLISH", "BEARISH"):
        return [], ev

    # 5. Midday chop protection (11:15 - 13:15 IST)
    if not ignore_time_gate and not is_test and (dtime(11, 15) <= curr_t <= dtime(13, 15)):
        if ev.setup_mode == "SHALLOW_TREND_CONTINUATION" and ev.htf_regime != ev.direction:
            ev.status = "NO_TRADE"
            ev.reject_reasons.append(
                "Midday chop guard: shallow chase skipped without 15m HTF confirmation"
            )
            return [], ev

    # 6. Index-specific symmetric gates
    spot = ev.entry_price
    if is_idx:
        if opt_walls:
            wall_chk = detect_wall_collision_and_squeeze(
                direction=ev.direction,
                spot=spot,
                max_call_oi_strike=opt_walls.get("max_call_oi_strike"),
                max_put_oi_strike=opt_walls.get("max_put_oi_strike"),
                max_ce_oi_change=int(opt_walls.get("max_ce_oi_change") or 0),
                max_pe_oi_change=int(opt_walls.get("max_pe_oi_change") or 0),
                curr_time=curr_t,
            )
            if wall_chk.get("should_veto"):
                ev.status = "BLOCKED_NO_FREE_RUNAWAY"
                ev.reject_reasons.append(str(wall_chk.get("veto_reason") or "OI wall collision"))
                return [], ev

        if dl_dict and dl_dict.get("atr_14"):
            adr_ok, rem_adr = has_sufficient_adr_runway(
                direction=ev.direction,
                spot=spot,
                atr_daily=float(dl_dict.get("atr_14") or 0.0),
                day_high=day_high,
                day_low=day_low,
                spot_sl_pts=ev.spot_risk_pts,
            )
            if not adr_ok:
                ev.status = "BLOCKED_NO_FREE_RUNAWAY"
                ev.reject_reasons.append(f"Insufficient remaining ADR runway ({rem_adr} pts)")
                return [], ev

        if quotes_map:
            peer_chgs: list[tuple[str, float]] = []
            for p_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"):
                if p_sym == clean_sym:
                    continue
                pq = (
                    quotes_map.get(f"NSE:{p_sym}")
                    or quotes_map.get(f"NSE:{p_sym}50-INDEX")
                    or quotes_map.get(p_sym)
                )
                if pq is None:
                    continue
                pch = float(getattr(pq, "change_pct", 0.0) or getattr(pq, "pchange", 0.0) or 0.0)
                if pch == 0.0:
                    p_ltp = float(getattr(pq, "last_price", 0.0) or getattr(pq, "ltp", 0.0) or 0.0)
                    p_pdc = float(
                        getattr(pq, "prev_close", 0.0) or getattr(pq, "close", 0.0) or 0.0
                    )
                    if p_ltp > 0 and p_pdc > 0:
                        pch = ((p_ltp - p_pdc) / p_pdc) * 100.0
                if abs(pch) > 0:
                    peer_chgs.append((p_sym, pch))
            if peer_chgs:
                is_bull_dir = ev.direction == "BULLISH"
                opposed = [
                    p
                    for p, ch in peer_chgs
                    if (is_bull_dir and ch <= -0.25) or ((not is_bull_dir) and ch >= 0.25)
                ]
                aligned = [
                    p
                    for p, ch in peer_chgs
                    if (is_bull_dir and ch >= 0.20) or ((not is_bull_dir) and ch <= -0.20)
                ]
                if len(opposed) >= 2 and (
                    ev.setup_mode == "SHALLOW_TREND_CONTINUATION"
                    or (ev.runway_rr is not None and ev.runway_rr < 2.5)
                ):
                    ev.status = "NO_TRADE"
                    ev.reject_reasons.append(
                        f"Cross-index SMT divergence veto: {', '.join(opposed)} counter-trending"
                    )
                    return [], ev
                if len(opposed) >= 2:
                    ev.anchor_tags.append("CROSS_INDEX_SMT_DIVERGENCE")
                    ev.confidence = max(65, ev.confidence - 6)
                elif len(aligned) >= 2:
                    ev.anchor_tags.append("CROSS_INDEX_SMT_ALIGNED")
                    ev.confidence = min(95, ev.confidence + 4)

        if not is_test:
            _, lead_veto = check_constituent_lead_alignment(
                clean_sym=clean_sym,
                direction=ev.direction,
                is_test_runner=is_test,
                quotes_map=quotes_map,
                logger=logger,
            )
            if lead_veto:
                ev.status = "NO_TRADE"
                ev.reject_reasons.append(lead_veto)
                return [], ev

            _, tbt_ok = check_tbt_obi_directional_gate(
                clean_sym=clean_sym, direction=ev.direction, logger=logger
            )
            if not tbt_ok:
                ev.status = "NO_TRADE"
                ev.reject_reasons.append("TBT/L2 Order Book Imbalance veto")
                return [], ev

            _, basis_ok = check_futures_basis_directional_gate(
                clean_sym=clean_sym,
                direction=ev.direction,
                spot=spot,
                day_high=day_high,
                day_low=day_low,
                prev_day_high=dl_dict.get("pdh") if dl_dict else None,
                h4=None,
                h5=None,
                is_test_runner=is_test,
                quotes_map=quotes_map,
                logger=logger,
            )
            if not basis_ok:
                ev.status = "NO_TRADE"
                ev.reject_reasons.append("Futures basis divergence veto")
                return [], ev

    # 7. Option contract resolution & net R:R gate
    live_vix = vix
    if live_vix is None and not is_test:
        try:
            from analysis.regime_governor import _fresh_live_vix

            live_vix = _fresh_live_vix(max_age_seconds=30.0)
        except Exception as exc_vix:
            logger.debug("[mtf_ote_stoch_scalp] Live VIX unavailable: %s", exc_vix)

    opt_exchange = "BFO" if exch_u == "BSE" else "NFO"
    stock_lot = get_lot_size(clean_sym) or 1
    opt_overlay: Optional[dict[str, Any]] = None
    resolved_opt = None
    if chain:
        opt_overlay = build_option_overlay_from_chain(
            clean_sym=clean_sym,
            opt_exchange=opt_exchange,
            spot=spot,
            ev=ev,
            chain=chain,
            vix_val=live_vix,
            now_dt=now_dt,
        )
        if opt_overlay is None:
            ev.status = "NO_TRADE"
            ev.reject_reasons.append(
                "Option contract failed liquidity, spread, or net-after-cost R:R >= 1.50"
            )
            return [], ev
    elif is_idx or stock_lot > 1:
        try:
            resolved_opt = resolve_option_contract(
                symbol=clean_sym,
                spot=spot,
                direction=ev.direction,
                underlying_sl=ev.stop_loss,
                underlying_target=ev.target_1,
                prefer_options=True,
                india_vix=live_vix,
                require_listed_contract=True,
                ref_time=now_dt,
            )
        except Exception as exc_res:
            logger.debug(
                "[mtf_ote_stoch_scalp] Listed option overlay skipped for %s: %s", clean_sym, exc_res
            )

    alert = build_mtf_ote_stoch_alert(
        clean_sym=clean_sym,
        exch_u=exch_u,
        opt_exchange=opt_exchange,
        spot=spot,
        vwap=vwap,
        ev=ev,
        opt_overlay=opt_overlay,
        resolved_opt=resolved_opt,
        live_vix=live_vix,
        now_dt=now_dt,
        is_test=is_test,
    )
    return [alert], ev


def detect_mtf_ote_stoch_scalps(
    ctx_or_symbol: Union[DetectionContext, str],
    *,
    df_1m: Optional[pd.DataFrame] = None,
    df_3m: Optional[pd.DataFrame] = None,
    df_5m: Optional[pd.DataFrame] = None,
    df_15m: Optional[pd.DataFrame] = None,
    ltp: float = 0.0,
    exchange: str = "NSE",
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    chain: Optional[list[Any]] = None,
    quotes_map: Optional[dict[str, Any]] = None,
    daily_levels: Optional[dict[str, Any]] = None,
    vix: Optional[float] = None,
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
) -> list[AutoAlert]:
    """Detector entrypoint returning 0 or 1 validated `MTF_OTE_STOCH_SCALP` AutoAlert."""
    alerts, _ = evaluate_mtf_ote_stoch_with_neutral_diagnostic(
        ctx_or_symbol,
        df_1m=df_1m,
        df_3m=df_3m,
        df_5m=df_5m,
        df_15m=df_15m,
        ltp=ltp,
        exchange=exchange,
        vwap=vwap,
        day_high=day_high,
        day_low=day_low,
        chain=chain,
        quotes_map=quotes_map,
        daily_levels=daily_levels,
        vix=vix,
        ref_time=ref_time,
        ignore_time_gate=ignore_time_gate,
    )
    return alerts


class MTFOTEStochScalpDetector:
    """BaseDetector protocol wrapper for 1m/3m/5m (+15m HTF) MTF OTE + StochRSI."""

    detector_slug: str = "mtf_ote_stoch_scalp"
    detector_name: str = "MTF OTE + StochRSI Trend-Pullback Sniper"
    supported_segments: tuple[str, ...] = ("FNO_INDEX", "FNO_STOCK", "EQUITY")

    def detect(self, ctx: DetectionContext) -> list[AutoAlert]:
        return detect_mtf_ote_stoch_scalps(ctx)
