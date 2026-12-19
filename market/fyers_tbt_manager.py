"""
market/fyers_tbt_manager.py
───────────────────────────
Fyers Institutional 50-Level Depth (Tick-By-Tick / TBT) Manager.

Manages high-frequency 50-level Depth of Market (DOM) streams using Fyers
TBT WebSocket (`fyers_apiv3.FyersWebsocket.tbt_ws.FyersTbtSocket`).

Features:
- Dynamic subscription to active Index Options / Target Stock Contracts
- 50-slot Order Book Imbalance (OBI-50) calculation
- Institutional Iceberg / Resting Liquidity Wall detection
- Book Density & Liquidity Quality scoring
- Pre-Trade VWAP Slippage modeling through 50 price levels
- Deep Order Book Audit Gatekeeper for setup conviction
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import date, datetime, time as dtime
from importlib import import_module
import logging
import math
import os
import re
import threading
import time
from typing import Any, Callable, Optional, Set

from engine.ring_buffer import RollingTickBuffer
from config.discovery_policy import get_discovery_policy

logger = logging.getLogger("market.fyers_tbt")

# -- SDK availability sentinel: checked ONCE at process start, never repeated.
# Prevents 80+ repeated 'fyers_apiv3 not installed' P2 incidents per session.
# RCA: INC-001 2026-10-30 -- 81 repetitions masking real P2s in OPS deck.
_FYERS_APIV3_AVAILABLE: bool | None = None
_FYERS_SDK_CHECK_LOCK = threading.Lock()
TBT_LIVE_DEPTH_MAX_AGE_SECONDS = 15.0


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


def _is_fyers_sdk_available() -> bool:
    """Check fyers_apiv3 SDK installation. Result cached after first call."""
    global _FYERS_APIV3_AVAILABLE
    with _FYERS_SDK_CHECK_LOCK:
        if _FYERS_APIV3_AVAILABLE is not None:
            return _FYERS_APIV3_AVAILABLE
        try:
            # Ensure pkg_resources -> importlib.resources shim is installed for Python 3.13+
            import market.fyers_socket_patch  # noqa: F401

            # A top-level package import does not check WebSocket dependencies.
            module = import_module("fyers_apiv3.FyersWebsocket.tbt_ws")
            if not callable(getattr(module, "FyersTbtSocket", None)):
                raise ImportError("FyersTbtSocket is unavailable")
            _FYERS_APIV3_AVAILABLE = True
        except Exception as exc:
            _FYERS_APIV3_AVAILABLE = False
            logger.warning(
                "[TbtManager] Fyers TBT transport dependencies unavailable (%s) -- "
                "TBT 50-level depth WebSocket PERMANENTLY UNAVAILABLE this session. "
                "Qualify the optional Fyers dependency profile before enabling TBT.",
                exc,
            )
    return _FYERS_APIV3_AVAILABLE


MAX_TBT_SYMBOLS = 15
MAX_SYMBOLS_PER_WORKER = (
    5  # Fyers API physical hard limit: at most 5 active symbols per WebSocket connection
)
RESERVED_ANCHOR_SLOTS = 3  # Slots 0..2: NIFTY, BANKNIFTY, MIDCPNIFTY near-month futures
MAX_DYNAMIC_SLOTS = 12  # Slots 3..14: 100% elastic demand-driven slots
MAX_CORE_GRID_SLOTS = 8  # 3 anchor futures + up to 5 focused asset contracts
MAX_TODAYS_EXPIRY_SLOTS = 4
MAX_SCOUT_SLOTS = 12  # Elastic scout capacity: utilizes all unallocated dynamic slots
MIN_SCOUT_DWELL_SECONDS = 10.0  # Anti-thrashing minimum dwell time before idle eviction


from functools import lru_cache


@lru_cache(maxsize=512)
def _resolve_index_future_memo(
    index_name: str, ref_day: Optional[tuple[int, int, int]] = None
) -> str:
    from market.contract_selection import get_listed_contracts
    from config.constants import IST

    now = datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    if ref_day is not None:
        now = now.replace(year=ref_day[0], month=ref_day[1], day=ref_day[2])
    futures = [
        c
        for c in get_listed_contracts(index_name, as_of=now)
        if c.option_type == "FUT" and c.symbol.startswith("NSE:")
    ]
    return futures[0].symbol if futures else ""


def _resolve_index_future(index_name: str, ref_date: Optional[date] = None) -> str:
    """Resolve spot index name to the active near-month tradable Index Future."""
    ref_day = (ref_date.year, ref_date.month, ref_date.day) if ref_date is not None else None
    return _resolve_index_future_memo(index_name, ref_day)


@lru_cache(maxsize=512)
def _resolve_stock_future_memo(clean: str, ref_day: Optional[tuple[int, int, int]] = None) -> str:
    return _resolve_index_future_memo(clean, ref_day)


def resolve_stock_future(symbol: str, ref_date: Optional[date] = None) -> str:
    """
    Resolve any stock symbol to its active near-month Fyers Stock Future.
    E.g. 'RELIANCE', 'NSE:RELIANCE-EQ', 'BAJFINANCE' -> 'NSE:RELIANCE26NOVFUT'
    Returns empty string if not an eligible F&O stock or resolution fails.
    """
    from config.discovery_policy import allows_context_symbol
    from market.instruments import canonical_symbol

    if not isinstance(symbol, str) or not symbol.strip():
        return ""
    clean = canonical_symbol(symbol)
    if not allows_context_symbol(f"NSE:{clean}"):
        return ""
    ref_day = (ref_date.year, ref_date.month, ref_date.day) if ref_date is not None else None
    return _resolve_stock_future_memo(clean, ref_day)


def _tbt_symbol_priority(
    symbol: str,
    session: Optional[str] = None,
    ref_time: Optional[dtime] = None,
    primary_focus: Optional[str] = None,
) -> int:
    """
    Score symbol priority for 15-slot TBT depth allocation.
    Institutional Hierarchy:
      - Commodity/Evening Session (COMMODITY_CDS: 15:30 - 23:30 IST):
          Active MCX Options (75), MCX Futures (70), Commodities (65), USDINR (62 before 17:00, 5 post 17:00)
          are dynamically elevated above closed equity/index instruments.
      - Primary Focus Dynamic Elevation:
          When a specific stock or index is in primary focus (e.g. RELIANCE, TCS), its options (65)
          and futures (50) are dynamically elevated above generic index options to guarantee depth allocation.
      - Daytime Session (EQUITY_NFO: 09:15 - 15:30 IST) & Default:
          Core 4 Index Options (60..45), Index Futures (45..38), Stock Options (28), Stock Futures (22),
          Commodities (30), Cash Equities (10). Deprecated non-weekly indices (FINNIFTY/BANKEX) demoted to lowest.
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

    # ── Evening Session (COMMODITY_CDS: 15:30 - 23:30 IST) ─────────────
    # Dynamically elevate active MCX commodities above closed daytime equities.
    if sess == "COMMODITY_CDS":
        if is_option and is_mcx:
            return 75  # Live MCX Commodity Option
        if is_fut and is_mcx:
            return 70  # Live MCX Commodity Future
        if is_mcx:
            return 65  # Live Commodity
        if is_cds:
            if ref_time is not None:
                return 62 if ref_time < dtime(17, 0) else 5
            try:
                from config.constants import IST_ZONE as IST

                now_t = datetime.now(IST).time()
            except Exception:
                now_t = datetime.now().time()
            return 62 if now_t < dtime(17, 0) else 5

    # ── Primary Focus Dynamic Elevation ────────────────────────────────
    if primary_focus and not get_discovery_policy().fno_only:
        pf = (
            primary_focus.upper().replace("NSE:", "").replace("BSE:", "").replace("-EQ", "").strip()
        )
        if pf and pf not in ("NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX", "FINNIFTY"):
            # Single-Stock F&O Focus (e.g. RELIANCE, TCS, INFY)
            if f":{pf}" in s or s.startswith(f"NSE:{pf}") or s.startswith(pf):
                if is_option:
                    return 65  # Focused Stock Option elevated above generic NIFTY (60)
                if is_fut:
                    return 50  # Focused Stock Future elevated above generic NIFTY Future (45)

    # ── Daytime Session (EQUITY_NFO: 09:15 - 15:30 IST) & Standard Hierarchy ────
    # Core 4 Index Options (NIFTY, BANKNIFTY, MIDCPNIFTY, SENSEX) & High-Conviction Stock Options
    if is_option:
        if "NIFTY" in s and "BANK" not in s and "MID" not in s and "FIN" not in s:
            return 60  # NIFTY Option
        if "BANKNIFTY" in s:
            return 55  # BANKNIFTY Option
        if "MIDCPNIFTY" in s or "MIDCAP" in s:
            return 50  # MIDCPNIFTY Option
        if "SENSEX" in s:
            return 45  # SENSEX Option
        if "FINNIFTY" in s or "BANKEX" in s:
            return 35  # Monthly index options (single exchange weekly mandate)
        if is_mcx:
            return 32  # Commodity Option
        return 28  # High-Conviction Stock Option

    # Futures
    if is_fut:
        if "NIFTY" in s and "BANK" not in s and "MID" not in s and "FIN" not in s:
            return 45  # NIFTY Future
        if "BANKNIFTY" in s:
            return 42  # BANKNIFTY Future
        if "MIDCPNIFTY" in s:
            return 40  # MIDCPNIFTY Future
        if "SENSEX" in s:
            return 38  # SENSEX Future
        if "FINNIFTY" in s or "BANKEX" in s:
            return 25  # Monthly index futures (single exchange weekly mandate)
        if is_mcx or is_cds:
            return 32  # Commodity / Currency Future
        return 22  # High-Conviction Stock Future

    # Commodities / Currencies
    if is_mcx or is_cds:
        return 30

    # Cash Equities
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
    while preventing one index underlying (e.g. 12 NIFTY options across two expiries)
    from starving BANKNIFTY / MIDCPNIFTY ATM options.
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

    # Pass 1: Enforce per-index quota so multi-index ATM options share TBT slots fairly.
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

    # Pass 2: Backfill any spare slots strictly by priority order.
    if len(selected) < max_count:
        for sym, _ in sorted_items:
            if len(selected) >= max_count:
                break
            if sym and sym not in selected_set:
                selected.append(sym)
                selected_set.add(sym)

    return selected


TBT_ALLOWED_FY_TOKEN_PREFIXES: tuple[str, ...] = ("1010", "1011")
_TBT_DISALLOWED_SUFFIXES: tuple[str, ...] = ("-INDEX", "-BL", "-GS", "-SG", "-MF")
_TBT_SYMBOL_BLACKLIST: set[str] = {
    "NSE:NIFTYFPI-INDEX",
}
_tbt_dynamic_blacklist: dict[str, str] = {}
_tbt_blacklist_lock = threading.Lock()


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
    try:
        from market.symbol_master import _DELISTED_CACHE

        bare = clean.split(":", 1)[-1]
        if clean in _DELISTED_CACHE or bare in _DELISTED_CACHE:
            return True
    except Exception as exc_delisted:
        logger.debug(f"[TBT] Delisted cache lookup skipped for {clean}: {exc_delisted}")
    return False


def _is_non_tbt_asset_class(symbol: str) -> bool:
    """Reject currency (CDS/NSE_CD), commodities, BSE-exclusive indices, and crypto regardless of exchange prefix."""
    clean = str(symbol or "").strip().upper()
    if not clean:
        return True
    if clean.startswith(("CDS:", "BSE:", "MCX:", "BFO:", "CRYPTO:")):
        return True
    if clean.endswith(("USDT", "-INDEX")):
        return True
    try:
        from config.market_universes import CDS_CURRENCY_SYMBOLS, BSE_EQUITY_SYMBOLS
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


_TBT_SEG_WHITELIST_CACHE: dict[str, bool] = {}
_TBT_SEG_WHITELIST_LOCK = threading.Lock()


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


from market.single_flight_cache import BoundedTTLCache

_tbt_resolve_ttl_cache: BoundedTTLCache[str, str] = BoundedTTLCache(
    ttl_seconds=60.0,
    max_size=1024,
    name="fyers_tbt_resolve",
)
_TBT_RESOLVE_LOCK = _tbt_resolve_ttl_cache.lock
_TBT_RESOLVE_CACHE = _tbt_resolve_ttl_cache._store


def resolve_tradable_tbt_symbol(symbol: str) -> str:
    """
    Ensure symbol has an order book before sending to Fyers TBT WebSocket.
    Spot indices (-INDEX) lack market depth and trigger INDEX_DEPTH_ERROR_MESSAGE.
    Converts spot indices to their active tradable Index Futures.

    CRITICAL ARCHITECTURAL INVARIANT:
    Fyers API v3 Versova TBT WebSocket (50-depth) strictly supports NSE (Equity CM)
    and NFO (NSE Futures & Options). BSE, MCX, and Currency Derivatives (CDS/NSE_CD
    such as USDINR/EURINR) are NOT supported on Fyers TBT and must stay rejected.
    Any blacklisted, currency, BSE, or malformed symbol is rejected.
    """
    if not symbol or not isinstance(symbol, str):
        return ""
    clean = symbol.strip()
    if not clean or " " in clean or "\t" in clean or "\n" in clean:
        return ""

    clean_up = clean.upper()
    if (
        clean_up.startswith(("CRYPTO:", "CDS:", "BSE:", "BFO:"))
        or clean_up.endswith("USDT")
        or clean_up in ("BTC", "ETH", "SOL", "BNB", "DOGE", "XRP")
        or is_tbt_blacklisted(clean_up)
    ):
        return ""

    _use_res_cache = not (
        os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CHANAKYA_TESTING") == "1"
    )
    if _use_res_cache:
        _hit_sym = _tbt_resolve_ttl_cache.get(clean_up)
        if _hit_sym is not None:
            if _hit_sym and is_tbt_blacklisted(_hit_sym):
                _tbt_resolve_ttl_cache.invalidate(clean_up)
            else:
                return _hit_sym

    from brokers.fyers import _to_fyers_symbol
    from market.ws_subscription_manager import is_valid_ws_symbol

    fyers_sym = _to_fyers_symbol(clean)
    if not fyers_sym:
        return ""

    if "-INDEX" in fyers_sym:
        clean_idx = fyers_sym.split(":")[-1].replace("-INDEX", "")
        fyers_sym = _resolve_index_future(clean_idx)

    if not fyers_sym.startswith("MCX:") and (
        is_tbt_blacklisted(fyers_sym) or _is_non_tbt_asset_class(fyers_sym)
    ):
        return ""

    # Validate structural syntax (no unnormalized hyphens, valid option format)
    if not is_valid_ws_symbol(fyers_sym):
        return ""

    if _use_res_cache:
        _tbt_resolve_ttl_cache.set(clean_up, fyers_sym)
    return fyers_sym


def _is_allowed_tbt_scout_by_policy(symbol: str) -> bool:
    """Under INDEX_GG4_DESK, admit only index benchmarks/derivatives into discovery TBT slots."""
    from config.discovery_policy import allows_context_symbol, get_discovery_policy

    if not get_discovery_policy().index_gg4_desk:
        return True
    return allows_context_symbol(symbol)


