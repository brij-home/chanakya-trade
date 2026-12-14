"""
bot/cards/auto_alert_footer.py — CPR/GEX/Sector footer, expandable blockquote assembly & render_auto_alert orchestrator.
"""

from __future__ import annotations

import logging
import re
from types import SimpleNamespace
from typing import Any, Optional

from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


def _aa_render_footer(state: Any) -> str:
    alert = state.alert
    _pre_action_meta = state._pre_action_meta
    actionable_plan = state.actionable_plan
    c_tier = state.c_tier
    clean_hl = state.clean_hl
    clean_summary = state.clean_summary
    depth_badge = state.depth_badge
    fr_str = state.fr_str
    hedge_box = state.hedge_box
    hl_line = state.hl_line
    horizon_line = state.horizon_line
    mandate_box = state.mandate_box
    metrics = state.metrics
    now_ts_str = state.now_ts_str
    off_note = state.off_note
    plan_str = state.plan_str
    reason_line = state.reason_line
    sector_line_str = state.sector_line_str
    sig_ref = state.sig_ref
    signals_line_str = state.signals_line_str
    tg_header = state.tg_header
    vt = state.vt
    try:
        metrics_d = getattr(alert, "metrics", {}) or {}

        # Sector name + RRG quadrant
        sec_name_val = metrics_d.get("sector_name") or getattr(alert, "sector", None)
        if not sec_name_val:
            try:
                from analysis.universe import get_stock_sector

                sec_res = get_stock_sector(getattr(alert, "symbol", ""))
                if sec_res and sec_res[1]:
                    sec_name_val = sec_res[1]
            except Exception as e_suppressed:
                logger.debug(f"[bot.alert_templates] Sector lookup non-fatal: {e_suppressed}")
        rrg_q = metrics_d.get("rrg_quadrant") or metrics_d.get("rrg_phase")
        rrg_icons = {
            "LEADING": "📈 Leading",
            "WEAKENING": "📉 Weakening",
            "LAGGING": "⬇️ Lagging",
            "IMPROVING": "⬆️ Improving",
        }
        rrg_short = (
            rrg_icons.get(str(rrg_q).upper(), str(rrg_q).replace("_", " ").title())
            if rrg_q
            else None
        )

        # Key quant metrics inline
        rvol_v = metrics_d.get("rvol")
        vol_oi_v = metrics_d.get("vol_oi_ratio")
        sec_rs_v = metrics_d.get("sector_rs")
        imbal_v = metrics_d.get("imbalance_ratio")

        sec_parts: list[str] = []
        if sec_name_val and str(sec_name_val).lower() not in (
            "broad market",
            "general",
            "crypto 24x7",
            "crypto",
        ):
            sec_short = templates_facade().shorten_sector_name(
                sec_name_val, symbol=getattr(alert, "symbol", "")
            )
            if sec_short:
                sec_parts.append(f"Sec: <b>{sec_short}</b>")
        if rrg_short:
            sec_parts.append(f"RRG: {rrg_short}")
        if rvol_v is not None and float(rvol_v) > 0:
            rvol_str = f"{float(rvol_v):.1f}x"
            if rvol_str not in (clean_hl or "") and rvol_str not in (plan_str or ""):
                sec_parts.append(f"RVOL: {rvol_str}")
        if vol_oi_v is not None and float(vol_oi_v) > 0:
            voi_str = f"{float(vol_oi_v):.1f}x"
            if voi_str not in (clean_hl or "") and voi_str not in (plan_str or ""):
                sec_parts.append(f"V/OI: {voi_str}")
        if sec_rs_v is not None:
            sec_parts.append(f"RS: {float(sec_rs_v):+.2f}")
        if imbal_v is not None and float(imbal_v) > 1.2:
            sec_parts.append(f"Imb: {float(imbal_v):.1f}x")
        if sec_parts:
            sector_line_str = "• " + " | ".join(sec_parts)

        # ── Compact signals line: short comma-separated phrases ──────────────
        sigs: list[str] = []

        def _clean_sig_phrase(text: str, max_len: int = 40) -> str:
            t = str(text or "").strip()
            if len(t) <= max_len:
                return t.rstrip(",;.:- /+")
            # Preserve complete '+' confluence items instead of slicing mid-phrase (e.g. '... + Dip')
            if " + " in t:
                parts = [p.strip() for p in t.split(" + ") if p.strip()]
                if parts:
                    kept: list[str] = []
                    cur_len = 0
                    for p in parts:
                        add_len = len(p) + (3 if kept else 0)
                        if cur_len + add_len <= max_len or not kept:
                            kept.append(p)
                            cur_len += add_len
                        else:
                            break
                    t = " + ".join(kept)
                    if len(t) <= max_len:
                        return t.rstrip(",;.:- /+")
            clipped = t[:max_len]
            sp = clipped.rfind(" ")
            if sp > 15:
                clipped = clipped[:sp]
            clipped = clipped.rstrip(",;.:- /+")
            # If clipping left an awkward trailing label like ': session' or ': tag', strip back to pre-colon
            if ":" in clipped:
                post_colon = clipped.split(":")[-1].strip()
                if len(post_colon.split()) <= 1 and len(post_colon) < 10:
                    clipped = clipped.rsplit(":", 1)[0].strip()
            clipped = clipped.rstrip(",;.:- /")
            # Balance unclosed brackets/parentheses to prevent hanging artifacts like '($'
            for open_b, close_b in (("(", ")"), ("[", "]"), ("{", "}")):
                if open_b in clipped and close_b not in clipped:
                    clipped = clipped.split(open_b)[0].strip()
            return clipped

        # matched_factors (Precursor/Asymmetric radar)
        matched = metrics_d.get("matched_factors") or []
        if isinstance(matched, (list, tuple)):
            for mf in matched:
                if mf and isinstance(mf, str) and mf.strip():
                    c_mf = _clean_sig_phrase(mf, 35)
                    if c_mf and c_mf not in plan_str and c_mf not in sigs:
                        sigs.append(c_mf)

        # Structured multi-pillar structural signals (OB / Fib OTE / FVG / Sweep / VP / Anchor)
        raw_sigs = metrics_d.get("signals") or metrics_d.get("structural_location") or []
        if isinstance(raw_sigs, (list, tuple)):
            for rs in raw_sigs:
                if rs and isinstance(rs, str) and rs.strip():
                    c_rs = _clean_sig_phrase(rs.replace("_", " ").title(), 32)
                    if c_rs and c_rs not in plan_str and c_rs not in sigs:
                        sigs.append(c_rs)

        vp_tags_d = metrics_d.get("volume_profile_tags") or []
        if isinstance(vp_tags_d, (list, tuple)):
            for vt in vp_tags_d:
                if vt and isinstance(vt, str):
                    c_vt = _clean_sig_phrase(vt.replace("_", " ").title(), 28)
                    if c_vt and c_vt not in plan_str and c_vt not in sigs:
                        sigs.append(c_vt)

        fib_pct = metrics_d.get("fib_retracement_pct")
        if fib_pct is not None and not any("Fib" in s for s in sigs):
            sigs.append(f"Fib {float(fib_pct):.0f}%")

        # pattern archetype
        arch = metrics_d.get("closest_archetype")
        if arch and str(arch).strip():
            c_arch = _clean_sig_phrase(str(arch).replace("_", " ").title(), 25)
            if c_arch and c_arch not in plan_str and c_arch not in sigs:
                sigs.append(c_arch)

        # confluence (plan or metrics) - only if not already in plan_str (e.g. Structure line)
        apc = (actionable_plan or {}).get("setup_confluence") or metrics_d.get("setup_confluence")
        if apc and isinstance(apc, str) and apc.strip():
            clean_apc = apc.strip()
            if clean_apc not in plan_str and not any(clean_apc in s for s in sigs):
                c_apc = _clean_sig_phrase(clean_apc, 45)
                if c_apc and c_apc not in plan_str and c_apc not in sigs:
                    sigs.append(c_apc)

        # Institutional Flow Signals (OBV / Triple-DMI / VSA / AVWAP) — aligned with alert direction
        dir_str_u = str(getattr(alert, "direction", "") or "").upper()
        opt_t_u = str(getattr(alert, "option_type", "") or "").upper()
        c_sym_u = str(getattr(alert, "contract_symbol", "") or "").upper()
        is_bear_flow = (
            opt_t_u == "PE" or c_sym_u.endswith("PE") or dir_str_u in ("BEARISH", "SHORT", "SELL")
        )
        is_bull_flow = (not is_bear_flow) and (
            opt_t_u == "CE" or c_sym_u.endswith("CE") or dir_str_u in ("BULLISH", "LONG", "BUY")
        )

        def _flow_aligned(val_u: str) -> bool:
            if is_bear_flow and "BULLISH" in val_u:
                return False
            if is_bull_flow and "BEARISH" in val_u:
                return False
            return True

        obv_div = metrics_d.get("obv_divergence")
        if obv_div and str(obv_div).upper() not in ("NONE", "NO_DIVERGENCE", "NEUTRAL", "NULL"):
            obv_u = str(obv_div).upper()
            if _flow_aligned(obv_u):
                sigs.append(f"OBV: {str(obv_div).replace('_', ' ').title()}")

        dmi_verd = metrics_d.get("dmi_triple_verdict")
        if dmi_verd and str(dmi_verd).upper() not in ("NONE", "WEAK_OR_CHOPPY", "NEUTRAL", "NULL"):
            dmi_u = str(dmi_verd).upper()
            if _flow_aligned(dmi_u):
                dmi_label = f"Triple-DMI: {str(dmi_verd).replace('_', ' ').title()}"
                # Never allow a lone DMI indicator badge to masquerade as an isolated setup
                if not sigs:
                    cpr_t = metrics_d.get("cpr_type")
                    prefix_parts = []
                    if cpr_t:
                        prefix_parts.append(f"CPR:{str(cpr_t).title()}")
                    prefix_parts.append("Trend Momentum Only")
                    sigs.append(f"{' | '.join(prefix_parts)} ({dmi_label})")
                else:
                    sigs.append(dmi_label)

        vsa_sig = metrics_d.get("vsa_signal")
        if vsa_sig and str(vsa_sig).upper() not in (
            "NONE",
            "NEUTRAL",
            "NULL",
            "VSA_UNAVAILABLE",
            "UNAVAILABLE",
            "NA",
            "N/A",
        ):
            vsa_u = str(vsa_sig).upper()
            if _flow_aligned(vsa_u):
                sigs.append(f"VSA: {str(vsa_sig).replace('_', ' ').title()}")

        avwap_b = metrics_d.get("avwap_bias") or metrics_d.get("avwap_confluence")
        if avwap_b and str(avwap_b).upper() not in ("NONE", "NEUTRAL", "NULL"):
            avwap_u = str(avwap_b).upper()
            if _flow_aligned(avwap_u):
                sigs.append(f"AVWAP: {str(avwap_b).replace('_', ' ').title()}")

        # Minervini stage
        mstage = metrics_d.get("minervini_stage")
        if mstage is not None:
            sigs.append(f"Stg{int(mstage)}")

        # VPA signal
        vpa = metrics_d.get("vpa_signal")
        if vpa and str(vpa).strip():
            c_vpa = _clean_sig_phrase(str(vpa), 15)
            if c_vpa:
                sigs.append(f"VPA:{c_vpa}")

        # LLM scrutiny (very short excerpt)
        scrutiny_d = metrics_d.get("scrutiny") or {}
        if isinstance(scrutiny_d, dict):
            lc = scrutiny_d.get("logic_confirmation")
            if lc and str(lc).strip() and str(lc).strip() not in (clean_summary or ""):
                lc_str = str(lc).strip()
                if not any(
                    chk in lc_str.lower()
                    for chk in (
                        "sanity passed",
                        "math & level sanity",
                        "tier-1",
                        "tier-2",
                        "sanity check",
                        "rules passed",
                        "pre-trade sanity",
                    )
                ):
                    lc_str = re.sub(r"\b(?:NSE|BSE|NFO|MCX):[A-Z0-9_]+\b", "", lc_str)
                    lc_str = re.sub(
                        r"\b[A-Z0-9_]+(?:\d{2}[A-Z]{3}|\d{4}[0-9A-Z]{2})\d+(?:\.\d+)?(?:CE|PE)\b",
                        "",
                        lc_str,
                    )
                    lc_str = re.sub(r"\s+", " ", lc_str).strip()
                    c_excerpt = _clean_sig_phrase(lc_str, 135)
                    if c_excerpt and len(c_excerpt) < len(lc_str):
                        if ". " in c_excerpt and c_excerpt.rfind(". ") >= 25:
                            c_excerpt = c_excerpt[: c_excerpt.rfind(". ")].strip()
                        else:
                            words = c_excerpt.split()
                            while len(words) > 4 and words[-1].lower().strip(",;:-") in (
                                "a",
                                "an",
                                "the",
                                "on",
                                "at",
                                "to",
                                "for",
                                "with",
                                "in",
                                "of",
                                "and",
                                "or",
                                "by",
                                "tight",
                            ):
                                words.pop()
                            c_excerpt = " ".join(words).rstrip(",;:- ") + "…"
                    if c_excerpt and c_excerpt not in clean_summary and c_excerpt not in plan_str:
                        sigs.append(f"AI: {c_excerpt}")

        if sigs:
            signals_line_str = "• Signals: " + ", ".join(sigs[:6])  # max 6 for mobile
    except Exception as e_suppressed:
        logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")

    # ── Final message assembly: action first, context next, meta at bottom ─────
    # Surface APEX Confluence header badge without wiping out NEW CALL / UPDATE lifecycle state
    if getattr(alert, "is_apex_confluence", False) or c_tier == "APEX_CONFLUENCE":
        if "NEW CALL" in tg_header:
            tg_header = tg_header.replace("NEW CALL", "NEW CALL · 💎 APEX CONFLUENCE")
        elif re.search(r"\bUPDATE\s*#?\d+\b", tg_header):
            tg_header = re.sub(r"\b(UPDATE\s*#?\d+)\b", r"\1 · 💎 APEX CONFLUENCE", tg_header)
        elif "UPDATE" in tg_header:
            tg_header = tg_header.replace("UPDATE", "UPDATE · 💎 APEX CONFLUENCE")
        elif "💎 APEX CONFLUENCE" not in tg_header:
            tg_header = f"{tg_header} · 💎 APEX CONFLUENCE"

    # Surface Execution Friction & Slippage Mandate
    friction_badge = (
        getattr(alert, "execution_friction_badge", None)
        or (
            actionable_plan.get("execution_friction_badge")
            if isinstance(actionable_plan, dict)
            else None
        )
        or (metrics_d.get("execution_friction_badge") if isinstance(metrics_d, dict) else None)
    )
    slip_bps = getattr(alert, "estimated_slippage_bps", None) or (
        actionable_plan.get("estimated_slippage_bps") if isinstance(actionable_plan, dict) else None
    )
    is_real_friction = bool(
        friction_badge
        and any(
            w in str(friction_badge).upper()
            for w in (
                "WIDE SPREAD",
                "ILLIQUID",
                "THIN",
                "STRICT LIMIT",
                "HIGH SLIPPAGE",
                "FRICTION",
            )
        )
        and "✓ LIQUID" not in str(friction_badge).upper()
        and "NORMAL DEPTH" not in str(friction_badge).upper()
        and "PRIME LIQUIDITY" not in str(friction_badge).upper()
        and "TIGHT SPREAD" not in str(friction_badge).upper()
    )
    if is_real_friction and "Execution Friction:" not in (plan_str or ""):
        slip_note = (
            f" <i>(Est. Slippage: {slip_bps:.0f} bps)</i>"
            if (slip_bps and float(slip_bps) > 0)
            else ""
        )
        friction_line = f"\n• ⚠️ <b>Execution Friction:</b> <code>{friction_badge}</code>{slip_note}"
        plan_str = f"{plan_str.strip()}{friction_line}" if plan_str else friction_line.strip()

    # Surface 0DTE Theta Stagnation Bailout Warning if recommended
    if getattr(alert, "theta_scratch_recommended", False) and "0DTE Stagnation Bailout" not in (
        plan_str or ""
    ):
        scratch_reason = (
            getattr(alert, "stagnation_bailout_reason", None)
            or "0DTE Option Stagnant post-13:30 IST. Bailout recommended."
        )
        scratch_line = f"\n• 🛑 <b>0DTE Stagnation Bailout:</b> <i>{scratch_reason}</i>"
        plan_str = f"{plan_str.strip()}{scratch_line}" if plan_str else scratch_line.strip()

    # ── Central Pivot Range (CPR) & Daily Levels Anchor Line ─────────────
    cpr_line_str = ""
    try:
        cpr_dict = metrics_d.get("cpr")
        if not cpr_dict:
            try:
                from engine.daily_levels import get_daily_levels

                dl = get_daily_levels(getattr(alert, "symbol", ""))
                if dl and dl.cpr:
                    cpr_dict = dl.cpr
            except Exception:
                cpr_dict = None

        if isinstance(cpr_dict, dict) and (
            cpr_dict.get("pivot") or cpr_dict.get("tc") or cpr_dict.get("bc")
        ):
            c_piv = float(cpr_dict.get("pivot", 0.0) or 0.0)
            c_tc = float(cpr_dict.get("tc", 0.0) or cpr_dict.get("top_central", 0.0) or 0.0)
            c_bc = float(cpr_dict.get("bc", 0.0) or cpr_dict.get("bottom_central", 0.0) or 0.0)
            c_top = float(cpr_dict.get("top", 0.0) or max(c_tc, c_bc) or 0.0)
            c_btm = float(cpr_dict.get("bottom", 0.0) or min(c_tc, c_bc) or 0.0)
            c_width = float(
                cpr_dict.get("width_pct", 0.0) or cpr_dict.get("cpr_width_pct", 0.0) or 0.0
            )
            c_type = str(metrics_d.get("cpr_type") or cpr_dict.get("cpr_type") or "").upper()
            if not c_type or c_type == "UNKNOWN":
                c_type = (
                    "NARROW"
                    if cpr_dict.get("is_narrow")
                    else ("WIDE" if cpr_dict.get("is_wide") else "AVERAGE")
                )

            # Spot proximity/position vs CPR
            spot_px = float(
                getattr(alert, "underlying_spot", 0.0) or getattr(alert, "ltp", 0.0) or 0.0
            )
            # Divergence sanity guard: reject stale CPR where pivot diverges by >5% from live spot
            if spot_px > 0 and c_piv > 0 and abs(spot_px - c_piv) / spot_px > 0.05:
                badge = ""
            elif spot_px > 0 and c_top > 0 and c_btm > 0:
                if spot_px > c_top:
                    _cpr_dist_pct = ((spot_px - c_top) / spot_px) * 100.0
                    pos_tag = (
                        f"Above CPR (+{_cpr_dist_pct:.2f}%)"
                        if _cpr_dist_pct >= 0.35
                        else "Above CPR (Support)"
                    )
                elif spot_px < c_btm:
                    _cpr_dist_pct = ((c_btm - spot_px) / spot_px) * 100.0
                    pos_tag = (
                        f"Below CPR (-{_cpr_dist_pct:.2f}%)"
                        if _cpr_dist_pct >= 0.35
                        else "Below CPR (Resistance)"
                    )
                else:
                    pos_tag = "Inside CPR (Trap Zone)"
            else:
                pos_tag = ""

            _pos_sfx = f" · <i>{pos_tag}</i>" if pos_tag else ""
            if c_type == "NARROW":
                badge = f"🎯 <b>CPR:</b> NARROW ({c_width:.2f}%) | Pivot: <code>₹{c_piv:,.1f}</code> [BC: ₹{c_btm:,.1f} / TC: ₹{c_top:,.1f}] · <i>Trend Expansion</i>{_pos_sfx}"
            elif c_type == "WIDE":
                badge = f"⚠️ <b>CPR:</b> WIDE ({c_width:.2f}%) | Pivot: <code>₹{c_piv:,.1f}</code> [Btm: ₹{c_btm:,.1f} / Top: ₹{c_top:,.1f}] · <i>Chop Containment</i>{_pos_sfx}"
            else:
                badge = f"📍 <b>CPR:</b> Pivot: <code>₹{c_piv:,.1f}</code> [BC: ₹{c_btm:,.1f} / TC: ₹{c_top:,.1f}] ({c_width:.2f}%){_pos_sfx}"

            # Append ADR exhaustion if available
            adr_exh = metrics_d.get("adr_exhaustion_pct")
            if adr_exh is not None and float(adr_exh) > 0:
                badge += f" · ADR: {float(adr_exh):.0f}%"

            cpr_line_str = "• " + badge if not badge.startswith("•") else badge
    except Exception as e_cpr_tpl:
        logger.debug(f"[bot.alert_templates] CPR rendering error non-fatal: {e_cpr_tpl}")

    lines = [
        tg_header,
        "━━━━━━━━━━━━━━━━━━━━",
        hl_line,
    ]
    if getattr(alert, "is_do_not_miss", False) or getattr(alert, "do_not_miss_label", None):
        lines.insert(0, "🌟 <b>DO NOT MISS SETUP · APEX ASYMMETRY</b>")
    if plan_str:
        lines.append(plan_str.strip())

    # ── Secondary & Deep Analytics: Native Expandable Blockquote ──
    # If a defined-risk hedge spread, execution mandate, or free-roll protocol is present,
    # bundle them inside modern Telegram `<blockquote expandable>` so the default view is crisp
    # (fits in 10-12 lines on mobile) while spread legs, Greeks, CPR, and reasoning expand on tap.
    gex_line_str = ""
    try:
        metrics = getattr(alert, "metrics", {}) or {}
        gex_cw = metrics.get("gex_call_wall")
        gex_pw = metrics.get("gex_put_wall")
        gex_flip = metrics.get("zero_gamma_level")
        gex_regime = metrics.get("gamma_regime")
        if gex_cw or gex_pw or gex_flip:
            regime_tag = f" ({gex_regime.replace('_', ' ')})" if gex_regime else ""
            if gex_cw and gex_pw and round(float(gex_cw)) == round(float(gex_pw)):
                pin_str = f"₹{float(gex_cw):,.0f}"
                flip_diff = (
                    f" | Zero-Gamma ₹{float(gex_flip):,.0f}"
                    if (gex_flip and round(float(gex_flip)) != round(float(gex_cw)))
                    else ""
                )
                gex_line_str = f"• 🏛️ <b>GEX Structure:</b> Pin {pin_str}{flip_diff}{regime_tag}"
            else:
                cw_str = f"₹{float(gex_cw):,.0f}" if gex_cw else "N/A"
                pw_str = f"₹{float(gex_pw):,.0f}" if gex_pw else "N/A"
                flip_str = f"₹{float(gex_flip):,.0f}" if gex_flip else "N/A"
                gex_line_str = f"• 🏛️ <b>GEX Structure:</b> Call Wall {cw_str} | Put Wall {pw_str} | Zero-Gamma {flip_str}{regime_tag}"
    except Exception as e_gex_tpl:
        logger.debug(f"[bot.alert_templates] GEX rendering non-fatal: {e_gex_tpl}")

    secondary_parts = []
    if (_pre_action_meta is not None) and _pre_action_meta:
        secondary_parts.extend(_pre_action_meta)
    if (hedge_box is not None) and hedge_box:
        secondary_parts.append(hedge_box.strip())
    if (mandate_box is not None) and mandate_box:
        secondary_parts.append(mandate_box.strip())
    if (fr_str is not None) and fr_str:
        secondary_parts.append(fr_str.strip())
    if cpr_line_str:
        secondary_parts.append(cpr_line_str.strip())
    if gex_line_str:
        secondary_parts.append(gex_line_str.strip())
    if sector_line_str:
        secondary_parts.append(sector_line_str.strip())
    if signals_line_str:
        secondary_parts.append(signals_line_str.strip())
    if reason_line:
        secondary_parts.append(reason_line.strip())

    has_heavy_payload = bool(
        ((hedge_box is not None) and hedge_box)
        or ((mandate_box is not None) and mandate_box)
        or ((fr_str is not None) and fr_str)
    )
    if secondary_parts:
        sep = "\n\n" if has_heavy_payload else "\n"
        lines.append(
            templates_facade().wrap_expandable_blockquote(
                secondary_parts,
                sep=sep,
                leading_newline=has_heavy_payload,
            )
        )

    # horizon / style / conf always at bottom
    lines.append(horizon_line)
    lines.append(f"{depth_badge} · 🕒 {now_ts_str}{off_note} · 🏷️ <code>{sig_ref}</code>")

    return "\n".join(lines)


