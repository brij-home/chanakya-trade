"""
market/ws_subscription_manager.py
─────────────────────────────────
Persistent WebSocket Subscription Manager with LRU Capacity Management.

Fyers API Hard Constraints & Architecture:
  - WebSocket Data Socket supports up to 5,000 symbols concurrent real-time stream.
  - REST API rate limit is 10 requests / sec, 500 requests / min on Prime (500k req/day).
  - Subscription manager maintains up to 5,000 active symbols with LRU eviction for dynamic additions.
  - Permanently maintains core benchmarks, commodities, and top F&O equities.
  - Persists subscription state to disk so service restarts restore all feeds instantly with zero REST calls.
"""

from __future__ import annotations

import json
import logging
from config.discovery_policy import allows_context_symbol, get_discovery_policy
import os
import threading
import time
from collections import OrderedDict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

MAX_WS_SUBSCRIPTIONS = (
    4999  # Fyers API v3 Data Socket strictly enforces < 5,000 symbols (code -99 at 5000+)
)

# Permanent base set: key indices/commodities + top liquid institutional equities
CORE_BASE_SYMBOLS: list[str] = [
    # Benchmark & Sectoral Indices
    "NSE:NIFTY50-INDEX",
    "NSE:NIFTYBANK-INDEX",
    "NSE:MIDCPNIFTY-INDEX",
    "NSE:FINNIFTY-INDEX",
    "BSE:SENSEX-INDEX",
    "NSE:INDIAVIX-INDEX",
    "NSE:NIFTYIT-INDEX",
    "NSE:NIFTYAUTO-INDEX",
    "NSE:NIFTYPHARMA-INDEX",
    "NSE:NIFTYFMCG-INDEX",
    "NSE:NIFTYMETAL-INDEX",
    "NSE:NIFTYENERGY-INDEX",
    "NSE:NIFTYREALTY-INDEX",
    "NSE:NIFTYINFRA-INDEX",
    "NSE:NIFTYPSE-INDEX",
    # MCX Commodities
    "MCX:CRUDEOIL",
    "MCX:NATURALGAS",
    "MCX:GOLD",
    "MCX:SILVER",
    "MCX:COPPER",
    "MCX:ZINC",
    # Top Tier Institutional Equities & Liquid F&O
    "NSE:RELIANCE-EQ",
    "NSE:HDFCBANK-EQ",
    "NSE:ICICIBANK-EQ",
    "NSE:INFY-EQ",
    "NSE:TCS-EQ",
    "NSE:ITC-EQ",
    "NSE:LT-EQ",
    "NSE:SBIN-EQ",
    "NSE:BHARTIARTL-EQ",
    "NSE:AXISBANK-EQ",
    "NSE:KOTAKBANK-EQ",
    "NSE:TMPV-EQ",
    "NSE:MARUTI-EQ",
    "NSE:BAJFINANCE-EQ",
    "NSE:HINDUNILVR-EQ",
    "NSE:SUNPHARMA-EQ",
    "NSE:TITAN-EQ",
    "NSE:TATASTEEL-EQ",
    "NSE:NTPC-EQ",
    "NSE:POWERGRID-EQ",
    "NSE:M&M-EQ",
    "NSE:ASIANPAINT-EQ",
    "NSE:ULTRACEMCO-EQ",
    "NSE:COALINDIA-EQ",
    "NSE:BAJAJFINSV-EQ",
    "NSE:ONGC-EQ",
    "NSE:ADANIENT-EQ",
    "NSE:ADANIPORTS-EQ",
    "NSE:HCLTECH-EQ",
    "NSE:WIPRO-EQ",
    "NSE:JSWSTEEL-EQ",
    "NSE:GRASIM-EQ",
    "NSE:HINDALCO-EQ",
    "NSE:DIVISLAB-EQ",
    "NSE:CIPLA-EQ",
    "NSE:DRREDDY-EQ",
    "NSE:BPCL-EQ",
    "NSE:EICHERMOT-EQ",
    "NSE:TATACONSUM-EQ",
    "NSE:HEROMOTOCO-EQ",
]

# Dynamically populate liquid taxonomy equities, official F&O universe, and benchmarks
try:
    from config.constants import (
        INDEX_GG4_DESK_WS_SYMBOLS,
        INDEX_SCREENER_DESK_WS_SYMBOLS,
        INDEX_SCREENER_SCREENER_CAP,
    )
    from config.market_universes import FNO_EQUITY_SYMBOLS, FNO_INDEX_SYMBOLS
    from config.discovery_policy import (
        allows_context_symbol as _allows_ctx,
        get_discovery_policy as _get_dp,
        get_screener_desk_equities as _get_scr_eq,
    )
    from analysis.universe import SECTOR_TAXONOMY
    from market.instruments import resolve_corporate_alias
    from market.symbol_master import resolve_fyers_equity_symbol
    from market.indices import INDEX_INSTRUMENTS
    import json
    from pathlib import Path

    _init_policy = _get_dp()

    if _init_policy.index_gg4_desk:
        import os as _os_ws

        _gg4_base: list[str] = list(INDEX_GG4_DESK_WS_SYMBOLS)
        if _os_ws.environ.get("GG4_CONSTITUENT_CONTEXT", "").strip() == "1":
            from config.discovery_policy import get_index_gg4_constituents as _get_gg4_const

            for _cs in sorted(_get_gg4_const()):
                _eq_sym = resolve_fyers_equity_symbol(resolve_corporate_alias(_cs), exch="NSE")
                if _eq_sym and _eq_sym not in _gg4_base:
                    _gg4_base.append(_eq_sym)
        CORE_BASE_SYMBOLS[:] = _gg4_base
    elif _init_policy.index_screener_desk:
        _scr_base: list[str] = list(INDEX_SCREENER_DESK_WS_SYMBOLS)
        for _s in _get_scr_eq(
            cap=INDEX_SCREENER_SCREENER_CAP, include_constituents=True, non_blocking=True
        ):
            _eq_sym = resolve_fyers_equity_symbol(resolve_corporate_alias(_s), exch="NSE")
            if _eq_sym and _eq_sym not in _scr_base:
                _scr_base.append(_eq_sym)
        CORE_BASE_SYMBOLS[:] = _scr_base
    else:
        # 1. Authoritative F&O Single-Stock Equities & Benchmarks
        for _s in sorted(FNO_EQUITY_SYMBOLS):
            _clean = resolve_corporate_alias(_s)
            _eq_sym = resolve_fyers_equity_symbol(_clean, exch="NSE")
            if _eq_sym and _eq_sym not in CORE_BASE_SYMBOLS:
                if not _init_policy.fno_only or _allows_ctx(_eq_sym):
                    CORE_BASE_SYMBOLS.append(_eq_sym)

        for _idx in sorted(FNO_INDEX_SYMBOLS):
            _mapped = INDEX_INSTRUMENTS.get(_idx)
            if _mapped and _mapped not in CORE_BASE_SYMBOLS:
                if not _init_policy.fno_only or _allows_ctx(_mapped):
                    CORE_BASE_SYMBOLS.append(_mapped)

        # 2. Sectoral Taxonomies & Broad Index (seeded only in BALANCED full-market mode;
        # FNO_PRIORITY and FNO_ONLY keep CORE_BASE_SYMBOLS focused on F&O/Indices and admit cash symbols dynamically on demand)
        if _init_policy.profile == "BALANCED":
            for _sec_info in SECTOR_TAXONOMY.values():
                for _s in _sec_info.get("symbols", []):
                    _clean = resolve_corporate_alias(_s)
                    _eq_sym = resolve_fyers_equity_symbol(_clean, exch="NSE")
                    if _eq_sym and _eq_sym not in CORE_BASE_SYMBOLS:
                        CORE_BASE_SYMBOLS.append(_eq_sym)

            _tot_path = Path("data/universes/nifty_total_market.json")
            if _tot_path.exists():
                with open(_tot_path, "r", encoding="utf-8") as _f_tot:
                    _tot_data = json.load(_f_tot)
                for _item in _tot_data:
                    _raw_sym = _item.get("symbol", "").strip().upper()
                    if _raw_sym:
                        _clean = resolve_corporate_alias(_raw_sym)
                        _eq_sym = resolve_fyers_equity_symbol(_clean, exch="NSE")
                        if _eq_sym and _eq_sym not in CORE_BASE_SYMBOLS:
                            CORE_BASE_SYMBOLS.append(_eq_sym)

        if _init_policy.fno_only:
            _filtered_core = [s for s in CORE_BASE_SYMBOLS if _allows_ctx(s)]
            if len(_filtered_core) >= 40:
                CORE_BASE_SYMBOLS[:] = _filtered_core
