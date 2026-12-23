# -*- coding: utf-8 -*-
"""
engine/trap_invalidator.py
──────────────────────────
Institutional Adversarial Red-Teaming & Trap Falsification Engine.

Acts as the dedicated "Devil's Advocate / Red-Teamer" in the trade lifecycle.
Every candidate setup is actively scrutinized against the 4 primary institutional
market traps in Indian indices and equities:

  1. Volume Exhaustion Breakout (Dry Breakout Fakeout):
     - Breakout attempted on sub-par volume (RVOL < 0.85x 20-MA volume).
     - Retail breakout buyers trapped without institutional sponsorship.

  2. Swing Failure Rejection Wick (SFP Trap):
     - Candle momentarily swept a swing pivot by <= 0.40% but closed back inside
       with an exhaustion wick >= 50% of candle range.

  3. Delta-Neutral OI Pinning Wall Trap:
     - On 0DTE / weekly expiry, massive Call + Put OI clusters at a nearby strike
       (within <= 0.35%), acting as a market-maker gamma peg that chokes delta velocity.

  4. Structural Resistance Collision:
     - Available headroom between entry and the nearest major barrier (CPR, PDH, PDL,
       or Camarilla H4/L4) is < 0.50x initial risk (< 0.5R headroom).

Returns:
  TrapAuditResult with deterministic falsification evidence, trap score (0–100),
  and recommended operational adjustment (PROCEED, DEMOTE_TO_LIMIT_RETEST, HARD_VETO).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

import pandas as pd
import numpy as np

logger = logging.getLogger("chanakya.engine.trap_invalidator")


@dataclass
class TrapAuditResult:
    """Detailed audit verdict from Adversarial Trap Invalidator."""

    symbol: str
    is_trap: bool
    trap_score: int  # 0 to 100 (higher = greater probability of trap)
    trap_type: str  # "CLEAN" | "VOLUME_EXHAUSTION_BREAKOUT" | "SWING_FAILURE_WICK" | "OI_PINNING_WALL" | "RESISTANCE_COLLISION"
    severity: str  # "NONE" | "LOW" | "MODERATE" | "HIGH" | "CRITICAL_INVALIDATION"
    falsification_evidence: str
    recommended_action: str  # "PROCEED" | "DEMOTE_TO_LIMIT_RETEST" | "HOLD_OR_RESIZE" | "HARD_VETO"
    headroom_pts: float
    headroom_r: float
    flags: list[str] = field(default_factory=list)
    headroom_source: str = "UNAVAILABLE_NO_BARRIER"

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "is_trap": self.is_trap,
            "trap_score": self.trap_score,
            "trap_type": self.trap_type,
            "severity": self.severity,
            "falsification_evidence": self.falsification_evidence,
            "recommended_action": self.recommended_action,
            "headroom_pts": round(self.headroom_pts, 2),
            "headroom_r": round(self.headroom_r, 2),
            "headroom_source": self.headroom_source,
            "flags": self.flags,
        }


def audit_trade_for_traps(
    symbol: str,
    direction: str,
    entry_price: float,
    stop_loss: float,
    target_1: float,
    df_bars: Optional[pd.DataFrame] = None,
    chain: Optional[list[Any]] = None,
    daily_levels: Optional[Any] = None,
    current_hour: Optional[int] = None,
    is_0dte: bool = False,
) -> TrapAuditResult:
    """
    Performs adversarial multi-factor trap audit on a candidate trade setup.
    """
    clean_sym = symbol.upper().replace("NSE:", "").replace("BSE:", "").replace(".NS", "").strip()
    dir_upper = str(direction or "").upper().strip()
    if dir_upper in ("NEUTRAL", "IRON_CONDOR", "RANGE", "SIDEWAYS"):
        return TrapAuditResult(
            symbol=clean_sym,
            is_trap=False,
            trap_score=0,
            trap_type="CLEAN",
            severity="NONE",
            falsification_evidence="Neutral defined-risk spread exempt from directional breakout traps.",
            recommended_action="PROCEED",
            headroom_pts=0.0,
            headroom_r=0.0,
            flags=["NEUTRAL_SPREAD_EXEMPT"],
            headroom_source="EXEMPT_NEUTRAL_SPREAD",
        )
    is_long = dir_upper in ("LONG", "BULLISH", "BUY", "CE")
    initial_risk = max(0.5, abs(entry_price - stop_loss))

    trap_score = 0
    flags: list[str] = []
    evidence_points: list[str] = []
    primary_trap_type = "CLEAN"
    severity = "NONE"
    action = "PROCEED"

    # Default headroom is None/unmeasured unless an observed structural barrier is identified;
    # never pretend target_1 or a 2R fallback is observed barrier headroom.
    headroom_pts = 0.0
    headroom_r = 0.0
    headroom_measured = False

    # ── 1. Check Volume Exhaustion Breakout (Dry Breakout Trap) ───────
    if df_bars is not None and len(df_bars) >= 20:
        col_v = "volume" if "volume" in df_bars.columns else "Volume"
        col_c = "close" if "close" in df_bars.columns else "Close"
        col_o = "open" if "open" in df_bars.columns else "Open"
        col_h = "high" if "high" in df_bars.columns else "High"
        col_l = "low" if "low" in df_bars.columns else "Low"

        vols = df_bars[col_v].astype(float).values
        avg_vol_20 = float(np.mean(vols[-20:-1])) if len(vols) > 20 else float(np.mean(vols))
        curr_vol = float(vols[-1])

        # Normalize partial forming bar volume by elapsed fraction of bar duration
        effective_curr_vol = curr_vol
        bar_incomplete_early = False
        try:
            idx = df_bars.index
            if len(idx) >= 2 and isinstance(idx, pd.DatetimeIndex):
                t_last = idx[-1].to_pydatetime()
                t_prev = idx[-2].to_pydatetime()
                bar_sec = max(60.0, float((t_last - t_prev).total_seconds()))
                if bar_sec <= 900.0:
                    from datetime import datetime
                    from config.constants import IST

                    now_ref = datetime.now(IST)
                    t_last_ist = (
                        t_last.replace(tzinfo=IST)
                        if t_last.tzinfo is None
                        else t_last.astimezone(IST)
                    )
                    elapsed_sec = (now_ref - t_last_ist).total_seconds()
                    if 0.0 <= elapsed_sec < bar_sec:
                        if elapsed_sec < 45.0:
                            bar_incomplete_early = True
                        else:
                            frac = max(0.25, min(1.0, elapsed_sec / bar_sec))
                            effective_curr_vol = curr_vol / frac
        except Exception as e_suppressed:
            logger.debug(f"[trap_invalidator] Non-fatal exception suppressed: {e_suppressed}")

        rvol = (
            (effective_curr_vol / avg_vol_20)
            if (avg_vol_20 > 0 and effective_curr_vol > 0)
            else None
        )

        # If breakout setup attempted on genuinely low positive volume (RVOL < 0.85x)
        if not bar_incomplete_early and rvol is not None and rvol < 0.85:
            trap_score += 35
            flags.append("DRY_VOLUME_BREAKOUT")
            evidence_points.append(
                f"Volume exhaustion: Breakout bar volume is {rvol:.2f}x 20-MA volume (< 0.85x required). "
                f"Lacks institutional accumulation sponsorship."
            )
            primary_trap_type = "VOLUME_EXHAUSTION_BREAKOUT"
            severity = "HIGH"
            action = "DEMOTE_TO_LIMIT_RETEST"

        # ── 2. Check Swing Failure Rejection Wick (SFP Trap) ──────────
        curr_h = float(df_bars[col_h].iloc[-1])
        curr_l = float(df_bars[col_l].iloc[-1])
        curr_c = float(df_bars[col_c].iloc[-1])
        curr_o = float(df_bars[col_o].iloc[-1])
        bar_range = max(0.1, curr_h - curr_l)
        prior_window = df_bars.iloc[-11:-1] if len(df_bars) >= 4 else None
        prev_swing_h = (
            float(prior_window[col_h].max())
            if prior_window is not None and len(prior_window) >= 2
            else None
        )
        prev_swing_l = (
            float(prior_window[col_l].min())
            if prior_window is not None and len(prior_window) >= 2
            else None
        )

        if is_long:
            upper_wick = curr_h - max(curr_c, curr_o)
            wick_ratio = upper_wick / bar_range
            swept_pivot_h = bool(
                prev_swing_h is not None
                and prev_swing_h > 0
                and curr_h > prev_swing_h
                and curr_c <= prev_swing_h
                and ((curr_h - prev_swing_h) / prev_swing_h) <= 0.004
            )
            if wick_ratio >= 0.50 and curr_c < curr_h:
                trap_score += 45
                flags.append("LONG_EXHAUSTION_REJECTION_WICK")
                if swept_pivot_h:
                    trap_score += 15
                    flags.append("SFP_PIVOT_SWEEP_DETECTED")
                evidence_points.append(
                    f"Bearish SFP wick: {wick_ratio:.0%} upper rejection wick at ₹{curr_h:,.1f}"
                    + (
                        f" (swept prior swing high ₹{prev_swing_h:,.1f} & closed back below)."
                        if swept_pivot_h
                        else "."
                    )
                    + " Aggressive buyers were absorbed into institutional limit asks."
                )
                primary_trap_type = "SWING_FAILURE_WICK"
                severity = "CRITICAL_INVALIDATION"
                action = "HARD_VETO"
        else:
            lower_wick = min(curr_c, curr_o) - curr_l
            wick_ratio = lower_wick / bar_range
            swept_pivot_l = bool(
                prev_swing_l is not None
                and prev_swing_l > 0
                and curr_l < prev_swing_l
                and curr_c >= prev_swing_l
                and ((prev_swing_l - curr_l) / prev_swing_l) <= 0.004
            )
            if wick_ratio >= 0.50 and curr_c > curr_l:
                trap_score += 45
                flags.append("SHORT_EXHAUSTION_REJECTION_WICK")
                if swept_pivot_l:
                    trap_score += 15
                    flags.append("SFP_PIVOT_SWEEP_DETECTED")
                evidence_points.append(
                    f"Bullish SFP wick: {wick_ratio:.0%} lower absorption wick at ₹{curr_l:,.1f}"
                    + (
                        f" (swept prior swing low ₹{prev_swing_l:,.1f} & closed back above)."
                        if swept_pivot_l
                        else "."
                    )
                    + " Aggressive sellers were absorbed into institutional limit bids."
                )
                primary_trap_type = "SWING_FAILURE_WICK"
                severity = "CRITICAL_INVALIDATION"
                action = "HARD_VETO"

    # ── 3. Check Structural Resistance / CPR Collision ────────────────
    if daily_levels is not None:
        # Check proximity to key structural barriers in trade direction
        barriers: list[tuple[str, float]] = []

        # Previous Day High / Low
        pdh = getattr(daily_levels, "pdh", 0.0) or 0.0
        pdl = getattr(daily_levels, "pdl", 0.0) or 0.0
        if pdh > 0:
            barriers.append(("PDH", pdh))
        if pdl > 0:
            barriers.append(("PDL", pdl))

        # Central Pivot Range (CPR) — normalize Top/Bottom because bc > tc when close < (H+L)/2
        cpr = getattr(daily_levels, "cpr", None)
        if isinstance(cpr, dict):
            tc = float(cpr.get("tc", 0.0) or 0.0)
            bc = float(cpr.get("bc", 0.0) or 0.0)
            cpr_top = float(cpr.get("top", 0.0) or (max(tc, bc) if tc > 0 and bc > 0 else 0.0))
            cpr_btm = float(cpr.get("bottom", 0.0) or (min(tc, bc) if tc > 0 and bc > 0 else 0.0))
            pivot = float(cpr.get("pivot", 0.0) or 0.0)
            if cpr_top > 0:
                barriers.append(("CPR_TOP", cpr_top))
            if cpr_btm > 0:
                barriers.append(("CPR_BOTTOM", cpr_btm))
            if pivot > 0:
                barriers.append(("CPR_PIVOT", pivot))

        # Camarilla Pivots (H4, L4, H3, L3)
        cam = getattr(daily_levels, "camarilla", None)
        if isinstance(cam, dict):
            h4 = float(cam.get("h4", 0.0) or 0.0)
            l4 = float(cam.get("l4", 0.0) or 0.0)
            if h4 > 0:
                barriers.append(("CAM_H4", h4))
            if l4 > 0:
                barriers.append(("CAM_L4", l4))

        # Find closest barrier ahead of entry in trade direction
        closest_barrier_name = None
        min_dist = float("inf")

        for b_name, b_price in barriers:
            if is_long and b_price > entry_price:
                dist = b_price - entry_price
                if dist < min_dist:
                    min_dist = dist
                    closest_barrier_name = b_name
            elif (not is_long) and b_price < entry_price:
                dist = entry_price - b_price
                if dist < min_dist:
                    min_dist = dist
                    closest_barrier_name = b_name

        if closest_barrier_name and min_dist < float("inf"):
            headroom_pts = min_dist
            headroom_r = round(headroom_pts / initial_risk, 2)
            headroom_measured = True

            # If headroom is less than 0.5R, trade collides directly into resistance
            if headroom_r < 0.50:
                trap_score += 50
                flags.append(f"STRUCTURAL_COLLISION_{closest_barrier_name}")
                evidence_points.append(
                    f"Structural wall collision: {closest_barrier_name} rests only {headroom_pts:.1f} pts away "
                    f"({headroom_r:.2f}R headroom vs 0.50R required). Insufficient runway before resistance."
                )
                # Preserve an independent SWING_FAILURE_WICK primary veto so downstream collision exceptions cannot waive it.
                if primary_trap_type != "SWING_FAILURE_WICK":
                    primary_trap_type = "RESISTANCE_COLLISION"
                severity = "CRITICAL_INVALIDATION"
                action = "HARD_VETO"
            elif headroom_r < 1.0:
                trap_score += 25
                flags.append(f"TIGHT_HEADROOM_{closest_barrier_name}")
                evidence_points.append(
                    f"Tight headroom: {closest_barrier_name} is situated {headroom_pts:.1f} pts away ({headroom_r:.2f}R)."
                )
                if action == "PROCEED":
                    action = "HOLD_OR_RESIZE"
                    severity = "MODERATE"

    # ── 4. Check Delta-Neutral OI Pinning Wall Trap ───────────────────
    if chain and is_0dte:
        try:
            # Locate strikes within 0.35% of entry
            nearby_strikes = []
            for item in chain:
                strike_px = getattr(item, "strike", None) or (
                    item.get("strike") if isinstance(item, dict) else 0.0
                )
                if strike_px and abs(strike_px - entry_price) / entry_price <= 0.0035:
                    call_oi = getattr(item, "call_oi", 0) or (
                        item.get("call_oi", 0) if isinstance(item, dict) else 0
                    )
                    put_oi = getattr(item, "put_oi", 0) or (
                        item.get("put_oi", 0) if isinstance(item, dict) else 0
                    )
                    total_oi = (call_oi or 0) + (put_oi or 0)
                    nearby_strikes.append((strike_px, total_oi, call_oi, put_oi))

            if nearby_strikes:
                nearby_strikes.sort(key=lambda x: x[1], reverse=True)
                top_strike, top_oi, c_oi, p_oi = nearby_strikes[0]
                # Normalize 0DTE pinning threshold by contract lot size (default 500k shares/units when unknown)
                _pin_thresh = 500000
                try:
                    from market.instruments import get_fno_lot_size

                    _exp_hint_t = None
                    if chain:
                        _c0t = chain[0]
                        _exp_hint_t = getattr(_c0t, "expiry", None) or (
                            _c0t.get("expiry") if isinstance(_c0t, dict) else None
                        )
                    _lot_t = int(get_fno_lot_size(clean_sym, expiry_date=_exp_hint_t) or 0)
                    if _lot_t > 1:
                        _pin_thresh = max(100000, _lot_t * 5000)
                except Exception as e_lot_t:
                    logger.debug(
                        "[trap_invalidator] Lot-normalized pin threshold fallback: %s", e_lot_t
                    )
                # Heavy strike pinning if combined OI is high and balance between calls & puts is tight
                if top_oi > _pin_thresh and c_oi and p_oi:
                    oi_balance = min(c_oi, p_oi) / max(1, max(c_oi, p_oi))
                    if oi_balance >= 0.70:  # Balanced strangle pinning
                        trap_score += 30
                        flags.append(f"OI_PINNING_STRANGLE_{int(top_strike)}")
                        evidence_points.append(
                            f"0DTE Gamma Pinning Wall at ₹{top_strike:,.0f} (Combined OI: {top_oi:,}, Balance: {oi_balance:.0%}). "
                            f"Market makers delta-hedging will damp directional momentum."
                        )
                        if severity not in ("HIGH", "CRITICAL_INVALIDATION"):
                            primary_trap_type = "OI_PINNING_WALL"
                            severity = "MODERATE"
                            action = "DEMOTE_TO_LIMIT_RETEST"
        except Exception as e_chain:
            logger.debug(f"[trap_invalidator] Non-fatal chain check error: {e_chain}")

    # ── 5. Game-Theory Trapped Cohort & Crowding Check ──────────────
    if df_bars is not None and len(df_bars) >= 12:
        try:
            from engine.game_theory_trap import analyze_game_theory_traps

            gt = analyze_game_theory_traps(
                symbol=clean_sym,
                direction="BULLISH" if is_long else "BEARISH",
                df_bars=df_bars,
                spot=entry_price,
            )
            if gt.trap_detected:
                trap_score += max(25, min(45, gt.trap_score)) if gt.trap_score >= 40 else 20
                flags.extend(gt.flags[:3])
                evidence_points.extend(gt.evidence[:2])
                if gt.recommended_action == "HARD_VETO_TRAP":
                    primary_trap_type = (
                        primary_trap_type if primary_trap_type != "CLEAN" else "GAME_THEORY_TRAP"
                    )
                    severity = "CRITICAL_INVALIDATION"
                    action = "HARD_VETO"
                elif severity == "NONE":
                    primary_trap_type = "GAME_THEORY_TRAP"
                    severity = "MODERATE"
                    action = "DEMOTE_TO_LIMIT_RETEST"
        except Exception as e_gt:
            logger.debug(f"[trap_invalidator] Non-fatal game-theory check skipped: {e_gt}")

    # Determine final verdict
    is_trap = (trap_score >= 40) or (severity in ("HIGH", "CRITICAL_INVALIDATION"))
    falsification_evidence = (
        " | ".join(evidence_points)
        if evidence_points
        else "No active institutional traps detected."
    )

    return TrapAuditResult(
        symbol=clean_sym,
        is_trap=is_trap,
        trap_score=min(100, trap_score),
        trap_type=primary_trap_type,
        severity=severity,
        falsification_evidence=falsification_evidence,
        recommended_action=action,
        headroom_pts=headroom_pts,
        headroom_r=headroom_r,
        flags=flags,
        headroom_source="OBSERVED_BARRIER" if headroom_measured else "UNAVAILABLE_NO_BARRIER",
    )
