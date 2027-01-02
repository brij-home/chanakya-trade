"""
market/oc_manager.py
────────────────────
Centralized Options Chain Manager (Single Authority Refresher).

Decouples scanner loops and multi-agent detectors from direct broker REST calls.
Maintains scheduled background refresh for subscribed index & equity option chains,
populating the unified in-memory cache in market/options.py.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from config.constants import (
    BSE_INDEX_OPTION_ROOTS,
    FNO_INDEX_ROOTS,
    INDEX_GG4_DESK_ROOTS,
    INDEX_SCREENER_DESK_ROOTS,
)

logger = logging.getLogger("chanakya.market.oc_manager")

_DEFAULT_INDEX_SUBSCRIPTIONS = FNO_INDEX_ROOTS

_PRIMARY_WEEKLY_INDICES = frozenset(INDEX_GG4_DESK_ROOTS)

_OCM_EXCHANGE_PREFIXES: tuple[str, ...] = ("MCX:", "CDS:", "NFO:", "BFO:", "BSE:", "NSE:")


def _clean_ocm_symbol(symbol: str) -> str:
    """Normalize an underlying symbol by stripping exchange prefixes and '-INDEX'."""
    sym_u = str(symbol or "").upper().strip()
    for pfx in _OCM_EXCHANGE_PREFIXES:
        if sym_u.startswith(pfx):
            sym_u = sym_u[len(pfx) :]
            break
    if sym_u.endswith("-INDEX"):
        sym_u = sym_u[:-6]
    return sym_u.strip()


class OptionsChainManager:
    """
    Singleton authority managing scheduled background options chain refreshes.
    Prevents thundering herds from concurrent scanners and detectors.
    """

    def __init__(
        self,
        refresh_interval_live: float = 45.0,
        refresh_interval_closed: float = 180.0,
        equity_refresh_interval_live: float = 180.0,
        max_dynamic_equities: int = 25,
        dynamic_equity_ttl: float = 900.0,
    ) -> None:
        self._refresh_interval_live = refresh_interval_live
        self._refresh_interval_closed = refresh_interval_closed
        self._equity_refresh_interval_live = max(
            refresh_interval_live, equity_refresh_interval_live
        )
        self._max_dynamic_equities = max(1, int(max_dynamic_equities))
        self._dynamic_equity_ttl = max(60.0, float(dynamic_equity_ttl))
        self._subscribed: set[str] = set(_DEFAULT_INDEX_SUBSCRIPTIONS)
        self._dynamic_equity_ts: dict[str, float] = {}
        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_refresh_ts: dict[str, float] = {}
        self._last_spot_at_refresh: dict[str, float] = {}
        self._ws_warmed_strikes: dict[str, tuple[float, ...]] = {}
        self._chain_metrics: dict[str, dict[str, Any]] = {}

    def subscribe(self, underlying: str, *, allow_out_of_scope: bool = False) -> None:
        """Subscribe an underlying symbol (index, commodity, or F&O stock) for background chain refreshes."""
        clean = _clean_ocm_symbol(underlying)
        if not clean:
            return
        if clean not in _DEFAULT_INDEX_SUBSCRIPTIONS and not allow_out_of_scope:
            try:
                from config.discovery_policy import get_discovery_policy
                from config.market_universes import MCX_COMMODITY_SYMBOLS
                from market.instruments import is_derivative_eligible, resolve_corporate_alias

                policy = get_discovery_policy()
                is_comm = clean in MCX_COMMODITY_SYMBOLS or underlying.upper().startswith("MCX:")
                if is_comm:
                    if not policy.allows("COMMODITY"):
                        return
                else:
                    canonical = resolve_corporate_alias(clean)
                    if not policy.allows("FNO_STOCK") or not is_derivative_eligible(canonical):
                        return
            except Exception as exc_gate:
                logger.debug(f"[OCM] Scope gate fallback for {clean}: {exc_gate}")
        now = time.time()
        with self._lock:
            self._subscribed.add(clean)
            if clean not in _DEFAULT_INDEX_SUBSCRIPTIONS:
                self._dynamic_equity_ts[clean] = now
                if len(self._dynamic_equity_ts) > self._max_dynamic_equities:
                    oldest_sym = min(self._dynamic_equity_ts, key=self._dynamic_equity_ts.get)
                    self._dynamic_equity_ts.pop(oldest_sym, None)
                    self._subscribed.discard(oldest_sym)
        logger.debug(f"[OCM] Subscribed {clean} to options chain refresh manager")

    def unsubscribe(self, underlying: str) -> None:
        """Unsubscribe an underlying symbol (indices are permanently protected)."""
        clean = _clean_ocm_symbol(underlying)
        if clean in _DEFAULT_INDEX_SUBSCRIPTIONS:
            return
        with self._lock:
            self._subscribed.discard(clean)
        logger.debug(f"[OCM] Unsubscribed {clean} from options chain refresh manager")

    @staticmethod
    def _get_cached_ws_spot(clean_sym: str) -> float:
        """Read latest underlying LTP directly from streaming/RAM quote caches (0 REST calls)."""
        try:
            from market.quotes import get_quote

            exch = "BSE" if clean_sym in BSE_INDEX_OPTION_ROOTS else "NSE"
            cands = [
                f"{exch}:{clean_sym}",
                f"{exch}:{clean_sym}-INDEX",
                f"{exch}:{clean_sym}-EQ",
                clean_sym,
            ]
            q_map = get_quote(cands, ws_only=True, auto_subscribe=False) or {}
            for sk in cands:
                q_obj = q_map.get(sk)
                if q_obj is not None:
                    lp = float(getattr(q_obj, "last_price", 0.0) or 0.0)
                    if lp > 0:
                        return lp
        except Exception as exc_spot:
            logger.debug(f"[OCM] WS spot read skipped for {clean_sym}: {exc_spot}")
        return 0.0

    def _warm_ws_atm_strikes(
        self,
        clean_sym: str,
        chain: list[Any],
        spot: float,
        wing_count: int = 5,
    ) -> int:
        """Subscribe ATM +/- wing_count CE/PE strikes for active indices to L1 WS for <100ms overlays."""
        if clean_sym not in _DEFAULT_INDEX_SUBSCRIPTIONS or spot <= 0 or not chain:
            return 0
        try:
            from market.websocket import ws_manager

            if not getattr(ws_manager, "connected", False):
                return 0
            strikes = sorted(
                {float(getattr(c, "strike", 0.0) or 0.0) for c in chain if getattr(c, "strike", 0)}
            )
            if not strikes:
                return 0
            atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
            lo = max(0, atm_idx - wing_count)
            hi = min(len(strikes), atm_idx + wing_count + 1)
            band = set(strikes[lo:hi])
            contract_syms = tuple(
                sorted(
                    {
                        str(getattr(c, "symbol", "")).strip()
                        for c in chain
                        if getattr(c, "strike", None) is not None
                        and float(getattr(c, "strike", 0.0) or 0.0) in band
                        and getattr(c, "symbol", None)
                    }
                )
            )
            if not contract_syms:
                return 0
            with self._lock:
                if self._ws_warmed_strikes.get(clean_sym) == contract_syms:
                    return 0
                self._ws_warmed_strikes[clean_sym] = contract_syms
            ws_manager.subscribe(list(contract_syms))
            return len(contract_syms)
        except Exception as exc_ws:
            logger.debug(f"[OCM] ATM strike WS warmup skipped for {clean_sym}: {exc_ws}")
            return 0

    def _compute_and_store_chain_metrics(
        self,
        clean_sym: str,
        chain: list[Any],
        *,
        spot: float = 0.0,
    ) -> dict[str, Any]:
        """Compute O(1)-readable max_pain, pcr_oi, OI walls, and ATM IV whenever chain updates."""
        if not chain:
            return {}
        try:
            lookup: dict[float, dict[str, int]] = {}
            total_ce_oi = 0
            total_pe_oi = 0
            best_call_wall = (0, 0.0)
            best_put_wall = (0, 0.0)
            for c in chain:
                is_d = isinstance(c, dict)
                stk = float((c.get("strike") if is_d else getattr(c, "strike", 0.0)) or 0.0)
                oi_v = int((c.get("oi") if is_d else getattr(c, "oi", 0)) or 0)
                ot = str(
                    (c.get("option_type") if is_d else getattr(c, "option_type", "")) or ""
                ).upper()
                if ot == "CE":
                    total_ce_oi += oi_v
                    if stk > 0 and oi_v > best_call_wall[0]:
                        best_call_wall = (oi_v, stk)
                elif ot == "PE":
                    total_pe_oi += oi_v
                    if stk > 0 and oi_v > best_put_wall[0]:
                        best_put_wall = (oi_v, stk)
                if stk > 0 and ot in ("CE", "PE"):
                    bucket = lookup.setdefault(stk, {"CE": 0, "PE": 0})
                    bucket[ot] += oi_v

            max_pain: Optional[float] = None
            strikes = sorted(lookup.keys())
            if strikes:
                best_pain: Optional[tuple[float, float]] = None
                for ts_k in strikes:
                    tot = 0.0
                    for s_k, ois in lookup.items():
                        if ts_k < s_k and ois["CE"] > 0:
                            tot += (s_k - ts_k) * ois["CE"]
                        if ts_k > s_k and ois["PE"] > 0:
                            tot += (ts_k - s_k) * ois["PE"]
                    if best_pain is None or tot < best_pain[0]:
                        best_pain = (tot, ts_k)
                if best_pain is not None:
                    max_pain = best_pain[1]

            pcr_oi: Optional[float] = None
            if total_ce_oi > 0:
                pcr_oi = round(total_pe_oi / total_ce_oi, 3)
            # When total_ce_oi == 0, leave pcr_oi as None (never emit synthetic 999.0 sentinel).

            atm_iv: Optional[float] = None
            if spot > 0:
                try:
                    from alpha.vrp import extract_atm_iv

                    atm_iv = extract_atm_iv(chain, spot)
                except Exception:
                    atm_iv = None

            metrics = {
                "symbol": clean_sym,
                "max_pain": max_pain,
                "pcr_oi": pcr_oi,
                "call_wall": best_call_wall[1] if best_call_wall[0] > 0 else None,
                "put_wall": best_put_wall[1] if best_put_wall[0] > 0 else None,
                "total_ce_oi": total_ce_oi,
                "total_pe_oi": total_pe_oi,
                "atm_iv": atm_iv,
                "computed_at": time.time(),
            }
            with self._lock:
                self._chain_metrics[clean_sym] = metrics
            return metrics
        except Exception as exc_m:
            logger.debug(f"[OCM] Chain metrics precompute skipped for {clean_sym}: {exc_m}")
            return {}

    def get_cached_metrics(
        self, underlying: str, *, max_age_sec: float = 600.0
    ) -> Optional[dict[str, Any]]:
        """Return pre-computed chain metrics (max_pain, pcr_oi, walls, atm_iv) in O(1)."""
        from market.instruments import resolve_corporate_alias

        clean = resolve_corporate_alias(_clean_ocm_symbol(underlying))
        with self._lock:
            entry = self._chain_metrics.get(clean)
            if entry and (time.time() - float(entry.get("computed_at") or 0.0)) < max_age_sec:
                return dict(entry)
        return None

    def warm_from_warehouse(
        self,
        symbols: Optional[list[str]] = None,
        *,
        max_age_sec: float = 600.0,
    ) -> int:
        """Seed _CHAIN_CACHE on boot from latest today TickWarehouse Parquet snapshot (0 REST calls)."""
        warmed = 0
        try:
            from datetime import datetime
            from config.constants import IST
            from brokers.base import OptionsContract
            from engine.tick_warehouse import get_tick_warehouse
            from market.instruments import get_fno_lot_size
            from market.options import (
                _CHAIN_CACHE,
                _CHAIN_CACHE_LOCK,
                _overlay_live_quotes_on_chain,
            )

            now_dt = datetime.now(IST)
            today_yyyymmdd = now_dt.strftime("%Y%m%d")
            now_epoch = time.time()
            wh = get_tick_warehouse()
            targets = list(symbols) if symbols else list(_PRIMARY_WEEKLY_INDICES)

            for raw_sym in targets:
                clean = _clean_ocm_symbol(raw_sym)
                if not clean:
                    continue
                cache_key = f"{clean}:nearest"
                with _CHAIN_CACHE_LOCK:
                    existing = _CHAIN_CACHE.get(cache_key)
                    if existing and existing[1] and (now_epoch - existing[0]) < max_age_sec:
                        continue
                df_snap = wh.query_option_chain_snapshots(clean, date_str=today_yyyymmdd)
                if df_snap is None or df_snap.empty:
                    continue
                latest_ms = int(df_snap["timestamp"].max())
                snap_sec = latest_ms / 1000.0
                if (now_epoch - snap_sec) > max_age_sec:
                    continue
                sub = df_snap[df_snap["timestamp"] == latest_ms]
                _snap_exp = None
                if "expiry" in sub.columns:
                    _exps = [
                        str(x).strip() for x in sub["expiry"].dropna().tolist() if str(x).strip()
                    ]
                    if _exps:
                        _snap_exp = min(_exps)
                lot_sz = get_fno_lot_size(clean, expiry_date=_snap_exp)
                contracts: list[OptionsContract] = []
                snap_spot = 0.0
                for row in sub.to_dict("records"):
                    if snap_spot <= 0 and float(row.get("spot") or 0.0) > 0:
                        snap_spot = float(row["spot"])
                    contracts.append(
                        OptionsContract(
                            symbol=str(row.get("symbol") or ""),
                            underlying=clean,
                            expiry=str(row.get("expiry") or ""),
                            strike=float(row.get("strike") or 0.0),
                            option_type=str(row.get("option_type") or "").upper(),
                            last_price=float(row.get("ltp") or 0.0),
                            oi=int(row.get("oi") or 0),
                            oi_change=int(row.get("oi_change") or 0),
                            volume=int(row.get("volume") or 0),
                            iv=float(row["iv"]) if row.get("iv") is not None else None,
                            delta=float(row["delta"]) if row.get("delta") is not None else None,
                            gamma=float(row["gamma"]) if row.get("gamma") is not None else None,
                            theta=float(row["theta"]) if row.get("theta") is not None else None,
                            vega=float(row["vega"]) if row.get("vega") is not None else None,
                            bid=float(row["bid"]) if row.get("bid") is not None else None,
                            ask=float(row["ask"]) if row.get("ask") is not None else None,
                            lot_size=lot_sz,
                        )
                    )
                if not contracts:
                    continue
                _overlay_live_quotes_on_chain(contracts, refresh_greeks=True)
                with _CHAIN_CACHE_LOCK:
                    _CHAIN_CACHE[cache_key] = (snap_sec, contracts)
                self._last_refresh_ts[clean] = snap_sec
                if snap_spot > 0:
                    self._last_spot_at_refresh[clean] = snap_spot
                self._compute_and_store_chain_metrics(clean, contracts, spot=snap_spot)
                warmed += 1
        except Exception as exc_w:
            logger.debug(f"[OCM] Warehouse warmup skipped: {exc_w}")
        return warmed

    @property
    def subscribed_symbols(self) -> set[str]:
        with self._lock:
            return set(self._subscribed)

    def start(self) -> None:
        """Start the background refresh daemon thread."""
        with self._lock:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(
                target=self._refresh_worker, daemon=True, name="OptionsChainManager-Worker"
            )
            self._thread.start()
            logger.info("[OCM] Options Chain Manager background worker started")

    def stop(self) -> None:
        """Stop the background refresh worker."""
        with self._lock:
            self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            logger.info("[OCM] Options Chain Manager background worker stopped")

    def get_cached_chain(
        self,
        underlying: str,
        expiry: Optional[str] = None,
        max_age_sec: Optional[float] = None,
    ) -> list[Any]:
        """Read directly from memory cache with live quote overlay. Never triggers synchronous broker REST calls."""
        from market.options import (
            _CHAIN_CACHE,
            _CHAIN_CACHE_ADAPTER,
            _CHAIN_CACHE_LOCK,
            _clone_options_chain,
            _overlay_live_quotes_on_chain,
        )
        from config.constants import FNO_INDEX_ROOTS
        from market.calendar import is_market_open
        from market.instruments import COMMODITY_SYMBOLS, resolve_corporate_alias

        clean_sym = resolve_corporate_alias(_clean_ocm_symbol(underlying))
        cache_key = f"{clean_sym}:{expiry or 'nearest'}"
        if max_age_sec is not None:
            eff_max_age = float(max_age_sec)
        else:
            is_comm = clean_sym in COMMODITY_SYMBOLS or str(underlying).upper().startswith("MCX:")
            exch = "MCX" if is_comm else ("BSE" if clean_sym in ("SENSEX", "BANKEX") else "NFO")
            try:
                mkt_open = bool(is_market_open(exch))
            except Exception:
                mkt_open = True
            if not mkt_open:
                eff_max_age = 600.0
            elif clean_sym in FNO_INDEX_ROOTS:
                eff_max_age = 120.0
            else:
                eff_max_age = 240.0

        now = time.time()
        snap_chain: Optional[list[Any]] = None
        with _CHAIN_CACHE_LOCK:
            prior = _CHAIN_CACHE.get(cache_key) or _CHAIN_CACHE.get(f"{clean_sym}:nearest")
            if prior and prior[1]:
                cached_at, cached_chain = prior
                if (now - cached_at) < eff_max_age:
                    _CHAIN_CACHE_ADAPTER.record_hit()
                    snap_chain = _clone_options_chain(cached_chain)
        if snap_chain is not None:
            _overlay_live_quotes_on_chain(snap_chain)
            return snap_chain
        return []

    def refresh_symbol(
        self,
        symbol: str,
        *,
        bypass_cache: bool = False,
        strikecount: int = 20,
    ) -> bool:
        """Refresh options chain for a single symbol and populate unified cache."""
        try:
            from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker
            from brokers.session import get_all_brokers, get_data_broker_key

            if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
                all_brks = get_all_brokers()
                pri_key = get_data_broker_key() or "fyers"
                has_secondary = any(
                    k != pri_key and not getattr(b, "_is_mock", False) for k, b in all_brks.items()
                )
                if not has_secondary:
                    return False

            from market.options import get_options_chain

            try:
                chain = get_options_chain(
                    symbol, bypass_cache=bypass_cache, strikecount=strikecount
                )
            except TypeError:
                chain = get_options_chain(symbol, bypass_cache=bypass_cache)
            self._last_refresh_ts[symbol] = time.time()
            if chain:
                clean = _clean_ocm_symbol(symbol)
                self._record_chain_iv_observation(symbol, chain)
                spot_now = self._get_cached_ws_spot(clean)
                if spot_now <= 0:
                    try:
                        from market.quotes import get_ltp

                        exch = "BSE" if clean in BSE_INDEX_OPTION_ROOTS else "NSE"
                        spot_now = float(get_ltp(f"{exch}:{clean}") or get_ltp(clean) or 0.0)
                    except Exception as exc_spot:
                        logger.debug(
                            f"[OCM] Spot snapshot capture skipped for {symbol}: {exc_spot}"
                        )
                if spot_now > 0:
                    self._last_spot_at_refresh[clean] = spot_now
                self._warm_ws_atm_strikes(clean, chain, spot_now)
                self._compute_and_store_chain_metrics(clean, chain, spot=spot_now)
            return bool(chain)
        except Exception as exc:
            logger.debug(f"[OCM] Options chain refresh error for {symbol}: {exc}")
            return False

    def _record_chain_iv_observation(self, symbol: str, chain: list[Any]) -> None:
        """Persist real daily constant-tenor 30D IV observation from refreshed chain."""
        try:
            from engine.iv_surface import (
                build_iv_surface_snapshot,
                compute_symbol_realized_vol_20d,
                extract_surface_inputs_from_chain,
                load_historical_30d_ivs,
                record_iv_observation,
            )
            from market.calendar import is_market_open
            from market.quotes import get_ltp

            clean = _clean_ocm_symbol(symbol)
            exch = "BSE" if clean in BSE_INDEX_OPTION_ROOTS else "NSE"
            deriv_seg = "BFO" if exch == "BSE" else "NFO"
            if not is_market_open(deriv_seg):
                logger.debug(
                    "[OCM] Skipping post-close/off-market IV surface persistence for %s (%s closed).",
                    clean,
                    deriv_seg,
                )
                return
            spot = float(get_ltp(f"{exch}:{clean}") or 0.0)
            if spot <= 0:
                return
            inputs = extract_surface_inputs_from_chain(chain, spot, underlying=clean)
            if not inputs or not inputs.get("near_atm_iv"):
                return
            # For priority benchmark indices, cache the next-expiry chain for 15 min
            # so every refresh keeps true 2-tenor constant-30D/7D variance interpolation
            # and term-structure slope without exhausting Fyers Data rate limits.
            if inputs.get("next_atm_iv") is None and clean in _DEFAULT_INDEX_SUBSCRIPTIONS:
                _next_cache = getattr(self, "_last_next_exp_chain", None)
                if _next_cache is None:
                    _next_cache = {}
                    self._last_next_exp_chain = _next_cache
                _now_ep = time.time()
                _cached_pair = _next_cache.get(clean)
                _cached_next_chain = (
                    _cached_pair[1]
                    if (_cached_pair and (_now_ep - float(_cached_pair[0])) < 900.0)
                    else None
                )
                if _cached_next_chain is None:
                    _next_cache[clean] = (_now_ep, [])
                    try:
                        from market.options import get_expiries, get_options_chain

                        _exps = get_expiries(clean) or []
                        _near_exp = str(inputs.get("near_expiry") or "")
                        _next_exp = next(
                            (str(e)[:10] for e in _exps if str(e)[:10] > _near_exp),
                            None,
                        )
                        if _next_exp:
                            _fetched_next = get_options_chain(
                                symbol, expiry=_next_exp, strikecount=12
                            )
                            if _fetched_next:
                                _cached_next_chain = list(_fetched_next)
                                _next_cache[clean] = (_now_ep, _cached_next_chain)
                    except Exception as exc_ne:
                        logger.debug("[OCM] Next-expiry IV fetch skipped for %s: %s", clean, exc_ne)
                if _cached_next_chain:
                    _m_inputs = extract_surface_inputs_from_chain(
                        list(chain) + list(_cached_next_chain), spot, underlying=clean
                    )
                    if _m_inputs and _m_inputs.get("near_atm_iv"):
                        inputs = _m_inputs
            snap = build_iv_surface_snapshot(
                symbol=clean,
                near_atm_iv=inputs.get("near_atm_iv"),
                near_dte=inputs.get("near_dte"),
                next_atm_iv=inputs.get("next_atm_iv"),
                next_dte=inputs.get("next_dte"),
                iv_25d_put=inputs.get("iv_25d_put"),
                iv_25d_call=inputs.get("iv_25d_call"),
                historical_30d_ivs=load_historical_30d_ivs(clean),
                near_expiry=inputs.get("near_expiry"),
                next_expiry=inputs.get("next_expiry"),
                realized_vol_20d=compute_symbol_realized_vol_20d(clean),
            )
            record_iv_observation(snap)
            if clean not in _DEFAULT_INDEX_SUBSCRIPTIONS:
                try:
                    from market.fno_ban import update_intraday_futeq_for_symbol

                    update_intraday_futeq_for_symbol(clean, chain, spot=spot)
                except Exception as exc_fq:
                    logger.debug(f"[OCM] FutEq MWPL check skipped for {clean}: {exc_fq}")
        except Exception as exc_iv:
            logger.debug(f"[OCM] IV surface recording skipped for {symbol}: {exc_iv}")

    @staticmethod
    def _prioritize_refresh_symbols(symbols: list[str]) -> list[str]:
        """Order refresh queue: Benchmark indices -> Fyers Screener hot F&O equities -> others."""
        indices: list[str] = []
        equities: list[str] = []
        others: list[str] = []
        try:
            from config.market_universes import MCX_COMMODITY_SYMBOLS
        except Exception as exc_univ:
            logger.debug(f"[OCM] Commodity universe lookup skipped: {exc_univ}")
            MCX_COMMODITY_SYMBOLS = frozenset()

        for sym in symbols:
            clean = _clean_ocm_symbol(sym)
            if clean in _DEFAULT_INDEX_SUBSCRIPTIONS:
                indices.append(sym)
            elif clean in MCX_COMMODITY_SYMBOLS or sym.upper().startswith("MCX:"):
                others.append(sym)
            else:
                equities.append(sym)

        if equities:
            try:
                from market.fyers_screener_funnel import merge_screener_priority

                equities = merge_screener_priority(
                    equities, top_screener_n=len(equities), non_blocking=True
                )
            except Exception as exc_scr:
                logger.debug(f"[OCM] Screener prioritization skipped: {exc_scr}")

        return sorted(indices) + equities + others

    def _refresh_worker(self) -> None:
        """Sequential background loop refreshing all subscribed underlyings with adaptive rate-pacing."""
        self.warm_from_warehouse()
        while self._running:
            try:
                from market.calendar import is_market_open
                from config.market_universes import MCX_COMMODITY_SYMBOLS

                now_prune = time.time()
                with self._lock:
                    expired_eq = [
                        s
                        for s, touched_ts in list(self._dynamic_equity_ts.items())
                        if (now_prune - touched_ts) > self._dynamic_equity_ttl
                    ]
                    for s in expired_eq:
                        self._dynamic_equity_ts.pop(s, None)
                        self._subscribed.discard(s)
                    symbols_to_refresh = self._prioritize_refresh_symbols(list(self._subscribed))
                try:
                    from config.discovery_policy import get_discovery_policy

                    _ocm_pol = get_discovery_policy()
                    if _ocm_pol.index_gg4_desk or _ocm_pol.index_screener_desk:
                        allowed_idx = (
                            INDEX_SCREENER_DESK_ROOTS
                            if _ocm_pol.index_screener_desk
                            else INDEX_GG4_DESK_ROOTS
                        )
                        symbols_to_refresh = [
                            s
                            for s in symbols_to_refresh
                            if (
                                _clean_ocm_symbol(s) in allowed_idx
                                or s not in _DEFAULT_INDEX_SUBSCRIPTIONS
                            )
                        ]
                except Exception as exc_ocm_scope:
                    logger.debug(f"[OCM] INDEX_GG4_DESK scope check skipped: {exc_ocm_scope}")

                due_refreshes: list[tuple[str, int]] = []
                for sym in symbols_to_refresh:
                    if not self._running:
                        break

                    clean_sym = _clean_ocm_symbol(sym)
                    is_commodity = clean_sym in MCX_COMMODITY_SYMBOLS or sym.upper().startswith(
                        "MCX:"
                    )
                    market_open = (
                        is_market_open("MCX")
                        if is_commodity
                        else (is_market_open("NFO") or is_market_open("NSE"))
                    )
                    try:
                        from market.fyers_rate_gate import get_fyers_rate_gate

                        gate_diag = get_fyers_rate_gate().get_diagnostics()
                        strikes_data = int(gate_diag.get("daily_429_strikes_data", 0) or 0)
                        minute_shield = bool(gate_diag.get("minute_shield_active", False))
                        cadence_mult = float(
                            gate_diag.get("recommended_cadence_multiplier", 1.0) or 1.0
                        )
                    except Exception as exc_rg:
                        logger.debug(f"[OCM] Rate gate diagnostics unavailable: {exc_rg}")
                        strikes_data = 0
                        minute_shield = False
                        cadence_mult = 1.0

                    is_index_bench = clean_sym in _DEFAULT_INDEX_SUBSCRIPTIONS
                    # Conserve DATA budget under -429 strike pressure: pause dynamic equities immediately
                    if (strikes_data >= 2 or minute_shield) and not is_index_bench:
                        continue

                    last_ts = self._last_refresh_ts.get(sym, 0.0)
                    if market_open:
                        if is_index_bench:
                            if clean_sym in _PRIMARY_WEEKLY_INDICES:
                                exp_today = False
                                ws_conn = False
                                try:
                                    from market.calendar import is_expiry_day
                                    from market.websocket import ws_manager

                                    exp_today = bool(is_expiry_day(clean_sym))
                                    ws_conn = bool(getattr(ws_manager, "connected", False))
                                except Exception:
                                    exp_today = False
                                    ws_conn = False
                                base_idx_iv = (
                                    14.0
                                    if (exp_today or not ws_conn)
                                    else max(28.0, float(self._refresh_interval_live))
                                )
                                interval = min(max(self._refresh_interval_live, base_idx_iv), 30.0)
                            else:
                                interval = max(105.0, self._refresh_interval_live * 2.2)
                        else:
                            interval = self._equity_refresh_interval_live
                        if strikes_data >= 1:
                            interval *= 2.0
                        elif cadence_mult > 1.0:
                            interval *= cadence_mult
                    else:
                        # Off-market: allow initial cache warmup, then space subsequent overnight checks cleanly
                        if last_ts > 0.0 and not is_index_bench:
                            interval = max(self._refresh_interval_closed, 900.0)
                        elif last_ts > 0.0 and self._refresh_interval_closed == 180.0:
                            interval = 600.0
                        else:
                            interval = self._refresh_interval_closed

                    now = time.time()
                    elapsed = now - last_ts
                    # Breakout acceleration: if live WS spot moved >= 0.20% after 20s, refresh early
                    breakout_trigger = False
                    spot_now_chk = (
                        self._get_cached_ws_spot(clean_sym)
                        if (market_open and last_ts > 0.0 and not is_commodity)
                        else 0.0
                    )
                    last_spot_ref = self._last_spot_at_refresh.get(clean_sym, 0.0)
                    if (
                        spot_now_chk > 0.0
                        and last_spot_ref > 0.0
                        and elapsed >= 20.0
                        and strikes_data == 0
                        and not minute_shield
                    ):
                        move_pct = abs(spot_now_chk - last_spot_ref) / last_spot_ref * 100.0
                        if move_pct >= 0.20:
                            breakout_trigger = True

                    if breakout_trigger or elapsed >= interval:
                        # Demand & Spot-Drift Suppression: during live market, if spot moved < 0.15%
                        # within stretched ceiling (90s index / 240s equity), overlay WS quotes +
                        # recompute Greeks/metrics in RAM instead of spending a REST optionchain call.
                        skip_for_low_drift = False
                        if (
                            not breakout_trigger
                            and not is_index_bench
                            and market_open
                            and last_ts > 0.0
                            and not is_commodity
                        ):
                            hard_ceiling = max(interval, 240.0)
                            if (
                                spot_now_chk > 0.0
                                and last_spot_ref > 0.0
                                and elapsed < hard_ceiling
                            ):
                                try:
                                    drift_pct = (
                                        abs(spot_now_chk - last_spot_ref) / last_spot_ref * 100.0
                                    )
                                    if drift_pct < 0.15:
                                        from market.options import (
                                            _CHAIN_CACHE,
                                            _CHAIN_CACHE_LOCK,
                                            _overlay_live_quotes_on_chain,
                                        )

                                        cached_c = None
                                        with _CHAIN_CACHE_LOCK:
                                            p = _CHAIN_CACHE.get(f"{clean_sym}:nearest")
                                            if p and p[1]:
                                                cached_c = p[1]
                                        if cached_c:
                                            _overlay_live_quotes_on_chain(
                                                cached_c, refresh_greeks=True
                                            )
                                            self._compute_and_store_chain_metrics(
                                                clean_sym, cached_c, spot=spot_now_chk
                                            )
                                            skip_for_low_drift = True
                                except Exception as exc_drift:
                                    logger.debug(
                                        f"[OCM] Spot drift check skipped for {clean_sym}: {exc_drift}"
                                    )
                        if not skip_for_low_drift:
                            eff_sc = 20 if clean_sym in _PRIMARY_WEEKLY_INDICES else 12
                            due_refreshes.append((sym, eff_sc))

                if due_refreshes:
                    if len(due_refreshes) == 1:
                        sym_0, sc_0 = due_refreshes[0]
                        self.refresh_symbol(sym_0, bypass_cache=True, strikecount=sc_0)
                    else:
                        import concurrent.futures as _cf_ocm

                        _ocm_pool = _cf_ocm.ThreadPoolExecutor(
                            max_workers=min(3, len(due_refreshes)),
                            thread_name_prefix="OCM-Batch",
                        )
                        try:
                            futs = []
                            for idx_i, (due_sym, due_sc) in enumerate(due_refreshes):
                                if not self._running:
                                    break
                                futs.append(
                                    _ocm_pool.submit(
                                        self.refresh_symbol,
                                        due_sym,
                                        bypass_cache=True,
                                        strikecount=due_sc,
                                    )
                                )
                                if idx_i + 1 < len(due_refreshes):
                                    time.sleep(0.08)
                            _done, _pending = _cf_ocm.wait(futs, timeout=20.0)
                            if _pending:
                                logger.warning(
                                    "[OCM] Batch refresh timed out with %d pending task(s); releasing loop without blocking",
                                    len(_pending),
                                )
                        finally:
                            _ocm_pool.shutdown(wait=False, cancel_futures=True)

            except Exception as e:
                logger.warning(f"[OCM] Refresh loop error: {e}", exc_info=True)

            # Sleep short intervals to remain responsive to stop()
            for _ in range(10):
                if not self._running:
                    break
                time.sleep(1.0)


_oc_manager = OptionsChainManager()


def get_oc_manager() -> OptionsChainManager:
    return _oc_manager
