"""
engine/detectors/index_directional_stages/headline_summary.py
─────────────────────────────────────────────────────────────
Unified headline & institutional HTML-safe summary builders for BULLISH (CE) and BEARISH (PE) index alerts.
"""

from __future__ import annotations

from typing import Any

from engine.detectors.index_directional_spec import DirectionSpec, DirectionalEvalState
from market.instruments import format_strike


def build_directional_headline_and_summary(
    spec: DirectionSpec, st: DirectionalEvalState
) -> tuple[str, str]:
    """Construct concise alert headline & summary matching CE/PE structural tags."""
    signals = st.signals
    signal_tags = st.signal_tags
    primary = signals[0]
    icon = spec.setup_icons.get(primary, "🟢" if spec.is_bullish else "🔴")
    clean_sym = st.clean_sym
    strike_s = format_strike(st.extra["strike"])
    opt_type = spec.option_type
    vel_badge = st.extra.get("vel_badge", "")
    spot = st.spot
    opt_ltp = st.extra["opt_ltp"]
    sl_prem = st.extra["sl_premium"]
    t1_prem = st.extra["t1_premium"]
    t1_pct = st.extra["t1_pct"]
    sl_pct = st.extra.get("sl_pct", -12.0)
    volume = st.extra["volume"]
    vol_oi = st.extra["vol_oi_ratio"]
    pchange = st.extra["pchange"]
    opt_delta = st.extra["opt_delta"]
    eff_vwap = st.effective_vwap
    stage = st.stage
    opt_word = "Call" if spec.is_bullish else "Put"
    sl_tag = "" if spec.is_bullish else f" ({sl_pct:.0f}%)"

    # 1. Primed Proximity
    cam_prox_sig = "CAMARILLA_H4_PROXIMITY" if spec.is_bullish else "CAMARILLA_L4_PROXIMITY"
    day_prox_sig = "DAY_HIGH_PROXIMITY" if spec.is_bullish else "DAY_LOW_PROXIMITY"
    if cam_prox_sig in signals and stage == "PRIMED":
        tag_k = "camarilla_h4_proximity" if spec.is_bullish else "camarilla_l4_proximity"
        lvl_k = "cam_h4" if spec.is_bullish else "cam_l4"
        lvl_lbl = "H4" if spec.is_bullish else "L4"
        watch_dir = "BREAKOUT" if spec.is_bullish else "BREAKDOWN"
        info = signal_tags.get(tag_k, {})
        lvl = float(info.get(lvl_k, 0) or 0.0)
        d_abs = abs(float(opt_delta or 0.45))
        diff = max(0.0, (lvl - spot) if spec.is_bullish else (spot - lvl))
        est = round(max(opt_ltp, opt_ltp + d_abs * diff), 1) if lvl > 0 else opt_ltp
        rel_word = "below" if spec.is_bullish else "above"
        hl = f"⚡ [PRIMED PROXIMITY] CAMARILLA {lvl_lbl} {watch_dir} WATCH: {clean_sym} {strike_s} {opt_type}"
        sm = (
            f"Pre-{watch_dir.title()} Proximity Watch: Spot (₹{spot:,.1f}) approaching Camarilla {lvl_lbl} (₹{lvl:,.1f}, "
            f"{info.get('proximity_pct', 0.2):.2f}% {rel_word}). Stage contract now in broker watchlist. "
            f"Entry Trigger: Spot ₹{lvl:,.1f} (Opt CMP ₹{opt_ltp:,.1f} -> Est. Trigger Prem ~₹{est:,.1f}) | "
            f"SL: ₹{sl_prem:,.1f}{sl_tag} | T1: ₹{t1_prem:,.1f} (+{t1_pct:.0f}%)."
        )
        return hl, sm

    if day_prox_sig in signals and stage == "PRIMED":
        tag_k = "day_high_proximity" if spec.is_bullish else "day_low_proximity"
        lvl_k = "day_high" if spec.is_bullish else "day_low"
        watch_dir = "BREAKOUT" if spec.is_bullish else "BREAKDOWN"
        s_lbl = "DAY HIGH" if spec.is_bullish else "DAY LOW"
        info = signal_tags.get(tag_k, {})
        lvl = float(info.get(lvl_k, 0) or 0.0)
        d_abs = abs(float(opt_delta or 0.45))
        diff = max(0.0, (lvl - spot) if spec.is_bullish else (spot - lvl))
        est = round(max(opt_ltp, opt_ltp + d_abs * diff), 1) if lvl > 0 else opt_ltp
        rel_word = "below" if spec.is_bullish else "above"
        hl = f"⚡ [PRIMED PROXIMITY] {s_lbl} {watch_dir} WATCH: {clean_sym} {strike_s} {opt_type}"
        sm = (
            f"Pre-{watch_dir.title()} Proximity Watch: Spot (₹{spot:,.1f}) approaching Session {'High' if spec.is_bullish else 'Low'} (₹{lvl:,.1f}, "
            f"{info.get('proximity_pct', 0.2):.2f}% {rel_word}). Stage contract now in broker watchlist. "
            f"Entry Trigger: Spot ₹{lvl:,.1f} (Opt CMP ₹{opt_ltp:,.1f} -> Est. Trigger Prem ~₹{est:,.1f}) | "
            f"SL: ₹{sl_prem:,.1f}{sl_tag} | T1: ₹{t1_prem:,.1f} (+{t1_pct:.0f}%)."
        )
        return hl, sm

    # 2. Institutional Thrust / Breakdown
    thrust_sig = (
        "INSTITUTIONAL_EXPANSION_THRUST" if spec.is_bullish else "INSTITUTIONAL_EXPANSION_BREAKDOWN"
    )
    if thrust_sig in signals:
        iet = signal_tags.get(thrust_sig.lower(), {})
        if spec.is_bullish:
            hl = f"🚀 INSTITUTIONAL EXPANSION THRUST: {clean_sym} {strike_s} CE"
            sm = (
                f"Institutional breakout thrust: Spot (₹{spot:,.1f}) breaking Session High (₹{iet.get('day_high', 0):,.1f}) "
                f"with {iet.get('range_atr_ratio', 1.3):.1f}x ATR expansion & {iet.get('vol_ratio', 1.6):.1f}x volume surge. "
                f"Clean absorption ({iet.get('upper_wick_pct', 0):.0f}% upper wick) with CE momentum ({volume:,} contracts, {vol_oi:.1f}x Vol/OI, +{pchange:.1f}%). "
                f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_prem:,.1f} | T1: ₹{t1_prem:,.1f} (+{t1_pct:.0f}%)."
            )
        else:
            hl = f"📉 INSTITUTIONAL EXPANSION BREAKDOWN: {clean_sym} {strike_s} PE"
            sm = (
                f"Institutional flush breakdown: Spot (₹{spot:,.1f}) breaking Session Low (₹{iet.get('day_low', 0):,.1f}) "
                f"with {iet.get('range_atr_ratio', 1.3):.1f}x ATR expansion & {iet.get('vol_ratio', 1.6):.1f}x volume surge. "
                f"Clean liquidation ({iet.get('lower_wick_pct', 0):.0f}% lower wick) with PE momentum ({volume:,} contracts, {vol_oi:.1f}x Vol/OI, +{pchange:.1f}%). "
                f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_prem:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_prem:,.1f} (+{t1_pct:.0f}%)."
            )
        return hl, sm

    # 3. PDL / PDH Rejection
    pd_sig = "PDL_DEMAND_REJECTION" if spec.is_bullish else "PDH_SUPPLY_REJECTION"
    if pd_sig in signals:
        d_tag = signal_tags.get(pd_sig.lower(), {})
        lvl_type = d_tag.get("level_type", "PDL" if spec.is_bullish else "PDH")
        ref_lvl = (
            d_tag.get("prev_day_low") or d_tag.get("prev_week_low", 0.0)
            if spec.is_bullish
            else d_tag.get("prev_day_high") or d_tag.get("prev_week_high", 0.0)
        )
        move_p = d_tag.get("bounce_pct", 0.0) if spec.is_bullish else d_tag.get("retreat_pct", 0.0)
        hl = f"{vel_badge}{icon} SMC {lvl_type} {'DEMAND' if spec.is_bullish else 'SUPPLY'} REJECTION: {clean_sym} {strike_s} {opt_type}"
        sm = (
            f"Spot swept {lvl_type} (₹{ref_lvl:,.1f}) and {'bounced' if spec.is_bullish else 'rejected'} with a {move_p:.2f}% wick — "
            f"institutional {'demand' if spec.is_bullish else 'supply'} OB confirmed. {opt_word} volume surging ({volume:,} contracts, {vol_oi:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_prem:,.1f} | T1: ₹{t1_prem:,.1f} (+{t1_pct:.0f}%)."
        )
        return hl, sm

    # 4. Remaining named archetypes mapped cleanly
    tail = f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_prem:,.1f}{sl_tag} | T1: ₹{t1_prem:,.1f} (+{t1_pct:.0f}%)."
    if spec.is_bullish:
        return _bullish_headline_cases(
            clean_sym,
            strike_s,
            opt_type,
            vel_badge,
            icon,
            spot,
            eff_vwap,
            opt_ltp,
            sl_prem,
            t1_prem,
            t1_pct,
            volume,
            vol_oi,
            pchange,
            signals,
            signal_tags,
            tail,
        )
    return _bearish_headline_cases(
        clean_sym,
        strike_s,
        opt_type,
        vel_badge,
        icon,
        spot,
        eff_vwap,
        opt_ltp,
        sl_prem,
        t1_prem,
        t1_pct,
        sl_pct,
        volume,
        vol_oi,
        pchange,
        signals,
        signal_tags,
        tail,
    )


