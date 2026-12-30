"""
engine/pipeline/engine_parts/scan_index_suites.py — Index regime, call/put setups, micro scalp, SMT & 0DTE gamma unpin.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
import os
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanIndexSuitesMixin:
    def _get_index_intraday_regime(self, df_5m: Any, spot: float, symbol: str = "NIFTY") -> str:
        """Classifies index intraday regime: 'TRENDING', 'NORMAL', or 'CHOP_CONSOLIDATION'."""

        if df_5m is None or not hasattr(df_5m, "iloc") or len(df_5m) < 6 or spot <= 0:
            return "NORMAL"

        try:
            from engine.index_adaptive_regime import compute_choppiness_index, compute_adx

            chop = compute_choppiness_index(df_5m)

            adx = compute_adx(df_5m)

            if (chop is not None and chop >= 58.0) or (adx is not None and adx < 18.0):
                return "CHOP_CONSOLIDATION"

            elif (chop is not None and chop <= 40.0) or (adx is not None and adx >= 25.0):
                return "TRENDING"

            col_h = "high" if "high" in df_5m.columns else "High"

            col_l = "low" if "low" in df_5m.columns else "Low"

            recent = df_5m.iloc[-12:] if len(df_5m) >= 12 else df_5m

            rng_pts = float(recent[col_h].max() - recent[col_l].min())

            rng_pct = (rng_pts / spot) * 100.0

            now_t = aae_facade().datetime.now(IST).time()

            is_midday = dtime(11, 30) <= now_t <= dtime(14, 0)

            # Severe chop: 1-hour range < 0.20% during midday

            if rng_pct < 0.20 and is_midday:
                return "CHOP_CONSOLIDATION"

            elif rng_pct >= 0.50:
                return "TRENDING"

            return "NORMAL"

        except Exception:
            return "NORMAL"

    @staticmethod
    def _extract_quote_val(obj: Any, *keys: str, default: float = 0.0) -> float:
        """Robustly extracts float values from either dicts or object attributes."""

        if not obj:
            return default

        if isinstance(obj, dict):
            for k in keys:
                v = obj.get(k)

                if v is not None:
                    try:
                        return float(v)

                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                        )

            return default

        for k in keys:
            v = getattr(obj, k, None)

            if v is not None:
                try:
                    return float(v)

                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                    )

        return default

    def scan_index_call_setups(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
        target_symbols: Optional[list[str]] = None,
    ) -> list[AutoAlert]:
        """Priority-0b SMC-driven BULLISH index options scanner (delegates to bidirectional SSOT)."""
        from engine.pipeline.index_directional_scanner import scan_index_directional_setups

        return scan_index_directional_setups(
            self,
            direction="BULLISH",
            quotes_map=quotes_map,
            chains_map=chains_map,
            ohlcv_map=ohlcv_map,
            target_symbols=target_symbols,
            now_dt=aae_facade().datetime.now(IST),
            call_detector=aae_facade().detect_index_call_setup,
        )

    def scan_index_put_setups(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
        target_symbols: Optional[list[str]] = None,
    ) -> list[AutoAlert]:
        """Priority-0 SMC-driven BEARISH index options scanner (delegates to bidirectional SSOT)."""
        from engine.pipeline.index_directional_scanner import scan_index_directional_setups

        return scan_index_directional_setups(
            self,
            direction="BEARISH",
            quotes_map=quotes_map,
            chains_map=chains_map,
            ohlcv_map=ohlcv_map,
            target_symbols=target_symbols,
            now_dt=aae_facade().datetime.now(IST),
            put_detector=aae_facade().detect_index_put_setup,
        )

    def scan_index_micro_scalp(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        target_symbols: Optional[list[str]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """Scans liquid indices for high-velocity 1m/3m micro option breakouts (09:18-15:15 IST)."""
        from engine.detectors.index_micro_scalp import detect_index_micro_scalp
        from engine.market_data_bus import get_chain_cached_first, get_ohlcv_cached_first
        from market.options import get_options_chain
        from market.quotes import get_quote
        from engine.alert_preferences import alert_preferences

        if not alert_preferences.is_segment_allowed("FNO_INDEX"):
            return []
        now_dt = aae_facade().datetime.now(IST)
        from market.calendar import is_market_open

        is_test_runner = os.environ.get("CHANAKYA_TESTING") == "1" or bool(
            os.environ.get("PYTEST_CURRENT_TEST")
        )
        is_active = is_market_open("FNO", ref_dt=now_dt) and (
            (now_dt.hour > 9 or (now_dt.hour == 9 and now_dt.minute >= 16))
            and (now_dt.hour < 15 or (now_dt.hour == 15 and now_dt.minute <= 15))
        )
        if not is_active and not is_test_runner:
            return []

        found: list[AutoAlert] = []
        _smt_policy = aae_facade().get_discovery_policy()
        _smt_allowed_roots = aae_facade().resolve_desk_index_roots(
            _smt_policy, aae_facade().DEFAULT_SCAN_INDEX_ROOTS
        )
        index_syms = [
            s
            for s in _smt_allowed_roots
            if s in self._watched_indices or (_smt_policy.index_gg4_desk and s == "SENSEX")
        ]
        if target_symbols:
            _tset = {aae_facade().canonical_alert_symbol(s) for s in target_symbols}
            index_syms = [s for s in index_syms if s in _tset] or [
                aae_facade().canonical_alert_symbol(s) for s in target_symbols
            ]
        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(index_syms)

        def _eval_index_micro(sym: str) -> list[AutoAlert]:
            local_alerts: list[AutoAlert] = []
            try:
                exch = self._resolve_index_exchange(sym)
                lookup_sym = f"{exch}:{sym}" if ":" not in sym else sym
                q_obj = (quotes_map.get(lookup_sym) or quotes_map.get(sym)) if quotes_map else None
                if q_obj is None:
                    raw_q = get_quote(lookup_sym)
                    q_obj = (
                        raw_q.get(lookup_sym) or raw_q.get(sym)
                        if isinstance(raw_q, dict)
                        else raw_q
                    )
                spot = self._extract_quote_val(q_obj, "last_price", "ltp")
                if spot <= 0:
                    return local_alerts
                vwap_val = self._extract_quote_val(q_obj, "vwap", "average_price")
                day_high_val = self._extract_quote_val(q_obj, "high")
                day_low_val = self._extract_quote_val(q_obj, "low")

                df_1m = get_ohlcv_cached_first(
                    sym, exchange=exch, interval="1m", days=1, min_bars=6, ohlcv_map=ohlcv_map
                )
                df_3m = get_ohlcv_cached_first(
                    sym, exchange=exch, interval="3m", days=1, min_bars=4, ohlcv_map=ohlcv_map
                )
                df_5m = get_ohlcv_cached_first(
                    sym, exchange=exch, interval="5m", days=2, min_bars=6, ohlcv_map=ohlcv_map
                )
                chain = get_chain_cached_first(sym, chains_map=chains_map)
                if not chain:
                    return local_alerts
                alerts = detect_index_micro_scalp(
                    underlying=sym,
                    spot=spot,
                    chain=chain,
                    ohlcv_1m=df_1m,
                    ohlcv_3m=df_3m,
                    ohlcv_5m=df_5m,
                    vwap=vwap_val if vwap_val > 0 else None,
                    day_high=day_high_val if day_high_val > 0 else None,
                    day_low=day_low_val if day_low_val > 0 else None,
                    ref_time=now_dt,
                )
                return [a for a in alerts if self._is_candidate_fresh(a, max_age_sec=45.0)]
            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Index micro scalp scan error for {sym}: {e}")
            return local_alerts

        if index_syms:
            found.extend(
                self._run_nonblocking_symbol_pool(
                    index_syms,
                    _eval_index_micro,
                    timeout_sec=10.0,
                    label="Index Micro Scalp",
                    max_workers=5,
                )
            )

        # Catalyst F&O Fast-Tier Micro Scalps (09:16 - 09:25 IST opening tape)
        from config.discovery_policy import get_discovery_policy as _get_micro_pol

        is_opening_scalp_window = (
            (now_dt.hour == 9 and 16 <= now_dt.minute <= 25) and not _get_micro_pol().index_gg4_desk
        ) or is_test_runner
        if is_opening_scalp_window:
            from engine.detectors.index_micro_scalp import detect_fno_micro_scalp
            from engine.position_sizer import get_lot_size

            top_catalysts = [
                s
                for s in getattr(self, "_prioritized_equities", self.watched_equities or [])[:8]
                if s not in index_syms and get_lot_size(s) > 1
            ][:3]

            def _eval_fno_micro(sym: str) -> list[AutoAlert]:
                try:
                    lookup_sym = f"NSE:{sym}" if ":" not in sym else sym
                    q_obj = (
                        (quotes_map.get(lookup_sym) or quotes_map.get(sym)) if quotes_map else None
                    )
                    if q_obj is None:
                        raw_q = get_quote(lookup_sym)
                        q_obj = (
                            raw_q.get(lookup_sym) or raw_q.get(sym)
                            if isinstance(raw_q, dict)
                            else raw_q
                        )
                    spot = self._extract_quote_val(q_obj, "last_price", "ltp")
                    if spot <= 0:
                        return []
                    vwap_val = self._extract_quote_val(q_obj, "vwap", "average_price")
                    day_high_val = self._extract_quote_val(q_obj, "high")
                    day_low_val = self._extract_quote_val(q_obj, "low")
                    spot_open_val = self._extract_quote_val(q_obj, "open")
                    spot_chg_val = self._extract_quote_val(q_obj, "change_pct", "pchange")

                    df_1m = self._get_cached_index_ohlcv(
                        sym, interval="1m", exchange="NSE", days=1, ttl=10.0
                    )
                    df_3m = self._get_cached_index_ohlcv(
                        sym, interval="3m", exchange="NSE", days=1, ttl=15.0
                    )

                    from engine.detection_context import resolve_cycle_option_chain

                    chain = resolve_cycle_option_chain(
                        sym,
                        chains_map=chains_map,
                        get_options_chain_fn=get_options_chain,
                        is_idx=False,
                        allow_rest_on_miss=is_test_runner,
                    )
                    if not chain:
                        return []

                    return detect_fno_micro_scalp(
                        underlying=sym,
                        spot=spot,
                        chain=chain,
                        ohlcv_1m=df_1m,
                        ohlcv_3m=df_3m,
                        vwap=vwap_val if vwap_val > 0 else None,
                        day_high=day_high_val if day_high_val > 0 else None,
                        day_low=day_low_val if day_low_val > 0 else None,
                        spot_open=spot_open_val if spot_open_val > 0 else None,
                        spot_change_pct=spot_chg_val,
                        ref_time=now_dt,
                    )
                except Exception as e_fno_micro:
                    logger.debug(
                        f"[AutoAlertEngine] F&O micro scalp scan error for {sym}: {e_fno_micro}"
                    )
                    return []

            if top_catalysts:
                fno_candidates: list[AutoAlert] = []
                for fno_alerts in self._map_nonblocking(
                    top_catalysts,
                    _eval_fno_micro,
                    max_workers=3,
                    timeout_sec=8.0,
                    label="F&O Micro Scalp",
                ):
                    if fno_alerts:
                        fno_candidates.extend(fno_alerts)
                if fno_candidates:
                    from engine.pipeline.record_stages import record_candidates_with_budget

                    found.extend(
                        record_candidates_with_budget(
                            self,
                            fno_candidates,
                            effective_timeout=8.0,
                            label="F&O Micro Scalp",
                            on_recorded=lambda a: logger.info(
                                f"[AutoAlertEngine] ⚡ F&O Catalyst Micro Scalp fired: {a.headline} "
                                f"LTP={a.ltp} SL={a.stop_loss} T1={a.target_level}"
                            ),
                        )
                    )

        return found

    def scan_smt_sweeps(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """Scans liquid index options for institutional SMT Liquidity Sweeps at Day High/Low."""
        from engine.detectors.smt_sweep import detect_smt_sweep
        from engine.market_data_bus import get_chain_cached_first, get_ohlcv_cached_first
        from market.quotes import get_quote
        from engine.alert_preferences import alert_preferences

        if not alert_preferences.is_segment_allowed("FNO_INDEX"):
            return []
        now_dt = aae_facade().datetime.now(IST)
        from market.calendar import is_market_open

        is_test_runner = os.environ.get("CHANAKYA_TESTING") == "1" or bool(
            os.environ.get("PYTEST_CURRENT_TEST")
        )
        is_active = is_market_open("FNO", ref_dt=now_dt) and (
            (now_dt.hour > 9 or (now_dt.hour == 9 and now_dt.minute >= 20))
            and (now_dt.hour < 15 or (now_dt.hour == 15 and now_dt.minute <= 25))
        )
        if not is_active and not is_test_runner:
            return []

        found: list[AutoAlert] = []
        _smt_policy = aae_facade().get_discovery_policy()
        _smt_allowed_roots = aae_facade().resolve_desk_index_roots(
            _smt_policy, aae_facade().DEFAULT_SCAN_INDEX_ROOTS
        )
        index_syms = [
            s
            for s in _smt_allowed_roots
            if s in self._watched_indices or (_smt_policy.index_gg4_desk and s == "SENSEX")
        ]
        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(index_syms)

        def _eval_index_smt(sym: str) -> list[AutoAlert]:
            local_alerts: list[AutoAlert] = []
            try:
                exch = self._resolve_index_exchange(sym)
                lookup_sym = f"{exch}:{sym}" if ":" not in sym else sym
                q_obj = (quotes_map.get(lookup_sym) or quotes_map.get(sym)) if quotes_map else None
                if q_obj is None:
                    raw_q = get_quote(lookup_sym)
                    q_obj = (
                        raw_q.get(lookup_sym) or raw_q.get(sym)
                        if isinstance(raw_q, dict)
                        else raw_q
                    )
                spot = self._extract_quote_val(q_obj, "last_price", "ltp")
                if spot <= 0:
                    return local_alerts
                vwap_val = self._extract_quote_val(q_obj, "vwap", "average_price")
                day_high_val = self._extract_quote_val(q_obj, "high")
                day_low_val = self._extract_quote_val(q_obj, "low")
                prev_day_high = None
                prev_day_low = None
                from engine.daily_levels import get_daily_levels

                dl = get_daily_levels(sym)
                if dl and dl.pdh > 0:
                    prev_day_high = dl.pdh
                    prev_day_low = dl.pdl

                df_5m = get_ohlcv_cached_first(
                    sym, exchange=exch, interval="5m", days=1, min_bars=6, ohlcv_map=ohlcv_map
                )
                chain = get_chain_cached_first(sym, chains_map=chains_map)
                if not chain:
                    return local_alerts

                alerts = detect_smt_sweep(
                    underlying=sym,
                    spot=spot,
                    chain=chain,
                    vwap=vwap_val if vwap_val > 0 else None,
                    day_high=day_high_val if day_high_val > 0 else None,
                    day_low=day_low_val if day_low_val > 0 else None,
                    prev_day_high=prev_day_high,
                    prev_day_low=prev_day_low,
                    ohlcv_5m=df_5m,
                    ref_time=now_dt,
                    quotes_map=quotes_map,
                )

                local_alerts.extend(alerts)

                # Reuse identical RAM bars/VWAP/chain for symmetric conditional WATCH trigger
                if vwap_val and vwap_val > 0 and df_5m is not None and len(df_5m) >= 4:
                    try:
                        from engine.detectors.round_strike_sweep_reclaim import (
                            detect_round_strike_sweep_reclaim,
                        )

                        local_alerts.extend(
                            detect_round_strike_sweep_reclaim(
                                underlying=sym,
                                spot=spot,
                                vwap=vwap_val,
                                ohlcv_5m=df_5m,
                                chain=chain,
                                ref_time=now_dt,
                            )
                        )
                    except Exception as e_rs:
                        logger.debug(
                            f"[AutoAlertEngine] Round-strike sweep watch skipped for {sym}: {e_rs}"
                        )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] SMT sweep scan error for {sym}: {e}")

            return local_alerts

        if index_syms:
            smt_candidates: list[AutoAlert] = []
            for alerts_sub in self._map_nonblocking(
                index_syms,
                _eval_index_smt,
                max_workers=5,
                timeout_sec=10.0,
                label="SMT Sweep",
            ):
                if alerts_sub:
                    smt_candidates.extend(alerts_sub)
            if smt_candidates:
                from engine.pipeline.record_stages import record_candidates_with_budget

                found.extend(
                    record_candidates_with_budget(
                        self,
                        smt_candidates,
                        effective_timeout=10.0,
                        label="SMT Sweep",
                        on_recorded=lambda a: logger.info(
                            f"[AutoAlertEngine] 🎯 SMT Liquidity Sweep fired: {a.headline} "
                            f"LTP={a.ltp} SL={a.stop_loss} T1={a.target_level}"
                        ),
                    )
                )

        return found

    def scan_0dte_gamma_unpin(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """

        Scans all 4 core liquid index options for 0DTE Expiry Afternoon Dealer Gamma Unpin Squeezes

        (NIFTY/BANKNIFTY/MIDCPNIFTY on NSE, SENSEX on BSE).

        """

        from engine.detectors.gamma_unpin_squeezer import detect_0dte_gamma_unpin

        from engine.detection_context import DetectionContext

        from market.quotes import get_quote

        from engine.alert_preferences import alert_preferences

        if not alert_preferences.is_segment_allowed("FNO_INDEX"):
            return []

        now_dt = aae_facade().datetime.now(IST)

        from market.calendar import is_market_open

        is_test_runner = os.environ.get("CHANAKYA_TESTING") == "1" or bool(
            os.environ.get("PYTEST_CURRENT_TEST")
        )

        is_active = is_market_open("FNO", ref_dt=now_dt) and (
            (now_dt.hour == 13 and now_dt.minute >= 45)
            or (now_dt.hour == 14)
            or (now_dt.hour == 15 and now_dt.minute <= 25)
        )

        if not is_active and not is_test_runner:
            return []

        found: list[AutoAlert] = []

        _unpin_policy = aae_facade().get_discovery_policy()
        _unpin_allowed = list(
            aae_facade().resolve_desk_index_roots(
                _unpin_policy, ("NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX")
            )
        )
        unpin_syms = [s for s in _unpin_allowed if s in self._watched_indices or is_test_runner]

        if not unpin_syms:
            unpin_syms = _unpin_allowed

        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(unpin_syms)

        tls_unpin = getattr(self, "_pool_tls", None)
        dl_unpin = getattr(tls_unpin, "deadline", None) if tls_unpin is not None else None
        for sym in unpin_syms:
            if dl_unpin is not None and aae_facade().time.monotonic() >= (dl_unpin - 1.0):
                break
            try:
                exch = "BSE" if sym == "SENSEX" else "NSE"
                lookup_sym = f"{exch}:{sym}" if ":" not in sym else sym
                q_obj = (quotes_map.get(lookup_sym) or quotes_map.get(sym)) if quotes_map else None
                if q_obj is None:
                    raw_q = get_quote(lookup_sym)
                    q_obj = (
                        raw_q.get(lookup_sym) or raw_q.get(sym)
                        if isinstance(raw_q, dict)
                        else raw_q
                    )
                spot = self._extract_quote_val(q_obj, "last_price", "ltp")
                if spot <= 0:
                    continue
                vwap_val = self._extract_quote_val(q_obj, "vwap", "average_price")
                from engine.market_data_bus import get_chain_cached_first

                chain = get_chain_cached_first(
                    sym, chains_map=chains_map, allow_rest_fallback=False
                )
                if not chain:
                    continue
                ctx = DetectionContext(
                    symbol=f"{exch}:{sym}",
                    canonical_symbol=sym,
                    exchange=exch,
                    segment="FNO_INDEX",
                    ltp=spot,
                    vwap=vwap_val if vwap_val > 0 else None,
                    option_chain=chain,
                    timestamp=now_dt,
                    environment="LIVE" if getattr(self, "_is_live", False) else "TEST",
                )

                alerts = detect_0dte_gamma_unpin(ctx)

                for a in alerts:
                    if self.record_alert(a):
                        found.append(a)

                        logger.info(
                            f"[AutoAlertEngine] 🚀 0DTE Gamma Unpin Squeeze fired: {a.headline} "
                            f"LTP={a.ltp} SL={a.stop_loss} T1={a.target_level}"
                        )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] 0DTE gamma unpin scan error for {sym}: {e}")

        return found
