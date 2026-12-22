"""
market/options.py
─────────────────
Options chain and expiry utilities — broker-agnostic.

Fallback chain:
  1. Data broker (Fyers/Zerodha) — live, full Greeks
  2. NSE public API scraper    — free, ~15 min delayed, no key required
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional

import copy
import inspect
import logging
import os
import threading
import time

import pandas as pd

from brokers.base import OptionsContract
from brokers.session import get_data_broker
from config.constants import IST_ZONE
from engine import alert_expiry
from market.nse_scraper import nse_get_options_chain
from market.single_flight_cache import BoundedTTLCache, ObservableCacheAdapter, make_lru_store
from market.source_tracker import record_source, warn_fallback
from market.instruments import format_strike

logger = logging.getLogger("chanakya.market.options")

_MAX_CHAIN_CACHE_ITEMS = 300
_MAX_SNAPSHOT_CACHE_ITEMS = 300
_MAX_EXPIRIES_CACHE_ITEMS = 300
_MAX_BASELINE_OI_ITEMS = 10000

_CHAIN_CACHE: dict[str, tuple[float, list[OptionsContract]]] = make_lru_store()
_CHAIN_CACHE_LOCK = threading.RLock()
_IN_FLIGHT_CHAIN_LOCK = threading.RLock()
_IN_FLIGHT_CHAIN_EVENTS: dict[str, tuple[int, threading.Event, list[Any]]] = {}
_BG_CHAIN_REFRESH_KEYS: set[str] = set()
_CHAIN_CACHE_ADAPTER = ObservableCacheAdapter(
    name="options_chain",
    kind="ObservableLRUCache",
    lock=_CHAIN_CACHE_LOCK,
    store_getter=lambda: _CHAIN_CACHE,
    max_size=_MAX_CHAIN_CACHE_ITEMS,
    ttl_seconds=180.0,
)


def _clone_options_chain(chain: list[OptionsContract]) -> list[OptionsContract]:
    """Shallow-clone OptionsContract instances so live overlays never mutate shared cache items."""
    return [copy.copy(item) for item in chain]


def _is_test_runner() -> bool:
    return (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )


_SNAPSHOT_CACHE: dict[
    str, tuple[float, tuple[list[OptionsContract], Optional[float], list[str], dict[str, Any]]]
] = make_lru_store()
_SNAPSHOT_LOCK = threading.RLock()
_SNAPSHOT_TTL = 12.0  # 12.0s snapshot cache stays within 15s F&O enrichment freshness SLA
_SNAPSHOT_CACHE_ADAPTER = ObservableCacheAdapter(
    name="options_snapshot",
    kind="ObservableLRUCache",
    lock=_SNAPSHOT_LOCK,
    store_getter=lambda: _SNAPSHOT_CACHE,
    max_size=_MAX_SNAPSHOT_CACHE_ITEMS,
    ttl_seconds=_SNAPSHOT_TTL,
)

_STRIKE_BASELINE_OI: dict[str, int] = {}
_BASELINE_DATE: Optional[str] = None
_BASELINE_LAST_FLUSH: float = 0.0
_BASELINE_LOCK = threading.RLock()
_CHAIN_ARCHIVE_TS: dict[str, float] = {}
_CHAIN_ARCHIVE_LOCK = threading.Lock()
_CHAIN_ARCHIVE_EXEC = None


def _baseline_oi_cache_path(today_str: str):
    from config.paths import app_data_path

    p = app_data_path("cache") / f"baseline_oi_{today_str.replace('-', '')}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _load_baseline_oi_locked(today_str: str) -> None:
    """Lazy-load session baseline OI snapshot from disk once per trading day (non-test only)."""
    if _is_test_runner():
        return
    try:
        import json

        path = _baseline_oi_cache_path(today_str)
        if not path.exists():
            return
        raw = json.loads(path.read_text(encoding="utf-8"))
        if str(raw.get("date", "")) != today_str:
            return
        items = raw.get("baselines") or {}
        if isinstance(items, dict):
            for k, v in items.items():
                if isinstance(v, (int, float)) and int(v) > 0 and k not in _STRIKE_BASELINE_OI:
                    _STRIKE_BASELINE_OI[str(k)] = int(v)
    except Exception as e_bl_rd:
        logger.debug(f"[market.options] Baseline OI disk load skipped: {e_bl_rd}")


def _flush_baseline_oi_locked(today_str: str, force: bool = False) -> None:
    """Debounced atomic persist of session baseline OI map for mid-day restart continuity."""
    global _BASELINE_LAST_FLUSH
    if _is_test_runner():
        return
    now_t = time.time()
    if not force and (now_t - _BASELINE_LAST_FLUSH) < 60.0:
        return
    try:
        from engine.storage.atomic_json import atomic_write_json

        path = _baseline_oi_cache_path(today_str)
        atomic_write_json(
            path,
            {"date": today_str, "ts": now_t, "baselines": dict(_STRIKE_BASELINE_OI)},
            compact=True,
        )
        _BASELINE_LAST_FLUSH = now_t
    except Exception as e_bl_wr:
        logger.debug(f"[market.options] Baseline OI disk flush skipped: {e_bl_wr}")


def _archive_live_chain_snapshot(
    clean_sym: str,
    chain: list[OptionsContract],
    *,
    provider: str = "broker",
    spot: Optional[float] = None,
    min_interval_sec: float = 60.0,
) -> None:
    """Throttled archival of live broker option-chain snapshots into TickWarehouse."""
    if (
        not chain
        or os.environ.get("CHANAKYA_TESTING") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
    ):
        return
    now_ts = time.time()
    with _CHAIN_ARCHIVE_LOCK:
        if (now_ts - _CHAIN_ARCHIVE_TS.get(clean_sym, 0.0)) < min_interval_sec:
            return
        _CHAIN_ARCHIVE_TS[clean_sym] = now_ts
    try:
        from engine.tick_warehouse import get_tick_warehouse

        spot_val = spot
        if spot_val is None or spot_val <= 0:
            for c in chain[:3]:
                cand = getattr(c, "spot", None) or getattr(c, "underlying_price", None)
                if cand and float(cand) > 0:
                    spot_val = float(cand)
                    break
        if spot_val is None or spot_val <= 0:
            try:
                from market.quotes import get_quote

                _spot_aliases = {
                    "NIFTY": ["NSE:NIFTY50-INDEX", "NSE:NIFTY 50", "NIFTY 50", "NIFTY"],
                    "BANKNIFTY": [
                        "NSE:NIFTYBANK-INDEX",
                        "NSE:NIFTY BANK",
                        "NIFTY BANK",
                        "BANKNIFTY",
                    ],
                    "FINNIFTY": ["NSE:FINNIFTY-INDEX", "NSE:NIFTY FIN SERVICE", "FINNIFTY"],
                    "MIDCPNIFTY": ["NSE:MIDCPNIFTY-INDEX", "MIDCPNIFTY"],
                    "SENSEX": ["BSE:SENSEX-INDEX", "BSE:SENSEX", "SENSEX"],
                    "BANKEX": ["BSE:BANKEX-INDEX", "BSE:BANKEX", "BANKEX"],
                }
                cands = _spot_aliases.get(clean_sym, [f"NSE:{clean_sym}-EQ", clean_sym])
                for cand_sym in cands:
                    q = get_quote(cand_sym)
                    lp = float(
                        getattr(q, "ltp", 0.0)
                        or getattr(q, "last_price", 0.0)
                        or (q.get("ltp", 0.0) if isinstance(q, dict) else 0.0)
                        or 0.0
                    )
                    if lp > 0:
                        spot_val = lp
                        break
            except Exception as e_spot_fb:
                logger.debug(
                    f"[market.options] Chain spot fallback quote skipped for {clean_sym}: {e_spot_fb}"
                )

        vix_val: Optional[float] = None
        try:
            from analysis.regime_governor import _fresh_live_vix

            _live_vix = _fresh_live_vix(max_age_seconds=60.0)
            if _live_vix is not None and float(_live_vix) > 0:
                vix_val = float(_live_vix)
        except Exception as e_vix_fb:
            logger.debug(f"[market.options] Live VIX archival lookup skipped: {e_vix_fb}")

        get_tick_warehouse().record_option_chain_snapshot(
            underlying=clean_sym,
            contracts=chain,
            spot=spot_val,
            vix=vix_val,
            provider=provider,
            timestamp_ms=int(now_ts * 1000),
        )
    except Exception as e_arch:
        logger.debug(f"[market.options] Chain snapshot archive note for {clean_sym}: {e_arch}")


def _schedule_chain_snapshot_archive(
    clean_sym: str,
    chain: list[OptionsContract],
    *,
    provider: str = "broker",
    min_interval_sec: float = 60.0,
) -> None:
    """Offload TickWarehouse parquet archival/compaction off the get_options_chain hot path."""
    if not chain:
        return
    if _is_test_runner():
        _archive_live_chain_snapshot(
            clean_sym, chain, provider=provider, min_interval_sec=min_interval_sec
        )
        return
    now_ts = time.time()
    with _CHAIN_ARCHIVE_LOCK:
        if (now_ts - _CHAIN_ARCHIVE_TS.get(clean_sym, 0.0)) < min_interval_sec:
            return
        global _CHAIN_ARCHIVE_EXEC
        if _CHAIN_ARCHIVE_EXEC is None:
            from concurrent.futures import ThreadPoolExecutor

            _CHAIN_ARCHIVE_EXEC = ThreadPoolExecutor(max_workers=2, thread_name_prefix="OC-Archive")
        exec_pool = _CHAIN_ARCHIVE_EXEC
    try:
        snapshot_copy = list(chain)
        exec_pool.submit(
            _archive_live_chain_snapshot,
            clean_sym,
            snapshot_copy,
            provider=provider,
            min_interval_sec=min_interval_sec,
        )
    except Exception as e_sched:
        logger.debug(
            f"[market.options] Async chain archive submit skipped for {clean_sym}: {e_sched}"
        )


def is_chain_cached_fresh(underlying: str, expiry: Optional[str] = None) -> bool:
    """Return True if a non-empty options chain is already fresh within soft TTL in RAM."""
    try:
        from market.instruments import resolve_corporate_alias

        clean_sym = resolve_corporate_alias(
            underlying.upper()
            .replace("MCX:", "")
            .replace("CDS:", "")
            .replace("NFO:", "")
            .replace("NSE:", "")
            .replace("BSE:", "")
            .strip()
        )
    except Exception:
        clean_sym = underlying.upper().strip()
    cache_key = f"{clean_sym}:{expiry or 'nearest'}"
    now = time.time()
    with _CHAIN_CACHE_LOCK:
        entry = _CHAIN_CACHE.get(cache_key)
        if not entry or not entry[1]:
            return False
        cached_at, cached_chain = entry
        ttl = get_chain_cache_ttl(is_broker=True, is_empty=False, symbol=clean_sym)
        return (now - cached_at) < ttl


def _store_in_chain_cache(cache_key: str, chain: list[OptionsContract]) -> None:
    """Store chain in _CHAIN_CACHE with O(1) bounded LRU eviction."""
    with _CHAIN_CACHE_LOCK:
        _CHAIN_CACHE[cache_key] = (time.time(), chain)
        _CHAIN_CACHE.move_to_end(cache_key)
        while len(_CHAIN_CACHE) > _MAX_CHAIN_CACHE_ITEMS:
            _CHAIN_CACHE.popitem(last=False)


def _store_in_snapshot_cache(
    cache_key: str,
    res: tuple[list[OptionsContract], Optional[float], list[str], dict[str, Any]],
    now_ts: float,
) -> None:
    """Store snapshot in _SNAPSHOT_CACHE with O(1) bounded LRU eviction."""
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE[cache_key] = (now_ts, res)
        _SNAPSHOT_CACHE.move_to_end(cache_key)
        while len(_SNAPSHOT_CACHE) > _MAX_SNAPSHOT_CACHE_ITEMS:
            _SNAPSHOT_CACHE.popitem(last=False)


def _overlay_live_quotes_on_chain(
    cached_chain: list[OptionsContract],
    *,
    refresh_greeks: bool = False,
) -> None:
    """Overlay latest WebSocket quotes and optionally recompute vectorized Greeks on cached strikes."""
    if not cached_chain:
        return
    try:
        from market.quotes import get_quote

        clean_und = ""
        query_syms: list[str] = []
        seen_q: set[str] = set()
        for c in cached_chain:
            if not clean_und:
                clean_und = str(getattr(c, "underlying", "") or "").upper().strip()
            csym = str(getattr(c, "symbol", "") or "").strip()
            if csym and csym not in seen_q:
                seen_q.add(csym)
                query_syms.append(csym)

        spot_cands: tuple[str, ...] = ()
        if refresh_greeks and clean_und:
            spot_cands = (
                (f"BSE:{clean_und}-INDEX", f"BSE:{clean_und}", clean_und)
                if clean_und in ("SENSEX", "BANKEX")
                else (
                    f"NSE:{clean_und}-INDEX",
                    f"NSE:{clean_und} 50",
                    f"NSE:{clean_und}",
                    f"NSE:{clean_und}-EQ",
                    clean_und,
                )
            )
            for sk in spot_cands:
                if sk not in seen_q:
                    seen_q.add(sk)
                    query_syms.append(sk)

        q_map = (
            get_quote(query_syms, ws_only=True, auto_subscribe=False) or {} if query_syms else {}
        )

        spot_val = 0.0
        for c in cached_chain:
            cs = str(c.symbol or "")
            bare_cs = cs.split(":", 1)[1] if ":" in cs else cs
            q_obj = (
                q_map.get(cs)
                or q_map.get(bare_cs)
                or q_map.get(f"NFO:{bare_cs}")
                or q_map.get(f"BFO:{bare_cs}")
                or q_map.get(f"NSE:{bare_cs}")
            )
            if q_obj:
                lp = float(getattr(q_obj, "last_price", 0.0) or 0.0)
                if lp > 0:
                    c.last_price = lp
                v = int(getattr(q_obj, "volume", 0) or 0)
                if v > 0:
                    c.volume = v
                bid = float(getattr(q_obj, "bid", 0.0) or 0.0)
                if bid > 0:
                    c.bid = bid
                ask = float(getattr(q_obj, "ask", 0.0) or 0.0)
                if ask > 0:
                    c.ask = ask
                oi = int(getattr(q_obj, "oi", 0) or 0)
                if oi > 0:
                    c.oi = oi
        if refresh_greeks and spot_cands:
            for sk in spot_cands:
                s_obj = q_map.get(sk)
                if s_obj:
                    s_lp = float(getattr(s_obj, "last_price", 0.0) or 0.0)
                    if s_lp > 0:
                        spot_val = s_lp
                        break
        if refresh_greeks and spot_val > 0:
            try:
                from datetime import datetime as _dt
                import numpy as np
                from config.constants import IST_ZONE as _IST_Z
                from market.rule_schedule import derivative_close
                from market.vectorized_greeks import vectorized_black_scholes_greeks

                idx_map: list[int] = []
                strikes: list[float] = []
                sigmas: list[float] = []
                t_years: list[float] = []
                is_calls: list[bool] = []
                now_ist = _dt.now(_IST_Z)
                for idx, c in enumerate(cached_chain):
                    stk = float(getattr(c, "strike", 0.0) or 0.0)
                    iv_raw = float(getattr(c, "iv", 0.0) or 0.0)
                    exp_s = str(getattr(c, "expiry", "") or "").strip()
                    opt_t = str(getattr(c, "option_type", "") or "").upper()
                    if stk <= 0 or iv_raw <= 0 or opt_t not in ("CE", "PE") or not exp_s:
                        continue
                    try:
                        exp_d = _dt.strptime(exp_s[:10], "%Y-%m-%d").date()
                        close_t = derivative_close(
                            exp_d,
                            expiring_index=(
                                clean_und
                                in (
                                    "NIFTY",
                                    "BANKNIFTY",
                                    "FINNIFTY",
                                    "MIDCPNIFTY",
                                    "SENSEX",
                                    "BANKEX",
                                )
                            ),
                        )
                        exp_dt = _dt.combine(exp_d, close_t, tzinfo=_IST_Z)
                        t_yr = max(0.0005, (exp_dt - now_ist).total_seconds() / (365.25 * 86400.0))
                    except Exception:
                        continue
                    idx_map.append(idx)
                    strikes.append(stk)
                    sigmas.append(iv_raw / 100.0 if iv_raw > 1.0 else iv_raw)
                    t_years.append(t_yr)
                    is_calls.append(opt_t == "CE")
                if idx_map:
                    g = vectorized_black_scholes_greeks(
                        spots=np.full(len(idx_map), spot_val, dtype=np.float64),
                        strikes=np.array(strikes, dtype=np.float64),
                        t_years=np.array(t_years, dtype=np.float64),
                        sigmas=np.array(sigmas, dtype=np.float64),
                        is_call=np.array(is_calls, dtype=bool),
                    )
                    for pos, c_idx in enumerate(idx_map):
                        obj = cached_chain[c_idx]
                        if hasattr(obj, "delta"):
                            obj.delta = round(float(g["delta"][pos]), 4)
                        if hasattr(obj, "gamma"):
                            obj.gamma = round(float(g["gamma"][pos]), 6)
                        if hasattr(obj, "theta"):
                            obj.theta = round(float(g["theta"][pos]), 4)
                        if hasattr(obj, "vega"):
                            obj.vega = round(float(g["vega"][pos]), 4)
            except Exception as e_vec:
                logger.debug(f"[market.options] Vectorized Greek refresh skipped: {e_vec}")
    except Exception as e_tick:
        logger.debug(f"[market.options] Quote overlay suppressed: {e_tick}")


def clear_options_caches() -> int:
    """Evicts all cached option chains, snapshots, and baseline OI from RAM. Used by memory_guard."""
    cleared = 0
    with _CHAIN_CACHE_LOCK:
        cleared += len(_CHAIN_CACHE)
        _CHAIN_CACHE.clear()
    with _SNAPSHOT_LOCK:
        cleared += len(_SNAPSHOT_CACHE)
        _SNAPSHOT_CACHE.clear()
    with _IN_FLIGHT_CHAIN_LOCK:
        for _, evt_obj, _ in list(_IN_FLIGHT_CHAIN_EVENTS.values()):
            evt_obj.set()
        _IN_FLIGHT_CHAIN_EVENTS.clear()
    with _EXPIRIES_CACHE_LOCK:
        cleared += len(_EXPIRIES_CACHE)
        _EXPIRIES_CACHE.clear()
    with _BASELINE_LOCK:
        cleared += len(_STRIKE_BASELINE_OI)
        _STRIKE_BASELINE_OI.clear()
    with _CHAIN_ARCHIVE_LOCK:
        _CHAIN_ARCHIVE_TS.clear()
    return cleared


def reset_all() -> int:
    """Uniform SSOT cache reset hook for tests and memory guard."""
    return clear_options_caches()


try:
    from engine.memory_guard import register_trim_callback

    register_trim_callback(clear_options_caches)
except Exception as e_suppressed:
    logger.debug(f"[market.options] Memory guard registration suppressed: {e_suppressed}")
_CHAIN_CACHE_TTL_DEFAULT = 180.0  # Off-market hours fallback
_CHAIN_CACHE_TTL_LIVE_INDEX = 60.0  # 60s during live market hours for major index options
_CHAIN_CACHE_TTL_LIVE_STOCK = 120.0  # 120s for stock options
_CHAIN_CACHE_TTL_LIVE = (
    60.0  # 60s during live market hours (balances gamma/OI precision with broker rate limits)
)
_CHAIN_CACHE_TTL_SCRAPER = 45.0  # 45s for scraper fallback
_CHAIN_CACHE_TTL_EMPTY = 60.0  # 60s negative cache when options chain is empty or broker is tripped
_EXPIRIES_CACHE: BoundedTTLCache[str, tuple[float, list[str]]] = BoundedTTLCache(
    ttl_seconds=None,
    max_size=_MAX_EXPIRIES_CACHE_ITEMS,
    name="options_expiries",
)
_EXPIRIES_CACHE_LOCK = threading.Lock()
_EXPIRIES_CACHE_TTL = 43200.0  # 12 hours cache for expiry dates (immutable exchange schedules)


def _store_expiries_cache(clean_u: str, ts: float, dates: list[str]) -> None:
    _EXPIRIES_CACHE.set(clean_u, (ts, list(dates)), timestamp=ts)


def get_chain_cache_ttl(is_broker: bool = True, is_empty: bool = False, symbol: str = "") -> float:
    """Returns dynamic cache TTL: 60s live index, 120s stock options, 60s negative cache, 180s when closed."""
    if is_empty:
        try:
            from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

            if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
                return _CHAIN_CACHE_TTL_EMPTY
        except Exception as e_suppressed:
            logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")
        return 30.0

    try:
        from market.calendar import is_market_open

        if is_market_open("NFO") or is_market_open("NSE") or is_market_open("MCX"):
            clean = (
                symbol.upper().replace("NSE:", "").replace("BSE:", "").replace("-INDEX", "").strip()
            )
            is_index = clean in (
                "NIFTY",
                "BANKNIFTY",
                "FINNIFTY",
                "MIDCPNIFTY",
                "SENSEX",
                "BANKEX",
            )
            if not is_index and clean:
                return _CHAIN_CACHE_TTL_LIVE_STOCK if is_broker else 120.0
            return _CHAIN_CACHE_TTL_LIVE_INDEX if is_broker else _CHAIN_CACHE_TTL_SCRAPER
    except Exception as e_suppressed:
        logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")
    return _CHAIN_CACHE_TTL_DEFAULT


# (Moved to module header with other cache locks)


def enrich_options_chain_deltas(
    chain: list[OptionsContract],
    underlying: str,
    expiry: Optional[str] = None,
    *,
    allow_nse_scrape: bool = True,
) -> list[OptionsContract]:
    """
    Enriches option contracts with real-time Open Interest changes (ΔOI) and %ΔOI.
    If broker returns 0 oi_change (e.g. m.Stock), this resolves:
      1. Cross-enrichment from NSE v3 public option chain scraper (changeinOpenInterest).
      2. Persistent session opening baseline delta: ΔOI = current_oi - baseline_oi.
    """
    if not chain:
        return chain

    clean_und = (
        underlying.upper()
        .replace("NSE:", "")
        .replace("NFO:", "")
        .replace("MCX:", "")
        .replace("CDS:", "")
        .strip()
    )
    from datetime import date
    from config.constants import now_ist

    today_str = now_ist().date().isoformat()

    with _BASELINE_LOCK:
        global _BASELINE_DATE
        if _BASELINE_DATE != today_str:
            _STRIKE_BASELINE_OI.clear()
            _BASELINE_DATE = today_str
            _load_baseline_oi_locked(today_str)

    # 1. If broker returned 0 oi_change for all strikes, cross-enrich from NSE public API scraper
    # Skip BSE indices (NSE has no BSE contracts) and tight scanner deadlines.
    needs_enrichment = all(getattr(c, "oi_change", 0) == 0 for c in chain)
    _dl_skip_nse = False
    try:
        from market.fyers_rate_gate import get_thread_rate_deadline

        _dl = get_thread_rate_deadline()
        if _dl is not None and (_dl - time.monotonic()) < 4.0:
            _dl_skip_nse = True
    except Exception:
        _dl_skip_nse = False

    if (
        allow_nse_scrape
        and needs_enrichment
        and not _dl_skip_nse
        and clean_und
        not in (
            "SENSEX",
            "BANKEX",
            "SENSEX50",
            "GOLD",
            "GOLDM",
            "SILVER",
            "SILVERM",
            "CRUDEOIL",
            "CRUDEOILM",
            "NATURALGAS",
            "COPPER",
            "ZINC",
            "ALUMINIUM",
        )
    ):
        try:
            from market.nse_scraper import nse_get_options_chain

            nse_chain = nse_get_options_chain(clean_und, expiry)
            if nse_chain:
                nse_map = {(float(c.strike), c.option_type): c for c in nse_chain}
                for c in chain:
                    k = (float(c.strike), c.option_type)
                    if k in nse_map:
                        nse_c = nse_map[k]
                        if nse_c.oi_change != 0:
                            c.oi_change = nse_c.oi_change
                            if hasattr(nse_c, "pchange_oi") and nse_c.pchange_oi:
                                c.pchange_oi = nse_c.pchange_oi
                        if not getattr(c, "iv", None) and getattr(nse_c, "iv", None):
                            c.iv = nse_c.iv
        except Exception as e_suppressed:
            logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")

    # 2. Baseline tracking fallback: calculate delta against session opening baseline
    added_baseline = False
    with _BASELINE_LOCK:
        for c in chain:
            c_exp = getattr(c, "expiry", None) or expiry or "NA"
            b_key = f"{clean_und}_{c_exp}_{format_strike(c.strike)}_{c.option_type}"
            c_oi = int(getattr(c, "oi", 0) or 0)
            if c_oi > 0:
                if b_key not in _STRIKE_BASELINE_OI:
                    _STRIKE_BASELINE_OI[b_key] = c_oi
                    added_baseline = True
                elif getattr(c, "oi_change", 0) == 0:
                    delta = c_oi - _STRIKE_BASELINE_OI[b_key]
                    c.oi_change = delta
                    base = _STRIKE_BASELINE_OI[b_key]
                    if base > 0:
                        c.pchange_oi = round((delta / base) * 100.0, 2)
        if added_baseline:
            _flush_baseline_oi_locked(today_str)

    # 3. Dynamic Black-Scholes Greeks synthesis if missing from broker (e.g. Flattrade / Shoonya)
    missing_greeks = any(getattr(c, "delta", None) is None for c in chain)
    if missing_greeks:
        try:
            from market.quotes import get_ltp
            from analysis.options import compute_greeks

            spot = get_ltp(underlying) or get_ltp(f"NSE:{clean_und}") or 0.0
            if spot <= 0:
                # Derive synthetic spot via Put-Call Parity: S = K + C - P
                try:
                    ce_map = {
                        float(c.strike): float(getattr(c, "last_price", 0.0) or 0.0)
                        for c in chain
                        if getattr(c, "option_type", "") == "CE"
                        and float(getattr(c, "last_price", 0.0) or 0.0) > 0
                    }
                    pe_map = {
                        float(c.strike): float(getattr(c, "last_price", 0.0) or 0.0)
                        for c in chain
                        if getattr(c, "option_type", "") == "PE"
                        and float(getattr(c, "last_price", 0.0) or 0.0) > 0
                    }
                    common_k = set(ce_map.keys()) & set(pe_map.keys())
                    if common_k:
                        atm_k = min(common_k, key=lambda k: abs(ce_map[k] - pe_map[k]))
                        spot = atm_k + (ce_map[atm_k] - pe_map[atm_k])
                except Exception as e_pcp:
                    logger.debug(f"[market.options] Put-Call Parity spot derivation note: {e_pcp}")

            if spot > 0:
                import numpy as np
                from market.vectorized_greeks import vectorized_black_scholes_greeks

                vec_targets: list[tuple[Any, float, float, float, bool]] = []
                scalar_targets: list[Any] = []
                from config.constants import now_ist as _opt_now_ist

                today_d = _opt_now_ist().date()
                exp_t_cache: dict[str, float] = {}

                for c in chain:
                    if getattr(c, "delta", None) is not None:
                        continue
                    lp = float(getattr(c, "last_price", 0.0) or 0.0)
                    stk = float(getattr(c, "strike", 0.0) or 0.0)
                    c_exp = getattr(c, "expiry", None) or expiry
                    if lp <= 0.05 or stk <= 0 or not c_exp:
                        continue
                    iv_raw = float(getattr(c, "iv", 0.0) or 0.0)
                    if iv_raw > 0:
                        exp_str = str(c_exp)[:10]
                        t_yr = exp_t_cache.get(exp_str)
                        if t_yr is None:
                            try:
                                dte_d = max(0, (date.fromisoformat(exp_str) - today_d).days)
                                t_yr = max(0.0005, (dte_d + 0.5) / 365.25)
                            except ValueError:
                                t_yr = 4.0 / 365.25
                            exp_t_cache[exp_str] = t_yr
                        sig = iv_raw / 100.0 if iv_raw > 3.0 else iv_raw
                        opt_t = str(getattr(c, "option_type", "CE") or "CE").upper()
                        vec_targets.append((c, stk, t_yr, sig, opt_t == "CE"))
                    else:
                        scalar_targets.append(c)

                if vec_targets:
                    strikes_arr = np.array([t[1] for t in vec_targets], dtype=np.float64)
                    t_arr = np.array([t[2] for t in vec_targets], dtype=np.float64)
                    sig_arr = np.array([t[3] for t in vec_targets], dtype=np.float64)
                    calls_arr = np.array([t[4] for t in vec_targets], dtype=bool)
                    vg = vectorized_black_scholes_greeks(
                        spots=np.full(len(vec_targets), float(spot), dtype=np.float64),
                        strikes=strikes_arr,
                        t_years=t_arr,
                        sigmas=sig_arr,
                        is_call=calls_arr,
                    )
                    for idx_v, (c_obj, *_rest) in enumerate(vec_targets):
                        c_obj.delta = round(float(vg["delta"][idx_v]), 4)
                        c_obj.gamma = round(float(vg["gamma"][idx_v]), 6)
                        c_obj.theta = round(float(vg["theta"][idx_v]), 4)
                        c_obj.vega = round(float(vg["vega"][idx_v]), 4)

                for c in scalar_targets:
                    lp = float(getattr(c, "last_price", 0.0) or 0.0)
                    stk = float(getattr(c, "strike", 0.0) or 0.0)
                    c_exp = getattr(c, "expiry", None) or expiry
                    opt_t = getattr(c, "option_type", "CE")
                    try:
                        g = compute_greeks(
                            spot=spot,
                            strike=stk,
                            expiry=str(c_exp),
                            option_type=opt_t,
                            ltp=lp,
                        )
                        if g:
                            c.delta = g.delta
                            c.gamma = g.gamma
                            c.theta = g.theta
                            c.vega = g.vega
                            if not getattr(c, "iv", None) and g.iv_pct > 0:
                                c.iv = g.iv_pct
                    except Exception as e_cg:
                        logger.debug(
                            f"[market.options] Greek calculation failed for {getattr(c, 'symbol', 'UNKNOWN')}: {e_cg}"
                        )
        except Exception as e_greeks:
            logger.debug(f"[market.options] Dynamic Greeks enrichment exception: {e_greeks}")

    # 4. Canonical Lot Size Verification (SSOT):
    # Ensure all option contracts carry the authoritative SEBI contract lot size (single batch lookup)
    try:
        from market.symbol_master import get_lot_sizes_batch as _batch_lots
        from market.instruments import get_fno_lot_size as _inst_lot

        lot_by_sym = _batch_lots(
            [getattr(c, "symbol", "") for c in chain if getattr(c, "symbol", "")]
        )
        und_lot_cache: dict[tuple[str, str], int] = {}
        for c in chain:
            sym = getattr(c, "symbol", "")
            und = getattr(c, "underlying", "") or clean_und
            exp = str(getattr(c, "expiry", "") or "")
            canon_lot = int(lot_by_sym.get(sym, 0) or 0)
            if canon_lot <= 1:
                uk = (und, exp)
                if uk not in und_lot_cache:
                    und_lot_cache[uk] = int(_inst_lot(und, expiry_date=exp or None) or 0)
                canon_lot = und_lot_cache[uk]
            if canon_lot > 0:
                c.lot_size = canon_lot
    except Exception as e_lot:
        logger.debug(f"[market.options] Canonical lot size verification note: {e_lot}")

    return chain


def _parse_secondary_expiry_date(raw_exp: str) -> Any:
    """Parse common secondary/scraper expiry formats into a date object or None."""
    from datetime import datetime as _dt

    clean = str(raw_exp or "").strip()
    if not clean:
        return None
    exp_candidates = [clean]
    if len(clean) >= 10 and (clean[4] == "-" or clean[2] in "-/"):
        exp_candidates.append(clean[:10])
    for cand in exp_candidates:
        for fmt in (
            "%Y-%m-%d",
            "%d-%b-%Y",
            "%d-%b-%y",
            "%d-%m-%Y",
            "%d/%m/%Y",
            "%Y/%m/%d",
            "%Y%m%d",
            "%d%b%Y",
            "%d%b%y",
        ):
            try:
                return _dt.strptime(cand, fmt).date()
            except ValueError:
                continue
    return None


def _canonicalize_secondary_chain(chain: list[OptionsContract], underlying: str) -> None:
    """Map secondary/scraper contract symbols (e.g. Flattrade Noren or NSE scraper) to canonical exchange-master tickers."""
    if not chain:
        return
    try:
        from datetime import datetime as _dt
        from market.contract_selection import get_listed_contracts

        listed = get_listed_contracts(underlying)
        if not listed:
            # Cold-boot / Fyers-master-offline fallback: synthesize canonical ticker via Fyers SSOT formatter
            from brokers.fyers import format_fyers_option_symbol
            from market.instruments import get_fno_lot_size

            for c in chain:
                exp_d = _parse_secondary_expiry_date(str(getattr(c, "expiry", "") or ""))
                stk = round(float(getattr(c, "strike", 0.0) or 0.0), 4)
                opt_t = str(getattr(c, "option_type", "") or "").upper()
                if exp_d is None or stk <= 0 or opt_t not in ("CE", "PE"):
                    continue
                try:
                    c.symbol = format_fyers_option_symbol(underlying, exp_d, stk, opt_t)
                    c.expiry = exp_d.isoformat()
                    if int(getattr(c, "lot_size", 0) or 0) <= 1:
                        lot = get_fno_lot_size(underlying, expiry_date=exp_d)
                        if lot > 0:
                            c.lot_size = lot
                except (ValueError, TypeError):
                    continue
            return
        lookup: dict[tuple[Any, float, str], Any] = {}
        by_strike_type: dict[tuple[float, str], list[Any]] = {}
        for lc in listed:
            if lc.strike is None or lc.option_type not in ("CE", "PE"):
                continue
            stk_k = round(float(lc.strike), 4)
            opt_k = str(lc.option_type).upper()
            lookup[(lc.expiry, stk_k, opt_k)] = lc
            by_strike_type.setdefault((stk_k, opt_k), []).append(lc)
        if not lookup:
            return
        for bucket in by_strike_type.values():
            bucket.sort(key=lambda item: item.expiry)
        today_d = _dt.now().date()

        for c in chain:
            exp_d = _parse_secondary_expiry_date(str(getattr(c, "expiry", "") or ""))
            stk = round(float(getattr(c, "strike", 0.0) or 0.0), 4)
            opt_t = str(getattr(c, "option_type", "") or "").upper()
            lc = lookup.get((exp_d, stk, opt_t)) if exp_d is not None else None
            if lc is None:
                cands = by_strike_type.get((stk, opt_t))
                if cands:
                    if exp_d is not None:
                        near = [item for item in cands if abs((item.expiry - exp_d).days) <= 7]
                        if near:
                            lc = min(near, key=lambda item: abs((item.expiry - exp_d).days))
                    else:
                        active = [item for item in cands if item.expiry >= today_d]
                        lc = active[0] if active else cands[-1]
            if lc:
                c.symbol = lc.symbol
                c.expiry = lc.expiry.isoformat()
                if lc.lot_size > 0:
                    c.lot_size = lc.lot_size
                if getattr(lc, "exchange", ""):
                    c.exchange = lc.exchange
    except Exception as e_canon:
        logger.debug(
            f"[market.options] Secondary chain canonicalization skipped for {underlying}: {e_canon}"
        )


def _should_defer_bg_swr_refresh(clean_sym: str) -> bool:
    """
    Skip redundant _bg_refresh_chain submissions when Fyers data bucket is RED
    or OptionsChainManager already owns periodic refresh for clean_sym.
    """
    try:
        from market.fyers_rate_gate import get_fyers_rate_gate

        rg_status = get_fyers_rate_gate().get_status()
        if str(rg_status.get("congestion_tier", "")).upper() == "RED":
            return True
    except Exception as e_rg:
        logger.debug(f"[Options] Rate-gate probe for SWR skipped: {e_rg}")
    try:
        from market.oc_manager import get_oc_manager

        ocm = get_oc_manager()
        if bool(getattr(ocm, "_running", False)) and clean_sym in ocm.subscribed_symbols:
            return True
    except Exception as e_ocm:
        logger.debug(f"[Options] OCM ownership probe for SWR skipped: {e_ocm}")
    return False


def get_options_chain(
    underlying: str,
    expiry: Optional[str] = None,
    *,
    bypass_cache: bool = False,
    strikecount: int = 20,
    allow_rest_fallback: bool = True,
) -> list[OptionsContract]:
    """
    Full options chain for an underlying index, stock, or MCX commodity.

    Fallback chain:
      1. Data broker (live, full Greeks) — supports NFO, MCX, CDS
      2. For MCX commodities: Black-76 theoretical options chain using live continuous futures quote
      3. For NSE equities/indices: NSE public API scraper (delayed, basic Greeks)
      4. Empty list (silent — never raises)

    Args:
        underlying: e.g. "NIFTY", "BANKNIFTY", "RELIANCE", "CRUDEOIL", "GOLD"
        expiry:     "YYYY-MM-DD" — nearest expiry if None
        bypass_cache: If True, bypasses in-memory cache to fetch fresh data from broker (used by OCM refresher)

    Returns:
        List of OptionsContract sorted by strike then type (CE/PE).
    """
    from market.calendar import is_market_open
    from market.instruments import (
        COMMODITY_SYMBOLS,
        is_derivative_eligible,
        resolve_corporate_alias,
    )

    clean_sym = (
        underlying.upper()
        .replace("MCX:", "")
        .replace("CDS:", "")
        .replace("NFO:", "")
        .replace("NSE:", "")
        .replace("BSE:", "")
        .strip()
    )
    clean_sym = resolve_corporate_alias(clean_sym)
    is_commodity = clean_sym in COMMODITY_SYMBOLS or underlying.upper().startswith("MCX:")
    is_index = clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")

    # Fast-exit for non-derivative cash equities (prevents 80s web scraper timeouts & SLO corruption)
    if not is_derivative_eligible(clean_sym):
        return []

    # ── Fast-path in-memory chain cache check ──
    # If the default/nearest chain is already cached and valid, return it instantly with zero REST calls
    cache_key = f"{clean_sym}:{expiry or 'nearest'}"
    now = time.time()
    if not bypass_cache:
        hit_chain: Optional[list[OptionsContract]] = None
        hit_swr = False
        hit_age_sec = 999.0
        with _CHAIN_CACHE_LOCK:
            if cache_key in _CHAIN_CACHE:
                cached_at, cached_chain = _CHAIN_CACHE[cache_key]
                ttl = get_chain_cache_ttl(
                    is_broker=True, is_empty=not bool(cached_chain), symbol=clean_sym
                )
                age_sec = now - cached_at
                hit_age_sec = age_sec
                if age_sec < ttl:
                    _CHAIN_CACHE.move_to_end(cache_key)
                    _CHAIN_CACHE_ADAPTER.record_hit()
                    hit_chain = _clone_options_chain(cached_chain)
                # Non-blocking background SWR in live production bounded tightly so stale OI/IV never drives setups
                elif cached_chain and (
                    (
                        not allow_rest_fallback
                        and age_sec
                        < (
                            ttl * 2.0
                            if is_market_open(
                                "MCX"
                                if is_commodity
                                else ("BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO")
                            )
                            else max(ttl * 4.0, ttl + 180.0)
                        )
                    )
                    or (not _is_test_runner() and age_sec < max(ttl * 1.5, ttl + 30.0))
                ):
                    _CHAIN_CACHE.move_to_end(cache_key)
                    _CHAIN_CACHE_ADAPTER.record_swr_hit()
                    hit_chain = _clone_options_chain(cached_chain)
                    hit_swr = True
        if hit_chain is None:
            _CHAIN_CACHE_ADAPTER.record_miss()
        if hit_chain is not None:
            if hit_swr:
                _overlay_live_quotes_on_chain(hit_chain, refresh_greeks=True)
                if not _should_defer_bg_swr_refresh(clean_sym):
                    with _IN_FLIGHT_CHAIN_LOCK:
                        spawn_bg = cache_key not in _BG_CHAIN_REFRESH_KEYS
                        if spawn_bg:
                            _BG_CHAIN_REFRESH_KEYS.add(cache_key)
                    if spawn_bg:

                        def _bg_refresh_chain() -> None:
                            try:
                                get_options_chain(
                                    underlying,
                                    expiry,
                                    bypass_cache=True,
                                    strikecount=strikecount,
                                )
                            except Exception as exc_bg:
                                logger.debug(
                                    f"[Options] Background SWR chain refresh failed for {clean_sym}: {exc_bg}"
                                )
                            finally:
                                with _IN_FLIGHT_CHAIN_LOCK:
                                    _BG_CHAIN_REFRESH_KEYS.discard(cache_key)

                        from engine.shared_executors import get_io_executor

                        get_io_executor().submit(_bg_refresh_chain)
                return hit_chain
            if hit_age_sec >= 1.0 or _is_test_runner():
                _overlay_live_quotes_on_chain(hit_chain)
            return hit_chain

    # Institutional Single-Stock Physical Expiry Rollover:
    # Single-stock options are physically settled. In the final four calendar days
    # before the listed, effective-dated expiry, near-month stock options can incur
    # delivery margin and settlement risk.
    # CRITICAL: Check pure calendar math first (zero API calls) before querying expiries.
    if not is_commodity and not is_index and expiry is None:
        try:
            if alert_expiry.is_monthly_physical_expiry_week():
                avail_exps: list[str] = []
                try:
                    from market.symbol_master import get_active_expiries

                    avail_exps = get_active_expiries(clean_sym, exchange="NFO") or []
                except Exception:
                    avail_exps = []
                if not avail_exps:
                    avail_exps = get_expiries(clean_sym)
                if alert_expiry.is_monthly_physical_expiry_week(
                    symbol=clean_sym, available_expiries=avail_exps
                ):
                    exp_res = alert_expiry.resolve_recommended_derivative_expiry(
                        symbol=clean_sym,
                        instrument_type="OPTION",
                        available_expiries=avail_exps,
                    )
                    if exp_res.get("is_next_month_routed"):
                        expiry = exp_res.get("recommended_expiry")
                        cache_key = f"{clean_sym}:{expiry}"
                        logger.info(
                            f"[Options] Single-stock {clean_sym} in physical expiry week: "
                            f"routed to next-month contract {expiry} and its live data."
                        )
                        # Re-check cache for the resolved next-month contract
                        resolved_hit: Optional[list[OptionsContract]] = None
                        with _CHAIN_CACHE_LOCK:
                            if cache_key in _CHAIN_CACHE:
                                cached_at, cached_chain = _CHAIN_CACHE[cache_key]
                                ttl = get_chain_cache_ttl(
                                    is_broker=True,
                                    is_empty=not bool(cached_chain),
                                    symbol=clean_sym,
                                )
                                if (now - cached_at) < ttl:
                                    _store_in_chain_cache(f"{clean_sym}:nearest", cached_chain)
                                    resolved_hit = _clone_options_chain(cached_chain)
                        if resolved_hit is not None:
                            return resolved_hit
        except Exception as e_exp:
            logger.debug(f"[Options] Physical expiry check error for {clean_sym}: {e_exp}")

    # Single-Flight: Coalesce concurrent requests for the exact same underlying option chain
    is_leader = False
    is_reentrant_follower = False
    current_tid = threading.get_ident()
    with _IN_FLIGHT_CHAIN_LOCK:
        if cache_key in _IN_FLIGHT_CHAIN_EVENTS:
            leader_tid, evt, box = _IN_FLIGHT_CHAIN_EVENTS[cache_key]
            if leader_tid == current_tid:
                is_reentrant_follower = True
        else:
            evt = threading.Event()
            box = [None]
            _IN_FLIGHT_CHAIN_EVENTS[cache_key] = (current_tid, evt, box)
            is_leader = True
            t0 = time.monotonic()

    _rate_dl_now: Optional[float] = None
    try:
        from market.fyers_rate_gate import get_thread_rate_deadline

        _rate_dl_now = get_thread_rate_deadline()
    except Exception:
        _rate_dl_now = None

    if not is_leader and not is_reentrant_follower:
        wait_cap = 8.0
        if _rate_dl_now is not None:
            rem_wait = _rate_dl_now - time.monotonic() - 0.5
            if rem_wait <= 0.1:
                return []
            wait_cap = min(wait_cap, rem_wait)
        evt.wait(timeout=wait_cap)
        with _CHAIN_CACHE_LOCK:
            if cache_key in _CHAIN_CACHE:
                return _clone_options_chain(_CHAIN_CACHE[cache_key][1])
        if box[0] is not None:
            return _clone_options_chain(box[0])
        return []

    chain_result: list[OptionsContract] = []
    _budget_shed = False
    _inner_dl_active = False
    _op_deadline = (
        min(_rate_dl_now, time.monotonic() + 10.0)
        if _rate_dl_now is not None
        else (time.monotonic() + 8.5)
    )
    try:

        def _serve_swr_if_available() -> Optional[list[OptionsContract]]:
            if is_commodity:
                return None
            prior_snap: Optional[tuple[float, list[OptionsContract]]] = None
            with _CHAIN_CACHE_LOCK:
                prior = _CHAIN_CACHE.get(cache_key) or (
                    _CHAIN_CACHE.get(f"{clean_sym}:nearest") if not is_index else None
                )
                if (
                    prior
                    and prior[1]
                    and len(prior[1]) > 0
                    and (now - float(prior[0] or 0.0)) <= 1800.0
                ):
                    prior_snap = (prior[0], _clone_options_chain(prior[1]))
            if prior_snap is not None:
                cached_at, cloned_chain = prior_snap
                _overlay_live_quotes_on_chain(cloned_chain)
                record_source("options", "broker_swr_cached")
                logger.info(
                    f"[market.options] ⚡ Stale-While-Revalidate: Served cached options chain for {clean_sym} "
                    f"({len(cloned_chain)} contracts, age {now - cached_at:.1f}s) under broker throttle."
                )
                return cloned_chain
            return None

        if not allow_rest_fallback:
            swr_ram = _serve_swr_if_available()
            if swr_ram is not None:
                chain_result = swr_ram
                return swr_ram
            _budget_shed = True
            return []

        if (
            _rate_dl_now is not None
            and not _is_test_runner()
            and (_rate_dl_now - time.monotonic()) <= 0.35
        ):
            swr_pre = _serve_swr_if_available()
            if swr_pre is not None:
                chain_result = swr_pre
                return swr_pre
            _budget_shed = True
            return []

        # If DATA_CHAIN circuit breaker is currently OPEN, skip Tier 1 broker attempt
        broker_available = True
        fyers_congestion_tier = "GREEN"
        try:
            from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

            if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
                broker_available = False
        except Exception as e_suppressed:
            logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")
        try:
            from brokers.session import get_data_broker_key as _get_dkey
            from market.fyers_rate_gate import get_fyers_rate_gate

            if (_get_dkey() or "fyers") == "fyers":
                fyers_congestion_tier = str(
                    get_fyers_rate_gate().get_diagnostics().get("congestion_tier", "GREEN")
                ).upper()
        except Exception as e_cg:
            logger.debug(f"[market.options] Congestion check skipped: {e_cg}")

        # Bound unbudgeted live option-chain calls inside an 8.5s wall budget without masking SLOs
        if _rate_dl_now is None and not _is_test_runner():
            try:
                from market.fyers_rate_gate import set_thread_rate_deadline as _set_chain_dl

                _set_chain_dl(_op_deadline)
                _inner_dl_active = True
            except Exception as e_dl_set:
                logger.debug(f"[market.options] Internal chain deadline skipped: {e_dl_set}")

        # Tier 0.9: Active Congestion Read-Offload to healthy Standby Broker (e.g. Flattrade)
        # Only triggers under ORANGE/RED Fyers congestion (never when Fyers is GREEN) and keeps strict single-provider provenance.
        tried_secondary_keys: set[str] = set()
        _prime_healthy_chain = False
        try:
            from market.fyers_circuit_breaker import CircuitPlane, is_fyers_prime_healthy

            _prime_healthy_chain = is_fyers_prime_healthy(CircuitPlane.DATA_CHAIN)
        except Exception as exc_ph:
            logger.debug("[Options] Fyers Prime health check skipped: %s", exc_ph)
            _prime_healthy_chain = False
        if (
            broker_available
            and not is_commodity
            and not _is_test_runner()
            and not _prime_healthy_chain
            and fyers_congestion_tier in ("ORANGE", "RED")
        ):
            try:
                from brokers.session import get_standby_data_brokers
                from market.feed_watchdog import is_standby_healthy_for_offload

                for sec_key, sec_broker in get_standby_data_brokers().items():
                    if not is_standby_healthy_for_offload(sec_key):
                        continue
                    tried_secondary_keys.add(sec_key)
                    if hasattr(sec_broker, "get_options_chain"):
                        try:
                            sec_chain = sec_broker.get_options_chain(underlying, expiry)
                        except Exception as exc_sec_one:
                            logger.debug(
                                f"[market.options] Congestion offload ({sec_key}) failed for {underlying}: {exc_sec_one}"
                            )
                            continue
                        if sec_chain and any(
                            float(getattr(c, "last_price", 0.0) or 0.0) > 0 for c in sec_chain
                        ):
                            _canonicalize_secondary_chain(sec_chain, clean_sym)
                            record_source("options", sec_key)
                            sec_chain = enrich_options_chain_deltas(
                                sec_chain, underlying, expiry, allow_nse_scrape=False
                            )
                            _store_in_chain_cache(cache_key, sec_chain)
                            if not is_index:
                                _store_in_chain_cache(f"{clean_sym}:nearest", sec_chain)
                            _schedule_chain_snapshot_archive(clean_sym, sec_chain, provider=sec_key)
                            logger.info(
                                f"[market.options] Read-offloaded options chain for {underlying} to healthy standby ({sec_key}) under Fyers {fyers_congestion_tier}."
                            )
                            chain_result = sec_chain
                            return sec_chain
            except Exception as exc_off:
                logger.debug(
                    f"[market.options] Congestion read-offload skipped for {underlying}: {exc_off}"
                )

        # Tier 1: primary data broker (live broker feed)
        primary_chain_failed = not broker_available
        if broker_available:
            try:
                primary_brk = get_data_broker()
                _b_oc_fn = primary_brk.get_options_chain
                if (
                    int(strikecount) != 20
                    and "strikecount" in inspect.signature(_b_oc_fn).parameters
                ):
                    chain = _b_oc_fn(underlying, expiry, strikecount=int(strikecount))
                else:
                    chain = _b_oc_fn(underlying, expiry)
                record_source("options", "broker")
                if chain and any(float(getattr(c, "last_price", 0.0) or 0.0) > 0 for c in chain):
                    chain = enrich_options_chain_deltas(
                        chain, underlying, expiry, allow_nse_scrape=False
                    )
                    _store_in_chain_cache(cache_key, chain)
                    if not is_commodity and not is_index:
                        _store_in_chain_cache(f"{clean_sym}:nearest", chain)
                    _schedule_chain_snapshot_archive(clean_sym, chain, provider="broker")
                    chain_result = chain
                    return chain
                fail_map = getattr(primary_brk, "_last_oc_failure_by_sym", None)
                if isinstance(fail_map, dict):
                    now_m_fail = time.monotonic()
                    if any(
                        (now_m_fail - float(ts_v or 0.0)) <= 8.0
                        for k_v, ts_v in fail_map.items()
                        if clean_sym in str(k_v).upper() or not clean_sym
                    ):
                        primary_chain_failed = True
            except Exception as e:
                primary_chain_failed = True
                warn_fallback(
                    "options", str(e), "commodity_black76" if is_commodity else "secondary_broker"
                )
        if (
            not chain_result
            and _rate_dl_now is not None
            and not _is_test_runner()
            and (_rate_dl_now - time.monotonic()) <= 0.5
        ):
            swr_post = _serve_swr_if_available()
            if swr_post is not None:
                chain_result = swr_post
                return swr_post
            _budget_shed = True
            return []

        # Tier 1b: Automatic Secondary Broker Failover (e.g. Flattrade) ONLY when primary
        # failed, tripped, or is disconnected — never stampede Flattrade on healthy Fyers misses.
        allow_secondary_chain = primary_chain_failed
        if not allow_secondary_chain and not _prime_healthy_chain:
            try:
                from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

                if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
                    allow_secondary_chain = True
            except Exception as e_suppressed:
                logger.debug(f"[options] Non-fatal exception suppressed: {e_suppressed}")
        if not is_commodity and allow_secondary_chain:
            try:
                from brokers.session import get_all_brokers, get_data_broker_key

                pri_key = get_data_broker_key() or "broker"
                all_connected = get_all_brokers()
                for sec_key, sec_broker in all_connected.items():
                    if (
                        sec_key == pri_key
                        or sec_key in tried_secondary_keys
                        or getattr(sec_broker, "_is_mock", False)
                    ):
                        continue
                    if not _is_test_runner() and (_op_deadline - time.monotonic()) < 0.8:
                        break
                    if sec_key == "flattrade":
                        try:
                            from contextlib import nullcontext
                            from market.flattrade_rate_gate import get_flattrade_rate_gate

                            rg = get_flattrade_rate_gate()
                            if getattr(rg, "_cooldown_until", 0.0) > time.time():
                                continue
                            with getattr(rg, "_lock", None) or nullcontext():
                                if len(getattr(rg, "_waiters", ())) >= 3:
                                    continue
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[options] Non-fatal exception suppressed: {e_suppressed}"
                            )
                    if hasattr(sec_broker, "get_options_chain"):
                        try:
                            sec_chain = sec_broker.get_options_chain(underlying, expiry)
                            if sec_chain and any(
                                float(getattr(c, "last_price", 0.0) or 0.0) > 0 for c in sec_chain
                            ):
                                _canonicalize_secondary_chain(sec_chain, clean_sym)
                                record_source("options", sec_key)
                                sec_chain = enrich_options_chain_deltas(
                                    sec_chain, underlying, expiry, allow_nse_scrape=False
                                )
                                _store_in_chain_cache(cache_key, sec_chain)
                                if not is_index:
                                    _store_in_chain_cache(f"{clean_sym}:nearest", sec_chain)
                                logger.info(
                                    f"[market.options] 🔄 Secondary broker failover ({sec_key}) succeeded for {underlying} ({len(sec_chain)} contracts)"
                                )
                                chain_result = sec_chain
                                return sec_chain
                        except Exception as e_sec_opt:
                            logger.debug(
                                f"[market.options] Secondary broker ({sec_key}) options chain failed: {e_sec_opt}"
                            )
            except Exception as e_sec_find:
                logger.debug(f"[market.options] Secondary broker search error: {e_sec_find}")

        # Tier 2: For MCX commodities, only allow Black-76 synthetic chains in explicit mock DEMO/OBSERVE mode;
        # live trading/simulation modes must never fabricate synthetic MCX option chains when broker fails.
        _mcx_trading_mode = os.environ.get("TRADING_MODE", "").upper()
        _mcx_broker_key = ""
        try:
            from brokers.session import get_data_broker_key

            _mcx_broker_key = get_data_broker_key()
        except Exception as e_mcx_key:
            logger.debug(f"[market.options] MCX broker key lookup skipped: {e_mcx_key}")
            _mcx_broker_key = ""
        _mcx_allow_synthetic = _mcx_broker_key == "mock" and _mcx_trading_mode in (
            "DEMO",
            "OBSERVE",
        )
        if is_commodity and _mcx_allow_synthetic:
            try:
                from market.quotes import get_ltp
                from engine.greeks_manager import build_commodity_option_chain_synthetic

                fut_ltp = get_ltp(f"MCX:{clean_sym}") or get_ltp(clean_sym) or 0.0
                if fut_ltp > 0:
                    chain = build_commodity_option_chain_synthetic(
                        clean_sym, futures_price=fut_ltp, expiry_date=expiry
                    )
                    if chain:
                        record_source("options", "black_76_synthetic")
                        _store_in_chain_cache(cache_key, chain)
                        chain_result = chain
                        return chain
            except Exception as e:
                warn_fallback("options", str(e), "none")

            if not broker_available:
                _store_in_chain_cache(cache_key, [])
            chain_result = []
            return []
        elif is_commodity:
            if not broker_available:
                _store_in_chain_cache(cache_key, [])
            chain_result = []
            return []

        # Prefer fresh-enough Stale-While-Revalidate cache (overlaid with live WS quotes)
        # before slow public web scraping when broker feeds are rate-limited/unavailable.
        swr_chain = _serve_swr_if_available()
        if swr_chain is not None:
            chain_result = swr_chain
            return swr_chain

        # Inside a bounded scanner pool thread or when primary Fyers Prime is healthy,
        # shed slow NSE public web scraping (up to 60-180s under Cloudflare/throttle)
        # unless explicitly enabled via CHANAKYA_ENABLE_NSE_SCRAPER_FALLBACK=1.
        is_bse_underlying = clean_sym in (
            "SENSEX",
            "BANKEX",
            "SENSEX50",
        ) or underlying.upper().startswith("BSE:")
        is_mocked = (
            getattr(nse_get_options_chain, "__module__", "") != "market.nse_scraper"
            or hasattr(nse_get_options_chain, "mock")
            or hasattr(nse_get_options_chain, "assert_called")
        )
        _allow_scraper_fb = (
            os.environ.get("CHANAKYA_ENABLE_NSE_SCRAPER_FALLBACK", "").strip() == "1"
        )
        from market.fyers_rate_gate import get_thread_rate_deadline as _get_thr_dl

        _thr_dl = _get_thr_dl()
        _scanner_tight_dl = _thr_dl is not None and (_thr_dl - time.monotonic()) < 7.5
        if not _is_test_runner() and (
            _scanner_tight_dl
            or (_prime_healthy_chain and not primary_chain_failed)
            or (not _allow_scraper_fb and not primary_chain_failed and is_fyers_prime_healthy())
            or (not is_mocked and (_op_deadline - time.monotonic()) < 7.5)
        ):
            _budget_shed = True
            return []

        # Tier 3: NSE public scraper for NSE equities/indices only (BSE SENSEX/BANKEX have no NSE contracts)
        is_test_env = (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        if not is_bse_underlying and not (is_test_env and not is_mocked):
            chain = nse_get_options_chain(underlying, expiry)
            if chain:
                _canonicalize_secondary_chain(chain, clean_sym)
                chain = enrich_options_chain_deltas(
                    chain, underlying, expiry, allow_nse_scrape=False
                )
                record_source("options", "nse_scraper")
                _store_in_chain_cache(cache_key, chain)
                chain_result = chain
                return chain

        # Tier 4: Synthetic chain ONLY in explicit Mock/Demo mode (never during LIVE/PAPER trading with real brokers)

        try:
            from brokers.session import get_data_broker_key

            broker_key = get_data_broker_key()
        except Exception:
            broker_key = ""

        trading_mode = os.environ.get("TRADING_MODE", "").upper()
        allow_synthetic = broker_key == "mock" and trading_mode in ("DEMO", "OBSERVE")
        if allow_synthetic:
            if clean_sym in ("SENSEX", "BANKEX", "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"):
                try:
                    from market.contract_selection import fresh_underlying_price
                    from market.quotes import get_ltp

                    idx_spot = get_ltp(
                        f"BSE:{clean_sym}"
                        if clean_sym in ("SENSEX", "BANKEX")
                        else f"NSE:{clean_sym}"
                    ) or get_ltp(clean_sym)
                    if not idx_spot or idx_spot <= 0:
                        idx_spot = fresh_underlying_price(clean_sym)
                    if not idx_spot or idx_spot <= 0:
                        _ANCHOR_SPOTS = {
                            "NIFTY": 25000.0,
                            "BANKNIFTY": 52500.0,
                            "FINNIFTY": 24000.0,
                            "MIDCPNIFTY": 13000.0,
                            "SENSEX": 82000.0,
                            "BANKEX": 58000.0,
                        }
                        idx_spot = _ANCHOR_SPOTS.get(clean_sym, 0.0)
                    if idx_spot and idx_spot > 0:
                        chain = build_index_synthetic_option_chain(
                            clean_sym, spot=idx_spot, expiry=expiry
                        )
                        if chain:
                            record_source(
                                "options",
                                "index_synthetic_bfo"
                                if clean_sym in ("SENSEX", "BANKEX")
                                else "index_synthetic_nfo",
                            )
                            _store_in_chain_cache(cache_key, chain)
                            chain_result = chain
                            return chain
                except Exception as e_suppressed:
                    logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")

        record_source("options", "none")
        # Never poison cache with empty [] on transient misses; negative-cache only when DATA_CHAIN circuit is open.
        if not broker_available:
            with _CHAIN_CACHE_LOCK:
                existing = _CHAIN_CACHE.get(cache_key)
                if not (existing and existing[1]):
                    _store_in_chain_cache(cache_key, [])
        chain_result = []
        return []
    finally:
        if _inner_dl_active:
            try:
                from market.fyers_rate_gate import set_thread_rate_deadline as _set_chain_dl

                _set_chain_dl(_rate_dl_now)
            except Exception as e_dl_rst:
                logger.debug(f"[market.options] Chain deadline restore skipped: {e_dl_rst}")
        if is_leader:
            box[0] = chain_result
            with _IN_FLIGHT_CHAIN_LOCK:
                _IN_FLIGHT_CHAIN_EVENTS.pop(cache_key, None)
            evt.set()
            try:
                from engine.observability import get_registry
                from market.calendar import is_market_open

                venue = (
                    "MCX"
                    if is_commodity
                    else ("BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE")
                )
                is_live = is_market_open(venue)
                is_success = bool(chain_result) or not is_live

                if not (_budget_shed and not chain_result):
                    get_registry().record_metric(
                        journey_id="options_chain",
                        latency_ms=(time.monotonic() - t0) * 1000.0,
                        success=is_success,
                        metadata={
                            "symbol": clean_sym,
                            "count": len(chain_result),
                            "off_market": not is_live,
                        },
                    )
            except Exception as e_suppressed:
                logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")


def build_index_synthetic_option_chain(
    symbol: str,
    spot: float,
    expiry: Optional[str] = None,
) -> list[OptionsContract]:
    """
    Builds a high-fidelity synthetic ATM/near-ATM options chain for major indices
    (e.g., SENSEX, BANKEX on BSE, or NSE indices when external feeds are unavailable).
    Generates strikes around ATM with realistic pricing, volume, and OI.
    """
    from datetime import datetime

    from market.instruments import canonical_symbol, get_fno_lot_size
    from market.symbol_master import get_strike_step

    from config.constants import IST_ZONE as _ist

    clean_sym = canonical_symbol(symbol)
    is_bse = clean_sym in ("SENSEX", "BANKEX")
    exch = "BFO" if is_bse else "NFO"
    lot_sz = get_fno_lot_size(clean_sym)

    today = datetime.now(_ist)
    if expiry:
        exp_str = expiry
    else:
        from market.calendar import get_nearest_weekly_expiry, get_nearest_monthly_expiry

        resolver = (
            get_nearest_weekly_expiry
            if clean_sym in ("NIFTY", "SENSEX")
            else get_nearest_monthly_expiry
        )
        exp_str = resolver(clean_sym, ref_date=today.date(), ref_time=today.time()).isoformat()

    step = get_strike_step(clean_sym, spot=spot)
    atm_strike = round(spot / step) * step

    contracts: list[OptionsContract] = []
    base_extrinsic = max(15.0, spot * 0.0075)

    for offset in range(-6, 7):
        strike = float(atm_strike + (offset * step))
        dist_from_spot = strike - spot

        # CE
        ce_intrinsic = max(0.0, spot - strike)
        ce_ltp = round(ce_intrinsic + max(2.0, base_extrinsic - max(0.0, dist_from_spot * 0.4)), 1)
        ce_sym = f"{clean_sym}{format_strike(strike)}CE"
        contracts.append(
            OptionsContract(
                symbol=ce_sym,
                underlying=clean_sym,
                expiry=exp_str,
                strike=strike,
                option_type="CE",
                last_price=ce_ltp,
                oi=25000 + abs(offset) * 3000,
                oi_change=1200 if offset >= 0 else -600,
                volume=35000 + abs(offset) * 2000,
                pchange=5.0 if offset <= 0 else -3.0,
                lot_size=lot_sz,
                exchange=exch,
            )
        )

        # PE
        pe_intrinsic = max(0.0, strike - spot)
        pe_ltp = round(pe_intrinsic + max(2.0, base_extrinsic - max(0.0, -dist_from_spot * 0.4)), 1)
        pe_sym = f"{clean_sym}{format_strike(strike)}PE"
        contracts.append(
            OptionsContract(
                symbol=pe_sym,
                underlying=clean_sym,
                expiry=exp_str,
                strike=strike,
                option_type="PE",
                last_price=pe_ltp,
                oi=25000 + abs(offset) * 3000,
                oi_change=1400 if offset <= 0 else -500,
                volume=32000 + abs(offset) * 2000,
                pchange=4.0 if offset >= 0 else -4.0,
                lot_size=lot_sz,
                exchange=exch,
            )
        )

    return contracts


def get_expiries(underlying: str, allow_chain_fallback: bool = False) -> list[str]:
    """
    All available expiry dates for an underlying (sorted ascending).
    Returns dates as "YYYY-MM-DD" strings.
    allow_chain_fallback is False by default to prevent mutual recursion loops with get_options_chain.
    """
    clean_u = (
        underlying.replace("NSE:", "")
        .replace("BSE:", "")
        .replace("NFO:", "")
        .replace("MCX:", "")
        .upper()
        .strip()
    )
    from market.instruments import is_derivative_eligible, resolve_corporate_alias

    clean_u = resolve_corporate_alias(clean_u)

    if not is_derivative_eligible(clean_u):
        return []

    now = time.time()
    cached_pair = _EXPIRIES_CACHE.get(clean_u)
    if cached_pair is not None:
        cached_at, cached_exp = cached_pair
        ttl = _EXPIRIES_CACHE_TTL if cached_exp else 15.0
        if (now - cached_at) < ttl:
            return list(cached_exp)

    try:
        broker = get_data_broker()
        if hasattr(broker, "get_expiries"):
            exp = broker.get_expiries(underlying)
            if exp:
                _store_expiries_cache(clean_u, now, exp)
                return exp
    except Exception as e_suppressed:
        logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")

    from market.instruments import COMMODITY_SYMBOLS

    if clean_u in COMMODITY_SYMBOLS or underlying.upper().startswith("MCX:"):
        try:
            from engine.greeks_manager import get_mcx_prompt_expiry_and_dte

            exp_date, _ = get_mcx_prompt_expiry_and_dte(clean_u)
            if exp_date:
                _store_expiries_cache(clean_u, now, [exp_date])
                return [exp_date]
        except Exception as e_suppressed:
            logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")

    try:
        from market.nse_scraper import nse_get_expiries

        exp = nse_get_expiries(underlying)
        if exp:
            _store_expiries_cache(clean_u, now, exp)
            return exp
    except Exception as e_suppressed:
        logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")

    if allow_chain_fallback:
        try:
            chain = get_options_chain(underlying)
            dates = sorted({c.expiry for c in chain if c.expiry})
            _store_expiries_cache(clean_u, now, dates)
            return dates
        except Exception as e_suppressed:
            logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")

    # Negative caching to prevent hot rate-limit retry loops
    _store_expiries_cache(clean_u, now, [])
    return []


def get_options_snapshot(
    underlying: str,
    expiry: Optional[str] = None,
    *,
    allow_rest_fallback: bool = True,
) -> tuple[list[OptionsContract], Optional[float], list[str], dict[str, Any]]:
    """
    Unified options snapshot returning (contracts, live_spot_price, available_expiries, source_info).
    source_info conveys transparent provenance: provider, source, data_state, is_realtime, and as_of timestamps.
    """
    from datetime import datetime, timezone
    from brokers.session import get_data_broker, get_data_broker_key
    from market.calendar import is_market_open
    from market.instruments import is_derivative_eligible, resolve_corporate_alias

    clean_u = underlying.replace("NSE:", "").replace("BSE:", "").upper().strip()
    clean_u = resolve_corporate_alias(clean_u)
    is_bse = clean_u in ("SENSEX", "BANKEX")
    market_open = is_market_open("BSE" if is_bse else "NSE")
    now_utc = datetime.now(timezone.utc).isoformat()
    now_ist = datetime.now(IST_ZONE).strftime("%I:%M:%S %p IST")

    if not is_derivative_eligible(clean_u):
        source_info = {
            "provider": "none",
            "source": "NOT_DERIVATIVE_ELIGIBLE",
            "data_state": "UNAVAILABLE",
            "is_realtime": False,
            "is_market_open": market_open,
            "as_of": now_utc,
            "as_of_display": now_ist,
            "source_label": f"{clean_u} is not an approved F&O derivative underlying",
        }
        return [], None, [], source_info

    cache_key = f"{clean_u}:{expiry or 'nearest'}"
    now_ts = time.time()
    with _SNAPSHOT_LOCK:
        if cache_key in _SNAPSHOT_CACHE:
            cached_at, cached_res = _SNAPSHOT_CACHE[cache_key]
            if (now_ts - cached_at) < _SNAPSHOT_TTL:
                _SNAPSHOT_CACHE.move_to_end(cache_key)
                _SNAPSHOT_CACHE_ADAPTER.record_hit()
                return cached_res
    _SNAPSHOT_CACHE_ADAPTER.record_miss()

    # Tier 1: Delegate through unified get_options_chain() so _CHAIN_CACHE and
    # _IN_FLIGHT_CHAIN_LOCK single-flight coalescing prevent duplicate broker REST storms.
    try:
        broker = get_data_broker()
        broker_name = get_data_broker_key() or getattr(broker, "name", "broker")
        if broker:
            chain = _resolve_chain_for_analytics(
                underlying, expiry, allow_rest_fallback=allow_rest_fallback
            )
            if chain and any(float(getattr(c, "last_price", 0.0) or 0.0) > 0 for c in chain):
                spot = 0.0
                try:
                    from market.quotes import get_ltp as _mkt_ltp, get_quote as _mkt_quote

                    _q_spot = _mkt_quote([underlying], ws_only=not allow_rest_fallback) or {}
                    _q_obj = _q_spot.get(underlying)
                    spot = float(getattr(_q_obj, "last_price", 0.0) or 0.0) if _q_obj else 0.0
                    if spot <= 0 and allow_rest_fallback:
                        spot = float(_mkt_ltp(underlying) or 0.0)
                except Exception:
                    spot = 0.0
                if (not spot or spot <= 0) and allow_rest_fallback:
                    try:
                        spot_fn = getattr(broker, "get_ltp", None)
                        if callable(spot_fn):
                            spot = float(spot_fn(underlying) or 0.0)
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[market.options] Non-fatal exception suppressed: {e_suppressed}"
                        )
                expiries = sorted({c.expiry for c in chain if getattr(c, "expiry", None)})
                if not expiries and allow_rest_fallback:
                    expiries = get_expiries(underlying)
                from market.source_tracker import get_last_source as _get_last_opt_source

                _opt_src = str(_get_last_opt_source("options") or "").lower()
                if not market_open:
                    _snap_state = "OFF_MARKET"
                    _snap_realtime = False
                elif _opt_src in ("flattrade", "standby", "secondary_broker"):
                    _snap_state = "STANDBY_BROKER"
                    _snap_realtime = True
                elif "synthetic" in _opt_src or "black76" in _opt_src:
                    _snap_state = "SYNTHETIC_MODEL"
                    _snap_realtime = False
                elif _opt_src in ("none", "disk_cache", "cache"):
                    _snap_state = "CACHED"
                    _snap_realtime = False
                else:
                    _snap_state = "LIVE"
                    _snap_realtime = True
                _eff_provider = _opt_src if _opt_src not in ("none", "broker") else broker_name
                obs_utc = now_utc
                try:
                    with _CHAIN_CACHE_LOCK:
                        _ck = f"{clean_u}:{expiry or 'nearest'}"
                        _ce = _CHAIN_CACHE.get(_ck) or _CHAIN_CACHE.get(f"{clean_u}:nearest")
                        if _ce and _ce[0] > 0:
                            obs_utc = datetime.fromtimestamp(
                                float(_ce[0]), timezone.utc
                            ).isoformat()
                except Exception as exc_obs:
                    logger.debug(f"[market.options] Cache observation timestamp skipped: {exc_obs}")
                source_info = {
                    "provider": _eff_provider,
                    "source": "BROKER_REST"
                    if _opt_src in ("broker", broker_name)
                    else _opt_src.upper(),
                    "data_state": _snap_state,
                    "is_realtime": _snap_realtime,
                    "is_market_open": market_open,
                    "as_of": obs_utc,
                    "as_of_display": now_ist,
                    "observation_time": obs_utc,
                    "receipt_time": now_utc,
                    "source_label": (
                        f"{_eff_provider.upper()} {_snap_state.replace('_', ' ').title()} Feed"
                        if market_open
                        else f"{_eff_provider.upper()} Settled Previous EOD (Market Closed)"
                    ),
                }
                res = (chain, spot, expiries, source_info)
                with _SNAPSHOT_LOCK:
                    _store_in_snapshot_cache(cache_key, res, now_ts)
                return res
    except ImportError as exc:
        logger.info(
            "[market.options] Tier 1 broker options SDK not installed, using Tier 2 fallback: %s",
            exc,
        )
    except Exception as exc:
        if "not installed" in str(exc).lower():
            logger.info(
                "[market.options] Tier 1 broker options SDK not available, using Tier 2 fallback: %s",
                exc,
            )
        else:
            logger.warning("[market.options] Tier 1 primary broker options fetch failed: %s", exc)

    # Tier 2: Upgraded NSE Scraper v3 (Delayed Fallback)
    if allow_rest_fallback:
        try:
            from market.nse_scraper import nse_fetch_full_snapshot

            contracts, spot, expiries = nse_fetch_full_snapshot(underlying, expiry)
            if contracts:
                source_info = {
                    "provider": "nse_scraper",
                    "source": "SCRAPER_FALLBACK",
                    "data_state": "DELAYED" if market_open else "OFF_MARKET",
                    "is_realtime": False,
                    "is_market_open": market_open,
                    "as_of": now_utc,
                    "as_of_display": now_ist,
                    "source_label": (
                        "NSE Public Scraper (~15m Delayed Fallback)"
                        if market_open
                        else "NSE Public Settled Previous EOD (Market Closed)"
                    ),
                }
                return contracts, spot, expiries, source_info
        except Exception as e_suppressed:
            logger.debug(f"[market.options] Non-fatal exception suppressed: {e_suppressed}")

    # Tier 3: Honest Disconnected / Broker Required
    source_info = {
        "provider": "none",
        "source": "UNAVAILABLE",
        "data_state": "BROKER_REQUIRED" if is_bse else "UNAVAILABLE",
        "is_realtime": False,
        "is_market_open": market_open,
        "as_of": now_utc,
        "as_of_display": now_ist,
        "source_label": f"BSE {clean_u} Broker Required for BFO"
        if is_bse
        else "Data Feed Unavailable",
    }
    return [], None, [], source_info


def _field(c: Any, key: str, default: Any = None) -> Any:
    """Universal accessor that seamlessly extracts attributes from objects or dictionary keys."""
    if c is None:
        return default
    if isinstance(c, dict):
        return c.get(key, default)
    return getattr(c, key, default)


def chain_to_dataframe(contracts: list[Any]) -> pd.DataFrame:
    """
    Convert options chain list to a pivot-style DataFrame
    matching the standard market display format:

        Strike | CE LTP | CE OI | CE IV | PE LTP | PE OI | PE IV
    """
    if not contracts:
        return pd.DataFrame()

    rows: dict[float, dict] = {}
    for c in contracts:
        strike = float(_field(c, "strike", 0.0) or 0.0)
        if strike <= 0:
            continue
        if strike not in rows:
            rows[strike] = {"strike": strike}
        prefix = str(_field(c, "option_type", "")).upper()
        if prefix not in ("CE", "PE"):
            continue
        rows[strike][f"{prefix}_ltp"] = float(_field(c, "last_price", 0.0) or 0.0)
        rows[strike][f"{prefix}_oi"] = int(_field(c, "oi", 0) or 0)
        rows[strike][f"{prefix}_oi_chg"] = int(_field(c, "oi_change", 0) or 0)
        rows[strike][f"{prefix}_volume"] = int(_field(c, "volume", 0) or 0)
        rows[strike][f"{prefix}_iv"] = float(_field(c, "iv", 0.0) or 0.0)
        rows[strike][f"{prefix}_symbol"] = str(_field(c, "symbol", "") or "")

    df = pd.DataFrame(list(rows.values()))
    if df.empty:
        return df
    df = df.sort_values("strike").reset_index(drop=True)

    # Ensure all columns exist even if one side is missing
    for side in ("CE", "PE"):
        for col in ("ltp", "oi", "oi_chg", "volume", "iv"):
            full = f"{side}_{col}"
            if full not in df.columns:
                df[full] = 0.0

    col_order = [
        "strike",
        "CE_ltp",
        "CE_oi",
        "CE_oi_chg",
        "CE_volume",
        "CE_iv",
        "PE_ltp",
        "PE_oi",
        "PE_oi_chg",
        "PE_volume",
        "PE_iv",
    ]
    return df[[c for c in col_order if c in df.columns]]


@dataclass(slots=True)
class ATMStraddleMetrics:
    """Institutional At-The-Money (ATM) Straddle Pricing & Expected Move Bounds."""

    underlying: str
    spot: float
    atm_strike: float
    ce_symbol: str
    pe_symbol: str
    ce_ltp: float
    pe_ltp: float
    straddle_price: float
    expected_move_pts: float
    expected_high: float
    expected_low: float
    expansion_threshold: float
    noise_corridor_high: float
    noise_corridor_low: float
    is_realtime: bool = True
    expiry: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_atm_straddle_metrics(
    underlying: str,
    spot: Optional[float] = None,
    expiry: Optional[str] = None,
) -> Optional[ATMStraddleMetrics]:
    """
    Computes institutional ATM Straddle Price and Expected Move boundaries.
    The ATM Straddle (CE LTP + PE LTP at closest strike) represents the options market's
    priced session move. Moves within +/- 0.4x Straddle are theta chop;
    moves exceeding 1.0x Straddle break market maker gamma walls.
    """
    clean_u = underlying.replace("NSE:", "").replace("BSE:", "").upper().strip()
    if spot is None or spot <= 0:
        try:
            from market.quotes import get_ltp

            spot = float(get_ltp(clean_u) or 0.0)
        except Exception:
            spot = 0.0

    if not spot or spot <= 0:
        return None

    chain = get_options_chain(clean_u, expiry=expiry)
    if not chain:
        return None

    valid_contracts = [c for c in chain if float(_field(c, "last_price", 0.0) or 0.0) > 0]
    if not valid_contracts:
        return None

    atm_k = get_atm_strike(clean_u, spot)
    atm_ce = next(
        (
            c
            for c in valid_contracts
            if float(_field(c, "strike", 0.0) or 0.0) == atm_k
            and str(_field(c, "option_type", "")).upper() == "CE"
        ),
        None,
    )
    atm_pe = next(
        (
            c
            for c in valid_contracts
            if float(_field(c, "strike", 0.0) or 0.0) == atm_k
            and str(_field(c, "option_type", "")).upper() == "PE"
        ),
        None,
    )

    if not atm_ce or not atm_pe:
        ce_candidates = [
            c for c in valid_contracts if str(_field(c, "option_type", "")).upper() == "CE"
        ]
        pe_candidates = [
            c for c in valid_contracts if str(_field(c, "option_type", "")).upper() == "PE"
        ]
        if not ce_candidates or not pe_candidates:
            return None
        atm_ce = min(
            ce_candidates, key=lambda c: abs(float(_field(c, "strike", 0.0) or 0.0) - spot)
        )
        atm_pe = min(
            pe_candidates, key=lambda c: abs(float(_field(c, "strike", 0.0) or 0.0) - spot)
        )

    ce_ltp = float(_field(atm_ce, "last_price", 0.0) or 0.0)
    pe_ltp = float(_field(atm_pe, "last_price", 0.0) or 0.0)
    if ce_ltp <= 0 or pe_ltp <= 0:
        return None

    straddle_p = round(ce_ltp + pe_ltp, 2)
    expected_move = round(straddle_p * 0.85, 2)
    exp_high = round(atm_k + straddle_p, 2)
    exp_low = round(atm_k - straddle_p, 2)
    exp_thresh = round(straddle_p * 1.15, 2)
    noise_h = round(atm_k + (0.40 * straddle_p), 2)
    noise_l = round(atm_k - (0.40 * straddle_p), 2)
    exp_date = _field(atm_ce, "expiry", None) or expiry

    return ATMStraddleMetrics(
        underlying=clean_u,
        spot=spot,
        atm_strike=atm_k,
        ce_symbol=str(_field(atm_ce, "symbol", f"{clean_u} {atm_k} CE")),
        pe_symbol=str(_field(atm_pe, "symbol", f"{clean_u} {atm_k} PE")),
        ce_ltp=ce_ltp,
        pe_ltp=pe_ltp,
        straddle_price=straddle_p,
        expected_move_pts=expected_move,
        expected_high=exp_high,
        expected_low=exp_low,
        expansion_threshold=exp_thresh,
        noise_corridor_high=noise_h,
        noise_corridor_low=noise_l,
        is_realtime=True,
        expiry=exp_date,
    )


def get_atm_strike(underlying: str, spot: float) -> float:
    """
    Return the at-the-money strike closest to spot price.
    """
    chain = get_options_chain(underlying)
    strikes = sorted(
        {
            float(_field(c, "strike", 0.0) or 0.0)
            for c in chain
            if float(_field(c, "strike", 0.0) or 0.0) > 0
        }
    )
    if not strikes:
        try:
            from market.symbol_master import get_strike_step

            step = get_strike_step(underlying, spot=spot)
            if step > 0:
                return round(spot / step) * step
        except Exception as e_step:
            logger.debug(f"[market.options] Strike step lookup skipped for {underlying}: {e_step}")
        return round(spot / 50.0) * 50.0  # fallback
    return min(strikes, key=lambda s: abs(s - spot))


def _resolve_chain_for_analytics(
    underlying: str,
    expiry: Optional[str] = None,
    *,
    allow_rest_fallback: bool = True,
) -> list[OptionsContract]:
    """Read options chain from OCManager RAM before falling back to get_options_chain."""
    try:
        from market.oc_manager import get_oc_manager

        cached = get_oc_manager().get_cached_chain(underlying, expiry=expiry)
        if cached:
            return cached
    except Exception as exc_ocm:
        logger.debug(
            f"[market.options] OCM analytics chain lookup skipped for {underlying}: {exc_ocm}"
        )
    try:
        return get_options_chain(underlying, expiry, allow_rest_fallback=allow_rest_fallback)
    except TypeError:
        return get_options_chain(underlying, expiry) if allow_rest_fallback else []


def get_pcr(underlying: str, expiry: Optional[str] = None) -> Optional[float]:
    """
    Put-Call Ratio by Open Interest for the given expiry.
    PCR > 1.2 → bearish sentiment; PCR < 0.8 → bullish.
    Returns None if no options contracts exist for this underlying.
    """
    if expiry is None:
        try:
            from market.oc_manager import get_oc_manager

            metrics = get_oc_manager().get_cached_metrics(underlying)
            if metrics and metrics.get("pcr_oi") is not None:
                return float(metrics["pcr_oi"])
        except Exception as exc_m:
            logger.debug(f"[market.options] OCM cached PCR skipped for {underlying}: {exc_m}")
    chain = _resolve_chain_for_analytics(underlying, expiry)
    if not chain:
        return None
    ce_oi = sum(
        int(_field(c, "oi", 0) or 0)
        for c in chain
        if str(_field(c, "option_type", "")).upper() == "CE"
    )
    pe_oi = sum(
        int(_field(c, "oi", 0) or 0)
        for c in chain
        if str(_field(c, "option_type", "")).upper() == "PE"
    )
    if ce_oi == 0 and pe_oi == 0:
        return None
    if ce_oi == 0:
        return 999.0
    return round(pe_oi / ce_oi, 3)


def get_max_pain(underlying: str, expiry: Optional[str] = None) -> Optional[float]:
    """
    Max pain strike — the strike where total options losses for buyers
    are maximised (i.e. where writers profit most).

    Calculated by summing ITM losses across all strikes for CE + PE.
    Returns None if no options contracts exist for this underlying.
    """
    if expiry is None:
        try:
            from market.oc_manager import get_oc_manager

            metrics = get_oc_manager().get_cached_metrics(underlying)
            if metrics and metrics.get("max_pain") is not None:
                return float(metrics["max_pain"])
        except Exception as exc_m:
            logger.debug(f"[market.options] OCM cached max_pain skipped for {underlying}: {exc_m}")
    chain = _resolve_chain_for_analytics(underlying, expiry)
    if not chain:
        return None
    strikes = sorted(
        {
            float(_field(c, "strike", 0.0) or 0.0)
            for c in chain
            if float(_field(c, "strike", 0.0) or 0.0) > 0
        }
    )
    if not strikes:
        return None

    # Build quick lookup: strike → {CE: contract, PE: contract}
    lookup: dict[float, dict[str, Any]] = {}
    for c in chain:
        stk = float(_field(c, "strike", 0.0) or 0.0)
        opt_type = str(_field(c, "option_type", "")).upper()
        if stk > 0 and opt_type in ("CE", "PE"):
            lookup.setdefault(stk, {})[opt_type] = c

    pain: dict[float, float] = {}
    for test_strike in strikes:
        total_pain = 0.0
        for s, contracts in lookup.items():
            ce = contracts.get("CE")
            pe = contracts.get("PE")
            # CE holders lose if test_strike < s (their CE expires worthless)
            if ce and test_strike < s:
                total_pain += max(0.0, s - test_strike) * int(_field(ce, "oi", 0) or 0)
            # PE holders lose if test_strike > s
            if pe and test_strike > s:
                total_pain += max(0.0, test_strike - s) * int(_field(pe, "oi", 0) or 0)
        pain[test_strike] = total_pain

    return min(pain, key=pain.get) if pain else None


# ── Human-Readable Option Formatting ──────────────────────────


def parse_option_symbol(symbol: str) -> dict[str, Any]:
    """
    Parses Indian exchange option symbols (MCX, NFO, BFO, CDS) into components.
    Delegates to institutional SSOT market.instruments.parse_derivative_contract.
    e.g. 'MCX:CRUDEOIL26SEP6500CE' ->
         {'exchange': 'MCX', 'underlying': 'CRUDEOIL', 'expiry_tag': '26SEP', 'strike': 6500.0, 'option_type': 'CE'}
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
      'NATURALGAS26SEP240PE'    -> 'NATURALGAS 240 PE (26 Sep)'
      'GOLD26OCT75000CE'        -> 'GOLD 75000 CE (26 Oct)'
      'NIFTY24DEC24000CE'       -> 'NIFTY 24000 CE (24 Dec)'
    """
    import re
    from datetime import datetime

    if not symbol:
        return ""

    parsed = parse_option_symbol(symbol)
    underlying = parsed.get("underlying") or symbol.replace("MCX:", "").replace("NFO:", "").strip()
    s_val = strike if (strike is not None and strike > 0) else parsed.get("strike", 0.0)
    o_type = option_type if option_type else parsed.get("option_type", "")

    # Format strike nicely (int if whole number, float otherwise)
    if s_val and s_val > 0:
        strike_str = f"{int(s_val)}" if s_val == int(s_val) else f"{s_val:g}"
    else:
        strike_str = ""

    # Format expiry cleanly
    exp_display = ""
    if expiry:
        try:
            d = datetime.strptime(expiry, "%Y-%m-%d")
            exp_display = d.strftime("%d %b")
        except Exception:
            exp_display = str(expiry)
    elif parsed.get("expiry_tag"):
        tag = parsed["expiry_tag"]
        # If tag is like '26SEP' -> '26 Sep'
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
    Audits the real-time liquidity of an option contract based on:
      1. Bid-Ask Spread %: ((ask - bid) / ref_price) * 100
      2. Open Interest (OI) & Day Volume
      3. Slippage Feasibility
    Returns:
      {
         "is_liquid": bool,
         "liquidity_status": "OPTIMAL" | "MODERATE" | "WIDE_SPREAD_CAUTION" | "ILLIQUID",
         "bid_ask_spread_pct": float,
         "best_bid": float,
         "best_ask": float,
         "oi": int,
         "volume": int,
         "slippage_risk": "LOW" | "MEDIUM" | "HIGH",
         "execution_warning": Optional[str]
      }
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

    # Extract fields from object or dict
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

    # Spread calculation
    ref_price = ltp if ltp > 0 else ((bid + ask) / 2.0 if (bid > 0 and ask > 0) else 0.0)
    has_valid_book = bid > 0 and ask > 0 and ask >= bid and ref_price > 0

    if has_valid_book:
        spread_abs = ask - bid
        spread_pct = round((spread_abs / ref_price) * 100.0, 2)
    else:
        spread_pct = None

    # Underlying category checks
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

    # Status classification
    warning = None
    if not has_valid_book:
        if oi >= min_oi_floor and volume >= min_vol_floor:
            # High activity but missing bid/ask in snapshot (e.g. L1 tick feed)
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

    # Verify OI and Volume thresholds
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
    smart_limit_entry = midpoint_price

    return {
        "is_liquid": is_liquid,
        "liquidity_status": status,
        "bid_ask_spread_pct": spread_pct,
        "best_bid": bid,
        "best_ask": ask,
        "midpoint_price": midpoint_price,
        "smart_limit_entry": smart_limit_entry,
        "slippage_guard_passed": slippage_guard_passed,
        "recommended_order_type": recommended_order_type,
        "oi": oi,
        "volume": volume,
        "slippage_risk": risk,
        "execution_warning": warning,
    }


def compute_chain_gex(
    chain: list[Any],
    spot: float,
    underlying: Optional[str] = None,
    lot_size: Optional[int] = None,
) -> dict[str, Any]:
    """
    Computes Institutional Dealer Gamma Exposure (GEX) across an options surface.

    In quant market structure:
      - Customers buy calls/puts; market makers/dealers take the opposing side.
      - Call GEX = Gamma * Spot^2 * 0.01 * Call_OI * LotSize
      - Put GEX = Gamma * Spot^2 * 0.01 * Put_OI * LotSize
      - Net GEX = Total Call GEX - Total Put GEX

    Regimes:
      - POSITIVE_GAMMA_PIN (Net GEX >= 0):
        Dealers hedge counter-trend (buy dips, sell rips), suppressing realized volatility
        and creating range-bound chop / pinning toward Max Pain.
      - NEGATIVE_GAMMA_ACCELERATION (Net GEX < 0):
        Dealers hedge pro-trend (sell breakdowns, buy breakouts), fueling directional explosive
        acceleration and gamma blast volatility expansion.

    Gamma Flip Strike:
      - The strike price where cumulative net GEX transitions between positive and negative.
    """
    from collections import defaultdict
    from datetime import datetime, timezone

    if spot <= 0 or not chain:
        return {
            "net_gex": 0.0,
            "call_gex": 0.0,
            "put_gex": 0.0,
            "gamma_regime": "NEUTRAL",
            "gex_flip_strike": 0.0,
            "is_acceleration_zone": False,
            "contracts_analyzed": 0,
        }

    # Resolve lot size
    resolved_lot = lot_size
    if not resolved_lot or resolved_lot <= 0:
        if underlying:
            try:
                from engine.position_sizer import get_lot_size

                resolved_lot = get_lot_size(underlying) or 1
            except Exception:
                resolved_lot = 1
        else:
            resolved_lot = 1

    # High-Performance In-RAM Vectorized Evaluation (<0.5ms)
    try:
        from market.vectorized_greeks import vectorized_compute_gex

        return vectorized_compute_gex(
            chain, spot=spot, lot_size=resolved_lot, underlying=underlying or ""
        )
    except Exception as e_vec:
        logger.debug(f"[market.options] Vectorized GEX fallback to scalar loop: {e_vec}")

    strike_gex: dict[float, float] = defaultdict(float)
    strike_call_gex: dict[float, float] = defaultdict(float)
    strike_put_gex: dict[float, float] = defaultdict(float)
    strike_dex: dict[float, float] = defaultdict(float)
    total_call_gex = 0.0
    total_put_gex = 0.0
    total_call_dex = 0.0
    total_put_dex = 0.0
    analyzed_count = 0
    now = datetime.now(timezone.utc)

    for c in chain:
        if isinstance(c, dict):
            strike = float(c.get("strike", 0.0) or 0.0)
            opt_type = str(c.get("option_type", "") or "").upper()
            oi = int(c.get("oi", 0) or c.get("open_interest", 0) or 0)
            iv = float(c.get("iv", 0.0) or 0.0)
            gamma_val = float(c.get("gamma", 0.0) or 0.0)
            exp_str = str(c.get("expiry", "") or "")
        else:
            strike = float(getattr(c, "strike", 0.0) or 0.0)
            opt_type = str(getattr(c, "option_type", "") or "").upper()
            oi = int(getattr(c, "oi", 0) or getattr(c, "open_interest", 0) or 0)
            iv = float(getattr(c, "iv", 0.0) or 0.0)
            gamma_val = float(getattr(c, "gamma", 0.0) or 0.0)
            exp_str = str(getattr(c, "expiry", "") or "")

        if strike <= 0 or oi <= 0 or opt_type not in ("CE", "PE"):
            continue

        # Compute expiry time-to-maturity in IST (settlement close from market.rule_schedule) and Black-Scholes d1
        t_years = 4.0 / 365.25  # default near-term ~4 days
        if exp_str:
            from config.constants import IST
            from market.rule_schedule import derivative_close

            now_ist = now.astimezone(IST)
            for fmt in ("%Y-%m-%d", "%d%b%y", "%d%b%Y", "%d-%b-%Y"):
                try:
                    exp_naive = datetime.strptime(exp_str.strip().upper(), fmt)
                    _exp_clean_und = (
                        str(underlying or "")
                        .upper()
                        .replace("NSE:", "")
                        .replace("BSE:", "")
                        .split(":")[0]
                        .strip()
                    )
                    _exp_is_idx = _exp_clean_und in (
                        "NIFTY",
                        "BANKNIFTY",
                        "FINNIFTY",
                        "MIDCPNIFTY",
                        "SENSEX",
                        "BANKEX",
                    )
                    exp_close = derivative_close(exp_naive.date(), expiring_index=_exp_is_idx)
                    exp_dt = exp_naive.replace(
                        hour=exp_close.hour, minute=exp_close.minute, tzinfo=IST
                    )
                    t_days = max(0.05, (exp_dt - now_ist).total_seconds() / 86400.0)
                    t_years = t_days / 365.25
                    break
                except Exception as e:
                    logger.debug(f"[market.options] Exp parsing suppressed: {e}")

        from config.constants import RISK_FREE_RATE
        from market.option_pricing_kernel import black_scholes_greeks_raw

        sigma = max(0.08, min(2.5, iv / 100.0)) if iv > 0 else 0.0
        r = RISK_FREE_RATE  # Canonical RBI risk-free rate SSOT

        kernel_g = None
        if spot > 0 and strike > 0 and sigma > 0:
            try:
                kernel_g = black_scholes_greeks_raw(
                    spot,
                    strike,
                    t_years,
                    sigma,
                    rate=r,
                    option_type=opt_type,
                    min_t=1e-6,
                    min_sigma=0.05,
                )
                if gamma_val <= 0:
                    gamma_val = kernel_g["gamma"]
            except (ValueError, ZeroDivisionError, OverflowError):
                kernel_g = None
                if gamma_val <= 0:
                    gamma_val = 0.0

        if gamma_val <= 0:
            continue

        # Notional Rupee Gamma Exposure
        notional_gamma = gamma_val * (spot**2) * 0.01 * oi * resolved_lot

        # Analytical Black-Scholes Dealer Delta Exposure (DEX in Crores)
        # Dealer is net short customer options: CE dealer_delta = -delta (<0), PE dealer_delta = -delta (>0 since put delta < 0)
        try:
            if kernel_g is not None:
                dealer_delta = -kernel_g["delta"]
                dex_cr = (dealer_delta * spot * oi * resolved_lot) / 1e7
            else:
                dex_cr = 0.0
        except Exception as e_dex:
            logger.debug(f"[market.options] DEX calculation error for strike {strike}: {e_dex}")
            dex_cr = 0.0

        if opt_type == "CE":
            total_call_gex += notional_gamma
            strike_gex[strike] += notional_gamma
            strike_call_gex[strike] += notional_gamma
            total_call_dex += dex_cr
            strike_dex[strike] += dex_cr
        else:
            total_put_gex += notional_gamma
            strike_gex[strike] -= notional_gamma
            strike_put_gex[strike] += notional_gamma
            total_put_dex += dex_cr
            strike_dex[strike] += dex_cr

        analyzed_count += 1

    net_gex = total_call_gex - total_put_gex

    # Call Wall (Maximum positive Call GEX — strong dealer selling resistance)
    call_wall = max(strike_call_gex.items(), key=lambda x: x[1])[0] if strike_call_gex else spot
    # Put Wall (Maximum Put GEX — strong dealer buying support)
    put_wall = max(strike_put_gex.items(), key=lambda x: x[1])[0] if strike_put_gex else spot

    # Compute Gamma Flip Strike
    sorted_strikes = sorted(strike_gex.keys())
    cum_gex = 0.0
    flip_strike = spot
    for s in sorted_strikes:
        cum_gex += strike_gex[s]
        if cum_gex >= 0:
            flip_strike = s
            break

    is_acceleration = net_gex < 0 or (net_gex >= 0 and spot < flip_strike)
    regime = "NEGATIVE_GAMMA_ACCELERATION" if is_acceleration else "POSITIVE_GAMMA_PIN"

    net_dex = total_call_dex + total_put_dex
    dex_regime = (
        "DEALER_NET_LONG_DELTA"
        if net_dex > 25.0
        else ("DEALER_NET_SHORT_DELTA" if net_dex < -25.0 else "DEALER_DELTA_NEUTRAL")
    )

    # Compute DEX Neutral Strike (where cumulative dealer delta crosses zero)
    sorted_dex_strikes = sorted(strike_dex.keys())
    cum_dex = 0.0
    dex_neutral_strike = spot
    for s in sorted_dex_strikes:
        cum_dex += strike_dex[s]
        if cum_dex >= 0:
            dex_neutral_strike = s
            break

    return {
        "net_gex": round(net_gex, 2),
        "call_gex": round(total_call_gex, 2),
        "put_gex": round(total_put_gex, 2),
        "call_wall": round(call_wall, 2),
        "put_wall": round(put_wall, 2),
        "gamma_regime": regime,
        "gex_flip_strike": round(flip_strike, 2),
        "is_acceleration_zone": bool(is_acceleration),
        "net_dex": round(net_dex, 2),
        "call_dex": round(total_call_dex, 2),
        "put_dex": round(total_put_dex, 2),
        "dex_regime": dex_regime,
        "dex_neutral_strike": round(dex_neutral_strike, 2),
        "contracts_analyzed": analyzed_count,
    }


def compute_options_iv_skew(
    chain: list[Any],
    spot: float,
    underlying: Optional[str] = None,
) -> dict[str, Any]:
    """
    Computes real-time Options IV Skew across Call vs Put surface:
      1. ATM Strike & ATM Call/Put IV Spread (Call IV - Put IV).
      2. OTM Wing Skew (+/- 2 strikes from ATM).
      3. Skew Regime:
         - 'INSTITUTIONAL_CALL_SQUEEZE': Call IV > Put IV + 1.8% (Institutions bidding upside calls).
         - 'DOWNSIDE_CRASH_PANIC': Put IV > Call IV + 3.5% (Heavy downside crash protection).
         - 'BALANCED_SYMMETRIC': Normal distribution.
      4. Spread Pricing Edge: Indicates whether Call or Put debit/credit spreads are quantitatively underpriced.
    """
    if not chain or spot <= 0:
        return {
            "status": "UNAVAILABLE",
            "atm_strike": 0.0,
            "atm_call_iv": 0.0,
            "atm_put_iv": 0.0,
            "atm_skew": 0.0,
            "regime": "BALANCED_SYMMETRIC",
            "spread_pricing_edge": "Normal symmetric pricing",
        }

    clean_und = (
        (underlying or "")
        .replace("NSE:", "")
        .replace("NFO:", "")
        .replace("BSE:", "")
        .strip()
        .upper()
    )

    try:
        from market.symbol_master import get_strike_step

        step = float(get_strike_step(clean_und, spot=spot))
        if step <= 0:
            step = 50.0
    except Exception:
        if clean_und in ("BANKNIFTY", "SENSEX", "BANKEX"):
            step = 100.0
        elif clean_und in ("NIFTY", "FINNIFTY"):
            step = 50.0
        elif clean_und == "MIDCPNIFTY":
            step = 25.0
        else:
            step = 50.0 if spot >= 2500 else (20.0 if spot >= 1000 else 10.0)

    atm_strike = round(spot / step) * step

    calls = {
        float(_field(c, "strike", 0.0) or 0.0): c
        for c in chain
        if _field(c, "option_type", "") == "CE"
    }
    puts = {
        float(_field(c, "strike", 0.0) or 0.0): c
        for c in chain
        if _field(c, "option_type", "") == "PE"
    }

    atm_c = calls.get(atm_strike)
    atm_p = puts.get(atm_strike)

    atm_c_iv = float(_field(atm_c, "iv", 0.0) or 0.0)
    atm_p_iv = float(_field(atm_p, "iv", 0.0) or 0.0)

    # Resolve DTE for implied volatility solver fallback
    dte_val = 7
    exp_str = _field(atm_c or atm_p, "expiry", None)
    if exp_str:
        try:
            from datetime import date, datetime
            from config.constants import IST

            exp_d = date.fromisoformat(str(exp_str)[:10])
            dte_val = max(1, (exp_d - datetime.now(IST).date()).days)
        except Exception:
            dte_val = 7

    from engine.options_backtest import bs_iv

    if atm_c_iv <= 0:
        nearby_c = [
            c for c in chain if _field(c, "option_type", "") == "CE" and _field(c, "iv", 0.0)
        ]
        if nearby_c:
            nearby_c.sort(key=lambda c: abs(float(_field(c, "strike", 0.0) or 0.0) - spot))
            atm_c_iv = float(_field(nearby_c[0], "iv", 0.0) or 0.0)
        elif atm_c and float(_field(atm_c, "last_price", 0.0) or 0.0) > 0:
            c_px = float(_field(atm_c, "last_price", 0.0))
            solved_c = bs_iv(c_px, spot, atm_strike, dte_val, "CE")
            if solved_c:
                atm_c_iv = round(solved_c * 100.0, 2)

    if atm_p_iv <= 0:
        nearby_p = [
            c for c in chain if _field(c, "option_type", "") == "PE" and _field(c, "iv", 0.0)
        ]
        if nearby_p:
            nearby_p.sort(key=lambda c: abs(float(_field(c, "strike", 0.0) or 0.0) - spot))
            atm_p_iv = float(_field(nearby_p[0], "iv", 0.0) or 0.0)
        elif atm_p and float(_field(atm_p, "last_price", 0.0) or 0.0) > 0:
            p_px = float(_field(atm_p, "last_price", 0.0))
            solved_p = bs_iv(p_px, spot, atm_strike, dte_val, "PE")
            if solved_p:
                atm_p_iv = round(solved_p * 100.0, 2)

    if atm_c_iv <= 0 or atm_p_iv <= 0:
        return {
            "status": "UNAVAILABLE",
            "atm_strike": atm_strike,
            "atm_call_iv": atm_c_iv,
            "atm_put_iv": atm_p_iv,
            "atm_skew": None,
            "otm_call_iv": 0.0,
            "otm_put_iv": 0.0,
            "wing_skew": None,
            "skew_25d": None,
            "regime": "UNAVAILABLE",
            "spread_pricing_edge": "IV surface data unavailable for underlying",
            "is_call_skew_elevated": False,
            "is_put_skew_elevated": False,
        }

    atm_skew = round(atm_c_iv - atm_p_iv, 2)

    otm_c_strike = atm_strike + (step * 2)
    otm_p_strike = max(step, atm_strike - (step * 2))
    otm_c = calls.get(otm_c_strike)
    otm_p = puts.get(otm_p_strike)
    otm_c_iv = float(_field(otm_c, "iv", 0.0) or 0.0)
    otm_p_iv = float(_field(otm_p, "iv", 0.0) or 0.0)

    if otm_c_iv <= 0 and otm_c and float(_field(otm_c, "last_price", 0.0) or 0.0) > 0:
        otm_c_px = float(_field(otm_c, "last_price", 0.0))
        solved_otm_c = bs_iv(otm_c_px, spot, otm_c_strike, dte_val, "CE")
        if solved_otm_c:
            otm_c_iv = round(solved_otm_c * 100.0, 2)

    if otm_p_iv <= 0 and otm_p and float(_field(otm_p, "last_price", 0.0) or 0.0) > 0:
        otm_p_px = float(_field(otm_p, "last_price", 0.0))
        solved_otm_p = bs_iv(otm_p_px, spot, otm_p_strike, dte_val, "PE")
        if solved_otm_p:
            otm_p_iv = round(solved_otm_p * 100.0, 2)

    wing_skew = round(otm_c_iv - otm_p_iv, 2) if (otm_c_iv > 0 and otm_p_iv > 0) else 0.0

    from engine.iv_surface import calculate_25delta_skew

    avg_atm_iv = (
        (atm_c_iv + atm_p_iv) / 2.0
        if (atm_c_iv > 0 and atm_p_iv > 0)
        else (atm_c_iv or atm_p_iv or 0.0)
    )
    skew_25d = calculate_25delta_skew(
        iv_25d_put=otm_p_iv,
        iv_25d_call=otm_c_iv,
        atm_iv=avg_atm_iv,
    )

    if atm_skew >= 1.8:
        regime = "INSTITUTIONAL_CALL_SQUEEZE"
        edge = "Bull Call Spreads underpriced: expensive OTM call leg funds cheap ATM call."
    elif atm_skew <= -3.5:
        regime = "DOWNSIDE_CRASH_PANIC"
        edge = (
            "Bear Put Spreads / 1x2 Ratio Spreads underpriced: expensive OTM put leg funds trade."
        )
    else:
        regime = "BALANCED_SYMMETRIC"
        edge = "Symmetric balanced pricing across options surface."

    return {
        "status": "ACTIVE",
        "atm_strike": atm_strike,
        "atm_call_iv": atm_c_iv,
        "atm_put_iv": atm_p_iv,
        "atm_skew": atm_skew,
        "otm_call_iv": otm_c_iv,
        "otm_put_iv": otm_p_iv,
        "wing_skew": wing_skew,
        "skew_25d": skew_25d,
        "regime": regime,
        "spread_pricing_edge": edge,
        "is_call_skew_elevated": atm_skew >= 1.8,
        "is_put_skew_elevated": atm_skew <= -3.5,
    }


def get_iv_surface_snapshot(underlying: str, spot: float = 0.0) -> Any:
    """
    Computes an institutional constant-tenor 30-day IV surface snapshot for an underlying:
    - Interpolates 30-day constant variance across near (T1) and next (T2) expiries
    - Calculates 25-delta Risk Reversal Skew (Put IV - Call IV) / ATM IV
    - Fails closed to status='UNAVAILABLE' if live options data is unreachable (Safety Contract #26)
    """
    from datetime import date, datetime
    from engine.iv_surface import build_iv_surface_snapshot

    from config.constants import IST_ZONE as _ist

    clean_u = underlying.replace("NSE:", "").replace("BSE:", "").replace("NFO:", "").strip().upper()
    expiries = get_expiries(clean_u)
    if not expiries:
        return build_iv_surface_snapshot(symbol=clean_u, near_atm_iv=None, near_dte=None)

    today = datetime.now(_ist).date()
    valid_exp = []
    for exp_str in expiries:
        try:
            d = date.fromisoformat(exp_str)
            dte = (d - today).days
            if dte >= 0:
                valid_exp.append((exp_str, dte))
        except Exception:
            continue

    if not valid_exp:
        return build_iv_surface_snapshot(symbol=clean_u, near_atm_iv=None, near_dte=None)

    near_exp, near_dte = valid_exp[0]
    next_exp, next_dte = valid_exp[1] if len(valid_exp) > 1 else (None, None)

    near_chain = get_options_chain(clean_u, expiry=near_exp)
    if not near_chain:
        return build_iv_surface_snapshot(symbol=clean_u, near_atm_iv=None, near_dte=None)

    ref_spot = spot
    if ref_spot <= 0:
        try:
            from market.quotes import get_ltp

            ref_spot = float(get_ltp(clean_u) or 0.0)
        except Exception:
            ref_spot = 0.0

    near_skew_info = compute_options_iv_skew(near_chain, ref_spot, underlying=clean_u)
    near_atm_iv = near_skew_info.get("atm_call_iv") or near_skew_info.get("atm_put_iv") or 0.0

    next_atm_iv = None
    if next_exp:
        next_chain = get_options_chain(clean_u, expiry=next_exp)
        if next_chain:
            next_skew_info = compute_options_iv_skew(next_chain, ref_spot, underlying=clean_u)
            next_atm_iv = (
                next_skew_info.get("atm_call_iv") or next_skew_info.get("atm_put_iv") or None
            )

    from engine.iv_surface import (
        build_iv_surface_snapshot,
        compute_symbol_realized_vol_20d,
        load_historical_30d_ivs,
        record_iv_observation,
    )

    hist_30d = load_historical_30d_ivs(clean_u)
    snap = build_iv_surface_snapshot(
        symbol=clean_u,
        near_atm_iv=near_atm_iv if near_atm_iv > 0 else None,
        near_dte=near_dte,
        next_atm_iv=next_atm_iv if (next_atm_iv and next_atm_iv > 0) else None,
        next_dte=next_dte,
        iv_25d_put=(
            near_skew_info.get("otm_put_iv") if near_skew_info.get("otm_put_iv", 0) > 0 else None
        ),
        iv_25d_call=(
            near_skew_info.get("otm_call_iv") if near_skew_info.get("otm_call_iv", 0) > 0 else None
        ),
        historical_30d_ivs=hist_30d,
        near_expiry=near_exp,
        next_expiry=next_exp,
        realized_vol_20d=compute_symbol_realized_vol_20d(clean_u),
    )
    if snap.status == "AVAILABLE":
        record_iv_observation(snap)
    return snap
