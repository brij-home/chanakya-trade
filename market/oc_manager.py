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

logger = logging.getLogger("chanakya.market.oc_manager")

_DEFAULT_INDEX_SUBSCRIPTIONS = frozenset(
    {
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    }
)


_PRIMARY_WEEKLY_INDICES = frozenset({"NIFTY", "SENSEX", "BANKNIFTY"})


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

    def subscribe(self, underlying: str, *, allow_out_of_scope: bool = False) -> None:
        """Subscribe an underlying symbol (index, commodity, or F&O stock) for background chain refreshes."""
        clean = (
            underlying.upper()
            .replace("MCX:", "")
            .replace("CDS:", "")
            .replace("NFO:", "")
            .replace("BSE:", "")
            .replace("NSE:", "")
            .replace("-INDEX", "")
            .strip()
        )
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
        clean = (
            underlying.upper().replace("NSE:", "").replace("BSE:", "").replace("-INDEX", "").strip()
        )
        if clean in _DEFAULT_INDEX_SUBSCRIPTIONS:
            return
        with self._lock:
            self._subscribed.discard(clean)
        logger.debug(f"[OCM] Unsubscribed {clean} from options chain refresh manager")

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
        max_age_sec: float = 600.0,
    ) -> list[Any]:
        """Read directly from memory cache with live quote overlay. Never triggers synchronous broker REST calls."""
        from market.options import (
            _CHAIN_CACHE,
            _CHAIN_CACHE_LOCK,
            get_chain_cache_ttl,
            _overlay_live_quotes_on_chain,
        )
        from market.instruments import resolve_corporate_alias

        clean_sym = (
            underlying.upper()
            .replace("MCX:", "")
            .replace("CDS:", "")
            .replace("NFO:", "")
            .replace("NSE:", "")
            .replace("BSE:", "")
            .replace("-INDEX", "")
            .strip()
        )
        clean_sym = resolve_corporate_alias(clean_sym)
        cache_key = f"{clean_sym}:{expiry or 'nearest'}"
        now = time.time()
        with _CHAIN_CACHE_LOCK:
            prior = _CHAIN_CACHE.get(cache_key) or _CHAIN_CACHE.get(f"{clean_sym}:nearest")
            if prior and prior[1]:
                cached_at, cached_chain = prior
                ttl = get_chain_cache_ttl(
                    is_broker=True, is_empty=not bool(cached_chain), symbol=clean_sym
                )
                if (now - cached_at) < max(ttl, max_age_sec):
                    _overlay_live_quotes_on_chain(cached_chain)
                    return cached_chain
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
                self._record_chain_iv_observation(symbol, chain)
                try:
                    from market.quotes import get_ltp

                    clean = (
                        symbol.upper()
                        .replace("NSE:", "")
                        .replace("BSE:", "")
                        .replace("-INDEX", "")
                        .strip()
                    )
                    exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
                    spot_now = float(get_ltp(f"{exch}:{clean}") or get_ltp(clean) or 0.0)
                    if spot_now > 0:
                        self._last_spot_at_refresh[clean] = spot_now
                except Exception as exc_spot:
                    logger.debug(f"[OCM] Spot snapshot capture skipped for {symbol}: {exc_spot}")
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
            from market.quotes import get_ltp

            clean = (
                symbol.upper().replace("NSE:", "").replace("BSE:", "").replace("-INDEX", "").strip()
            )
            exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
            spot = float(get_ltp(f"{exch}:{clean}") or 0.0)
            if spot <= 0:
                return
            inputs = extract_surface_inputs_from_chain(chain, spot)
            if not inputs or not inputs.get("near_atm_iv"):
                return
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
            clean = (
                sym.upper()
                .replace("MCX:", "")
                .replace("NSE:", "")
                .replace("BSE:", "")
                .replace("-INDEX", "")
                .strip()
            )
            if clean in _DEFAULT_INDEX_SUBSCRIPTIONS:
                indices.append(sym)
            elif clean in MCX_COMMODITY_SYMBOLS or sym.upper().startswith("MCX:"):
                others.append(sym)
            else:
                equities.append(sym)

        if equities:
            try:
                from market.fyers_screener_funnel import merge_screener_priority

                equities = merge_screener_priority(equities, top_screener_n=len(equities))
            except Exception as exc_scr:
                logger.debug(f"[OCM] Screener prioritization skipped: {exc_scr}")

        return sorted(indices) + equities + others

    def _refresh_worker(self) -> None:
        """Sequential background loop refreshing all subscribed underlyings with rate-pacing."""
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
                    from config.constants import INDEX_GG4_DESK_ROOTS
                    from config.discovery_policy import get_discovery_policy

                    if get_discovery_policy().index_gg4_desk:
                        symbols_to_refresh = [
                            s
                            for s in symbols_to_refresh
                            if (
                                s.upper()
                                .replace("NSE:", "")
                                .replace("BSE:", "")
                                .replace("-INDEX", "")
                                .strip()
                                in INDEX_GG4_DESK_ROOTS
                                or s not in _DEFAULT_INDEX_SUBSCRIPTIONS
                            )
                        ]
                except Exception as exc_ocm_scope:
                    logger.debug(f"[OCM] INDEX_GG4_DESK scope check skipped: {exc_ocm_scope}")

                for sym in symbols_to_refresh:
                    if not self._running:
                        break

                    clean_sym = (
                        sym.upper()
                        .replace("MCX:", "")
                        .replace("NSE:", "")
                        .replace("BSE:", "")
                        .strip()
                    )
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
                    except Exception:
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
                            interval = (
                                self._refresh_interval_live
                                if clean_sym in _PRIMARY_WEEKLY_INDICES
                                else max(105.0, self._refresh_interval_live * 2.2)
                            )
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
                    if elapsed >= interval:
                        # Demand & Spot-Drift Suppression: during live market, if chain was already warmed
                        # and underlying spot moved < 0.15% within 3x interval ceiling, overlay WS quotes +
                        # recompute vectorized Greeks in-RAM instead of spending a REST optionchain call.
                        skip_for_low_drift = False
                        if market_open and last_ts > 0.0 and not is_commodity:
                            hard_ceiling = max(interval, 60.0 if is_index_bench else 180.0)
                            last_spot = self._last_spot_at_refresh.get(clean_sym, 0.0)
                            if last_spot > 0.0 and elapsed < hard_ceiling:
                                try:
                                    from market.quotes import _QUOTE_CACHE, _quote_cache_lock

                                    exch = "BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"
                                    spot_now = 0.0
                                    with _quote_cache_lock:
                                        for sk in (
                                            f"{exch}:{clean_sym}",
                                            f"{exch}:{clean_sym}-INDEX",
                                            f"{exch}:{clean_sym}-EQ",
                                            clean_sym,
                                        ):
                                            rec_q = _QUOTE_CACHE.get(sk)
                                            if rec_q:
                                                lp = float(
                                                    getattr(rec_q[1], "last_price", 0.0) or 0.0
                                                )
                                                if lp > 0:
                                                    spot_now = lp
                                                    break
                                    if spot_now > 0.0:
                                        drift_pct = abs(spot_now - last_spot) / last_spot * 100.0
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
                                                skip_for_low_drift = True
                                except Exception as exc_drift:
                                    logger.debug(
                                        f"[OCM] Spot drift check skipped for {clean_sym}: {exc_drift}"
                                    )
                        if not skip_for_low_drift:
                            eff_sc = 20 if clean_sym in _PRIMARY_WEEKLY_INDICES else 12
                            self.refresh_symbol(sym, strikecount=eff_sc)
                            # Micro-pacing between consecutive options chains (0.5s)
                            time.sleep(0.5)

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
