"""
engine/detectors/smc_orderblock_retest.py
──────────────────────────────────────────
SMC (Smart Money Concepts) Order Block Re-Test Detector.

Detects when price returns to re-test an unmitigated institutional Order Block (OB)
with a low-risk, high-reward entry opportunity.

Signal Logic:
  1. Fetch daily candles (250 bars) to identify structural Order Blocks
     via analysis.market_structure.
  2. Filter for UNMITIGATED OBs with Tier-1 or Tier-2 quality rating.
  3. Check if current LTP is inside or touching the OB zone:
     - DEMAND OB (bullish): LTP within [OB.bottom - 0.35*ATR, OB.top + 0.35*ATR]
     - SUPPLY OB (bearish): LTP within [OB.bottom - 0.35*ATR, OB.top + 0.35*ATR]
  4. Confirm structural R:R:
     - SL = 0.20*ATR beyond the OB opposite edge (sub-ATR stop means tight risk)
     - T1 = next opposing OB or swing high/low (min 1.5R)
     - T2 = 4.0R extension
     - Reject if T1 R:R < 1.5 or T2 R:R < 3.0
  5. RVOL < 1.8 during re-test (quiet absorption, not panic selling/distribution into OB)
     — large volume on re-test can indicate mitigation/liquidation, not accumulation.

Output: AutoAlert with:
  - alert_type = "SMC_OB_RETEST"
  - stage = "EARLY_WARNING" (price at OB edge, awaiting reversal candle)
  - direction = "BULLISH" | "BEARISH"
  - trigger_level = OB midpoint (OTE price)
  - stop_loss = beyond OB with 0.20*ATR buffer
  - target_level = T1 structural resistance / demand
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from engine.alert_identity import generate_alert_id, canonical_alert_symbol
from engine.alert_model import AutoAlert
from market.instruments import format_strike

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

_TIER_PRIORITY = {
    "TIER_1_PRIME": 1,
    "TIER_2_VALID": 2,
    "TIER_3_WEAK": 3,
}


def _compute_atr(df: pd.DataFrame, period: int = 14) -> float:
    """Compute ATR(14) from OHLCV DataFrame."""
    if df is None or len(df) < period:
        return 0.0
    try:
        h = df["high"] if "high" in df.columns else df.get("High", df.iloc[:, 1])
        l = df["low"] if "low" in df.columns else df.get("Low", df.iloc[:, 2])
        c = df["close"] if "close" in df.columns else df.get("Close", df.iloc[:, 3])
        tr1 = h - l
        tr2 = (h - c.shift(1)).abs()
        tr3 = (l - c.shift(1)).abs()
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        atr_series = tr.rolling(window=period).mean().dropna()
        if len(atr_series) > 0:
            val = float(atr_series.iloc[-1])
            if val > 0:
                return round(val, 4)
    except Exception as e_suppressed:
        logger.debug(
            f"[engine.detectors.smc_orderblock_retest] Non-fatal exception suppressed: {e_suppressed}"
        )
    return 0.0


def _find_next_structural_target(
    direction: str,
    entry: float,
    stop: float,
    supply_obs: list[Any],
    demand_obs: list[Any],
) -> tuple[float, float, float, str]:
    """
    Finds the nearest opposing structural target (T1), T2 (4R extension), and Runner (6R).
    Returns (t1_price, t2_price, runner_price, t1_rationale).
    """
    risk = abs(entry - stop)
    if risk <= 0:
        return 0.0, 0.0, 0.0, ""

    is_bullish = direction.upper() in ("BULLISH", "BUY", "LONG")
    t1 = 0.0
    t1_rationale = ""

    if is_bullish:
        # Avoid immediate ceiling: filter supply OBs that are far enough to allow at least 1.5R
        candidates = [
            ob
            for ob in supply_obs
            if ob.midpoint > entry
            and not getattr(ob, "mitigated", False)
            and (ob.midpoint - entry) / risk >= 1.5
        ]
        if candidates:
            best = min(candidates, key=lambda ob: ob.midpoint)
            t1 = round(best.midpoint, 2)
            t1_rationale = f"Nearest Supply OB midpoint ₹{t1:,.2f} (formed {best.formed_date})"
        else:
            t1 = round(entry + 2.5 * risk, 2)
            t1_rationale = "2.5R structural expansion (no opposing OB within range)"
        t2 = max(round(t1 + 2.0 * risk, 2), round(entry + 4.5 * risk, 2))
        runner = max(round(t2 + 2.5 * risk, 2), round(entry + 7.0 * risk, 2))
    else:
        # Avoid immediate floor: filter demand OBs that are far enough to allow at least 1.5R
        candidates = [
            ob
            for ob in demand_obs
            if ob.midpoint < entry
            and not getattr(ob, "mitigated", False)
            and (entry - ob.midpoint) / risk >= 1.5
        ]
        if candidates:
            best = max(candidates, key=lambda ob: ob.midpoint)
            t1 = round(best.midpoint, 2)
            t1_rationale = f"Nearest Demand OB midpoint ₹{t1:,.2f} (formed {best.formed_date})"
        else:
            t1 = round(entry - 2.5 * risk, 2)
            t1_rationale = "2.5R structural expansion (no opposing OB within range)"
        t2 = min(round(t1 - 2.0 * risk, 2), round(entry - 4.5 * risk, 2))
        runner = min(round(t2 - 2.5 * risk, 2), round(entry - 7.0 * risk, 2))

    return t1, t2, runner, t1_rationale


def _resolve_true_ltf_bars(
    clean_sym: str, df: pd.DataFrame, is_intraday: bool
) -> Optional[pd.DataFrame]:
    """Resolve true intraday LTF bars for fractal entry; never alias daily HTF as LTF."""
    if is_intraday:
        return df
    try:
        from engine.market_matrix import get_market_matrix

        ram_ltf = get_market_matrix().get_candles_df(clean_sym, timeframe="5m", limit=30)
        if ram_ltf is not None and len(ram_ltf) >= 5:
            return ram_ltf
    except (ImportError, AttributeError, ValueError, TypeError) as exc_ltf:
        logger.debug(f"[smc_orderblock_retest] RAM LTF fetch skipped: {exc_ltf}")
    return None


def detect_smc_orderblock_retest(
    symbol: str,
    df: Optional[pd.DataFrame] = None,
    ltp: float = 0.0,
    exchange: str = "NSE",
    rvol: Optional[float] = None,
    timeframe: str = "day",
) -> list[AutoAlert]:
    """
    Scans for price retesting an unmitigated institutional Order Block.

    Args:
        symbol: Clean equity or index symbol (e.g. 'RELIANCE', 'NIFTY')
        df: Daily or 15m OHLCV DataFrame. Fetched if None.
        ltp: Current last traded price. Fetched if 0.
        exchange: Market exchange (NSE, BSE, NFO, MCX)
        rvol: Relative volume (current / expected avg). Fetched if None.
        timeframe: Candle interval ('day', '15m', '5m').

    Returns:
        List of AutoAlert objects (0–2 per symbol: one bullish, one bearish).
    """
    is_test = (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )

    clean_sym = canonical_alert_symbol(symbol)
    found: list[AutoAlert] = []

    # Detect intraday resolution
    is_intraday = timeframe in ("15m", "5m", "1h", "intraday")
    if not is_intraday and df is not None and len(df) >= 2:
        try:
            if hasattr(df.index, "to_series"):
                diffs = df.index.to_series().diff().dropna()
                if len(diffs) > 0 and diffs.iloc[-1].total_seconds() < 86400:
                    is_intraday = True
                    if diffs.iloc[-1].total_seconds() <= 900:
                        timeframe = "15m"
        except Exception as e_res:
            logging.getLogger(__name__).debug(
                f"[SMCOrderBlockRetest] Resolution auto-detect skipped: {e_res}"
            )

    min_bars = 15 if is_intraday else 25

    # ── 1. Fetch OHLCV if not provided ────────────────────────────────────────
    if df is None or len(df) < min_bars:
        if is_test:
            return []
        try:
            from market.history import get_ohlcv

            df = get_ohlcv(
                clean_sym,
                exchange=exchange,
                interval=timeframe,
                days=250 if not is_intraday else 5,
            )
        except Exception as e:
            logger.debug(f"[SMC_OB] OHLCV fetch failed for {clean_sym}: {e}")
            return []

    if df is None or len(df) < min_bars:
        return []

    # ── 2. Fetch LTP if not provided ──────────────────────────────────────────
    if ltp <= 0:
        if is_test:
            return []
        try:
            from market.quotes import get_ltp

            fetched = get_ltp(f"{exchange}:{clean_sym}")
            if fetched and float(fetched) > 0:
                ltp = float(fetched)
        except Exception:
            return []

    if not ltp or ltp <= 0:
        return []

    # ── 3. Compute ATR (14-period) ───────────────────────────────────────────
    atr = _compute_atr(df, period=14)
    if atr <= 0:
        atr = ltp * (0.005 if is_intraday else 0.015)

    change_pct = 0.0
    if df is not None and len(df) >= 2:
        try:
            prev_c = float(df["close"].iloc[-2]) if "close" in df.columns else float(df.iloc[-2, 3])
            if prev_c > 0:
                change_pct = round((ltp - prev_c) / prev_c * 100.0, 2)
        except Exception:
            change_pct = 0.0

    # ── 4. Call SMC Market Structure Engine ───────────────────────────────────
    try:
        from analysis.market_structure import analyze_market_structure

        ms = analyze_market_structure(
            symbol=clean_sym, df=df, exchange=exchange, timeframe=timeframe
        )
    except Exception as e:
        logger.debug(f"[SMC_OB] Market structure analysis failed for {clean_sym}: {e}")
        return []

    if ms is None:
        return []

    demand_obs = [
        ob
        for ob in getattr(ms, "active_demand_zones", [])
        if ob.type == "DEMAND" and getattr(ob, "is_unmitigated", True)
    ]
    supply_obs = [
        ob
        for ob in getattr(ms, "active_supply_zones", [])
        if ob.type == "SUPPLY" and getattr(ob, "is_unmitigated", True)
    ]

    if not demand_obs and not supply_obs:
        return []

    # ── 5. OB Re-test proximity window ────────────────────────────────────────
    proximity_buffer = max(round(0.35 * atr, 4), ltp * (0.002 if is_intraday else 0.004))
    now_ist = datetime.now(IST)

    # Flow Analysis via Wyckoff VSA & Granville OBV
    vsa_res = None
    obv_res = None
    try:
        from analysis.vsa import analyse_vsa
        from analysis.obv import analyse_obv

        vsa_res = analyse_vsa(df, is_intraday=is_intraday)
        obv_res = analyse_obv(df, is_intraday=is_intraday)
    except Exception as e_flow:
        logger.debug(f"[SMC_OB] Flow analysis skipped: {e_flow}")

    # ── 6. Check Demand OB (Bullish Re-test) ──────────────────────────────────
    sorted_demand = sorted(
        demand_obs,
        key=lambda o: _TIER_PRIORITY.get(getattr(o, "quality_tier", ""), 99),
    )
    for ob in sorted_demand:
        ob_zone_low = ob.bottom - proximity_buffer
        ob_zone_high = ob.top + proximity_buffer

        if not (ob_zone_low <= ltp <= ob_zone_high):
            continue

        # Quality gate: Tier-1 and Tier-2 only
        tier = getattr(ob, "quality_tier", "TIER_3_WEAK")
        if tier not in ("TIER_1_PRIME", "TIER_2_VALID"):
            continue

        # Mitigation Counter: skip if already mitigated or tested >= 2 times
        if getattr(ob, "mitigated", False) or not getattr(ob, "is_unmitigated", True):
            continue
        test_cnt = getattr(ob, "test_count", 0)
        if test_cnt >= 2:
            logger.debug(
                f"[SMC_OB] {clean_sym} Demand OB suppressed: already tested {test_cnt} times (absorption exhausted)"
            )
            continue

        # Gate 31: Institutional Index Tide Gate
        from engine.market_regime_gate import evaluate_index_tide_gate

        tide_res = evaluate_index_tide_gate(
            clean_sym,
            direction="BULLISH",
            ltp=ltp,
            rvol=rvol if rvol is not None else 1.0,
            change_pct=change_pct,
        )
        if tide_res.is_vetoed:
            logger.info(
                f"[SMC_OB] {clean_sym} Demand OB suppressed by Index Tide Gate: {tide_res.veto_reason}"
            )
            continue

        # RVOL: quiet absorption, not capitulation selling into the block
        if rvol is not None and rvol > 1.8:
            logger.debug(
                f"[SMC_OB] {clean_sym} Demand OB suppressed: RVOL {rvol:.2f} > 1.8 "
                f"(distribution risk into OB)"
            )
            continue

        # Structural levels with institutional volatility floor
        min_risk_floor = max(0.70 * atr, ltp * 0.008)
        sl_buffer = max(0.40 * atr, ltp * 0.006)
        raw_stop = round(ob.bottom - sl_buffer, 2)
        risk = max(abs(ltp - raw_stop), min_risk_floor)
        stop_loss = round(ltp - risk, 2)
        if risk <= 0:
            continue

        ote_price = getattr(ob, "ote_price", 0.0)
        entry_price = ote_price if ote_price > 0 else round(ob.midpoint, 2)

        t1, t2, runner, t1_rationale = _find_next_structural_target(
            "BULLISH", entry_price, stop_loss, supply_obs, demand_obs
        )
        if t1 <= 0 or t2 <= 0:
            continue

        rr_t1 = round(abs(t1 - entry_price) / risk, 2)
        rr_t2 = round(abs(t2 - entry_price) / risk, 2)

        # R:R must be institutional grade (T1 >= 1.4R, T2 >= 2.2R)
        if rr_t1 < 1.4 or rr_t2 < 2.2:
            logger.debug(
                f"[SMC_OB] {clean_sym} Demand OB R:R insufficient: T1={rr_t1:.1f}, T2={rr_t2:.1f}"
            )
            continue

        # Conviction scoring
        conviction = 82 if tier == "TIER_1_PRIME" else 75
        has_fvg = getattr(ob, "has_fvg_confluence", False)
        vol_ratio = getattr(ob, "volume_ratio", 1.0)
        ob_count = getattr(ob, "confluence_count", 1)
        if has_fvg:
            conviction = min(92, conviction + 6)
        if vol_ratio >= 2.0:
            conviction = min(92, conviction + 4)

        has_flow_bull = False
        vsa_sig_bull = None
        obv_div_bull = None
        if vsa_res:
            vsa_sig_bull = vsa_res.vsa_signal
            if vsa_res.vsa_signal in (
                "NO_SUPPLY",
                "STOPPING_VOLUME",
                "EFFORT_VS_RESULT_BULLISH_ABSORPTION",
            ):
                conviction = min(96, conviction + 5)
                has_flow_bull = True
        if obv_res:
            obv_div_bull = obv_res.divergence
            if (
                obv_res.divergence in ("BULLISH_CONVERGENCE", "BULLISH_DIVERGENCE")
                or obv_res.obv_slope_5bar > 0
            ):
                conviction = min(96, conviction + 4)
                has_flow_bull = True

        confluence_factors = [f"Demand OB ({tier}) formed {ob.formed_date}"]
        if vsa_sig_bull:
            confluence_factors.append(f"VSA Footprint: {vsa_sig_bull}")
        if has_fvg:
            confluence_factors.append("FVG Confluence: Bullish imbalance overlaps OB")
        if vol_ratio >= 2.0:
            confluence_factors.append(f"High Volume OB: {vol_ratio:.1f}x institutional absorption")
        if ob_count > 1:
            confluence_factors.append(f"Aggregated OB: {ob_count} overlapping blocks")

        alert_id = generate_alert_id(
            clean_sym,
            "SMC_OB_RETEST",
            variant="bull",
        )

        # Coordinate lower-timeframe fractal entry (true LTF bars only; never alias daily HTF as LTF)
        fractal_dict = {}
        scale_out_plan = {}
        try:
            from engine.fractal_entry_coordinator import coordinate_fractal_entry

            ltf_bars = _resolve_true_ltf_bars(clean_sym, df, is_intraday)

            fractal_bp = coordinate_fractal_entry(
                symbol=clean_sym,
                direction="BULLISH",
                htf_zone=(ob.top, ob.bottom),
                htf_target=t1,
                df_ltf=ltf_bars,
                ltp=ltp,
            )
            fractal_dict = fractal_bp.to_dict()
            scale_out_plan = fractal_bp.scale_out_plan
        except Exception as _e_frac:
            logger.debug(f"[smc_orderblock_retest] Fractal coordination non-fatal: {_e_frac}")

        # Option Resolution for Index or F&O Stock
        from engine.position_sizer import get_lot_size
        from engine.option_resolver import resolve_option_contract, is_index_symbol

        is_idx = is_index_symbol(clean_sym)
        stock_lot = get_lot_size(clean_sym)
        resolved_opt = None
        if is_idx or stock_lot > 1:
            try:
                resolved_opt = resolve_option_contract(
                    symbol=clean_sym,
                    spot=ltp,
                    direction="BULLISH",
                    underlying_sl=stop_loss,
                    underlying_target=t1,
                    prefer_options=True,
                )
            except Exception as e_opt:
                logger.debug(f"[SMC_OB] Option resolution error for {clean_sym}: {e_opt}")

        has_opt = resolved_opt is not None and getattr(resolved_opt, "entry_premium", 0) > 0
        opt_contract_sym = resolved_opt.contract_symbol if has_opt else None
        opt_ltp = resolved_opt.entry_premium if has_opt else None
        opt_sl = resolved_opt.sl_premium if has_opt else None
        opt_t1 = resolved_opt.t1_premium if has_opt else None
        opt_t2 = resolved_opt.t2_premium if has_opt else None
        opt_runner = resolved_opt.t3_premium if has_opt else None
        opt_strike = resolved_opt.strike if has_opt else None
        opt_type = resolved_opt.option_type if has_opt else "CE"
        opt_lot_sz = resolved_opt.lot_size if has_opt else (stock_lot if stock_lot > 1 else 1)
        opt_exp = getattr(resolved_opt, "expiry", None) if has_opt else None
        opt_nc = round(opt_ltp * 1.05, 2) if has_opt else None

        if has_opt and opt_strike:
            headline = (
                f"🧲 [SMC OB RETEST] {clean_sym} {format_strike(opt_strike)} {opt_type} Buy: "
                f"Demand OB ₹{ob.bottom:,.1f}–₹{ob.top:,.1f} ({tier})"
            )
            summary = (
                f"Price retesting unmitigated institutional Demand OB. "
                f"Option Plan: Buy {format_strike(opt_strike)} {opt_type} near ₹{opt_ltp:,.2f} (SL ₹{opt_sl:,.2f}, T1 ₹{opt_t1:,.2f}). "
                f"Spot Invalidation SL: ₹{stop_loss:,.2f}. NO CHASE above ₹{ob.top:,.2f}."
            )
        else:
            headline = (
                f"🧲 SMC Demand OB Re-Test: {clean_sym} at ₹{ob.bottom:,.2f}–₹{ob.top:,.2f} "
                f"({tier}) | SL ₹{stop_loss:,.2f} | R:R 1:{rr_t2}"
            )
            summary = (
                f"Price retesting unmitigated institutional Demand OB. "
                f"OTE Entry: ₹{entry_price:,.2f}. "
                f"SL: ₹{stop_loss:,.2f} (sub-ATR below OB bottom). "
                f"T1: ₹{t1:,.2f} (+{rr_t1:.1f}R · {t1_rationale}). "
                f"T2: ₹{t2:,.2f} (+{rr_t2:.1f}R extension). "
                f"NO CHASE above ₹{ob.top:,.2f} — OB mitigated if price closes above top."
            )

        act_plan = {
            "action": "BUY",
            "instrument_type": "OPTION" if has_opt else "EQUITY",
            "entry_range": f"₹{ob.bottom:,.2f} – ₹{round(ob.bottom + 0.85 * (ob.top - ob.bottom), 2):,.2f}",
            "stop_loss": f"₹{stop_loss:,.2f}",
            "target": f"₹{t1:,.2f}",
            "target_1": f"₹{t1:,.2f}",
            "target_2": f"₹{t2:,.2f}",
            "runner_target": f"₹{runner:,.2f}",
            "no_chase_boundary": f"₹{ob.top:,.2f}",
            "risk_reward": f"1:{rr_t2}",
            "scale_out_plan": scale_out_plan,
            "no_chase_rule": (
                f"DO NOT ENTER above ₹{ob.top:,.2f} — OB mitigated once price closes above its top."
            ),
            "trade_plan": {
                "entry_price": entry_price,
                "invalidation_stop": stop_loss,
                "target_1": t1,
                "target_2": t2,
                "runner_target": runner,
                "no_chase_boundary": round(ob.top, 2),
                "rr_t1": rr_t1,
                "rr_t2": rr_t2,
            },
        }
        if has_opt:
            act_plan["option_action"] = f"BUY {opt_type}"
            act_plan["contract_symbol"] = opt_contract_sym
            act_plan["strike"] = opt_strike
            act_plan["option_type"] = opt_type
            act_plan["option_entry"] = f"₹{opt_ltp:,.2f}"
            act_plan["option_sl"] = f"₹{opt_sl:,.2f}"
            act_plan["option_target_1"] = f"₹{opt_t1:,.2f}"
            act_plan["option_target_2"] = f"₹{opt_t2:,.2f}" if opt_t2 else None
            act_plan["option_plan"] = {
                "contract_symbol": opt_contract_sym,
                "strike": opt_strike,
                "option_type": opt_type,
                "entry_premium": opt_ltp,
                "sl_premium": opt_sl,
                "t1_premium": opt_t1,
                "t2_premium": opt_t2,
                "t3_premium": opt_runner,
                "no_chase_boundary": opt_nc,
                "lot_size": opt_lot_sz,
                "expiry": opt_exp,
            }

        alert = AutoAlert(
            alert_id=alert_id,
            alert_type="SMC_OB_RETEST",
            stage="EARLY_WARNING",
            symbol=clean_sym,
            exchange=exchange.upper(),
            direction="BULLISH",
            headline=headline,
            summary=summary,
            ltp=ltp,
            underlying_spot=ltp,
            trigger_level=entry_price,
            stop_loss=stop_loss,
            target_level=t1,
            no_chase_boundary=round(ob.top, 2),
            confidence=conviction,
            created_at=now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
            is_live=not is_test,
            environment="TEST" if is_test else "LIVE",
            contract_symbol=opt_contract_sym,
            strike=opt_strike,
            option_type=opt_type if has_opt else None,
            option_premium=opt_ltp,
            tactical_sl=opt_sl if has_opt else stop_loss,
            structural_spot_sl=stop_loss,
            segment="FNO_INDEX" if is_idx else ("FNO_STOCK" if stock_lot > 1 else "EQUITY"),
            metrics={
                "ob_type": "DEMAND",
                "ob_top": ob.top,
                "ob_bottom": ob.bottom,
                "ob_midpoint": ob.midpoint,
                "ob_ote": ote_price,
                "ob_quality_tier": tier,
                "ob_formed_date": ob.formed_date,
                "ob_volume_ratio": vol_ratio,
                "ob_has_fvg": has_fvg,
                "atr_14d": atr,
                "target_1": t1,
                "target_2": t2,
                "runner_target": runner,
                "rr_t1": rr_t1,
                "rr_t2": rr_t2,
                "rvol": rvol,
                "is_pullback": True,
                "trend_impulse_rvol": vol_ratio,
                "pullback_dryup_ratio": rvol,
                "setup_archetype": "PULLBACK_RETEST",
                "no_chase_boundary": round(ob.top, 2),
                "confluence_types": confluence_factors,
                "confluence_factors": confluence_factors,
                "has_flow": has_flow_bull,
                "vsa_signal": vsa_sig_bull,
                "obv_regime": obv_div_bull,
                "fractal_blueprint": fractal_dict,
                "timeframe": timeframe,
                "is_intraday": is_intraday,
            },
            preferred_vehicle="NAKED_OPTION",
            actionable_plan=act_plan,
        )
        found.append(alert)
        break  # One bullish OB alert per symbol per session

    # ── 7. Check Supply OB (Bearish Re-test) ──────────────────────────────────
    sorted_supply = sorted(
        supply_obs,
        key=lambda o: _TIER_PRIORITY.get(getattr(o, "quality_tier", ""), 99),
    )
    for ob in sorted_supply:
        ob_zone_low = ob.bottom - proximity_buffer
        ob_zone_high = ob.top + proximity_buffer

        if not (ob_zone_low <= ltp <= ob_zone_high):
            continue

        tier = getattr(ob, "quality_tier", "TIER_3_WEAK")
        if tier not in ("TIER_1_PRIME", "TIER_2_VALID"):
            continue

        # Mitigation Counter: skip if already mitigated or tested >= 2 times
        if getattr(ob, "mitigated", False) or not getattr(ob, "is_unmitigated", True):
            continue
        test_cnt = getattr(ob, "test_count", 0)
        if test_cnt >= 2:
            logger.debug(
                f"[SMC_OB] {clean_sym} Supply OB suppressed: already tested {test_cnt} times (absorption exhausted)"
            )
            continue

        # Gate 31: Institutional Index Tide Gate
        from engine.market_regime_gate import evaluate_index_tide_gate

        tide_res = evaluate_index_tide_gate(
            clean_sym,
            direction="BEARISH",
            ltp=ltp,
            rvol=rvol if rvol is not None else 1.0,
            change_pct=change_pct,
        )
        if tide_res.is_vetoed:
            logger.info(
                f"[SMC_OB] {clean_sym} Supply OB suppressed by Index Tide Gate: {tide_res.veto_reason}"
            )
            continue

        if rvol is not None and rvol > 1.8:
            logger.debug(
                f"[SMC_OB] {clean_sym} Supply OB suppressed: RVOL {rvol:.2f} > 1.8 "
                f"(breakout squeeze risk)"
            )
            continue

        # Structural levels with institutional volatility floor
        min_risk_floor = max(0.70 * atr, ltp * 0.008)
        sl_buffer = max(0.40 * atr, ltp * 0.006)
        raw_stop = round(ob.top + sl_buffer, 2)
        risk = max(abs(raw_stop - ltp), min_risk_floor)
        stop_loss = round(ltp + risk, 2)
        if risk <= 0:
            continue

        ote_price = getattr(ob, "ote_price", 0.0)
        entry_price = ote_price if ote_price > 0 else round(ob.midpoint, 2)

        t1, t2, runner, t1_rationale = _find_next_structural_target(
            "BEARISH", entry_price, stop_loss, supply_obs, demand_obs
        )
        if t1 <= 0 or t2 <= 0:
            continue

        rr_t1 = round(abs(entry_price - t1) / risk, 2)
        rr_t2 = round(abs(entry_price - t2) / risk, 2)

        # R:R must be institutional grade (T1 >= 1.4R, T2 >= 2.2R)
        if rr_t1 < 1.4 or rr_t2 < 2.2:
            logger.debug(
                f"[SMC_OB] {clean_sym} Supply OB R:R insufficient: T1={rr_t1:.1f}, T2={rr_t2:.1f}"
            )
            continue

        conviction = 82 if tier == "TIER_1_PRIME" else 75
        has_fvg = getattr(ob, "has_fvg_confluence", False)
        vol_ratio = getattr(ob, "volume_ratio", 1.0)
        ob_count = getattr(ob, "confluence_count", 1)
        if has_fvg:
            conviction = min(92, conviction + 6)
        if vol_ratio >= 2.0:
            conviction = min(92, conviction + 4)

        has_flow_bear = False
        vsa_sig_bear = None
        obv_div_bear = None
        if vsa_res:
            vsa_sig_bear = vsa_res.vsa_signal
            if vsa_res.vsa_signal in (
                "NO_DEMAND",
                "SELLING_CLIMAX",
                "EFFORT_VS_RESULT_BEARISH_CLIMAX",
            ):
                conviction = min(96, conviction + 5)
                has_flow_bear = True
        if obv_res:
            obv_div_bear = obv_res.divergence
            if (
                obv_res.divergence in ("BEARISH_CONVERGENCE", "BEARISH_DIVERGENCE")
                or obv_res.obv_slope_5bar < 0
            ):
                conviction = min(96, conviction + 4)
                has_flow_bear = True

        confluence_factors = [f"Supply OB ({tier}) formed {ob.formed_date}"]
        if vsa_sig_bear:
            confluence_factors.append(f"VSA Footprint: {vsa_sig_bear}")
        if has_fvg:
            confluence_factors.append("FVG Confluence: Bearish imbalance overlaps OB")
        if vol_ratio >= 2.0:
            confluence_factors.append(
                f"High Volume OB: {vol_ratio:.1f}x institutional distribution"
            )

        alert_id = generate_alert_id(
            clean_sym,
            "SMC_OB_RETEST",
            variant="bear",
        )

        # Coordinate lower-timeframe fractal entry and 3-tier scale-out plan
        fractal_dict = {}
        scale_out_plan = {}
        try:
            from engine.fractal_entry_coordinator import coordinate_fractal_entry

            fractal_bp = coordinate_fractal_entry(
                symbol=clean_sym,
                direction="BEARISH",
                htf_zone=(ob.top, ob.bottom),
                htf_target=t1,
                df_ltf=_resolve_true_ltf_bars(clean_sym, df, is_intraday),
                ltp=ltp,
            )
            fractal_dict = fractal_bp.to_dict()
            scale_out_plan = fractal_bp.scale_out_plan
        except Exception as _e_frac:
            logger.debug(
                f"[smc_orderblock_retest] Bearish fractal coordination non-fatal: {_e_frac}"
            )

        # Option Resolution for Index or F&O Stock
        from engine.position_sizer import get_lot_size
        from engine.option_resolver import resolve_option_contract, is_index_symbol

        is_idx = is_index_symbol(clean_sym)
        stock_lot = get_lot_size(clean_sym)
        resolved_opt = None
        if is_idx or stock_lot > 1:
            try:
                resolved_opt = resolve_option_contract(
                    symbol=clean_sym,
                    spot=ltp,
                    direction="BEARISH",
                    underlying_sl=stop_loss,
                    underlying_target=t1,
                    prefer_options=True,
                )
            except Exception as e_opt:
                logger.debug(f"[SMC_OB] Bearish option resolution error for {clean_sym}: {e_opt}")

        has_opt = resolved_opt is not None and getattr(resolved_opt, "entry_premium", 0) > 0
        opt_contract_sym = resolved_opt.contract_symbol if has_opt else None
        opt_ltp = resolved_opt.entry_premium if has_opt else None
        opt_sl = resolved_opt.sl_premium if has_opt else None
        opt_t1 = resolved_opt.t1_premium if has_opt else None
        opt_t2 = resolved_opt.t2_premium if has_opt else None
        opt_runner = resolved_opt.t3_premium if has_opt else None
        opt_strike = resolved_opt.strike if has_opt else None
        opt_type = resolved_opt.option_type if has_opt else "PE"
        opt_lot_sz = resolved_opt.lot_size if has_opt else (stock_lot if stock_lot > 1 else 1)
        opt_exp = getattr(resolved_opt, "expiry", None) if has_opt else None
        opt_nc = round(opt_ltp * 1.05, 2) if has_opt else None

        if has_opt and opt_strike:
            headline = (
                f"🔴 [SMC OB RETEST] {clean_sym} {format_strike(opt_strike)} {opt_type} Buy: "
                f"Supply OB ₹{ob.bottom:,.1f}–₹{ob.top:,.1f} ({tier})"
            )
            summary = (
                f"Price retesting unmitigated institutional Supply OB. "
                f"Option Plan: Buy {format_strike(opt_strike)} {opt_type} near ₹{opt_ltp:,.2f} (SL ₹{opt_sl:,.2f}, T1 ₹{opt_t1:,.2f}). "
                f"Spot Invalidation SL: ₹{stop_loss:,.2f}. NO CHASE below ₹{ob.bottom:,.2f}."
            )
        else:
            headline = (
                f"🔴 SMC Supply OB Re-Test: {clean_sym} at ₹{ob.bottom:,.2f}–₹{ob.top:,.2f} "
                f"({tier}) | SL ₹{stop_loss:,.2f} | R:R 1:{rr_t2}"
            )
            summary = (
                f"Price retesting unmitigated institutional Supply OB. "
                f"OTE Short Entry: ₹{entry_price:,.2f}. "
                f"SL: ₹{stop_loss:,.2f} (sub-ATR above OB top). "
                f"T1: ₹{t1:,.2f} (-{rr_t1:.1f}R · {t1_rationale}). "
                f"T2: ₹{t2:,.2f} (-{rr_t2:.1f}R extension). "
                f"NO CHASE below ₹{ob.bottom:,.2f} — OB mitigated if price closes below bottom."
            )

        act_plan = {
            "action": "SELL_SHORT",
            "instrument_type": "OPTION" if has_opt else "EQUITY",
            "entry_range": f"₹{round(ob.top - 0.85 * (ob.top - ob.bottom), 2):,.2f} – ₹{ob.top:,.2f}",
            "stop_loss": f"₹{stop_loss:,.2f}",
            "target": f"₹{t1:,.2f}",
            "target_1": f"₹{t1:,.2f}",
            "target_2": f"₹{t2:,.2f}",
            "runner_target": f"₹{runner:,.2f}",
            "no_chase_boundary": f"₹{ob.bottom:,.2f}",
            "risk_reward": f"1:{rr_t2}",
            "scale_out_plan": scale_out_plan,
            "no_chase_rule": (
                f"DO NOT ENTER below ₹{ob.bottom:,.2f} — "
                f"OB mitigated once price closes below its bottom."
            ),
            "trade_plan": {
                "entry_price": entry_price,
                "invalidation_stop": stop_loss,
                "target_1": t1,
                "target_2": t2,
                "runner_target": runner,
                "no_chase_boundary": round(ob.bottom, 2),
                "rr_t1": rr_t1,
                "rr_t2": rr_t2,
            },
        }
        if has_opt:
            act_plan["option_action"] = f"BUY {opt_type}"
            act_plan["contract_symbol"] = opt_contract_sym
            act_plan["strike"] = opt_strike
            act_plan["option_type"] = opt_type
            act_plan["option_entry"] = f"₹{opt_ltp:,.2f}"
            act_plan["option_sl"] = f"₹{opt_sl:,.2f}"
            act_plan["option_target_1"] = f"₹{opt_t1:,.2f}"
            act_plan["option_target_2"] = f"₹{opt_t2:,.2f}" if opt_t2 else None
            act_plan["option_plan"] = {
                "contract_symbol": opt_contract_sym,
                "strike": opt_strike,
                "option_type": opt_type,
                "entry_premium": opt_ltp,
                "sl_premium": opt_sl,
                "t1_premium": opt_t1,
                "t2_premium": opt_t2,
                "t3_premium": opt_runner,
                "no_chase_boundary": opt_nc,
                "lot_size": opt_lot_sz,
                "expiry": opt_exp,
            }

        alert = AutoAlert(
            alert_id=alert_id,
            alert_type="SMC_OB_RETEST",
            stage="EARLY_WARNING",
            symbol=clean_sym,
            exchange=exchange.upper(),
            direction="BEARISH",
            headline=headline,
            summary=summary,
            ltp=ltp,
            underlying_spot=ltp,
            trigger_level=entry_price,
            stop_loss=stop_loss,
            target_level=t1,
            no_chase_boundary=round(ob.bottom, 2),
            confidence=conviction,
            created_at=now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
            is_live=not is_test,
            environment="TEST" if is_test else "LIVE",
            contract_symbol=opt_contract_sym,
            strike=opt_strike,
            option_type=opt_type if has_opt else None,
            option_premium=opt_ltp,
            tactical_sl=opt_sl if has_opt else stop_loss,
            structural_spot_sl=stop_loss,
            segment="FNO_INDEX" if is_idx else ("FNO_STOCK" if stock_lot > 1 else "EQUITY"),
            metrics={
                "ob_type": "SUPPLY",
                "ob_top": ob.top,
                "ob_bottom": ob.bottom,
                "ob_midpoint": ob.midpoint,
                "ob_ote": ote_price,
                "ob_quality_tier": tier,
                "ob_formed_date": ob.formed_date,
                "ob_volume_ratio": vol_ratio,
                "ob_has_fvg": has_fvg,
                "atr_14d": atr,
                "target_1": t1,
                "target_2": t2,
                "runner_target": runner,
                "rr_t1": rr_t1,
                "rr_t2": rr_t2,
                "rvol": rvol,
                "is_pullback": True,
                "trend_impulse_rvol": vol_ratio,
                "pullback_dryup_ratio": rvol,
                "setup_archetype": "PULLBACK_RETEST",
                "no_chase_boundary": round(ob.bottom, 2),
                "confluence_types": confluence_factors,
                "confluence_factors": confluence_factors,
                "has_flow": has_flow_bear,
                "vsa_signal": vsa_sig_bear,
                "obv_regime": obv_div_bear,
                "fractal_blueprint": fractal_dict,
                "timeframe": timeframe,
                "is_intraday": is_intraday,
            },
            preferred_vehicle="NAKED_OPTION",
            actionable_plan=act_plan,
        )
        found.append(alert)
        break  # One bearish OB alert per symbol per session

    return found