def is_tbt_eligible_symbol(symbol: str) -> bool:
    """
    Strict whitelist/blacklist gate for Fyers Versova 50-Depth TBT streaming.
    Whitelisted ONLY: valid, non-blacklisted NSE (Equity CM, fyToken 1010*) and
    NFO (NSE Equity/Index Futures & Options, fyToken 1011*) instruments.
    Explicitly rejects Currency Derivatives (NSE:USDINR*, CDS, NSE_CD fyToken 1012*),
    spot indices (-INDEX), commodities (MCX), BSE contracts, debt series, delisted,
    and blacklisted/server-rejected symbols.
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


def get_market_session() -> str:
    """
    Determine the current active market session in IST using canonical holiday/CAS calendar:
      - 'EQUITY_NFO'   : 09:15 - derivative_close(today) IST (non-holiday weekdays)
      - 'COMMODITY_CDS': post-derivative-close - 23:30 IST (non-holiday MCX weekdays)
      - 'OFF_MARKET'   : Nights / Weekends / Holidays
    """
    try:
        from config.constants import IST_ZONE as IST
        from market.calendar import is_trading_holiday
        from market.rule_schedule import derivative_close

        now = datetime.now(IST)
    except Exception:
        now = datetime.now()
        is_trading_holiday = None
        derivative_close = None

    if now.weekday() >= 5:
        return "OFF_MARKET"

    t = now.time()
    d = now.date()
    deriv_close_t = derivative_close(d) if derivative_close is not None else dtime(15, 30)
    nse_holiday = bool(is_trading_holiday and is_trading_holiday(d, "NSE", ref_time=t))
    mcx_holiday = bool(is_trading_holiday and is_trading_holiday(d, "MCX", ref_time=t))

    try:
        from market.rule_schedule import mcx_close

        mcx_close_t = mcx_close(d)
    except Exception:
        mcx_close_t = dtime(23, 55)
    if not nse_holiday and dtime(9, 15) <= t < deriv_close_t:
        return "EQUITY_NFO"
    if not mcx_holiday and dtime(9, 0) <= t <= mcx_close_t and t >= deriv_close_t:
        return "COMMODITY_CDS"
    return "OFF_MARKET"


def get_default_core_grid(
    session: str = "AUTO",
    primary_focus: Optional[str] = None,
    ref_time: Optional[dtime] = None,
) -> tuple[list[str], list[str]]:
    """
    Build default (core_grid, todays_expiry) for the active session.
    Guarantees that index options or MCX commodities are immediately available on TBT.
    Supports dynamic primary_focus to revolve multi-strike ATM/OTM options for an active index.
    """
    if get_discovery_policy().fno_only:
        if session == "AUTO":
            session = get_market_session()
        if session != "EQUITY_NFO":
            return [], []
    if session == "AUTO":
        from market.instruments import STANDARD_LOT_SIZES, canonical_symbol

        clean_focus = canonical_symbol(primary_focus or "").upper().strip()
        if clean_focus and (
            clean_focus in ("NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX", "FINNIFTY", "BANKEX")
            or clean_focus in STANDARD_LOT_SIZES
        ):
            session = "EQUITY_NFO"
        else:
            session = get_market_session()

    from config.constants import IST

    now = datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    if ref_time is not None:
        now = now.replace(hour=ref_time.hour, minute=ref_time.minute, second=ref_time.second)

    if session in ("EQUITY_NFO", "OFF_MARKET"):
        from market.contract_selection import get_subscription_option_grid
        from market.instruments import canonical_symbol

        core = [
            s
            for s in (
                _resolve_index_future("NIFTY", ref_date=now.date()),
                _resolve_index_future("BANKNIFTY", ref_date=now.date()),
                _resolve_index_future("MIDCPNIFTY", ref_date=now.date()),
            )
            if s
        ]
        focus = canonical_symbol(primary_focus or "")
        if focus:
            focused_future = _resolve_index_future(focus, ref_date=now.date())
            if focused_future and focused_future not in core:
                core.append(focused_future)
            # The Versova TBT transport does not support BSE. BSE contracts stay
            # on the separately managed Data Socket/depth path.
            options = [
                s
                for s in get_subscription_option_grid(
                    focus,
                    strikes_per_side=1,
                    max_expiries=1,
                    as_of=now,
                )
                if s.startswith("NSE:")
            ]
            core.extend(options)
        return list(dict.fromkeys(core)), []
    else:
        # Evening (15:30 - 23:30 IST): MCX Commodities & Currency CDS
        from brokers.fyers import _resolve_commodity_contract, _resolve_currency_contract

        crude_fut = _resolve_commodity_contract("CRUDEOIL", ref_time=now)
        core = [
            crude_fut,
            _resolve_commodity_contract("NATURALGAS", ref_time=now),
            _resolve_commodity_contract("GOLD", ref_time=now),
            _resolve_commodity_contract("SILVER", ref_time=now),
        ]
        # Near-ATM crude options must come from the published master and a fresh
        # front-month quote. No calendar-suffix or default-price fallback exists:
        # an unavailable master simply leaves the grid on futures.
        try:
            from market.contract_selection import get_commodity_option_grid

            core.extend(get_commodity_option_grid("CRUDEOIL", strikes_per_side=1, as_of=now))
        except Exception as exc:
            logger.warning(f"[TbtManager] MCX option grid unavailable for CRUDEOIL: {exc}")

        # Currency derivatives (CDS) trade 09:00 - 17:00 IST.
        # After 17:00 IST, CDS is CLOSED. Never keep reserve for closed currency!
        # Allocate 100% of evening slots to active MCX base metals (COPPER, ZINC, ALUMINIUM).
        try:
            from config.constants import IST_ZONE as IST

            check_t = ref_time or datetime.now(IST).time()
        except Exception:
            check_t = ref_time or now.time()

        if check_t < dtime(17, 0):
            todays_exp = [
                _resolve_currency_contract("USDINR"),
                _resolve_commodity_contract("COPPER"),
                _resolve_commodity_contract("ZINC"),
            ]
        else:
            todays_exp = [
                _resolve_commodity_contract("COPPER"),
                _resolve_commodity_contract("ZINC"),
                _resolve_commodity_contract("ALUMINIUM"),
            ]
        return core[:MAX_CORE_GRID_SLOTS], todays_exp[:MAX_TODAYS_EXPIRY_SLOTS]


class TbtSocketWorker:
    """
    Worker managing a single concurrent Fyers TBT WebSocket connection.
    Fyers Prime allows up to 3 concurrent connections, each holding up to 5 symbols (total 15).
    """

    def __init__(
        self,
        worker_id: int,
        auth_token_getter: Callable[[], str],
        on_depth: Callable[[str, Any], None],
        on_status: Callable[[int, str], None],
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> None:
        self.worker_id = worker_id
        self._auth_token_getter = auth_token_getter
        self._on_depth = on_depth
        self._on_status = on_status
        self._on_heartbeat = on_heartbeat
        self.ws: Any = None
        self.connected: bool = False
        self.status: str = "DISCONNECTED"  # DISCONNECTED, CONNECTING, CONNECTED, DEGRADED_429
        self.subscribed: set[str] = set()
        self.desired: list[str] = []
        self._channel_symbols: dict[str, set[str]] = {"1": set()}
        self._channel_resumed: bool = False
        self.last_connected_at: float = 0.0
        self.last_packet_at: float = 0.0
        self.last_heartbeat_at: float = 0.0
        self.degraded_until: float = 0.0
        self._consecutive_429: int = 0
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def connect(self) -> None:
        with self._lock:
            if self.connected or self.status == "CONNECTING":
                return
            if time.time() < self.degraded_until:
                logger.debug(
                    f"[TbtWorker-{self.worker_id}] In backoff cooldown until {self.degraded_until:.0f}"
                )
                return
            self.status = "CONNECTING"
            self._thread = threading.Thread(
                target=self._do_connect, daemon=True, name=f"tbt-worker-{self.worker_id}"
            )
            self._thread.start()

    def _close_ws_instance_sync(self, ws_to_close: Any) -> None:
        if not ws_to_close:
            return
        try:
            setattr(ws_to_close, "restart_flag", False)
            if hasattr(ws_to_close, "close_connection"):
                ws_to_close.close_connection()
            elif hasattr(ws_to_close, "close"):
                ws_to_close.close()
        except Exception as e_close:
            logger.debug(f"[TbtWorker-{self.worker_id}] Close helper suppressed: {e_close}")

    def _do_connect(self) -> None:
        acquired_slot = False
        slot_name = f"TBT_{self.worker_id}"
        try:
            import market.fyers_socket_patch  # noqa: F401 - ensure patches are applied
            from market.fyers_sdk_hardening import install_fyers_sdk_hardening
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter
            from fyers_apiv3.FyersWebsocket.tbt_ws import FyersTbtSocket

            install_fyers_sdk_hardening()
            token = self._auth_token_getter()
            if not token:
                with self._lock:
                    self.status = "DISCONNECTED"
                return

            with self._lock:
                prev_ws = self.ws
                self.ws = None
                self.connected = False

            arbiter = get_fyers_ws_arbiter()
            if not arbiter.acquire_slot(
                slot_name,
                close_prev_fn=(
                    (lambda: self._close_ws_instance_sync(prev_ws)) if prev_ws is not None else None
                ),
                meta={"worker_id": self.worker_id},
            ):
                with self._lock:
                    self.status = "DISCONNECTED"
                    self.connected = False
                return
            acquired_slot = True

            from config.log_hygiene import sdk_log_dir as _sdk_log_dir

            self.ws = FyersTbtSocket(
                access_token=token,
                log_path=_sdk_log_dir(),
                on_depth_update=self._handle_depth,
                on_error_message=self._on_server_error,
                on_connect=self._on_connect,
                on_open=self._on_connect,
                on_close=self._on_close,
                on_error=self._on_error,
                reconnect=False,  # Autonomous control: prevent Fyers SDK uncontrolled 5s hammer loops
            )
            setattr(self.ws, "_chanakya_on_pong", self._handle_pong)
            try:
                from config.log_hygiene import install as _install_bounded_sdk_logs

                _install_bounded_sdk_logs()
            except Exception as exc:
                logger.warning(f"[TbtWorker-{self.worker_id}] SDK log rotation unavailable: {exc}")
            self.ws.onopen = self._on_connect
            self.ws.background_flag = True
            self.ws.connect()
        except ImportError:
            if acquired_slot:
                try:
                    from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                    get_fyers_ws_arbiter().release_slot(slot_name)
                except Exception as exc:
                    logger.debug(
                        f"[TbtWorker-{self.worker_id}] Arbiter release on ImportError skipped: {exc}"
                    )
            with self._lock:
                self.status = "UNAVAILABLE"
            # SDK absence logged once per session by _is_fyers_sdk_available().
            # Suppress per-worker repeats -- INC-001 RCA 2026-10-30.
            logger.debug(f"[TbtWorker-{self.worker_id}] fyers_apiv3 unavailable (already logged)")
        except Exception as e:
            if acquired_slot:
                try:
                    from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                    get_fyers_ws_arbiter().release_slot(slot_name)
                except Exception as exc:
                    logger.debug(
                        f"[TbtWorker-{self.worker_id}] Arbiter release on connect error skipped: {exc}"
                    )
            logger.warning(f"[TbtWorker-{self.worker_id}] Connect exception: {e}")
            with self._lock:
                self.status = "DISCONNECTED"
                self.connected = False

    def _handle_depth(self, symbol: str, depth_obj: Any) -> None:
        now_t = time.time()
        self.last_packet_at = now_t
        self.last_heartbeat_at = now_t
        self._on_depth(symbol, depth_obj)

    def _handle_pong(self) -> None:
        self.last_heartbeat_at = time.time()
        if callable(self._on_heartbeat):
            self._on_heartbeat()

    def _on_connect(self, *args, **kwargs) -> None:
        with self._lock:
            self.connected = True
            self.status = "CONNECTED"
            self.last_connected_at = time.time()
            self._consecutive_429 = 0
        logger.info(
            f"[TbtWorker-{self.worker_id}] Connection confirmed. Synchronizing {len(self.desired)} symbols..."
        )
        self.sync()
        self._on_status(self.worker_id, "CONNECTED")

    def _on_server_error(self, message: str) -> None:
        logger.warning(f"[TbtWorker-{self.worker_id}] Fyers server error: {message}")
        msg_lower = str(message).lower()
        if (
            "token is expired" in msg_lower
            or "-99" in msg_lower
            or "-16" in msg_lower
            or "401" in msg_lower
            or "403" in msg_lower
            or "unauthorized" in msg_lower
        ):
            logger.warning(
                f"[TbtWorker-{self.worker_id}] Token expiration/auth failure detected from Fyers server ({message}). Triggering re-authentication..."
            )
            with self._lock:
                ws_to_close = self.ws
                self.ws = None
                self.connected = False
                self.status = "DEGRADED_AUTH"
                self._channel_symbols = {"1": set()}
            if ws_to_close:
                try:
                    setattr(ws_to_close, "restart_flag", False)
                    if hasattr(ws_to_close, "close_connection"):
                        ws_to_close.close_connection()
                    elif hasattr(ws_to_close, "close"):
                        ws_to_close.close()
                except Exception as e_close:
                    logger.debug(f"[TbtWorker-{self.worker_id}] Socket teardown error: {e_close}")
            self._on_status(self.worker_id, "DEGRADED_AUTH")

            def _trigger_reauth():
                try:
                    from brokers.session import get_data_broker

                    b = get_data_broker()
                    if hasattr(b, "_handle_auth_failure"):
                        b._handle_auth_failure()
                except Exception as e_supp:
                    logger.debug(
                        f"[TbtWorker-{self.worker_id}] Auth recovery dispatch notice: {e_supp}"
                    )

            threading.Thread(target=_trigger_reauth, daemon=True, name="TbtReauth").start()
            return

        if (
            "invalid symbol" in msg_lower
            or "-300" in msg_lower
            or "not supported" in msg_lower
            or "does not exist" in msg_lower
        ):
            bad_syms = re.findall(r"(?:NSE|BSE|MCX|CDS):[A-Z0-9_&-]+", str(message).upper())
            for bad_sym in bad_syms:
                blacklist_tbt_symbol(bad_sym, reason=str(message))
                with self._lock:
                    self.subscribed.discard(bad_sym)
                    self.desired = [s for s in self.desired if s != bad_sym]
                    self._channel_symbols.get("1", set()).discard(bad_sym)
            if bad_syms:
                logger.warning(
                    f"[TbtWorker-{self.worker_id}] Blacklisted unsupported/invalid TBT symbol(s): {bad_syms}"
                )

        if "symbol count exceeds limit" in str(message).lower():
            logger.info(
                f"[TbtWorker-{self.worker_id}] Server symbol limit exceeded; closing socket to clear server-side channels cleanly..."
            )
            with self._lock:
                ws_to_close = self.ws
                self.ws = None
                self.connected = False
                self.status = "DISCONNECTED"
                self._channel_symbols = {"1": set()}
                self.degraded_until = time.time() + 5.0
            if ws_to_close:
                self._close_ws_instance_sync(ws_to_close)
            try:
                from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
            except Exception as exc:
                logger.debug(f"[TbtWorker-{self.worker_id}] Arbiter release skipped: {exc}")

    def _on_close(self, *args, **kwargs) -> None:
        with self._lock:
            self.connected = False
            self._channel_symbols = {"1": set()}
            self._channel_resumed = False
            if self.status != "DEGRADED_429":
                self.status = "DISCONNECTED"
        try:
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter

            get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
        except Exception as exc:
            logger.debug(f"[TbtWorker-{self.worker_id}] Arbiter release skipped: {exc}")
        logger.info(f"[TbtWorker-{self.worker_id}] Disconnected")
        self._on_status(self.worker_id, self.status)

    def _on_error(self, err: Any, *args, **kwargs) -> None:
        err_msg = str(err)
        err_lower = err_msg.lower()
        if (
            "token is expired" in err_lower
            or "-99" in err_lower
            or "-16" in err_lower
            or "401" in err_lower
            or "403" in err_lower
            or "unauthorized" in err_lower
        ):
            self._on_server_error(err_msg)
            return

        if "429" in err_msg or "Too Many Requests" in err_msg:
            with self._lock:
                self._consecutive_429 += 1
                # Standard exponential backoff (60s, 120s, 240s, max 300s)
                cooldown = min(60.0 * (2 ** (self._consecutive_429 - 1)), 300.0)
                self.status = "DEGRADED_429"
                self.degraded_until = time.time() + cooldown
                self.connected = False
                ws_to_close = self.ws
                self.ws = None

            if ws_to_close:
                try:
                    setattr(ws_to_close, "restart_flag", False)
                    if hasattr(ws_to_close, "close_connection"):
                        ws_to_close.close_connection()
                    elif hasattr(ws_to_close, "close"):
                        ws_to_close.close()
                except Exception as e_close:
                    logger.debug(
                        f"[TbtWorker-{self.worker_id}] Error socket close suppressed: {e_close}"
                    )
            try:
                from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
            except Exception as exc_rel:
                logger.debug(f"[TbtWorker-{self.worker_id}] 429 arbiter release skipped: {exc_rel}")

            if self.worker_id > 0:
                logger.info(
                    f"[TbtWorker-{self.worker_id}] Fyers single-user account limit active (429 connection cap). "
                    "Secondary worker quiescent; primary worker (Worker-0) retains top 5 priority slots "
                    "and overflow exposures route to 5-level DepthUpdate/REST."
                )
            elif self._consecutive_429 <= 2:
                logger.warning(
                    f"[TbtWorker-{self.worker_id}] Handshake 429 Too Many Requests (Fyers connection cap/throttle). "
                    f"Backing off for {cooldown:.0f}s (strike {self._consecutive_429})."
                )
            else:
                logger.info(
                    f"[TbtWorker-{self.worker_id}] Connection cap active (429 rate limit). Cooldown: {cooldown:.0f}s (strike {self._consecutive_429})."
                )
            self._on_status(self.worker_id, "DEGRADED_429")
        else:
            logger.debug(f"[TbtWorker-{self.worker_id}] Socket message: {err}")
            with self._lock:
                should_reset = (not self.connected) and (self.status == "CONNECTING")
                if should_reset:
                    self.status = "DISCONNECTED"
                    ws_to_close = self.ws
                    self.ws = None
                else:
                    ws_to_close = None
            if ws_to_close is not None:
                self._close_ws_instance_sync(ws_to_close)
                try:
                    from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                    get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
                except Exception as exc_sym:
                    logger.debug("[TbtManager] Symbol normalization skipped: %s", exc_sym)
                self._on_status(self.worker_id, "DISCONNECTED")

    def sync(self) -> None:
        with self._lock:
            if not self.connected or not self.ws:
                return
            # Strict per-connection invariant: Never attempt > 5 symbols on a single WebSocket connection!
            desired_list = [
                s for s in self.desired[:MAX_SYMBOLS_PER_WORKER] if is_tbt_eligible_symbol(s)
            ]
            desired_set = set(desired_list)

            try:
                from fyers_apiv3.FyersWebsocket.tbt_ws import SubscriptionModes
            except ImportError:

                class SubscriptionModes:
                    DEPTH = "DEPTH"

            ch = "1"
            target_syms = desired_set
            current_syms = set(self._channel_symbols.get(ch, set()))

            to_unsub = current_syms - target_syms
            to_sub = target_syms - current_syms
            if not to_unsub and not to_sub and getattr(self, "_channel_resumed", False):
                return

            new_ch_syms = set(current_syms)
            if to_unsub:
                try:
                    self.ws.unsubscribe(
                        symbol_tickers=set(to_unsub),
                        channelNo=ch,
                        mode=SubscriptionModes.DEPTH,
                    )
                    new_ch_syms.difference_update(to_unsub)
                    logger.info(
                        f"[TbtWorker-{self.worker_id}] Unsubscribed {len(to_unsub)} symbols from ch {ch}: {to_unsub}"
                    )
                except Exception as e:
                    logger.debug(f"[TbtWorker-{self.worker_id}] Unsubscribe failed on ch {ch}: {e}")

            sub_sent = False
            if to_sub:
                try:
                    self.ws.subscribe(
                        symbol_tickers=set(to_sub),
                        channelNo=ch,
                        mode=SubscriptionModes.DEPTH,
                    )
                    new_ch_syms.update(to_sub)
                    sub_sent = True
                    logger.info(
                        f"[TbtWorker-{self.worker_id}] Subscribed {len(to_sub)} symbols to ch {ch}: {to_sub}"
                    )
                except Exception as e:
                    logger.debug(f"[TbtWorker-{self.worker_id}] Subscribe failed on ch {ch}: {e}")

            self._channel_symbols[ch] = new_ch_syms
            self.subscribed = set(new_ch_syms)

            if (
                (sub_sent or not getattr(self, "_channel_resumed", False))
                and hasattr(self.ws, "switchChannel")
                and self.subscribed
            ):
                try:
                    self.ws.switchChannel(resume_channels={"1"}, pause_channels=set())
                    self._channel_resumed = True
                except Exception as e:
                    logger.debug(f"[TbtWorker-{self.worker_id}] switchChannel failed: {e}")

    def switch_channels(
        self,
        resume_channels: Optional[set[str]] = None,
        pause_channels: Optional[set[str]] = None,
    ) -> bool:
        """Pause or resume warm TBT channels (1..50) without tearing down the WebSocket."""
        with self._lock:
            if not self.connected or not self.ws or not hasattr(self.ws, "switchChannel"):
                return False
            resume_set = {str(c) for c in (resume_channels or set())}
            pause_set = {str(c) for c in (pause_channels or set())}
            try:
                self.ws.switchChannel(resume_channels=resume_set, pause_channels=pause_set)
                return True
            except Exception as exc:
                logger.debug(f"[TbtWorker-{self.worker_id}] switch_channels failed: {exc}")
                return False

    def unsubscribe(self, symbols: set[str] | list[str]) -> None:
        with self._lock:
            sym_set = set(symbols)
            to_remove = self.subscribed.intersection(sym_set)
            if to_remove:
                self.subscribed.difference_update(to_remove)
                self.desired = [s for s in self.desired if s not in to_remove]
                to_remove_tbt = {s for s in to_remove if is_tbt_eligible_symbol(s)}
                if self.connected and self.ws and to_remove_tbt:
                    try:
                        from fyers_apiv3.FyersWebsocket.tbt_ws import SubscriptionModes
                    except ImportError:

                        class SubscriptionModes:
                            DEPTH = "DEPTH"

                    try:
                        ch = "1"
                        in_ch = self._channel_symbols.get(ch, set()).intersection(to_remove_tbt)
                        if in_ch:
                            self._channel_symbols[ch].difference_update(in_ch)
                            self.ws.unsubscribe(
                                symbol_tickers=set(in_ch),
                                channelNo=ch,
                                mode=SubscriptionModes.DEPTH,
                            )
                    except Exception as e:
                        logger.debug(f"[TbtWorker-{self.worker_id}] Unsubscribe error: {e}")

    def close(self) -> None:
        with self._lock:
            self.connected = False
            self.status = "DISCONNECTED"
            self.desired = []
            self.subscribed.clear()
            ws_to_close = self.ws
            self.ws = None
            conn_thread = self._thread
            self._thread = None

        if ws_to_close:
            self._close_ws_instance_sync(ws_to_close)
        if conn_thread and conn_thread.is_alive():
            try:
                conn_thread.join(timeout=1.5)
            except Exception as e_suppressed:
                logger.debug(f"[fyers_tbt_manager] Non-fatal exception suppressed: {e_suppressed}")
        try:
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter

            get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
        except Exception as exc:
            logger.debug(f"[TbtWorker-{self.worker_id}] Arbiter release skipped: {exc}")

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "worker_id": self.worker_id,
                "status": self.status,
                "connected": self.connected,
                "subscribed_count": len(self.subscribed),
                "subscribed_symbols": sorted(self.subscribed),
                "desired_count": len(self.desired),
                "last_connected_at": self.last_connected_at,
                "last_packet_at": self.last_packet_at,
                "degraded_until": self.degraded_until,
            }


def build_sentinel_decision_intel(depth_data: dict[str, Any]) -> dict[str, Any]:
    """
    Translates raw Level-3 market depth signals (Fortress Walls, Spoof Traps, OBI-50)
    into plain, decisive institutional trading intelligence.
    Explains the exact microstructure event and gives concrete trading rules (Bull / Bear / Neutral).
    """
    if not isinstance(depth_data, dict):
        depth_data = {}

    fortress_bid = bool(depth_data.get("fortress_bid_wall_confirmed", False))
    fortress_ask = bool(depth_data.get("fortress_ask_wall_confirmed", False))
    spoof_warning = depth_data.get("spoof_trap_warning")
    bid_spoof = bool(depth_data.get("fleeing_bid_wall_detected", False)) or (
        bool(spoof_warning and "BID_SPOOF" in str(spoof_warning))
    )
    ask_spoof = bool(depth_data.get("fleeing_ask_wall_detected", False)) or (
        bool(spoof_warning and "ASK_SPOOF" in str(spoof_warning))
    )

    strongest_bid = (
        depth_data.get("strongest_bid_wall") or depth_data.get("active_fortress_bid") or {}
    )
    strongest_ask = (
        depth_data.get("strongest_ask_wall") or depth_data.get("active_fortress_ask") or {}
    )
    flee_evt = depth_data.get("recent_fleeing_event") or {}

    obi = float(depth_data.get("obi_50", 0.0) or 0.0)
    density = float(depth_data.get("density_score", 0.0) or 0.0)
    depth_status = str(depth_data.get("status") or "").upper()

    if depth_status in ("PENDING_TBT", "WS_L1", "UNAVAILABLE"):
        return {
            "bias": "PENDING",
            "badge": "⏳ AWAITING L3 TBT",
            "tag": "PENDING TBT",
            "color": "slate",
            "headline": "Awaiting First 50-Depth TBT Packet",
            "meaning": "Slot subscription is active or warm in L1 quotes, but no L3 50-level market depth packet has arrived yet.",
            "decision": "WAIT FOR FIRST TBT SNAPSHOT: Price (LTP) may stream from L1 while L3 depth and OBI-50 initialize.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    if depth_data.get("is_stale"):
        age_s = float(depth_data.get("last_packet_age_seconds") or 0.0)
        return {
            "bias": "STALE",
            "badge": "⏸️ STALE TBT FEED",
            "tag": "STALE TBT",
            "color": "slate",
            "headline": f"TBT Feed Stale ({age_s:.0f}s)" if age_s > 0 else "TBT Feed Stale",
            "meaning": "No fresh L3 50-depth tick packets received within the freshness window; cached resting order-book features are frozen and muted.",
            "decision": "HOLD / AWAIT RE-SYNC: Do not act on stale depth metrics until the TBT worker stream resumes fresh packets.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    if depth_status == "DATA_SOCKET_5L":
        return {
            "bias": "L2_PROXY",
            "badge": "📡 L2 5-DEPTH PROXY",
            "tag": "5L FALLBACK",
            "color": "amber",
            "headline": "Using L2 5-Level WS Proxy (Awaiting 50-Depth TBT)",
            "meaning": "50-level TBT packets have not arrived for this slot yet. Displayed depth imbalance is computed from 5-level DataSocket quotes, not full institutional L3 depth.",
            "decision": "AWAIT L3 CONFIRMATION: Treat 5-level OBI as a short-range proxy only; spoof and fortress-wall checks require live 50-depth TBT packets.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 1. Bid Spoof Detected (Bull Trap / Rugpull Risk)
    if bid_spoof:
        f_p = flee_evt.get("price") or strongest_bid.get("price")
        f_q = flee_evt.get("qty") or strongest_bid.get("qty")
        price_txt = f" near ₹{float(f_p):,.2f}" if f_p else ""
        qty_txt = f" ({int(f_q):,} lots)" if f_q else ""
        return {
            "bias": "CAUTION_BEAR",
            "badge": "⚠️ BULL TRAP / RUGPULL RISK",
            "tag": "BID SPOOF",
            "color": "rose",
            "headline": f"Fake Bids Pulled{price_txt}",
            "meaning": f"A massive resting buy wall{qty_txt} vanished the moment price approached{price_txt}. This was deceptive liquidity intended to lure retail buyers into long positions.",
            "decision": "DO NOT CHASE LONGS. High probability of a swift downward dump now that fake support is gone. Wait for real absorption or look for put entries.",
            "wall_price": float(f_p) if f_p else None,
            "wall_qty": int(f_q) if f_q else None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 2. Ask Spoof Detected (Bear Trap / Short Squeeze Fuel)
    if ask_spoof and obi > -0.25:
        f_p = flee_evt.get("price") or strongest_ask.get("price")
        f_q = flee_evt.get("qty") or strongest_ask.get("qty")
        price_txt = f" near ₹{float(f_p):,.2f}" if f_p else ""
        qty_txt = f" ({int(f_q):,} lots)" if f_q else ""
        return {
            "bias": "BULLISH",
            "badge": "🚀 BEAR TRAP / SHORT SQUEEZE",
            "tag": "ASK SPOOF",
            "color": "emerald",
            "headline": f"Fake Asks Pulled{price_txt}",
            "meaning": f"A large resting sell wall{qty_txt} vanished as price approached{price_txt}. Bluffing short sellers cancelled, removing overhead resistance.",
            "decision": "FAVOR LONGS / CALLS. The overhead ceiling was an illusion. Expect accelerated upward breakout as trapped shorts are forced to cover.",
            "wall_price": float(f_p) if f_p else None,
            "wall_qty": int(f_q) if f_q else None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 3. Fortress Bid Wall Confirmed (Institutional Demand Floor)
    if fortress_bid and strongest_bid:
        p = float(strongest_bid.get("price", 0.0))
        q = int(strongest_bid.get("qty", 0))
        sh = float(strongest_bid.get("book_share_pct", 0.0))
        mult = float(strongest_bid.get("multiple_of_avg", 0.0))
        dur = float(strongest_bid.get("duration", 15.0))
        p_txt = f" @ ₹{p:,.2f}" if p > 0 else ""
        if obi <= -0.25:
            return {
                "bias": "CAUTION",
                "badge": "⚠️ FRAGILE BID FLOOR / SUPPLY",
                "tag": "FRAGILE BID",
                "color": "amber",
                "headline": f"Bid Wall Tested Under Supply{p_txt} (OBI {obi:+.2f})",
                "meaning": f"A resting buy block{p_txt} ({q:,} lots, {sh:.1f}% book share) is absorbing active sell-side pressure (OBI-50: {obi:+.2f}).",
                "decision": f"AWAIT DEFENSE HOLD: Do not blindly buy calls into negative OBI-50 until buyers reclaim control above ₹{p:,.2f}."
                if p > 0
                else "AWAIT DEFENSE HOLD: Resting floor is currently under heavy selling pressure.",
                "wall_price": p if p > 0 else None,
                "wall_qty": q if q > 0 else None,
                "book_share_pct": sh,
                "duration_seconds": dur,
            }
        return {
            "bias": "BULLISH",
            "badge": "🛡️ BULLISH DEMAND FLOOR",
            "tag": "FORTRESS BID",
            "color": "emerald",
            "headline": f"Buyer Fortress{p_txt} ({q:,} lots)",
            "meaning": f"Institutions have committed a massive resting buy block ({q:,} contracts, {sh:.1f}% of entire book, {mult:.1f}x avg depth) holding stubbornly for {dur:.0f}s+ without cancelling.",
            "decision": f"FAVOR CALLS / LONGS: Dips into ₹{p:,.2f} are high-probability bounce zones. Anchor your Invalidation Stop-Loss just below ₹{p:,.2f}."
            if p > 0
            else "FAVOR CALLS / LONGS: Institutional floor confirmed.",
            "wall_price": p if p > 0 else None,
            "wall_qty": q if q > 0 else None,
            "book_share_pct": sh,
            "duration_seconds": dur,
        }

    # 4. Fortress Ask Wall Confirmed (Institutional Supply Ceiling)
    if fortress_ask and strongest_ask:
        p = float(strongest_ask.get("price", 0.0))
        q = int(strongest_ask.get("qty", 0))
        sh = float(strongest_ask.get("book_share_pct", 0.0))
        mult = float(strongest_ask.get("multiple_of_avg", 0.0))
        dur = float(strongest_ask.get("duration", 15.0))
        p_txt = f" @ ₹{p:,.2f}" if p > 0 else ""
        if obi >= 0.25:
            return {
                "bias": "CAUTION",
                "badge": "⚠️ FRAGILE ASK WALL / SQUEEZE",
                "tag": "FRAGILE ASK",
                "color": "amber",
                "headline": f"Ask Wall Absorbed By Buyers{p_txt} (OBI {obi:+.2f})",
                "meaning": f"A resting sell wall{p_txt} ({q:,} lots, {sh:.1f}% book share) is facing heavy buy-side depth (OBI-50: {obi:+.2f}).",
                "decision": f"SQUEEZE WATCH: Do not short blindly while OBI-50 is +{obi:.2f}. If ₹{p:,.2f} clears, expect rapid short covering."
                if p > 0
                else "SQUEEZE WATCH: Overhead ask wall is being pressured by strong bid depth.",
                "wall_price": p if p > 0 else None,
                "wall_qty": q if q > 0 else None,
                "book_share_pct": sh,
                "duration_seconds": dur,
            }
        return {
            "bias": "BEARISH",
            "badge": "🏰 BEARISH SUPPLY CEILING",
            "tag": "FORTRESS ASK",
            "color": "rose",
            "headline": f"Seller Fortress{p_txt} ({q:,} lots)",
            "meaning": f"Institutions have erected an immovable sell wall ({q:,} contracts, {sh:.1f}% of entire book, {mult:.1f}x avg depth) capping the upside for {dur:.0f}s+ without cancelling.",
            "decision": f"FAVOR PUTS / SHORTS: Take profit on calls approaching ₹{p:,.2f}. DO NOT buy breakouts until this wall is completely swept and cleared."
            if p > 0
            else "FAVOR PUTS / SHORTS: Overhead institutional ceiling confirmed.",
            "wall_price": p if p > 0 else None,
            "wall_qty": q if q > 0 else None,
            "book_share_pct": sh,
            "duration_seconds": dur,
        }

    # 5. Strong Order Book Imbalance (> +0.25)
    if obi >= 0.25:
        return {
            "bias": "BULLISH",
            "badge": "📈 NET BUY PRESSURE",
            "tag": f"OBI +{int(obi * 100)}%",
            "color": "emerald",
            "headline": f"Deep Bid Absorption (OBI: +{obi:.2f})",
            "meaning": f"Buyers command {round((1 + obi) / 2 * 100)}% of total 50-level liquidity depth. Consistent bid layering indicates institutional accumulation.",
            "decision": "BULLISH ACCUMULATION: Order flow supports upward drift. Favorable backdrop for trend continuation long trades.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 6. Strong Order Book Imbalance (< -0.25)
    if obi <= -0.25:
        return {
            "bias": "BEARISH",
            "badge": "📉 NET SELL PRESSURE",
            "tag": f"OBI {int(obi * 100)}%",
            "color": "rose",
            "headline": f"Heavy Ask Distribution (OBI: {obi:.2f})",
            "meaning": f"Sellers command {round((1 - obi) / 2 * 100)}% of total 50-level liquidity depth. Persistent ask stacking indicates institutional distribution.",
            "decision": "BEARISH DISTRIBUTION: Heavy overhead supply. Favorable backdrop for put setups; exercise extreme caution on long positions.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 7. Balanced Auction / Neutral
    return {
        "bias": "NEUTRAL",
        "badge": "⚖️ BALANCED AUCTION",
        "tag": f"DENSITY {density:.0f}%",
        "color": "muted",
        "headline": "Symmetric Two-Sided Depth",
        "meaning": "Bids and asks are evenly matched across the 50 depth levels with no predatory resting walls or fleeing orders.",
        "decision": "TRADE PRICE ACTION: No order book distortion detected. Rely on standard VWAP, Camarilla pivots, and candlestick price action.",
        "wall_price": None,
        "wall_qty": None,
        "book_share_pct": None,
        "duration_seconds": None,
    }


class FyersTbtManager:
    """Singleton manager for Fyers 50-level Tick-By-Tick (TBT) market depth."""

    _instance: Optional[FyersTbtManager] = None
    _lock = threading.Lock()

    def __new__(cls) -> FyersTbtManager:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def _eval_multi_socket_entitled(self) -> bool:
        """
        Evaluate multi-socket entitlement (up to 3 concurrent WebSockets = 15 symbols)
        based on FYERS_TBT_WORKERS and FYERS_PLAN (defaults to True for Prime).
        """
        now = time.time()
        if getattr(self, "_multi_socket_suppressed_until", 0.0) > now:
            return False
        env_val = os.environ.get("FYERS_TBT_WORKERS", "").strip()
        if env_val:
            try:
                num = int(env_val)
                return num > 1
            except ValueError:
                return env_val.lower() not in ("1", "false", "no", "0")
        plan = os.environ.get("FYERS_PLAN", "PRIME").upper()
        return plan == "PRIME"

    def __init__(self) -> None:
        if getattr(self, "_initialized", False):
            return
        self._ws: Any = None
        self._workers: list[TbtSocketWorker] = []
        self._multi_socket_suppressed_until: float = 0.0
        self._multi_socket_entitled: bool = self._eval_multi_socket_entitled()
        self._connected: bool = False
        self._access_token: str = ""
        self._app_id: str = ""
        self._thread: Optional[threading.Thread] = None
        self._subscribed: Set[str] = set()
        self._channel_symbols: dict[str, set[str]] = {"1": set()}
        self._depth_cache: dict[str, dict[str, Any]] = {}
        self._depth_lock = threading.Lock()
        self._tick_buffers: dict[str, RollingTickBuffer] = {}
        self._callbacks: list[Callable[[str, dict[str, Any]], None]] = []

        # 15-Slot Dynamic Priority Governor
        self._in_flight: list[str] = []
        self._core_grid: list[str] = []
        self._todays_expiry: list[str] = []
        self._scout: OrderedDict[str, float] = OrderedDict()
        self._scout_ttl: dict[str, float] = {}
        self._current_session: str = "AUTO"
        self._primary_focus_index: Optional[str] = None
        self._last_atm_strikes: dict[str, int] = {}
        self._slots_lock = threading.RLock()

        # Opportunistic Sector Leaders Baseline (Preemptible Elastic Slots)
        self._sector_scouts: list[str] = []
        self._last_sector_scouts_refresh: float = 0.0
        self._sector_scouts_ttl: float = 900.0  # 15 minutes anti-thrashing cadence

        # Autonomous Session Handover & Drift Sentinel
        self._stop_event = threading.Event()
        self._guardian_thread: Optional[threading.Thread] = None

        # Autonomous Packet Silence Watchdog Sentinel
        self._last_packet_time: float = 0.0
        self._last_heartbeat_at: float = 0.0
        self._silence_watchdog_threshold: float = float(
            os.environ.get("FYERS_TBT_SILENCE_WATCHDOG_THRESHOLD", "60.0")
        )  # seconds
        self._reconnect_count: int = 0
        self._consecutive_silence_reconnects: int = 0
        self._global_429_until: float = 0.0
        self._global_429_strikes: int = 0
        self._last_connect_attempt_at: float = 0.0

        # Institutional Wall Durability & Spoof History Tracker
        self._wall_history: dict[str, dict[str, Any]] = {}

        # Operator Eviction & Slot Allocation Tracking
        self._slot_allocated_at: dict[str, float] = {}
        self._last_slots_status_cache: dict[str, Any] = {}
        self._last_slots_status_ts: float = 0.0
        self._evicted_cooldowns: dict[str, float] = {}
        self._last_passive_jit_at: float = 0.0
        self._bg_sync_lock = threading.Lock()
        self._bg_sync_running: bool = False
        self._bg_sync_pending: bool = False

        self._initialized = True

    def reset_for_testing(self) -> None:
        """Hermetically reset all internal dynamic slots, caches, and cooldowns for clean testing."""
        self._last_slots_status_ts = 0.0
        self._last_slots_status_cache = {}
        self._last_passive_jit_at = 0.0
        self._global_429_until = 0.0
        self._global_429_strikes = 0
        self._last_connect_attempt_at = 0.0
        with self._slots_lock:
            self._in_flight.clear()
            self._core_grid.clear()
            self._todays_expiry.clear()
            self._scout.clear()
            self._sector_scouts.clear()
            self._last_sector_scouts_refresh = 0.0
            self._primary_focus_index = None
            self._last_atm_strikes.clear()
            self._evicted_cooldowns.clear()
            self._slot_allocated_at.clear()
            self._wall_history.clear()
            self._subscribed = set()
            self._channel_symbols = {"1": set()}
            self._current_session = "AUTO"
            self._workers.clear()
        with self._depth_lock:
            self._depth_cache.clear()
        with _tbt_blacklist_lock:
            _tbt_dynamic_blacklist.clear()
        self._connected = False

    @property
    def is_connected(self) -> bool:
        if self._workers:
            return any(w.connected for w in self._workers)
        return self._connected

    def _get_auth_token(self) -> str:
        if not self._access_token:
            return ""
        return (
            f"{self._app_id}:{self._access_token}"
            if ":" not in self._access_token
            else self._access_token
        )

    def start(self, access_token: str, app_id: str) -> None:
        """Start Fyers TBT WebSocket multi-connection pool in background threads."""
        if os.environ.get("DISABLE_TBT_SOCKET") == "1":
            return
        try:
            from config.runtime_profile import is_broker_ws_delegated_to_compute

            if is_broker_ws_delegated_to_compute():
                logger.info(
                    "[TbtManager] Control-plane role active; delegating TBT pool to compute worker."
                )
                return
        except Exception as exc_role:
            logger.debug(f"[TbtManager] Process role check note: {exc_role}")
        guardian_alive = bool(self._guardian_thread and self._guardian_thread.is_alive())
        if (
            (self.is_connected or guardian_alive)
            and self._access_token == access_token
            and self._app_id == app_id
            and not self._stop_event.is_set()
        ):
            return

        if self.is_connected and self._access_token != access_token:
            logger.info(
                "[TbtManager] Restarting Fyers TBT multi-socket pool with renewed access token"
            )
            self.stop()

        self._access_token = access_token
        self._app_id = app_id

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._connect, daemon=True)
        self._thread.start()

        if self._guardian_thread is None or not self._guardian_thread.is_alive():
            self._guardian_thread = threading.Thread(
                target=self._guardian_loop, daemon=True, name="tbt-session-guardian"
            )
            self._guardian_thread.start()

        logger.info("Fyers 50-Depth TBT Socket background thread started")

    def _enter_standby_mode(self, session: str = "") -> None:
        """Close idle TBT sockets during non-EQUITY_NFO sessions so Fyers WS slots stay free."""
        workers_snap = list(self._workers)
        active_workers = [
            w
            for w in workers_snap
            if getattr(w, "connected", False) or getattr(w, "status", "") == "CONNECTING"
        ]
        if not active_workers:
            return
        for w in active_workers:
            try:
                w.close()
            except Exception as exc_close:
                logger.debug(f"[TbtManager] Standby close worker {w.worker_id} note: {exc_close}")
        self._connected = any(getattr(w, "connected", False) for w in workers_snap)
        if not self._connected:
            self._ws = None
        logger.info(
            f"[TbtManager] Closed {len(active_workers)} idle TBT socket(s) for standby session '{session or self._current_session}' (3/5 Fyers WS slots freed)."
        )

    def update_token(self, access_token: str, app_id: Optional[str] = None) -> None:
        """Update access token and reconnect if changed."""
        app = app_id or self._app_id
        if self._access_token != access_token or not self.is_connected:
            self.start(access_token=access_token, app_id=app)

    def stop(self, timeout: float = 1.0) -> None:
        """Gracefully disconnect all TBT WebSocket workers and stop sentinel without blocking."""
        self._stop_event.set()
        self._connected = False
        workers_to_close = list(self._workers)
        self._workers = []

        for w in workers_to_close:
            try:
                w.close()
            except Exception as e_w:
                logger.debug(f"[TbtManager] Worker close error: {e_w}")

        ws_to_close = self._ws
        self._ws = None
        if ws_to_close:
            try:
                setattr(ws_to_close, "restart_flag", False)
                ws_obj = getattr(ws_to_close, "_FyersTbtSocket__ws_object", None)
                if ws_obj and hasattr(ws_obj, "close"):
                    ws_obj.close()
            except Exception as e:
                logger.debug(f"[TbtManager] ws_obj.close suppressed: {e}")

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

        if self._guardian_thread and self._guardian_thread.is_alive():
            self._guardian_thread.join(timeout=timeout)
        self._guardian_thread = None

    def _guardian_loop(self) -> None:
        """
        Autonomous background sentinel (runs every 15s):
          1. Automated session handover: detects market session transitions (e.g. 15:30 IST
             EQUITY_NFO -> COMMODITY_CDS, or 09:15 morning open) and rotates TBT slots.
          2. Strike revolver: evaluates spot drift and rotates stale ATM option strikes.
          3. In-flight garbage collection: reconciles active open orders/positions to evict closed symbols.
        """
        logger.info("[TbtManager] Autonomous session & strike guardian started")
        while not self._stop_event.is_set():
            try:
                # 1. Automated session handover (09:15 open, 15:30 commodity transition, 23:30 close)
                active_session = get_market_session()
                with self._slots_lock:
                    curr_session = self._current_session

                # Auto-switch whenever market session boundary is crossed (never blocked by stale focus)
                if curr_session != active_session:
                    logger.info(
                        f"[TbtManager] Market session boundary detected: '{curr_session}' -> '{active_session}'. "
                        f"Auto-rotating TBT slots to {'MCX commodities' if active_session == 'COMMODITY_CDS' else 'Index futures & options'}."
                    )
                    self.switch_session(active_session)

                # 1b. Currency CDS Session Retirement Sentinel at 17:00 IST:
                # When in COMMODITY_CDS, check if clock crossed 17:00 IST and retire USDINR immediately
                if self._current_session == "COMMODITY_CDS":
                    try:
                        from config.constants import IST_ZONE as IST

                        now_t = datetime.now(IST).time()
                    except Exception:
                        now_t = datetime.now().time()
                    if now_t >= dtime(17, 0):
                        with self._slots_lock:
                            has_cds = any("USDINR" in s for s in self._todays_expiry) or any(
                                "USDINR" in s for s in self._scout
                            )
                        if has_cds:
                            logger.info(
                                "[TbtManager] 17:00 IST Currency CDS market closed. "
                                "Retiring USDINR slots and rotating 100% capacity to active MCX commodities."
                            )
                            with self._slots_lock:
                                cds_scouts = [s for s in self._scout if "USDINR" in s]
                                for s in cds_scouts:
                                    del self._scout[s]
                            self.refresh_grid("COMMODITY_CDS")

                # 2. Strike revolver for active equity session
                if self._current_session in ("EQUITY_NFO", "OFF_MARKET"):
                    self.revolve_atm_strikes()

                # 2b. Autonomous Scout & Dead-Symbol Sanitation Sentinel (Every cycle)
                self.cleanse_stale_scouts(ttl_sec=120.0)

                # 2c. Opportunistic Sector Scout Capacity Refill
                if self._current_session in ("EQUITY_NFO", "OFF_MARKET"):
                    with self._slots_lock:
                        free_cap = MAX_TBT_SYMBOLS - len(self._subscribed)
                        expired_ttl = (
                            time.time() - self._last_sector_scouts_refresh
                        ) >= self._sector_scouts_ttl
                    if free_cap > 0 or expired_ttl:
                        self.sync_subscriptions()

                # Check if multi-socket temporary suppression has expired
                now_g = time.time()
                if (
                    getattr(self, "_multi_socket_suppressed_until", 0.0) > 0
                    and now_g >= self._multi_socket_suppressed_until
                ):
                    self._multi_socket_suppressed_until = 0.0
                    self._multi_socket_entitled = self._eval_multi_socket_entitled()
                    logger.info(
                        "[TbtManager] Multi-socket 429 suppression probation expired. Re-enabling multi-socket entitlement."
                    )

                # 2d. Reconnect quiescent/disconnected workers if past backoff (NSE/NFO equity-derivatives session only;
                # Fyers TBT strictly streams NSE CM/NFO, never MCX commodities or off-market hours)
                active_session = get_market_session()
                if (
                    active_session == "EQUITY_NFO"
                    and self._eval_multi_socket_entitled()
                    and self._workers
                ):
                    try:
                        from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                        _allowed_workers = get_fyers_ws_arbiter().allowed_tbt_workers()
                    except Exception:
                        _allowed_workers = 3
                    for w in self._workers:
                        if w.worker_id >= _allowed_workers:
                            continue
                        if (
                            not w.connected
                            and w.status in ("DISCONNECTED", "DEGRADED_429")
                            and now_g >= w.degraded_until
                            and self._connect_worker_staggered(w, now=now_g)
                        ):
                            break

                # 3. In-flight position cleanup
                if self._in_flight:
                    self.sync_in_flight_with_positions()

                # 4. Autonomous Packet Silence Watchdog Sentinel (Self-Healing WebSocket)
                if self.is_connected and self._access_token:
                    try:
                        from market.calendar import is_market_open

                        # Fyers TBT strictly streams NSE Equity (CM) and NFO (Futures & Options).
                        # MCX is not on TBT. Silence watchdog must check active NSE/NFO trading hours
                        # so pre-market (09:00-09:15 IST) does not trigger false packet freeze alarms.
                        is_active_market = is_market_open("NFO") or is_market_open("NSE")
                    except Exception:
                        is_active_market = False

                    worker_last_pkt = max(
                        (
                            float(getattr(w, "last_packet_at", 0.0) or 0.0)
                            for w in self._workers
                            if getattr(w, "connected", False)
                        ),
                        default=0.0,
                    )
                    last_conn_ts = max(
                        (
                            float(getattr(w, "last_connected_at", 0.0) or 0.0)
                            for w in self._workers
                            if getattr(w, "connected", False)
                        ),
                        default=0.0,
                    )
                    last_activity = max(
                        self._last_packet_time,
                        getattr(self, "_last_heartbeat_at", 0.0),
                        worker_last_pkt,
                        last_conn_ts,
                    )
                    if is_active_market and len(self._subscribed) > 0 and last_activity > 0:
                        now_wd = time.time()
                        silence_duration = now_wd - last_activity
                        per_worker_limit = max(90.0, float(self._silence_watchdog_threshold) * 1.5)
                        stale_workers = [
                            w
                            for w in self._workers
                            if getattr(w, "connected", False)
                            and getattr(w, "subscribed", None)
                            and float(getattr(w, "last_packet_at", 0.0) or 0.0) > 0
                            and (now_wd - float(getattr(w, "last_packet_at", 0.0) or 0.0))
                            > per_worker_limit
                        ]
                        if silence_duration > self._silence_watchdog_threshold or stale_workers:
                            connected_workers = [
                                w for w in self._workers if getattr(w, "connected", False)
                            ]
                            partial_freeze = bool(
                                stale_workers
                                and len(stale_workers) < len(connected_workers)
                                and silence_duration <= self._silence_watchdog_threshold
                            )
                            now_reset = time.time()
                            last_429_ts = float(getattr(self, "_last_429_ts", 0.0) or 0.0)
                            last_reconn_ts = float(
                                getattr(self, "_last_force_reconnect_at", 0.0) or 0.0
                            )
                            reconn_cooldown = min(
                                600.0,
                                90.0
                                * (
                                    2
                                    ** min(
                                        int(getattr(self, "_consecutive_silence_reconnects", 0)), 3
                                    )
                                ),
                            )
                            if (now_reset - last_429_ts) < 180.0:
                                logger.debug(
                                    f"[TbtManager] SILENCE WATCHDOG deferred during 429 cooldown ({now_reset - last_429_ts:.1f}s < 180s)"
                                )
                            elif partial_freeze:
                                logger.warning(
                                    f"[TbtManager] SILENCE WATCHDOG: Recycling {len(stale_workers)}/{len(connected_workers)} "
                                    f"stalled TBT worker(s) ({[w.worker_id for w in stale_workers]}) while preserving live sibling sockets."
                                )
                                for w_stale in stale_workers:
                                    if now_reset < float(
                                        getattr(w_stale, "degraded_until", 0.0) or 0.0
                                    ):
                                        continue
                                    w_stale.last_packet_at = now_reset
                                    w_stale.degraded_until = max(
                                        float(getattr(w_stale, "degraded_until", 0.0) or 0.0),
                                        now_reset + 15.0,
                                    )
                                    try:
                                        w_stale.close()
                                    except Exception as e_w_close:
                                        logger.debug(
                                            f"[TbtManager] Stale worker close suppressed: {e_w_close}"
                                        )
                            elif (now_reset - last_reconn_ts) >= reconn_cooldown:
                                ws_l2_alive = False
                                try:
                                    from market.websocket import ws_manager as _l2_ws

                                    _l2_last_pkt = float(
                                        getattr(_l2_ws, "_last_packet_at", 0.0)
                                        or getattr(_l2_ws, "last_tick_at", 0.0)
                                        or 0.0
                                    )
                                    ws_l2_alive = bool(
                                        getattr(_l2_ws, "connected", False)
                                        and _l2_last_pkt > 0.0
                                        and (now_reset - _l2_last_pkt) <= 30.0
                                    )
                                except Exception:
                                    ws_l2_alive = False
                                is_post_cash_close = False
                                try:
                                    from datetime import datetime as _dt_wd
                                    from config.constants import IST as _IST_WD
                                    from market.rule_schedule import cash_continuous_close

                                    _now_ist = _dt_wd.now(_IST_WD)
                                    is_post_cash_close = _now_ist.time() >= cash_continuous_close(
                                        _now_ist.date(), cas_eligible=False
                                    )
                                except Exception as exc_pcc:
                                    logger.debug(
                                        f"[TbtManager] Post-cash-close check skipped: {exc_pcc}"
                                    )
                                    is_post_cash_close = False
                                if (
                                    ws_l2_alive
                                    and not stale_workers
                                    and (
                                        is_post_cash_close
                                        or getattr(self, "_consecutive_silence_reconnects", 0) >= 1
                                    )
                                ):
                                    self._last_heartbeat_at = now_reset
                                    self._last_force_reconnect_at = now_reset
                                    logger.debug(
                                        "[TbtManager] SILENCE WATCHDOG: L2 DataSocket live; skipping redundant multi-socket tear-down during backoff (cooldown=%.0fs).",
                                        reconn_cooldown,
                                    )
                                else:
                                    logger.warning(
                                        f"[TbtManager] SILENCE WATCHDOG: Packet freeze detected "
                                        f"(global={silence_duration:.1f}s, stale_workers={len(stale_workers)} > {per_worker_limit:.0f}s) "
                                        f"across {len(self._subscribed)} active subscriptions during market hours. Initiating self-healing reconnect."
                                    )
                                    self._last_packet_time = now_reset  # Reset to prevent storm
                                    self._last_heartbeat_at = now_reset
                                    self._last_force_reconnect_at = now_reset
                                    self._consecutive_silence_reconnects = (
                                        int(getattr(self, "_consecutive_silence_reconnects", 0)) + 1
                                    )
                                    for w_stale in stale_workers:
                                        w_stale.last_packet_at = now_reset
                                    self.force_reconnect()

                # 5. Connection Pool Sentinel: recover disconnected or backoff-expired workers strictly during EQUITY_NFO
                active_session = get_market_session()
                if active_session == "EQUITY_NFO":
                    now_w = time.time()
                    entitled = self._eval_multi_socket_entitled()
                    try:
                        from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                        _allowed_w5 = get_fyers_ws_arbiter().allowed_tbt_workers()
                    except Exception:
                        _allowed_w5 = 3
                    for w in self._workers:
                        if (not entitled and w.worker_id > 0) or (w.worker_id >= _allowed_w5):
                            continue
                        if (
                            not w.connected
                            and now_w >= w.degraded_until
                            and w.status in ("DISCONNECTED", "DEGRADED_429")
                            and self._connect_worker_staggered(w, now=now_w)
                        ):
                            logger.debug(
                                f"[TbtManager] Pool sentinel reconnecting worker {w.worker_id} (status={w.status})"
                            )
                            break
                else:
                    self._enter_standby_mode(session=active_session)

            except Exception as e:
                logger.debug(f"[TbtManager] Guardian loop pass error: {e}")

            # Sleep 15s or until stop_event is set
            self._stop_event.wait(timeout=15.0)
        logger.info("[TbtManager] Autonomous session & strike guardian stopped")

    def _connect_worker_staggered(
        self,
        worker: TbtSocketWorker,
        *,
        now: Optional[float] = None,
        min_stagger_sec: float = 6.0,
    ) -> bool:
        """Attempt a worker connect only when global 429 cooldown and inter-worker stagger permit."""
        now_ts = time.time() if now is None else float(now)
        if now_ts < getattr(self, "_global_429_until", 0.0):
            return False
        if now_ts < float(getattr(worker, "degraded_until", 0.0) or 0.0):
            return False
        if worker.worker_id > 0 and self._workers and self._workers[0].status == "DEGRADED_429":
            return False
        if (now_ts - getattr(self, "_last_connect_attempt_at", 0.0)) < float(min_stagger_sec):
            return False
        self._last_connect_attempt_at = now_ts
        worker.connect()
        return True

    def force_reconnect(self) -> None:
        """Forcefully cycles the WebSocket workers to self-heal from silent socket death / packet freezing."""
        logger.warning("[TbtManager] Executing forced multi-socket pool reconnect sequence...")
        self._reconnect_count += 1
        prev_strikes = max(
            (int(getattr(w, "_consecutive_429", 0) or 0) for w in self._workers),
            default=int(getattr(self, "_global_429_strikes", 0) or 0),
        )
        prev_deg_until = max(
            (float(getattr(w, "degraded_until", 0.0) or 0.0) for w in self._workers),
            default=float(getattr(self, "_global_429_until", 0.0) or 0.0),
        )
        self._global_429_strikes = max(
            int(getattr(self, "_global_429_strikes", 0) or 0), prev_strikes
        )
        self._global_429_until = max(
            float(getattr(self, "_global_429_until", 0.0) or 0.0), prev_deg_until
        )
        for w in self._workers:
            try:
                w.close()
            except Exception as e:
                logger.debug(f"[TbtManager] worker close suppressed: {e}")
        self._workers = []
        self._connected = False
        self._thread = threading.Thread(target=self._connect, daemon=True)
        self._thread.start()

    def _connect(self) -> None:
        """
        Connect workers in the multi-socket pool with staggered handshakes.
        Staggering handshakes (0s, 5s, 11s) prevents Cloudflare / Fyers 429 Too Many Requests.
        """
        # Fast-path: use cached SDK check; avoids repeated ImportError overhead.
        if not _is_fyers_sdk_available():
            return

        auth_token = self._get_auth_token()
        if not auth_token:
            logger.warning("[TbtManager] Cannot connect: missing auth token")
            return

        # Ensure 3 workers exist with staggered initial readiness so guardian loops never bypass 6s/13s stagger
        if not self._workers:
            now_init_w = time.time()
            base_deg_until = max(now_init_w, float(getattr(self, "_global_429_until", 0.0) or 0.0))
            base_strikes = int(getattr(self, "_global_429_strikes", 0) or 0)
            for wid in range(3):
                worker = TbtSocketWorker(
                    worker_id=wid,
                    auth_token_getter=self._get_auth_token,
                    on_depth=self._handle_depth_update,
                    on_status=self._handle_worker_status,
                    on_heartbeat=lambda: setattr(self, "_last_heartbeat_at", time.time()),
                )
                worker._consecutive_429 = base_strikes
                worker.degraded_until = base_deg_until + (wid * 6.0)
                if base_deg_until > now_init_w:
                    worker.status = "DEGRADED_429"
                self._workers.append(worker)

        session = get_market_session()
        if session != "EQUITY_NFO":
            logger.info(
                f"[TbtManager] Market session is {session} (Fyers TBT streams NSE/NFO only). "
                "Worker pool initialized in standby mode; live socket connection will engage at market open (09:15 IST)."
            )
            return

        # Worker 0 connects only when global 429 cooldown permits
        now_c0 = time.time()
        if now_c0 >= float(getattr(self, "_global_429_until", 0.0) or 0.0):
            self._last_connect_attempt_at = now_c0
            self._workers[0].connect()
            self._ws = getattr(self._workers[0], "ws", None)

        # Helper thread to connect workers 1 and 2 with staggered delay
        def _staggered_worker_connect():
            self._multi_socket_entitled = self._eval_multi_socket_entitled()
            if not getattr(self, "_multi_socket_entitled", True):
                logger.info(
                    "[TbtManager] Multi-socket disabled by policy/plan. Operating with primary worker (5 slots)."
                )
                return
            try:
                from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                allowed_workers = get_fyers_ws_arbiter().allowed_tbt_workers()
            except Exception:
                allowed_workers = 3
            if allowed_workers >= 2 and len(self._workers) > 1 and not self._stop_event.is_set():
                time.sleep(6.0)
                if self._workers[0].status == "DEGRADED_429":
                    logger.info(
                        "[TbtManager] Primary worker rate-limited (429). Halting secondary worker connection."
                    )
                    return
                if not self._stop_event.is_set():
                    self._workers[1].connect()
            if allowed_workers >= 3 and len(self._workers) > 2 and not self._stop_event.is_set():
                time.sleep(7.0)
                if (
                    self._workers[0].status == "DEGRADED_429"
                    or self._workers[1].status == "DEGRADED_429"
                ):
                    return
                if not self._stop_event.is_set():
                    self._workers[2].connect()

        threading.Thread(
            target=_staggered_worker_connect, daemon=True, name="tbt-pool-stagger"
        ).start()

    def _handle_worker_status(self, worker_id: int, status: str) -> None:
        try:
            self._connected = any(w.connected for w in self._workers)
            if self._workers and getattr(self._workers[0], "ws", None):
                self._ws = self._workers[0].ws
            if status == "CONNECTED":
                if not self._core_grid:
                    self.refresh_grid()
                else:
                    self.sync_subscriptions()
            elif status in ("DEGRADED_429", "DISCONNECTED"):
                if status == "DEGRADED_429":
                    w_ref = (
                        self._workers[worker_id]
                        if (self._workers and worker_id < len(self._workers))
                        else None
                    )
                    w_deg = float(getattr(w_ref, "degraded_until", 0.0) or 0.0) if w_ref else 0.0
                    w_strikes = int(getattr(w_ref, "_consecutive_429", 1) or 1) if w_ref else 1
                    self._global_429_strikes = max(
                        int(getattr(self, "_global_429_strikes", 0) or 0), w_strikes
                    )
                    self._global_429_until = max(
                        float(getattr(self, "_global_429_until", 0.0) or 0.0),
                        time.time() + 30.0 if worker_id > 0 else w_deg,
                    )
                if status == "DEGRADED_429" and worker_id > 0 and self._workers:
                    # Do NOT permanently disable multi-socket on a single transient 429!
                    # Only if consecutive 429s persist (>= 5) do we place secondary workers on temporary probation
                    if (
                        self._workers[worker_id]._consecutive_429 >= 5
                        and self._multi_socket_entitled
                    ):
                        self._multi_socket_suppressed_until = time.time() + 900.0
                        self._multi_socket_entitled = False
                        logger.warning(
                            f"[TbtManager] Secondary worker {worker_id} hit repeated 429s (strike {self._workers[worker_id]._consecutive_429}). "
                            f"Multi-socket placed on temporary probation for 15m; will self-heal automatically."
                        )
                        for w in self._workers[1:]:
                            w.status = "STANDBY_SINGLE_SOCKET"
                            w.desired = []
                    else:
                        logger.info(
                            f"[TbtManager] Secondary worker {worker_id} in backoff cooldown (strike {self._workers[worker_id]._consecutive_429}). "
                            "Pool sentinel will retry connection automatically."
                        )
                # Proactively rebalance top priority slots onto remaining connected workers
                self.sync_subscriptions()
        except Exception as e:
            logger.exception(
                f"[TbtManager] Worker status handling error for worker {worker_id} ({status}): {e}"
            )

    def _handle_connect(self, *args, **kwargs) -> None:
        """Legacy callback maintained for single-socket compatibility."""
        self._connected = True
        logger.info("Fyers TBT Socket: Handshake confirmed. Synchronizing subscriptions...")
        if not self._core_grid:
            self.refresh_grid()
        else:
            self.sync_subscriptions()

    def _handle_close(self, *args, **kwargs) -> None:
        self._connected = any(w.connected for w in self._workers)
        logger.info("Fyers TBT Socket: Disconnected")

    def _handle_error(self, err, *args, **kwargs) -> None:
        logger.debug(f"Fyers TBT Socket error: {err}")

    def _handle_depth_update(self, symbol: str, depth_obj: Any) -> None:
        """Process incoming 50-depth packet from Fyers TBT socket and bridge to central quote cache."""
        try:
            self._last_packet_time = time.time()
            self._consecutive_silence_reconnects = 0
            parsed = self._parse_depth_object(symbol, depth_obj)
            with self._depth_lock:
                self._depth_cache[symbol] = parsed
                clean_sym = symbol.split(":")[-1]
                self._depth_cache[clean_sym] = parsed

            # Zero-latency L1 quote bridge: populate market.quotes cache to eliminate REST queries
            try:
                from market.quotes import _QUOTE_CACHE, _quote_cache_lock
                from brokers.base import Quote

                ltp_raw = parsed.get("ltp")
                if ltp_raw is not None and float(ltp_raw) > 0:
                    ltp_val = float(ltp_raw)
                    bids_list = parsed.get("bids", [])
                    asks_list = parsed.get("asks", [])
                    top_b = float(bids_list[0]["price"]) if bids_list else None
                    top_a = float(asks_list[0]["price"]) if asks_list else None
                    q_obj = Quote(
                        symbol=symbol,
                        last_price=ltp_val,
                        open=None,
                        high=None,
                        low=None,
                        close=None,
                        volume=0,
                        bid=top_b,
                        ask=top_a,
                        source="STREAM",
                        data_state="LIVE",
                        provider="fyers_tbt",
                    )
                    now_w = time.time()
                    with _quote_cache_lock:
                        _QUOTE_CACHE[symbol] = (now_w, q_obj)
                        _QUOTE_CACHE[clean_sym] = (now_w, q_obj)

                    # Forward genuine traded volume delta when present on TBT packet (never fabricate volume=0)
                    tbt_raw_vol = int(
                        getattr(depth_obj, "volume", 0)
                        or getattr(depth_obj, "vol_traded_today", 0)
                        or 0
                    )
                    if tbt_raw_vol > 0:
                        last_v_map = getattr(self, "_tbt_last_vol", None)
                        if last_v_map is None:
                            self._tbt_last_vol = {}
                            last_v_map = self._tbt_last_vol
                        prev_tbt_v = last_v_map.get(symbol, 0)
                        delta_tbt_v = (
                            (tbt_raw_vol - prev_tbt_v)
                            if (prev_tbt_v > 0 and tbt_raw_vol >= prev_tbt_v)
                            else 0
                        )
                        last_v_map[symbol] = tbt_raw_vol
                        if delta_tbt_v > 0:
                            from market.order_book import get_depth_book
                            from engine.market_matrix import get_market_matrix

                            get_depth_book(clean_sym, max_depth=50).record_tick(
                                price=ltp_val,
                                volume=delta_tbt_v,
                                timestamp=now_w,
                                best_bid=top_b,
                                best_ask=top_a,
                            )
                            get_market_matrix().candle_weaver.on_tick(
                                symbol=clean_sym,
                                ltp=ltp_val,
                                day_volume=tbt_raw_vol,
                                tick_ts=now_w,
                                best_bid=top_b or 0.0,
                                best_ask=top_a or 0.0,
                                delta_vol_override=delta_tbt_v,
                            )
            except Exception as e_suppressed:
                logger.debug(
                    f"[market.fyers_tbt_manager] Non-fatal exception suppressed: {e_suppressed}"
                )

            # High-Frequency L3 Order Book Bridge: populate central BisectDepthBook up to 50 levels
            try:
                from market.order_book import get_depth_book

                b_list = parsed.get("bids", [])
                a_list = parsed.get("asks", [])
                if b_list or a_list:
                    get_depth_book(clean_sym or symbol, max_depth=50).batch_update(b_list, a_list)
                    # Throttled archival of live 50-depth top-of-book & microstate to TickWarehouse
                    if (
                        os.environ.get("CHANAKYA_TESTING") != "1"
                        and "PYTEST_CURRENT_TEST" not in os.environ
                    ):
                        now_arch = time.time()
                        last_arch = getattr(self, "_tbt_archive_ts", None)
                        if last_arch is None:
                            self._tbt_archive_ts = {}
                            last_arch = self._tbt_archive_ts
                        if (now_arch - last_arch.get(symbol, 0.0)) >= 1.0:
                            last_arch[symbol] = now_arch
                            from engine.tick_warehouse import get_tick_warehouse

                            top_b_px = float(b_list[0]["price"]) if b_list else 0.0
                            top_a_px = float(a_list[0]["price"]) if a_list else 0.0
                            top_b_qty = int(b_list[0].get("qty", 0) or 0) if b_list else 0
                            top_a_qty = int(a_list[0].get("qty", 0) or 0) if a_list else 0
                            get_tick_warehouse().record_tick_async(
                                symbol=symbol,
                                ltp=float(parsed.get("ltp") or 0.0),
                                bid=top_b_px,
                                ask=top_a_px,
                                bid_qty=top_b_qty,
                                ask_qty=top_a_qty,
                                volume=0,
                                flag="TBT_L2",
                                timestamp_ms=int(now_arch * 1000),
                            )
            except Exception as e_suppressed:
                logger.debug(
                    f"[market.fyers_tbt_manager] BisectDepthBook bridge suppressed: {e_suppressed}"
                )

            for cb in self._callbacks:
                try:
                    cb(symbol, parsed)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[market.fyers_tbt_manager] Non-fatal exception suppressed: {e_suppressed}"
                    )
        except Exception as e:
            logger.debug(f"Error parsing 50-depth packet for {symbol}: {e}")

    def _parse_depth_object(self, symbol: str, depth: Any) -> dict[str, Any]:
        """Convert SDK Depth protobuf object to structured institutional dict."""
        bid_prices = list(getattr(depth, "bidprice", []))
        ask_prices = list(getattr(depth, "askprice", []))
        bid_qtys = list(getattr(depth, "bidqty", []))
        ask_qtys = list(getattr(depth, "askqty", []))
        bid_orders = list(getattr(depth, "bidordn", []))
        ask_orders = list(getattr(depth, "askordn", []))

        bids = []
        asks = []
        tot_bid_q = 0
        tot_ask_q = 0

        for i in range(min(50, len(bid_prices))):
            bp = float(bid_prices[i] or 0.0)
            bq = int(bid_qtys[i] or 0)
            bo = int(bid_orders[i] or 0)
            if bp > 0 and bq > 0:
                bids.append({"level": i + 1, "price": bp, "qty": bq, "orders": bo})
                tot_bid_q += bq

        for i in range(min(50, len(ask_prices))):
            ap = float(ask_prices[i] or 0.0)
            aq = int(ask_qtys[i] or 0)
            ao = int(ask_orders[i] or 0)
            if ap > 0 and aq > 0:
                asks.append({"level": i + 1, "price": ap, "qty": aq, "orders": ao})
                tot_ask_q += aq

        tbq = int(getattr(depth, "tbq", tot_bid_q) or tot_bid_q)
        tsq = int(getattr(depth, "tsq", tot_ask_q) or tot_ask_q)

        # 50-level Order Book Imbalance ratio [-1.0 to +1.0]
        denom = tbq + tsq
        obi_50 = round((tbq - tsq) / max(1, denom), 4) if denom > 0 else 0.0

        # Book Density Score: active populated levels out of 100 total slots
        active_slots = len(bids) + len(asks)
        density_score = round((active_slots / 100.0) * 100, 1)

        # Institutional Multi-Factor Order Book Wall Classification:
        # Evaluated across 4 orthogonal dimensions:
        #   1. Book Share Dominance (>= 12% of total depth on that side)
        #   2. Multi-Order Clustering (orders >= 2 confirms structural consensus vs 1-order spoof)
        #   3. Capital Commitment (notional turnover & instrument-calibrated minimum volume)
        #   4. Auction Proximity (levels 3 to 25 within actionable execution horizon)
        is_commodity_sym = symbol.startswith("MCX:") or any(
            c in symbol.upper()
            for c in ("CRUDE", "NATURAL", "GOLD", "SILVER", "COPPER", "ZINC", "ALUMINIUM")
        )
        min_wall_qty = 10 if is_commodity_sym else 2500

        avg_bid_q = (tot_bid_q / max(1, len(bids))) if bids else 0
        avg_ask_q = (tot_ask_q / max(1, len(asks))) if asks else 0

        # Read genuine trade price if present; never assume top bid is last-traded price
        explicit_ltp = (
            getattr(depth, "ltp", None)
            or getattr(depth, "last_price", None)
            or getattr(depth, "last_traded_price", None)
        )
        ltp = float(explicit_ltp) if explicit_ltp is not None and float(explicit_ltp) > 0 else None
        ref_px = (
            ltp
            if ltp is not None
            else (bids[0]["price"] if bids else (asks[0]["price"] if asks else 0.0))
        )

        def _classify_wall(
            row: dict[str, Any], tot_q: int, avg_q: float
        ) -> Optional[dict[str, Any]]:
            lvl = row["level"]
            # Exclude level 1-2 spread flicker / top-of-book oscillation
            if lvl <= 2:
                return None
            qty = row["qty"]
            price = row["price"]
            orders = row.get("orders", 1)

            book_share_pct = round((qty / max(1, tot_q)) * 100, 2)
            multiple_of_avg = round(qty / max(1.0, avg_q), 2)
            notional = round(qty * price, 2)
            dist_pct = (
                round(abs(price - ref_px) / max(0.01, ref_px) * 100, 3) if ref_px > 0 else 0.0
            )

            # Must satisfy minimum volume or 2.5x multiple with at least 8% book share
            if (qty < max(min_wall_qty, avg_q * 2.5)) and book_share_pct < 8.0:
                return None
            if multiple_of_avg < 2.5 and qty < min_wall_qty:
                return None

            # Institutional Strength Hierarchy:
            # FORTRESS: Massive book dominance (>= 20% share) or heavy clustered institutional iceberg (orders >= 2 and >= 15% share)
            if (book_share_pct >= 20.0 and multiple_of_avg >= 4.0) or (
                orders >= 2 and book_share_pct >= 15.0 and multiple_of_avg >= 3.5
            ):
                strength = "FORTRESS"
            # STRONG: Dominates book (>= 12% share) and >= 3.0x average
            elif (book_share_pct >= 12.0 and multiple_of_avg >= 3.0) or (
                multiple_of_avg >= 3.0 and qty >= min_wall_qty
            ):
                strength = "STRONG"
            else:
                strength = "MODERATE"

            return {
                "level": lvl,
                "price": price,
                "qty": qty,
                "orders": orders,
                "book_share_pct": book_share_pct,
                "multiple_of_avg": multiple_of_avg,
                "notional_value": notional,
                "strength": strength,
                "distance_pct": dist_pct,
            }

        bid_walls = []
        for b in bids:
            w = _classify_wall(b, tot_bid_q, avg_bid_q)
            if w:
                bid_walls.append(w)

        ask_walls = []
        for a in asks:
            w = _classify_wall(a, tot_ask_q, avg_ask_q)
            if w:
                ask_walls.append(w)

        # Sort walls by structural significance: highest quantity & book share first
        bid_walls.sort(key=lambda x: (x["book_share_pct"], x["qty"]), reverse=True)
        ask_walls.sort(key=lambda x: (x["book_share_pct"], x["qty"]), reverse=True)

        strongest_bid_wall = bid_walls[0] if bid_walls else None
        strongest_ask_wall = ask_walls[0] if ask_walls else None

        spread = round(asks[0]["price"] - bids[0]["price"], 2) if bids and asks else 0.0
        micro_price = (
            round(
                (bids[0]["price"] * asks[0]["qty"] + asks[0]["price"] * bids[0]["qty"])
                / max(1, bids[0]["qty"] + asks[0]["qty"]),
                4,
            )
            if bids and asks
            else (ltp or ref_px)
        )

        # Update O(1) rolling tick buffer for micro-price tracking
        buf = self._tick_buffers.setdefault(symbol, RollingTickBuffer(capacity=1000))
        if micro_price and micro_price > 0:
            buf.append(micro_price, max(1, tbq + tsq))

        rolling_vwap = round(buf.vwap, 4) if buf.count > 0 else (micro_price or 0.0)
        rolling_vol = round(buf.std_dev, 4) if buf.count > 1 else 0.0

        # Micro-Price Skew in Basis Points (bps)
        micro_price_skew_bps = (
            round(((micro_price - ref_px) / max(0.01, ref_px)) * 10000.0, 2)
            if ref_px > 0 and micro_price is not None
            else 0.0
        )
        flow_posture = (
            "BULLISH_PRESSURE"
            if micro_price_skew_bps >= 0.25
            else ("BEARISH_PRESSURE" if micro_price_skew_bps <= -0.25 else "BALANCED")
        )

        # Audit wall durability, resting absorption, and fleeing/spoof behavior
        wall_audit = self._audit_wall_durability(
            symbol, ref_px, bid_walls, ask_walls, bids=bids, asks=asks
        )

        return {
            "symbol": symbol,
            "status": "LIVE",
            "timestamp": getattr(depth, "timestamp", int(time.time())),
            "received_at": time.time(),
            "ltp": ltp,
            "micro_price": micro_price,
            "micro_price_skew_bps": micro_price_skew_bps,
            "order_flow_posture": flow_posture,
            "fleeing_bid_wall_detected": wall_audit["fleeing_bid_wall_detected"],
            "fleeing_ask_wall_detected": wall_audit["fleeing_ask_wall_detected"],
            "fortress_bid_wall_confirmed": wall_audit["fortress_bid_wall_confirmed"],
            "fortress_ask_wall_confirmed": wall_audit["fortress_ask_wall_confirmed"],
            "spoof_trap_warning": wall_audit["spoof_trap_warning"],
            "absorption_note": wall_audit["absorption_note"],
            "rolling_tick_vwap": rolling_vwap,
            "rolling_tick_volatility": rolling_vol,
            "spread": spread,
            "tbq": tbq,
            "tsq": tsq,
            "obi_50": obi_50,
            "density_score": density_score,
            "bids_count": len(bids),
            "asks_count": len(asks),
            "bids": bids,
            "asks": asks,
            "bid_walls": bid_walls,
            "ask_walls": ask_walls,
            "strongest_bid_wall": strongest_bid_wall,
            "strongest_ask_wall": strongest_ask_wall,
            "has_bid_wall": len(bid_walls) > 0,
            "has_ask_wall": len(ask_walls) > 0,
        }

    def _audit_wall_durability(
        self,
        symbol: str,
        ltp: float,
        bid_walls: list[dict[str, Any]],
        ask_walls: list[dict[str, Any]],
        bids: Optional[list[dict[str, Any]]] = None,
        asks: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """
        Audits wall duration, resting absorption, and fleeing/spoof behavior.
        Detects Phantom Walls (bluffs that cancel as spot approaches) vs Fortress Absorption.
        """
        now = time.time()
        state = self._wall_history.setdefault(
            symbol,
            {
                "active_walls": {},  # key: f"{side}:{price}" -> dict
                "recent_fleeing": [],  # list of recent fleeing events
            },
        )
        sym_u = str(symbol or "").upper()
        # Adaptive spoof threshold scaled by empirical resting level depth (p90 * 2.0) and lot size
        level_qtys = sorted(
            int(r.get("qty", 0) or r.get("quantity", 0) or 0)
            for r in ((bids or [])[:25] + (asks or [])[:25])
            if int(r.get("qty", 0) or r.get("quantity", 0) or 0) > 0
        )
        lot_floor = 1000
        try:
            from market.instruments import get_lot_size

            lot_sz = int(get_lot_size(sym_u) or 0)
            if lot_sz > 1:
                lot_floor = lot_sz * (35 if "FUT" in sym_u else 15)
        except Exception:
            lot_floor = 2500 if "FUT" in sym_u else 1500
        if level_qtys:
            med_q = level_qtys[len(level_qtys) // 2]
            prev_ema = float(state.get("ema_wall_floor") or med_q * 2.5)
            ema_floor = 0.85 * prev_ema + 0.15 * (med_q * 2.5)
            state["ema_wall_floor"] = ema_floor
            spoof_min_qty = max(lot_floor, int(round(ema_floor)))
        else:
            spoof_min_qty = max(lot_floor, int(state.get("ema_wall_floor") or lot_floor))
        top2_bid_floor = (
            min(float(r["price"]) for r in (bids or [])[:2] if float(r.get("price", 0) or 0) > 0)
            if bids
            else None
        )
        top2_ask_ceil = (
            max(float(r["price"]) for r in (asks or [])[:2] if float(r.get("price", 0) or 0) > 0)
            if asks
            else None
        )

        active = state["active_walls"]
        current_keys = set()

        for w in bid_walls:
            p = round(float(w["price"]), 2)
            k = f"BID:{p:.2f}"
            current_keys.add(k)
            q = int(w["qty"])
            dist = float(w.get("distance_pct", 0.0))
            st = str(w.get("strength", "MODERATE"))
            if k in active:
                rec = active[k]
                rec["last_seen"] = now
                rec["last_qty"] = q
                if q > rec["peak_qty"]:
                    rec["peak_qty"] = q
                rec["distance_pct"] = dist
                rec["duration"] = round(now - rec["first_seen"], 2)
                rec["strength"] = st
            else:
                active[k] = {
                    "side": "BID",
                    "price": p,
                    "first_seen": now,
                    "last_seen": now,
                    "peak_qty": q,
                    "last_qty": q,
                    "distance_pct": dist,
                    "duration": 0.0,
                    "strength": st,
                }

        for w in ask_walls:
            p = round(float(w["price"]), 2)
            k = f"ASK:{p:.2f}"
            current_keys.add(k)
            q = int(w["qty"])
            dist = float(w.get("distance_pct", 0.0))
            st = str(w.get("strength", "MODERATE"))
            if k in active:
                rec = active[k]
                rec["last_seen"] = now
                rec["last_qty"] = q
                if q > rec["peak_qty"]:
                    rec["peak_qty"] = q
                rec["distance_pct"] = dist
                rec["duration"] = round(now - rec["first_seen"], 2)
                rec["strength"] = st
            else:
                active[k] = {
                    "side": "ASK",
                    "price": p,
                    "first_seen": now,
                    "last_seen": now,
                    "peak_qty": q,
                    "last_qty": q,
                    "distance_pct": dist,
                    "duration": 0.0,
                    "strength": st,
                }

        # Check for walls that just disappeared (potential fleeing / spoof)
        disappeared_keys = [k for k in list(active.keys()) if k not in current_keys]
        for k in disappeared_keys:
            rec = active[k]
            w_side = rec.get("side", "")
            w_price = float(rec.get("price", 0.0) or 0.0)
            # If a level-3+ wall stepped up into levels 1-2 (excluded by _classify_wall),
            # it moved toward top-of-book rather than fleeing backward.
            promoted_to_top2 = (
                w_side == "BID" and top2_bid_floor is not None and w_price >= top2_bid_floor
            ) or (w_side == "ASK" and top2_ask_ceil is not None and w_price <= top2_ask_ceil)
            # If the disappeared wall had substantial institutional size and was near spot (<= 0.15%), it's a fleeing wall
            if (
                not promoted_to_top2
                and rec["peak_qty"] >= spoof_min_qty
                and rec.get("distance_pct", 1.0) <= 0.15
            ):
                flee_evt = {
                    "side": rec["side"],
                    "price": rec["price"],
                    "qty": rec["peak_qty"],
                    "timestamp": now,
                    "duration": rec.get("duration", 0.0),
                }
                state["recent_fleeing"].append(flee_evt)
                logger.info(
                    f"[TbtManager] SPOOF DETECTED on {symbol}: {rec['side']} wall of {rec['peak_qty']:,} @ ₹{rec['price']} fled at distance {rec.get('distance_pct', 0):.2f}%"
                )
            del active[k]

        # Prune events older than 45s
        state["recent_fleeing"] = [
            e for e in state["recent_fleeing"] if (now - e["timestamp"]) <= 45.0
        ]

        # Identify confirmed fortress walls (persisting >= 15.0s with fortress/strong conviction)
        top_fortress_bid = next(
            (
                rec
                for rec in active.values()
                if rec["side"] == "BID"
                and rec.get("duration", 0.0) >= 15.0
                and rec.get("strength") in ("FORTRESS", "STRONG")
            ),
            None,
        )
        top_fortress_ask = next(
            (
                rec
                for rec in active.values()
                if rec["side"] == "ASK"
                and rec.get("duration", 0.0) >= 15.0
                and rec.get("strength") in ("FORTRESS", "STRONG")
            ),
            None,
        )
        fortress_bid = top_fortress_bid is not None
        fortress_ask = top_fortress_ask is not None

        # Evaluate fleeing / spoof alerts
        fleeing_bid = any(e["side"] == "BID" for e in state["recent_fleeing"])
        fleeing_ask = any(e["side"] == "ASK" for e in state["recent_fleeing"])
        recent_fleeing_evt = state["recent_fleeing"][-1] if state["recent_fleeing"] else None

        spoof_warning = None
        if fleeing_bid:
            spoof_warning = (
                "BID_SPOOF_RUGPULL_RISK: Substantial resting bid wall fled as price approached"
            )
        elif fleeing_ask:
            spoof_warning = (
                "ASK_SPOOF_BEARTRAP_RISK: Substantial resting ask wall fled as price approached"
            )

        absorption_note = None
        if fortress_bid:
            absorption_note = (
                "FORTRESS_BID_ABSORPTION: Resting institutional bid floor holding >15s"
            )
        elif fortress_ask:
            absorption_note = (
                "FORTRESS_ASK_ABSORPTION: Resting institutional ask ceiling holding >15s"
            )

        return {
            "fleeing_bid_wall_detected": fleeing_bid,
            "fleeing_ask_wall_detected": fleeing_ask,
            "fortress_bid_wall_confirmed": fortress_bid,
            "fortress_ask_wall_confirmed": fortress_ask,
            "recent_fleeing_count": len(state["recent_fleeing"]),
            "spoof_trap_warning": spoof_warning,
            "absorption_note": absorption_note,
            "active_fortress_bid": top_fortress_bid,
            "active_fortress_ask": top_fortress_ask,
            "recent_fleeing_event": recent_fleeing_evt,
        }

    def refresh_grid(self, session: Optional[str] = None) -> None:
        """Populate the core grid and today's expiry symbols based on active market session and primary focus."""
        with self._slots_lock:
            from market.instruments import STANDARD_LOT_SIZES

            if session and session != "AUTO":
                target_session = session
            elif self._primary_focus_index and (
                self._primary_focus_index
                in (
                    "NIFTY",
                    "BANKNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "FINNIFTY",
                )
                or self._primary_focus_index in STANDARD_LOT_SIZES
            ):
                target_session = "EQUITY_NFO"
            elif getattr(self, "_current_session", "AUTO") not in ("AUTO", None):
                target_session = self._current_session
            else:
                target_session = get_market_session()

            core, todays = get_default_core_grid(
                target_session, primary_focus=self._primary_focus_index
            )
            self._core_grid = core
            self._todays_expiry = todays
            self._current_session = target_session
            logger.info(
                f"[TbtManager] Refreshed TBT grid for session '{self._current_session}' (Focus={self._primary_focus_index}): "
                f"Core ({len(self._core_grid)})={self._core_grid}, Expiry ({len(self._todays_expiry)})={self._todays_expiry}"
            )
            self.sync_subscriptions()

    def set_primary_focus(
        self, index_name: Optional[str] = None, session: Optional[str] = None
    ) -> None:
        """
        Dynamically designate a primary focus underlying (Index or single-stock F&O like 'RELIANCE', 'TCS').
        Expands core grid with ATM CE/PE and ATM +/- 1 wings by borrowing elastically from the scout pool.
        Pass None to return to balanced multi-index coverage.
        """
        with self._slots_lock:
            self._primary_focus_index = (
                index_name.upper()
                .replace("NSE:", "")
                .replace("BSE:", "")
                .replace("-EQ", "")
                .strip()
                if index_name
                else None
            )
            logger.info(f"[TbtManager] Primary focus set to: {self._primary_focus_index}")
            from market.instruments import STANDARD_LOT_SIZES

            is_equity_focus = bool(
                self._primary_focus_index
                and (
                    self._primary_focus_index
                    in ("NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX", "FINNIFTY")
                    or self._primary_focus_index in STANDARD_LOT_SIZES
                )
            )
            target_session = session or ("EQUITY_NFO" if is_equity_focus else self._current_session)
            self.refresh_grid(session=target_session)

    def revolve_atm_strikes(self, force: bool = False) -> bool:
        """
        Check underlying spot prices for NIFTY, BANKNIFTY, MIDCPNIFTY, and SENSEX (plus focused stock).
        If spot has drifted by >= 1 strike step, automatically rotate stale ATM contracts
        out of TBT depth and subscribe the newly active ATM strikes.
        Returns True if grid was revolved, False otherwise.
        """
        try:
            from market.quotes import get_ltp
        except Exception:
            return False

        if self._current_session not in ("EQUITY_NFO", "OFF_MARKET"):
            if not (self._primary_focus_index or self._last_atm_strikes):
                return False

        index_configs = {
            "NIFTY": ("NSE:NIFTY50-INDEX", 50),
            "BANKNIFTY": ("NSE:NIFTYBANK-INDEX", 100),
            "FINNIFTY": ("NSE:FINNIFTY-INDEX", 50),
            "MIDCPNIFTY": ("NSE:MIDCPNIFTY-INDEX", 25),
            "SENSEX": ("BSE:SENSEX-INDEX", 100),
            "BANKEX": ("BSE:BANKEX-INDEX", 100),
        }
        if self._primary_focus_index and self._primary_focus_index not in index_configs:
            from market.indices import INDEX_INSTRUMENTS
            from market.instruments import STANDARD_LOT_SIZES
            from engine.strike_revolver import get_strike_step_for_symbol

            focus_u = str(self._primary_focus_index).upper().strip()
            if focus_u in INDEX_INSTRUMENTS:
                stk_spot_sym = INDEX_INSTRUMENTS[focus_u]
                stk_ltp = get_ltp(stk_spot_sym) or get_ltp(focus_u)
                if stk_ltp and float(stk_ltp) > 0:
                    stk_step = int(get_strike_step_for_symbol(focus_u, spot=float(stk_ltp)))
                    index_configs[focus_u] = (stk_spot_sym, stk_step)
            elif focus_u in STANDARD_LOT_SIZES:
                stk_spot_sym = f"NSE:{focus_u}-EQ"
                stk_ltp = get_ltp(stk_spot_sym) or get_ltp(focus_u)
                if stk_ltp and float(stk_ltp) > 0:
                    stk_step = int(get_strike_step_for_symbol(focus_u, spot=float(stk_ltp)))
                    index_configs[focus_u] = (stk_spot_sym, stk_step)

        revolved = False
        new_atm_map: dict[str, int] = {}

        for idx, (spot_sym, step) in index_configs.items():
            ltp = get_ltp(spot_sym) or get_ltp(idx)
            if ltp and ltp > 0:
                prev_atm = self._last_atm_strikes.get(idx)
                if prev_atm is None:
                    current_atm = int(round(ltp / float(step)) * step)
                    new_atm_map[idx] = current_atm
                    revolved = True
                else:
                    # 15% Strike Deadband (Hysteresis): prevents thrashing when spot oscillates near boundary
                    deadband = 0.15 * step
                    threshold = (0.5 * step) + deadband
                    if abs(ltp - prev_atm) >= threshold:
                        current_atm = int(round(ltp / float(step)) * step)
                        if current_atm != prev_atm:
                            new_atm_map[idx] = current_atm
                            revolved = True
                    else:
                        new_atm_map[idx] = prev_atm

        if force or (revolved and new_atm_map):
            with self._slots_lock:
                self._last_atm_strikes.update(new_atm_map)
                target_session = (
                    self._current_session if self._current_session != "AUTO" else "EQUITY_NFO"
                )
                self.refresh_grid(session=target_session)
                logger.info(
                    f"[TbtManager] Revolved ATM strikes due to spot drift: {self._last_atm_strikes}"
                )
            return True

        return False

    def switch_session(self, session_name: str) -> None:
        """
        Manually or automatically transition market session.
        E.g. 'EQUITY_NFO' at 09:15 IST -> 'COMMODITY_CDS' at 15:30 IST.
        Cleanses stale scouts and resets ATM strike caches for seamless morning switchover.
        """
        logger.info(
            f"[TbtManager] Switching TBT session from '{self._current_session}' to '{session_name}'"
        )
        with self._slots_lock:
            if session_name == "EQUITY_NFO":
                # If workers are in standby (not connected) and we have an auth token, engage connection
                if (
                    self._workers
                    and not any(w.connected for w in self._workers)
                    and self._access_token
                ):
                    self._thread = threading.Thread(target=self._connect, daemon=True)
                    self._thread.start()

                # Morning Handover (09:15 IST): Evict all commodity/currency scouts
                # to liberate all 15 slots for daytime index options & equity scouts.
                to_evict = [
                    s
                    for s in self._scout
                    if s.startswith("MCX:")
                    or "USDINR" in s
                    or any(
                        c in s
                        for c in (
                            "CRUDE",
                            "NATURAL",
                            "GOLD",
                            "SILVER",
                            "COPPER",
                            "ZINC",
                            "ALUMINIUM",
                        )
                    )
                ]
                for s in to_evict:
                    del self._scout[s]
                if to_evict:
                    logger.info(
                        f"[TbtManager] Liberated {len(to_evict)} evening commodity slots for morning equity open: {to_evict}"
                    )
                # Reset ATM strike cache and primary focus for fresh morning index open
                self._last_atm_strikes.clear()
                self._primary_focus_index = None

            elif session_name == "COMMODITY_CDS":
                # Evening Handover: Flush daytime equity/NFO scouts ONLY; preserve active/overnight exposures in _in_flight
                evicted_count = len(self._scout)
                self._scout.clear()
                self._last_atm_strikes.clear()
                self._primary_focus_index = None
                if evicted_count > 0:
                    logger.info(
                        f"[TbtManager] Evicted {evicted_count} closed daytime equity/NFO scouts for evening commodity session (retained {len(self._in_flight)} active exposures)"
                    )

        # Refresh TBT's own 15-slot grid immediately, then run DataSocket L1 seeding/cleanse outside _slots_lock
        self.refresh_grid(session=session_name)
        if session_name != "EQUITY_NFO":
            self._enter_standby_mode(session=session_name)
        if session_name == "EQUITY_NFO":
            try:
                from market.ws_subscription_manager import get_ws_subscription_manager

                threading.Thread(
                    target=get_ws_subscription_manager().seed_active_derivatives,
                    daemon=True,
                    name="tbt-seed-derivatives",
                ).start()
            except Exception as e_seed:
                logger.debug(f"[TbtManager] Morning seed derivatives notice: {e_seed}")
        elif session_name == "COMMODITY_CDS":
            try:
                from market.ws_subscription_manager import get_ws_subscription_manager

                get_ws_subscription_manager().cleanse_closed_session_derivatives()
            except Exception as e_cleanse:
                logger.debug(f"[TbtManager] L1 closed session cleanse notice: {e_cleanse}")

    def register_in_flight(self, symbol: str) -> None:
        """
        Register in-flight active position or limit order.
        Existing exposure preempts discovery up to the total provider capacity.
        """
        tradable = resolve_tradable_tbt_symbol(symbol)
        if not tradable:
            return
        with self._slots_lock:
            # In-flight active trade strictly clears any eviction cooldown
            self._evicted_cooldowns.pop(tradable, None)
            self._evicted_cooldowns.pop(symbol, None)
            if tradable not in self._in_flight:
                self._in_flight.append(tradable)
                if len(self._in_flight) > MAX_TBT_SYMBOLS:
                    logger.error(
                        "[TbtManager] TBT exposure capacity exceeded: %s registered / %s slots; excess exposure retains registration and needs alternate market-data monitoring",
                        len(self._in_flight),
                        MAX_TBT_SYMBOLS,
                    )
                logger.info(
                    f"[TbtManager] Registered Tier 1 In-Flight position: {tradable} (Total: {len(self._in_flight)})"
                )
                self.sync_subscriptions()

    def unregister_in_flight(self, symbol: str) -> None:
        """Unregister in-flight symbol once position is closed or order filled/cancelled."""
        tradable = resolve_tradable_tbt_symbol(symbol)
        with self._slots_lock:
            removed = False
            if tradable and tradable in self._in_flight:
                self._in_flight.remove(tradable)
                removed = True
            elif symbol in self._in_flight:
                self._in_flight.remove(symbol)
                removed = True
            if removed:
                logger.info(
                    f"[TbtManager] Unregistered Tier 1 In-Flight position: {tradable or symbol}"
                )
                self.sync_subscriptions()

    def sync_in_flight_with_positions(self) -> None:
        """
        Reconcile Tier 1 In-Flight slots against active live open orders & positions.
        Evicts any closed/cancelled symbols that no longer have an active position or open order.
        """
        with self._slots_lock:
            if not self._in_flight:
                return

        active_symbols: set[str] = set()
        try:
            from engine.order_lifecycle import _get_orders_pool

            pool = _get_orders_pool()
            with pool.connection() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT symbol FROM orders_ledger WHERE status = 'OPEN'"
                ).fetchall()
                for r in rows:
                    if r and r[0]:
                        active_symbols.add(str(r[0]))
        except Exception as e_suppressed:
            logger.debug(
                f"[market.fyers_tbt_manager] Non-fatal exception suppressed: {e_suppressed}"
            )

        try:
            from brokers.session import get_execution_broker

            broker = get_execution_broker()
            if broker and hasattr(broker, "get_positions"):
                for p in broker.get_positions():
                    if getattr(p, "quantity", 0) != 0:
                        active_symbols.add(str(p.symbol))
        except Exception as e_suppressed:
            logger.debug(
                f"[market.fyers_tbt_manager] Non-fatal exception suppressed: {e_suppressed}"
            )

        self.sync_in_flight_with_active_symbols(active_symbols)

    def sync_in_flight_with_active_symbols(self, active_symbols: set[str] | list[str]) -> None:
        """Evict any in-flight symbol that is not in active_symbols."""
        normalized_active = set()
        for s in active_symbols:
            t = resolve_tradable_tbt_symbol(s)
            if t:
                normalized_active.add(t)
            normalized_active.add(s)

        with self._slots_lock:
            to_remove = [s for s in self._in_flight if s not in normalized_active]
            if to_remove:
                for s in to_remove:
                    self._in_flight.remove(s)
                logger.info(
                    f"[TbtManager] Evicted {len(to_remove)} closed/dead in-flight positions: {to_remove}"
                )
                self.sync_subscriptions()

    def _get_cached_sector_scouts(self, force_refresh: bool = False) -> list[str]:
        """
        Opportunistic Sector Momentum Leaders & Heavyweights (Preemptible Elastic Slots).
        Returns up to 12 tradable F&O Stock Futures representing:
          1. Leaders from RRG LEADING & IMPROVING sectors (via analysis.sector_rotation).
          2. Top NIFTY 50 beta heavyweights (RELIANCE, HDFCBANK, ICICIBANK, INFY, TCS, LT, SBIN).
        Refreshes on a 15-minute anti-thrashing cadence (or force_refresh).
        """
        now = time.time()
        if (
            not force_refresh
            and self._sector_scouts
            and (now - self._last_sector_scouts_refresh) < self._sector_scouts_ttl
        ):
            return [s for s in self._sector_scouts if s not in self._evicted_cooldowns]

        # Only populate equity sector leaders during EQUITY_NFO / OFF_MARKET / daytime
        if self._current_session == "COMMODITY_CDS":
            return []

        sector_key_map = {
            "BANK": "banking",
            "CAPITAL_MARKETS": "capital_markets",
            "FIN_SERV": "insurance",
            "IT": "it",
            "FINTECH": "fintech_internet",
            "AUTO": "auto",
            "PHARMA": "pharma",
            "FMCG": "fmcg",
            "METAL": "metals",
            "REALTY": "realty",
            "ENERGY": "energy",
            "INFRA": "infra",
            "PSU_BANK": "banking",
        }
        # Core Index Mega-Cap Pillars: RELIANCE (~9.5% NIFTY weight) + Top Banking/IT leaders
        # These 5 titans move >40% of the entire index and must be monitored first in spare capacity
        core_market_pillars = [
            "RELIANCE",
            "HDFCBANK",
            "ICICIBANK",
            "INFY",
            "TCS",
        ]
        secondary_heavies = [
            "LT",
            "SBIN",
            "BHARTIARTL",
            "MARUTI",
            "TATASTEEL",
        ]

        candidates: list[str] = list(core_market_pillars)

        # 1. RRG Leading & Improving sector constituents
        try:
            from engine.analysis_cache import analysis_cache
            from analysis.universe import SECTOR_TAXONOMY

            # Never synchronously block under _slots_lock on uncached OHLCV downloads
            cached_rrg = analysis_cache.get_macro("sector_rrg_matrix")
            if cached_rrg and isinstance(cached_rrg, list):
                from analysis.sector_rotation import get_sector_rrg_matrix

                rrg = get_sector_rrg_matrix(use_cache=True)
            else:
                rrg = []
            leading_sectors = [pt.sector for pt in rrg if getattr(pt, "quadrant", "") == "LEADING"]
            improving_sectors = [
                pt.sector for pt in rrg if getattr(pt, "quadrant", "") == "IMPROVING"
            ]

            for sec in leading_sectors + improving_sectors:
                tax_key = sector_key_map.get(sec)
                if tax_key and tax_key in SECTOR_TAXONOMY:
                    symbols = SECTOR_TAXONOMY[tax_key].get("symbols", [])
                    for stk in symbols[:2]:
                        if stk not in candidates:
                            candidates.append(stk)
        except Exception as e_suppressed:
            logger.debug(f"[TbtManager] Sector RRG resolution fallback: {e_suppressed}")

        # 2. Secondary benchmark heavies
        for h in secondary_heavies:
            if h not in candidates:
                candidates.append(h)

        # 3. Resolve to tradable stock futures
        resolved: list[str] = []
        for sym in candidates:
            try:
                fut = resolve_stock_future(sym)
                if fut and is_tbt_eligible_symbol(fut) and fut not in resolved:
                    resolved.append(fut)
            except Exception as e_suppressed:
                logger.debug(
                    f"[TbtManager] Failed resolving stock future for {sym}: {e_suppressed}"
                )

        self._sector_scouts = resolved
        self._last_sector_scouts_refresh = now
        return [s for s in self._sector_scouts if s not in self._evicted_cooldowns]

    def compute_desired_subscriptions(
        self, fill_sector_leaders: Optional[bool] = None
    ) -> list[str]:
        """
        Build exact prioritized list of up to MAX_TBT_SYMBOLS (15) symbols.
        Order of priority:
          1. IN_FLIGHT (active orders/positions, before all discovery)
          2. CORE_GRID (Benchmark Futures & Revolving ATM Options, elastic)
          3. TODAYS_EXPIRY (0DTE priority candidates when active)
          4. SCOUT (Elastic: fills all remaining unallocated slots up to 15)
          5. SECTOR_LEADERS (Opportunistic baseline: fills remaining spare slots with sector heavies)
        """
        now = time.time()
        with self._slots_lock:
            # Purge expired cooldowns
            self._evicted_cooldowns = {k: v for k, v in self._evicted_cooldowns.items() if v > now}
            desired: list[str] = []

            # 1. In-flight open orders / positions (overrides cooldowns if active trade exists)
            for s in self._in_flight[:MAX_TBT_SYMBOLS]:
                if (
                    s
                    and s not in desired
                    and s.startswith("NSE:")
                    and not is_tbt_blacklisted(s)
                    and not _is_non_tbt_asset_class(s)
                    and _is_whitelisted_tbt_master_segment(s)
                ):
                    desired.append(s)

            # 2. Core Grid (Benchmark Futures & ATM Options - elastic consumption)
            for s in self._core_grid:
                if len(desired) >= MAX_TBT_SYMBOLS:
                    break
                if (
                    s
                    and s not in desired
                    and s not in self._evicted_cooldowns
                    and is_tbt_eligible_symbol(s)
                ):
                    companion = (
                        s[:-2] + ("PE" if s.endswith("CE") else "CE")
                        if s.endswith(("CE", "PE"))
                        else ""
                    )
                    pair = [s, companion] if companion in self._core_grid else [s]
                    missing = [c for c in pair if c not in desired]
                    if any(
                        c in self._evicted_cooldowns or not is_tbt_eligible_symbol(c)
                        for c in missing
                    ):
                        continue
                    if len(desired) + len(missing) <= MAX_TBT_SYMBOLS:
                        desired.extend(missing)

            # 3. Today's Expiry Radar
            for s in self._todays_expiry[:MAX_TODAYS_EXPIRY_SLOTS]:
                if len(desired) >= MAX_TBT_SYMBOLS:
                    break
                if (
                    s
                    and s not in desired
                    and s not in self._evicted_cooldowns
                    and is_tbt_eligible_symbol(s)
                ):
                    desired.append(s)

            # 4. Ephemeral Scout slots (Elastic + Multi-index balanced: prevents single-index option saturation)
            remaining_slots = MAX_TBT_SYMBOLS - len(desired)
            if remaining_slots > 0 and self._scout:
                # Prioritize index options and futures ahead of stock options and equities
                sorted_scout = sorted(
                    self._scout.items(),
                    key=lambda item: (
                        _tbt_symbol_priority(item[0], primary_focus=self._primary_focus_index),
                        item[1],
                    ),
                    reverse=True,
                )
                eligible_scout = [
                    (s, ts)
                    for s, ts in sorted_scout
                    if s
                    and s not in desired
                    and s not in self._evicted_cooldowns
                    and is_tbt_eligible_symbol(s)
                    and (s in self._in_flight or _is_allowed_tbt_scout_by_policy(s))
                ]
                chosen_scouts = _select_multi_index_balanced_scouts(
                    eligible_scout,
                    remaining_slots,
                    primary_focus=self._primary_focus_index,
                )
                desired.extend(chosen_scouts[: max(0, MAX_TBT_SYMBOLS - len(desired))])

            # 5. Opportunistic Sector Momentum Leaders (Elastic preemption baseline)
            # Fills any remaining empty slots up to MAX_TBT_SYMBOLS (15) with market-leading sector heavies.
            # These are 100% PREEMPTIBLE: any in-flight order, core grid update, or JIT alert scout
            # will immediately claim slots ahead of these background sector scouts.
            remaining_for_sector = MAX_TBT_SYMBOLS - len(desired)
            from config.discovery_policy import get_discovery_policy as _get_tbt_policy

            fill_sector = (
                getattr(self, "_opportunistic_sector_leaders_enabled", True)
                if fill_sector_leaders is None
                else fill_sector_leaders
            )
            if remaining_for_sector > 0 and fill_sector and not _get_tbt_policy().index_gg4_desk:
                sector_candidates = self._get_cached_sector_scouts()
                for s in sector_candidates:
                    if len(desired) >= MAX_TBT_SYMBOLS:
                        break
                    if (
                        s
                        and s not in desired
                        and s not in self._evicted_cooldowns
                        and is_tbt_eligible_symbol(s)
                    ):
                        desired.append(s)

            return desired[:MAX_TBT_SYMBOLS]

    def sync_subscriptions(self) -> None:
        """
        Synchronize current active Fyers TBT WebSocket subscriptions to desired set.
        Partitions up to 15 desired symbols across the multi-connection pool:
          - Worker 0: slots 0..4 (In-Flight + ATM Index Options)
          - Worker 1: slots 5..9 (Core Grid + Near Wings)
          - Worker 2: slots 10..14 (Scouts / MCX Commodities)
        """
        desired_list = self.compute_desired_subscriptions()[:MAX_TBT_SYMBOLS]
        self._last_desired = list(desired_list)
        desired_set = set(desired_list)
        depth_targets: list[str] = []

        worker_sync_plan: list[Any] = []
        connected_workers_snap: list[Any] = []
        in_flight_snap: list[str] = []
        with self._slots_lock:
            self._last_slots_status_ts = 0.0
            # Update slot allocation timestamps
            now_alloc = time.time()
            for s in desired_set:
                self._slot_allocated_at.setdefault(s, now_alloc)

            # Evict removed symbols from timestamp tracking
            stale_tracked = set(self._slot_allocated_at.keys()) - desired_set
            for s in stale_tracked:
                self._slot_allocated_at.pop(s, None)

            # Partition across up to 3 workers (5 symbols each)
            chunks = [desired_list[i : i + 5] for i in range(0, 15, 5)]

            if self._workers:
                connected_workers = [w for w in self._workers if w.connected]
                disconnected_workers = [w for w in self._workers if not w.connected]

                if connected_workers:
                    for w in disconnected_workers:
                        w.desired = []
                    for idx, worker in enumerate(connected_workers):
                        start_idx = idx * MAX_SYMBOLS_PER_WORKER
                        end_idx = start_idx + MAX_SYMBOLS_PER_WORKER
                        worker.desired = desired_list[start_idx:end_idx]
                        worker_sync_plan.append(worker)
                    connected_workers_snap = list(connected_workers)
                    in_flight_snap = list(self._in_flight)
                else:
                    # All workers disconnected or initializing: stage chunks statically
                    for idx, chunk in enumerate(chunks):
                        if idx < len(self._workers):
                            self._workers[idx].desired = chunk
                    self._subscribed = desired_set
            else:
                self._subscribed = desired_set

        # Never hold _slots_lock across network worker.sync() or ws_manager subscribe operations
        if worker_sync_plan:
            for worker in worker_sync_plan:
                try:
                    worker.sync()
                except Exception as exc_wsync:
                    logger.debug(f"[TbtManager] worker.sync note: {exc_wsync}")
            synced_subs = set().union(*(w.subscribed for w in connected_workers_snap))
            with self._slots_lock:
                self._subscribed = synced_subs
            uncovered_exposures = [s for s in in_flight_snap if s not in synced_subs]
            radar_depth_candidates = [
                s for s in desired_list if s not in synced_subs and s not in uncovered_exposures
            ]
            depth_targets = (uncovered_exposures + radar_depth_candidates)[:40]

        # Never hold _slots_lock across ws_manager._sub_lock / socket subscribe operations
        if getattr(self, "_current_session", "AUTO") == "EQUITY_NFO":
            try:
                from config.discovery_policy import allows_context_symbol
                from engine.index_flow_proxy import resolve_front_month_index_future

                now_bse_cache = time.monotonic()
                bse_cache = getattr(self, "_bse_depth_grid_cache", None)
                if (
                    not isinstance(bse_cache, tuple)
                    or len(bse_cache) != 2
                    or (now_bse_cache - float(bse_cache[0] or 0.0)) >= 45.0
                ):
                    resolved_bse: list[str] = []
                    for bse_idx in ("SENSEX", "BANKEX"):
                        bse_fut = resolve_front_month_index_future(bse_idx)
                        if (
                            bse_fut
                            and allows_context_symbol(bse_fut)
                            and bse_fut not in resolved_bse
                        ):
                            resolved_bse.append(bse_fut)
                    # Add BFO ATM +/- 1 weekly CE/PE strikes (primarily SENSEX expiry contracts) for Flattrade task='d' 5-depth
                    if not os.environ.get("PYTEST_CURRENT_TEST"):
                        try:
                            from market.contract_selection import get_subscription_option_grid

                            for opt_sym in get_subscription_option_grid(
                                "SENSEX", strikes_per_side=1, max_expiries=1
                            ):
                                if (
                                    opt_sym
                                    and allows_context_symbol(opt_sym)
                                    and opt_sym not in resolved_bse
                                ):
                                    resolved_bse.append(opt_sym)
                        except Exception as exc_bse_opt:
                            logger.debug(
                                f"[TbtManager] BSE SENSEX ATM option depth grid skipped: {exc_bse_opt}"
                            )
                    self._bse_depth_grid_cache = (now_bse_cache, resolved_bse)
                else:
                    resolved_bse = list(bse_cache[1])

                for bse_sym in resolved_bse:
                    if bse_sym not in depth_targets:
                        depth_targets.append(bse_sym)
            except Exception as exc_bse_d5:
                logger.debug(f"[TbtManager] BSE Ch-12 depth resolution note: {exc_bse_d5}")

        if depth_targets:
            # Prioritize BFO/BSE contracts first (SENSEX/BANKEX futures & ATM options lack Fyers TBT)
            prioritized_depth = sorted(
                depth_targets,
                key=lambda s: 0 if str(s).upper().startswith(("BSE:", "BFO:")) else 1,
            )
            try:
                from market.websocket import ws_manager

                if getattr(ws_manager, "connected", False):
                    ws_manager.subscribe_depth(prioritized_depth)
            except Exception as e_cov:
                logger.debug(f"[TbtManager] Exposure/radar DepthUpdate fallback note: {e_cov}")

            # Non-blocking Flattrade task='d' 5-level depth companion (0/5 Fyers WS slots; Paper + Execute)
            try:
                from brokers.session import get_all_brokers

                ft_brk = get_all_brokers().get("flattrade")
                if (
                    ft_brk is not None
                    and hasattr(ft_brk, "subscribe_depth")
                    and callable(getattr(ft_brk, "is_authenticated", None))
                    and ft_brk.is_authenticated()
                ):
                    ft_targets = list(prioritized_depth)

                    def _sync_ft_depth() -> None:
                        try:
                            ft_brk.subscribe_depth(ft_targets)
                        except Exception as exc_ft_d:
                            logger.debug(f"[TbtManager] Flattrade 5-depth sync note: {exc_ft_d}")

                    if os.environ.get("PYTEST_CURRENT_TEST"):
                        _sync_ft_depth()
                    else:
                        threading.Thread(
                            target=_sync_ft_depth,
                            daemon=True,
                            name="flattrade-depth-sync",
                        ).start()
            except Exception as e_ft_cov:
                logger.debug(f"[TbtManager] Flattrade 5-depth dispatch note: {e_ft_cov}")

    def _schedule_async_sync(self) -> None:
        """Coalesced non-blocking TBT + DepthUpdate sync so HTTP handlers never stall on sockets."""
        if not self._workers:
            self.sync_subscriptions()
            return
        sync_lock = getattr(self, "_bg_sync_lock", None)
        if sync_lock is None:
            sync_lock = threading.Lock()
            self._bg_sync_lock = sync_lock
        with sync_lock:
            self._bg_sync_pending = True
            if getattr(self, "_bg_sync_running", False):
                return
            self._bg_sync_running = True

        def _bg_worker() -> None:
            while True:
                # Short 0.25s settle window merges rapid slot promotions into a single sync batch
                time.sleep(0.25)
                with sync_lock:
                    if not getattr(self, "_bg_sync_pending", False):
                        self._bg_sync_running = False
                        return
                    self._bg_sync_pending = False
                try:
                    self.sync_subscriptions()
                except Exception as exc_bg:
                    logger.debug(f"[TbtManager] Async sync_subscriptions suppressed: {exc_bg}")

        threading.Thread(target=_bg_worker, daemon=True, name="tbt-async-sync").start()

    def _is_nse_closed_for_scout(self) -> bool:
        """Return True when NSE/NFO markets are closed (COMMODITY_CDS / OFF_MARKET) outside test env."""
        if os.environ.get("CHANAKYA_TESTING"):
            return False
        sess = str(getattr(self, "_current_session", "EQUITY_NFO") or "").upper()
        if sess in ("COMMODITY_CDS", "OFF_MARKET"):
            return True
        if sess == "AUTO":
            return get_market_session() in ("COMMODITY_CDS", "OFF_MARKET")
        return False

    def subscribe(self, symbols: list[str], *, async_sync: bool = False) -> None:
        """
        Register symbols dynamically under the 15-slot governor.
        Symbols are routed through the Scout ring with prioritized LRU eviction.
        """
        if not symbols:
            return

        need_async_sync = False
        with self._slots_lock:
            now_ts = time.time()
            changed = False
            for s in symbols:
                tradable = resolve_tradable_tbt_symbol(s)
                if not tradable:
                    continue
                # Versova TBT WebSocket strictly admits whitelisted NSE CM / NFO instruments only
                if not is_tbt_eligible_symbol(tradable):
                    logger.debug(
                        f"[TbtManager] Skipping non-whitelisted/blacklisted symbol {tradable} from TBT."
                    )
                    continue

                # In evening/off-market sessions, NSE markets are closed: reject closed daytime equities/options from TBT slots
                if self._is_nse_closed_for_scout():
                    logger.debug(
                        f"[TbtManager] NSE closed in session {self._current_session}. Skipping {tradable} from active TBT streaming slots."
                    )
                    continue

                # If a cash equity of an F&O stock is subscribed, upgrade to active Stock Future for 50-depth TBT
                if tradable.endswith("-EQ") or tradable.endswith(":EQ"):
                    stock_fut = resolve_stock_future(tradable)
                    if stock_fut and is_tbt_eligible_symbol(stock_fut):
                        tradable = stock_fut

                if tradable not in self._in_flight and not _is_allowed_tbt_scout_by_policy(
                    tradable
                ):
                    logger.debug(
                        f"[TbtManager] Focus policy INDEX_GG4_DESK blocked non-index discovery subscription for {tradable}."
                    )
                    continue

                # Intent-driven subscription clears eviction cooldown
                self._evicted_cooldowns.pop(tradable, None)
                self._evicted_cooldowns.pop(s, None)
                if (
                    tradable not in self._subscribed
                    and tradable not in self._core_grid
                    and tradable not in self._todays_expiry
                    and tradable not in self._in_flight
                ):
                    self._scout[tradable] = now_ts
                    changed = True

            # If scout exceeds capacity, keep highest-priority & balanced multi-index options, protecting young scouts
            if len(self._scout) > MAX_SCOUT_SLOTS:
                sorted_by_keep = sorted(
                    self._scout.items(),
                    key=lambda item: (
                        _tbt_symbol_priority(item[0], primary_focus=self._primary_focus_index),
                        1 if (now_ts - item[1]) < MIN_SCOUT_DWELL_SECONDS else 0,
                        item[1],
                    ),
                    reverse=True,
                )
                keep_syms = set(
                    _select_multi_index_balanced_scouts(
                        sorted_by_keep,
                        MAX_SCOUT_SLOTS,
                        primary_focus=self._primary_focus_index,
                    )
                )
                for k in [sym for sym in self._scout if sym not in keep_syms]:
                    del self._scout[k]
                    changed = True

            if changed:
                if async_sync:
                    need_async_sync = True
                else:
                    self.sync_subscriptions()

        if need_async_sync:
            self._schedule_async_sync()

    def _do_subscribe(self, symbols: Set[str]) -> None:
        """Legacy helper maintained for backward compatibility."""
        self.sync_subscriptions()

    def unsubscribe(self, symbols: list[str]) -> None:
        """Unsubscribe symbols from Scout or In-Flight tracking across all workers."""
        with self._slots_lock:
            changed = False
            for s in symbols:
                tradable = resolve_tradable_tbt_symbol(s) or s
                if tradable in self._scout:
                    del self._scout[tradable]
                    changed = True
                if tradable in self._in_flight:
                    self._in_flight.remove(tradable)
                    changed = True

            if changed:
                self.sync_subscriptions()
            else:
                formatted = {resolve_tradable_tbt_symbol(s) or s for s in symbols}
                for w in self._workers:
                    w.unsubscribe(formatted)
                self._subscribed.difference_update(formatted)

    def sample_symbol(
        self, symbol: str, duration_sec: float = 120.0, *, async_sync: bool = False
    ) -> bool:
        """
        Dynamically sample order-book depth for any index (e.g. FINNIFTY, SENSEX) or stock
        on a need basis without blocking core grid.
        Allocates to Elastic Scout pool with an automatic expiration timer.
        """
        tradable = resolve_tradable_tbt_symbol(symbol)
        if not tradable:
            return False
        if not is_tbt_eligible_symbol(tradable):
            logger.debug(
                f"[TbtManager] Non-whitelisted/blacklisted symbol {tradable} cannot be sampled on Fyers Versova TBT. "
                f"Routing to L2 WebSocket."
            )
            return False
        if self._is_nse_closed_for_scout():
            logger.debug(
                f"[TbtManager] NSE closed in session {self._current_session}. Skipping scout sample for {tradable}."
            )
            return False
        if tradable not in self._in_flight and not _is_allowed_tbt_scout_by_policy(tradable):
            logger.debug(
                f"[TbtManager] Focus policy INDEX_GG4_DESK blocked scout sample for {tradable}."
            )
            return False
        with self._slots_lock:
            self._evicted_cooldowns.pop(tradable, None)
            self._evicted_cooldowns.pop(symbol, None)
            self._scout[tradable] = time.time()
            if duration_sec > 0:
                self._scout_ttl[tradable] = duration_sec
            if not async_sync:
                self.sync_subscriptions()
            logger.info(
                f"[TbtManager] Elastic Scout sampling symbol: {tradable} (Duration: {duration_sec}s)"
            )

        if async_sync:
            self._schedule_async_sync()

        return True

    def auto_rotate_dynamic_grid(self, top_fno_movers: Optional[list[str]] = None) -> list[str]:
        """
        Autonomous Priority 15-Slot Grid Rotator:
          - Anchor Slots (3): Near-month futures (NIFTY, BANKNIFTY, MIDCPNIFTY).
          - Option Slots (up to 6): Today's active ATM CE/PE strikes for current index expiry.
          - Mover Slots (up to 6): Dynamically rotated with highest-velocity F&O leaders
            (sourced from TX-bucket Fyers `/screeners/*` funnel when omitted).
        """
        movers = list(top_fno_movers or [])
        if not movers:
            from config.discovery_policy import get_discovery_policy

            if get_discovery_policy().index_gg4_desk:
                return list(self._subscribed)
            try:
                from market.fyers_screener_funnel import (
                    get_fyers_focus_targets,
                    get_fyers_screener_fno_movers,
                )

                movers = list(
                    dict.fromkeys(
                        get_fyers_screener_fno_movers(top_n=4, non_blocking=True)
                        + get_fyers_focus_targets(
                            "derivatives_oi_leaders", top_n=4, non_blocking=True
                        )
                    )
                )
            except Exception as exc:
                logger.debug(f"[TbtManager] Screener mover lookup skipped: {exc}")
        if movers:
            for s in movers[:6]:
                try:
                    self.promote_jit_scout(s, duration_sec=180.0, reason="TOP_FNO_MOVER")
                except Exception as _e:
                    logger.debug(f"[TbtManager] Failed to rotate mover {s}: {_e}")
        return list(self._subscribed)

    def promote_jit_scout(
        self,
        symbol: str,
        duration_sec: float = 60.0,
        reason: str = "PRE_INFLECTION",
    ) -> bool:
        """
        Just-In-Time (JIT) 50-Depth TBT Scout Promotion.
        Promotes an L1 radar candidate to the 15-slot TBT DOM stream for high-resolution
        order book audit (OBI-50, Icebergs, Wall Clearance) when entering an inflection kill zone.
        Automatically releases the slot after duration_sec unless refreshed or converted to in-flight.
        """
        tradable = resolve_tradable_tbt_symbol(symbol)
        if not tradable:
            return False
        if not is_tbt_eligible_symbol(tradable):
            return False
        if str(reason or "").upper() != "IN_FLIGHT" and self._is_nse_closed_for_scout():
            logger.debug(
                f"[TbtManager] NSE closed in session {self._current_session}. Skipping JIT scout promotion for {tradable}."
            )
            return False

        if tradable.endswith(("CE", "PE")) and str(reason or "").upper() != "IN_FLIGHT":
            try:
                from datetime import datetime as _dt_jit
                from config.constants import IST as _IST_jit
                from market.instruments import parse_derivative_contract

                parsed_opt = parse_derivative_contract(tradable)
                if parsed_opt and parsed_opt.is_option and parsed_opt.expiry_date is not None:
                    dte_days = (parsed_opt.expiry_date - _dt_jit.now(_IST_jit).date()).days
                    if dte_days > 14:
                        logger.debug(
                            f"[TbtManager] Rejected far-month option {tradable} (DTE={dte_days}d > 14d) for JIT TBT scout"
                        )
                        return False
            except Exception as e_dte:
                logger.debug(f"[TbtManager] DTE guard check skipped for {tradable}: {e_dte}")

        # If a cash equity of an F&O stock is promoted, upgrade to its active Stock Future for JIT TBT
        if tradable.endswith("-EQ") or tradable.endswith(":EQ"):
            stock_fut = resolve_stock_future(tradable)
            if stock_fut and is_tbt_eligible_symbol(stock_fut):
                logger.info(
                    f"[TbtManager] Upgraded cash equity {tradable} to active Stock Future {stock_fut} for JIT TBT"
                )
                tradable = stock_fut

        if (
            str(reason or "").upper() != "IN_FLIGHT"
            and tradable not in self._in_flight
            and not _is_allowed_tbt_scout_by_policy(tradable)
        ):
            logger.debug(
                f"[TbtManager] Focus policy INDEX_GG4_DESK rejected JIT scout promotion for {tradable} (Reason: {reason})."
            )
            return False

        need_async_sync = False
        with self._slots_lock:
            # Active JIT scout promotion overrides eviction cooldown
            self._evicted_cooldowns.pop(tradable, None)
            self._evicted_cooldowns.pop(symbol, None)
            if (
                tradable in self._core_grid
                or tradable in self._todays_expiry
                or tradable in self._in_flight
            ):
                return True

            now_t = time.time()
            # Already streaming as a scout: refresh dwell timestamp/TTL without churn or socket sync
            if tradable in self._scout:
                self._scout[tradable] = now_t
                if duration_sec > 0:
                    self._scout_ttl[tradable] = duration_sec
                return True

            # Anti-thrashing guard for passive live L1 proximity scouts
            is_passive = str(reason or "").upper() in ("ATP_TEST_PROXIMITY",)
            if is_passive and self._workers:
                last_p_jit = float(getattr(self, "_last_passive_jit_at", 0.0) or 0.0)
                if (now_t - last_p_jit) < 5.0:
                    return False

            incoming_prio = _tbt_symbol_priority(tradable, primary_focus=self._primary_focus_index)
            if len(self._scout) >= MAX_SCOUT_SLOTS:
                eligible_victims = [
                    (k, ts)
                    for k, ts in self._scout.items()
                    if (now_t - ts) >= MIN_SCOUT_DWELL_SECONDS
                    or _tbt_symbol_priority(k, primary_focus=self._primary_focus_index)
                    < incoming_prio
                ]
                if is_passive and self._workers and not eligible_victims:
                    return False

            self._scout[tradable] = now_t
            if is_passive:
                self._last_passive_jit_at = now_t
            if duration_sec > 0:
                self._scout_ttl[tradable] = duration_sec

            if len(self._scout) > MAX_SCOUT_SLOTS:
                sorted_by_eviction = sorted(
                    self._scout.items(),
                    key=lambda item: (
                        _tbt_symbol_priority(item[0], primary_focus=self._primary_focus_index),
                        0 if (now_t - item[1]) >= MIN_SCOUT_DWELL_SECONDS else 1,
                        item[1],
                    ),
                )
                excess = len(self._scout) - MAX_SCOUT_SLOTS
                for k, _ in sorted_by_eviction[:excess]:
                    if k != tradable:
                        del self._scout[k]
                        self._scout_ttl.pop(k, None)

            if self._workers:
                need_async_sync = True
            else:
                self.sync_subscriptions()
            logger.info(
                f"[TbtManager] JIT Scout promoted: {tradable} (Reason: {reason}, Duration: {duration_sec:.0f}s)"
            )

        if need_async_sync:
            self._schedule_async_sync()

        return True

    def cleanse_stale_scouts(self, ttl_sec: Optional[float] = None) -> int:
        """
        Cleanses any scout slots that:
          1. Have exceeded their designated retention duration (default 120.0s)
          2. Are dead / unresponsive: held >= 30s with ZERO packets received (depth timestamp is None)
          3. Are non-NSE / invalid for Fyers TBT (e.g. BSE, MCX, or malformed symbols)
        Returns the number of cleansed scout slots.
        """
        now = time.time()
        cleansed = 0
        try:
            from market.calendar import is_market_open

            is_active_market = is_market_open("NSE")
        except Exception:
            is_active_market = self._current_session not in ("OFF_MARKET", "COMMODITY_CDS")

        with self._slots_lock:
            stale_keys = []
            for sym, promoted_at in list(self._scout.items()):
                if sym in self._in_flight:
                    continue

                # Evict immediately if not valid NSE tradable symbol
                if not resolve_tradable_tbt_symbol(sym):
                    stale_keys.append(sym)
                    continue

                duration = now - promoted_at
                depth_data = self._depth_cache.get(sym, {})
                last_pkt_ts = depth_data.get("received_at") or depth_data.get("timestamp")

                # Condition 1: Exceeded normal scout TTL or designated duration
                custom_ttl = self._scout_ttl.get(sym)
                effective_ttl = (
                    custom_ttl
                    if custom_ttl is not None
                    else (ttl_sec if ttl_sec is not None else 120.0)
                )
                if duration >= effective_ttl:
                    stale_keys.append(sym)
                    continue

                # Condition 2: Dead scout fast-eviction (strictly during active market hours)
                # If held for >= 30s during active trading hours and has received ZERO packets,
                # it is dead on exchange/feed. During off-market/weekend, silence is normal.
                # Guard against false eviction when the worker servicing this symbol was offline/degraded.
                assigned_connected = (
                    any(w.connected and sym in w.subscribed for w in self._workers)
                    if self._workers
                    else True
                )
                if is_active_market and duration >= 30.0 and not last_pkt_ts and assigned_connected:
                    logger.info(
                        f"[TbtManager] Revolving idle TBT scout {sym}: zero packets received after {duration:.0f}s"
                    )
                    stale_keys.append(sym)
                    self._evicted_cooldowns[sym] = now + 60.0
                    continue

            evicted_syms = list(stale_keys)
            for k in stale_keys:
                del self._scout[k]
                self._scout_ttl.pop(k, None)
                self._slot_allocated_at.pop(k, None)
                cleansed += 1

            # Condition 3: Dead sector scout fast-eviction (strictly during active market hours)
            # If an active sector scout has received zero packets for >= 45s during active market,
            # cool it down for 60s and rotate in another sector leader.
            # During off-market/weekend, silence is the normal exchange state.
            if is_active_market:
                for sym in list(self._sector_scouts):
                    if (
                        sym in self._subscribed
                        and sym not in self._in_flight
                        and sym not in self._core_grid
                        and sym not in self._scout
                    ):
                        alloc_t = self._slot_allocated_at.get(sym, now)
                        assigned_connected = (
                            any(w.connected and sym in w.subscribed for w in self._workers)
                            if self._workers
                            else True
                        )
                        if (now - alloc_t) >= 45.0 and assigned_connected:
                            depth_data = self._depth_cache.get(sym, {})
                            if not (depth_data.get("received_at") or depth_data.get("timestamp")):
                                logger.info(
                                    f"[TbtManager] Revolving idle sector scout {sym}: zero packets received after {now - alloc_t:.0f}s"
                                )
                                self._evicted_cooldowns[sym] = now + 60.0
                                if sym in self._sector_scouts:
                                    self._sector_scouts.remove(sym)
                                self._slot_allocated_at.pop(sym, None)
                                evicted_syms.append(sym)
                                cleansed += 1

            # Also scrub any invalid/BSE/MCX from core and todays_expiry if any slipped in
            self._core_grid = [s for s in self._core_grid if resolve_tradable_tbt_symbol(s)]
            self._todays_expiry = [s for s in self._todays_expiry if resolve_tradable_tbt_symbol(s)]

            if evicted_syms:
                self._purge_stale_depth_cache(evicted_syms, now)

            if cleansed > 0:
                self.sync_subscriptions()
                logger.info(
                    f"[TbtManager] Cleaned up {cleansed} stale/dead scout slots (Scout keys: {stale_keys})"
                )
        return cleansed

    @staticmethod
    def _depth_cache_keys(sym: str) -> list[str]:
        cand_keys = [sym, sym.split(":")[-1]]
        try:
            from brokers.fyers import _to_fyers_symbol

            fsym = _to_fyers_symbol(sym)
            if fsym and fsym not in cand_keys:
                cand_keys.insert(1, fsym)
        except Exception as exc_sym:
            logger.debug("[TbtManager] Symbol normalization skipped: %s", exc_sym)
        return cand_keys

    def _purge_stale_depth_cache(self, symbols: Any, now: float) -> None:
        """Drop expired depth cache entries for evicted symbols so re-allocated scouts do not inherit ghosts."""
        if not symbols:
            return
        keys_to_check: list[str] = []
        for s in symbols:
            if s:
                keys_to_check.extend(self._depth_cache_keys(str(s)))
        if not keys_to_check:
            return
        acq = self._depth_lock.acquire(timeout=0.15)
        if not acq:
            return
        try:
            for ck in keys_to_check:
                entry = self._depth_cache.get(ck)
                if not isinstance(entry, dict):
                    continue
                ts_raw = entry.get("received_at") or entry.get("timestamp") or 0.0
                try:
                    ts_val = float(ts_raw)
                except (TypeError, ValueError):
                    ts_val = 0.0
                if ts_val > 2e9:
                    ts_val /= 1000.0
                if ts_val <= 0.0 or (now - ts_val) > TBT_LIVE_DEPTH_MAX_AGE_SECONDS:
                    self._depth_cache.pop(ck, None)
        finally:
            self._depth_lock.release()

    def evict_symbol(self, symbol: str, cooldown_sec: float = 60.0) -> dict[str, Any]:
        """
        Manually evict a symbol from 15-slot TBT market depth.
        Immediately unsubscribes from WebSocket and applies an eviction cooldown
        so automated routines don't immediately re-subscribe it.
        """
        tradable = resolve_tradable_tbt_symbol(symbol) or symbol
        tradable_clean = symbol.strip().upper()
        candidates = {tradable, tradable_clean, symbol}

        with self._slots_lock:
            now = time.time()
            evicted_from = []

            # Check scout
            for c in list(self._scout.keys()):
                if c in candidates:
                    del self._scout[c]
                    self._scout_ttl.pop(c, None)
                    evicted_from.append("SCOUT")

            # Check in-flight
            for c in list(self._in_flight):
                if c in candidates:
                    self._in_flight.remove(c)
                    evicted_from.append("IN_FLIGHT")

            # Check core grid
            for c in list(self._core_grid):
                if c in candidates:
                    self._core_grid.remove(c)
                    evicted_from.append("CORE_GRID")

            # Check today's expiry
            for c in list(self._todays_expiry):
                if c in candidates:
                    self._todays_expiry.remove(c)
                    evicted_from.append("TODAYS_EXPIRY")

            for c in candidates:
                self._slot_allocated_at.pop(c, None)
                if cooldown_sec > 0:
                    self._evicted_cooldowns[c] = now + cooldown_sec
            self._purge_stale_depth_cache(candidates, now)

            # Direct WebSocket unsubscribe
            # Remove from workers
            for w in self._workers:
                w.unsubscribe(candidates)
            self._subscribed.difference_update(candidates)

            # Also synchronize remaining subscriptions
            self.sync_subscriptions()

            logger.info(
                f"[TbtManager] Operator evicted {tradable} (roles={evicted_from}, cooldown={cooldown_sec}s). "
                f"Active slots: {len(self._subscribed)}/{MAX_TBT_SYMBOLS}"
            )

            return {
                "status": "ok",
                "evicted_symbol": tradable,
                "evicted_from": evicted_from,
                "cooldown_seconds": cooldown_sec,
                "active_total": len(self._subscribed),
                "free_slots": max(0, MAX_TBT_SYMBOLS - len(self._subscribed)),
                "subscribed": sorted(self._subscribed),
            }

    def clear_eviction_cooldowns(self, symbol: Optional[str] = None) -> dict[str, Any]:
        """
        Instantly clears eviction cooldowns so symbols can be immediately re-subscribed
        without waiting for automated expiration timers.
        """
        now = time.time()
        with self._slots_lock:
            if symbol:
                tradable = resolve_tradable_tbt_symbol(symbol) or symbol
                self._evicted_cooldowns.pop(tradable, None)
                self._evicted_cooldowns.pop(symbol.strip().upper(), None)
                self._evicted_cooldowns.pop(symbol, None)
            else:
                self._evicted_cooldowns.clear()
            self.sync_subscriptions()
            remaining = {
                s: round(exp - now, 1) for s, exp in self._evicted_cooldowns.items() if exp > now
            }
            logger.info(
                f"[TbtManager] Eviction cooldowns cleared (target={symbol or 'ALL'}). Remaining: {len(remaining)}"
            )
            return {
                "status": "ok",
                "cleared": symbol or "ALL",
                "remaining_cooldowns": remaining,
                "active_total": len(self._subscribed),
                "free_slots": max(0, MAX_TBT_SYMBOLS - len(self._subscribed)),
                "subscribed": sorted(self._subscribed),
            }

    def rebalance_grid_now(self, session: Optional[str] = None) -> dict[str, Any]:
        """
        Manually trigger full TBT grid rebalance:
        1. Recovers multi-socket entitlement if probation expired or forced
        2. Reconnects quiescent/disconnected workers
        3. Cleanses stale scouts
        4. Re-evaluates spot prices for ATM strike rotation
        5. Synchronizes desired slots against market hierarchy
        """
        now = time.time()
        if (
            getattr(self, "_multi_socket_suppressed_until", 0.0) > 0
            and now >= self._multi_socket_suppressed_until
        ):
            self._multi_socket_suppressed_until = 0.0
        self._multi_socket_entitled = self._eval_multi_socket_entitled()

        if self._multi_socket_entitled and self._workers:
            for w in self._workers:
                if (
                    not w.connected
                    and (
                        w.status == "DISCONNECTED"
                        or (w.status == "DEGRADED_429" and now >= w.degraded_until)
                    )
                    and self._connect_worker_staggered(w, now=now)
                ):
                    break

        cleansed = self.cleanse_stale_scouts(ttl_sec=30.0)
        revolved = self.revolve_atm_strikes(force=True)
        self._get_cached_sector_scouts(force_refresh=True)
        self.refresh_grid(session=session)
        logger.info(
            f"[TbtManager] Operator grid rebalance completed (cleansed={cleansed}, revolved={revolved}). "
            f"Active subscriptions: {len(self._subscribed)}/{MAX_TBT_SYMBOLS}"
        )
        return {
            "status": "ok",
            "cleansed_scouts_count": cleansed,
            "revolved": revolved,
            "active_total": len(self._subscribed),
            "free_slots": max(0, MAX_TBT_SYMBOLS - len(self._subscribed)),
            "subscribed": sorted(self._subscribed),
        }

    def get_active_slots_status(self) -> dict[str, Any]:
        """Audit status of all 15 TBT slots and current allocation breakdown with per-slot metrics."""
        now = time.time()
        is_test_env = bool(
            os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
        )
        if (
            not is_test_env
            and getattr(self, "_last_slots_status_cache", None)
            and (now - float(getattr(self, "_last_slots_status_ts", 0.0) or 0.0)) < 1.0
        ):
            return dict(self._last_slots_status_cache)

        acquired = self._slots_lock.acquire(timeout=0.05)
        if not acquired:
            if getattr(self, "_last_slots_status_cache", None):
                return dict(self._last_slots_status_cache)
            sub_list = list(getattr(self, "_subscribed", []))
            return {
                "max_slots": MAX_TBT_SYMBOLS,
                "active_total": len(sub_list),
                "free_slots": max(0, MAX_TBT_SYMBOLS - len(sub_list)),
                "pool_status": [],
                "workers_active": 0,
                "workers_total": 0,
                "current_session": getattr(self, "_current_session", "EQUITY_NFO"),
                "session_state": (
                    "STANDBY_EOD"
                    if getattr(self, "_current_session", "EQUITY_NFO")
                    in ("COMMODITY_CDS", "OFF_MARKET")
                    else "DISCONNECTED"
                ),
                "session_note": "TBT slot audit busy; workers_active=0 (status fallback).",
                "primary_focus": getattr(self, "_primary_focus_index", None),
                "last_atm_strikes": {},
                "in_flight": list(getattr(self, "_in_flight", set())),
                "core_grid": list(getattr(self, "_core_grid", set())),
                "todays_expiry": list(getattr(self, "_todays_expiry", set())),
                "scout": list(getattr(self, "_scout", {}).keys()),
                "sector_scouts": list(getattr(self, "_sector_scouts", [])),
                "subscribed": sub_list,
                "slots": [],
                "cooldowns": {},
            }

        # Snapshot minimal slot/worker metadata under _slots_lock (<0.1ms), then release _slots_lock
        # before inspecting _depth_cache / ws_manager / get_quote / sentinel_intel.
        try:
            self._evicted_cooldowns = {
                s: exp for s, exp in self._evicted_cooldowns.items() if exp > now
            }
            desired_list = getattr(self, "_last_desired", None)
            if not desired_list:
                desired_list = list(self._subscribed)
            ordered_syms = [s for s in desired_list if s in self._subscribed]
            remaining = [s for s in self._subscribed if s not in ordered_syms]
            subscribed_list = ordered_syms + sorted(remaining)

            slot_meta: list[tuple[int, str, str, float, float, list[str]]] = []
            for idx, sym in enumerate(subscribed_list):
                if sym in self._in_flight:
                    role = "IN_FLIGHT_GUARDIAN"
                elif sym in self._core_grid:
                    role = "CORE_GRID"
                elif sym in self._todays_expiry:
                    role = "TODAYS_EXPIRY"
                elif sym in self._scout:
                    role = "DYNAMIC_SCOUT"
                elif sym in getattr(self, "_sector_scouts", []):
                    role = "SECTOR_LEADER_SCOUT"
                else:
                    role = "DYNAMIC_SCOUT"
                allocated_at = self._slot_allocated_at.get(sym, now)
                duration_sec = round(max(0.0, now - allocated_at), 1)
                slot_meta.append(
                    (idx, sym, role, allocated_at, duration_sec, self._depth_cache_keys(sym))
                )

            pool_status = [w.get_status() for w in self._workers]
            workers_active = sum(1 for w in self._workers if w.connected)
            workers_total = len(self._workers)
            active_total = (
                sum(len(w.subscribed) for w in self._workers if w.connected)
                if self._workers
                else len(self._subscribed)
            )
            current_session = self._current_session
            primary_focus = self._primary_focus_index
            last_atm_strikes = dict(self._last_atm_strikes)
            in_flight_copy = list(self._in_flight)
            subscribed_set = set(self._subscribed)
            core_grid_copy = list(self._core_grid)
            todays_expiry_copy = list(self._todays_expiry)
            scout_copy = list(self._scout.keys())
            sector_scouts_copy = list(getattr(self, "_sector_scouts", []))
            cooldowns_copy = {s: round(exp - now, 1) for s, exp in self._evicted_cooldowns.items()}
        finally:
            self._slots_lock.release()

        # Batch-snapshot cached depth for subscribed symbols under ONE short _depth_lock acquire
        depth_by_key: dict[str, dict[str, Any]] = {}
        if slot_meta:
            _acq = self._depth_lock.acquire(timeout=0.05)
            if _acq:
                try:
                    for _, _sym, _, _, _, _ckeys in slot_meta:
                        for _ck in _ckeys:
                            if _ck not in depth_by_key:
                                _val = self._depth_cache.get(_ck)
                                if isinstance(_val, dict):
                                    depth_by_key[_ck] = dict(_val)
                finally:
                    self._depth_lock.release()

        slots = []
        for idx, sym, role, allocated_at, duration_sec, _cand_keys in slot_meta:
            depth_data: dict[str, Any] = {}
            for _ck in _cand_keys:
                _found = depth_by_key.get(_ck)
                if isinstance(_found, dict) and (
                    _found.get("ltp")
                    or _found.get("bids")
                    or _found.get("asks")
                    or _found.get("density_score")
                    or _found.get("status") == "LIVE"
                ):
                    _ts_raw = _found.get("received_at") or _found.get("timestamp") or 0.0
                    try:
                        _ts_val = float(_ts_raw)
                    except (TypeError, ValueError):
                        _ts_val = 0.0
                    if _ts_val > 2e9:
                        _ts_val /= 1000.0
                    _is_pre_alloc_stale = (
                        role in ("DYNAMIC_SCOUT", "SECTOR_LEADER_SCOUT")
                        and duration_sec < 25.0
                        and (_ts_val <= 0.0 or _ts_val < (allocated_at - 5.0))
                        and (_ts_val <= 0.0 or (now - _ts_val) > TBT_LIVE_DEPTH_MAX_AGE_SECONDS)
                    )
                    if _is_pre_alloc_stale:
                        continue
                    depth_data = dict(_found)
                    break

            if not depth_data:
                try:
                    from market.websocket import ws_manager

                    ws_l2 = None
                    for _lk in _cand_keys:
                        ws_l2 = ws_manager.get_l2_depth(_lk)
                        if ws_l2 and (ws_l2.get("bids") or ws_l2.get("asks")):
                            break
                    if ws_l2 and (ws_l2.get("bids") or ws_l2.get("asks")):
                        depth_data = self._convert_l2_to_depth_format(sym, ws_l2)
                        depth_data["status"] = "DATA_SOCKET_5L"
                except Exception as e_l2_slot:
                    logger.debug(f"[TbtManager] L2 depth slot check skipped: {e_l2_slot}")

            if not depth_data:
                try:
                    from market.websocket import ws_manager

                    tick = ws_manager.get_tick(sym)
                    if tick and getattr(tick, "ltp", 0.0) > 0:
                        depth_data = {
                            "ltp": tick.ltp,
                            "status": "WS_L1",
                            "timestamp": getattr(tick, "timestamp", now),
                            "received_at": getattr(
                                tick, "received_at", getattr(tick, "timestamp", now)
                            ),
                            "obi_50": 0.0,
                            "density_score": 0.0,
                            "spread": 0.0,
                        }
                except Exception as e:
                    logger.debug(f"[TbtManager] Fallback depth building suppressed: {e}")
            elif not depth_data.get("ltp"):
                try:
                    from market.websocket import ws_manager

                    for _tk in _cand_keys:
                        tick = ws_manager.get_tick(_tk)
                        if tick and getattr(tick, "ltp", 0.0) > 0:
                            depth_data["ltp"] = tick.ltp
                            break
                except Exception as e_ltp:
                    logger.debug(f"[TbtManager] L1 LTP enrichment skipped: {e_ltp}")

            ltp_val = depth_data.get("ltp")
            if ltp_val is None or ltp_val == 0.0:
                try:
                    from market.quotes import get_quote

                    q = get_quote([sym], ws_only=True).get(sym)
                    if q and getattr(q, "last_price", 0.0) > 0:
                        ltp_val = q.last_price
                except Exception as e:
                    logger.debug(f"[TbtManager] Fallback get_quote suppressed: {e}")

            depth_source = str(depth_data.get("status") or "PENDING_TBT").upper()
            if not depth_data.get("status"):
                depth_data["status"] = depth_source

            last_local_ts = depth_data.get("received_at")
            if not last_local_ts:
                last_pkt_ts = depth_data.get("timestamp")
                if last_pkt_ts:
                    last_local_ts = (
                        float(last_pkt_ts)
                        if float(last_pkt_ts) < 2e9
                        else float(last_pkt_ts) / 1000.0
                    )

            if depth_source in ("PENDING_TBT", "WS_L1", "UNAVAILABLE"):
                pkt_age_s = None
                is_stale = True
            elif last_local_ts and float(last_local_ts) > 0:
                pkt_age_s = round(max(0.0, now - float(last_local_ts)), 2)
                threshold = TBT_LIVE_DEPTH_MAX_AGE_SECONDS if depth_source == "LIVE" else 30.0
                is_stale = (pkt_age_s > threshold) if depth_source != "L2_FALLBACK" else False
            else:
                pkt_age_s = None
                is_stale = True

            obi_display = (
                0.0
                if depth_source in ("PENDING_TBT", "WS_L1", "UNAVAILABLE")
                else depth_data.get("obi_50", 0.0)
            )

            slots.append(
                {
                    "slot_number": idx + 1,
                    "symbol": sym,
                    "role": role,
                    "duration_seconds": duration_sec,
                    "last_packet_age_seconds": pkt_age_s,
                    "is_stale": is_stale,
                    "depth_source": depth_source,
                    "ltp": ltp_val,
                    "obi_50": obi_display,
                    "density_score": depth_data.get("density_score", 0.0),
                    "spread": depth_data.get("spread", 0.0),
                    "has_bid_wall": depth_data.get("has_bid_wall", False),
                    "has_ask_wall": depth_data.get("has_ask_wall", False),
                    "fortress_bid_wall_confirmed": depth_data.get(
                        "fortress_bid_wall_confirmed", False
                    ),
                    "fortress_ask_wall_confirmed": depth_data.get(
                        "fortress_ask_wall_confirmed", False
                    ),
                    "spoof_trap_warning": depth_data.get("spoof_trap_warning"),
                    "sentinel_intel": build_sentinel_decision_intel(
                        {
                            **depth_data,
                            "status": depth_source,
                            "is_stale": is_stale,
                            "last_packet_age_seconds": pkt_age_s,
                        }
                    ),
                }
            )

        from datetime import datetime as _dt
        from config.constants import IST as _IST
        from market.rule_schedule import (
            cash_continuous_close as _cash_close,
            derivative_close as _deriv_close,
        )

        _now_ist = _dt.now(_IST)
        _cash_close_t = _cash_close(_now_ist.date(), cas_eligible=False)
        _deriv_close_t = _deriv_close(_now_ist.date(), expiring_index=False)
        _exp_idx_close_t = _deriv_close(_now_ist.date(), expiring_index=True)

        is_premarket_standby = False
        if (
            current_session == "OFF_MARKET"
            and _now_ist.weekday() < 5
            and _now_ist.time() < dtime(9, 15)
        ):
            try:
                from market.calendar import is_trading_holiday

                is_premarket_standby = not is_trading_holiday(_now_ist.date(), "NSE")
            except Exception:
                is_premarket_standby = True

        is_standby_eod = current_session in ("COMMODITY_CDS", "OFF_MARKET")
        if is_premarket_standby:
            session_state = "STANDBY_PREMARKET"
            session_note = (
                "Pre-market standby. NSE/NFO L3 50-Depth TBT engages automatically at 09:15 IST."
            )
        elif is_standby_eod:
            session_state = "STANDBY_EOD"
            session_note = (
                f"NSE Cash closed at {_cash_close_t.strftime('%H:%M')} IST "
                f"(NFO close {_deriv_close_t.strftime('%H:%M')} IST). "
                "Versova L3 TBT socket on standby. "
                "Live evening depth for MCX Commodities is active on L2 Market Depth Radar."
            )
        elif workers_active > 0:
            session_state = "STREAMING_LIVE"
            session_note = "L3 50-Depth TBT streaming active on NSE benchmarks and dynamic scouts."
        else:
            session_state = "DISCONNECTED"
            session_note = (
                "Versova L3 50-Depth TBT workers disconnected/reconnecting; "
                "exposures falling back to 5-level DepthUpdate / REST."
            )

        result = {
            "max_slots": MAX_TBT_SYMBOLS,
            "active_total": active_total,
            "free_slots": max(0, MAX_TBT_SYMBOLS - active_total),
            "pool_status": pool_status,
            "workers_active": workers_active,
            "workers_total": workers_total,
            "current_session": current_session,
            "session_state": session_state,
            "session_note": session_note,
            "schedule": {
                "cash_close": _cash_close_t.strftime("%H:%M IST"),
                "derivative_close": _deriv_close_t.strftime("%H:%M IST"),
                "expiring_index_close": _exp_idx_close_t.strftime("%H:%M IST"),
            },
            "primary_focus": primary_focus,
            "last_atm_strikes": last_atm_strikes,
            "in_flight": in_flight_copy,
            "in_flight_without_tbt_subscription": [
                s for s in in_flight_copy if s not in subscribed_set
            ],
            "uncovered_exposure_symbols": [s for s in in_flight_copy if s not in subscribed_set],
            "depth_capabilities": {
                "nse_nfo": "TBT_50",
                "bse_bfo": "WS_DEPTH_5",
                "tbt_connections_verified": 3,
                "tbt_symbol_capacity": 15,
                "tbt_channels": "1..50",
            },
            "exposure_subscription_coverage": "COMPLETE"
            if all(s in subscribed_set for s in in_flight_copy)
            else "INCOMPLETE",
            "core_grid": core_grid_copy,
            "todays_expiry": todays_expiry_copy,
            "scout": scout_copy,
            "sector_scouts": sector_scouts_copy,
            "subscribed": subscribed_list,
            "slots": slots,
            "cooldowns": cooldowns_copy,
        }
        self._last_slots_status_cache = result
        self._last_slots_status_ts = time.time()
        return result

    def get_slot_allocation(self) -> dict[str, Any]:
        """Alias for get_active_slots_status."""
        return self.get_active_slots_status()

    def is_fresh_tbt_depth(self, target: Any, *, now: Optional[float] = None) -> bool:
        """Verify freshness of TBT depth snapshot or cached symbol."""
        if isinstance(target, dict):
            return is_fresh_tbt_depth(target, now=now)
        with self._depth_lock:
            snap = self._depth_cache.get(target) or self._depth_cache.get(
                str(target).split(":")[-1]
            )
        if not snap:
            return False
        return is_fresh_tbt_depth(snap, now=now)

    def get_50_depth(self, symbol: str, *, allow_rest_fallback: bool = False) -> dict[str, Any]:
        """
        Retrieve latest cached 50-depth for symbol.
        Defaults to strict in-memory lookup (0 REST calls).
        allow_rest_fallback: If True, falls back to L2 5-depth REST API.
        """
        from brokers.fyers import _to_fyers_symbol

        fyers_sym = _to_fyers_symbol(symbol)
        clean = symbol.split(":")[-1]

        with self._depth_lock:
            if symbol in self._depth_cache:
                return self._depth_cache[symbol]
            if fyers_sym in self._depth_cache:
                return self._depth_cache[fyers_sym]
            if clean in self._depth_cache:
                return self._depth_cache[clean]

        # Streaming 5-level DataSocket depth (channel 12): serves BFO/BSE (SENSEX/BANKEX) and overflow contracts
        try:
            from market.websocket import ws_manager

            ws_l2 = ws_manager.get_l2_depth(symbol) or ws_manager.get_l2_depth(fyers_sym)
            if ws_l2 and (ws_l2.get("bids") or ws_l2.get("asks")):
                conv = self._convert_l2_to_depth_format(symbol, ws_l2)
                conv["status"] = "DATA_SOCKET_5L"
                conv["transport"] = "DATA_SOCKET_5L"
                conv["depth_levels"] = 5
                return conv
        except Exception as e_ws5:
            logger.debug(
                f"[market.fyers_tbt_manager] WS 5L depth lookup skipped for {symbol}: {e_ws5}"
            )

        # Optional Fallback to Broker L2 5-depth REST API (only if explicitly allowed)
        if allow_rest_fallback:
            try:
                from brokers.session import get_data_broker

                brk = get_data_broker()
                if brk and hasattr(brk, "get_market_depth"):
                    d = brk.get_market_depth(symbol)
                    if d.get("status") == "ok":
                        return self._convert_l2_to_depth_format(symbol, d)
            except Exception as e_suppressed:
                logger.debug(
                    f"[market.fyers_tbt_manager] Non-fatal exception suppressed: {e_suppressed}"
                )

        return {
            "symbol": symbol,
            "status": "UNAVAILABLE",
            "message": "50-depth data stream awaiting live packets",
            "tbq": 0,
            "tsq": 0,
            "obi_50": 0.0,
            "density_score": 0.0,
            "bids": [],
            "asks": [],
            "bid_walls": [],
            "ask_walls": [],
        }

    def get_depth(self, symbol: str) -> dict[str, Any]:
        """Convenience alias for get_50_depth."""
        return self.get_50_depth(symbol)

    def _convert_l2_to_depth_format(self, symbol: str, l2: dict[str, Any]) -> dict[str, Any]:
        """Convert standard 5-level broker depth into compatible DOM structure."""
        raw_bids = l2.get("bids", []) or []
        raw_asks = l2.get("asks", []) or []

        bids = [
            {
                "level": i + 1,
                "price": float(b.get("price", 0.0)),
                "qty": int(b.get("volume", b.get("qty", 0))),
                "orders": int(b.get("orders", 1)),
            }
            for i, b in enumerate(raw_bids[:5])
            if float(b.get("price", 0.0)) > 0
        ]
        asks = [
            {
                "level": i + 1,
                "price": float(a.get("price", 0.0)),
                "qty": int(a.get("volume", a.get("qty", 0))),
                "orders": int(a.get("orders", 1)),
            }
            for i, a in enumerate(raw_asks[:5])
            if float(a.get("price", 0.0)) > 0
        ]

        tbq = int(l2.get("total_buy_qty", sum(b["qty"] for b in bids)))
        tsq = int(l2.get("total_sell_qty", sum(a["qty"] for a in asks)))
        denom = tbq + tsq
        obi = round((tbq - tsq) / max(1, denom), 4) if denom > 0 else 0.0

        ltp = float(l2.get("ltp", bids[0]["price"] if bids else 0.0))
        spread = round(asks[0]["price"] - bids[0]["price"], 2) if bids and asks else 0.0

        raw_ts = l2.get("timestamp") or l2.get("exch_feed_time") or l2.get("last_traded_time")
        try:
            packet_ts = int(float(raw_ts)) if raw_ts else None
        except (TypeError, ValueError):
            packet_ts = None
        now_wall = time.time()
        res = {
            "symbol": symbol,
            "status": "L2_FALLBACK",
            "timestamp": packet_ts if (packet_ts and packet_ts > 0) else int(now_wall),
            "timestamp_source": "L2_EXCHANGE"
            if (packet_ts and packet_ts > 0)
            else "LOCAL_WALLCLOCK_FALLBACK",
            "received_at": now_wall,
            "ltp": ltp,
            "spread": spread,
            "tbq": tbq,
            "tsq": tsq,
            "obi_50": obi,
            "density_score": round((len(bids) + len(asks)) / 10.0 * 100, 1),
            "bids_count": len(bids),
            "asks_count": len(asks),
            "bids": bids,
            "asks": asks,
            "bid_walls": [],
            "ask_walls": [],
            "has_bid_wall": False,
            "has_ask_wall": False,
            "fortress_bid_wall_confirmed": False,
            "fortress_ask_wall_confirmed": False,
            "spoof_trap_warning": None,
        }
        res["sentinel_intel"] = build_sentinel_decision_intel(res)
        return res

    def simulate_slippage(
        self,
        symbol: str,
        quantity: int,
        side: str = "BUY",
        max_age_seconds: Optional[float] = 3.0,
    ) -> dict[str, Any]:
        """
        Calculate volume-weighted fill price and slippage through the order book.
        Enforces depth freshness gate (max_age_seconds <= 3.0s) to prevent computing
        slippage against disconnected or stale order books.
        """
        depth = self.get_50_depth(symbol)
        now = time.time()
        if max_age_seconds is not None and "received_at" in depth:
            age = now - float(depth["received_at"])
            if age > max_age_seconds:
                return {
                    "status": "STALE_DEPTH",
                    "error": f"Order book depth is stale ({age:.1f}s > {max_age_seconds}s limit)",
                    "message": f"Order book depth is stale ({age:.1f}s > {max_age_seconds}s limit)",
                    "depth_age_seconds": round(age, 2),
                    "expected_vwap_price": None,
                }

        book = depth.get("asks", []) if side.upper() == "BUY" else depth.get("bids", [])
        if not book:
            return {"status": "UNAVAILABLE", "message": "Order book empty"}

        remaining = int(quantity)
        total_cost = 0.0
        levels_filled = 0
        top_price = book[0]["price"]

        for row in book:
            avail = row["qty"]
            price = row["price"]
            levels_filled += 1
            if remaining <= avail:
                total_cost += remaining * price
                remaining = 0
                break
            else:
                total_cost += avail * price
                remaining -= avail

        if remaining > 0:
            return {
                "status": "PARTIAL_FILL",
                "message": f"Order book exhausted. Remaining unfilled: {remaining} contracts",
                "requested_qty": quantity,
                "unfilled_qty": remaining,
            }

        vwap_fill = round(total_cost / max(1, quantity), 4)
        slippage_pts = round(abs(vwap_fill - top_price), 4)
        slippage_pct = round((slippage_pts / max(0.01, top_price)) * 100, 3)

        return {
            "status": "ok",
            "symbol": symbol,
            "side": side.upper(),
            "requested_qty": quantity,
            "top_of_book_price": top_price,
            "expected_vwap_price": vwap_fill,
            "estimated_slippage_pts": slippage_pts,
            "estimated_slippage_pct": slippage_pct,
            "depth_levels_swept": levels_filled,
        }

    def audit_candidate_depth(
        self,
        symbol: str,
        side: str = "BUY",
        lot_size: int = 65,
    ) -> dict[str, Any]:
        """
        Tier 2 Institutional 50-Depth Gatekeeper.
        Evaluates candidate setup quality, iceberg barriers, OBI-50, and liquidity density.
        """
        # Ensure symbol is registered for depth on order book
        tradable = resolve_tradable_tbt_symbol(symbol) or symbol
        self.subscribe([tradable])
        depth = self.get_50_depth(tradable)

        is_buy = side.upper() in ("BUY", "LONG")
        obi = float(depth.get("obi_50") or 0.0)
        density = float(depth.get("density_score") or 0.0)
        ltp = float(depth.get("ltp") or 0.0)

        findings = []
        penalties = 0
        bonuses = 0

        # 1. Order Book Imbalance (OBI-50)
        if is_buy:
            if obi >= 0.25:
                bonuses += 20
                findings.append(f"Strong bid absorption (OBI-50: +{obi:.2f})")
            elif obi <= -0.30:
                penalties += 35
                findings.append(f"Severe ask pressure overhead (OBI-50: {obi:.2f})")
        else:
            if obi <= -0.25:
                bonuses += 20
                findings.append(f"Strong ask distribution (OBI-50: {obi:.2f})")
            elif obi >= 0.30:
                penalties += 35
                findings.append(f"Strong bid support absorbing sells (OBI-50: +{obi:.2f})")

        # 2. Iceberg / Resting Wall Barrier Check
        ask_walls = depth.get("ask_walls", [])
        bid_walls = depth.get("bid_walls", [])

        if is_buy and ask_walls:
            # Check if wall is within 2.5% of LTP (immediate roadblock)
            near_walls = [w for w in ask_walls if ltp > 0 and w["price"] <= ltp * 1.025]
            if near_walls:
                top_w = near_walls[0]
                str_lbl = top_w.get("strength", "STRONG")
                penalties += 35 if str_lbl == "FORTRESS" else (30 if str_lbl == "STRONG" else 20)
                findings.append(
                    f"[{str_lbl}] Institutional Ask Wall capping upside at ₹{top_w['price']} "
                    f"({top_w['qty']:,} contracts, {top_w.get('book_share_pct', 0)}% book share)"
                )
            else:
                bonuses += 5
                findings.append("No immediate institutional ask walls within +2.5%")
        elif not is_buy and bid_walls:
            near_bid_walls = [w for w in bid_walls if ltp > 0 and w["price"] >= ltp * 0.975]
            if near_bid_walls:
                top_w = near_bid_walls[0]
                str_lbl = top_w.get("strength", "STRONG")
                penalties += 35 if str_lbl == "FORTRESS" else (30 if str_lbl == "STRONG" else 20)
                findings.append(
                    f"[{str_lbl}] Institutional Bid Floor blocking downside at ₹{top_w['price']} "
                    f"({top_w['qty']:,} contracts, {top_w.get('book_share_pct', 0)}% book share)"
                )

        # 3. Density / Liquidity Quality Check
        if density < 15.0 and depth.get("status") != "L2_FALLBACK":
            penalties += 25
            findings.append(f"Thin order book density ({density:.1f}% slots filled)")
        else:
            bonuses += 10
            findings.append(f"Adequate book liquidity density ({density:.1f}%)")

        # 4. Slippage Check for 1 standard lot
        slip = self.simulate_slippage(symbol, quantity=lot_size, side=side)
        if slip.get("status") == "ok":
            slip_pct = slip.get("estimated_slippage_pct", 0.0)
            if slip_pct > 0.45:
                penalties += 20
                findings.append(f"High market order impact slippage ({slip_pct:.2f}%)")
            else:
                bonuses += 10
                findings.append(f"Minimal execution slippage ({slip_pct:.2f}%)")
        elif slip.get("status") == "STALE_DEPTH":
            penalties += 15
            findings.append("Stale depth stream (slippage unverified)")

        raw_score = 50 + bonuses - penalties
        final_conviction = max(0, min(100, raw_score))

        verdict = (
            "PASS"
            if final_conviction >= 65
            else ("CAUTION" if final_conviction >= 45 else "REJECT")
        )

        return {
            "symbol": symbol,
            "side": side.upper(),
            "verdict": verdict,
            "depth_conviction_score": final_conviction,
            "obi_50": obi,
            "density_score": density,
            "findings": findings,
            "audit_timestamp": int(time.time()),
        }

    def get_realtime_orderbook_greeks(
        self,
        symbol: str,
        spot: Optional[float] = None,
        allow_rest_fallback: bool = False,
    ) -> dict[str, Any]:
        """Wrapper method on FyersTbtManager singleton to fuse 50-DOM and GEX/DEX."""
        return get_realtime_orderbook_greeks(
            symbol, spot=spot, allow_rest_fallback=allow_rest_fallback
        )


