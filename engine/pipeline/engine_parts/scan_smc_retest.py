"""
engine/pipeline/engine_parts/scan_smc_retest.py — SMC orderblock, breakout retest, reversals & chart pattern facades.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Optional

from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanSmcRetestMixin:
    def scan_smc_orderblock_retests(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """Scans liquid equity universe for price retesting unmitigated institutional Order Blocks.



        Uses analysis.market_structure Order Block engine with:

        - Tier-1 / Tier-2 quality gate

        - Sub-ATR stop-loss (0.20*ATR beyond OB edge)

        - Structural R:R floor >= 1.5R on T1, >= 3.0R on T2

        - RVOL quiet-absorption confirmation (<1.8x — filters out panic selling into OB)

        - Bounded concurrent execution (max_workers=6) for sub-second cycle time.



        Runs against top 40 liquid watched equities.

        """

        from engine.detectors.smc_orderblock_retest import detect_smc_orderblock_retest

        from engine.alert_identity import canonical_alert_symbol
        from engine.eod_store import get_cached_ohlcv_batch

        from engine.alert_preferences import alert_preferences

        fno_index_allowed = alert_preferences.is_segment_allowed("FNO_INDEX")
        fno_stock_allowed = alert_preferences.is_segment_allowed("FNO_STOCK")

        if targets is not None:
            targets = list(targets)
        else:
            targets = []
            if fno_index_allowed:
                for idx_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"):
                    if idx_sym not in targets:
                        targets.append(idx_sym)
            if fno_stock_allowed:
                ranked_eq = self._get_focused_equity_universe(
                    quotes_map, bucket="intraday_movers", cap=20
                )
                for eq_sym in ranked_eq:
                    if eq_sym not in targets:
                        targets.append(eq_sym)
            elif not fno_index_allowed:
                targets = self._get_focused_equity_universe(
                    quotes_map, bucket="intraday_movers", cap=20
                )

        clean_targets = [canonical_alert_symbol(s) for s in targets]
        eod_cache: dict[str, Any] = {}
        try:
            eod_cache = get_cached_ohlcv_batch(clean_targets, days=250)
        except Exception as e_eod:
            logger.debug(f"[AutoAlertEngine] Batch EOD load error in SMC OB retest: {e_eod}")

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        def _evaluate_sym(sym: str) -> list[AutoAlert]:
            try:
                clean = canonical_alert_symbol(sym)
                exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
                ltp = 0.0

                if quotes_map:
                    q = (
                        quotes_map.get(f"{exch}:{clean}")
                        or quotes_map.get(f"NSE:{clean}")
                        or quotes_map.get(clean)
                        or quotes_map.get(f"NSE:{sym}")
                        or quotes_map.get(sym)
                    )

                    if q and hasattr(q, "last_price") and q.last_price > 0:
                        ltp = float(q.last_price)

                if ltp <= 0 and not is_test_env:
                    try:
                        from market.quotes import get_ltp

                        fetched = get_ltp(f"{exch}:{clean}")
                        if fetched and float(fetched) > 0:
                            ltp = float(fetched)
                    except Exception as e_ltp:
                        logger.debug(f"[AutoAlertEngine] SMC fallback LTP fetch skipped: {e_ltp}")

                # 1. Try Intraday 15m first during active market hours (CycleContext -> shared cache)
                df_15m = self._get_cycle_ohlcv(
                    clean,
                    exch,
                    interval="15m",
                    ohlcv_map=ohlcv_map,
                    days=5,
                    min_bars=15,
                    is_test_env=is_test_env,
                    allow_test_rest_fallback=False,
                )

                def _calc_bar_rvol(bars: Any) -> Optional[float]:
                    try:
                        if bars is None or len(bars) < 5:
                            return None
                        v_col = (
                            "volume"
                            if "volume" in bars.columns
                            else ("Volume" if "Volume" in bars.columns else None)
                        )
                        if v_col is None:
                            return None
                        vols = bars[v_col].astype(float)
                        cur_v = float(vols.iloc[-1])
                        avg_v = (
                            float(vols.iloc[-21:-1].mean())
                            if len(vols) >= 6
                            else float(vols.iloc[:-1].mean())
                        )
                        if cur_v > 0 and avg_v > 0:
                            return round(cur_v / avg_v, 2)
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                        )
                    return None

                if df_15m is not None and len(df_15m) >= 15:
                    alerts_15m = detect_smc_orderblock_retest(
                        symbol=sym,
                        df=df_15m,
                        ltp=ltp,
                        exchange=exch,
                        rvol=_calc_bar_rvol(df_15m),
                        timeframe="15m",
                    )
                    if alerts_15m:
                        return alerts_15m

                # 2. Fall back to Daily EOD Order Blocks
                df = self._resolve_daily_fallback_df(
                    clean,
                    sym,
                    exch,
                    eod_cache=eod_cache,
                    ohlcv_map=ohlcv_map,
                    days=250,
                    min_bars=20,
                    is_test_env=is_test_env,
                )

                return detect_smc_orderblock_retest(
                    symbol=sym,
                    df=df,
                    ltp=ltp,
                    exchange=exch,
                    rvol=_calc_bar_rvol(df),
                    timeframe="day",
                )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] SMC OB retest error on {sym}: {e}")

                return []

        return self._run_nonblocking_symbol_pool(
            targets,
            _evaluate_sym,
            timeout_sec=12.0,
            label="SMC OB retest",
            max_workers=8,
        )

    def scan_breakout_retests(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """
        Scans liquid index derivatives and active equities for institutional
        Breakout-Retest and Asymmetric Continuation setups (4-stage protocol).
        """
        from engine.detectors.breakout_retest import detect_breakout_retest_setups
        from engine.alert_identity import canonical_alert_symbol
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

        clean_targets = [canonical_alert_symbol(s) for s in targets]
        eod_cache: dict[str, Any] = {}
        try:
            eod_cache = get_cached_ohlcv_batch(clean_targets, days=60)
        except Exception as e_eod:
            logger.debug(f"[AutoAlertEngine] Batch EOD load error in breakout retest: {e_eod}")

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        def _eval_sym(sym: str) -> list[AutoAlert]:
            if not self._pool_has_budget(1.0):
                return []
            try:
                clean = canonical_alert_symbol(sym)
                exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
                ltp = self.resolve_quote_ltp(clean, quotes_map=quotes_map)

                # 1. Try Intraday 15m first during active market hours (CycleContext -> shared cache)
                df_15m = self._get_cycle_ohlcv(
                    clean,
                    exch,
                    interval="15m",
                    ohlcv_map=ohlcv_map,
                    days=5,
                    min_bars=15,
                    is_test_env=is_test_env,
                    allow_test_rest_fallback=False,
                )

                def _calc_bar_rvol(bars: Any) -> Optional[float]:
                    try:
                        if bars is None or len(bars) < 5:
                            return None
                        v_col = (
                            "volume"
                            if "volume" in bars.columns
                            else ("Volume" if "Volume" in bars.columns else None)
                        )
                        if v_col is None:
                            return None
                        vols = bars[v_col].astype(float)
                        cur_v = float(vols.iloc[-1])
                        avg_v = (
                            float(vols.iloc[-21:-1].mean())
                            if len(vols) >= 6
                            else float(vols.iloc[:-1].mean())
                        )
                        if cur_v > 0 and avg_v > 0:
                            return round(cur_v / avg_v, 2)
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                        )
                    return None

                if df_15m is not None and len(df_15m) >= 15:
                    alerts_15m = detect_breakout_retest_setups(
                        symbol=sym,
                        df=df_15m,
                        ltp=ltp,
                        exchange=exch,
                        rvol=_calc_bar_rvol(df_15m),
                        timeframe="15m",
                        quotes_map=quotes_map,
                    )
                    if alerts_15m:
                        return alerts_15m

                # 2. Fall back to Daily EOD bars
                df = self._resolve_daily_fallback_df(
                    clean,
                    sym,
                    exch,
                    eod_cache=eod_cache,
                    ohlcv_map=ohlcv_map,
                    days=60,
                    min_bars=20,
                    is_test_env=is_test_env,
                )

                return detect_breakout_retest_setups(
                    symbol=sym,
                    df=df,
                    ltp=ltp,
                    exchange=exch,
                    rvol=_calc_bar_rvol(df),
                    timeframe="day",
                    quotes_map=quotes_map,
                )
            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Breakout retest error on {sym}: {e}")
                return []

        return self._run_nonblocking_symbol_pool(
            targets,
            _eval_sym,
            timeout_sec=10.0,
            label="Breakout retest",
            max_workers=6,
        )

    def scan_institutional_reversals(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """
        Scans benchmark indices and top liquid equities for 3-phase institutional reversals
        (Exhaustion -> Liquidity Sweep/Divergence -> Micro-CHoCH / Candlestick Confirmation).
        """
        from engine.detectors.institutional_reversal import detect_institutional_reversals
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
            logger.debug(
                f"[AutoAlertEngine] Batch EOD load error in institutional reversal: {e_eod}"
            )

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

                # 1. Try Intraday 15m first (single-flight shared cache)
                df_15m = self._get_shared_intraday_df(
                    clean, exch, interval="15m", days=5, min_bars=15, is_test_env=is_test_env
                )

                if df_15m is not None and len(df_15m) >= 15:
                    alerts_15m = detect_institutional_reversals(
                        symbol=sym,
                        df=df_15m,
                        ltp=ltp,
                        exchange=exch,
                        timeframe="15m",
                        quotes_map=quotes_map,
                    )
                    if alerts_15m:
                        return alerts_15m

                # 2. Fall back to Daily EOD bars
                df = self._resolve_daily_fallback_df(
                    clean,
                    sym,
                    exch,
                    eod_cache=eod_cache,
                    ohlcv_map=ohlcv_map,
                    days=60,
                    min_bars=20,
                    is_test_env=is_test_env,
                )

                return detect_institutional_reversals(
                    symbol=sym,
                    df=df,
                    ltp=ltp,
                    exchange=exch,
                    timeframe="day",
                    quotes_map=quotes_map,
                )
            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Institutional reversal error on {sym}: {e}")
                return []

        return self._run_nonblocking_symbol_pool(
            targets,
            _eval_sym,
            timeout_sec=12.0,
            label="Institutional reversal",
            max_workers=6,
        )

    def scan_chart_pattern_setups(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """
        Scans benchmark indices and top liquid equities for classical and geometric chart patterns
        (Double Bottom W, Double Top M, Inverse H&S, H&S, High-Tight Bull/Bear Flags, Triangles).
        """
        from engine.detectors.chart_pattern_detector import detect_chart_pattern_setups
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
            logger.debug(f"[AutoAlertEngine] Batch EOD load error in chart patterns: {e_eod}")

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

                # 1. Try Intraday 15m first (single-flight shared cache)
                df_15m = self._get_shared_intraday_df(
                    clean, exch, interval="15m", days=5, min_bars=15, is_test_env=is_test_env
                )

                if df_15m is not None and len(df_15m) >= 15:
                    alerts_15m = detect_chart_pattern_setups(
                        symbol=sym,
                        df=df_15m,
                        ltp=ltp,
                        exchange=exch,
                        timeframe="15m",
                        quotes_map=quotes_map,
                    )
                    if alerts_15m:
                        return alerts_15m

                # 2. Fall back to Daily EOD bars
                df = self._resolve_daily_fallback_df(
                    clean,
                    sym,
                    exch,
                    eod_cache=eod_cache,
                    ohlcv_map=ohlcv_map,
                    days=60,
                    min_bars=20,
                    is_test_env=is_test_env,
                )

                return detect_chart_pattern_setups(
                    symbol=sym,
                    df=df,
                    ltp=ltp,
                    exchange=exch,
                    timeframe="day",
                    quotes_map=quotes_map,
                )
            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Chart pattern setup error on {sym}: {e}")
                return []

        return self._run_nonblocking_symbol_pool(
            targets,
            _eval_sym,
            timeout_sec=10.0,
            label="Chart pattern setups",
            max_workers=8,
        )