except Exception as e:
    logger.warning(f"Could not load universe into CORE_BASE_SYMBOLS: {e}")

from config.paths import app_data_path


import re

_VALID_OPTION_RE = re.compile(
    r"^[A-Za-z0-9_&]+?(\d{2})([A-Za-z]{3}|[1-9ONDond]\d{2}|\d{4})(\d+)(CE|PE)$"
)

WEEKLY_OPT_RE = re.compile(r"^([A-Za-z0-9_&]+?)(\d{2})([1-9ONDond])(\d{2})(\d+)(CE|PE)$")
MONTHLY_OPT_RE = re.compile(r"^([A-Za-z0-9_&]+?)(\d{2})([A-Za-z]{3})(\d+)(CE|PE)$")
FUT_RE = re.compile(r"^([A-Za-z0-9_&]+?)(\d{2})([A-Za-z]{3})FUT$")

WEEKLY_MONTH_MAP: dict[str, int] = {
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "O": 10,
    "N": 11,
    "D": 12,
}
MONTH_NAME_MAP: dict[str, int] = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}


def _calc_monthly_expiry_date(
    exch: str, underlying: str, yr: int, mo: int, is_option: bool = False
) -> date:
    """Calculate the precise monthly expiry date for NSE, BSE, MCX, or CDS."""
    from market.instruments import _calc_monthly_expiry_date as _inst_calc

    return _inst_calc(exch, underlying, yr, mo, is_option=is_option)


def parse_contract_expiry(symbol: str) -> Optional[date]:
    """
    Parse the official expiry date from any Indian market derivative contract symbol.
    Delegates to institutional SSOT market.instruments.parse_derivative_contract.
    """
    from market.instruments import parse_derivative_contract

    parsed = parse_derivative_contract(symbol)
    return parsed.expiry_date if parsed else None


def is_contract_expired(symbol: str, ref_dt: Optional[datetime] = None) -> bool:
    """
    Determine if a derivative contract is expired relative to current IST market time.
    Delegates to institutional SSOT market.instruments.is_contract_expired.
    """
    from market.instruments import is_contract_expired as _inst_is_contract_expired

    return _inst_is_contract_expired(symbol, ref_dt=ref_dt)


# Known structurally blacklisted symbols: instruments rejected by Fyers Data Socket
# with error -300 that are NOT handled by the CORPORATE_ALIASES rename map.
# Do NOT add renamed/rebranded tickers here — use CORPORATE_ALIASES in market/instruments.py
# (e.g. ZOMATO→ETERNAL is already in CORPORATE_ALIASES so NSE:ZOMATO-EQ never reaches this gate).
_WS_SYMBOL_BLACKLIST = {
    "NSE:NIFTYFPI-INDEX",  # SEBI-suspended index; not available on Fyers Data Socket
}


def is_valid_ws_symbol(symbol: str) -> bool:
    """Validate that symbol conforms to Fyers/Exchange format before dispatching to WebSocket."""
    if not symbol or not isinstance(symbol, str):
        return False
    s = symbol.strip()
    if not s or " " in s or "\t" in s or "\n" in s:
        return False
    if s.count(":") > 1:
        return False
    if s in _WS_SYMBOL_BLACKLIST:
        return False

    clean_name = s.split(":")[-1] if ":" in s else s

    # 1. Any option contract (ending in CE or PE with digits) MUST match valid expiry structure
    if (clean_name.endswith("CE") or clean_name.endswith("PE")) and any(
        c.isdigit() for c in clean_name
    ):
        if not _VALID_OPTION_RE.match(clean_name):
            return False

    # 2. Reject index names disguised with equity segment suffixes (e.g. NSE:NIFTY-EQ)
    _idx_base_names = {
        "NIFTY",
        "NIFTY50",
        "NIFTY 50",
        "BANKNIFTY",
        "NIFTYBANK",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
        "INDIAVIX",
        "INDIA VIX",
    }
    if "-" in clean_name:
        base_part, suffix_part = clean_name.rsplit("-", 1)
        if suffix_part in ("EQ", "BE", "SM", "BZ") and base_part.strip() in _idx_base_names:
            return False

    # 3. Reject unnormalized NSE/BSE equities that have hyphens without valid segment suffix
    if "-EQ-INDEX" in clean_name or "-INDEX-INDEX" in clean_name or "-BE-INDEX" in clean_name:
        return False
    if (s.startswith("NSE:") or s.startswith("BSE:")) and "-" in clean_name:
        if not clean_name.endswith(("-EQ", "-INDEX", "-BE", "-SM", "-BZ", "-GB")):
            return False

    return True


def get_active_index_options_grid(
    num_strikes_per_side: int = 5, ref_time: Optional[datetime] = None
) -> list[str]:
    """Return actual listed CE/PE pairs around fresh prices, including active expiries."""
    from config.constants import INDEX_GG4_DESK_ROOTS, INDEX_SCREENER_DESK_ROOTS, IST
    from config.discovery_policy import get_discovery_policy
    from engine.option_resolver import INDEX_SYMBOLS
    from market.contract_selection import get_subscription_option_grid

    now = ref_time or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    _idx_pol = get_discovery_policy()
    if _idx_pol.index_gg4_desk:
        if os.environ.get("INDEX_OPTION_STREAM_EXTENDED", "").strip() == "1":
            roots = tuple(dict.fromkeys(INDEX_GG4_DESK_ROOTS + ("FINNIFTY", "MIDCPNIFTY")))
        else:
            roots = INDEX_GG4_DESK_ROOTS
    elif _idx_pol.index_screener_desk:
        roots = INDEX_SCREENER_DESK_ROOTS
    else:
        roots = tuple(sorted(INDEX_SYMBOLS))
    grid: list[str] = []
    for underlying in roots:
        grid.extend(
            get_subscription_option_grid(
                underlying,
                strikes_per_side=num_strikes_per_side,
                as_of=now if ref_time is not None else None,
            )
        )
    return list(dict.fromkeys(grid))


