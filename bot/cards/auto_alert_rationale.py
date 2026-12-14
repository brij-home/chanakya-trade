"""
bot/cards/auto_alert_rationale.py — Summary deduplication and canonical option instrument resolution.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


def _aa_render_rationale(state: Any) -> Optional[str]:
    alert = state.alert
    clean_hl = state.clean_hl
    clean_summary = state.clean_summary
    inst = state.inst
    is_spread_only_exec = state.is_spread_only_exec
    now_ts_str = state.now_ts_str
    opt_type_val = state.opt_type_val
    plan_str = state.plan_str
    if plan_str and clean_summary:
        # Strip preliminary trade execution actions that duplicate plan_str and carry stale SL/targets
        clean_summary = re.sub(
            r"(?:Wait for minor pullback|Immediate market/limit entry|Stalk pivot|Accumulate in range)[^|]+(?:\||$)",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip duplicate execution directives (e.g. "Enter JSWSTEEL 1210 PE @ ₹32.15.", "Enter ₹1,212.4.")
        clean_summary = re.sub(
            r"\bEnter\s+(?:[^.!?\n|]|(?<=\d)\.(?=\d))*?@\s*(?:[^.!?\n|]|(?<=\d)\.(?=\d))+(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        clean_summary = re.sub(
            r"\bEnter\s+[\$₹]?[\d,]+(?:\.\d+)?(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip duplicate Stop Loss statements (including Spot Invalidation SL: ₹...)
        clean_summary = re.sub(
            r"\b(?:Spot\s+Invalidation\s+)?(?:Stop\s*loss|Stoploss|SL)\s*:(?:[^.!?\n|]|(?<=\d)\.(?=\d))+(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip redundant Option Plan sentence when option ticket is already rendered
        clean_summary = re.sub(
            r"(?:^|[|·]\s*|\.\s*)Option\s+Plan:\s*(?:Buy|Sell)\s+(?:[^.!?\n|]|(?<=\d)\.(?=\d))+(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip(" .·|")
        # Strip duplicate Target statements (e.g. "Target 1: ₹39.2.", "T1: ₹405.8 (+12%).")
        clean_summary = re.sub(
            r"\b(?:Target\s*\d*|T[123]|Upside\s+target)\s*:(?:[^.!?\n|]|(?<=\d)\.(?=\d))+(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip trailing/embedded R:R notes (e.g. "(R:R 2.0)", "R:R 1:2.0")
        clean_summary = re.sub(
            r"\(?\s*R:R\s*(?:1:)?[\d.]+\s*(?:\([^)]*\))?\)?\.?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip redundant Entry/SL/Target pipe segments if plan_str already formats them
        clean_summary = re.sub(
            r"(?:\|\s*)?\b(?:Entry|Stop\s*loss|Stoploss|SL|T[123]|Target\s*\d*|Risk|Reward|R:R)\s*:[^|\n]+(?:\||$)",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip any orphaned decimal/percentage tail left over from stripped SL/Target segments (e.g. "2 (-6%) · 2 (+12%)")
        clean_summary = re.sub(
            r"(?:^|[·|]\s*)\d+\s*\([+-]?\d+(?:\.\d+)?%\)(?=\s*(?:[·|.]|$))",
            "",
            clean_summary,
        ).strip(" .·|")
        # Strip high-conviction inflection / scanner catalyst boilerplate
        clean_summary = re.sub(
            r"[A-Za-z0-9_&]+\s+at\s+high-conviction\s+inflection\s*(?:\([^)]*\)|[^(.]*\))\s*\.?\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip redundant internal score and conviction mentions from Reason
        clean_summary = re.sub(
            r"\b(?:Score|Conviction):\s*\d+/100\.?\s*", "", clean_summary, flags=re.IGNORECASE
        ).strip()
        # Strip redundant sector statements from catalyst summary (e.g. Sector FMCG (LEADING).)
        clean_summary = re.sub(
            r"\bSector\s+[A-Za-z0-9_& ,]+?\s*\((?:LEADING|IMPROVING|LAGGING|WEAKENING)\)\.?\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip tailwind / internal point scores (e.g. (92/100) or (Tailwind: 92/100))
        clean_summary = re.sub(r"\((?:Tailwind:\s*)?\d+/100\)", "", clean_summary).strip()
        clean_summary = clean_summary.rstrip(" .|")

    # Strip repetitive detector prefixes and verbose boilerplates
    if clean_summary:
        clean_summary = re.sub(
            r"^(?:T-0\s+)?Explosive\s+(?:Up|Down)side\s+Mover:\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        clean_summary = re.sub(
            r"^(?:Intraday\s+)?(?:Momentum|Breakdown)\s+Spark:\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        clean_summary = re.sub(
            r"^Squeeze\s+Breakout\s+Triggered:\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        clean_summary = clean_summary.replace("Time-of-Day Relative Volume", "TOD RVOL")
        clean_summary = clean_summary.replace("Volume-Weighted Average Price", "VWAP")
        clean_summary = clean_summary.replace("Relative Volume", "RVOL")
        clean_summary = clean_summary.replace("STAGE_2_MARKUP", "Stage 2 Markup")
        clean_summary = clean_summary.replace("WEEKLY_STAGE_2", "Weekly Stage 2")
        clean_summary = clean_summary.replace("STAGE_1_ACCUMULATION", "Stage 1 Accumulation")

        # Refine major factors: split by pipe, filter duplicates/risk redundancy, format with middle dots
        parts = [p.strip() for p in clean_summary.split("|") if p.strip()]
        clean_parts = []
        seen_stems = set()
        alert_sym = getattr(alert, "symbol", "")
        for p in parts:
            if re.search(r"^(?:Risk|Max Loss|Capped Risk|Reward|R:R)\s*:", p, flags=re.IGNORECASE):
                continue
            if re.search(r"^(?:Entry|SL|T1|T2|Target)\s*:", p, flags=re.IGNORECASE):
                continue
            if re.search(r"^(?:Stop\s*loss|Stoploss)\s*:", p, flags=re.IGNORECASE):
                continue
            if re.search(r"^Enter\s+", p, flags=re.IGNORECASE):
                continue
            if re.search(r"\bSL\s+at\s+₹?[\d,.]+", p, flags=re.IGNORECASE):
                continue
            if re.search(
                r"^(?:OTE Entry|OTE|Entry Zone|No Chase|OTE No Chase|DO NOT CHASE|Rule)\b",
                p,
                flags=re.IGNORECASE,
            ):
                continue
            if re.search(r"\bNo Chase\s*[><=]\s*₹?[\d,.]+", p, flags=re.IGNORECASE):
                continue
            if re.search(
                r"^(?:Wait for minor pullback|Immediate market/limit entry|Stalk pivot|Accumulate in range)\b",
                p,
                flags=re.IGNORECASE,
            ):
                continue
            if any(k in p.lower() for k in ("tier-1 math", "sanity passed", "pre-trade sanity")):
                continue
            if re.search(r"^Timing:\s*", p, flags=re.IGNORECASE):
                continue
            if re.search(r"^Weinstein:\s*", p, flags=re.IGNORECASE):
                continue
            # Omit archetype repetition that repeats headline
            if (
                re.search(
                    r"^(?:Weinstein Stage|Stage 1→2|Stage 1->2|VCP Volatility|TTM Squeeze|Smart Money Liquidity|RRG Sector Momentum)\b",
                    p,
                    flags=re.IGNORECASE,
                )
                and "(" in p
                and ")" in p
            ):
                continue
            # If sector is displayed on metadata line, omit redundant Sector factor from Reason
            if re.search(r"^Sector:?\s*", p, flags=re.IGNORECASE):
                continue
            # Strip redundant 'Sector X LEADING Benchmark' from confluences factor list
            p = re.sub(
                r",?\s*Sector\s+[A-Za-z0-9_& ,]+?\s+LEADING\s+Benchmark\b",
                "",
                p,
                flags=re.IGNORECASE,
            ).strip(" ,")
            # Strip Confluences: prefix so Reason reads directly
            p = re.sub(r"^Confluences:\s*", "", p, flags=re.IGNORECASE).strip()
            # Strip internal score / tailwind numbers
            p = re.sub(
                r"\b(?:Score|Conviction):\s*\d+/100\.?\s*", "", p, flags=re.IGNORECASE
            ).strip()
            p = re.sub(r"\((?:Tailwind:\s*)?\d+/100\)", "", p, flags=re.IGNORECASE).strip()
            # Strip trailing/leading punctuation
            p = p.strip(" .·,|")
            if not p:
                continue
            # Normalize stem for deduplication (strip punctuation and whitespace)
            stem = re.sub(r"[\s\d.,:()]+", "", p.lower())
            if stem and stem not in seen_stems:
                seen_stems.add(stem)
                clean_parts.append(p)
        clean_summary = " · ".join(clean_parts) if clean_parts else clean_summary
        clean_summary = re.sub(r"\b\d+\s*·\s*\d+\b", "", clean_summary).strip(" ·.|")
        clean_summary = re.sub(r"\s+", " ", clean_summary).strip()

    if (
        not clean_summary
        or len(clean_summary.strip()) <= 3
        or clean_summary.strip().lower() in ("s", "test", "dummy")
        or any(k in clean_summary.lower() for k in ("tier-1 math", "sanity passed"))
    ):
        metrics = getattr(alert, "metrics", {}) or {}
        scrutiny = metrics.get("scrutiny", {}) if isinstance(metrics, dict) else {}
        logic_conf = scrutiny.get("logic_confirmation") if isinstance(scrutiny, dict) else None
        if (
            logic_conf
            and len(str(logic_conf).strip()) > 5
            and not any(k in str(logic_conf).lower() for k in ("tier-1 math", "sanity passed"))
        ):
            clean_summary = str(logic_conf).strip()
        else:
            opt_type_val = getattr(alert, "option_type", "")
            if opt_type_val:
                clean_summary = f"Institutional {opt_type_val} order flow and volatility expansion on {getattr(alert, 'symbol', '')}."
            else:
                clean_summary = f"Technical momentum surge and volume expansion on {getattr(alert, 'symbol', '')}."

    if clean_summary:
        # Strip duplicate Target prices (e.g. Target 1: $2,451.54 or Target: ₹250) if already in plan_str
        if plan_str and any(k in plan_str for k in ("T1:", "Target:", "target")):
            clean_summary = re.sub(
                r"(?:Target\s*\d*|Upside\s+target):\s*[\$₹]?[\d,]+(?:\.\d+)?\.?\s*",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            ).strip()
        # If RVOL is already in clean_hl or plan_str, strip RVOL from Reason
        if ("RVOL" in (clean_hl or "") or "RVOL" in (plan_str or "")) and "RVOL" in clean_summary:
            clean_summary = re.sub(
                r"\(?RVOL\s*[\d.]+x(?:,\s*)?",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            ).strip(" ,()")
        # If 20-EMA is already in Structure or plan_str, strip 20-EMA confirmation sentence
        if (
            "20-EMA" in (plan_str or "") or "EMA" in (plan_str or "")
        ) and "20-EMA" in clean_summary:
            clean_summary = re.sub(
                r"Structure confirmed (?:above|below) 20-EMA\s*\(?[\$₹]?[\d,.]*\)?\.?\s*",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            ).strip()
        # Strip duplicate OTE, No Chase, or Rule boilerplate if present in Reason
        clean_summary = re.sub(
            r"[·\-|]?\s*OTE:\s*₹?[\d,.\s–—-]+",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip(" .·,|")
        clean_summary = re.sub(
            r"[·\-|]?\s*(?:OTE\s+)?No\s+Chase\s*[><=]\s*₹?[\d,.]+\.?\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip(" .·,|")
        clean_summary = re.sub(
            r"[·\-|]?\s*Rule:\s*50%\s*@\s*T1\s*->\s*SL\s*to\s*BE\.?\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip(" .·,|")
        if is_spread_only_exec:
            clean_summary = re.sub(
                r"\bBuy\s+above\s+₹[\d,]+(?:\.\d+)?(?:\s*\([^)]*\))?\.?\s*",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            )
            clean_summary = re.sub(
                r"\bSL\s+₹[\d,]+(?:\.\d+)?,\s*T1\s*(?:\([^)]*\))?\s*₹[\d,]+(?:\.\d+)?(?:,\s*T2\s*(?:\([^)]*\))?\s*₹[\d,]+(?:\.\d+)?)?(?:,\s*Runner\s*₹[\d,]+(?:\.\d+)?)?\.?\s*",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            ).strip(" .·,|")
        # If Vol/OI turnover or V/OI is already reported in metrics, plan_str, or clean_hl, strip from Reason
        metrics_d_chk = getattr(alert, "metrics", {}) or {}
        has_voi = bool(
            (metrics_d_chk.get("vol_oi_ratio") if isinstance(metrics_d_chk, dict) else 0)
            or getattr(alert, "vol_oi_ratio", None)
            or "V/OI" in (clean_hl or "")
            or "V/OI" in (plan_str or "")
        )
        if has_voi and "OI" in clean_summary:
            clean_summary = re.sub(
                r"\bVol(?:ume)?/OI(?:\s+turnover)?\s+[\d.]+x\.?\s*",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            ).strip(" .·,|")
        # Clean dangling punctuation and empty parentheses like '()'
        clean_summary = re.sub(r"\(\s*\)", "", clean_summary).strip(" .·,|")
        # If clean_summary has become a pure substring of plan_str, suppress it to prevent duplication
        if clean_summary and clean_summary.lower() in (plan_str or "").lower():
            clean_summary = ""

    reason_line = f"💡 <b>Reason:</b> <i>{clean_summary}</i>" if clean_summary else ""

    is_options_alert = bool(
        getattr(alert, "option_type", None)
        or getattr(alert, "alert_type", "") in ("GAMMA_BLAST", "OPTIONS_MOMENTUM")
    )

    # Build clean headline line
    inst_contract = (
        getattr(alert, "contract_symbol", "")
        or getattr(alert, "contract", "")
        or (inst if (is_options_alert and (inst is not None)) else "")
    )
    sig_ref = getattr(alert, "signal_ref", None) or templates_facade().build_signal_ref(
        symbol=getattr(alert, "symbol", ""),
        alert_id=str(getattr(alert, "alert_id", getattr(alert, "id", ""))),
        contract=str(inst_contract),
        created_at=now_ts_str,
    )
    if hasattr(alert, "signal_ref") and not getattr(alert, "signal_ref", None):
        try:
            alert.signal_ref = sig_ref
        except Exception as e:
            logger.debug(f"[bot.alert_templates] Failed to set alert.signal_ref: {e}")
    if "clean_hl" in locals():
        state.clean_hl = locals()["clean_hl"]
    if "clean_summary" in locals():
        state.clean_summary = locals()["clean_summary"]
    if "inst" in locals():
        state.inst = locals()["inst"]
    if "inst_contract" in locals():
        state.inst_contract = locals()["inst_contract"]
    if "is_options_alert" in locals():
        state.is_options_alert = locals()["is_options_alert"]
    if "metrics" in locals():
        state.metrics = locals()["metrics"]
    if "now_ts_str" in locals():
        state.now_ts_str = locals()["now_ts_str"]
    if "plan_str" in locals():
        state.plan_str = locals()["plan_str"]
    if "reason_line" in locals():
        state.reason_line = locals()["reason_line"]
    if "sig_ref" in locals():
        state.sig_ref = locals()["sig_ref"]
    return None
