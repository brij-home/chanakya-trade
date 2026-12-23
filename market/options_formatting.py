"""
market/options_formatting.py
────────────────────────────
Pure option symbol parsing, human-readable formatting, and real-time contract
liquidity auditing extracted from `market/options.py` to shrink the module
while preserving all public facade imports.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional


def parse_option_symbol(symbol: str) -> dict[str, Any]:
    """
    Parses Indian exchange option symbols (MCX, NFO, BFO, CDS) into components.
    Delegates to institutional SSOT market.instruments.parse_derivative_contract.
    """
    from market.instruments import parse_derivative_contract

    parsed = parse_derivative_contract(symbol)
    if parsed and parsed.is_option:
        return {
            "exchange": parsed.exchange,
            "underlying": parsed.underlying,
            "expiry_tag": parsed.expiry_tag,
            "strike": parsed.strike or 0.0,
            "option_type": parsed.contract_type,
            "raw_symbol": symbol,
        }

    clean = symbol.strip()
    exchange = clean.split(":", 1)[0].upper() if ":" in clean else ""
    und = clean.split(":", 1)[1] if ":" in clean else clean
    return {
        "exchange": exchange,
        "underlying": und,
        "expiry_tag": "",
        "strike": 0.0,
        "option_type": "",
        "raw_symbol": symbol,
    }


def format_readable_option_symbol(
    symbol: str,
    strike: Optional[float] = None,
    option_type: Optional[str] = None,
    expiry: Optional[str] = None,
) -> str:
    """
    Formats raw exchange option tokens into clean, institutional, human-readable labels.
    Examples:
      'MCX:CRUDEOIL26SEP6500CE' -> 'CRUDEOIL 6500 CE (26 Sep)'
      'NIFTY24DEC24000CE'       -> 'NIFTY 24000 CE (24 Dec)'
    """
    if not symbol:
        return ""

    parsed = parse_option_symbol(symbol)
    underlying = parsed.get("underlying") or symbol.replace("MCX:", "").replace("NFO:", "").strip()
    s_val = strike if (strike is not None and strike > 0) else parsed.get("strike", 0.0)
    o_type = option_type if option_type else parsed.get("option_type", "")

    if s_val and s_val > 0:
        strike_str = f"{int(s_val)}" if s_val == int(s_val) else f"{s_val:g}"
    else:
        strike_str = ""

    exp_display = ""
    if expiry:
        try:
            d = datetime.strptime(expiry, "%Y-%m-%d")
            exp_display = d.strftime("%d %b")
        except (ValueError, TypeError):
            exp_display = str(expiry)
    elif parsed.get("expiry_tag"):
        tag = parsed["expiry_tag"]
        m_exp = re.match(r"^(\d{2})([A-Z]{3})$", tag, re.IGNORECASE)
        if m_exp:
            exp_display = f"{m_exp.group(1)} {m_exp.group(2).capitalize()}"
        else:
            exp_display = tag

    parts = [underlying]
    if strike_str:
        parts.append(strike_str)
    if o_type:
        parts.append(o_type)
    base = " ".join(parts).strip()

    if exp_display:
        return f"{base} ({exp_display})"
    return base


def audit_option_liquidity(
    contract_or_quote: Any,
    underlying: Optional[str] = None,
    lot_size: Optional[int] = None,
) -> dict[str, Any]:
    """
    Audits the real-time liquidity of an option contract based on bid-ask spread %,
    open interest (OI), day volume, and slippage feasibility.
    """
    if contract_or_quote is None:
        return {
            "is_liquid": False,
            "liquidity_status": "ILLIQUID",
            "bid_ask_spread_pct": None,
            "best_bid": 0.0,
            "best_ask": 0.0,
            "oi": 0,
            "volume": 0,
            "slippage_risk": "HIGH",
            "execution_warning": "No live market quote available for contract.",
        }

    if isinstance(contract_or_quote, dict):
        d = contract_or_quote
        ltp = float(d.get("last_price") or d.get("price") or d.get("ltp") or 0.0)
        bid = float(d.get("bid") or d.get("best_bid") or d.get("buy_price") or 0.0)
        ask = float(d.get("ask") or d.get("best_ask") or d.get("sell_price") or 0.0)
        oi = int(d.get("oi") or d.get("open_interest") or 0)
        volume = int(d.get("volume") or d.get("vol") or 0)
    else:
        obj = contract_or_quote
        ltp = float(
            getattr(obj, "last_price", None)
            or getattr(obj, "price", None)
            or getattr(obj, "ltp", 0.0)
            or 0.0
        )
        bid = float(
            getattr(obj, "bid", None)
            or getattr(obj, "best_bid", None)
            or getattr(obj, "buy_price", 0.0)
            or 0.0
        )
        ask = float(
            getattr(obj, "ask", None)
            or getattr(obj, "best_ask", None)
            or getattr(obj, "sell_price", 0.0)
            or 0.0
        )
        oi = int(getattr(obj, "oi", 0) or getattr(obj, "open_interest", 0) or 0)
        volume = int(getattr(obj, "volume", 0) or getattr(obj, "vol", 0) or 0)

    ref_price = ltp if ltp > 0 else ((bid + ask) / 2.0 if (bid > 0 and ask > 0) else 0.0)
    spread_pct: Optional[float] = (
        round(((ask - bid) / ref_price) * 100.0, 2)
        if (bid > 0 and ask > 0 and ask >= bid and ref_price > 0)
        else None
    )

    und_clean = (
        (underlying or "")
        .replace("NSE:", "")
        .replace("NFO:", "")
        .replace("BSE:", "")
        .strip()
        .upper()
    )
    is_index = und_clean in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
    min_oi_floor = 8000 if is_index else 50
    min_vol_floor = 1000 if is_index else 25

    warning: Optional[str] = None
    if spread_pct is None:
        if oi >= min_oi_floor and volume >= min_vol_floor:
            status = "OPTIMAL"
            risk = "LOW"
        else:
            status = "ILLIQUID"
            risk = "HIGH"
            warning = "Zero bid or ask quotes in order book. Avoid market orders."
    elif spread_pct <= 1.0:
        status = "OPTIMAL"
        risk = "LOW"
    elif spread_pct <= 2.5:
        status = "MODERATE"
        risk = "MEDIUM"
        warning = f"Moderate bid-ask spread ({spread_pct}%). Execute strictly with Limit Orders."
    else:
        status = "WIDE_SPREAD_CAUTION"
        risk = "HIGH"
        warning = f"Wide bid-ask spread ({spread_pct}%). Severe slippage risk upon exit."

    if oi > 0 and oi < min_oi_floor and status == "OPTIMAL":
        status = "MODERATE"
        risk = "MEDIUM"
        warning = f"Low open interest ({oi:,} contracts). Thin order depth."

    is_liquid = status in ("OPTIMAL", "MODERATE")
    midpoint_price = round((bid + ask) / 2.0, 2) if (bid > 0 and ask > 0) else ref_price
    slippage_guard_passed = bool(is_liquid and (spread_pct is None or spread_pct <= 1.8))
    recommended_order_type = (
        "LIMIT_MIDPOINT" if (spread_pct is not None and spread_pct > 0.8) else "LIMIT_OR_MARKET"
    )

    return {
        "is_liquid": is_liquid,
        "liquidity_status": status,
        "bid_ask_spread_pct": spread_pct,
        "best_bid": bid,
        "best_ask": ask,
        "midpoint_price": midpoint_price,
        "smart_limit_entry": midpoint_price,
        "slippage_guard_passed": slippage_guard_passed,
        "recommended_order_type": recommended_order_type,
        "oi": oi,
        "volume": volume,
        "slippage_risk": risk,
        "execution_warning": warning,
    }
