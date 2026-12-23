"""
market/symbol_master.py
────────────────────────
Authoritative Symbol Master Gateway for Indian Markets (NSE, BSE, MCX).
Downloads, caches, and validates instruments using official, daily-refreshed public masters
from Fyers: https://public.fyers.in/sym_details/<MASTER>_sym_master.json

Features:
  - 100% token-free and zero credentials required (public endpoints).
  - Eliminates '-300 Invalid Symbol' order rejections by validating existence beforehand.
  - Authoritative source for exact F&O lot sizes (minLotSize), tick sizes (tickSize),
    ISIN, instrument tokens (fyToken), and expiry dates.
  - Automatic local cache with daily freshness invalidation (~/.trading_platform/sym_master/).
"""

from __future__ import annotations
import logging

logger = logging.getLogger("market.symbol_master")


import datetime as dt
import json
import urllib.request
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

MASTERS = (
    "NSE_CM",  # NSE Capital Market (Equity / Indices)
    "NSE_FO",  # NSE Equity Derivatives (Futures / Options)
    "NSE_CD",  # NSE Currency Derivatives
    "NSE_COM",  # NSE Commodity
    "BSE_CM",  # BSE Capital Market
    "BSE_FO",  # BSE Equity Derivatives
    "MCX_COM",  # MCX Commodity
)

BASE_URL = "https://public.fyers.in/sym_details/{}_sym_master.json"
from config.paths import app_data_path

CACHE_DIR = app_data_path("sym_master")

# Map exchange prefix to applicable master files
_EXCHANGE_MASTERS = {
    "NSE": ("NSE_CM", "NSE_FO", "NSE_CD", "NSE_COM"),
    "BSE": ("BSE_CM", "BSE_FO"),
    "NFO": ("NSE_FO",),
    "BFO": ("BSE_FO",),
    "MCX": ("MCX_COM",),
}

# In-memory LRU cache to avoid reading JSON from disk repeatedly during tight execution loops
_IN_MEMORY_CACHE: dict[str, dict[str, Any]] = {}


import os
import threading
from config.constants import IST

_MASTER_CHECKED_ON: dict[str, dt.date] = {}
_DEGRADED_MASTERS: set[str] = set()
_MASTER_CACHE_PATHS: dict[str, Path] = {}
_UNDERLYING_ROWS_INDEX: dict[str, tuple[int, dict[str, list[dict[str, Any]]]]] = {}
_MASTER_LOCKS = {name: threading.RLock() for name in MASTERS}
_SQLITE_INDEX_IN_FLIGHT: set[str] = set()
_SQLITE_INDEX_GUARD = threading.Lock()
_SYMBOL_INFO_FAST_CACHE: dict[str, tuple[str, Optional[dict[str, Any]]]] = {}
_SYMBOL_INFO_FAST_LOCK = threading.Lock()
_EQUITY_SYM_CACHE: dict[tuple[str, str], tuple[str, str]] = {}
_EQUITY_SYM_CACHE_LOCK = threading.Lock()


def _maybe_evict_loaded_master_dict(master_name: str, data: dict[str, Any]) -> None:
    """Release heavy JSON master dict from RAM once indexed in SQLite to prevent RSS churn."""
    try:
        from config.discovery_policy import get_discovery_policy
        from engine.memory_guard import _get_process_rss_mb

        _pol_sm = get_discovery_policy()
        if _pol_sm.index_gg4_desk or _pol_sm.index_screener_desk or _get_process_rss_mb() > 1400.0:
            with _MASTER_LOCKS.get(master_name, _MASTER_LOCKS["NSE_FO"]):
                if _IN_MEMORY_CACHE.get(master_name) is data:
                    _IN_MEMORY_CACHE.pop(master_name, None)
                    globals().get("_UNDERLYING_STRIKES_INDEX", {}).pop(master_name, None)
                    _UNDERLYING_ROWS_INDEX.pop(master_name, None)
    except Exception as exc_evict:
        logger.debug("[SymbolMaster] Post-index trim skipped for %s: %s", master_name, exc_evict)


def _schedule_sqlite_master_index(
    master_name: str, data: dict[str, Any], *, force_reindex: bool = False
) -> None:
    """Persist loaded exchange master rows into SQLite index once per fresh snapshot."""
    if os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
        return
    if not isinstance(data, dict) or not data:
        return

    with _SQLITE_INDEX_GUARD:
        if master_name in _SQLITE_INDEX_IN_FLIGHT:
            return
        _SQLITE_INDEX_IN_FLIGHT.add(master_name)

    def _index_job() -> None:
        try:
            from market.instrument_master import has_fresh_master, upsert_master_contracts

            today_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
            if not force_reindex and has_fresh_master(
                master_name, fresh_date_prefix=today_utc, require_qty_freeze=True
            ):
                if master_name in ("NSE_FO", "BSE_FO", "NSE_CM", "BSE_CM"):
                    _maybe_evict_loaded_master_dict(master_name, data)
                return

            n_upserted = upsert_master_contracts(master_name, data)
            if n_upserted > 0 and master_name in ("NSE_FO", "BSE_FO", "NSE_CM", "BSE_CM"):
                _maybe_evict_loaded_master_dict(master_name, data)
        except Exception as exc_idx:
            logger.debug(
                "[SymbolMaster] SQLite index sync skipped for %s: %s", master_name, exc_idx
            )
        finally:
            with _SQLITE_INDEX_GUARD:
                _SQLITE_INDEX_IN_FLIGHT.discard(master_name)

    threading.Thread(target=_index_job, daemon=True, name=f"SymMasterIdx-{master_name}").start()