def get_active_index_futures_grid(ref_time: Optional[datetime] = None) -> list[str]:
    """Return master-listed front-month Index Futures strictly within active discovery scope."""
    from config.constants import INDEX_GG4_DESK_ROOTS, INDEX_SCREENER_DESK_ROOTS, IST
    from config.discovery_policy import get_discovery_policy
    from config.market_universes import FNO_INDEX_SYMBOLS
    from market.contract_selection import get_listed_contracts

    policy = get_discovery_policy()
    if not policy.allows("FNO_INDEX"):
        return []
    now = ref_time or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    if policy.index_gg4_desk:
        roots = (
            tuple(dict.fromkeys(INDEX_GG4_DESK_ROOTS + ("FINNIFTY", "MIDCPNIFTY")))
            if os.environ.get("INDEX_OPTION_STREAM_EXTENDED", "").strip() == "1"
            else INDEX_GG4_DESK_ROOTS
        )
    elif policy.index_screener_desk:
        roots = INDEX_SCREENER_DESK_ROOTS
    else:
        roots = tuple(sorted(FNO_INDEX_SYMBOLS))

    out: list[str] = []
    for root in roots:
        try:
            contracts = get_listed_contracts(root, as_of=now)
            futs = [c for c in contracts if c.option_type == "FUT"]
            if futs and is_valid_ws_symbol(futs[0].symbol) and futs[0].symbol not in out:
                out.append(futs[0].symbol)
        except Exception as exc_if:
            logger.debug(
                f"[WsSubManager] Index future master resolution skipped for {root}: {exc_if}"
            )
    return out


def get_active_stock_futures_grid(
    stocks: Optional[list[str]] = None,
    ref_time: Optional[datetime] = None,
) -> list[str]:
    """Return actual listed active front-month Index & Stock Futures for streaming screener feeds.

    Strictly uses canonical master contracts (`get_listed_contracts`), never calendar guesses.
    Excluded in `INDEX_GG4_DESK` and `STANDARD` (100-symbol) plan to protect slot capacity.
    """
    from config.constants import INDEX_SCREENER_DESK_ROOTS, INDEX_SCREENER_SCREENER_CAP, IST
    from config.discovery_policy import get_discovery_policy, get_screener_desk_equities
    from config.market_universes import FNO_EQUITY_SYMBOLS, FNO_INDEX_SYMBOLS
    from market.contract_selection import get_listed_contracts

    policy = get_discovery_policy()
    if policy.index_gg4_desk:
        return []
    if not policy.allows("FNO_STOCK") and not policy.allows("FNO_INDEX"):
        return []

    now = ref_time or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)

    plan = os.environ.get("FYERS_PLAN", "PRIME").upper()
    try:
        from market.fyers_rate_gate import get_fyers_rate_gate

        gate_diag = get_fyers_rate_gate().get_diagnostics()
        plan = str(gate_diag.get("plan") or plan).upper()
    except Exception as exc_rg:
        logger.debug(f"[WsSubManager] RateGate plan lookup skipped for futures grid: {exc_rg}")
    if plan == "STANDARD":
        return []

    if stocks is None:
        if policy.index_screener_desk:
            roots = list(INDEX_SCREENER_DESK_ROOTS) + get_screener_desk_equities(
                cap=INDEX_SCREENER_SCREENER_CAP, include_constituents=True, non_blocking=True
            )
        else:
            roots = sorted(FNO_INDEX_SYMBOLS) + sorted(FNO_EQUITY_SYMBOLS)
    else:
        roots = list(stocks)

    futures_grid: list[str] = []
    seen_roots: set[str] = set()
    for root in roots:
        clean_r = (
            str(root or "")
            .upper()
            .replace("NSE:", "")
            .replace("BSE:", "")
            .replace("-EQ", "")
            .strip()
        )
        if not clean_r or clean_r in seen_roots:
            continue
        seen_roots.add(clean_r)
        try:
            contracts = get_listed_contracts(clean_r, as_of=now)
            fut_contracts = [c for c in contracts if c.option_type == "FUT"]
            if fut_contracts:
                fut_sym = fut_contracts[0].symbol
                if is_valid_ws_symbol(fut_sym) and fut_sym not in futures_grid:
                    futures_grid.append(fut_sym)
        except Exception as exc_fc:
            logger.debug(
                f"[WsSubManager] Futures master resolution skipped for {clean_r}: {exc_fc}"
            )

    return futures_grid


def get_active_stock_options_grid(
    stocks: Optional[list[str]] = None,
    num_strikes_per_side: int = 2,
    max_expiries: int = 1,
    ref_time: Optional[datetime] = None,
) -> list[str]:
    """Return actual listed CE/PE pairs around fresh spot prices for top liquid F&O stocks.

    Pre-seeds ATM +- 2 strikes into WebSocket subscriptions to guarantee sub-millisecond
    in-memory quote hits for high-velocity stock option setups with zero REST latency.
    """
    from config.constants import IST
    from config.discovery_policy import get_discovery_policy
    from market.contract_selection import fresh_underlying_price, get_subscription_option_grid
    from market.quotes import get_quote

    if not get_discovery_policy().allows("FNO_STOCK"):
        return []

    now = ref_time or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)

    if stocks is None:
        from config.constants import INDEX_SCREENER_SCREENER_CAP
        from config.discovery_policy import get_screener_desk_equities
        from market.universe_depth_radar import LIQUID_FNO_LEADERS, TOP_FNO_STOCKS

        _pol_stk = get_discovery_policy()
        plan = os.environ.get("FYERS_PLAN", "PRIME").upper()
        try:
            from market.fyers_rate_gate import get_fyers_rate_gate

            gate_diag = get_fyers_rate_gate().get_diagnostics()
            plan = str(gate_diag.get("plan") or plan).upper()
            if int(gate_diag.get("daily_429_strikes_data", 0) or 0) >= 2 or bool(
                gate_diag.get("minute_shield_active", False)
            ):
                return []
        except Exception as exc_rg:
            logger.debug(f"[WsSubManager] RateGate plan lookup skipped: {exc_rg}")

        if stocks is None and plan == "STANDARD":
            return []

        if _pol_stk.index_screener_desk:
            target_stocks = get_screener_desk_equities(
                cap=INDEX_SCREENER_SCREENER_CAP,
                include_constituents=False,
                non_blocking=True,
            )[:INDEX_SCREENER_SCREENER_CAP]
        else:
            limit = 30 if plan == "PRIME" else 15
            screener_seeds: list[str] = []
            try:
                from market.fyers_screener_funnel import get_fyers_screener_focus_snapshot

                snap = get_fyers_screener_focus_snapshot(include_eod=False)
                if snap.provenance != "UNAVAILABLE":
                    screener_seeds = list(
                        dict.fromkeys(
                            (snap.options_hot_underlyings or [])[:12]
                            + (snap.derivatives_oi_leaders or [])[:10]
                            + (snap.liquid_leaders or [])[:12]
                        )
                    )
            except Exception as exc_opt_scr:
                logger.debug(f"[WsSubManager] Screener option-grid seeds skipped: {exc_opt_scr}")

            merged = list(
                dict.fromkeys(
                    screener_seeds
                    + LIQUID_FNO_LEADERS[:10]
                    + (TOP_FNO_STOCKS if not screener_seeds else [])
                )
            )
            target_stocks = merged[:limit]
    else:
        target_stocks = stocks

    if not target_stocks:
        return []

    from market.indices import INDEX_INSTRUMENTS
    from market.instruments import COMMODITY_SYMBOLS, CURRENCY_SYMBOLS

    # Batch quote resolution for all target stocks in 1 single call to avoid sequential latency
    instruments = []
    filtered_stocks = []
    for s in target_stocks:
        clean_s = str(s).upper().replace("NSE:", "").replace("MCX:", "").replace("-EQ", "").strip()
        if clean_s in COMMODITY_SYMBOLS or clean_s in CURRENCY_SYMBOLS:
            continue
        filtered_stocks.append(s)
        instruments.append(INDEX_INSTRUMENTS.get(clean_s, f"NSE:{clean_s}-EQ"))
    target_stocks = filtered_stocks
    if not target_stocks:
        return []
    try:
        quotes_map = get_quote(instruments, ws_only=True)
    except Exception as exc:
        logger.debug(f"[WsSubManager] WS batch quote fetch for stock options grid: {exc}")
        quotes_map = {}

    grid: list[str] = []
    for underlying in target_stocks:
        clean = underlying.upper().replace("NSE:", "").replace("-EQ", "").strip()
        instrument = INDEX_INSTRUMENTS.get(clean, f"NSE:{clean}-EQ")
        quote = quotes_map.get(instrument) or quotes_map.get(clean)
        spot = fresh_underlying_price(quote, as_of=now, max_age_seconds=300.0) if quote else None

        sub_grid = get_subscription_option_grid(
            clean,
            strikes_per_side=num_strikes_per_side,
            max_expiries=max_expiries,
            as_of=now if ref_time is not None else None,
            spot=spot,
        )
        grid.extend(sub_grid)

    return list(dict.fromkeys(grid))