class _DictAlertProxy(SimpleNamespace):
    """Compatibility wrapper allowing dict alert payloads to be rendered via attribute access."""

    def __getattr__(self, _name: str) -> Any:
        return None

    def get(self, key: str, default: Any = None) -> Any:
        return self.__dict__.get(key, default)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _coerce_alert_object(alert: Any) -> Any:
    if not isinstance(alert, dict):
        return alert
    data = dict(alert)
    data.setdefault("metrics", {})
    if data["metrics"] is None:
        data["metrics"] = {}
    if data.get("ltp") is None:
        data["ltp"] = 0.0
    data.setdefault("symbol", "")
    return _DictAlertProxy(**data)


def render_auto_alert(
    alert: Any,
    in_market: Optional[bool] = None,
    skip_dedup: bool = False,
) -> str:
    """Render an AutoAlert (or dict) as a crisp, compact Telegram HTML notification."""
    from bot.cards.auto_alert_state import AutoAlertRenderState
    from bot.cards.auto_alert_routes import _aa_route_special_cards
    from bot.cards.auto_alert_header import _aa_prepare_header
    from bot.cards.auto_alert_plan_options_a import _aa_render_option_plan_a
    from bot.cards.auto_alert_plan_options_b import _aa_render_option_plan_b
    from bot.cards.auto_alert_plan_nonopt import _aa_render_non_option_plan
    from bot.cards.auto_alert_badges import _aa_render_badges_and_headline
    from bot.cards.auto_alert_rationale import _aa_render_rationale
    from bot.cards.auto_alert_greeks import _aa_render_greeks_and_metrics

    alert_obj = _coerce_alert_object(alert)
    st = AutoAlertRenderState(alert=alert_obj, in_market=in_market, skip_dedup=skip_dedup)
    for stage_fn in (_aa_route_special_cards, _aa_prepare_header):
        res = stage_fn(st)
        if res is not None:
            return res

    is_option_plan = st.is_option_plan
    is_mcx_commodity_flow = st.is_mcx_commodity_flow
    actionable_plan = st.actionable_plan
    if is_option_plan and (not is_mcx_commodity_flow) and actionable_plan:
        for opt_fn in (_aa_render_option_plan_a, _aa_render_option_plan_b):
            res = opt_fn(st)
            if res is not None:
                return res
    else:
        res = _aa_render_non_option_plan(st)
        if res is not None:
            return res

    for tail_fn in (
        _aa_render_badges_and_headline,
        _aa_render_rationale,
        _aa_render_greeks_and_metrics,
    ):
        res = tail_fn(st)
        if res is not None:
            return res

    return _aa_render_footer(st)
