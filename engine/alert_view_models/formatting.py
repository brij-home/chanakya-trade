"""
engine/alert_view_models/formatting.py — Contract symbol parsing, badges, Telegram escaping, and blockquote formatters.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from typing import Any, Optional

from config.constants import IST
from market.instruments import format_strike

logger = logging.getLogger("bot.alert_templates")
from engine.alert_view_models.contracts import (
    _parse_ts_to_dt,
    resolve_expiry_cycle,
)


def format_contract_display(contract: str) -> str:
    """
    Convert raw broker/exchange contract tokens into clean, human-readable display strings.

    Handles all NSE/BSE/MCX naming conventions:
      - MStock YYYYMMDD:  HAL202609294800PE    → "HAL 4800 PE"
      - NSE Monthly:      HAL26SEP4800PE       → "HAL 4800 PE"
      - NSE Weekly:       NIFTY2692524800CE    → "NIFTY 24800 CE"
      - Compact no-date:  HDFCBANK680CE        → "HDFCBANK 680 CE"
      - Fyers prefixed:   NSE:HAL26SEP4800PE   → "HAL 4800 PE"
      - Already spaced:   NIFTY 24800 CE       → "NIFTY 24800 CE" (passthrough)
      - Futures:          HAL26SEPFUT          → "HAL FUT"

    Rules:
      - Strike is ALWAYS a plain integer with NO comma (4800, not 4,800)
      - Strikes >= 10000 are kept as-is (e.g. 25000, not 25,000)
      - Option type CE/PE is space-separated from strike
      - Expiry date/code is stripped from display (shown separately via expiry badge)
    """
    if not contract:
        return contract

    # Strip exchange prefixes (NSE:, BSE:, NFO:, MCX:, CDS:, BFO:)
    c = re.sub(r"^(?:NSE|BSE|NFO|MCX|CDS|BFO):", "", contract.strip(), flags=re.IGNORECASE)

    # Already well-formatted futures with date: e.g. "NIFTY 26-OCT FUT", "HAL 26-SEP FUT"
    m_fut_spaced = re.match(r"^([A-Z0-9_]+)\s+(\d{2}-[A-Z]{3})\s+FUT$", c.upper().strip())
    if m_fut_spaced:
        return f"{m_fut_spaced.group(1)} {m_fut_spaced.group(2)} FUT"

    # Already well-formatted (has spaces): e.g. "HAL 4800 PE", "NIFTY 25000 CE", "ASHOKLEY 142.5 PE"
    m_spaced = re.match(r"^([A-Z0-9_]+)\s+(\d+(?:\.\d+)?)\s*(CE|PE|FUT)$", c.upper().strip())
    if m_spaced:
        sym, strike, opt = m_spaced.groups()
        if opt == "FUT":
            return f"{sym} FUT"
        return f"{sym} {format_strike(strike)} {opt}"

    c_upper = c.upper()

    # Futures: e.g. HAL26SEPFUT, NIFTY26OCTFUT, GOLD26OCTFUT
    m_fut = re.match(r"^([A-Z0-9_]+?)(\d{2})([A-Z]{3})FUT$", c_upper)
    if m_fut:
        sym, yy, mon = m_fut.groups()
        return f"{sym} {yy}-{mon} FUT"

    # Futures with day (weekly/near-expiry): e.g. NIFTY26OCT24FUT
    m_fut_dd = re.match(r"^([A-Z0-9_]+?)(\d{2})([A-Z]{3})(\d{2})FUT$", c_upper)
    if m_fut_dd:
        sym, yy, mon, dd = m_fut_dd.groups()
        return f"{sym} {dd}-{mon} FUT"

    # Generic futures ending in FUT without recognizable date pattern: e.g. NIFTYFUT, HAL_FUT
    m_fut_gen = re.match(r"^([A-Z0-9_]+?)_?FUT$", c_upper)
    if m_fut_gen:
        return f"{m_fut_gen.group(1)} FUT"

    # MStock / broker YYYYMMDD format: e.g. HAL202609294800PE, M&M202610272950PE
    # Must start with "20" followed by 6 digits (8-digit date YYYYMMDD)
    m_yyyymmdd = re.match(r"^([A-Z&]+)(20\d{6})(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
    if m_yyyymmdd:
        sym, _date, strike_str, opt = m_yyyymmdd.groups()
        return f"{sym} {format_strike(strike_str)} {opt}"

    # NSE Weekly compact: e.g. NIFTY2692524800CE (YY + month-code(1-9/O/N/D) + DD(2) + strike + CE/PE)
    m_weekly = re.match(r"^([A-Z&]+)\d{2}[1-9OND]\d{2}(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
    if m_weekly:
        sym, strike_str, opt = m_weekly.groups()
        return f"{sym} {format_strike(strike_str)} {opt}"

    # NSE Monthly: e.g. HAL26SEP4800PE, RELIANCE26SEP3000CE, ASHOKLEY26NOV142.5PE
    m_monthly = re.match(r"^([A-Z0-9_&]+)\d{2}[A-Z]{3}(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
    if m_monthly:
        sym, strike_str, opt = m_monthly.groups()
        return f"{sym} {format_strike(strike_str)} {opt}"

    # Compact without date: e.g. HDFCBANK680CE, MIDCPNIFTY14250CE, M&M2950PE, ASHOKLEY142.5PE
    m_compact = re.match(r"^([A-Z0-9_&]+?)(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
    if m_compact:
        sym, strike_str, opt = m_compact.groups()
        return f"{sym} {format_strike(strike_str)} {opt}"

    # Fallback: return as-is (already clean or unrecognised format)
    return c.strip()


def format_signal_badge_and_lot(
    signal_or_headline: str,
    symbol: Optional[str] = None,
    lot_size: Optional[int] = None,
    direction: Optional[str] = None,
    option_type: Optional[str] = None,
    alert_type: Optional[str] = None,
    stage: Optional[str] = None,
    scenario: Optional[str] = None,
) -> str:
    """
    Institutional Telegram signal color coder & lot-size decorator.

    1. Color codes signals with standard scenario badges:
       - 🟢 Bullish / Call (CE) / Buy / Breakout
       - 🔴 Bearish / Put (PE) / Sell / Breakdown
       - 🟡 Neutral / Delta-Neutral / Iron Condor / Coiling
       - 🎯 Milestone (Target Achieved / Scale 1)
       - 🛑 Invalidation / Stop-Loss Hit
    2. Injects instrument lot size directly beside the price:
       e.g. "CONCOR 485 PE @ ₹7.2" → "🔴 CONCOR 485 PE @ ₹7.2 (Lot: 1250)"
       e.g. "OPTIONS MOMENTUM (PUT SURGE): BANKNIFTY 52000 PE @ ₹145.0"
            → "🔴 OPTIONS MOMENTUM (PUT SURGE): BANKNIFTY 52000 PE @ ₹145.0 (Lot: 30)"
    3. Idempotent: Never duplicates emojis or lot size tags.
    """
    if not signal_or_headline:
        return ""

    s = signal_or_headline.strip()

    # 1. Infer or lookup symbol
    inferred_sym = symbol
    if not inferred_sym:
        m_sym = re.search(r"\b([A-Z0-9_&]{2,})\s+\d+(?:\.\d+)?\s*(?:CE|PE)\b", s)
        if m_sym:
            inferred_sym = m_sym.group(1)
        else:
            m_first = re.search(r"\b([A-Z0-9_&]{2,})\b", s)
            if m_first and m_first.group(1) not in (
                "BUY",
                "SELL",
                "OPTIONS",
                "MOMENTUM",
                "GAMMA",
                "BLAST",
                "BREAKOUT",
                "BREAKDOWN",
                "PUT",
                "CALL",
            ):
                inferred_sym = m_first.group(1)

    # 2. Resolve lot size (from argument or position sizer master)
    resolved_lot = lot_size
    if resolved_lot is None:
        if inferred_sym:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(inferred_sym)
                if ls and ls > 1:
                    resolved_lot = ls
            except Exception:
                resolved_lot = None

    # 3. Determine Scenario & Directional Badge
    s_upper = s.upper()
    dir_upper = (direction or "").strip().upper()
    opt_upper = (option_type or "").strip().upper()
    alert_type_upper = (alert_type or "").strip().upper()
    stage_upper = (stage or "").strip().upper()
    scen_upper = (scenario or "").strip().upper()

    is_invalidation = (
        scen_upper in ("INVALIDATED", "STOPPED_OUT", "INVALIDATION", "STOP_LOSS")
        or stage_upper in ("INVALIDATED", "STOPPED_OUT", "CANCELLED")
        or "INVALIDATED" in s_upper
        or "NO LONGER VALID" in s_upper
        or "STOPPED OUT" in s_upper
        or "STOP LOSS HIT" in s_upper
    )
    is_target = (
        scen_upper in ("TARGET_HIT", "TARGET", "TARGET_ACHIEVED", "T1", "T2", "FINAL_TARGET")
        or stage_upper
        in (
            "TARGET_ACHIEVED",
            "FINAL_TARGET",
            "T1_ACHIEVED",
            "T2_ACHIEVED",
            "TARGET_0_5",
            "SCALE_1_ACHIEVED",
        )
        or "TARGET 1" in s_upper
        or "TARGET 2" in s_upper
        or "FINAL TARGET" in s_upper
        or "TARGET ACHIEVED" in s_upper
        or "DE-RISK SCALE HIT" in s_upper
    )
    is_neutral = (
        scen_upper in ("NEUTRAL", "DELTA_NEUTRAL", "IRON_CONDOR")
        or dir_upper in ("NEUTRAL", "DELTA_NEUTRAL")
        or "IRON_CONDOR" in alert_type_upper
        or "IRON CONDOR" in s_upper
        or "DELTA-NEUTRAL" in s_upper
        or "PINNING" in s_upper
    )
    is_coiling = (
        scen_upper in ("COILING", "PRECURSOR", "SQUEEZE", "EARLY_WARNING")
        or stage_upper in ("EARLY_WARNING", "COILING")
        or "COILING" in s_upper
        or "PRECURSOR" in s_upper
        or "PRECURSOR_RADAR" in alert_type_upper
        or "SQUEEZE COILING" in s_upper
    )

    is_bear = (
        scen_upper in ("BEAR", "BEARISH", "PUT", "SHORT", "SELL")
        or opt_upper == "PE"
        or bool(re.search(r"\b\d+\s*PE\b|\bPE\b", s_upper))
        or "PUT" in s_upper
        or "PUT" in alert_type_upper
        or dir_upper in ("BEARISH", "SHORT", "SELL", "DOWN")
        or "BREAKDOWN" in s_upper
        or "BREAKDOWN" in alert_type_upper
    )

    is_bull = (
        scen_upper in ("BULL", "BULLISH", "CALL", "LONG", "BUY")
        or opt_upper == "CE"
        or bool(re.search(r"\b\d+\s*CE\b|\bCE\b", s_upper))
        or "CALL" in s_upper
        or "CALL" in alert_type_upper
        or dir_upper in ("BULLISH", "LONG", "BUY", "UP")
        or "BREAKOUT" in s_upper
        or "BREAKOUT" in alert_type_upper
    )

    if is_invalidation:
        badge = "🛑"
    elif is_target:
        badge = "🎯"
    elif is_neutral:
        badge = "🟡"
    elif is_bear:
        badge = "🔴"
    elif is_bull:
        badge = "🟢"
    elif is_coiling:
        badge = "⚡"
    elif is_neutral:
        badge = "🟡"
    else:
        badge = "🟢"

    # 4. Inject Lot Size beside Price if not already present
    if (
        resolved_lot
        and resolved_lot > 1
        and not re.search(r"\(\s*Lot:?\s*\d+\s*\)", s, flags=re.IGNORECASE)
    ):
        pattern = r"(@\s*₹?\s*[\d,]+(?:\.\d+)?)"
        if re.search(pattern, s):
            s = re.sub(pattern, rf"\1 (Lot: {resolved_lot})", s, count=1)
        elif bool(re.search(r"\b\d+(?:\.\d+)?\s*(?:CE|PE)\b", s)):
            s = re.sub(r"(\b\d+(?:\.\d+)?\s*(?:CE|PE)\b)", rf"\1 (Lot: {resolved_lot})", s, count=1)

    # 5. Prepend Badge if not already present
    has_leading_badge = bool(re.match(r"^[🟢🔴🟡⚡🎯🏆🛑⚠️🚨💎🌙🛢️💱🪙🛡️]", s))
    if not has_leading_badge:
        s = f"{badge} {s}"
    elif (is_bear and s.startswith("🟢")) or (is_bull and s.startswith("🔴")):
        s = f"{badge} " + s[1:].lstrip()

    # Clean double badge stutter e.g. "🔴 🛡️ [HEDGED SPR] 🔴" -> "🔴 🛡️ [HEDGED SPR]"
    s = re.sub(r"^(🛡️\s*\[[^\]]+\])\s*[🔴🟢🟡]", r"\1", s)
    s = re.sub(r"^([🔴🟢🟡]\s*🛡️\s*\[[^\]]+\])\s*[🔴🟢🟡]\s*", r"\1 ", s)

    return s


def parse_contract_components(
    contract: str = "",
    underlying: str = "",
    strike: Any = None,
    option_type: str = "",
    expiry_date: Optional[str | datetime | date] = None,
    expiry_type: Optional[str] = None,
    dte: Optional[int | float] = None,
    spot: float = 0.0,
) -> dict[str, Any]:
    """
    Parses any raw broker or exchange contract string and extracts cleanly separated components:
      - underlying: e.g. "MIDCPNIFTY", "HDFCBANK", "HAL"
      - strike: float e.g. 14250.0 or None
      - strike_str: str e.g. "14250" or ""
      - option_type: "CE", "PE", or "FUT"
      - strike_display: "14250 CE"
      - display_contract: "MIDCPNIFTY 14250 CE"
      - is_option: bool
      - is_futures: bool
      - expiry_badge: "Current Monthly · 29-Sep-2026 (13 DTE)"
      - expiry_date: "29-Sep-2026"
      - dte: int
      - spot: float
    """
    c = re.sub(r"^(?:NSE|BSE|NFO|MCX|CDS|BFO):", "", (contract or "").strip(), flags=re.IGNORECASE)
    c_upper = c.upper()

    und = (underlying or "").strip().upper()
    stk: Optional[float] = None
    if strike is not None:
        try:
            stk = float(str(strike).replace(",", ""))
        except (ValueError, TypeError):
            stk = None
    opt = str(option_type or "").strip().upper()
    exp_extracted: Optional[str] = None

    try:
        from market.instruments import parse_derivative_contract

        parsed = parse_derivative_contract(contract)
        if parsed:
            if not und:
                und = parsed.underlying
            if stk is None:
                stk = parsed.strike
            if not opt:
                opt = parsed.contract_type
            if not expiry_date and parsed.expiry_date:
                expiry_date = parsed.expiry_date
    except Exception as e_suppressed:
        logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")

    # 1. Spaced format: e.g. "HAL 4800 PE", "HAL 26SEP 4500 CE", "MIDCPNIFTY 14250 CE"
    m_spaced = re.match(
        r"^([A-Z]+)\s+(?:(\d{1,2}[A-Z]{3}|\d{2}[A-Z]{3})\s+)?(\d+(?:\.\d+)?)\s*(CE|PE|FUT)$",
        c_upper,
    )
    if m_spaced:
        und_found, exp_raw, stk_raw, opt_found = m_spaced.groups()
        if not und:
            und = und_found
        if stk is None:
            try:
                stk = float(stk_raw)
            except ValueError as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        if not opt:
            opt = opt_found
        if exp_raw and not expiry_date:
            exp_extracted = exp_raw

    # 2. Broker YYYYMMDD format: e.g. HAL202609294800PE, MIDCPNIFTY2026092914250CE
    if stk is None:
        m_yyyymmdd = re.match(r"^([A-Z]+)(20\d{6})(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
        if m_yyyymmdd:
            und_found, dt_str, stk_raw, opt_found = m_yyyymmdd.groups()
            if not und:
                und = und_found
            stk = float(stk_raw)
            opt = opt_found
            if not expiry_date:
                try:
                    exp_dt = datetime.strptime(dt_str, "%Y%m%d").date()
                    expiry_date = exp_dt
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )

    # 3. NSE Weekly compact: e.g. NIFTY2692524800CE
    if stk is None:
        m_weekly = re.match(r"^([A-Z]+)(\d{2}[1-9OND]\d{2})(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
        if m_weekly:
            und_found, exp_code, stk_raw, opt_found = m_weekly.groups()
            if not und:
                und = und_found
            stk = float(stk_raw)
            opt = opt_found
            if not expiry_date:
                exp_extracted = exp_code

    # 4. NSE Monthly compact: e.g. HAL26SEP4800PE, RELIANCE26SEP3000CE, ASHOKLEY26NOV142.5PE
    if stk is None:
        m_monthly = re.match(r"^([A-Z]+)(\d{2}[A-Z]{3})(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
        if m_monthly:
            und_found, exp_code, stk_raw, opt_found = m_monthly.groups()
            if not und:
                und = und_found
            stk = float(stk_raw)
            opt = opt_found
            if not expiry_date:
                exp_extracted = exp_code

    # 5. Compact no-date: e.g. HDFCBANK680CE, MIDCPNIFTY14250CE, ASHOKLEY142.5PE
    if stk is None:
        m_compact = re.match(r"^([A-Z]+?)(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
        if m_compact:
            und_found, stk_raw, opt_found = m_compact.groups()
            if not und:
                und = und_found
            stk = float(stk_raw)
            opt = opt_found

    # 6. Futures: e.g. HAL FUT, HAL26SEPFUT
    is_futures = False
    if "FUT" in c_upper or opt == "FUT":
        is_futures = True
        opt = "FUT"
        if not und:
            m_fut = re.match(r"^([A-Z]+)(?:\d{2}[A-Z]{3}|\s+)?FUT$", c_upper)
            if m_fut:
                und = m_fut.group(1)

    # Fallback for underlying
    if not und:
        und = re.sub(r"[^A-Z]", "", c_upper) if c_upper else "STOCK"

    # Formatted strike string
    stk_str = format_strike(stk) if stk is not None and stk > 0 else ""

    is_option = bool(stk_str and opt in ("CE", "PE"))

    # Display contract
    if is_futures:
        display_contract = f"{und} FUT"
    elif is_option:
        display_contract = f"{und} {stk_str} {opt}"
    elif c:
        display_contract = format_contract_display(c)
    else:
        display_contract = und

    # Expiry resolution
    exp_info = resolve_expiry_cycle(
        contract=c or display_contract,
        expiry_date=expiry_date or exp_extracted,
        expiry_type=expiry_type,
        dte=dte,
        underlying=und,
    )

    strike_display = f"{stk_str} {opt}".strip() if stk_str else opt

    return {
        "underlying": und,
        "strike": stk,
        "strike_str": stk_str,
        "option_type": opt,
        "strike_display": strike_display,
        "display_contract": display_contract,
        "is_option": is_option,
        "is_futures": is_futures,
        "expiry_badge": exp_info.get("badge", ""),
        "expiry_date": exp_info.get("expiry_date", ""),
        "dte": exp_info.get("dte"),
        "spot": spot,
    }


def build_signal_ref(
    symbol: str,
    alert_id: str = "",
    contract: str = "",
    created_at: str = "",
) -> str:
    """
    Builds an institutional, human-readable, non-clashing Telegram-clickable hashtag reference.
    Telegram hashtags cannot contain hyphens or spaces (only alphanumeric and underscores).
    Uses Date + Time (IST) for instant cognitive recognition and one-click thread searchability:
      #SIG_HAL_4500CE_11SEP_0942
      #SIG_BANKNIFTY_52000PE_11SEP_0942
      #SIG_TRENT_11SEP_0942
    """
    clean_sym = re.sub(r"[^A-Za-z0-9]", "", symbol).upper() if symbol else "TRADE"

    # 1. Resolve Contract/Strike tag if available
    contract_tag = ""
    if contract and contract != symbol:
        comps = parse_contract_components(contract=contract, underlying=symbol)
        if comps["is_option"] and comps["strike_str"] and comps["option_type"]:
            contract_tag = f"{comps['strike_str']}{comps['option_type']}"
        elif comps["is_futures"]:
            contract_tag = "FUT"
        else:
            m = re.search(r"(\d+(?:\.\d+)?)\s*(CE|PE)", contract, re.IGNORECASE)
            if m:
                strike_str = m.group(1).replace(".0", "")
                opt_str = m.group(2).upper()
                contract_tag = f"{strike_str}{opt_str}"
            else:
                clean_c = re.sub(r"[^A-Za-z0-9]", "", contract).upper()
                # Only use trailing chars if contract has digits and is not generic like "NIFTYOPTION"
                if (
                    clean_c
                    and clean_c != clean_sym
                    and any(ch.isdigit() for ch in clean_c)
                    and not clean_c.endswith("OPTION")
                ):
                    contract_tag = clean_c[-8:]

    # 2. Resolve Date & Time in IST
    dt: Optional[datetime] = None
    if created_at:
        dt = _parse_ts_to_dt(created_at)
    if not dt:
        dt = datetime.now(IST)

    day_str = dt.strftime("%d%b").upper()  # e.g. "11SEP"
    time_str = dt.strftime("%H%M")  # e.g. "0942"
    ts_tag = f"{day_str}_{time_str}"

    # 3. Assemble unique hashtag
    if contract_tag:
        return f"#SIG_{clean_sym}_{contract_tag}_{ts_tag}"

    return f"#SIG_{clean_sym}_{ts_tag}"


generate_signal_ref = build_signal_ref


def escape_tg(text: Any) -> str:
    """Safely escape text for Telegram HTML mode."""
    if text is None:
        return ""
    s = str(text)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_price(val: Any) -> str:
    """Format numeric value as currency string or pass through if string."""
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        return f"₹{val:,.2f}"
    s = str(val).strip()
    if s.startswith("₹") or s.startswith("$") or s.startswith("`") or s == "Open":
        return s
    try:
        f = float(s.replace(",", "").replace("₹", "").replace("$", ""))
        return f"₹{f:,.2f}"
    except ValueError:
        return s


def format_short_pct(pct: Any) -> str:
    """Format percentage with +/- sign."""
    if pct is None:
        return ""
    s = str(pct).strip()
    if s.endswith("%"):
        return s
    try:
        f = float(s)
        sign = "+" if f > 0 else ""
        return f"{sign}{f:.1f}%"
    except ValueError:
        return s


def normalize_env_tag(env: Optional[str], in_market: bool = True) -> str:
    """Resolve unified [REAL/LIVE], [OFF-MARKET/EOD], or [TEST] provenance tag."""
    e = (env or "LIVE").upper()
    if e in ("TEST", "SIMULATED", "DEMO"):
        return "[TEST]"
    if not in_market or e in ("EOD", "OFF-MARKET", "OFF_MARKET"):
        return "[OFF-MARKET]"
    return "[LIVE]"


def strip_provenance_and_icons(text: str) -> str:
    """Strip redundant leading emojis and provenance tags ([REAL/LIVE], [TEST], etc.) from a headline."""
    if not text:
        return ""
    s = text.strip()
    # Strip any [REAL/LIVE], [REAL / LIVE], [TEST], [OFF-MARKET], [POST-MARKET ...]
    s = re.sub(
        r"\[(?:REAL\s*/\s*LIVE|LIVE|TEST|OFF-MARKET|POST-MARKET[^\]]*)\]\s*",
        "",
        s,
        flags=re.IGNORECASE,
    )
    # Strip leading alert emojis followed by optional space
    s = re.sub(r"^[🚨🎯🚀⚡🛢️💱🟢🔴🪙🦅🌟⚠️🏆💎🔔🌙\s]+", "", s)
    return s.strip()


def wrap_expandable_blockquote(
    parts: list[str] | str,
    *,
    sep: str = "\n",
    leading_newline: bool = False,
) -> str:
    """Wrap non-empty secondary detail lines/blocks inside a native Telegram `<blockquote expandable>`."""
    if isinstance(parts, str):
        body = parts.strip()
    else:
        cleaned = [str(p).strip() for p in parts if p and str(p).strip()]
        body = sep.join(cleaned)
    if not body:
        return ""
    if leading_newline:
        return f"<blockquote expandable>\n{body}\n</blockquote>"
    return f"<blockquote expandable>{body}</blockquote>"
