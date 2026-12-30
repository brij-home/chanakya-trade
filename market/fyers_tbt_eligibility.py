"""
market/fyers_tbt_eligibility.py
───────────────────────────────
Pure eligibility, blacklist, priority-scoring, scout-balancing, freshness, and
session helpers extracted from `market/fyers_tbt_manager.py` to shrink the
largest module in the repo while keeping all public facade imports intact.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from datetime import datetime, time as dtime
from typing import Any, Optional

from config.constants import IST_ZONE
from config.discovery_policy import get_discovery_policy
from market.rule_schedule import derivative_close, mcx_close

logger = logging.getLogger("market.fyers_tbt")

TBT_LIVE_DEPTH_MAX_AGE_SECONDS = 15.0
TBT_ALLOWED_FY_TOKEN_PREFIXES: tuple[str, ...] = ("1010", "1011")
_TBT_DISALLOWED_SUFFIXES: tuple[str, ...] = ("-INDEX", "-BL", "-GS", "-SG", "-MF")
_TBT_SYMBOL_BLACKLIST: set[str] = {
    "NSE:NIFTYFPI-INDEX",
}
_tbt_dynamic_blacklist: dict[str, str] = {}
_tbt_blacklist_lock = threading.Lock()
_TBT_SEG_WHITELIST_CACHE: dict[str, bool] = {}
_TBT_SEG_WHITELIST_LOCK = threading.Lock()


def is_fresh_tbt_depth(snapshot: dict[str, Any], *, now: Optional[float] = None) -> bool:
    """Only a recent local packet receipt can qualify a depth snapshot as live."""
    if snapshot.get("status") != "LIVE":
        return False
    try:
        received_at = float(snapshot["received_at"])
        age = (time.time() if now is None else now) - received_at
    except (KeyError, TypeError, ValueError):
        return False
    return math.isfinite(age) and 0 <= age <= TBT_LIVE_DEPTH_MAX_AGE_SECONDS


def get_market_session() -> str:
    """
    Determine the current active market session in IST using canonical holiday/CAS calendar:
      - 'EQUITY_NFO'   : 09:15 - derivative_close(today) IST (non-holiday weekdays)
      - 'COMMODITY_CDS': post-derivative-close - 23:30 IST (non-holiday MCX weekdays)
      - 'OFF_MARKET'   : Nights / Weekends / Holidays
    """
    from market.calendar import is_trading_holiday

    now = datetime.now(IST_ZONE)

    if now.weekday() >= 5:
        return "OFF_MARKET"

    t = now.time()
    d = now.date()
    deriv_close_t = derivative_close(d)
    nse_holiday = bool(is_trading_holiday and is_trading_holiday(d, "NSE", ref_time=t))
    mcx_holiday = bool(is_trading_holiday and is_trading_holiday(d, "MCX", ref_time=t))

    mcx_close_t = mcx_close(d)
    if not nse_holiday and dtime(9, 15) <= t < deriv_close_t:
        return "EQUITY_NFO"
    if not mcx_holiday and dtime(9, 0) <= t <= mcx_close_t and t >= deriv_close_t:
        return "COMMODITY_CDS"
    return "OFF_MARKET"


def _tbt_symbol_priority(
    symbol: str,
    session: Optional[str] = None,
    ref_time: Optional[dtime] = None,
    primary_focus: Optional[str] = None,
) -> int:
    """
    Score symbol priority for 15-slot TBT depth allocation.
    """
    if not symbol:
        return 0
    s = symbol.upper().strip()
    is_option = s.endswith("CE") or s.endswith("PE")
    is_fut = s.endswith("FUT")
    is_mcx = s.startswith("MCX:") or any(
        c in s for c in ("CRUDE", "NATURAL", "GOLD", "SILVER", "COPPER", "ZINC", "ALUMINIUM")
    )
    is_cds = s.startswith("NSE:USDINR") or "USDINR" in s

    sess = session or get_market_session()

    if sess == "COMMODITY_CDS":
        if is_option and is_mcx:
            return 75
        if is_fut and is_mcx:
            return 70
        if is_mcx:
            return 65
        if is_cds:
            if ref_time is not None:
                return 62 if ref_time < dtime(17, 0) else 5
            now_t = datetime.now(IST_ZONE).time()
            return 62 if now_t < dtime(17, 0) else 5

    if primary_focus and not get_discovery_policy().fno_only:
        pf = (
            primary_focus.upper().replace("NSE:", "").replace("BSE:", "").replace("-EQ", "").strip()
        )
        if pf and pf not in ("NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX", "FINNIFTY"):
            if f":{pf}" in s or s.startswith(f"NSE:{pf}") or s.startswith(pf):
                if is_option:
                    return 65
                if is_fut:
                    return 50

    if is_option:
        if "NIFTY" in s and "BANK" not in s and "MID" not in s and "FIN" not in s:
            return 60
        if "BANKNIFTY" in s:
            return 55
        if "MIDCPNIFTY" in s or "MIDCAP" in s:
            return 50
        if "SENSEX" in s:
            return 45
        if "FINNIFTY" in s or "BANKEX" in s:
            return 35
        if is_mcx:
            return 32
        return 28

    if is_fut:
        if "NIFTY" in s and "BANK" not in s and "MID" not in s and "FIN" not in s:
            return 45
        if "BANKNIFTY" in s:
            return 42
        if "MIDCPNIFTY" in s:
            return 40
        if "SENSEX" in s:
            return 38
        if "FINNIFTY" in s or "BANKEX" in s:
            return 25
        if is_mcx or is_cds:
            return 32
        return 22

    if is_mcx or is_cds:
        return 30

    return 10


def _extract_tbt_index_group(symbol: str) -> Optional[str]:
    """Return index group name if *symbol* is an index option contract, else None."""
    if not symbol:
        return None
    s = symbol.upper().strip()
    if not s.endswith(("CE", "PE")):
        return None
    if "BANKNIFTY" in s:
        return "BANKNIFTY"
    if "MIDCPNIFTY" in s or "MIDCAP" in s:
        return "MIDCPNIFTY"
    if "FINNIFTY" in s:
        return "FINNIFTY"
    if "NIFTY" in s:
        return "NIFTY"
    if "SENSEX" in s:
        return "SENSEX"
    if "BANKEX" in s:
        return "BANKEX"
    return None


def _select_multi_index_balanced_scouts(
    sorted_items: list[tuple[str, float]],
    max_count: int,
    primary_focus: Optional[str] = None,
) -> list[str]:
    """
    Select up to *max_count* scout symbols from priority-sorted *(symbol, ts)* pairs
    while preventing one index underlying from starving peer index ATM options.
    """
    if max_count <= 0 or not sorted_items:
        return []
    focus_norm = (
        str(primary_focus)
        .upper()
        .replace("NSE:", "")
        .replace("BSE:", "")
        .replace("-EQ", "")
        .strip()
        if primary_focus
        else None
    )
    selected: list[str] = []
    selected_set: set[str] = set()
    group_counts: dict[str, int] = {}

    for sym, _ in sorted_items:
        if len(selected) >= max_count:
            break
        if not sym or sym in selected_set:
            continue
        grp = _extract_tbt_index_group(sym)
        if grp is not None:
            quota = 6 if (focus_norm and grp == focus_norm) else 4
            if group_counts.get(grp, 0) >= quota:
                continue
            group_counts[grp] = group_counts.get(grp, 0) + 1
        selected.append(sym)
        selected_set.add(sym)

    if len(selected) < max_count:
        for sym, _ in sorted_items:
            if len(selected) >= max_count:
                break
            if sym and sym not in selected_set:
                selected.append(sym)
                selected_set.add(sym)

    return selected


def blacklist_tbt_symbol(symbol: str, reason: str = "") -> None:
    """Record a symbol as structurally unsupported or server-rejected for Versova TBT."""
    clean = str(symbol or "").strip().upper()
    if not clean:
        return
    with _tbt_blacklist_lock:
        _tbt_dynamic_blacklist[clean] = reason or "BLACKLISTED"


def is_tbt_blacklisted(symbol: str) -> bool:
    """Return True if symbol appears in static, dynamic, WS, or delisted blacklists."""
    clean = str(symbol or "").strip().upper()
    if not clean:
        return True
    if clean in _TBT_SYMBOL_BLACKLIST:
        return True
    with _tbt_blacklist_lock:
        if clean in _tbt_dynamic_blacklist:
            return True
    try:
        from market.ws_subscription_manager import _WS_SYMBOL_BLACKLIST

        if clean in _WS_SYMBOL_BLACKLIST:
            return True
    except Exception as exc_ws_bl:
        logger.debug(f"[TBT] WS blacklist lookup skipped for {clean}: {exc_ws_bl}")
    return False


def _is_non_tbt_asset_class(symbol: str) -> bool:
    """Reject currency (CDS/NSE_CD), commodities, BSE-exclusive indices, and crypto."""
    clean = str(symbol or "").strip().upper()
    if not clean:
        return True
    if clean.startswith(("CDS:", "BSE:", "MCX:", "BFO:", "CRYPTO:")):
        return True
    if clean.endswith(("USDT", "-INDEX")):
        return True
    try:
        from config.market_universes import BSE_EQUITY_SYMBOLS, CDS_CURRENCY_SYMBOLS
        from market.instruments import (
            COMMODITY_SYMBOLS,
            CURRENCY_SYMBOLS,
            canonical_symbol,
            parse_derivative_contract,
        )

        parsed = parse_derivative_contract(clean)
        underlying = (parsed.underlying if parsed else canonical_symbol(clean)).upper().strip()
        unsupported = (
            set(CURRENCY_SYMBOLS)
            | set(CDS_CURRENCY_SYMBOLS)
            | set(COMMODITY_SYMBOLS)
            | set(BSE_EQUITY_SYMBOLS)
            | {"SX50", "SENSEX50"}
        )
        if underlying in unsupported:
            return True
    except Exception:
        if any(curr in clean for curr in ("USDINR", "EURINR", "GBPINR", "JPYINR")):
            return True
    return False


def _is_whitelisted_tbt_master_segment(symbol: str) -> bool:
    """Verify loaded exchange master classifies symbol strictly in NSE CM (1010) or NSE FO (1011)."""
    sym_key = str(symbol or "").strip().upper()
    is_test_env = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    if sym_key and not is_test_env:
        with _TBT_SEG_WHITELIST_LOCK:
            cached = _TBT_SEG_WHITELIST_CACHE.get(sym_key)
            if cached is not None:
                return cached
    if sym_key.startswith(("BSE:", "BFO:", "MCX:", "CDS:")):
        return False
    try:
        from market.symbol_master import get_symbol_info

        info = get_symbol_info(symbol)
    except Exception:
        return sym_key.startswith(("NSE:", "NFO:"))
    if not info or not isinstance(info, dict):
        return sym_key.startswith(("NSE:", "NFO:"))
    res = True
    fy_tok = str(info.get("fyToken") or "").strip()
    if (
        len(fy_tok) >= 10
        and fy_tok[:2] in ("10", "11", "12")
        and not fy_tok.startswith(TBT_ALLOWED_FY_TOKEN_PREFIXES)
    ):
        res = False
    else:
        seg = info.get("segment")
        if seg is not None:
            seg_u = str(seg).upper().strip()
            if seg_u in ("12", "13", "CD", "CDS", "CURRENCY", "NSE_CD", "COMMODITY", "MCX", "BSE"):
                res = False
        if res:
            exch = info.get("exchange")
            if exch is not None and str(exch).upper().strip() not in ("10", "NSE", "NFO"):
                res = False
    if sym_key and not is_test_env:
        with _TBT_SEG_WHITELIST_LOCK:
            if len(_TBT_SEG_WHITELIST_CACHE) >= 2048:
                _TBT_SEG_WHITELIST_CACHE.clear()
            _TBT_SEG_WHITELIST_CACHE[sym_key] = res
    return res


def _is_allowed_tbt_scout_by_policy(symbol: str) -> bool:
    """Under INDEX_GG4_DESK, admit only desk index derivatives (not -EQ constituents/stocks) into TBT discovery."""
    policy = get_discovery_policy()
    if not policy.index_gg4_desk:
        return True
    from config.constants import INDEX_GG4_DESK_ROOTS
    from market.instruments import canonical_symbol, parse_derivative_contract

    raw = str(symbol or "").strip().upper()
    if not raw or raw.endswith(("-EQ", ":EQ")):
        return False
    parsed = parse_derivative_contract(raw)
    if parsed is None or not parsed.underlying:
        return False
    return canonical_symbol(parsed.underlying).upper() in INDEX_GG4_DESK_ROOTS


def is_tbt_eligible_symbol(symbol: str) -> bool:
    """
    Strict whitelist/blacklist gate for Fyers Versova 50-Depth TBT streaming.
    Whitelisted ONLY: valid, non-blacklisted NSE (1010*) and NFO (1011*) instruments.
    """
    if not symbol or not isinstance(symbol, str):
        return False
    clean = symbol.strip().upper()
    if not clean or " " in clean or "\t" in clean or "\n" in clean:
        return False
    if not clean.startswith("NSE:"):
        return False
    if clean.endswith(_TBT_DISALLOWED_SUFFIXES):
        return False
    if is_tbt_blacklisted(clean):
        return False
    from market.ws_subscription_manager import is_valid_ws_symbol

    if not is_valid_ws_symbol(clean):
        return False
    if _is_non_tbt_asset_class(clean):
        return False
    if not _is_whitelisted_tbt_master_segment(clean):
        return False
    return True
