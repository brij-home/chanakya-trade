"""
engine/pullback_level_resolver.py
─────────────────────────────────
Institutional Pullback-to-Value & Limit Entry Level Resolver.

Calculates mathematically grounded, asymmetric limit entry zones for trending
assets (Indices and F&O Equities) to eliminate FOMO market chasing at highs/lows.

Mathematical Foundations:
1. Session Intraday VWAP (Volume Weighted Average Price) - The Institutional Fair Value Anchor.
2. Fibonacci Optimal Trade Entry (OTE) Zone:
   - 38.2% Retracement: Shallow continuation / runaway momentum.
   - 50.0% Retracement: Equilibrium price.
   - 61.8% Retracement: Golden Pocket / Deep institutional discount.
3. Dynamic Invalidation Stop:
   - Below VWAP or Order Block Floor with dynamic noise buffer (1.2x 5m ATR).
4. Asymmetric Reward Escalation:
   - Target 1: +2.0R to +2.5R (Scale 50% & trail stop-loss to Breakeven).
   - Target 2: +4.0R to +4.5R (Expansion target).
   - Target 3: +6.0R+ (Moonshot runner).
5. Option Premium Limit Mapping:
   - Translates underlying Spot Limit Entry Zone into exact Option Contract Limit Buy price
     using Delta: Limit_Opt ≈ CMP_Opt - Delta * (Spot_CMP - Spot_Limit).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from engine.alert_identity import canonical_alert_symbol
from engine.option_resolver import resolve_option_contract, is_index_symbol

logger = logging.getLogger("chanakya.engine.pullback_level_resolver")


@dataclass
class PullbackLevelPlan:
    """Institutional limit entry and asymmetric risk plan anchored to fair value."""

    symbol: str
    direction: str  # "BULLISH" | "BEARISH"
    spot_cmp: float
    vwap: float
    entry_zone_min: float
    entry_zone_max: float
    entry_zone_mid: float
    stop_loss: float
    risk_pts: float
    target_1: float
    target_2: float
    target_3: float
    rr_t1: float
    rr_t2: float
    no_chase_price: float
    opt_symbol: Optional[str] = None
    opt_entry_limit: Optional[float] = None
    opt_sl: Optional[float] = None
    opt_t1: Optional[float] = None
    opt_t2: Optional[float] = None
    actionable_summary: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


def _extract_structural_anchors(
    work_df: Any,
    is_bull: bool,
    effective_spot: float,
    effective_vwap: float,
    atr_val: float,
) -> dict[str, Any]:
    """
    Extract real structural anchors (Swing-to-Swing OTE, FVG, Order Blocks, Liquidity Sweeps,
    and Volume Profile POC/VAH/VAL) symmetrically for Bullish and Bearish setups.
    """
    anchors: list[tuple[float, int, str]] = []  # (level, weight, tag)
    sl_anchor: Optional[float] = None
    swing_high: Optional[float] = None
    swing_low: Optional[float] = None

    try:
        from analysis.market_structure import (
            detect_fair_value_gaps,
            detect_liquidity_sweeps,
            detect_order_blocks,
            find_swing_points,
        )

        # 1. Swing-to-Swing impulse bounds (last structural displacement leg)
        swings = find_swing_points(work_df, window=2)
        if swings:
            all_lows = [float(s.price) for s in swings if getattr(s, "type", "") == "LOW"]
            all_highs = [float(s.price) for s in swings if getattr(s, "type", "") == "HIGH"]
            if is_bull:
                if all_lows:
                    swing_low = all_lows[-1]
                if all_highs:
                    swing_high = max(all_highs[-1], float(work_df["high"].tail(6).max()))
            else:
                if all_highs:
                    swing_high = all_highs[-1]
                if all_lows:
                    swing_low = min(all_lows[-1], float(work_df["low"].tail(6).min()))

        # 2. Fair Value Gaps (unmitigated imbalance zones)
        fvgs = detect_fair_value_gaps(work_df) or []
        target_fvg_type = "BULLISH" if is_bull else "BEARISH"
        for fvg in reversed(fvgs):
            if getattr(fvg, "filled", False):
                continue
            if getattr(fvg, "type", "") == target_fvg_type:
                mid_fvg = float(getattr(fvg, "ce_midpoint", 0.0) or ((fvg.top + fvg.bottom) / 2.0))
                if (is_bull and mid_fvg <= effective_spot * 1.002) or (
                    not is_bull and mid_fvg >= effective_spot * 0.998
                ):
                    anchors.append((mid_fvg, 3, "FVG"))
                    sl_anchor = float(fvg.bottom if is_bull else fvg.top)
                    break

        # 3. Order Blocks
        demand_obs, supply_obs = detect_order_blocks(work_df, swings)
        obs = demand_obs if is_bull else supply_obs
        for ob in reversed(obs):
            if getattr(ob, "mitigated", False):
                continue
            ob_mid = float((ob.top + ob.bottom) / 2.0)
            if (is_bull and ob_mid <= effective_spot * 1.002) or (
                not is_bull and ob_mid >= effective_spot * 0.998
            ):
                anchors.append((ob_mid, 3, "ORDER_BLOCK"))
                ob_tail = float(ob.bottom if is_bull else ob.top)
                if sl_anchor is None:
                    sl_anchor = ob_tail
                else:
                    sl_anchor = min(sl_anchor, ob_tail) if is_bull else max(sl_anchor, ob_tail)
                break

        # 4. Liquidity Sweeps
        sweeps = detect_liquidity_sweeps(work_df, swings) or []
        target_sweep = "BULLISH_SWEEP" if is_bull else "BEARISH_SWEEP"
        for sw in reversed(sweeps):
            if getattr(sw, "type", "") == target_sweep:
                lvl = float(getattr(sw, "swept_level", 0.0) or 0.0)
                if lvl > 0:
                    anchors.append((lvl, 3, "LIQUIDITY_SWEEP"))
                    if sl_anchor is None:
                        sl_anchor = lvl
                    else:
                        sl_anchor = min(sl_anchor, lvl) if is_bull else max(sl_anchor, lvl)
                    break
    except Exception as e_ms:
        logger.debug(f"[PullbackLevelResolver] Market structure extraction skipped: {e_ms}")

    # 5. Volume Profile (properly unpacking 4-tuple)
    try:
        if "volume" in work_df.columns and float(work_df["volume"].sum()) > 0:
            from analysis.volume_profile import compute_volume_profile

            vp_poc, vp_vah, vp_val, _ = compute_volume_profile(work_df, num_bins=16)
            if vp_poc > 0:
                if (is_bull and vp_poc <= effective_spot * 1.002) or (
                    not is_bull and vp_poc >= effective_spot * 0.998
                ):
                    anchors.append((float(vp_poc), 2, "VP_POC"))
            if is_bull and vp_val > 0 and vp_val <= effective_spot * 1.002:
                anchors.append((float(vp_val), 2, "VP_VAL"))
            elif (not is_bull) and vp_vah > 0 and vp_vah >= effective_spot * 0.998:
                anchors.append((float(vp_vah), 2, "VP_VAH"))
    except Exception as e_vp:
        logger.debug(f"[PullbackLevelResolver] Volume profile extraction skipped: {e_vp}")

    if effective_vwap > 0:
        if (is_bull and effective_vwap <= effective_spot * 1.002) or (
            not is_bull and effective_vwap >= effective_spot * 0.998
        ):
            anchors.append((float(effective_vwap), 2, "VWAP"))

    return {
        "anchors": anchors,
        "sl_anchor": sl_anchor,
        "swing_high": swing_high,
        "swing_low": swing_low,
    }


def resolve_pullback_entry(
    symbol: str,
    direction: str,
    spot: float,
    vwap: float,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    atr_5m: Optional[float] = None,
    prefer_options: bool = True,
    df_5m: Optional[Any] = None,
    gex_context: Optional[dict[str, Any]] = None,
    require_listed_contract: bool = True,
    resolve_options: bool = True,
) -> PullbackLevelPlan:
    """
    Computes an institutional limit entry plan for a trending asset.
    Uses Swing-to-Swing OTE (0.50-0.705) intersected with FVG, Order Blocks, Liquidity Sweeps,
    and Volume Profile POC/VAH/VAL when intraday OHLCV is supplied (or cached in MarketMatrix),
    falling back safely to VWAP/Fib bands when OHLCV is absent.
    """
    import os

    clean_sym = canonical_alert_symbol(symbol)
    is_index = is_index_symbol(clean_sym)
    norm_dir = direction.upper().strip()
    is_bull = norm_dir in ("BULLISH", "BUY", "LONG")

    effective_spot = max(0.05, float(spot))
    has_real_vwap = bool(vwap and float(vwap) > 0)
    effective_vwap = (
        float(vwap)
        if has_real_vwap
        else (effective_spot * 0.998 if is_bull else effective_spot * 1.002)
    )

    work_df = df_5m
    is_test_env = (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )
    if work_df is None and not is_test_env:
        try:
            from engine.market_matrix import get_market_matrix

            mm_df = get_market_matrix().get_candles_df(clean_sym, timeframe="5m", limit=80)
            if mm_df is not None and len(mm_df) >= 12:
                work_df = mm_df
        except Exception:
            work_df = None

    inferred_atr = float(atr_5m) if (atr_5m and float(atr_5m) > 0) else 0.0
    if inferred_atr <= 0 and work_df is not None and len(work_df) >= 5:
        try:
            tr_vals = (work_df["high"].astype(float) - work_df["low"].astype(float)).tail(14).mean()
            if float(tr_vals) > 0:
                inferred_atr = float(tr_vals)
        except Exception as e_suppressed:
            logger.debug(
                f"[pullback_level_resolver] Non-fatal exception suppressed: {e_suppressed}"
            )

    struct_info: dict[str, Any] = {}
    if work_df is not None and len(work_df) >= 12:
        struct_info = _extract_structural_anchors(
            work_df=work_df,
            is_bull=is_bull,
            effective_spot=effective_spot,
            effective_vwap=float(vwap) if has_real_vwap else 0.0,
            atr_val=inferred_atr,
        )

    anchors: list[tuple[float, int, str]] = struct_info.get("anchors") or []
    sl_anchor: Optional[float] = struct_info.get("sl_anchor")
    swing_high: Optional[float] = struct_info.get("swing_high")
    swing_low: Optional[float] = struct_info.get("swing_low")
    anchor_tags = sorted({tag for _, _, tag in anchors})
    structural_quality = (
        "STRUCTURAL_SMC_VP" if anchors else ("VWAP_FIB" if has_real_vwap else "SCALAR_FALLBACK")
    )

    if is_bull:
        high = (
            float(swing_high)
            if (swing_high and swing_high >= effective_spot)
            else (
                float(day_high)
                if (day_high and day_high >= effective_spot)
                else effective_spot * 1.004
            )
        )
        low = (
            float(swing_low)
            if (swing_low and 0 < swing_low < high)
            else (
                float(day_low)
                if (day_low and 0 < day_low <= effective_spot)
                else (effective_vwap if effective_vwap > 0 else effective_spot * 0.994)
            )
        )
        if low >= high:
            low = high * 0.994

        impulse_range = max(high - low, effective_spot * 0.004)
        fib_382 = high - 0.382 * impulse_range
        fib_618 = high - 0.618 * impulse_range
        fib_705 = high - 0.705 * impulse_range

        # Default Fib + VWAP zone, then snap to highest-weight FVG/OB/Sweep/VP cluster if present
        entry_zone_max = round(min(high * 0.999, max(fib_382, effective_vwap * 1.002)), 2)
        entry_zone_min = round(max(low, min(fib_618, effective_vwap * 0.999)), 2)
        if entry_zone_min >= entry_zone_max:
            entry_zone_min = round(effective_vwap * 0.999, 2)
            entry_zone_max = round(max(effective_vwap * 1.002, effective_spot * 0.999), 2)

        ote_candidates = [
            (lvl, wt, tag)
            for lvl, wt, tag in anchors
            if (fib_705 - max(inferred_atr * 0.5, 1.0))
            <= lvl
            <= min(effective_spot * 1.001, fib_382 + max(inferred_atr * 0.5, 1.0))
        ]
        if ote_candidates:
            best_lvl = sum(lvl * wt for lvl, wt, _ in ote_candidates) / sum(
                wt for _, wt, _ in ote_candidates
            )
            half_band = max(inferred_atr * 0.28, effective_spot * 0.0005)
            entry_zone_min = round(max(low, best_lvl - half_band), 2)
            entry_zone_max = round(min(high * 0.9995, best_lvl + half_band), 2)
            if entry_zone_min >= entry_zone_max:
                entry_zone_min = round(best_lvl * 0.9995, 2)
                entry_zone_max = round(best_lvl * 1.0005, 2)

        entry_zone_mid = round((entry_zone_min + entry_zone_max) / 2.0, 2)

        min_risk_buffer = (
            (inferred_atr * 1.15)
            if inferred_atr > 0
            else max(effective_spot * 0.003, 1.5 if not is_index else 20.0)
        )
        if sl_anchor is not None and sl_anchor < entry_zone_min:
            pad = max(inferred_atr * 0.25, effective_spot * 0.0006)
            raw_sl = sl_anchor - pad
            stop_loss = round(raw_sl, 2)
            # Tight structural SL is allowed below min_risk_buffer when genuine FVG/OB/Sweep tail exists,
            # floored at 0.55x baseline noise so spread spikes don't instant-stop.
            min_struct_risk = max(effective_spot * 0.0012, 1.0 if not is_index else 12.0)
            risk_pts = max(round(entry_zone_mid - stop_loss, 2), round(min_struct_risk, 2))
        else:
            raw_sl = min(entry_zone_min, effective_vwap) - min_risk_buffer * 0.40
            stop_loss = round(raw_sl, 2)
            risk_pts = max(round(entry_zone_mid - stop_loss, 2), round(min_risk_buffer, 2))

        target_1 = round(entry_zone_mid + 2.0 * risk_pts, 2)
        target_2 = round(entry_zone_mid + 4.0 * risk_pts, 2)
        target_3 = round(entry_zone_mid + 6.0 * risk_pts, 2)
        no_chase_price = round(high + 0.15 * risk_pts, 2)

    else:
        low = (
            float(swing_low)
            if (swing_low and 0 < swing_low <= effective_spot)
            else (
                float(day_low)
                if (day_low and 0 < day_low <= effective_spot)
                else effective_spot * 0.996
            )
        )
        high = (
            float(swing_high)
            if (swing_high and swing_high > low)
            else (
                float(day_high)
                if (day_high and day_high >= effective_spot)
                else (effective_vwap if effective_vwap > 0 else effective_spot * 1.006)
            )
        )
        if high <= low:
            high = low * 1.006

        impulse_range = max(high - low, effective_spot * 0.004)
        fib_382 = low + 0.382 * impulse_range
        fib_618 = low + 0.618 * impulse_range
        fib_705 = low + 0.705 * impulse_range

        entry_zone_min = round(max(low * 1.001, min(fib_382, effective_vwap * 0.998)), 2)
        entry_zone_max = round(min(high, max(fib_618, effective_vwap * 1.001)), 2)
        if entry_zone_min >= entry_zone_max:
            entry_zone_max = round(effective_vwap * 1.001, 2)
            entry_zone_min = round(min(effective_vwap * 0.998, effective_spot * 1.001), 2)

        ote_candidates = [
            (lvl, wt, tag)
            for lvl, wt, tag in anchors
            if max(effective_spot * 0.999, fib_382 - max(inferred_atr * 0.5, 1.0))
            <= lvl
            <= (fib_705 + max(inferred_atr * 0.5, 1.0))
        ]
        if ote_candidates:
            best_lvl = sum(lvl * wt for lvl, wt, _ in ote_candidates) / sum(
                wt for _, wt, _ in ote_candidates
            )
            half_band = max(inferred_atr * 0.28, effective_spot * 0.0005)
            entry_zone_min = round(max(low * 1.0005, best_lvl - half_band), 2)
            entry_zone_max = round(min(high, best_lvl + half_band), 2)
            if entry_zone_min >= entry_zone_max:
                entry_zone_min = round(best_lvl * 0.9995, 2)
                entry_zone_max = round(best_lvl * 1.0005, 2)

        entry_zone_mid = round((entry_zone_min + entry_zone_max) / 2.0, 2)

        min_risk_buffer = (
            (inferred_atr * 1.15)
            if inferred_atr > 0
            else max(effective_spot * 0.003, 1.5 if not is_index else 20.0)
        )
        if sl_anchor is not None and sl_anchor > entry_zone_max:
            pad = max(inferred_atr * 0.25, effective_spot * 0.0006)
            raw_sl = sl_anchor + pad
            stop_loss = round(raw_sl, 2)
            min_struct_risk = max(effective_spot * 0.0012, 1.0 if not is_index else 12.0)
            risk_pts = max(round(stop_loss - entry_zone_mid, 2), round(min_struct_risk, 2))
        else:
            raw_sl = max(entry_zone_max, effective_vwap) + min_risk_buffer * 0.40
            stop_loss = round(raw_sl, 2)
            risk_pts = max(round(stop_loss - entry_zone_mid, 2), round(min_risk_buffer, 2))

        target_1 = round(entry_zone_mid - 2.0 * risk_pts, 2)
        target_2 = round(entry_zone_mid - 4.0 * risk_pts, 2)
        target_3 = round(entry_zone_mid - 6.0 * risk_pts, 2)
        no_chase_price = round(low - 0.15 * risk_pts, 2)

    # Check opposing GEX/OI Wall headroom
    wall_clearance_rr: Optional[float] = None
    gex_headroom_status = "UNCHECKED"
    if isinstance(gex_context, dict):
        opp_wall = gex_context.get("call_wall") if is_bull else gex_context.get("put_wall")
        try:
            wall_val = float(opp_wall) if opp_wall is not None else 0.0
            if wall_val > 0:
                room = (wall_val - entry_zone_mid) if is_bull else (entry_zone_mid - wall_val)
                wall_clearance_rr = round(room / max(0.01, risk_pts), 2)
                if room > 0 and (
                    (is_bull and wall_val < target_1) or (not is_bull and wall_val > target_1)
                ):
                    target_1 = round(wall_val, 2)
                    gex_headroom_status = "WALL_CAPPED"
                elif wall_clearance_rr < 1.2:
                    gex_headroom_status = "WALL_CONSTRAINED"
                else:
                    gex_headroom_status = "CLEAR"
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(
                f"[pullback_level_resolver] Non-fatal exception suppressed: {e_suppressed}"
            )

    rr_t1 = round(abs(target_1 - entry_zone_mid) / max(0.01, risk_pts), 1)
    rr_t2 = round(abs(target_2 - entry_zone_mid) / max(0.01, risk_pts), 1)

    # ── Map to Derivative Option Contract ──────────────────────────
    opt_symbol = None
    opt_entry_limit = None
    opt_sl = None
    opt_t1 = None
    opt_t2 = None

    try:
        resolved_opt = (
            resolve_option_contract(
                symbol=clean_sym,
                spot=effective_spot,
                direction="BULLISH" if is_bull else "BEARISH",
                underlying_sl=stop_loss,
                underlying_target=target_1,
                prefer_options=prefer_options or is_index,
                require_listed_contract=require_listed_contract,
            )
            if resolve_options
            else None
        )
        if (
            resolved_opt
            and resolved_opt.entry_premium > 0
            and not (require_listed_contract and getattr(resolved_opt, "is_estimated", False))
        ):
            opt_delta = abs(float(getattr(resolved_opt, "delta", 0.5) or 0.5))
            spot_discount = max(
                0.0,
                (effective_spot - entry_zone_mid) if is_bull else (entry_zone_mid - effective_spot),
            )
            # Cap linear delta discount at 30% of live option premium so deep spot pullbacks
            # never collapse opt_entry_limit/no_chase_boundary to unachievable fractions.
            min_pullback_premium = round(max(0.05, resolved_opt.entry_premium * 0.70), 2)
            adj_entry = round(
                max(min_pullback_premium, resolved_opt.entry_premium - opt_delta * spot_discount),
                2,
            )
            opt_symbol = resolved_opt.contract_symbol
            opt_entry_limit = adj_entry
            if adj_entry < resolved_opt.entry_premium and adj_entry > 0:
                opt_sl = round(
                    max(0.05, min(resolved_opt.sl_premium, adj_entry * 0.78)),
                    2,
                )
            else:
                opt_sl = resolved_opt.sl_premium
            opt_t1 = resolved_opt.t1_premium
            opt_t2 = resolved_opt.t2_premium
    except Exception as e_opt:
        logger.debug(
            f"[PullbackLevelResolver] Option resolution non-fatal for {clean_sym}: {e_opt}"
        )

    dir_label = "BUY (CALL)" if is_bull else "SELL (PUT)"
    actionable_summary = (
        f"🎯 [PULLBACK TO VALUE] {clean_sym} {dir_label}: "
        f"Do NOT chase CMP ₹{effective_spot:,.1f}. "
        f"Arm Limit Entry Zone ₹{entry_zone_min:,.1f} - ₹{entry_zone_max:,.1f} "
        f"(Mid: ₹{entry_zone_mid:,.1f}). "
        f"SL: ₹{stop_loss:,.1f} ({risk_pts:,.1f} pts risk). "
        f"T1: ₹{target_1:,.1f} (+{rr_t1}R), T2: ₹{target_2:,.1f} (+{rr_t2}R). "
        f"NO CHASE {'above' if is_bull else 'below'} ₹{no_chase_price:,.1f}."
    )

    return PullbackLevelPlan(
        symbol=clean_sym,
        direction="BULLISH" if is_bull else "BEARISH",
        spot_cmp=effective_spot,
        vwap=effective_vwap,
        entry_zone_min=entry_zone_min,
        entry_zone_max=entry_zone_max,
        entry_zone_mid=entry_zone_mid,
        stop_loss=stop_loss,
        risk_pts=risk_pts,
        target_1=target_1,
        target_2=target_2,
        target_3=target_3,
        rr_t1=rr_t1,
        rr_t2=rr_t2,
        no_chase_price=no_chase_price,
        opt_symbol=opt_symbol,
        opt_entry_limit=opt_entry_limit,
        opt_sl=opt_sl,
        opt_t1=opt_t1,
        opt_t2=opt_t2,
        actionable_summary=actionable_summary,
        metadata={
            "fib_382": fib_382,
            "fib_618": fib_618,
            "impulse_range": impulse_range,
            "structural_quality": structural_quality,
            "anchor_tags": anchor_tags,
            "structural_sl_anchor": sl_anchor,
            "wall_clearance_rr": wall_clearance_rr,
            "gex_headroom_status": gex_headroom_status,
        },
    )
