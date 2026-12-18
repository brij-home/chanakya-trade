"""
engine/pipeline/engine_parts/scan_predator_orderflow.py — Predator liquidity sweeps, orderbook thrusts, IB & turtle soup.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    FNO_INDEX_ROOTS,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanPredatorOrderflowMixin:
    def scan_predator_liquidity_sweeps(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """Scans liquid benchmark indices and active equities for institutional
        Predator Liquidity Sweeps and Order Book Absorption Traps (Judas Swings).
        """
        from engine.detectors.liquidity_sweep import detect_predator_liquidity_sweep

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        found: list[AutoAlert] = []
        base_indices = list(aae_facade().DEFAULT_SCAN_INDEX_ROOTS)
        targets = self._select_staggered_focused(
            base_indices,
            quotes_map,
            counter_attr="_predator_rotation_step",
            bucket="intraday_movers",
            max_total_targets=15,
            anchor_count=5,
            max_pool_depth=45,
        )

        def _evaluate_sym(sym: str) -> Optional[AutoAlert]:

            try:
                exch = self.resolve_symbol_exchange(sym)
                ltp = 0.0

                vwap = None
                chg_pct = None

                if quotes_map:
                    q = quotes_map.get(f"{exch}:{sym}") or quotes_map.get(sym)

                    if q and hasattr(q, "last_price") and q.last_price > 0:
                        ltp = float(q.last_price)

                        vwap = getattr(q, "vwap", None)
                        chg_pct = getattr(q, "change_pct", None)

                df = self._get_cycle_ohlcv(
                    sym,
                    exch,
                    interval="5m",
                    ohlcv_map=ohlcv_map,
                    days=3,
                    min_bars=10,
                    is_test_env=is_test_env,
                )

                if df is None or len(df) < 10:
                    df = self._resolve_daily_fallback_df(
                        aae_facade().canonical_alert_symbol(sym),
                        sym,
                        exch,
                        ohlcv_map=ohlcv_map,
                        days=30,
                        min_bars=10,
                        is_test_env=is_test_env,
                    )

                if df is None or len(df) < 10:
                    return None

                return detect_predator_liquidity_sweep(
                    symbol=sym,
                    df=df,
                    ltp=ltp,
                    vwap=vwap,
                    exchange=exch,
                    change_pct=chg_pct,
                )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Predator sweep error on {sym}: {e}")

                return None

        pred_alerts = self._map_nonblocking(
            targets,
            _evaluate_sym,
            max_workers=6,
            timeout_sec=12.0,
            label="Predator sweep pool",
        )
        for alert in pred_alerts:
            if alert and self.record_alert(alert):
                found.append(alert)

        return found

    def scan_order_book_thrusts(
        self, quotes_map: Optional[dict[str, Any]] = None
    ) -> list[AutoAlert]:
        """

        Scans liquid index derivatives and active equities for institutional

        Microstructure Order Book Thrust & Iceberg Absorption setups.

        """

        from engine.detectors.order_book_thrust import detect_order_book_thrust

        from engine.detection_context import build_detection_context

        from market.fyers_tbt_manager import FyersTbtManager

        found: list[AutoAlert] = []

        mgr = FyersTbtManager()

        # Evaluate instruments currently in TBT priority pool plus top liquid universe

        tbt_slots = mgr.get_slot_allocation()

        subscribed_tbt = set(tbt_slots.get("subscribed", []))

        core_targets = list(subscribed_tbt) + [
            "NIFTY",
            "BANKNIFTY",
            "MIDCPNIFTY",
            "RELIANCE",
            "HDFCBANK",
            "ICICIBANK",
            "INFY",
            "TCS",
        ]

        # Deduplicate while preserving order

        seen = set()

        targets = []

        for s in core_targets:
            c = s.strip().upper()

            if c and c not in seen:
                seen.add(c)

                targets.append(c)

        def _evaluate_sym(sym: str) -> list[AutoAlert]:

            try:
                ltp = 0.0

                vwap = None
                exch = self.resolve_symbol_exchange(sym)

                if quotes_map:
                    q = (
                        quotes_map.get(f"{exch}:{sym}")
                        or quotes_map.get(sym)
                        or quotes_map.get(f"NSE:{sym}")
                    )

                    if q and hasattr(q, "last_price") and q.last_price > 0:
                        ltp = float(q.last_price)

                        vwap = getattr(q, "vwap", None)

                lookup_sym = sym
                depth = mgr.get_50_depth(lookup_sym)
                if (not depth or not depth.get("bids")) and sym in aae_facade()._INDEX_SYMS_SET:
                    try:
                        from market.instruments import get_tradable_futures_symbol

                        fut_sym = get_tradable_futures_symbol(sym)
                        if fut_sym:
                            lookup_sym = fut_sym
                            depth = mgr.get_50_depth(lookup_sym)
                    except Exception as e_fut_depth:
                        logger.debug(
                            f"[AutoAlertEngine] Futures depth lookup skipped for {sym}: {e_fut_depth}"
                        )

                if not depth or not depth.get("bids"):
                    return []

                if ltp <= 0 and depth.get("ltp"):
                    ltp = float(depth["ltp"])

                ctx = build_detection_context(
                    symbol=sym,
                    exchange=exch,
                    ltp=ltp,
                    vwap=vwap,
                    extra_metrics={"depth_50": depth},
                )

                return detect_order_book_thrust(ctx)

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Order book thrust error on {sym}: {e}")

                return []

        for alerts in self._map_nonblocking(
            targets,
            _evaluate_sym,
            max_workers=6,
            timeout_sec=10.0,
            label="Order book thrusts",
        ):
            for a in alerts or []:
                if a and self.record_alert(a):
                    found.append(a)

        return found

    def scan_order_flow_divergences(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """Scans benchmark indices and active F&O stocks for CVD divergence setups."""
        from engine.detection_context import build_detection_context
        from engine.detectors.order_flow import detect_order_flow_divergence
        from engine.market_data_bus import get_ohlcv_cached_first

        found: list[AutoAlert] = []
        policy_of = aae_facade().get_discovery_policy()
        base_indices = list(
            aae_facade().resolve_desk_index_roots(policy_of, aae_facade().DEFAULT_SCAN_INDEX_ROOTS)
        )
        if policy_of.allows("FNO_STOCK"):
            targets = self._select_staggered_focused(
                base_indices,
                quotes_map,
                counter_attr="_order_flow_rotation_step",
                bucket="derivatives_oi_leaders",
                max_total_targets=15,
                anchor_count=5,
                max_pool_depth=40,
            )
        else:
            targets = base_indices

        def _eval_of(sym: str) -> list[AutoAlert]:
            try:
                exch = self.resolve_symbol_exchange(sym)
                ltp = 0.0
                vwap = None
                if quotes_map:
                    q = quotes_map.get(f"{exch}:{sym}") or quotes_map.get(sym)
                    if q and hasattr(q, "last_price") and q.last_price > 0:
                        ltp = float(q.last_price)
                        vwap = getattr(q, "vwap", None)

                df = get_ohlcv_cached_first(
                    sym,
                    exchange=exch,
                    interval="5m",
                    days=3,
                    min_bars=12,
                    ohlcv_map=ohlcv_map,
                )
                if df is None or len(df) < 12:
                    return []
                if ltp <= 0:
                    ltp = float(df["close"].iloc[-1])

                ctx = build_detection_context(
                    symbol=sym,
                    exchange=exch,
                    ltp=ltp,
                    vwap=vwap,
                    candles_5m=df,
                )
                return detect_order_flow_divergence(ctx)
            except Exception as e_of:
                logger.debug(f"[AutoAlertEngine] Order flow divergence error on {sym}: {e_of}")
                return []

        for alerts in self._map_nonblocking(
            targets,
            _eval_of,
            max_workers=6,
            timeout_sec=10.0,
            label="Order flow divergences",
        ):
            for a in alerts or []:
                if a and self.record_alert(a):
                    found.append(a)

        return found

    def scan_initial_balance_setups(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        indices_only: bool = False,
    ) -> list[AutoAlert]:
        """

        Scans liquid indices and Tier-1 equities for Dalton Market Profile Initial Balance (IB)

        and Swing Failure Pattern (SFP / 2B Reversals) setups.

        """

        from engine.detectors.initial_balance import detect_initial_balance_setups

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        found: list[AutoAlert] = []
        policy_ib = aae_facade().get_discovery_policy()
        base_indices = list(
            aae_facade().resolve_desk_index_roots(policy_ib, aae_facade().DEFAULT_SCAN_INDEX_ROOTS)
        )
        if not indices_only and policy_ib.allows("FNO_STOCK"):
            all_targets = self._select_staggered_focused(
                base_indices,
                quotes_map,
                counter_attr="_ib_rotation_step",
                bucket="intraday_movers",
                max_total_targets=15,
                anchor_count=5,
                max_pool_depth=45,
            )
        else:
            all_targets = list(base_indices)
        idx_set_ib = set(base_indices)
        index_targets = [s for s in all_targets if self._clean_sym(s) in idx_set_ib]
        equity_targets = (
            []
            if indices_only
            else [s for s in all_targets if self._clean_sym(s) not in idx_set_ib][:10]
        )

        def _evaluate_sym(sym: str) -> list[AutoAlert]:
            try:
                from engine.detection_context import resolve_detector_daily_and_chain

                exch = self.resolve_symbol_exchange(sym)
                clean_ib = self._clean_sym(sym)
                ltp = self.resolve_quote_ltp(sym, quotes_map=quotes_map)
                df = self._get_cycle_ohlcv(
                    sym,
                    exch,
                    interval="5m",
                    ohlcv_map=ohlcv_map,
                    days=3,
                    min_bars=6,
                    is_test_env=is_test_env,
                )
                if df is None or len(df) < 6:
                    return []
                if ltp <= 0:
                    ltp = float(df["close"].iloc[-1])
                is_idx = clean_ib in idx_set_ib
                df_daily_ib, chain_ib = resolve_detector_daily_and_chain(
                    sym,
                    clean_ib,
                    exch,
                    is_idx=is_idx,
                    ohlcv_map=ohlcv_map,
                    chains_map=chains_map,
                )
                return detect_initial_balance_setups(
                    symbol=sym, spot=ltp, df_5m=df, chain=chain_ib, df_daily=df_daily_ib
                )
            except Exception as e:
                logger.warning(
                    f"[AutoAlertEngine] scan_initial_balance_setups error for {sym}: {e}"
                )
                return []

        # Run index lane first so GG4 S2_PM_PB_CR never starves behind equity chain fetches.
        if index_targets:
            for res in self._map_nonblocking(
                index_targets,
                _evaluate_sym,
                max_workers=min(4, max(1, len(index_targets))),
                timeout_sec=8.0,
                label="Initial balance index pool",
            ):
                if res:
                    found.extend(res)

        if equity_targets and (is_test_env or self._pool_has_budget(2.5)):
            ib_batches = self._map_nonblocking(
                equity_targets,
                _evaluate_sym,
                max_workers=4,
                timeout_sec=10.0,
                label="Initial balance pool",
            )
            for res in ib_batches:
                if res:
                    found.extend(res)

        from engine.pipeline.record_stages import record_candidates_with_budget

        return record_candidates_with_budget(
            self,
            [a for a in found if a],
            effective_timeout=10.0,
            label="Initial balance",
        )

    def scan_turtle_soup_sweeps(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """Scans liquid universe for 20-bar pivot liquidity sweeps (Turtle Soup)
        reversing false breakouts at Previous Day High / Low or swing pivots.
        """
        from engine.detectors.turtle_soup import detect_turtle_soup_sweep

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        found: list[AutoAlert] = []
        base_indices = list(aae_facade().DEFAULT_SCAN_INDEX_ROOTS)
        targets = self._select_staggered_focused(
            base_indices,
            quotes_map,
            counter_attr="_turtle_rotation_step",
            bucket="intraday_movers",
            max_total_targets=15,
            anchor_count=5,
            max_pool_depth=45,
        )

        def _evaluate_sym(sym: str) -> Optional[AutoAlert]:

            try:
                exch = self.resolve_symbol_exchange(sym)
                ltp = 0.0

                vwap = None
                chg_pct = None

                if quotes_map:
                    q = quotes_map.get(f"{exch}:{sym}") or quotes_map.get(sym)

                    if q and hasattr(q, "last_price") and q.last_price > 0:
                        ltp = float(q.last_price)

                        vwap = getattr(q, "vwap", None)
                        chg_pct = getattr(q, "change_pct", None)

                df = self._get_cycle_ohlcv(
                    sym,
                    exch,
                    interval="15m",
                    ohlcv_map=ohlcv_map,
                    days=5,
                    min_bars=15,
                    is_test_env=is_test_env,
                )

                if df is None or len(df) < 15:
                    df = self._resolve_daily_fallback_df(
                        aae_facade().canonical_alert_symbol(sym),
                        sym,
                        exch,
                        ohlcv_map=ohlcv_map,
                        days=30,
                        min_bars=15,
                        is_test_env=is_test_env,
                    )

                if df is None or len(df) < 15:
                    return None

                alert_ts = detect_turtle_soup_sweep(
                    symbol=sym,
                    df=df,
                    ltp=ltp,
                    vwap=vwap,
                    exchange=exch,
                    change_pct=chg_pct,
                )
                if alert_ts:
                    return alert_ts

                # ── Inversion Bridge: Turn Vetoes into Continuation Alpha ──
                # If counter-trend sweep was vetoed on a trending leader or loser,
                # evaluate for Trapped Liquidity Inversion (Bear Trap Short Squeeze / Bull Trap Liquidation)
                from engine.detectors.liquidity_inversion import detect_liquidity_inversion

                high_val = getattr(q, "high", None) if "q" in locals() and q else None
                low_val = getattr(q, "low", None) if "q" in locals() and q else None
                return detect_liquidity_inversion(
                    symbol=sym,
                    df=df,
                    ltp=ltp,
                    vwap=vwap,
                    change_pct=chg_pct,
                    day_high=high_val,
                    day_low=low_val,
                )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Turtle soup error on {sym}: {e}")

                return None

        pred_alerts = self._map_nonblocking(
            targets,
            _evaluate_sym,
            max_workers=6,
            timeout_sec=12.0,
            label="Predator sweep pool",
        )
        for alert in pred_alerts:
            if alert and self.record_alert(alert):
                found.append(alert)

        return found

    def resolve_quote_ltp(
        self,
        symbol: str,
        quotes_map: Optional[dict[str, Any]] = None,
        fallback_close: Optional[float] = None,
    ) -> float:
        """

        Universal single-source LTP resolver for scanner tasks (Invariants 10, 11 & 23).

        Enforces authentic data provenance hierarchy: quotes_map -> live quote gateway -> verified close.

        Returns 0.0 if no authentic price can be resolved (zero placeholder guarantee).

        """

        clean_sym = symbol.replace("NSE:", "").replace("BSE:", "").replace("MCX:", "").strip()

        sym_candidates = [
            symbol,
            clean_sym,
            f"NSE:{clean_sym}",
            f"BSE:{clean_sym}",
            *(
                [f"BSE:{clean_sym}-INDEX"]
                if clean_sym in ("SENSEX", "BANKEX")
                else ([f"NSE:{clean_sym}-INDEX"] if clean_sym in FNO_INDEX_ROOTS else [])
            ),
            *(["NSE:NIFTY50-INDEX"] if clean_sym == "NIFTY" else []),
            *(["NSE:NIFTYBANK-INDEX"] if clean_sym == "BANKNIFTY" else []),
        ]

        if quotes_map:
            for s in sym_candidates:
                q = quotes_map.get(s)

                if q and getattr(q, "last_price", 0) > 0:
                    return float(q.last_price)

        # Fallback to live quote gateway

        try:
            from market.quotes import get_ltp

            for s in sym_candidates:
                val = get_ltp(s)

                if val and val > 0:
                    return float(val)

        except Exception as e_ltp:
            logger.debug(f"[AutoAlertEngine] get_ltp resolution failed for {symbol}: {e_ltp}")

        # Fallback to verified historical close

        if fallback_close and fallback_close > 0:
            return float(fallback_close)

        return 0.0