# Global Singleton Instance
fyers_tbt_manager = FyersTbtManager()


def promote_jit_tbt_scout(
    symbol: str, duration_sec: float = 60.0, reason: str = "PRE_INFLECTION"
) -> bool:
    """Convenience helper to promote a symbol to Fyers TBT 50-depth stream."""
    return fyers_tbt_manager.promote_jit_scout(symbol, duration_sec=duration_sec, reason=reason)


def get_realtime_orderbook_greeks(
    symbol: str,
    spot: Optional[float] = None,
    allow_rest_fallback: bool = False,
) -> dict[str, Any]:
    """
    Fuses real-time Fyers 50-level Level-3 Depth (DOM) with Gamma Exposure (GEX)
    and Dealer Delta Exposure (DEX) to compute Institutional Microstructure Wall Conviction.

    Cross-correlates:
      1. DOM Resting Bid Walls vs GEX Put Walls (Support Confluence).
      2. DOM Resting Ask Walls vs GEX Call Walls (Resistance Confluence).
      3. OBI-50 Order Book Imbalance vs DEX Net Delta Regime (Short-covering / Cascade risk).
    """
    from engine.alert_identity import canonical_alert_symbol

    clean_sym = canonical_alert_symbol(symbol)
    spot_val = float(spot or 0.0)

    # Resolve spot if not supplied
    if spot_val <= 0:
        try:
            from market.quotes import get_quote

            q = get_quote([clean_sym])
            q_obj = q.get(clean_sym) or (list(q.values())[0] if q else None)
            if q_obj:
                spot_val = float(
                    getattr(q_obj, "ltp", 0.0) or getattr(q_obj, "last_price", 0.0) or 0.0
                )
        except Exception as e_spot:
            logger.debug(f"[get_realtime_orderbook_greeks] Spot lookup note: {e_spot}")

    # Step 1: Query DOM 50-Depth
    depth_data = fyers_tbt_manager.get_50_depth(clean_sym, allow_rest_fallback=allow_rest_fallback)
    if (
        not depth_data or depth_data.get("status") == "UNAVAILABLE" or not depth_data.get("bids")
    ) and clean_sym in ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"):
        fut_sym = resolve_tradable_tbt_symbol(clean_sym)
        if fut_sym:
            depth_data = fyers_tbt_manager.get_50_depth(
                fut_sym, allow_rest_fallback=allow_rest_fallback
            )

    bids = depth_data.get("bids", []) or []
    asks = depth_data.get("asks", []) or []

    # Extract dominant resting walls
    bid_wall = None
    ask_wall = None
    if bids:
        bid_wall = max(bids, key=lambda b: (int(b.get("qty", 0)), int(b.get("orders", 1))))
    if asks:
        ask_wall = max(asks, key=lambda a: (int(a.get("qty", 0)), int(a.get("orders", 1))))

    obi_50 = float(depth_data.get("obi_50", 0.0) or 0.0)
    density_score = float(depth_data.get("density_score", 0.0) or 0.0)
    fortress_bid = bool(depth_data.get("fortress_bid_wall_confirmed", False))
    fortress_ask = bool(depth_data.get("fortress_ask_wall_confirmed", False))

    # Step 2: Query GEX & DEX Analysis
    call_wall = 0.0
    put_wall = 0.0
    gamma_flip = 0.0
    dex_regime = "BALANCED"
    dex_neutral = 0.0
    net_gex_cr = 0.0
    net_dex_cr = 0.0

    try:
        from analysis.gex import get_gex_analysis

        gex_res = get_gex_analysis(clean_sym, spot=spot_val if spot_val > 0 else None)
        if gex_res:
            call_wall = float(gex_res.call_wall or 0.0)
            put_wall = float(gex_res.put_wall or 0.0)
            gamma_flip = float(gex_res.gamma_flip or 0.0)
            dex_regime = str(getattr(gex_res, "dex_regime", "BALANCED"))
            dex_neutral = float(getattr(gex_res, "dex_neutral_level", 0.0) or 0.0)
            net_gex_cr = float(gex_res.total_net_gex_cr or 0.0)
            net_dex_cr = float(getattr(gex_res, "total_net_dex_cr", 0.0) or 0.0)
    except Exception as e_gex:
        logger.debug(f"[get_realtime_orderbook_greeks] GEX lookup note: {e_gex}")

    # Step 3: Compute Confluence between DOM walls and GEX walls
    bid_confluence = False
    ask_confluence = False
    step = 100.0 if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX") else 50.0

    if bid_wall and put_wall > 0:
        bid_p = float(bid_wall.get("price", 0.0))
        if abs(bid_p - put_wall) <= step * 1.2:
            bid_confluence = True

    if ask_wall and call_wall > 0:
        ask_p = float(ask_wall.get("price", 0.0))
        if abs(ask_p - call_wall) <= step * 1.2:
            ask_confluence = True

    # Step 4: Microstructure Wall Conviction Score (0 to 100)
    conviction = 50
    if bid_confluence:
        conviction += 20
    if ask_confluence:
        conviction += 20
    if fortress_bid or fortress_ask:
        conviction += 10
    if obi_50 > 0.25 and "SHORT_DELTA" in dex_regime:
        conviction += 12
    elif obi_50 < -0.25 and "LONG_DELTA" in dex_regime:
        conviction += 12
    conviction = max(10, min(98, conviction))

    # Step 5: Wall Bias & Actionable plain Synthesis
    if bid_confluence and obi_50 >= 0:
        wall_bias = "STRONG_SUPPORT_CONFIRMED"
        synthesis = (
            f"CONFLUENCE: Resting DOM Bid Wall at ₹{bid_wall.get('price', 0):,.1f} reinforces GEX Put Wall ₹{put_wall:,.0f}. "
            f"Institutional buyers provide solid double-layer cushion against downside."
        )
    elif ask_confluence and obi_50 <= 0:
        wall_bias = "STRONG_RESISTANCE_CONFIRMED"
        synthesis = (
            f"CONFLUENCE: Resting DOM Ask Wall at ₹{ask_wall.get('price', 0):,.1f} reinforces GEX Call Wall ₹{call_wall:,.0f}. "
            f"Heavy institutional sell supply acts as overhead ceiling."
        )
    elif obi_50 > 0.20 and "SHORT_DELTA" in dex_regime:
        wall_bias = "SQUEEZE_ALERT"
        synthesis = (
            f"SQUEEZE FUEL: Order book heavily bid (OBI {obi_50:+.2f}) with Dealer Short Delta ({net_dex_cr:+.1f} Cr). "
            f"Short covering squeeze likely on push above Call Wall ₹{call_wall:,.0f}."
        )
    elif obi_50 < -0.20 and "LONG_DELTA" in dex_regime:
        wall_bias = "CASCADE_ALERT"
        synthesis = (
            f"CASCADE RISK: Order book heavily offered (OBI {obi_50:+.2f}) with Dealer Long Delta ({net_dex_cr:+.1f} Cr). "
            f"Long liquidation cascade likely on breakdown below Put Wall ₹{put_wall:,.0f}."
        )
    else:
        wall_bias = "BALANCED_RANGE"
        synthesis = (
            f"BALANCED MICROSTRUCTURE: OBI {obi_50:+.2f} | Put Wall: ₹{put_wall:,.0f} | "
            f"Call Wall: ₹{call_wall:,.0f} | Gamma Flip: ₹{gamma_flip:,.0f}."
        )

    return {
        "symbol": clean_sym,
        "spot": spot_val,
        "dom_status": depth_data.get("status", "OK"),
        "obi_50": round(obi_50, 4),
        "density_score": round(density_score, 1),
        "dom_bid_wall": bid_wall,
        "dom_ask_wall": ask_wall,
        "fortress_bid_wall": fortress_bid,
        "fortress_ask_wall": fortress_ask,
        "gex_call_wall": call_wall,
        "gex_put_wall": put_wall,
        "gex_gamma_flip": gamma_flip,
        "dex_regime": dex_regime,
        "dex_neutral_level": dex_neutral,
        "total_net_gex_cr": round(net_gex_cr, 2),
        "total_net_dex_cr": round(net_dex_cr, 2),
        "bid_confluence": bid_confluence,
        "ask_confluence": ask_confluence,
        "microstructure_wall_conviction": conviction,
        "wall_bias": wall_bias,
        "synthesis": synthesis,
    }