def _bullish_headline_cases(
    clean_sym: str,
    strike_s: str,
    opt_type: str,
    vel_badge: str,
    icon: str,
    spot: float,
    effective_vwap: float,
    opt_ltp: float,
    sl_premium: float,
    t1_premium: float,
    t1_pct: float,
    volume: int,
    vol_oi_ratio: float,
    pchange: float,
    signals: list[str],
    signal_tags: dict[str, Any],
    tail: str,
) -> tuple[str, str]:
    primary = signals[0]
    if "VWAP_RECLAIM" in signals:
        vr = signal_tags.get("vwap_reclaim", {})
        return f"{icon} VWAP RECLAIM CALL SETUP: {clean_sym} {strike_s} CE", (
            f"Spot reclaimed VWAP (₹{effective_vwap:,.1f}) — support flip. Spot {vr.get('vwap_reclaim_pct', 0):.2f}% above VWAP. "
            f"Call volume: {volume:,} ({vol_oi_ratio:.1f}x). {tail}"
        )
    if "VWAP_BREAKOUT" in signals:
        vbo = signal_tags.get("vwap_breakout", {})
        return f"{vel_badge}🚀 VWAP BREAKOUT CALL SETUP: {clean_sym} {strike_s} CE", (
            f"Spot sliced above VWAP (₹{effective_vwap:,.1f}) +{vbo.get('vwap_bo_pct', 0):.2f}% with Call surge ({volume:,}, {vol_oi_ratio:.1f}x Vol/OI). {tail}"
        )
    if "INTRADAY_CAPITULATION_REVERSAL" in signals:
        icr = signal_tags.get("capitulation_reversal", {})
        return f"{vel_badge}⚡ INTRADAY CAPITULATION REVERSAL: {clean_sym} {strike_s} CE", (
            f"V-Bottom reversal: Spot +{icr.get('bounce_pct', 0.25):.2f}% off day low ₹{icr.get('day_low', 0):,.1f} (-{icr.get('oversold_pct', 0.5):.2f}% VWAP). {tail}"
        )
    if "FAILED_DAY_LOW_BREAKDOWN" in signals:
        fdl = signal_tags.get("failed_day_low_breakdown", {})
        return f"⚡ FAILED DAY LOW BREAKDOWN (BEAR TRAP): {clean_sym} {strike_s} CE", (
            f"Bear Trap below Day Low (₹{fdl.get('day_low', 0):,.1f}, sweep {fdl.get('sweep_pct', 0):.2f}%, wick {fdl.get('lower_wick_pct', 0):.0f}%). {tail}"
        )
    if "CAMARILLA_H5_EXPANSION" in signals:
        h5_i = signal_tags.get("camarilla_h5_expansion", {})
        return (
            f"🚀 CAMARILLA H5 RUNWAY EXPANSION: {clean_sym} {strike_s} CE",
            f"Spot surged past H5 (₹{h5_i.get('cam_h5', 0):,.1f}). {tail}",
        )
    if "CAMARILLA_H4_BREAKOUT" in signals:
        h4_i = signal_tags.get("camarilla_h4_breakout", {})
        return (
            f"🚀 CAMARILLA H4 BREAKOUT: {clean_sym} {strike_s} CE",
            f"Spot crossed H4 (₹{h4_i.get('cam_h4', 0):,.1f}). {tail}",
        )
    if "CPR_DEMAND_BOUNCE" in signals:
        cpr_i = signal_tags.get("cpr_demand_bounce", {})
        return (
            f"🟢 CPR DEMAND BOUNCE: {clean_sym} {strike_s} CE",
            f"Spot held CPR Top (₹{cpr_i.get('cpr_top', 0):,.1f}). {tail}",
        )
    if "DAY_LOW_DEMAND_BOUNCE" in signals:
        dld = signal_tags.get("day_low_demand_bounce", {})
        return (
            f"🟢 DAY LOW DEMAND BOUNCE: {clean_sym} {strike_s} CE",
            f"Spot bounced +{dld.get('dl_bounce_pct', 0):.2f}% off Day Low (₹{dld.get('day_low', 0):,.1f}). {tail}",
        )
    if "DEMAND_ZONE_SWEEP" in signals:
        sw = signal_tags.get("demand_zone_sweep", {})
        return (
            f"{icon} INTRADAY DEMAND SWEEP: {clean_sym} {strike_s} CE",
            f"Opening range sweep ({sw.get('demand_sweep_pct', 0):.2f}%, RVOL {sw.get('rvol', 0):.1f}x). {tail}",
        )
    if "BEARISH_EXHAUSTION_CE" in signals:
        return (
            f"{icon} BEARISH EXHAUSTION CALL SETUP: {clean_sym} {strike_s} CE",
            f"Demand absorption exhaustion wick confirmed. {tail}",
        )
    if "DOUBLE_BOTTOM_BREAKOUT" in signals:
        db = signal_tags.get("double_bottom", {})
        return (
            f"{icon} DOUBLE BOTTOM BREAKOUT: {clean_sym} {strike_s} CE",
            f"Equal lows (₹{db.get('trough_1', 0):,.1f} / ₹{db.get('trough_2', 0):,.1f}) neckline breakout. {tail}",
        )
    if "VCP_COILING" in signals:
        vcp = signal_tags.get("vcp_coiling", {})
        return f"🔴 VCP COILING — PRE-BREAKOUT EARLY WARNING: {clean_sym} {strike_s} CE", (
            f"⚡ Range compression ({vcp.get('total_range_pct', 0):.2f}% over 5 bars). Optimal Entry: ₹{opt_ltp:,.1f}–₹{round(opt_ltp * 1.03, 1):,.1f} | "
            f"SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    if "VALUE_BASE_ACCUMULATION" in signals:
        vba = signal_tags.get("value_base_accumulation", {})
        return (
            f"💎 PRE-INFLECTION VALUE BASE ACCUMULATION: {clean_sym} {strike_s} CE",
            f"Stable demand base at {vba.get('support_anchor', 'VWAP')} (Low ₹{vba.get('base_low', 0):,.1f}). {tail}",
        )
    if "TREND_PULLBACK_RECLAIM" in signals:
        tpb = signal_tags.get("trend_pullback", {})
        return (
            f"📈 TREND PULLBACK RECLAIM: {clean_sym} {strike_s} CE",
            f"Tested EMA-9/20 support (₹{tpb.get('ema9', 0):,.1f}) above VWAP (₹{effective_vwap:,.1f}). {tail}",
        )
    if "DAY_HIGH_BREAKOUT" in signals:
        dhb = signal_tags.get("day_high_breakout", {})
        return (
            f"🚀 DAY HIGH BREAKOUT: {clean_sym} {strike_s} CE",
            f"Breaking Session High (₹{dhb.get('day_high', 0):,.1f}, +{pchange:.1f}%). {tail}",
        )
    if "ACCUMULATION_BOTTOM" in signals:
        ab = signal_tags.get("accumulation_bottom", {})
        return (
            f"💎 ACCUMULATION BOTTOM REVERSAL: {clean_sym} {strike_s} CE",
            f"Mid-session capitulation floor near Day Low (₹{ab.get('day_low', 0):,.1f}). {tail}",
        )
    if "PUT_WRITING_FLOOR" in signals:
        pwf = signal_tags.get("put_writing_floor", {})
        return (
            f"🛡️ PUT WRITING FLOOR SUPPORT: {clean_sym} {strike_s} CE",
            f"ATM PE OI +{pwf.get('atm_pe_oi_change', 0):,} floor building. {tail}",
        )
    return (
        f"{icon} SMC BULLISH SETUP: {clean_sym} {strike_s} CE ({primary.replace('_', ' ')})",
        f"Bullish structural setup ({', '.join(signals)}). {tail}",
    )


def _bearish_headline_cases(
    clean_sym: str,
    strike_s: str,
    opt_type: str,
    vel_badge: str,
    icon: str,
    spot: float,
    effective_vwap: float,
    opt_ltp: float,
    sl_premium: float,
    t1_premium: float,
    t1_pct: float,
    sl_pct: float,
    volume: int,
    vol_oi_ratio: float,
    pchange: float,
    signals: list[str],
    signal_tags: dict[str, Any],
    tail: str,
) -> tuple[str, str]:
    primary = signals[0]
    if "INTRADAY_CAPITULATION_TOP" in signals:
        ict = signal_tags.get("capitulation_top", {})
        return f"{vel_badge}⚡ INTRADAY CAPITULATION TOP: {clean_sym} {strike_s} PE", (
            f"Climax exhaustion & V-top reversal: Day High reached +{ict.get('overbought_pct', 0):.2f}% above session VWAP (₹{effective_vwap:,.1f}), "
            f"now rejecting at ₹{spot:,.1f} (-{ict.get('retreat_pct', 0):.2f}% from peak) with 5m CHoCH structure breakdown. {tail}"
        )
    if "FAILED_DAY_HIGH_BREAKOUT" in signals:
        fdh = signal_tags.get("failed_day_high_breakout", {})
        return f"⚡ FAILED DAY HIGH BREAKOUT (BULL TRAP): {clean_sym} {strike_s} PE", (
            f"Bull Trap above Day High (₹{fdh.get('day_high', 0):,.1f}, pierce {fdh.get('pierce_pct', 0):.2f}%, wick {fdh.get('upper_wick_pct', 0):.0f}%). {tail}"
        )
    if "CAMARILLA_L5_EXPANSION" in signals:
        l5_i = signal_tags.get("camarilla_l5_expansion", {})
        return (
            f"🔻 CAMARILLA L5 WATERFALL EXPANSION: {clean_sym} {strike_s} PE",
            f"Spot penetrated L5 floor (₹{l5_i.get('cam_l5', 0):,.1f}). {tail}",
        )
    if "CAMARILLA_L4_BREAKDOWN" in signals:
        l4_i = signal_tags.get("camarilla_l4_breakdown", {})
        return (
            f"📉 CAMARILLA L4 BREAKDOWN: {clean_sym} {strike_s} PE",
            f"Spot broke L4 (₹{l4_i.get('cam_l4', 0):,.1f}). {tail}",
        )
    if "CPR_SUPPLY_REJECTION" in signals:
        cpr_i = signal_tags.get("cpr_supply_rejection", {})
        return (
            f"🔴 CPR SUPPLY REJECTION: {clean_sym} {strike_s} PE",
            f"Spot rejected CPR Bottom (₹{cpr_i.get('cpr_bottom', 0):,.1f}). {tail}",
        )
    if "DAY_HIGH_SUPPLY_REJECTION" in signals:
        dhsr = signal_tags.get("day_high_supply_rejection", {})
        return (
            f"{vel_badge}{icon} DAY HIGH SUPPLY REJECTION: {clean_sym} {strike_s} PE",
            f"Spot rejected Day High (₹{dhsr.get('day_high', 0):,.1f}, -{dhsr.get('dh_retreat_pct', 0):.2f}%). {tail}",
        )
    if "VWAP_REJECTION" in signals:
        vf = signal_tags.get("vwap_rejection", {})
        return (
            f"{icon} VWAP REJECTION PUT SETUP: {clean_sym} {strike_s} PE",
            f"Spot failed VWAP (₹{effective_vwap:,.1f}) retest ({vf.get('vwap_fail_pct', 0):.2f}% below). {tail}",
        )
    if "VWAP_BREAKDOWN" in signals:
        vbd = signal_tags.get("vwap_breakdown", {})
        return (
            f"{vel_badge}📉 VWAP BREAKDOWN PUT SETUP: {clean_sym} {strike_s} PE",
            f"Spot sliced below VWAP (₹{effective_vwap:,.1f}) -{vbd.get('vwap_bd_pct', 0):.2f}%. {tail}",
        )
    if "SUPPLY_ZONE_SWEEP" in signals:
        sw = signal_tags.get("supply_zone_sweep", {})
        return (
            f"{icon} INTRADAY SUPPLY SWEEP: {clean_sym} {strike_s} PE",
            f"Opening range sweep ({sw.get('supply_sweep_pct', 0):.2f}%, RVOL {sw.get('rvol', 0):.1f}x). {tail}",
        )
    if "DOUBLE_TOP_BREAKDOWN" in signals:
        dt = signal_tags.get("double_top", {})
        return (
            f"{icon} DOUBLE TOP BREAKDOWN: {clean_sym} {strike_s} PE",
            f"Equal highs (₹{dt.get('peak_1', 0):,.1f} / ₹{dt.get('peak_2', 0):,.1f}) neckline breakdown. {tail}",
        )
    if "DISTRIBUTION_TOP" in signals:
        dt_t = signal_tags.get("distribution_top", {})
        return (
            f"🔥 DISTRIBUTION TOP REVERSAL: {clean_sym} {strike_s} PE",
            f"Mid-session distribution near Day High (₹{dt_t.get('day_high', 0):,.1f}). {tail}",
        )
    if "LONG_UNWINDING_FLUSH" in signals:
        luf = signal_tags.get("long_unwinding_flush", {})
        return (
            f"⚡ LONG UNWINDING FLUSH: {clean_sym} {strike_s} PE",
            f"Broke Max Put OI Wall ₹{luf.get('max_put_oi_strike', 0):,.0f}. {tail}",
        )
    if "TREND_PULLBACK_REJECTION" in signals:
        tpb = signal_tags.get("trend_pullback", {})
        return (
            f"📉 TREND RETRACE REJECTION: {clean_sym} {strike_s} PE",
            f"Tested EMA-9/20 resistance (₹{tpb.get('ema9', 0):,.1f}) below VWAP. {tail}",
        )
    if "DAY_LOW_BREAKDOWN" in signals:
        dlb = signal_tags.get("day_low_breakdown", {})
        return (
            f"📉 DAY LOW BREAKDOWN: {clean_sym} {strike_s} PE",
            f"Breaking Session Low (₹{dlb.get('day_low', 0):,.1f}, +{pchange:.1f}%). {tail}",
        )
    if "CALL_WRITING_CEILING" in signals:
        cwc = signal_tags.get("call_writing_ceiling", {})
        return (
            f"🧱 CALL WRITING CEILING RESISTANCE: {clean_sym} {strike_s} PE",
            f"ATM CE OI +{cwc.get('atm_ce_oi_change', 0):,} supply ceiling overhead. {tail}",
        )
    return (
        f"{icon} SMC BEARISH SETUP: {clean_sym} {strike_s} PE ({primary.replace('_', ' ')})",
        f"Bearish structural setup ({', '.join(signals)}). {tail}",
    )