def get_active_commodity_grid(ref_time: datetime | None = None) -> list[str]:
    """Active MCX/CDS futures plus master-listed near-ATM commodity options.

    Option symbols are never assembled from a calendar suffix or a default price.
    A grid is emitted only when the published master lists both sides of a strike
    and a fresh front-month quote anchors it. Historical/simulated reference times
    cannot be served from today's master, so they return futures only.
    """
    from datetime import datetime

    from config.constants import IST

    now = ref_time or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)

    from brokers.fyers import _resolve_commodity_contract, _resolve_currency_contract

    comm_symbols = [
        _resolve_commodity_contract("CRUDEOIL", ref_time=now),
        _resolve_commodity_contract("CRUDEOILM", ref_time=now),
        _resolve_commodity_contract("NATURALGAS", ref_time=now),
        _resolve_commodity_contract("NATGASMINI", ref_time=now),
        _resolve_commodity_contract("GOLD", ref_time=now),
        _resolve_commodity_contract("GOLDM", ref_time=now),
        _resolve_commodity_contract("SILVER", ref_time=now),
        _resolve_commodity_contract("SILVERM", ref_time=now),
        _resolve_commodity_contract("COPPER", ref_time=now),
        _resolve_commodity_contract("ZINC", ref_time=now),
        _resolve_currency_contract("USDINR"),
        _resolve_currency_contract("EURINR"),
    ]

    if ref_time is None:
        from market.contract_selection import get_commodity_option_grid

        for u in ("CRUDEOIL", "NATURALGAS", "GOLD", "SILVER"):
            comm_symbols.extend(get_commodity_option_grid(u, strikes_per_side=2, as_of=now))

    # Authoritative pre-subscription filter: drop symbols the published master does
    # not list. A degraded snapshot may hide a newly listed contract, so it only
    # prunes futures; it never invents a replacement symbol.
    if ref_time is None:
        from market.symbol_master import load_master

        masters: dict[str, dict | None] = {}
        for name in ("MCX_COM", "NSE_CD"):
            try:
                masters[name] = load_master(name, offline_fallback=False)
            except Exception as exc:
                logger.warning(f"[ws_sub_manager] {name} master unavailable for pruning: {exc}")
                masters[name] = None
        kept = []
        for symbol in comm_symbols:
            if symbol.startswith("MCX:"):
                master = masters["MCX_COM"]
            elif symbol.startswith("NSE:"):
                master = masters["NSE_CD"]
            else:
                master = None
            # An unavailable master cannot prove a symbol unlisted; keep it rather
            # than dropping possibly valid exposure or discovery contracts.
            if not master or symbol in master:
                kept.append(symbol)
        pruned = len(comm_symbols) - len(kept)
        if pruned > 0:
            logger.info(
                f"[ws_sub_manager] Proactive pre-subscription filter pruned {pruned} unlisted commodity/CDS contracts before broker dispatch."
            )
        comm_symbols = kept

    return comm_symbols


