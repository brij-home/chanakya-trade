"""
engine/pipeline/engine_parts/scan_scalp_and_darvas.py — Strat scalps, Darvas boxes, and MTF OTE Stoch scalps.
"""

from __future__ import annotations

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


class EngineScanScalpDarvasMixin:
    def scan_strat_scalps(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """
        Scans benchmark indices and top liquid equities for institutional Strat 2-1-2 setups
        and Toby Crabel NR7 volatility compression scalps on 5m micro-timeframes.
        """
        from engine.detectors.strat_scalper import detect_strat_scalp_setups
        from engine.eod_store import get_cached_ohlcv_batch

        base_indices = list(aae_facade().DEFAULT_SCAN_INDEX_ROOTS)
        targets = self._select_early_mover_targets(
            quotes_map,
            base_targets=base_indices,
            max_total_targets=20,
            anchor_count=8,
            max_pool_depth=45,
            counter_attr="_scalp_cycle_counter",
        )

        clean_targets = [aae_facade().canonical_alert_symbol(s) for s in targets]
        eod_cache: dict[str, Any] = {}
        try:
            eod_cache = get_cached_ohlcv_batch(clean_targets, days=60)
        except Exception as e_eod:
            logger.debug(f"[AutoAlertEngine] Batch EOD load error in strat scalper: {e_eod}")

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        def _eval_sym(sym: str) -> list[AutoAlert]:
            if not self._pool_has_budget(1.0):
                return []
            try:
                clean = aae_facade().canonical_alert_symbol(sym)
                exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
                ltp = self.resolve_quote_ltp(clean, quotes_map=quotes_map)

                # 1. Try Intraday 5m first (CycleContext -> single-flight shared cache)
                df_5m = self._get_cycle_ohlcv(
                    clean,
                    exch,
                    interval="5m",
                    ohlcv_map=ohlcv_map,
                    days=3,
                    min_bars=10,
                    is_test_env=is_test_env,
                    allow_test_rest_fallback=False,
                )

                if df_5m is not None and len(df_5m) >= 10:
                    alerts_5m = detect_strat_scalp_setups(
                        symbol=sym,
                        df=df_5m,
                        ltp=ltp,
                        exchange=exch,
                        timeframe="5m",
                        quotes_map=quotes_map,
                    )
                    if alerts_5m:
                        return alerts_5m

                # 2. Fall back to Daily EOD bars
                df = self._resolve_daily_fallback_df(
                    clean,
                    sym,
                    exch,
                    eod_cache=eod_cache,
                    ohlcv_map=ohlcv_map,
                    days=30,
                    min_bars=15,
                    is_test_env=is_test_env,
                )

                return detect_strat_scalp_setups(
                    symbol=sym,
                    df=df,
                    ltp=ltp,
                    exchange=exch,
                    timeframe="day",
                    quotes_map=quotes_map,
                )
            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Strat scalp setup error on {sym}: {e}")
                return []

        return self._run_nonblocking_symbol_pool(
            targets,
            _eval_sym,
            timeout_sec=10.0,
            label="Strat scalper",
            max_workers=6,
        )

    def scan_darvas_boxes(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """Scans active F&O indices and liquid movers for causal symmetric Darvas Box setups."""
        from engine.detectors.darvas_box import detect_darvas_box_setups
        from engine.eod_store import get_cached_ohlcv_batch

        base_indices = list(aae_facade().DEFAULT_SCAN_INDEX_ROOTS)
        targets = self._select_early_mover_targets(
            quotes_map,
            base_targets=base_indices,
            max_total_targets=20,
            anchor_count=8,
            max_pool_depth=45,
            counter_attr="_darvas_cycle_counter",
        )
        clean_targets = [aae_facade().canonical_alert_symbol(s) for s in targets]
        eod_cache: dict[str, Any] = {}
        try:
            eod_cache = get_cached_ohlcv_batch(clean_targets, days=60)
        except Exception:
            eod_cache = {}

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        def _eval_sym(sym: str) -> list[AutoAlert]:
            if not self._pool_has_budget(1.0):
                return []
            try:
                clean = aae_facade().canonical_alert_symbol(sym)
                exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
                ltp = self.resolve_quote_ltp(clean, quotes_map=quotes_map)
                df_15m = self._get_cycle_ohlcv(
                    clean,
                    exch,
                    interval="15m",
                    ohlcv_map=ohlcv_map,
                    days=7,
                    min_bars=15,
                    is_test_env=is_test_env,
                    allow_test_rest_fallback=False,
                )
                if df_15m is not None and len(df_15m) >= 15:
                    alerts_15m = detect_darvas_box_setups(
                        clean,
                        df=df_15m,
                        ltp=ltp,
                        exchange=exch,
                        timeframe="15m",
                        quotes_map=quotes_map,
                    )
                    if alerts_15m:
                        return alerts_15m
                df_day = self._resolve_daily_fallback_df(
                    clean,
                    sym,
                    exch,
                    eod_cache=eod_cache,
                    ohlcv_map=ohlcv_map,
                    days=60,
                    min_bars=15,
                    is_test_env=is_test_env,
                )
                return detect_darvas_box_setups(
                    clean, df=df_day, ltp=ltp, exchange=exch, timeframe="day", quotes_map=quotes_map
                )
            except Exception as exc:
                logger.debug(f"[AutoAlertEngine] Darvas box error on {sym}: {exc}")
                return []

        return self._run_nonblocking_symbol_pool(
            targets,
            _eval_sym,
            timeout_sec=10.0,
            label="Darvas boxes",
            max_workers=6,
        )

    def scan_mtf_ote_stoch_scalps(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
    ) -> list[AutoAlert]:
        """Scan index F&O first, then liquid F&O stocks, for causal 1m/3m/5m OTE + StochRSI setups."""
        from config.discovery_policy import allows_context_symbol, get_discovery_policy
        from engine.alert_preferences import alert_preferences
        from engine.detectors.mtf_ote_stoch_scalp import detect_mtf_ote_stoch_scalps
        from engine.option_resolver import is_index_symbol
        from market.calendar import is_market_open

        is_test_env = (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        now_dt = aae_facade().datetime.now(IST)
        if not is_test_env and not is_market_open("FNO", ref_dt=now_dt):
            return []

        fno_index_allowed = alert_preferences.is_segment_allowed("FNO_INDEX")
        fno_stock_allowed = alert_preferences.is_segment_allowed("FNO_STOCK")
        if targets is not None:
            scan_targets = list(targets)
        else:
            scan_targets = []
            if fno_index_allowed:
                scan_targets.extend(
                    s
                    for s in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
                    if s in getattr(self, "_watched_indices", ())
                )
            if fno_stock_allowed and not get_discovery_policy().index_gg4_desk:
                eq_cands = self._get_focused_equity_universe(
                    quotes_map, bucket="intraday_movers", cap=12
                )
                for eq_sym in eq_cands:
                    if eq_sym not in scan_targets:
                        scan_targets.append(eq_sym)

        strict_fno = get_discovery_policy().fno_only

        def _eval_sym(sym: str) -> list[AutoAlert]:
            if not self._pool_has_budget(1.0):
                return []
            try:
                clean = aae_facade().canonical_alert_symbol(sym)
                exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
                if strict_fno and not allows_context_symbol(f"{exch}:{clean}"):
                    return []
                ltp = self.resolve_quote_ltp(clean, quotes_map=quotes_map)
                if ltp <= 0:
                    return []

                q_obj = (
                    (
                        quotes_map.get(f"{exch}:{clean}")
                        or quotes_map.get(f"NSE:{clean}")
                        or quotes_map.get(clean)
                    )
                    if quotes_map
                    else None
                )
                vwap_val = self._extract_quote_val(q_obj, "vwap", "average_price") if q_obj else 0.0
                dh_val = self._extract_quote_val(q_obj, "high") if q_obj else 0.0
                dl_val = self._extract_quote_val(q_obj, "low") if q_obj else 0.0

                df_1m = self._get_cycle_ohlcv(
                    clean,
                    exch,
                    interval="1m",
                    ohlcv_map=ohlcv_map,
                    days=3,
                    min_bars=18,
                    is_test_env=is_test_env,
                    allow_test_rest_fallback=False,
                )
                if df_1m is None or len(df_1m) < 18:
                    return []
                df_3m = self._get_cycle_ohlcv(
                    clean,
                    exch,
                    interval="3m",
                    ohlcv_map=ohlcv_map,
                    days=2,
                    min_bars=10,
                    is_test_env=is_test_env,
                    allow_test_rest_fallback=False,
                )
                df_5m = self._get_cycle_ohlcv(
                    clean,
                    exch,
                    interval="5m",
                    ohlcv_map=ohlcv_map,
                    days=3,
                    min_bars=10,
                    is_test_env=is_test_env,
                    allow_test_rest_fallback=False,
                )
                df_15m = self._get_cycle_ohlcv(
                    clean,
                    exch,
                    interval="15m",
                    ohlcv_map=ohlcv_map,
                    days=4,
                    min_bars=12,
                    is_test_env=is_test_env,
                    allow_test_rest_fallback=False,
                )

                # Basis-adjusted Index Futures volume & VWAP enrichment (spot index feeds have 0 volume/VWAP)
                if is_index_symbol(clean):
                    try:
                        from engine.index_flow_proxy import (
                            resolve_front_month_index_future,
                            resolve_index_flow_dataframe,
                        )

                        if "volume" not in df_1m.columns or float(df_1m["volume"].sum()) <= 0:
                            aug_1m, _, _ = resolve_index_flow_dataframe(
                                clean,
                                df_1m,
                                timeframe="1m",
                                quotes_map=quotes_map,
                                allow_rest_futures=False,
                            )
                            if aug_1m is not None:
                                df_1m = aug_1m
                        if df_5m is not None and (
                            "volume" not in df_5m.columns or float(df_5m["volume"].sum()) <= 0
                        ):
                            aug_5m, _, _ = resolve_index_flow_dataframe(
                                clean,
                                df_5m,
                                timeframe="5m",
                                quotes_map=quotes_map,
                                allow_rest_futures=False,
                            )
                            if aug_5m is not None:
                                df_5m = aug_5m
                        if vwap_val <= 0:
                            fut_sym = resolve_front_month_index_future(clean)
                            fq = (
                                (
                                    quotes_map.get(fut_sym)
                                    or quotes_map.get(f"NFO:{fut_sym}")
                                    or quotes_map.get(fut_sym.split(":")[-1])
                                )
                                if (quotes_map and fut_sym)
                                else None
                            )
                            if fq is not None:
                                f_vwap = self._extract_quote_val(fq, "vwap", "average_price")
                                f_ltp = self._extract_quote_val(fq, "last_price", "ltp")
                                if f_vwap > 0 and f_ltp > 0:
                                    vwap_val = round(f_vwap - (f_ltp - ltp), 2)
                    except Exception as exc_fut_vw:
                        logger.debug(
                            f"[AutoAlertEngine] Futures VWAP/volume overlay skipped for {clean}: {exc_fut_vw}"
                        )

                chain = None
                if is_index_symbol(clean):
                    try:
                        from engine.market_data_bus import get_chain_cached_first

                        chain = get_chain_cached_first(
                            clean, chains_map=chains_map, allow_rest_fallback=not is_test_env
                        )
                    except Exception as exc_ch:
                        logger.debug(
                            f"[AutoAlertEngine] MTF OTE option chain lookup skipped for {clean}: {exc_ch}"
                        )

                return detect_mtf_ote_stoch_scalps(
                    clean,
                    df_1m=df_1m,
                    df_3m=df_3m,
                    df_5m=df_5m,
                    df_15m=df_15m,
                    ltp=ltp,
                    exchange=exch,
                    vwap=vwap_val if vwap_val > 0 else None,
                    day_high=dh_val if dh_val > 0 else None,
                    day_low=dl_val if dl_val > 0 else None,
                    chain=chain,
                    quotes_map=quotes_map,
                    ref_time=now_dt,
                )
            except Exception as exc:
                logger.debug(f"[AutoAlertEngine] MTF OTE StochRSI error on {sym}: {exc}")
                return []

        return self._run_nonblocking_symbol_pool(
            scan_targets,
            _eval_sym,
            timeout_sec=10.0,
            label="MTF OTE StochRSI scalp",
            max_workers=6,
        )
