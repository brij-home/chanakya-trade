"""
engine/pipeline/engine_parts/scan_breakouts_a.py — Squeeze, circuit proximity, and coiling detector facades.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Optional

from config.discovery_policy import discovery_desk
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanBreakoutsAMixin:
    def scan_squeeze_breakouts(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """Scans watched indices and equities for multi-timeframe TTM Squeeze early warnings."""

        from market.quotes import get_ltp

        # Adaptive Market Dynamics: Query Governor VIX (fail closed if unavailable outside tests)
        vix_val: Optional[float] = None
        try:
            from engine.market_dynamics_governor import get_market_dynamics_governor

            _cand_vix = get_market_dynamics_governor()._fetch_live_vix()
            if _cand_vix and _cand_vix > 0:
                vix_val = float(_cand_vix)
        except Exception:
            try:
                from market.indices import get_vix

                v_val = get_vix()
                if v_val and v_val > 0:
                    vix_val = float(v_val)
            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        # Low VIX Regime Filter (canonical VIX_COMPRESSED_MAX):
        # Never fabricate a synthetic 14.0 baseline when live VIX is missing.
        from config.quant_policy import VIX_COMPRESSED_MAX

        is_low_vix = bool(vix_val is not None and vix_val < VIX_COMPRESSED_MAX)

        session = aae_facade().get_current_ist_session()

        is_test = (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        is_active_session = session.get("equity_nfo", False) or is_test

        found: list[AutoAlert] = []

        if targets is None:
            targets = self._get_prioritized_targets(max_targets=25)

        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(targets)

        eval_squeeze_targets: list[tuple[str, str, float, Any]] = []

        for sym in targets:
            try:
                exch = self._resolve_index_exchange(sym)

                lookup_sym = f"{exch}:{sym}" if ":" not in sym else sym

                q = (
                    (
                        quotes_map.get(lookup_sym)
                        or quotes_map.get(sym)
                        or quotes_map.get(sym.replace(".NS", ""))
                    )
                    if quotes_map
                    else None
                )

                ltp = (
                    float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
                    if q
                    else 0.0
                )

                if ltp <= 0:
                    ltp = get_ltp(lookup_sym) or 0.0

                if not ltp or ltp <= 0:
                    continue

                vwap_val = getattr(q, "vwap", None) if q else None
                is_sym_index = self._clean_sym(sym).upper() in aae_facade()._INDEX_SYMS_SET
                if (not vwap_val or vwap_val <= 0) and not is_sym_index:
                    from market.quotes import get_computed_vwap

                    vwap_val = get_computed_vwap(sym, exchange=exch)

                # Pre-filter optimization: For cash equities, if price is completely flat (< 0.20% change)

                # skip expensive multi-timeframe OHLCV fetching

                if exch == "NSE" and sym not in self._watched_indices:
                    chg = abs(getattr(q, "change_pct", 0.0) or 0.0) if q else 0.0

                    if q is not None and getattr(q, "change_pct", None) is not None and chg < 0.20:
                        continue

                eval_squeeze_targets.append((sym, exch, ltp, vwap_val))

            except Exception as e_sq_pre:
                logger.debug(f"[AutoAlertEngine] Squeeze pre-filter error for {sym}: {e_sq_pre}")

        def _eval_squeeze_sym(item):

            sym, exch, ltp, vwap_val = item

            local_sq_alerts: list[AutoAlert] = []

            try:
                # 1. First priority: Check 15-minute intraday squeeze (Active market session only)

                if is_active_session:
                    try:
                        df_15m = self._get_cycle_ohlcv(
                            sym,
                            exch,
                            interval="15m",
                            ohlcv_map=ohlcv_map,
                            days=5,
                            min_bars=20,
                            is_test_env=is_test,
                        )

                        if df_15m is not None and len(df_15m) >= 20:
                            alert_15m = aae_facade().detect_squeeze_breakout(
                                sym, df_15m, ltp, timeframe="15m", vwap=vwap_val
                            )

                            if alert_15m:
                                # Low-VIX filter on intraday squeezes

                                rvol_15m = (alert_15m.metrics or {}).get("rvol", 1.0)
                                req_rvol = 1.8 if is_low_vix else 1.2
                                try:
                                    from engine.market_dynamics_governor import (
                                        get_market_dynamics_governor,
                                    )

                                    sq_calib = get_market_dynamics_governor().get_calibration(sym)
                                    req_rvol = max(req_rvol, sq_calib.min_required_rvol)
                                except Exception as e_calib:
                                    logger.debug(
                                        f"[AutoAlertEngine] Squeeze governor calibration notice: {e_calib}"
                                    )

                                if is_low_vix and (
                                    rvol_15m < req_rvol or alert_15m.confidence < 85
                                ):
                                    pass

                                else:
                                    alert_15m.exchange = exch

                                    local_sq_alerts.append(alert_15m)

                                    return local_sq_alerts

                    except Exception as e_suppressed:
                        logger.debug(
                            f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                        )

                # 2. Daily macro squeeze check (Suppressed in Low-VIX regime to eliminate false breakouts)

                if not is_low_vix:
                    df = self._get_cycle_ohlcv(
                        sym,
                        exch,
                        interval="day",
                        ohlcv_map=ohlcv_map,
                        days=60,
                        min_bars=25,
                        is_test_env=is_test,
                    )

                    if df is not None and len(df) >= 25:
                        alert = aae_facade().detect_squeeze_breakout(
                            sym, df, ltp, timeframe="day", vwap=vwap_val
                        )

                        if alert:
                            alert.exchange = exch

                            local_sq_alerts.append(alert)

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Squeeze scan error for {sym}: {e}")

            return local_sq_alerts

        if eval_squeeze_targets:
            is_testing = (
                os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            )

            idx_sq = [t for t in eval_squeeze_targets if t[0] in self._watched_indices]

            stk_sq = [t for t in eval_squeeze_targets if t[0] not in self._watched_indices]

            if not is_testing and len(stk_sq) > 10:

                def _sq_rank(item):

                    s_name = item[0]

                    q = quotes_map.get(s_name) if quotes_map else None

                    c_pct = abs(float(getattr(q, "change_pct", 0.0) or 0.0)) if q else 0.0

                    vol = float(getattr(q, "volume", 0.0) or 0.0) if q else 0.0

                    return c_pct * 5.0 + min(10.0, vol / 500000.0)

                stk_sq.sort(key=_sq_rank, reverse=True)

                eval_squeeze_targets = idx_sq + stk_sq[:10]

            sq_batches = self._map_nonblocking(
                eval_squeeze_targets,
                _eval_squeeze_sym,
                max_workers=12,
                timeout_sec=14.0,
                label="Squeeze breakout pool",
            )
            for sq_alerts in sq_batches:
                for a in sq_alerts or []:
                    if self.record_alert(a):
                        found.append(a)

        return found

    @discovery_desk("CASH")
    def scan_circuits(self, quotes_map: Optional[dict[str, Any]] = None) -> list[AutoAlert]:
        """Scans watched equities for Upper Circuit proximity."""

        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(self.watched_equities)

        found: list[AutoAlert] = []

        for sym in self.watched_equities:
            try:
                q = quotes_map.get(f"NSE:{sym}") or quotes_map.get(sym)

                if not q:
                    continue

                ltp = float(getattr(q, "ltp", 0.0) or getattr(q, "last_price", 0.0) or 0.0)

                prev_close = float(getattr(q, "prev_close", 0.0) or getattr(q, "close", 0.0) or 0.0)

                if ltp > 0 and prev_close > 0:
                    alert = aae_facade().detect_circuit_proximity(sym, ltp, prev_close)

                    if alert and self.record_alert(alert):
                        found.append(alert)

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Circuit scan error for {sym}: {e}")

        return found

    def scan_pattern_coilings(self, quotes_map: Optional[dict[str, Any]] = None) -> list[AutoAlert]:
        """Scans watched universe for pre-blast pattern coiling matching learned archetypes.



        Optimized for 18s scanner SLA:

        - Bounded to top 40 liquid watched equities.

        - Reads quotes strictly from quotes_map or cache (zero blocking serial network calls).

        - Uses eod_cache batch load without synchronous per-symbol scraping fallbacks.

        - Enforces 6.0s execution timeout.

        """

        from engine.detectors.pattern_coiling import detect_learned_pattern_coiling

        target_universe = self._get_focused_equity_universe(
            quotes_map, bucket="coiling_near_pivot", cap=40
        )

        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(target_universe[:40])

        if len(target_universe) > 40:
            target_universe = self._rank_candidates_by_velocity(
                target_universe, quotes_map=quotes_map
            )[:40]

        found: list[AutoAlert] = []

        eval_coiling_targets: list[tuple[str, float]] = []

        for sym in target_universe:
            try:
                q = quotes_map.get(f"NSE:{sym}") or quotes_map.get(sym)

                ltp = (
                    float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
                    if q
                    else 0.0
                )

                if not ltp or ltp <= 0:
                    cached_q = getattr(self, "_last_quote_cache", {}).get(sym)

                    if cached_q:
                        ltp = float(
                            getattr(cached_q, "last_price", 0.0)
                            or getattr(cached_q, "ltp", 0.0)
                            or 0.0
                        )

                if not ltp or ltp <= 0:
                    continue

                eval_coiling_targets.append((sym, ltp))

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        eod_cache = {}

        try:
            from engine.eod_store import get_cached_ohlcv_batch

            target_syms = [s.upper() for s, _ in eval_coiling_targets]

            if target_syms:
                eod_cache = get_cached_ohlcv_batch(target_syms, days=60)

        except Exception as e_eod:
            logger.debug(f"[AutoAlertEngine] Batch EOD load error in pattern coiling: {e_eod}")

        def _eval_coiling_sym(item):

            sym, ltp = item

            try:
                df = eod_cache.get(sym.upper())
                if df is None or len(df) < 20:
                    return None

                return detect_learned_pattern_coiling(sym, df, ltp)

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Pattern coiling scan error for {sym}: {e}")

                return None

        if eval_coiling_targets:
            coiling_results = self._map_nonblocking(
                eval_coiling_targets,
                _eval_coiling_sym,
                max_workers=8,
                timeout_sec=6.0,
                label="Pattern coiling",
            )
            record_deadline = aae_facade().time.monotonic() + 10.0
            for idx_c, alert in enumerate(coiling_results):
                if idx_c > 0 and aae_facade().time.monotonic() >= record_deadline:
                    logger.debug(
                        f"[AutoAlertEngine] Pattern coiling recording budget (10s) reached after {idx_c}/{len(coiling_results)} alerts."
                    )
                    break
                if alert and self.record_alert(alert):
                    found.append(alert)

        return found
