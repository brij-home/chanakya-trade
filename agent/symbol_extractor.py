"""
agent/symbol_extractor.py
─────────────────────────
Indian NSE/BSE natural-language and canonical stock symbol extraction helpers.
Extracted from agent/core.py.
"""

from __future__ import annotations

import json
import re

_STOCK_NAMES: dict[str, str] = {
    "reliance": "RELIANCE",
    "hdfc": "HDFCBANK",
    "hdfc bank": "HDFCBANK",
    "infosys": "INFY",
    "infy": "INFY",
    "tcs": "TCS",
    "wipro": "WIPRO",
    "icici": "ICICIBANK",
    "icici bank": "ICICIBANK",
    "sbi": "SBIN",
    "state bank": "SBIN",
    "bharti": "BHARTIARTL",
    "airtel": "BHARTIARTL",
    "kotak": "KOTAKBANK",
    "kotak bank": "KOTAKBANK",
    "axis": "AXISBANK",
    "axis bank": "AXISBANK",
    "maruti": "MARUTI",
    "tata motors": "TATAMOTORS",
    "tatamotors": "TATAMOTORS",
    "tata steel": "TATASTEEL",
    "tatasteel": "TATASTEEL",
    "tata power": "TATAPOWER",
    "adani": "ADANIENT",
    "adani ports": "ADANIPORTS",
    "adani ent": "ADANIENT",
    "lt": "LT",
    "larsen": "LT",
    "bajaj auto": "BAJAJ-AUTO",
    "bajaj_auto": "BAJAJ-AUTO",
    "bajaj-auto": "BAJAJ-AUTO",
    "bajaj finance": "BAJFINANCE",
    "bajaj finserv": "BAJFINSV",
    "bajaj": "BAJFINANCE",
    "hul": "HINDUNILVR",
    "hindustan unilever": "HINDUNILVR",
    "itc": "ITC",
    "ongc": "ONGC",
    "coal india": "COALINDIA",
    "power grid": "POWERGRID",
    "ntpc": "NTPC",
    "sun pharma": "SUNPHARMA",
    "dr reddy": "DRREDDY",
    "divi": "DIVISLAB",
    "cipla": "CIPLA",
    "titan": "TITAN",
    "asian paints": "ASIANPAINT",
    "ultra cement": "ULTRACEMCO",
    "ultratech": "ULTRACEMCO",
    "m&m": "M&M",
    "mahindra": "M&M",
    "indusind": "INDUSINDBK",
    "bandhan": "BANDHANBNK",
    "zomato": "ZOMATO",
    "paytm": "PAYTM",
    "shakti": "SHAKTIPUMP",
    "shakti pumps": "SHAKTIPUMP",
    "muthoot": "MUTHOOTFIN",
    "muthoot finance": "MUTHOOTFIN",
    "oil india": "OIL",
    "63 moons": "63MOONS",
    "63moons": "63MOONS",
    "63 moons technologies": "63MOONS",
    "3m india": "3MINDIA",
    "3i infotech": "3IINFOLTD",
    "5paisa": "5PAISA",
    "20 microns": "20MICRONS",
    "coforge": "COFORGE",
    "hcl tech": "HCLTECH",
    "hcltech": "HCLTECH",
}

_NSE_ALL_SYMBOLS: set[str] | None = None