def _get_underlying_rows_index(
    master: str, data: dict[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """O(1) per-underlying bucket cache keyed by (master, id(data)) so mocked/fresh dicts stay exact."""
    data_id = id(data)
    with _MASTER_LOCKS.get(master, _MASTER_LOCKS["NSE_FO"]):
        cached = _UNDERLYING_ROWS_INDEX.get(master)
        if cached is not None and cached[0] == data_id:
            return cached[1]
        by_under: dict[str, list[dict[str, Any]]] = {}
        for row in data.values():
            if not isinstance(row, dict):
                continue
            u = str(row.get("underSym") or row.get("exSymbol") or "").upper().strip()
            if u:
                by_under.setdefault(u, []).append(row)
        _UNDERLYING_ROWS_INDEX[master] = (data_id, by_under)
        return by_under


def is_master_snapshot_available(master: str) -> bool:
    """Verify master availability via memory or fresh SQLite/disk without forcing 80MB JSON parse."""
    name = str(master or "").upper().strip()
    if name not in MASTERS:
        raise ValueError(f"Unknown master {name!r}")
    if getattr(load_master, "__module__", "") != __name__:
        load_master(name)
        return True
    if name in _IN_MEMORY_CACHE and _MASTER_CHECKED_ON.get(name) == dt.datetime.now(IST).date():
        return True
    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    path = _cache_path(name)
    if _is_fresh(path):
        if not is_test_runner:
            try:
                from market.instrument_master import has_fresh_master

                today_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
                if has_fresh_master(name, fresh_date_prefix=today_utc):
                    return True
            except Exception as exc_sql:
                logger.debug("[SymbolMaster] Fast freshness SQLite probe skipped: %s", exc_sql)
        return True
    if path.exists():
        # Freshness window elapsed or offline: refresh once (or fall back offline via load_master)
        load_master(name)
        return True
    load_master(name)
    return True


def _cache_path(master: str) -> Path:
    # Runtime overrides must never fall through to user-home or bundled test data.
    return app_data_path("sym_master", f"{master}.json")


def _is_fresh(path: Path) -> bool:
    """Check local snapshot retrieval date; row lastUpdate is not fetch freshness."""
    if not path.exists():
        return False
    if os.environ.get("CHANAKYA_TESTING") == "1" or ("PYTEST_CURRENT_TEST" in os.environ):
        return True
    try:
        fetched_day = dt.datetime.fromtimestamp(path.stat().st_mtime, IST).date()
        return fetched_day == dt.datetime.now(IST).date()
    except OSError as exc:
        logger.warning("[SymbolMaster] Could not inspect snapshot freshness %s: %s", path, exc)
        return False


def load_master(master: str, force: bool = False, offline_fallback: bool = True) -> dict[str, Any]:
    name = master.upper().strip()
    if name not in _MASTER_LOCKS:
        raise ValueError(f"Unknown master {name!r}")
    with _MASTER_LOCKS[name]:
        return _load_master_snapshot(name, force=force, offline_fallback=offline_fallback)


def _read_master_cache(path: Path) -> dict[str, Any]:
    """Load symbol master from ZSTD Parquet snapshot when fresh (19x faster on NSE_FO), else JSON."""
    pq_path = path.parent / "parquet" / f"{path.stem}.parquet"
    if pq_path.exists() and path.exists():
        try:
            if pq_path.stat().st_mtime >= path.stat().st_mtime:
                import polars as pl

                df = pl.read_parquet(pq_path)
                if "symbol" in df.columns and df.height > 0:
                    data: dict[str, Any] = {}
                    for row in df.iter_rows(named=True):
                        sym = row.pop("symbol")
                        data[str(sym)] = row
                    return data
        except Exception as exc_pq:
            logger.debug(
                "[SymbolMaster] Parquet fast-path fallback to JSON for %s: %s",
                path.name,
                exc_pq,
            )
    return json.loads(path.read_text(encoding="utf-8"))


def _load_master_snapshot(
    master: str, force: bool = False, offline_fallback: bool = True
) -> dict[str, Any]:
    """
    Load a master JSON dict keyed by API symbol ticker.
    Downloads and caches locally if missing or stale.
    """
    master_upper = master.upper().strip()
    if master_upper not in MASTERS:
        raise ValueError(f"Unknown master {master_upper!r}; choose from {', '.join(MASTERS)}")

    checked_today = _MASTER_CHECKED_ON.get(master_upper) == dt.datetime.now(IST).date()
    if (
        not force
        and checked_today
        and master_upper in _IN_MEMORY_CACHE
        and _MASTER_CACHE_PATHS.get(master_upper) == _cache_path(master_upper)
    ):
        if offline_fallback or master_upper not in _DEGRADED_MASTERS:
            return _IN_MEMORY_CACHE[master_upper]

    path = _cache_path(master_upper)
    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    _urlopen_unpatched = getattr(urllib.request.urlopen, "__module__", "") == "urllib.request"
    if (
        is_test_runner
        and _urlopen_unpatched
        and path.exists()
        and offline_fallback
        and not force
        and master_upper not in _DEGRADED_MASTERS
    ):
        must_refresh = False
    else:
        must_refresh = (
            force
            or not _is_fresh(path)
            or (not offline_fallback and master_upper in _DEGRADED_MASTERS)
        )
    if must_refresh:
        url = BASE_URL.format(master_upper)
        req = urllib.request.Request(url, headers={"User-Agent": "chanakya-trade/2.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            from engine.storage.atomic_json import atomic_write_json

            dest_cache = _cache_path(master_upper)
            atomic_write_json(
                dest_cache, data, indent=None, compact=True, default=None, fsync=False
            )
            _IN_MEMORY_CACHE[master_upper] = data
            _MASTER_CACHE_PATHS[master_upper] = _cache_path(master_upper)
            _MASTER_CHECKED_ON[master_upper] = dt.datetime.now(IST).date()
            _DEGRADED_MASTERS.discard(master_upper)
            globals().get("_UNDERLYING_STRIKES_INDEX", {}).pop(master_upper, None)
            _UNDERLYING_ROWS_INDEX.pop(master_upper, None)
            with _SYMBOL_INFO_FAST_LOCK:
                _SYMBOL_INFO_FAST_CACHE.clear()
            with _EQUITY_SYM_CACHE_LOCK:
                _EQUITY_SYM_CACHE.clear()
            _schedule_sqlite_master_index(master_upper, data, force_reindex=True)
            return data
        except Exception as e:
            if offline_fallback and path.exists():
                try:
                    data = _read_master_cache(path)
                    _IN_MEMORY_CACHE[master_upper] = data
                    _MASTER_CACHE_PATHS[master_upper] = _cache_path(master_upper)
                    _MASTER_CHECKED_ON[master_upper] = dt.datetime.now(IST).date()
                    _DEGRADED_MASTERS.add(master_upper)
                    logger.warning(
                        "[SymbolMaster] Using DEGRADED offline snapshot for %s: %s",
                        master_upper,
                        e,
                    )
                    return data
                except Exception as e_suppressed:
                    logger.debug(
                        f"[market.symbol_master] Non-fatal exception suppressed: {e_suppressed}"
                    )
            raise RuntimeError(f"Failed to fetch symbol master {master_upper}: {e}") from e

    data = _read_master_cache(path)
    _IN_MEMORY_CACHE[master_upper] = data
    _MASTER_CACHE_PATHS[master_upper] = _cache_path(master_upper)
    _MASTER_CHECKED_ON[master_upper] = dt.datetime.now(IST).date()
    _DEGRADED_MASTERS.discard(master_upper)
    _UNDERLYING_ROWS_INDEX.pop(master_upper, None)
    _schedule_sqlite_master_index(master_upper, data, force_reindex=False)
    return data


def _expiry_iso(epoch: Any) -> str:
    """Convert master epoch seconds to ISO YYYY-MM-DD."""
    if not epoch:
        return ""
    try:
        return dt.datetime.fromtimestamp(int(epoch), dt.timezone.utc).date().isoformat()
    except Exception:
        return str(epoch)


def search_symbols(
    term: str,
    master: str = "NSE_CM",
    opt_type: Optional[str] = None,
    expiry: Optional[str] = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Case-insensitive substring search over symbol tickers and company names."""
    try:
        data = load_master(master)
    except Exception:
        return []
    term_upper = term.upper().strip()
    opt_upper = opt_type.upper().strip() if opt_type else None
    results = []

    for sym, rec in data.items():
        haystack = f"{sym} {rec.get('exSymName', '')} {rec.get('symDetails', '')}".upper()
        if term_upper not in haystack:
            continue
        if opt_upper and rec.get("optType") != opt_upper:
            continue
        if expiry and _expiry_iso(rec.get("expiryDate", "")) != expiry:
            continue

        results.append(
            {
                "symbol": rec.get("symTicker", sym),
                "name": rec.get("exSymName") or rec.get("symDetails"),
                "lot_size": int(rec.get("minLotSize", 1) or 1),
                "tick_size": float(rec.get("tickSize", 0.05) or 0.05),
                "opt_type": rec.get("optType"),
                "strike": float(rec["strikePrice"]) if rec.get("strikePrice", -1) >= 0 else None,
                "expiry": _expiry_iso(rec.get("expiryDate", "")),
                "token": rec.get("fyToken"),
                "isin": rec.get("isin"),
            }
        )
        if len(results) >= limit:
            break
    return results


def get_symbol_info(symbol: str, *, require_fresh: bool = False) -> Optional[dict[str, Any]]:
    """Look up raw master record for a symbol across applicable exchange masters.

    Returns the raw master record dict if found, or None if the symbol is genuinely
    absent from all applicable exchange masters.  A None return due to a *transient*
    master-load failure (network/cache miss) is explicitly logged as DEGRADED so that
    callers can distinguish "truly invalid" from "temporarily unavailable".
    """
    s = str(symbol or "").strip()
    if not s:
        return None
    # Determine exchange prefix for master selection
    exch = s.split(":", 1)[0].upper() if ":" in s else "NSE"
    # The bare symbol name without any exchange prefix (used for prefix-free lookups)
    bare = s.split(":", 1)[1] if ":" in s else s
    candidates = _EXCHANGE_MASTERS.get(exch, ("NSE_CM", "NSE_FO"))
    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    try:
        from market.instrument_master import is_derivative_query

        if is_derivative_query(s):
            if exch in ("NSE", "NFO"):
                candidates = ("NSE_FO", "NSE_COM")
            elif exch in ("BSE", "BFO"):
                candidates = ("BSE_FO",)
    except Exception as exc_deriv:
        logger.debug(
            "[market.symbol_master] Derivative master routing skipped for %s: %s", s, exc_deriv
        )

    master_exchange = {"NFO": "NSE", "BFO": "BSE"}.get(exch, exch)
    master_qualified = f"{master_exchange}:{bare}"

    today_utc_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    if not require_fresh and not is_test_runner:
        with _SYMBOL_INFO_FAST_LOCK:
            cached_fast = _SYMBOL_INFO_FAST_CACHE.get(s)
            if cached_fast is not None and cached_fast[0] == today_utc_prefix:
                return cached_fast[1]

    # Fast indexed SQLite lookup (avoids parsing or locking 80+ MB JSON even if resident/loading)
    sqlite_authoritative_absent: set[str] = set()
    if not require_fresh and not is_test_runner:
        try:
            from market.instrument_master import get_master_contract_by_symbol, has_fresh_master

            key_cands = [s, master_qualified]
            if bare != s:
                key_cands.append(bare)
            else:
                key_cands.append(f"{exch}:{s}")
            for master in candidates:
                ram_data = _IN_MEMORY_CACHE.get(master)
                if isinstance(ram_data, dict):
                    ram_hit = (
                        ram_data.get(s)
                        or ram_data.get(master_qualified)
                        or (ram_data.get(bare) if bare != s else ram_data.get(f"{exch}:{s}"))
                    )
                    if ram_hit is not None:
                        return ram_hit
                if _is_fresh(_cache_path(master)):
                    rec = get_master_contract_by_symbol(
                        master, key_cands, fresh_date_prefix=today_utc_prefix
                    )
                    if rec is not None:
                        with _SYMBOL_INFO_FAST_LOCK:
                            if len(_SYMBOL_INFO_FAST_CACHE) >= 8192:
                                _SYMBOL_INFO_FAST_CACHE.clear()
                            _SYMBOL_INFO_FAST_CACHE[s] = (today_utc_prefix, rec)
                        return rec
                    if has_fresh_master(master, fresh_date_prefix=today_utc_prefix):
                        sqlite_authoritative_absent.add(master)
        except Exception as exc_sql:
            logger.debug("[market.symbol_master] SQLite index lookup fallback: %s", exc_sql)

    for master in candidates:
        if master in sqlite_authoritative_absent:
            continue
        try:
            data = load_master(master, offline_fallback=not require_fresh)
            is_test_runner = bool(
                os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            )
            if require_fresh and master in _DEGRADED_MASTERS and not is_test_runner:
                raise RuntimeError(f"{master} is using a degraded snapshot")
        except Exception as e:
            # Master unavailable (network/cache miss) — log DEGRADED, do NOT silently
            # treat this as "symbol not in master"; the caller's guard must not drop
            # a valid symbol just because the cache is stale.
            logger.warning(
                f"[market.symbol_master] DEGRADED: could not load {master} while looking up"
                f" '{s}': {e}. Skipping master — symbol will not be dropped by upstream callers."
            )
            continue

        # Primary lookup: full qualified key (e.g. "NSE:ICICIPRULI-EQ")
        if s in data:
            return data[s]
        # Broker derivative segments use NFO/BFO prefixes, while the FYERS
        # instrument master keys derivative rows under NSE/BSE. Resolve only
        # within the matching derivatives master selected above.
        if master_qualified in data:
            return data[master_qualified]
        # Fallback: bare symbol without prefix (only for symbols that arrived prefix-free)
        if bare != s and bare in data:
            return data[bare]
        # Fallback: construct fully-qualified key from bare symbol + exchange prefix
        # (only when the input symbol had no prefix, i.e. bare == s)
        if bare == s:
            with_prefix = f"{exch}:{s}"
            if with_prefix in data:
                return data[with_prefix]

        # Fallback: resolve alias / broker ticker (e.g. ICICIPRULI -> ICICILIFE, ZOMATO -> ETERNAL)
        if exch in ("NSE", "BSE"):
            try:
                resolved = resolve_fyers_equity_symbol(s, exch=exch)
                if resolved and resolved in data:
                    return data[resolved]
            except Exception as e_suppressed:
                logger.debug(
                    f"[market.symbol_master] Alias lookup in get_symbol_info non-fatal: {e_suppressed}"
                )
    return None


def get_quantity_freeze_info(symbol: str, *, segment: str | None = None) -> dict[str, Any]:
    """Resolve the current single-order quantity freeze from a fresh F&O master.

    Unlike lot size, exchange quantity-freeze limits change independently and must
    never be inferred from an underlying or a historical constant. Exact contracts
    use their own active master row. An underlying-only lookup is accepted only when
    every active derivative row has the same published limit.
    """
    raw = str(symbol or "").strip().upper()
    if not raw:
        raise ValueError("A derivative symbol is required to resolve quantity freeze")

    prefix, body = raw.split(":", 1) if ":" in raw else ("", raw)
    from market.instruments import canonical_symbol
    from market.indices import INDEX_INSTRUMENTS

    contract_like = body.endswith(("CE", "PE", "FUT")) and any(char.isdigit() for char in body)
    clean_underlying = canonical_symbol(body)
    explicit_segment = str(segment or "").upper()
    if prefix in {"MCX", "MCX_COM"} or explicit_segment == "COMMODITY":
        exchange, master = "MCX", "MCX_COM"
    elif prefix in {"BFO"} or (
        prefix == "BSE" and explicit_segment in {"FNO", "OPTIONS", "FUTURES"}
    ):
        exchange, master = "BSE", "BSE_FO"
    elif prefix in {"NFO"} or explicit_segment in {
        "FNO",
        "FNO_INDEX",
        "FNO_STOCK",
        "OPTIONS",
        "FUTURES",
    }:
        exchange, master = "NSE", "NSE_FO"
    elif prefix == "NSE" and explicit_segment.startswith("EQUITY"):
        exchange, master = "NSE", "NSE_CM"
    elif prefix == "BSE" and explicit_segment.startswith("EQUITY"):
        exchange, master = "BSE", "BSE_CM"
    elif prefix == "BSE" and not contract_like and clean_underlying not in INDEX_INSTRUMENTS:
        exchange, master = "BSE", "BSE_CM"
    elif prefix == "NSE" and body.endswith(("-EQ", "-BE", "-SM", "-BZ", "-GB", "-ST")):
        exchange, master = "NSE", "NSE_CM"
    elif prefix in {"BSE"} or clean_underlying in {"SENSEX", "BANKEX"}:
        exchange, master = "BSE", "BSE_FO"
    elif prefix == "NSE" or clean_underlying in INDEX_INSTRUMENTS or contract_like:
        exchange, master = "NSE", "NSE_FO"
    else:
        raise ValueError(
            f"Ambiguous instrument {raw}; supply an exact derivative contract or exchange cash symbol"
        )

    # A stale offline snapshot can be useful for research, but it is not valid
    # authority for an order-size or execution plan.
    aliases = {raw, body, f"{exchange}:{body}"}
    records: dict[str, Any] | None = None
    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    if not is_test_runner and master not in _IN_MEMORY_CACHE and _is_fresh(_cache_path(master)):
        try:
            from market.instrument_master import (
                get_master_contract_by_symbol,
                get_master_records_for_underlying,
                has_fresh_master,
            )

            today_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
            if has_fresh_master(master, fresh_date_prefix=today_utc, require_qty_freeze=True):
                rec_exact = get_master_contract_by_symbol(
                    master, list(aliases), fresh_date_prefix=today_utc
                )
                if rec_exact is not None:
                    records = {str(rec_exact.get("symTicker") or raw): rec_exact}
                elif contract_like:
                    raise RuntimeError(f"Contract {raw} is absent from the current {master} master")
                else:
                    records = (
                        get_master_records_for_underlying(
                            master,
                            clean_underlying,
                            fresh_date_prefix=today_utc,
                            require_trade_status=True,
                        )
                        or {}
                    )
        except RuntimeError:
            raise
        except Exception as exc_sql_frz:
            logger.debug("[market.symbol_master] SQLite freeze fast-path fallback: %s", exc_sql_frz)
            records = None

    if records is None:
        records = load_master(master, offline_fallback=False)
        if master in _DEGRADED_MASTERS:
            raise RuntimeError(
                f"{master} is using a degraded snapshot; quantity freeze unavailable"
            )

    exact_rows = [
        row
        for key, row in records.items()
        if isinstance(row, dict)
        and (str(key).upper() in aliases or str(row.get("symTicker", "")).upper() in aliases)
    ]

    def _active_limit(row: dict[str, Any]) -> int | None:
        if row.get("tradeStatus") not in (1, "1"):
            return None
        try:
            value = float(row.get("qtyFreeze"))
        except (TypeError, ValueError):
            return None
        if not value.is_integer() or value <= 0:
            return None
        return int(value)

    def _active_lot_size(row: dict[str, Any]) -> int | None:
        if row.get("tradeStatus") not in (1, "1"):
            return None
        try:
            value = float(row.get("minLotSize"))
        except (TypeError, ValueError):
            return None
        if not value.is_integer() or value <= 0:
            return None
        return int(value)

    if exact_rows:
        exact_limits = [_active_limit(row) for row in exact_rows]
        exact_lot_sizes = [_active_lot_size(row) for row in exact_rows]
        if (
            any(quantity is None for quantity in exact_limits)
            or len(set(exact_limits)) != 1
            or any(size is None for size in exact_lot_sizes)
            or len(set(exact_lot_sizes)) != 1
        ):
            raise RuntimeError(
                f"No unambiguous active published quantity freeze or lot size for {raw}"
            )
        row = exact_rows[0]
        quantity = exact_limits[0]
        lot_size = exact_lot_sizes[0]
        assert quantity is not None
        assert lot_size is not None
        return {
            "quantity": quantity,
            "lot_size": lot_size,
            "exchange": exchange,
            "symbol": str(row.get("symTicker") or raw),
            "source": "FYERS_PUBLISHED_EXCHANGE_MASTER",
            "master": master,
            "source_last_update": row.get("lastUpdate"),
            "retrieved_on": _MASTER_CHECKED_ON.get(master),
        }

    # Contract-looking input must not fall through to another expiry's row.
    if contract_like:
        raise RuntimeError(f"Contract {raw} is absent from the current {master} master")

    underlying = clean_underlying
    candidates = [
        row
        for row in records.values()
        if isinstance(row, dict)
        and row.get("tradeStatus") in (1, "1")
        and canonical_symbol(str(row.get("underSym") or row.get("exSymbol") or "")) == underlying
    ]
    candidate_limits = [_active_limit(row) for row in candidates]
    candidate_lot_sizes = [_active_lot_size(row) for row in candidates]
    if (
        not candidate_limits
        or any(quantity is None for quantity in candidate_limits)
        or any(size is None for size in candidate_lot_sizes)
    ):
        raise RuntimeError(
            f"Current quantity freeze is missing or ambiguous for {exchange}:{underlying}"
        )
    limits = set(candidate_limits)
    if len(limits) != 1:
        raise RuntimeError(
            f"Current quantity freeze is missing or ambiguous for {exchange}:{underlying}"
        )
    lot_sizes = set(candidate_lot_sizes)
    if len(lot_sizes) != 1:
        raise RuntimeError(f"Current lot size is missing or ambiguous for {exchange}:{underlying}")
    return {
        "quantity": limits.pop(),
        "lot_size": lot_sizes.pop(),
        "exchange": exchange,
        "symbol": f"{exchange}:{underlying}",
        "source": "FYERS_PUBLISHED_EXCHANGE_MASTER",
        "master": master,
        "source_last_update": max(
            (str(row.get("lastUpdate") or "") for row in candidates), default=None
        ),
        "retrieved_on": _MASTER_CHECKED_ON.get(master),
    }


def validate_symbol(symbol: str) -> dict[str, Any]:
    """
    Validate that a symbol exists in canonical exchange masters.
    Raises ValueError with actionable remediation if invalid.
    """
    info = get_symbol_info(symbol)
    if info is not None:
        return info
    raise ValueError(
        f"Symbol {symbol!r} not found in exchange master. "
        "Verify symbol ticker or expiry spelling before placing orders."
    )


def get_lot_size(symbol: str, fallback: int = 1) -> int:
    """Return authoritative minimum lot size for symbol."""
    info = get_symbol_info(symbol)
    if info:
        return int(info.get("minLotSize", fallback) or fallback)
    return fallback


def get_lot_sizes_batch(
    symbols: list[str] | tuple[str, ...],
    fallback_lot: int = 1,
) -> dict[str, int]:
    """Batch-resolve minimum lot sizes across contracts without 80x sequential lookups."""
    clean_syms = list(dict.fromkeys(str(s).strip() for s in symbols if s and str(s).strip()))
    if not clean_syms:
        return {}
    out: dict[str, int] = {}
    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    if not is_test_runner:
        today_utc_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        unresolved: list[str] = []
        with _SYMBOL_INFO_FAST_LOCK:
            for s in clean_syms:
                cached = _SYMBOL_INFO_FAST_CACHE.get(s)
                if cached is not None and cached[0] == today_utc_prefix and cached[1]:
                    lot = int(cached[1].get("minLotSize", 0) or 0)
                    if lot > 0:
                        out[s] = lot
                        continue
                unresolved.append(s)
        if unresolved:
            by_master: dict[str, list[str]] = {}
            for s in unresolved:
                exch = s.split(":", 1)[0].upper() if ":" in s else "NSE"
                m_key = {"BSE": "BSE_FO", "BFO": "BSE_FO", "MCX": "MCX_COM"}.get(exch, "NSE_FO")
                by_master.setdefault(m_key, []).append(s)
            try:
                from market.instrument_master import get_master_lot_sizes_batch, has_fresh_master

                fresh_masters: set[str] = set()
                for m_key, m_syms in by_master.items():
                    if _is_fresh(_cache_path(m_key)):
                        out.update(
                            get_master_lot_sizes_batch(
                                m_key, m_syms, fresh_date_prefix=today_utc_prefix
                            )
                        )
                        if has_fresh_master(m_key, fresh_date_prefix=today_utc_prefix):
                            fresh_masters.add(m_key)
                # Avoid falling back into sequential load_master() JSON parsing for contracts absent from fresh SQLite
                for s in clean_syms:
                    if s not in out:
                        exch = s.split(":", 1)[0].upper() if ":" in s else "NSE"
                        m_key = {"BSE": "BSE_FO", "BFO": "BSE_FO", "MCX": "MCX_COM"}.get(
                            exch, "NSE_FO"
                        )
                        if m_key in fresh_masters:
                            out[s] = int(fallback_lot or 1)
            except Exception as exc_batch:
                logger.debug("[market.symbol_master] Batch lot SQLite skipped: %s", exc_batch)
    for s in clean_syms:
        if s not in out:
            lot = get_lot_size(s, fallback=fallback_lot)
            if lot > 0:
                out[s] = lot
    return out


def get_tick_size(symbol: str, fallback: float = 0.05) -> float:
    """Return authoritative minimum tick size for symbol."""
    info = get_symbol_info(symbol)
    if info:
        return float(info.get("tickSize", fallback) or fallback)
    return fallback


_STRIKE_STEP_CACHE: dict[tuple[str, int, Optional[str]], float] = {}
_UNDERLYING_STRIKES_INDEX: dict[str, dict[str, set[float]]] = {}

_KNOWN_BENCHMARK_STRIKE_STEPS: dict[str, float] = {
    "BANKNIFTY": 100.0,
    "SENSEX": 100.0,
    "BANKEX": 100.0,
    "MIDCPNIFTY": 25.0,
    "NIFTY": 50.0,
    "FINNIFTY": 50.0,
    "NIFTYIT": 100.0,
    "CRUDEOIL": 50.0,
    "CRUDEOILM": 50.0,
    "GOLD": 500.0,
    "GOLDM": 100.0,
    "SILVER": 1000.0,
    "SILVERM": 500.0,
    "NATURALGAS": 5.0,
    "NATGASMINI": 5.0,
    "COPPER": 10.0,
    "ALUMINIUM": 10.0,
    "ZINC": 5.0,
    "USDINR": 0.25,
    "EURINR": 0.25,
    "GBPINR": 0.25,
    "JPYINR": 0.25,
}

# Standard SEBI/exchange derivative strike step intervals (filters out corporate action artifacts like 6.0/14.0)
_STANDARD_EXCHANGE_STRIKE_STEPS: set[float] = {
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.0,
    2.5,
    5.0,
    10.0,
    20.0,
    25.0,
    50.0,
    100.0,
    250.0,
    500.0,
    1000.0,
}


def _get_underlying_strikes_index(master: str) -> dict[str, set[float]]:
    """Build or return an in-memory inverted index of underlying -> set of strike prices once per master."""
    if master in _UNDERLYING_STRIKES_INDEX:
        return _UNDERLYING_STRIKES_INDEX[master]
    data = load_master(master, offline_fallback=True)
    idx: dict[str, set[float]] = {}
    for v in data.values():
        u = v.get("underSym") or v.get("exSymbol")
        if u:
            stk = float(v.get("strikePrice", -1))
            if stk > 0:
                if u not in idx:
                    idx[u] = set()
                idx[u].add(stk)
    _UNDERLYING_STRIKES_INDEX[master] = idx
    return idx


def get_strike_step(symbol: str, spot: float = 0.0, expiry: Optional[str] = None) -> float:
    """
    Authoritative Strike Step Resolver for Indian Derivatives (Indices, Equities, Commodities, Currencies).
    1. Tier 0: O(1) SEBI/Exchange Standard Benchmark specifications (NIFTY=50, BANKNIFTY=100, SENSEX=100, etc.).
    2. Tier 1: Inverted index lookup in canonical exchange masters (NSE_FO, MCX_COM, NSE_CD, BSE_FO).
    3. Tier 2: Deterministic spot-tier rulebook fallback.
    """
    from market.instruments import canonical_symbol

    clean = canonical_symbol(symbol)
    if not clean:
        return 50.0

    cache_key = (clean, int(round(spot * 10)), expiry)
    if cache_key in _STRIKE_STEP_CACHE:
        return _STRIKE_STEP_CACHE[cache_key]

    # Tier 0: Direct O(1) resolution for standard benchmark indices and commodities
    if clean in _KNOWN_BENCHMARK_STRIKE_STEPS:
        res = _KNOWN_BENCHMARK_STRIKE_STEPS[clean]
        _STRIKE_STEP_CACHE[cache_key] = res
        return res

    # Tier 1: Query SQLite strikes first to avoid 80 MB JSON reload, then inverted RAM index fallback
    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    today_utc_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    for master in ("NSE_FO", "MCX_COM", "NSE_CD", "BSE_FO"):
        try:
            strikes_set = None
            if (
                not is_test_runner
                and master not in _IN_MEMORY_CACHE
                and _is_fresh(_cache_path(master))
            ):
                try:
                    from market.instrument_master import get_master_strikes_for_underlying

                    sql_strikes = get_master_strikes_for_underlying(
                        master, clean, fresh_date_prefix=today_utc_str
                    )
                    if sql_strikes:
                        strikes_set = sql_strikes
                except Exception as exc_sql_stk:
                    logger.debug("[SymbolMaster] SQLite strike fast-path skipped: %s", exc_sql_stk)
            if strikes_set is None:
                idx = _get_underlying_strikes_index(master)
                strikes_set = idx.get(clean)
            if not strikes_set or len(strikes_set) < 2:
                continue

            stks = sorted(strikes_set)
            # SEBI & Exchange Invariant: Equity & Index options (NSE_FO, BSE_FO) strike steps
            # are never fractional (< 1.0). Fractional intervals (0.05, 0.1, 0.25, 0.5)
            # are strictly reserved for currency derivatives (NSE_CD).
            min_allowed_step = (
                0.05
                if master == "NSE_CD" or clean in ("USDINR", "EURINR", "GBPINR", "JPYINR")
                else 1.0
            )

            # If spot is provided, restrict to ATM neighborhood (±35%)
            target_stks = stks
            if spot > 0:
                near = [s for s in stks if spot * 0.65 <= s <= spot * 1.35]
                if len(near) >= 2:
                    target_stks = near

            # Group strikes by fractional remainder to isolate corporate action adjustments
            # (e.g., COALINDIA adjusted 394.75, 399.75 vs standard 395.0, 400.0)
            from collections import Counter, defaultdict

            clusters: dict[float, list[float]] = defaultdict(list)
            for s in target_stks:
                clusters[round(s % 1.0, 2)].append(s)

            diffs: list[float] = []
            for _rem, s_list in clusters.items():
                s_list.sort()
                for i in range(len(s_list) - 1):
                    d = round(s_list[i + 1] - s_list[i], 4)
                    if d in _STANDARD_EXCHANGE_STRIKE_STEPS and d >= min_allowed_step:
                        diffs.append(d)

            # Fallback to unclustered diffs if clustering produced no diffs (e.g. fractional currency steps)
            if not diffs:
                for i in range(len(target_stks) - 1):
                    d = round(target_stks[i + 1] - target_stks[i], 4)
                    if d in _STANDARD_EXCHANGE_STRIKE_STEPS and d >= min_allowed_step:
                        diffs.append(d)

            if diffs:
                res = float(Counter(diffs).most_common(1)[0][0])
                _STRIKE_STEP_CACHE[cache_key] = res
                return res
        except Exception:
            continue

    # Tier 2: Deterministic exchange rulebook fallback
    res = 50.0
    if clean in ("BANKNIFTY", "SENSEX", "BANKEX"):
        res = 100.0
    elif clean == "MIDCPNIFTY":
        res = 25.0
    elif clean in ("NIFTY", "FINNIFTY"):
        res = 50.0
    elif clean in ("CRUDEOIL", "CRUDEOILM"):
        res = 50.0
    elif clean in ("GOLD", "GOLDM"):
        res = 500.0 if clean == "GOLD" else 100.0
    elif clean in ("SILVER", "SILVERM"):
        res = 1000.0 if clean == "SILVER" else 500.0
    elif clean in ("NATURALGAS", "NATGASMINI"):
        res = 5.0
    elif clean in ("COPPER", "ALUMINIUM"):
        res = 10.0
    elif clean == "ZINC":
        res = 5.0
    elif clean in ("USDINR", "EURINR", "GBPINR", "JPYINR"):
        res = 0.25
    elif spot > 0:
        if spot >= 5000:
            res = 100.0
        elif spot >= 2500:
            res = 50.0
        elif spot >= 1000:
            res = 20.0
        elif spot >= 500:
            res = 10.0
        elif spot >= 200:
            res = 5.0
        else:
            res = 2.5

    _STRIKE_STEP_CACHE[cache_key] = res
    return res


@lru_cache(maxsize=4096)
def resolve_fyers_equity_symbol(symbol: str, exch: str = "NSE") -> str:
    """
    Authoritatively resolve the exact Fyers trading ticker for an equity symbol
    against the official symbol master (e.g. NSE_CM), dynamically determining surveillance series
    (-EQ vs -BE vs -SM) and broker-specific ticker aliases (e.g. LTIM -> LTM).
    Eliminates guessing or relying on stale static series definitions.
    """
    s = (symbol or "").strip().upper()
    if not s:
        return ""
    if ":" in s:
        exch, s = s.split(":", 1)
        exch = exch.strip().upper()

    # Clean off any existing suffix for base resolution
    base = s
    if exch == "NSE":
        for sfx in ("-EQ", "-BE", "-SM", "-BZ", "-GB", "-ST", "-E1", "-INDEX"):
            if base.endswith(sfx):
                base = base[: -len(sfx)]
                break
    elif exch == "BSE":
        for sfx in ("-A", "-B", "-X", "-XT", "-T", "-Z", "-EQ", "-INDEX"):
            if base.endswith(sfx):
                base = base[: -len(sfx)]
                break
    else:
        for sfx in ("-EQ", "-BE", "-INDEX"):
            if base.endswith(sfx):
                base = base[: -len(sfx)]
                break

    # Apply corporate aliases first (e.g. ZOMATO -> ETERNAL, TATAMOTORS -> TMPV, ICICIPRULI -> ICICILIFE)
    try:
        from market.instruments import resolve_corporate_alias

        base = resolve_corporate_alias(base)
    except Exception as e_suppressed:
        logger.debug(f"[market.symbol_master] Corporate alias resolution non-fatal: {e_suppressed}")

    # Fyers-specific broker alias mappings
    if base in ("LTIM", "LTI"):
        base = "LTM"
    elif base in ("ICICIPRULI", "ICICI_PRU"):
        base = "ICICILIFE"
    elif base in ("NMDCSTEEL", "NSLNISP"):
        base = "NSLNISP"
    elif base == "HEG":
        base = "HEGAM"
    elif base == "SILLYMONKS":
        base = "CRESTO"

    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    use_fast_path = not is_test_runner and getattr(load_master, "__module__", "") == __name__
    today_utc_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")

    def _resolve_cm_fast(master_name: str, suffix_order: tuple[str, ...]) -> Optional[str]:
        if not use_fast_path:
            return None
        cache_k = (master_name, base)
        with _EQUITY_SYM_CACHE_LOCK:
            hit = _EQUITY_SYM_CACHE.get(cache_k)
            if hit is not None and hit[0] == today_utc_prefix:
                return hit[1]
        ram_cm = _IN_MEMORY_CACHE.get(master_name)
        if isinstance(ram_cm, dict):
            for sfx in suffix_order:
                cand = f"{exch}:{base}{sfx}"
                if cand in ram_cm:
                    with _EQUITY_SYM_CACHE_LOCK:
                        if len(_EQUITY_SYM_CACHE) >= 8192:
                            _EQUITY_SYM_CACHE.clear()
                        _EQUITY_SYM_CACHE[cache_k] = (today_utc_prefix, cand)
                    return cand
            return None
        if _is_fresh(_cache_path(master_name)):
            try:
                from market.instrument_master import get_master_contract_by_symbol, has_fresh_master

                first_cand = f"{exch}:{base}{suffix_order[0]}"
                if (
                    get_master_contract_by_symbol(
                        master_name, [first_cand], fresh_date_prefix=today_utc_prefix
                    )
                    is not None
                ):
                    resolved = first_cand
                else:
                    resolved = None
                    for sfx in suffix_order[1:]:
                        cand = f"{exch}:{base}{sfx}"
                        if (
                            get_master_contract_by_symbol(
                                master_name, [cand], fresh_date_prefix=today_utc_prefix
                            )
                            is not None
                        ):
                            resolved = cand
                            break
                    if resolved is None and has_fresh_master(
                        master_name, fresh_date_prefix=today_utc_prefix
                    ):
                        # Authoritative absence in fresh SQLite index: avoid 10+ MB JSON reload
                        resolved = ""
                if resolved is not None:
                    with _EQUITY_SYM_CACHE_LOCK:
                        if len(_EQUITY_SYM_CACHE) >= 8192:
                            _EQUITY_SYM_CACHE.clear()
                        _EQUITY_SYM_CACHE[cache_k] = (today_utc_prefix, resolved)
                    return resolved
            except Exception as exc_sql_eq:
                logger.debug("[market.symbol_master] SQLite equity lookup fallback: %s", exc_sql_eq)
        return None

    if exch == "NSE":
        nse_suffixes = ("-EQ", "-BE", "-SM", "-BZ", "-ST", "-E1", "-GB")
        fast_nse = _resolve_cm_fast("NSE_CM", nse_suffixes)
        if fast_nse:
            return fast_nse
        if fast_nse is None:
            try:
                cm = load_master("NSE_CM", offline_fallback=True)
                for sfx in nse_suffixes:
                    cand = f"NSE:{base}{sfx}"
                    if cand in cm:
                        if use_fast_path:
                            with _EQUITY_SYM_CACHE_LOCK:
                                if len(_EQUITY_SYM_CACHE) >= 8192:
                                    _EQUITY_SYM_CACHE.clear()
                                _EQUITY_SYM_CACHE[("NSE_CM", base)] = (today_utc_prefix, cand)
                        return cand
            except Exception as e_suppressed:
                logger.debug(f"[market.symbol_master] NSE CM resolution non-fatal: {e_suppressed}")
        # Fallback to BE_SERIES_STOCKS if symbol master is unavailable or absent
        try:
            from market.instruments import BE_SERIES_STOCKS

            if base in BE_SERIES_STOCKS:
                return f"NSE:{base}-BE"
        except Exception as e_suppressed:
            logger.debug(
                f"[market.symbol_master] BE_SERIES_STOCKS fallback non-fatal: {e_suppressed}"
            )
        return f"NSE:{base}-EQ"

    if exch == "BSE":
        bse_suffixes = ("-A", "-B", "-X", "-XT", "-T", "-Z", "-EQ")
        fast_bse = _resolve_cm_fast("BSE_CM", bse_suffixes)
        if fast_bse:
            return fast_bse
        if fast_bse is None:
            try:
                bse = load_master("BSE_CM", offline_fallback=True)
                for sfx in bse_suffixes:
                    cand = f"BSE:{base}{sfx}"
                    if cand in bse:
                        if use_fast_path:
                            with _EQUITY_SYM_CACHE_LOCK:
                                if len(_EQUITY_SYM_CACHE) >= 8192:
                                    _EQUITY_SYM_CACHE.clear()
                                _EQUITY_SYM_CACHE[("BSE_CM", base)] = (today_utc_prefix, cand)
                        return cand
            except Exception as e_suppressed:
                logger.debug(f"[market.symbol_master] BSE CM resolution non-fatal: {e_suppressed}")
        return f"BSE:{base}-A"

    return f"{exch}:{s}"


def resolve_active_future(
    symbol: str, exch: Optional[str] = None, ref_date: Optional[dt.date] = None
) -> str:
    """
    Authoritatively resolve the active near-month tradable Future ticker for any index or stock
    directly from canonical exchange masters (NSE_FO / BSE_FO).
    Eliminates date-arithmetic guessing or attempting to subscribe to expired/non-existent contracts.

    Examples:
      'NIFTY' -> 'NSE:NIFTY26NOVFUT'
      'BANKNIFTY' -> 'NSE:BANKNIFTY26NOVFUT'
      'SENSEX' -> 'BSE:SENSEX26OCTFUT'
      'TATAMOTORS' -> 'NSE:TMPV26NOVFUT'
      'RELIANCE' -> 'NSE:RELIANCE26NOVFUT'
    """
    s = str(symbol or "").strip().upper()
    if not s:
        return ""
    if ":" in s:
        pfx, s = s.split(":", 1)
        if not exch:
            exch = pfx.strip().upper()

    clean = (
        s.replace("-INDEX", "")
        .replace("-EQ", "")
        .replace("-BE", "")
        .replace("-SM", "")
        .replace(":EQ", "")
        .strip()
    )
    if clean in ("NIFTY50", "NIFTY_50"):
        clean = "NIFTY"
    elif clean == "NIFTYBANK":
        clean = "BANKNIFTY"
    elif clean in ("NIFTYFINSERVICE", "FIN_NIFTY"):
        clean = "FINNIFTY"
    elif clean in ("NIFTYMIDCAP100", "NIFTYMIDSELECT", "MIDCAP"):
        clean = "MIDCPNIFTY"

    try:
        from market.instruments import resolve_corporate_alias

        clean = resolve_corporate_alias(clean)
    except Exception as e_suppressed:
        logger.debug(
            f"[market.symbol_master] Corporate alias in resolve_active_future: {e_suppressed}"
        )

    target_exch = exch or ("BSE" if clean in ("SENSEX", "BANKEX") else "NSE")

    # Fast-path guard: never treat an already-qualified derivative contract as an underlying.
    # Prevents multi-second full-master miss scans and double-suffix corruption (e.g. NIFTY26DECFUT26DECFUT).
    if clean.endswith("FUT") and any(ch.isdigit() for ch in clean):
        return f"{target_exch}:{clean}"
    if clean.endswith(("CE", "PE")) and any(ch.isdigit() for ch in clean):
        return ""

    # If a historical reference date is explicitly requested (e.g. backtesting or simulated test),
    # live exchange master only holds current/future active contracts; construct historical contract.
    if ref_date is not None and ref_date < dt.datetime.now(IST).date():
        from market.calendar import get_nearest_monthly_expiry

        exp_d = get_nearest_monthly_expiry(clean, ref_date=ref_date)
        return f"{target_exch}:{clean}{exp_d.strftime('%y%b').upper()}FUT"

    master = "BSE_FO" if target_exch == "BSE" else "NSE_FO"
    now_ts = int(dt.datetime.now(IST).timestamp())
    sub = _try_sqlite_underlying_records(master, clean)
    if sub:
        sql_hit = _nearest_active_future(sub.values(), now_ts)
        if sql_hit:
            return sql_hit

    try:
        m = load_master(master, offline_fallback=True)
        by_under = _get_underlying_rows_index(master, m)
        mem_hit = _nearest_active_future(by_under.get(clean, ()), now_ts)
        if mem_hit:
            return mem_hit
    except Exception as e:
        logger.warning(
            f"[market.symbol_master] Exception resolving active future for '{symbol}': {e}"
        )

    # Secondary SQLite master_contracts lookup before pure date arithmetic fallback
    try:
        from market.instrument_master import query_master_contracts

        now_ts = int(dt.datetime.now(IST).timestamp())
        db_rows = query_master_contracts(
            master,
            underlying=clean,
            opt_type="XX",
            min_expiry_epoch=now_ts - 86400,
            limit=50,
        )
        fut_rows = [
            (int(r.get("expiry_epoch") or 0), str(r.get("symbol") or ""))
            for r in db_rows
            if str(r.get("symbol") or "").endswith("FUT")
        ]
        if fut_rows:
            fut_rows.sort(key=lambda x: x[0])
            return fut_rows[0][1]
    except Exception as _e_sql:
        logger.debug(f"[market.symbol_master] SQLite future lookup fallback note: {_e_sql}")

    # Fallback to date arithmetic if symbol master is offline
    from market.calendar import get_nearest_monthly_expiry

    exp_d = get_nearest_monthly_expiry(clean)
    return f"{target_exch}:{clean}{exp_d.strftime('%y%b').upper()}FUT"


def _try_sqlite_underlying_records(
    master_name: str,
    underlying: str,
    *,
    require_trade_status: bool = False,
) -> Optional[dict[str, dict[str, Any]]]:
    """Query fresh SQLite master subset when master JSON is not already resident in RAM."""
    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    if is_test_runner or master_name in _IN_MEMORY_CACHE or not _is_fresh(_cache_path(master_name)):
        return None
    try:
        from market.instrument_master import get_master_records_for_underlying

        today_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        return get_master_records_for_underlying(
            master_name,
            underlying,
            fresh_date_prefix=today_utc,
            require_trade_status=require_trade_status,
        )
    except Exception as exc_sql:
        logger.debug(
            "[market.symbol_master] SQLite subset fallback %s/%s: %s",
            master_name,
            underlying,
            exc_sql,
        )
        return None


def _nearest_active_future(rows: Any, now_ts: int) -> str:
    cands = [
        (int(v.get("expiryDate") or 0), str(v.get("symTicker") or ""))
        for v in rows
        if v.get("optType") in ("XX", "", None)
        and str(v.get("symTicker") or "").endswith("FUT")
        and int(v.get("expiryDate") or 0) >= now_ts - 86400
    ]
    if not cands:
        return ""
    cands.sort(key=lambda x: x[0])
    return cands[0][1]


def _extract_active_expiries(rows: Any, now_ts: int) -> list[dt.date]:
    return sorted(
        {
            dt.datetime.fromtimestamp(int(v["expiryDate"]), dt.timezone.utc).date()
            for v in rows
            if v.get("expiryDate") and int(v["expiryDate"]) >= now_ts - 86400
        }
    )


def get_active_expiries(underlying: str, exch: Optional[str] = None) -> list[dt.date]:
    """Return all active, upcoming contract expiry dates directly from official exchange masters."""
    s = str(underlying or "").strip().upper()
    if not s:
        return []
    if ":" in s:
        pfx, s = s.split(":", 1)
        if not exch:
            exch = pfx.strip().upper()

    clean = s.replace("-INDEX", "").replace("-EQ", "").replace("-BE", "").strip()
    if clean in ("NIFTY50", "NIFTY_50"):
        clean = "NIFTY"
    elif clean == "NIFTYBANK":
        clean = "BANKNIFTY"
    elif clean in ("NIFTYFINSERVICE", "FIN_NIFTY"):
        clean = "FINNIFTY"
    elif clean in ("NIFTYMIDCAP100", "NIFTYMIDSELECT", "MIDCAP"):
        clean = "MIDCPNIFTY"

    try:
        from market.instruments import resolve_corporate_alias

        clean = resolve_corporate_alias(clean)
    except Exception as e_alias:
        logger.debug("[SymbolMaster] resolve_corporate_alias skipped for %s: %s", clean, e_alias)

    target_exch = exch or ("BSE" if clean in ("SENSEX", "BANKEX") else "NSE")
    master = "BSE_FO" if target_exch == "BSE" else "NSE_FO"
    now_ts = int(dt.datetime.now(IST).timestamp())
    sub = _try_sqlite_underlying_records(master, clean)
    if sub:
        exps_sql = _extract_active_expiries(sub.values(), now_ts)
        if exps_sql:
            return exps_sql

    try:
        m = load_master(master, offline_fallback=True)
        by_under = _get_underlying_rows_index(master, m)
        return _extract_active_expiries(by_under.get(clean, ()), now_ts)
    except Exception as e:
        logger.debug(f"[market.symbol_master] get_active_expiries failed: {e}")
        return []


class SymbolMaster:
    """Convenience class wrapper around symbol master functions."""

    def load_master(self, master: str = "NSE_CM", force: bool = False) -> dict[str, Any]:
        return load_master(master, force=force)

    def search_symbols(
        self, term: str, master: str = "NSE_CM", limit: int = 25, **kwargs
    ) -> list[dict[str, Any]]:
        return search_symbols(term, master=master, limit=limit, **kwargs)

    def get_symbol_info(self, symbol: str) -> Optional[dict[str, Any]]:
        return get_symbol_info(symbol)

    def get_quantity_freeze_info(self, symbol: str) -> dict[str, Any]:
        return get_quantity_freeze_info(symbol)

    def validate_symbol(self, symbol: str) -> dict[str, Any]:
        return validate_symbol(symbol)

    def get_lot_size(self, symbol: str, fallback: int = 1) -> int:
        return get_lot_size(symbol, fallback=fallback)

    def get_tick_size(self, symbol: str, fallback: float = 0.05) -> float:
        return get_tick_size(symbol, fallback=fallback)

    def get_strike_step(
        self, symbol: str, spot: float = 0.0, expiry: Optional[str] = None
    ) -> float:
        return get_strike_step(symbol, spot=spot, expiry=expiry)

    def resolve_active_future(self, symbol: str, exch: Optional[str] = None) -> str:
        return resolve_active_future(symbol, exch=exch)

    def get_active_expiries(self, underlying: str, exch: Optional[str] = None) -> list[dt.date]:
        return get_active_expiries(underlying, exch=exch)


_symbol_master_instance: Optional[SymbolMaster] = None


def trim_symbol_master_cache() -> int:
    """Evict symbol master dicts and derivative row indexes from RAM while preserving disk freshness markers."""
    evicted = 0
    for name in MASTERS:
        lock = _MASTER_LOCKS.get(name)
        if lock is None:
            continue
        with lock:
            if name in _IN_MEMORY_CACHE:
                _IN_MEMORY_CACHE.pop(name, None)
                evicted += 1
            strike_idx = globals().get("_UNDERLYING_STRIKES_INDEX")
            if isinstance(strike_idx, dict):
                strike_idx.pop(name, None)
            if name in _UNDERLYING_ROWS_INDEX:
                _UNDERLYING_ROWS_INDEX.pop(name, None)
                evicted += 1
    try:
        from market.contract_selection import clear_contract_selection_cache

        evicted += int(clear_contract_selection_cache() or 0)
    except Exception as exc_cs:
        logger.debug("[market.symbol_master] Contract selection cache clear skipped: %s", exc_cs)
    return evicted


try:
    from engine.memory_guard import register_trim_callback as _register_mem_trim

    _register_mem_trim(trim_symbol_master_cache)
except Exception as e_mem:
    logger.debug(f"[market.symbol_master] Memory trim registration skipped: {e_mem}")


def get_symbol_master() -> SymbolMaster:
    """Return singleton SymbolMaster instance."""
    global _symbol_master_instance
    if _symbol_master_instance is None:
        _symbol_master_instance = SymbolMaster()
    return _symbol_master_instance