def _get_cache_path() -> Path:
    cache_dir = app_data_path("cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / "ws_active_subscriptions.json"


class WsSubscriptionManager:
    """
    Manages WebSocket subscriptions with persistent state and LRU eviction.
    """

    @staticmethod
    def _resolve_plan_ws_cap() -> int:
        try:
            from market.fyers_rate_gate import get_fyers_rate_gate

            raw = int(getattr(get_fyers_rate_gate(), "data_socket_symbols", 5000) or 5000)
            return (raw - 1) if raw > 100 else max(1, raw)
        except Exception:
            return MAX_WS_SUBSCRIPTIONS

    def __init__(self, max_subscriptions: Optional[int] = None) -> None:
        self._explicit_max_subscriptions = max_subscriptions is not None
        self._max_subscriptions = (
            int(max_subscriptions) if max_subscriptions is not None else self._resolve_plan_ws_cap()
        )
        self._lock = threading.RLock()
        self._core_symbols: set[str] = {s for s in CORE_BASE_SYMBOLS if allows_context_symbol(s)}
        # Dynamic subscriptions tracked in OrderedDict for LRU eviction: symbol -> timestamp
        self._dynamic_symbols: OrderedDict[str, float] = OrderedDict()
        self._anchored_spots: dict[str, float] = {}
        self._purposes: dict[str, str] = {}
        self._load_from_disk()

    def recalibrate_capacity(self, max_subscriptions: Optional[int] = None) -> int:
        """Update live subscription cap cleanly when switching FYERS PRIME <-> STANDARD."""
        with self._lock:
            if max_subscriptions is not None:
                self._explicit_max_subscriptions = True
                self._max_subscriptions = max(1, int(max_subscriptions))
            elif not self._explicit_max_subscriptions:
                self._max_subscriptions = self._resolve_plan_ws_cap()
            return self._max_subscriptions

    def seed_active_derivatives(self, ws_client: Optional[Any] = None) -> list[str]:
        """
        Pre-seed active Index Options grid (NIFTY, BANKNIFTY, FINNIFTY, SENSEX),
        top Liquid Stock Options grid, and MCX Commodities into the persistent WebSocket subscription registry.
        Leverages Fyers Prime 5,000 capacity to ensure 100% in-memory quote hits.
        """
        plan = os.environ.get("FYERS_PLAN", "PRIME").upper()
        try:
            from market.fyers_rate_gate import get_fyers_rate_gate

            plan = str((get_fyers_rate_gate().get_diagnostics() or {}).get("plan") or plan).upper()
        except Exception as exc_rg:
            logger.debug("[WsSubManager] RateGate plan check skipped: %s", exc_rg)
        is_prime_wide = plan == "PRIME" and self._max_subscriptions >= 3000
        idx_strikes_side = 12 if is_prime_wide else 5
        stock_strikes_side = 3 if is_prime_wide else 2
        policy = get_discovery_policy()
        options_grid = get_active_index_options_grid(num_strikes_per_side=idx_strikes_side)
        stock_options_grid = (
            get_active_stock_options_grid(num_strikes_per_side=stock_strikes_side)
            if policy.allows("FNO_STOCK")
            else []
        )
        index_futures_grid = get_active_index_futures_grid() if is_prime_wide else []
        futures_grid: list[str] = list(index_futures_grid)
        if is_prime_wide and not policy.index_gg4_desk:
            stk_futs = get_active_stock_futures_grid()
            existing_slots = len(
                self._core_symbols | set(options_grid) | set(stock_options_grid) | set(futures_grid)
            )
            safe_budget = max(0, int(self._max_subscriptions * 0.85) - existing_slots)
            if len(stk_futs) > safe_budget:
                stk_futs = stk_futs[:safe_budget]
            futures_grid.extend(s for s in stk_futs if s not in futures_grid)
        commodity_grid = get_active_commodity_grid() if policy.allows("COMMODITY") else []
        to_add = [
            s
            for s in (options_grid + stock_options_grid + futures_grid + commodity_grid)
            if is_valid_ws_symbol(s)
        ]

        with self._lock:
            new_syms = [s for s in to_add if s not in self._core_symbols]
            self._core_symbols.update(to_add)
            for fs in futures_grid:
                f_key = fs.upper().strip()
                if self._purposes.get(f_key) != "EXPOSURE":
                    self._purposes[f_key] = "FNO_FUTURE"

        if new_syms:
            self._save_to_disk()
            logger.info(
                f"[WsSubManager] Pre-seeded {len(to_add)} active derivatives (IndexOptions={len(options_grid)}, StockOptions={len(stock_options_grid)}, Futures={len(futures_grid)}, Comm={len(commodity_grid)})"
            )

        if ws_client and to_add:
            try:
                if hasattr(ws_client, "subscribe"):
                    import inspect

                    sig = inspect.signature(ws_client.subscribe)
                    if "record_in_manager" in sig.parameters:
                        ws_client.subscribe(to_add, record_in_manager=False)
                    else:
                        ws_client.subscribe(to_add)
            except Exception as exc:
                logger.warning(f"[WsSubManager] Error subscribing pre-seeded derivatives: {exc}")

        return to_add

    def _load_from_disk(self) -> None:
        """Load persisted subscriptions from previous run and auto-cleanse expired contracts."""
        path = _get_cache_path()
        now_wall = time.time()
        for stale_tmp in path.parent.glob("ws_active_subscriptions_*.tmp"):
            try:
                if (now_wall - stale_tmp.stat().st_mtime) > 120.0:
                    stale_tmp.unlink(missing_ok=True)
            except OSError as exc_tmp:
                logger.debug(
                    f"[WsSubManager] Stale tmp cleanup skipped for {stale_tmp.name}: {exc_tmp}"
                )
        if not path.exists():
            return
        try:
            from market.websocket import _to_ws_symbol

            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded_dynamic = data.get("dynamic", [])
            loaded_core = data.get("core", [])
            loaded_purposes = (
                data.get("purposes", {}) if isinstance(data.get("purposes"), dict) else {}
            )
            now = time.time()
            sanitized_needed = False

            with self._lock:
                for p_sym, p_tag in loaded_purposes.items():
                    if isinstance(p_sym, str) and isinstance(p_tag, str):
                        p_clean = p_sym.upper().strip()
                        if is_contract_expired(p_clean):
                            sanitized_needed = True
                            continue
                        self._purposes[p_clean] = p_tag.upper().strip()
                in_test = bool(
                    os.environ.get("PYTEST_CURRENT_TEST")
                    or os.environ.get("CHANAKYA_TESTING") == "1"
                )
                for raw_sym in loaded_dynamic:
                    sym = _to_ws_symbol(raw_sym)
                    if not sym or not is_valid_ws_symbol(sym) or is_contract_expired(sym):
                        sanitized_needed = True
                        continue
                    is_exp_tagged = self._purposes.get(str(sym or "").upper().strip()) == "EXPOSURE"
                    _disk_pol = get_discovery_policy()
                    if (
                        not in_test
                        and not is_exp_tagged
                        and not str(sym).endswith(("CE", "PE", "FUT"))
                        and (
                            not allows_context_symbol(sym)
                            or (_disk_pol.index_screener_desk and sym not in CORE_BASE_SYMBOLS)
                        )
                    ):
                        sanitized_needed = True
                        continue
                    if sym != raw_sym:
                        sanitized_needed = True
                    if sym not in self._core_symbols:
                        self._dynamic_symbols[sym] = now

                # Cleanse expired & legacy non-core cash bloat from loaded core (retain active CORE_BASE_SYMBOLS,
                # derivatives, or explicitly tagged EXPOSURE items)
                _disk_pol = get_discovery_policy()
                for raw_sym in loaded_core:
                    sym = _to_ws_symbol(raw_sym)
                    if sym != raw_sym:
                        sanitized_needed = True
                    if sym not in CORE_BASE_SYMBOLS:
                        is_exp_tagged = (
                            self._purposes.get(str(sym or "").upper().strip()) == "EXPOSURE"
                        )
                        is_deriv = str(sym or "").endswith(("CE", "PE", "FUT"))
                        if (
                            not sym
                            or is_contract_expired(sym)
                            or not is_valid_ws_symbol(sym)
                            or (not is_exp_tagged and not is_deriv)
                            or (
                                (_disk_pol.index_gg4_desk or _disk_pol.index_screener_desk)
                                and not is_exp_tagged
                                and not allows_context_symbol(sym)
                            )
                        ):
                            sanitized_needed = True
                            self._core_symbols.discard(raw_sym)
                            self._core_symbols.discard(sym)
                        else:
                            self._core_symbols.add(sym)
                    elif (
                        not _disk_pol.index_gg4_desk
                        or allows_context_symbol(sym)
                        or self._purposes.get(str(sym or "").upper().strip()) == "EXPOSURE"
                    ):
                        self._core_symbols.add(sym)

                # Prune orphan purpose tags no longer present in core/dynamic
                active_upper = {s.upper().strip() for s in self._core_symbols} | {
                    s.upper().strip() for s in self._dynamic_symbols
                }
                for p_sym in list(self._purposes.keys()):
                    if p_sym not in active_upper and self._purposes.get(p_sym) != "EXPOSURE":
                        del self._purposes[p_sym]
                        sanitized_needed = True

            delegated_to_compute = False
            try:
                from config.runtime_profile import is_broker_ws_delegated_to_compute

                delegated_to_compute = bool(is_broker_ws_delegated_to_compute())
            except Exception as e_role:
                logger.debug(f"[WsSubManager] Process role check skipped: {e_role}")

            if sanitized_needed and not delegated_to_compute:
                self._save_to_disk()
            if (
                not delegated_to_compute
                and not os.environ.get("PYTEST_CURRENT_TEST")
                and os.environ.get("CHANAKYA_TESTING") != "1"
            ):
                self.cleanse_closed_session_derivatives()
            logger.info(
                f"[WsSubManager] Restored {len(self._dynamic_symbols)} dynamic and {len(self._core_symbols)} core subscriptions from disk (sanitized={sanitized_needed})"
            )
        except Exception as exc:
            logger.warning(
                f"[WsSubManager] Failed loading disk subscriptions from {path}: {exc}",
                exc_info=True,
            )

    def cleanse_expired_derivatives(self, ws_client: Optional[Any] = None) -> list[str]:
        """
        Scan all registered subscriptions (core derivatives and dynamic symbols),
        identify and unregister expired options and futures contracts.
        Permanent baseline equities and indices are strictly preserved.
        Purges expired ticks from memory and syncs state to disk.
        """
        purged: list[str] = []
        with self._lock:
            # Scan core derivatives (preserve CORE_BASE_SYMBOLS)
            for sym in list(self._core_symbols):
                if sym not in CORE_BASE_SYMBOLS and is_contract_expired(sym):
                    self._core_symbols.discard(sym)
                    purged.append(sym)

            # Scan dynamic symbols
            for sym in list(self._dynamic_symbols.keys()):
                if is_contract_expired(sym):
                    del self._dynamic_symbols[sym]
                    purged.append(sym)

            purposes_pruned = 0
            for sym in purged:
                if self._purposes.pop(sym.upper().strip(), None) is not None:
                    purposes_pruned += 1
            for p_sym in list(self._purposes.keys()):
                if is_contract_expired(p_sym):
                    del self._purposes[p_sym]
                    purposes_pruned += 1

            if purged or purposes_pruned:
                self._save_to_disk()

        if purged:
            logger.info(
                f"[WsSubManager] Cleanse purged {len(purged)} expired derivative contracts from registry"
            )
            # Unsubscribe from WebSocket
            client = ws_client
            if client is None:
                try:
                    from market.websocket import ws_manager

                    if ws_manager.connected:
                        client = ws_manager
                except Exception:
                    client = None

            if client and hasattr(client, "unsubscribe"):
                try:
                    client.unsubscribe(purged)
                except Exception as exc:
                    logger.warning(f"[WsSubManager] Failed to unsubscribe purged contracts: {exc}")

            # Purge from live tick cache in RAM
            try:
                from market.websocket import ws_manager

                ws_manager.purge_symbols(purged)
            except Exception as e_purge:
                logger.debug(f"[WsSubManager] Tick cache purge error: {e_purge}")

        return purged

    def cleanse_closed_session_derivatives(self, ws_client: Optional[Any] = None) -> list[str]:
        """
        At derivative market close, evict closed daytime NSE & BSE derivative contracts (CE/PE/FUT)
        from both core derivatives and dynamic subscriptions to liberate WebSocket slots and memory
        for evening commodity and currency trading.
        Permanent baseline equities, indices, and active MCX commodities are strictly preserved.
        """
        try:
            from market.calendar import is_market_open
            import os

            if (is_market_open("NFO") or is_market_open("NSE")) and not os.environ.get(
                "CHANAKYA_TESTING"
            ):
                return []
        except Exception as e_mkt_open:
            logger.debug(
                f"[market.ws_subscription_manager] is_market_open suppressed: {e_mkt_open}"
            )

        def _is_closed_daytime_deriv(s: str) -> bool:
            return s.startswith(("NSE:", "BSE:", "NFO:", "BFO:")) and (
                s.endswith("CE") or s.endswith("PE") or s.endswith("FUT")
            )

        purged: list[str] = []
        with self._lock:
            # 1. Cleanse daytime NSE/BSE options and futures from dynamic subscriptions
            for sym in list(self._dynamic_symbols.keys()):
                if _is_closed_daytime_deriv(sym):
                    del self._dynamic_symbols[sym]
                    purged.append(sym)

            # 2. Cleanse daytime NSE/BSE options and futures from core subscriptions
            # (CORE_BASE_SYMBOLS like cash equities and benchmark indices are strictly preserved)
            for sym in list(self._core_symbols):
                if sym not in CORE_BASE_SYMBOLS and _is_closed_daytime_deriv(sym):
                    self._core_symbols.discard(sym)
                    purged.append(sym)

            for sym in purged:
                self._purposes.pop(sym.upper().strip(), None)

            if purged:
                self._save_to_disk()

        if purged:
            logger.info(
                f"[WsSubManager] Session cleanse purged {len(purged)} closed daytime NSE/BSE derivative contracts from live socket"
            )
            client = ws_client
            if client is None:
                try:
                    import sys

                    ws_mod = sys.modules.get("market.websocket")
                    ws_mgr_obj = getattr(ws_mod, "ws_manager", None) if ws_mod is not None else None
                    if ws_mgr_obj is not None and getattr(ws_mgr_obj, "connected", False):
                        client = ws_mgr_obj
                except Exception as e_ws_lookup:
                    logger.debug(f"[WsSubManager] ws_manager lookup error: {e_ws_lookup}")
                    client = None

            if client and hasattr(client, "unsubscribe"):
                try:
                    client.unsubscribe(purged)
                except Exception as exc:
                    logger.warning(
                        f"[WsSubManager] Failed to unsubscribe closed daytime options/futures: {exc}"
                    )

            # Purge from live tick cache in RAM
            try:
                import sys

                ws_mod = sys.modules.get("market.websocket")
                ws_mgr_obj = getattr(ws_mod, "ws_manager", None) if ws_mod is not None else None
                if ws_mgr_obj is not None:
                    ws_mgr_obj.purge_symbols(purged)
            except Exception as e_purge:
                logger.debug(f"[WsSubManager] Tick cache purge error: {e_purge}")

        return purged

    def revolve_active_derivatives(
        self, ws_client: Optional[Any] = None, drift_pct_threshold: float = 1.0
    ) -> dict[str, Any]:
        """
        Active spot drift revolver for index options grid.
        Monitors underlying spots (NIFTY, BANKNIFTY, SENSEX, FINNIFTY, MIDCPNIFTY).
        If spot drifts >= drift_pct_threshold (default 1.0%), or upon initial anchor,
        regenerates ATM strike options grid, subscribes new strikes, and prunes stale expired items.
        """
        # Step 1: Always cleanse any expired contracts first
        cleansed = self.cleanse_expired_derivatives(ws_client=ws_client)

        revolved: list[str] = []
        underlying_spots: dict[str, float] = {}
        drift_detected = False

        from market.quotes import get_ltp

        indices = {
            "NIFTY": "NSE:NIFTY50-INDEX",
            "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
            "MIDCPNIFTY": "NSE:MIDCPNIFTY-INDEX",
            "SENSEX": "BSE:SENSEX-INDEX",
            "FINNIFTY": "NSE:FINNIFTY-INDEX",
        }

        for idx_name, sym in indices.items():
            curr_ltp = get_ltp(sym) or get_ltp(idx_name)
            if not curr_ltp or curr_ltp <= 0:
                continue
            underlying_spots[idx_name] = curr_ltp
            anchored = self._anchored_spots.get(idx_name)
            if anchored is None:
                self._anchored_spots[idx_name] = curr_ltp
                drift_detected = True
                revolved.append(idx_name)
            else:
                pct_drift = abs(curr_ltp - anchored) / anchored * 100.0
                if pct_drift >= drift_pct_threshold:
                    self._anchored_spots[idx_name] = curr_ltp
                    drift_detected = True
                    revolved.append(idx_name)

        if drift_detected or not self._anchored_spots:
            self.seed_active_derivatives(ws_client=ws_client)

        return {
            "cleansed_count": len(cleansed),
            "cleansed_symbols": cleansed,
            "drift_detected": drift_detected,
            "revolved_indices": revolved,
            "anchored_spots": dict(self._anchored_spots),
            "total_subscribed": len(self.get_all_desired_subscriptions()),
        }

    def _save_to_disk(self, target_path: Optional[Path] = None) -> None:
        """Save active subscription list atomically to disk outside self._lock."""
        from engine.storage.atomic_json import atomic_write_json

        path = target_path if target_path is not None else _get_cache_path()
        try:
            with self._lock:
                payload = {
                    "core": list(self._core_symbols),
                    "dynamic": list(self._dynamic_symbols.keys()),
                    "purposes": dict(self._purposes),
                }
            atomic_write_json(path, payload, indent=2, fsync=False)
        except Exception as exc:
            logger.warning(f"[WsSubManager] Failed saving disk subscriptions: {exc}", exc_info=True)

    def _schedule_disk_save(self, target_path: Optional[Path] = None) -> None:
        """Offload subscription registry save off hot WS receive threads."""
        path = target_path if target_path is not None else _get_cache_path()
        ex = getattr(self, "_save_executor", None)
        if ex is None or getattr(ex, "_shutdown", False):
            from concurrent.futures import ThreadPoolExecutor

            ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="WsSub-Save")
            self._save_executor = ex
        ex.submit(self._save_to_disk, path)

    def remove_invalid_symbols(
        self, invalid_symbols: list[str], *, async_persist: bool = False
    ) -> None:
        """Purge invalid symbols returned by broker from core and dynamic subscriptions and persist."""
        changed = False
        with self._lock:
            for s in invalid_symbols:
                _WS_SYMBOL_BLACKLIST.add(s)
                if s in self._dynamic_symbols:
                    del self._dynamic_symbols[s]
                    changed = True
                if s in self._core_symbols:
                    self._core_symbols.discard(s)
                    changed = True
        if changed:
            if async_persist:
                self._schedule_disk_save()
            else:
                self._save_to_disk()
            logger.info(
                f"[WsSubManager] Purged {len(invalid_symbols)} invalid symbols from subscription registry and blacklisted: {invalid_symbols}"
            )

    def get_all_desired_subscriptions(self) -> list[str]:
        """Return full list of desired subscriptions (core + dynamic)."""
        with self._lock:
            all_syms = list(self._core_symbols) + list(self._dynamic_symbols.keys())
            return list(dict.fromkeys(all_syms))

    def add_subscriptions(self, symbols: list[str], ws_client: Optional[Any] = None) -> list[str]:
        """
        Add symbols to desired subscriptions.
        If capacity (180) exceeded, evicts oldest dynamic symbols.
        Subscribes to ws_client if provided.
        Returns list of newly added symbols.
        """
        import time
        from market.websocket import _to_ws_symbol, is_valid_ws_symbol

        now = time.time()
        to_add: list[str] = []
        to_evict: list[str] = []

        with self._lock:
            for s in symbols:
                ws_sym = _to_ws_symbol(s)
                if not is_valid_ws_symbol(ws_sym):
                    continue
                if ws_sym in self._core_symbols:
                    continue

                if ws_sym in self._dynamic_symbols:
                    # Move to end (most recently used)
                    self._dynamic_symbols.move_to_end(ws_sym)
                    self._dynamic_symbols[ws_sym] = now
                else:
                    self._dynamic_symbols[ws_sym] = now
                    to_add.append(ws_sym)

            # Check capacity
            current_total = len(self._core_symbols) + len(self._dynamic_symbols)
            while current_total > self._max_subscriptions and self._dynamic_symbols:
                oldest_sym, _ = self._dynamic_symbols.popitem(last=False)
                to_evict.append(oldest_sym)
                current_total -= 1

        if to_add or to_evict:
            self._save_to_disk()

        if ws_client:
            if to_evict:
                try:
                    ws_client.unsubscribe(to_evict)
                    logger.info(f"[WsSubManager] Evicted {len(to_evict)} LRU subscriptions")
                except Exception as exc:
                    logger.warning(
                        f"[WsSubManager] Failed to unsubscribe evicted: {exc}", exc_info=True
                    )
            if to_add:
                try:
                    if hasattr(ws_client, "subscribe"):
                        import inspect

                        sig = inspect.signature(ws_client.subscribe)
                        if "record_in_manager" in sig.parameters:
                            ws_client.subscribe(to_add, record_in_manager=False)
                        else:
                            ws_client.subscribe(to_add)
                except Exception as exc:
                    logger.warning(
                        f"[WsSubManager] Failed to subscribe new symbols: {exc}", exc_info=True
                    )

        return to_add

    def on_ws_connected(self, ws_client: Any) -> None:
        """Called upon WebSocket connection to restore all active subscriptions."""
        desired = self.get_all_desired_subscriptions()
        if desired and ws_client:
            try:
                if hasattr(ws_client, "subscribe"):
                    import inspect

                    sig = inspect.signature(ws_client.subscribe)
                    if "record_in_manager" in sig.parameters:
                        ws_client.subscribe(desired, record_in_manager=False)
                    else:
                        ws_client.subscribe(desired)
                logger.info(
                    f"[WsSubManager] Restored {len(desired)} WebSocket subscriptions on connection"
                )
            except Exception as exc:
                logger.warning(f"[WsSubManager] Error subscribing on connect: {exc}", exc_info=True)

    def assign_subscription_purpose(self, symbol: str, purpose: str) -> None:
        """Tag a subscription with an explicit operational purpose."""
        if not symbol:
            return
        with self._lock:
            self._purposes[symbol.upper().strip()] = (
                str(purpose or "UNKNOWN_LEGACY").upper().strip()
            )

    def reconcile_subscription_purposes(
        self, active_exposure_symbols: Optional[list[str]] = None
    ) -> dict[str, str]:
        """Classify active subscriptions into explicit operational purpose buckets without deleting legacy items."""
        exposure_set = {s.upper().strip() for s in (active_exposure_symbols or []) if s}
        try:
            from config.market_universes import FNO_EQUITY_SYMBOLS

            fno_set = {str(s).upper().strip() for s in FNO_EQUITY_SYMBOLS}
        except Exception as e_fno:
            logger.debug(f"[WsSubManager] FNO_EQUITY_SYMBOLS lookup skipped: {e_fno}")
            fno_set = set()
        try:
            from market.rule_schedule import FNO_SCHEDULED_ADDITIONS

            scheduled_fno_set = {str(s).upper().strip() for s in FNO_SCHEDULED_ADDITIONS}
        except Exception as e_sched:
            logger.debug(f"[WsSubManager] FNO_SCHEDULED_ADDITIONS lookup skipped: {e_sched}")
            scheduled_fno_set = set()

        has_explicit_exposures = active_exposure_symbols is not None
        with self._lock:
            all_syms = self._core_symbols | set(self._dynamic_symbols.keys())
            for sym in all_syms:
                su = sym.upper().strip()
                if su in exposure_set:
                    self._purposes[su] = "EXPOSURE"
                elif su in self._purposes and self._purposes[su] not in (
                    "UNKNOWN_LEGACY",
                    "FNO_STOCK",
                    "CONTEXT_CASH",
                    "COMMODITY",
                    *(("EXPOSURE",) if has_explicit_exposures else ()),
                ):
                    continue
                elif su.endswith("-INDEX"):
                    self._purposes[su] = "INDEX"
                elif su.startswith(("NSE:", "BSE:", "NFO:", "BFO:")) and su.endswith("FUT"):
                    self._purposes[su] = "FNO_FUTURE"
                elif su.startswith(("NSE:", "BSE:", "NFO:", "BFO:")) and su.endswith(("CE", "PE")):
                    self._purposes[su] = "OPTION_GRID"
                elif su.startswith("MCX:"):
                    self._purposes[su] = (
                        "COMMODITY" if allows_context_symbol(su) else "UNKNOWN_LEGACY"
                    )
                elif (su.startswith("NSE:") or su.startswith("BSE:")) and (
                    su.endswith("-EQ") or su.endswith("-BE")
                ):
                    bare = su.split(":", 1)[1].rsplit("-", 1)[0]
                    if bare in fno_set:
                        self._purposes[su] = "FNO_STOCK"
                    elif bare in scheduled_fno_set or allows_context_symbol(su):
                        self._purposes[su] = "CONTEXT_CASH"
                    else:
                        self._purposes[su] = "UNKNOWN_LEGACY"
                elif allows_context_symbol(su):
                    self._purposes[su] = "CONTEXT_CASH"
                else:
                    self._purposes[su] = "UNKNOWN_LEGACY"
            return {k: self._purposes.get(k, "UNKNOWN_LEGACY") for k in all_syms}

    def get_subscribed_futures_map(self) -> dict[str, str]:
        """Return mapping of canonical underlying root -> subscribed active front-month FUT symbol."""
        from market.instruments import parse_derivative_contract

        out: dict[str, str] = {}
        with self._lock:
            all_syms = list(self._core_symbols) + list(self._dynamic_symbols.keys())
        for sym in all_syms:
            su = str(sym or "").upper().strip()
            if not su.endswith("FUT") or not su.startswith(("NSE:", "BSE:", "NFO:", "BFO:")):
                continue
            parsed = parse_derivative_contract(su)
            if parsed and parsed.underlying and parsed.underlying not in out:
                out[parsed.underlying] = su
        return out

    def get_diagnostics(self) -> dict[str, Any]:
        """Return WebSocket subscription capacity, metrics, and breakdown."""
        self.reconcile_subscription_purposes()
        with self._lock:
            core_syms = set(self._core_symbols)
            dyn_syms = set(self._dynamic_symbols)
            recent_dynamic = list(self._dynamic_symbols.keys())[-10:]
            anchored = dict(self._anchored_spots)
            max_subs = self._max_subscriptions
            purposes_copy = {
                s: self._purposes.get(s.upper().strip(), "UNKNOWN_LEGACY")
                for s in (core_syms | dyn_syms)
            }

        core_count = len(core_syms)
        dynamic_count = len(dyn_syms)
        total = core_count + dynamic_count
        util_pct = round(total / max_subs * 100, 1) if max_subs else 0.0
        profile = get_discovery_policy().profile
        retained_out_of_scope = (
            [s for s in (core_syms | dyn_syms) if not allows_context_symbol(s)]
            if profile == "FNO_ONLY"
            else []
        )
        by_purpose: dict[str, int] = {}
        for tag in purposes_copy.values():
            by_purpose[tag] = by_purpose.get(tag, 0) + 1
        unknown_legacy_symbols = sorted(
            s for s, tag in purposes_copy.items() if tag == "UNKNOWN_LEGACY"
        )

        return {
            "max_capacity": max_subs,
            "total_subscribed": total,
            "core_count": core_count,
            "dynamic_count": dynamic_count,
            "utilization_pct": util_pct,
            "recent_symbols": recent_dynamic,
            "anchored_spots": anchored,
            "discovery_profile": profile,
            "by_purpose": by_purpose,
            "unknown_legacy_symbols": unknown_legacy_symbols,
            "retained_out_of_scope_symbols": retained_out_of_scope,
        }

    def _collect_active_exposure_symbols(
        self,
        *,
        allow_local_only: bool = False,
    ) -> tuple[list[str], Optional[str]]:
        """Collect WS-formatted symbols with active positions or active alerts.

        Returns `(symbols, failure_reason)`. In EXECUTE mode, an unreachable
        execution broker fails closed (`failure_reason != None`) unless
        `allow_local_only=True`.
        """
        from market.websocket import _to_ws_symbol

        exposure_syms: set[str] = set()
        mode = os.environ.get("TRADING_MODE", "PAPER").upper().strip()

        def _add_symbol(raw_sym: Any) -> None:
            if not raw_sym:
                return
            s_up = str(raw_sym).upper().strip()
            exposure_syms.add(s_up)
            ws_sym = _to_ws_symbol(s_up)
            if ws_sym:
                exposure_syms.add(ws_sym.upper().strip())

        try:
            from brokers.session import get_execution_broker

            exec_broker = get_execution_broker()
            if exec_broker is not None:
                for pos in exec_broker.get_positions() or []:
                    if getattr(pos, "quantity", 0) != 0:
                        _add_symbol(getattr(pos, "symbol", None))
        except Exception as exc:
            if mode == "EXECUTE" and not allow_local_only:
                return sorted(exposure_syms), f"BROKER_UNAVAILABLE: {exc}"
            logger.debug(f"[WsSubManager] Execution broker position check skipped: {exc}")

        try:
            from engine.paper import PaperBroker

            for pos in PaperBroker().get_positions() or []:
                if getattr(pos, "quantity", 0) != 0:
                    _add_symbol(getattr(pos, "symbol", None))
        except Exception as exc:
            logger.debug(f"[WsSubManager] Paper position check skipped: {exc}")

        try:
            from engine.auto_alert_engine import get_auto_alert_engine

            for alert in get_auto_alert_engine().get_alerts(limit=500, view_mode="ACTIVE") or []:
                if getattr(alert, "is_archived", False) or getattr(alert, "is_invalidated", False):
                    continue
                _add_symbol(getattr(alert, "contract_symbol", None))
                _add_symbol(getattr(alert, "symbol", None))
        except Exception as exc:
            logger.debug(f"[WsSubManager] Active alert exposure check skipped: {exc}")

        return sorted(exposure_syms), None

    def reconcile_and_prune_out_of_scope(
        self,
        active_exposure_symbols: Optional[list[str]] = None,
        *,
        ws_client: Optional[Any] = None,
        allow_local_only: bool = False,
    ) -> dict[str, Any]:
        """Reconcile subscription purposes against real exposures and prune unexposed legacy items.

        Preserves any symbol holding an open position or active alert (marking it EXPOSURE)
        and retains context-allowed F&O/index/constituent symbols. In EXECUTE mode without
        explicit `active_exposure_symbols`, fails closed if the execution broker cannot be queried.
        """
        if active_exposure_symbols is not None:
            resolved_exposures = [str(s).upper().strip() for s in active_exposure_symbols if s]
        else:
            resolved_exposures, failure = self._collect_active_exposure_symbols(
                allow_local_only=allow_local_only,
            )
            if failure:
                diag = self.get_diagnostics()
                return {
                    "status": "SKIPPED_BROKER_UNAVAILABLE",
                    "reason": failure,
                    "pruned_count": 0,
                    "pruned_symbols": [],
                    "exposure_count": len(resolved_exposures),
                    "remaining_out_of_scope_count": len(
                        diag.get("retained_out_of_scope_symbols", [])
                    ),
                }

        self.reconcile_subscription_purposes(active_exposure_symbols=resolved_exposures)
        profile = get_discovery_policy().profile
        if profile != "FNO_ONLY":
            diag = self.get_diagnostics()
            return {
                "status": "SKIPPED_NON_STRICT_PROFILE",
                "discovery_profile": profile,
                "pruned_count": 0,
                "pruned_symbols": [],
                "exposure_count": len(resolved_exposures),
                "remaining_out_of_scope_count": len(diag.get("retained_out_of_scope_symbols", [])),
            }

        exposure_set = set(resolved_exposures)
        pruned: list[str] = []
        with self._lock:
            all_syms = sorted(self._core_symbols | set(self._dynamic_symbols.keys()))
            for sym in all_syms:
                su = sym.upper().strip()
                if su in exposure_set:
                    self._purposes[su] = "EXPOSURE"
                    continue
                if not allows_context_symbol(sym):
                    pruned.append(sym)
                    self._core_symbols.discard(sym)
                    self._dynamic_symbols.pop(sym, None)
                    self._purposes.pop(su, None)

        if pruned:
            self._save_to_disk()
            target_client = ws_client
            if target_client is None:
                try:
                    from market.websocket import ws_manager as _global_ws

                    target_client = _global_ws
                except Exception:
                    target_client = None
            if target_client is not None:
                try:
                    if hasattr(target_client, "unsubscribe"):
                        target_client.unsubscribe(pruned)
                    if hasattr(target_client, "purge_symbols"):
                        target_client.purge_symbols(pruned)
                except Exception as exc:
                    logger.warning(
                        f"[WsSubManager] Error unsubscribing pruned legacy symbols: {exc}"
                    )
            logger.info(
                f"[WsSubManager] Reconciled exposures ({len(exposure_set)}) and pruned "
                f"{len(pruned)} unexposed out-of-scope legacy subscriptions."
            )

        diag = self.get_diagnostics()
        return {
            "status": "RECONCILED",
            "discovery_profile": profile,
            "pruned_count": len(pruned),
            "pruned_symbols": pruned,
            "exposure_count": len(exposure_set),
            "total_subscribed": diag.get("total_subscribed", 0),
            "remaining_out_of_scope_count": len(diag.get("retained_out_of_scope_symbols", [])),
        }


# Global singleton
ws_subscription_manager = WsSubscriptionManager()


def get_ws_subscription_manager() -> WsSubscriptionManager:
    return ws_subscription_manager