def get_exchange_depth_capability(symbol: str) -> dict[str, Any]:
    """Return explicit market-depth transport capabilities per exchange (NSE/NFO vs BSE/BFO)."""
    raw = str(symbol or "").upper().strip()
    exch = (
        raw.split(":", 1)[0]
        if ":" in raw
        else ("BSE" if raw.startswith(("SENSEX", "BANKEX")) else "NSE")
    )
    if exch in ("BSE", "BFO"):
        return {
            "exchange": exch,
            "supports_50_depth_tbt": False,
            "feed_mode": "DATASOCKET_5_LEVEL",
            "reason": "FYERS 50-depth TBT covers NSE/NFO only; BSE/BFO contracts consume DataSocket 5-level depth.",
        }
    return {
        "exchange": exch,
        "supports_50_depth_tbt": True,
        "feed_mode": "TBT_50_LEVEL",
        "reason": "Supported NSE/NFO 50-level TBT order book.",
    }


def reset_all() -> None:
    """Uniform SSOT reset hook clearing TBT manager singleton slots & resolve caches."""
    inst = getattr(FyersTbtManager, "_instance", None)
    if inst is not None and hasattr(inst, "reset_for_testing"):
        inst.reset_for_testing()
    _tbt_resolve_ttl_cache.clear()
    with _TBT_SEG_WHITELIST_LOCK:
        _TBT_SEG_WHITELIST_CACHE.clear()
