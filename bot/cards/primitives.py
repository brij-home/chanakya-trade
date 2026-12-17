"""
bot/cards/primitives.py — Shared, zero-duplication card formatting & parsing primitives.

Single Source of Truth reused across `auto_alert_*`, `standard_cards`, `asymmetric_*`,
and `free_index_templates` to guarantee consistent trader-first structure, honest
derived R:R (no fabricated defaults), calibrated CPR classification, and compact layout.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")

_SIGNAL_SHORT_MAP: dict[str, str] = {
    "CAMARILLA L5 EXPANSION": "Cam L5",
    "CAMARILLA H5 EXPANSION": "Cam H5",
    "CAMARILLA L4 BREAKDOWN": "Cam L4 Break",
    "CAMARILLA H4 BREAKOUT": "Cam H4 Break",
    "FAILED DAY HIGH BREAKOUT": "Day High Trap",
    "FAILED DAY LOW BREAKDOWN": "Day Low Trap",
    "DAY HIGH BREAKOUT": "Day High Break",
    "DAY LOW BREAKDOWN": "Day Low Break",
    "TREND PULLBACK REJECTION": "Pullback Rej",
    "TREND PULLBACK RECLAIM": "Pullback Reclaim",
    "PUT WRITING FLOOR": "Put Floor",
    "CALL WRITING CEILING": "Call Ceiling",
    "INTRADAY CAPITULATION REVERSAL": "Cap Reversal",
    "INTRADAY CAPITULATION TOP": "Cap Top",
    "SHORT SQUEEZE UNWIND": "Short Squeeze",
    "LONG UNWINDING FLUSH": "Long Flush",
    "INSTITUTIONAL EXPANSION THRUST": "Inst Thrust",
    "INSTITUTIONAL EXPANSION BREAKDOWN": "Inst Flush",
    "PDL DEMAND REJECTION": "PDL Demand",
    "PDH SUPPLY REJECTION": "PDH Supply",
    "ACCUMULATION BOTTOM": "Accum Bottom",
    "DISTRIBUTION TOP": "Dist Top",
}


def parse_numeric_price(val: Any, default: float = 0.0) -> float:
    """Extract the first numeric price from a float, int, or formatted currency string."""
    if val is None or isinstance(val, bool):
        return float(default)
    if isinstance(val, (int, float)):
        return float(val)
    m = re.search(r"[\d,]+(?:\.\d+)?", str(val))
    if not m:
        return float(default)
    try:
        return float(m.group(0).replace(",", ""))
    except (ValueError, TypeError):
        return float(default)


def dedupe_option_action_and_contract(action: str, contract_display: str) -> str:
    """Strip redundant CE/PE or SPREAD verb tokens from `action` when `contract_display` already shows them."""
    act = str(action or "").strip()
    inst = str(contract_display or "").strip()
    inst_u = inst.upper()
    if not act or not inst_u:
        return act
    has_opt_suffix = any(tok in inst_u for tok in (" CE", " PE", "CE", "PE"))
    if has_opt_suffix and any(tok in act.upper() for tok in ("_CE", "_PE", " CE", " PE")):
        # Always clean BUY_CE / BUY CE / SELL_PE verb phrases without stripping the strike's own CE/PE
        act = re.sub(r"\b(BUY|SELL)[_\s]+(?:CE|PE)\b", r"\1", act, flags=re.IGNORECASE).strip()
        # If contract_display is NOT already inside `act`, strip trailing standalone CE/PE verb token
        if inst_u not in act.upper() and re.fullmatch(r".*?\s(?:CE|PE)", act, flags=re.IGNORECASE):
            act = re.sub(r"(?<!\d)[_\s]+(?:CE|PE)\b", "", act, flags=re.IGNORECASE).strip()
        act = re.sub(r"\s+", " ", act)
    if "SPREAD" in inst_u and "SPREAD" in act.upper():
        act = re.sub(
            r"\b(?:BEAR|BULL)?\s*(?:PUT|CALL)?\s*SPREAD\b", "", act, flags=re.IGNORECASE
        ).strip()
        act = "BUY" if not act else act
    return act


def dedupe_headline_option_verb(headline: str) -> str:
    """Strip redundant `BUY_CE` / `· BUY PE` verb tokens from a headline that already names the strike CE/PE."""
    hl = str(headline or "").strip()
    if not hl:
        return hl
    for opt_tok in ("CE", "PE"):
        if re.search(
            rf"\b{opt_tok}\b.*?[·\-]\s*(?:BUY|SELL)[_\s]+{opt_tok}\b", hl, flags=re.IGNORECASE
        ):
            hl = re.sub(
                rf"\s*[·\-]\s*(?:BUY|SELL)[_\s]+{opt_tok}\b", "", hl, flags=re.IGNORECASE
            ).strip()
    return hl


def compute_rr_from_levels(
    entry: Optional[float],
    sl: Optional[float],
    target: Optional[float],
) -> Optional[str]:
    """Compute honest `1:X.X` R:R from verified prices; returns None rather than fabricating defaults."""
    if not entry or not sl or not target:
        return None
    risk = abs(float(entry) - float(sl))
    reward = abs(float(target) - float(entry))
    if risk <= 0.01 or reward <= 0.01:
        return None
    return f"1:{round(reward / risk, 1)}"


def format_no_chase_and_discipline(
    alert: Any,
    actionable_plan: dict[str, Any],
    act: str,
    entry_val: Optional[float],
    *,
    currency: str = "₹",
    decimals: int = 1,
    is_option_plan: bool = False,
) -> tuple[str, str, Optional[float]]:
    """Build coherent `(no_chase_inline, wait_str, no_chase_num)` without duplicating DO NOT CHASE."""
    wait_rule = actionable_plan.get("when_to_wait") if isinstance(actionable_plan, dict) else None
    no_chase_val = getattr(alert, "no_chase_boundary", None)
    if no_chase_val is None and isinstance(actionable_plan, dict):
        no_chase_val = actionable_plan.get("no_chase_boundary")

    if is_option_plan and entry_val and entry_val > 0:
        if wait_rule and (no_chase_val is None or float(no_chase_val) > entry_val * 3.0):
            m_wait = re.search(
                r"(?:DO NOT CHASE|NO CHASE).*?₹\s*([\d,]+(?:\.\d+)?)",
                str(wait_rule),
                re.IGNORECASE,
            )
            if m_wait:
                cand = float(m_wait.group(1).replace(",", ""))
                if cand < entry_val * 3.0:
                    no_chase_val = cand
        elif not no_chase_val or float(no_chase_val) > entry_val * 3.0:
            no_chase_val = round(entry_val * 1.05, 1)

    no_chase_inline = ""
    nc_num: Optional[float] = None
    if no_chase_val and float(no_chase_val) > 0:
        comparator = templates_facade().get_no_chase_comparator(alert, actionable_plan, act)
        nc_num = float(no_chase_val)
        if entry_val and entry_val > 0:
            if comparator == "above" and nc_num <= entry_val:
                rebound_nc = None
                if wait_rule:
                    m_w2 = re.search(
                        r"(?:DO NOT CHASE|NO CHASE).*?₹\s*([\d,]+(?:\.\d+)?)",
                        str(wait_rule),
                        re.IGNORECASE,
                    )
                    if m_w2:
                        cand_w2 = float(m_w2.group(1).replace(",", ""))
                        if entry_val < cand_w2 < entry_val * 3.0:
                            rebound_nc = cand_w2
                nc_num = rebound_nc if rebound_nc is not None else round(entry_val * 1.05, 1)
            elif comparator == "below" and nc_num >= entry_val:
                nc_num = round(entry_val * 0.95, 1)
        no_chase_label = (
            "Spot No-Chase"
            if (is_option_plan and entry_val and nc_num > entry_val * 3.0)
            else "No-Chase"
        )
        fmt_nc = (
            f"{currency}{nc_num:,.{decimals}f}"
            if currency != "₹" or decimals != 4
            else f"₹{nc_num:.4f}"
        )
        no_chase_inline = f" | 🛑 <b>{no_chase_label}:</b> <i>{comparator} {fmt_nc}</i>"

    wait_str = ""
    if wait_rule:
        wt_s = str(wait_rule)
        if no_chase_inline and ("DO NOT CHASE" in wt_s.upper() or "NO CHASE" in wt_s.upper()):
            clean_wait = re.sub(
                r"^(?:DO NOT CHASE|NO CHASE).*?(?:\.(?!\d)|$)\s*",
                "",
                wt_s,
                flags=re.IGNORECASE,
            ).strip()
            if re.search(r"[a-zA-Z]", clean_wait):
                wait_str = f"\n• <b>Discipline:</b> <i>{clean_wait}</i>"
        else:
            wait_str = f"\n• <b>Discipline:</b> <i>{wt_s}</i>"

    return no_chase_inline, wait_str, nc_num


def format_compact_targets_line(
    t1: Any,
    t2: Any = None,
    t3: Any = None,
    *,
    t1_meta: str = "",
    t2_meta: str = "",
    t3_meta: str = "",
    t1_label: str = "T1",
    t2_label: str = "T2",
    t3_label: str = "T3 (Runner)",
) -> str:
    """Format T1 / T2 / T3 on one scannable line, omitting duplicates."""
    parts = [f"• <b>{t1_label}:</b> <code>{t1}</code>{t1_meta}"]
    if t2 and str(t2) != str(t1):
        parts.append(f"<b>{t2_label}:</b> <code>{t2}</code>{t2_meta}")
    if t3 and str(t3) not in (str(t1), str(t2 or "")):
        parts.append(f"<b>{t3_label}:</b> <code>{t3}</code>{t3_meta}")
    return " | ".join(parts)


def format_compact_cpr_line(
    cpr_dict: dict[str, Any],
    spot_px: float,
    symbol: str = "",
    metrics_d: Optional[dict[str, Any]] = None,
) -> str:
    """Format compact, SSOT-calibrated CPR band & spot position line."""
    if not isinstance(cpr_dict, dict) or not (
        cpr_dict.get("pivot") or cpr_dict.get("tc") or cpr_dict.get("bc")
    ):
        return ""

    c_piv = float(cpr_dict.get("pivot", 0.0) or 0.0)
    c_tc = float(cpr_dict.get("tc", 0.0) or cpr_dict.get("top_central", 0.0) or 0.0)
    c_bc = float(cpr_dict.get("bc", 0.0) or cpr_dict.get("bottom_central", 0.0) or 0.0)
    c_top = float(cpr_dict.get("top", 0.0) or max(c_tc, c_bc) or 0.0)
    c_btm = float(cpr_dict.get("bottom", 0.0) or min(c_tc, c_bc) or 0.0)
    c_width = float(cpr_dict.get("width_pct", 0.0) or cpr_dict.get("cpr_width_pct", 0.0) or 0.0)
    if c_width <= 0 and c_piv > 0 and c_top > c_btm > 0:
        c_width = round((c_top - c_btm) / c_piv * 100.0, 2)

    # Reject stale CPR diverging > 5% from spot
    if spot_px > 0 and c_piv > 0 and abs(spot_px - c_piv) / spot_px > 0.05:
        return ""

    m = metrics_d if isinstance(metrics_d, dict) else {}
    c_type = str(m.get("cpr_type") or cpr_dict.get("cpr_type") or "").upper()
    if not c_type or c_type in ("UNKNOWN", "NORMAL", "AVERAGE"):
        is_n = bool(cpr_dict.get("is_narrow"))
        is_w = bool(cpr_dict.get("is_wide"))
        if not is_n and not is_w and c_width > 0 and symbol:
            try:
                from engine.alert_identity import canonical_alert_symbol
                from engine.daily_levels import BENCHMARK_INDICES
                from engine.index_calibration import get_calibrated_cpr_thresholds

                clean_s = canonical_alert_symbol(symbol)
                n_thr, w_thr = get_calibrated_cpr_thresholds(
                    clean_s, is_index=(clean_s in BENCHMARK_INDICES)
                )
                is_n = c_width <= n_thr
                is_w = c_width >= w_thr
            except Exception as exc_cpr:
                import logging as _logging_prim

                _logging_prim.getLogger("bot.cards.primitives").debug(
                    f"[CardPrimitives] CPR threshold lookup skipped for {symbol}: {exc_cpr}"
                )
        c_type = "NARROW" if is_n else ("WIDE" if is_w else (c_type or "AVERAGE"))

    pos_tag = ""
    if spot_px > 0 and c_top > 0 and c_btm > 0:
        if spot_px > c_top:
            dist_pct = ((spot_px - c_top) / spot_px) * 100.0
            pos_tag = f"Above CPR (+{dist_pct:.2f}%)" if dist_pct >= 0.35 else "Above CPR (Support)"
        elif spot_px < c_btm:
            dist_pct = ((c_btm - spot_px) / spot_px) * 100.0
            pos_tag = (
                f"Below CPR (-{dist_pct:.2f}%)" if dist_pct >= 0.35 else "Below CPR (Resistance)"
            )
        else:
            pos_tag = "Inside CPR (Trap Zone)"

    pos_sfx = f" · <i>{pos_tag}</i>" if pos_tag else ""
    piv_tag = f" | Pivot <code>₹{c_piv:,.1f}</code>" if c_piv > 0 else ""
    if c_type == "NARROW":
        badge = f"• 🎯 <b>CPR:</b> NARROW ({c_width:.2f}%){piv_tag} [<code>₹{c_btm:,.1f}–₹{c_top:,.1f}</code>] · <i>Trend Expansion</i>{pos_sfx}"
    elif c_type == "WIDE":
        badge = f"• ⚠️ <b>CPR:</b> WIDE ({c_width:.2f}%){piv_tag} [<code>₹{c_btm:,.1f}–₹{c_top:,.1f}</code>] · <i>Chop Containment</i>{pos_sfx}"
    else:
        badge = f"• 📍 <b>CPR:</b> <code>₹{c_btm:,.1f}–₹{c_top:,.1f}</code> (Pivot ₹{c_piv:,.1f}, {c_width:.2f}%){pos_sfx}"

    adr_exh = m.get("adr_exhaustion_pct")
    if adr_exh is not None and float(adr_exh) > 0:
        badge += f" · ADR: {float(adr_exh):.0f}%"
    return badge


def normalize_signal_tags(raw_items: list[str], *, max_items: int = 5) -> list[str]:
    """Shorten verbose internal signal labels into trader-scannable tags without losing meaning."""
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        t = str(item or "").strip()
        if not t:
            continue
        mapped = _SIGNAL_SHORT_MAP.get(t.upper(), t)
        k = mapped.lower()
        if k not in seen:
            seen.add(k)
            out.append(mapped)
        if len(out) >= max_items:
            break
    return out