_NOISE_TOKENS = {
    "NIFTY",
    "BANKNIFTY",
    "VIX",
    "SYSTEM",
    "USER",
    "ASSISTANT",
    "JSON",
    "NSE",
    "BSE",
    "IST",
    "RSI",
    "MACD",
    "PE",
    "CE",
    "PUT",
    "CALL",
    "BUY",
    "SELL",
    "STT",
    "GST",
    "RBI",
    "FII",
    "DII",
    "NOT",
    "USE",
    "THE",
    "FOR",
    "AND",
    "NFO",
    "CNC",
    "MIS",
    "NRML",
    "SL",
    "AM",
    "PM",
    "EMA",
    "SMA",
    "ATR",
    "BULLISH",
    "BEARISH",
    "NEUTRAL",
    "DEBATE",
    "BULL",
    "BEAR",
    "VERDICT",
    "HOLD",
    "STRONG",
    "ANALYSIS",
    "TRADE",
    "RISK",
    "FUND",
    "MANAGER",
    "RESEARCHER",
    "FACILITATOR",
    "ROUND",
    "TARGET",
    "ENTRY",
    "EXIT",
    "STOP",
    "LOSS",
    "PROFIT",
    "MARGIN",
    "CAPITAL",
    "PORTFOLIO",
    "SCORE",
    "CONFIDENCE",
    "HIGH",
    "LOW",
    "OPEN",
    "CLOSE",
    "ABOVE",
    "BELOW",
    "MARKET",
    "INDEX",
    "SECTOR",
    "IMPORTANT",
    "DATA",
    "OPTIONS",
    "OPTION",
    "FUTURES",
    "SPREAD",
    "STRADDLE",
    "STRANGLE",
    "CONDOR",
    "BUTTERFLY",
    "PREMIUM",
    "STRIKE",
    "EXPIRY",
    "SENTIMENT",
    "TECHNICAL",
    "FUNDAMENTAL",
    "EARNINGS",
    "RESULTS",
    "GROWTH",
    "REVENUE",
    "VOLUME",
    "SUPPORT",
    "RESISTANCE",
    "TREND",
    "SIGNAL",
    "PATTERN",
    "ANALYZE",
    "ANALYZING",
    "CHECK",
    "SCAN",
    "SCANNING",
    "SHOW",
    "GET",
    "VIEW",
    "LOOK",
    "TELL",
    "WHAT",
    "WHEN",
    "WHERE",
    "WHICH",
    "WHO",
    "WHY",
    "HOW",
    "WILL",
    "WOULD",
    "COULD",
    "ABOUT",
    "THIS",
    "THAT",
    "WITH",
    "FROM",
    "HAVE",
    "GIVE",
    "TODAY",
}


def _get_nse_symbols() -> set[str]:
    """Return in-memory set of all valid NSE equity symbols."""
    global _NSE_ALL_SYMBOLS
    if _NSE_ALL_SYMBOLS is None:
        try:
            from config.paths import DATA_DIR

            p = DATA_DIR / "universes" / "nse_all_eq.json"
            if p.exists():
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                _NSE_ALL_SYMBOLS = {item["symbol"] for item in data if "symbol" in item}
            else:
                _NSE_ALL_SYMBOLS = set()
        except Exception:
            _NSE_ALL_SYMBOLS = set()
    return _NSE_ALL_SYMBOLS


def extract_symbol(text: str) -> str:
    """Extract a stock symbol from user text (explicit prefix, common name, or NSE universe)."""
    m_exp = re.search(r"(?:NSE:|BSE:)([A-Za-z0-9&_-]{1,20})", text, re.IGNORECASE)
    if m_exp:
        return m_exp.group(1).upper().replace("_", "-")

    text_lower = text.lower()
    best_name = ""
    best_sym = ""
    for name, sym in _STOCK_NAMES.items():
        if name in text_lower and len(name) > len(best_name):
            best_name = name
            best_sym = sym
    if best_sym:
        return best_sym

    nse_symbols = _get_nse_symbols()
    candidates: list[str] = []
    for m in re.finditer(r"\b([A-Za-z0-9&_-]{2,20})\b", text):
        cand_u = m.group(1).upper().replace("_", "-")
        if cand_u.isdigit() or cand_u in _NOISE_TOKENS:
            continue
        candidates.append(cand_u)

    if nse_symbols:
        for cand_u in candidates:
            if cand_u in nse_symbols:
                return cand_u

    for m in re.finditer(r"\b([A-Z0-9][A-Z0-9&_-]{1,19})\b", text):
        cand = m.group(1).replace("_", "-")
        if cand.isdigit():
            continue
        cand_clean = cand.replace("-", "")
        if cand_clean not in _NOISE_TOKENS and not cand.islower():
            return cand

    return ""
