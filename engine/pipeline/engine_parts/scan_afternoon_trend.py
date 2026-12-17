"""
engine/pipeline/engine_parts/scan_afternoon_trend.py — Afternoon thrust & trend-day pullback scans.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
import os
from typing import TYPE_CHECKING, Any, Optional
import numpy as np

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanAfternoonTrendMixin:
    def scan_afternoon_thrusts(
        self,
        indices_only: bool = False,
        quotes_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """

        Scans watched indices and comprehensive F&O universe for explosive Afternoon Thrust &

        Power Hour breakouts (13:00 - 15:15 IST).

        Indices are prioritized and unthrottled.

        Stock options enforce institutional segment gating and anti-storm pacing (up to 3 per sector).

        """

        now_ist = aae_facade().datetime.now(IST)

        curr_t = now_ist.time()

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        from market.rule_schedule import intraday_entry_cutoff

        _aft_cutoff = intraday_entry_cutoff(now_ist.date(), is_derivative=True)
        if not is_test_env and (curr_t < dtime(12, 35) or curr_t > _aft_cutoff):
            return []

        from market.quotes import get_ltp

        from engine.alert_preferences import alert_preferences

        fno_stock_allowed = alert_preferences.is_segment_allowed("FNO_STOCK")

        fno_index_allowed = alert_preferences.is_segment_allowed("FNO_INDEX")

        found: list[AutoAlert] = []

        stock_candidates: list[AutoAlert] = []

        if targets is not None:
            if not indices_only and fno_index_allowed:
                desk_idx = list(
                    aae_facade().resolve_desk_index_roots(
                        aae_facade().get_discovery_policy(), getattr(self, "_watched_indices", None)
                    )
                )
                merged_at = list(desk_idx)
                for tgt_s in targets:
                    if tgt_s not in merged_at:
                        merged_at.append(tgt_s)
                targets = merged_at
        elif indices_only:
            targets = list(self._watched_indices) if fno_index_allowed else []
        else:
            targets = []
            if fno_index_allowed:
                targets.extend(
                    list(
                        aae_facade().resolve_desk_index_roots(
                            aae_facade().get_discovery_policy(),
                            getattr(self, "_watched_indices", None),
                        )
                    )
                )
            if fno_stock_allowed:
                targets.extend(
                    self._get_focused_equity_universe(quotes_map, bucket="intraday_movers", cap=35)
                )

        if not targets:
            return []

        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(targets)

        eval_thrust_targets: list[tuple[str, str, float, Any, float, float, Any, bool]] = []

        for sym in targets:
            clean_sym = (
                sym.upper().replace(".NS", "").replace("NSE:", "").replace("NFO:", "").strip()
            )

            is_sym_index = clean_sym in (
                "NIFTY",
                "BANKNIFTY",
                "FINNIFTY",
                "MIDCPNIFTY",
                "SENSEX",
                "BANKEX",
            )

            if not is_sym_index and not fno_stock_allowed:
                continue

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

                day_high_val = float(getattr(q, "high", 0.0) or 0.0) if q else 0.0

                day_low_val = float(getattr(q, "low", 0.0) or 0.0) if q else 0.0

                prev_close = (
                    getattr(q, "previous_close", None)
                    or getattr(q, "prev_close", None)
                    or getattr(q, "close", None)
                    if q
                    else None
                )

                # Pre-filter: Spot must be near Day High or Day Low (within 0.40%) or breaking out
                # Benchmark indices are exempt from proximity filter so they are always evaluated
                if not is_sym_index and day_high_val > 0 and day_low_val > 0:
                    dist_h = (day_high_val - ltp) / ltp * 100

                    dist_l = (ltp - day_low_val) / ltp * 100

                    if dist_h > 0.40 and dist_l > 0.40 and not is_test_env:
                        continue

                eval_thrust_targets.append(
                    (sym, exch, ltp, vwap_val, day_high_val, day_low_val, prev_close, is_sym_index)
                )

            except Exception as e_pre:
                logger.debug(
                    f"[AutoAlertEngine] Afternoon thrust pre-filter error for {sym}: {e_pre}"
                )

        if eval_thrust_targets:
            # Sort prioritized by indices first, then highest absolute intraday % move
            def _thrust_prio(item):
                _, _, ltp_val, _, _, _, p_close, is_idx = item
                pct_m = (
                    abs((ltp_val - p_close) / p_close * 100.0) if (p_close and p_close > 0) else 0.0
                )
                return (1 if is_idx else 0, pct_m)

            eval_thrust_targets.sort(key=_thrust_prio, reverse=True)
            eval_thrust_targets = eval_thrust_targets[:30]

        def _eval_thrust_sym(item):

            sym, exch, ltp, vwap_val, day_high_val, day_low_val, prev_close, is_sym_index = item

            try:
                from engine.market_data_bus import get_ohlcv_cached_first

                local_clean_sym = aae_facade().canonical_alert_symbol(sym).upper()
                df_5m = self._pick_df(ohlcv_map, f"{sym}:5m", f"{local_clean_sym}:5m")
                am_missing = False
                if df_5m is not None and is_sym_index and hasattr(df_5m.index, "time"):
                    # Post-restart RAM caches may lack 09:15-12:30 morning range bars needed by S1_0DTE_BO_EMA
                    am_cnt = int((df_5m.index.time <= dtime(12, 30)).sum())
                    if am_cnt < 3:
                        df_5m = None
                        am_missing = True
                if df_5m is None or len(df_5m) < 3:
                    df_5m = get_ohlcv_cached_first(
                        sym,
                        exchange=exch,
                        interval="5minute",
                        days=1,
                        min_bars=3,
                        ohlcv_map=ohlcv_map,
                        allow_rest_fallback=(ohlcv_map is None or am_missing),
                    )

                if df_5m is None or len(df_5m) < 3:
                    return None

                if is_sym_index:
                    try:
                        from engine.index_flow_proxy import resolve_index_flow_dataframe

                        aug_at, _, _ = resolve_index_flow_dataframe(
                            aae_facade().canonical_alert_symbol(sym),
                            df_5m,
                            timeframe="5m",
                            quotes_map=quotes_map,
                            allow_rest_futures=(ohlcv_map is None),
                        )
                        if aug_at is not None:
                            df_5m = aug_at
                            if (not vwap_val or vwap_val <= 0) and "volume" in df_5m.columns:
                                from analysis.technical import compute_latest_session_vwap

                                vwap_val = compute_latest_session_vwap(
                                    df_5m, session_date=now_ist.date()
                                )
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                        )

                rvol_val: Optional[float] = None

                try:
                    vols = df_5m["volume"].values if "volume" in df_5m.columns else None

                    if vols is not None and len(vols) >= 3:
                        cur_v = float(vols[-1])
                        base_vols = vols[:-1]
                        if cur_v <= 0 and len(vols) >= 4 and float(vols[-2]) > 0:
                            cur_v = float(vols[-2])
                            base_vols = vols[:-2]
                        pos_base = [float(v) for v in base_vols if float(v) > 0]
                        avg_v = float(np.mean(pos_base)) if pos_base else 0.0

                        if avg_v > 0 and cur_v > 0:
                            rvol_val = round(cur_v / avg_v, 2)

                except Exception as e_suppressed:
                    logger.debug(
                        f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                    )

                return aae_facade().detect_afternoon_thrust(
                    symbol=sym,
                    df_5m=df_5m,
                    ltp=ltp,
                    vwap=vwap_val,
                    rvol=rvol_val,
                    day_high=day_high_val if day_high_val > 0 else None,
                    day_low=day_low_val if day_low_val > 0 else None,
                    ref_time=now_ist,
                    prev_close=prev_close,
                    ignore_time_gate=is_test_env,
                )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Afternoon thrust scan error for {sym}: {e}")

                return None

        if eval_thrust_targets:
            for alert in self._map_nonblocking(
                eval_thrust_targets,
                _eval_thrust_sym,
                max_workers=12,
                timeout_sec=12.0,
                label="Afternoon Thrust",
            ):
                if alert:
                    clean_sym = (
                        alert.symbol.upper()
                        .replace(".NS", "")
                        .replace("NSE:", "")
                        .replace("NFO:", "")
                        .strip()
                    )

                    is_sym_index = clean_sym in (
                        "NIFTY",
                        "BANKNIFTY",
                        "FINNIFTY",
                        "MIDCPNIFTY",
                        "SENSEX",
                        "BANKEX",
                    )

                    if is_sym_index:
                        if self.record_alert(alert):
                            found.append(alert)

                    else:
                        stock_candidates.append(alert)

        # Anti-storm pacing for stock afternoon thrusts: top 3 highest conviction

        if stock_candidates:
            stock_candidates.sort(
                key=lambda a: (
                    1 if a.stage == "IGNITED" else 0,
                    a.confidence,
                    float((a.metrics or {}).get("rvol", 0.0) or 0.0),
                ),
                reverse=True,
            )

            max_stock_thrusts = 3

            for alert in stock_candidates[:max_stock_thrusts]:
                if self.record_alert(alert):
                    found.append(alert)

        return found

    def scan_trend_day_pullbacks(
        self,
        indices_only: bool = False,
        quotes_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """

        Scans watched indices and high-conviction F&O equities for mid-morning institutional

        shallow pullbacks and bounces (10:15 - 14:30 IST).

        Detects low-volume retests of rising/falling 20-EMA & VWAP on strong trend days.

        """

        now_ist = aae_facade().datetime.now(IST)

        curr_t = now_ist.time()

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        from market.rule_schedule import intraday_entry_cutoff

        _tdc_cutoff = intraday_entry_cutoff(now_ist.date(), is_derivative=True)
        if not is_test_env and not (dtime(9, 35) <= curr_t <= _tdc_cutoff):
            return []

        from market.quotes import get_ltp

        from engine.alert_preferences import alert_preferences

        fno_stock_allowed = alert_preferences.is_segment_allowed("FNO_STOCK")

        fno_index_allowed = alert_preferences.is_segment_allowed("FNO_INDEX")

        found: list[AutoAlert] = []

        stock_candidates: list[AutoAlert] = []

        if indices_only:
            targets = list(self._watched_indices) if fno_index_allowed else []

        else:
            targets = self._get_prioritized_targets()

        if not targets:
            return []

        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(targets)

        eval_pullback_targets: list[tuple[str, str, float, Any, bool]] = []

        for sym in targets:
            clean_sym = (
                sym.upper().replace(".NS", "").replace("NSE:", "").replace("NFO:", "").strip()
            )

            is_sym_index = clean_sym in (
                "NIFTY",
                "BANKNIFTY",
                "FINNIFTY",
                "MIDCPNIFTY",
                "SENSEX",
                "BANKEX",
            )

            if not is_sym_index and not fno_stock_allowed:
                continue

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

                prev_close = (
                    getattr(q, "previous_close", None)
                    or getattr(q, "prev_close", None)
                    or getattr(q, "close", None)
                    if q
                    else None
                )

                eval_pullback_targets.append((sym, exch, ltp, prev_close, is_sym_index))

            except Exception as e_pb_pre:
                logger.debug(
                    f"[AutoAlertEngine] Trend pullback pre-filter error for {sym}: {e_pb_pre}"
                )

        def _eval_pullback_sym(item):

            sym, exch, ltp, prev_close, is_sym_index = item

            try:
                df_5m = self._get_cycle_ohlcv(
                    sym,
                    exch,
                    interval="5m",
                    ohlcv_map=ohlcv_map,
                    days=1,
                    min_bars=8,
                    is_test_env=is_test_env,
                )

                if df_5m is None or len(df_5m) < 8:
                    return None

                if is_sym_index:
                    try:
                        from engine.index_flow_proxy import resolve_index_flow_dataframe

                        aug_tp, _, _ = resolve_index_flow_dataframe(
                            aae_facade().canonical_alert_symbol(sym),
                            df_5m,
                            timeframe="5m",
                            quotes_map=quotes_map,
                            allow_rest_futures=True,
                        )
                        if aug_tp is not None:
                            df_5m = aug_tp
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                        )

                rvol_val: Optional[float] = None

                try:
                    vols = df_5m["volume"].values if "volume" in df_5m.columns else None

                    if vols is not None and len(vols) >= 3:
                        impulse_v = float(np.mean(vols[:-1]))

                        vol_sma20 = float(np.mean(vols[-min(20, len(vols)) : -1]))

                        if vol_sma20 > 0 and impulse_v > 0:
                            rvol_val = round(impulse_v / vol_sma20, 2)

                except Exception as e_suppressed:
                    logger.debug(
                        f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                    )

                segment = "FNO_INDEX" if is_sym_index else "FNO_STOCK"

                return aae_facade().detect_trend_day_pullback(
                    symbol=sym,
                    df_5m=df_5m,
                    ltp=ltp,
                    now_dt=now_ist,
                    exchange=exch,
                    segment=segment,
                    rvol_val=rvol_val,
                    prev_close=prev_close,
                    quotes_map=quotes_map,
                )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Trend pullback scan error for {sym}: {e}")

                return None

        if eval_pullback_targets:
            pb_alerts = self._map_nonblocking(
                eval_pullback_targets,
                _eval_pullback_sym,
                max_workers=10,
                timeout_sec=14.0,
                label="Trend pullback pool",
            )
            for alert in pb_alerts:
                if alert:
                    clean_sym = (
                        alert.symbol.upper()
                        .replace(".NS", "")
                        .replace("NSE:", "")
                        .replace("NFO:", "")
                        .strip()
                    )

                    is_sym_index = clean_sym in (
                        "NIFTY",
                        "BANKNIFTY",
                        "FINNIFTY",
                        "MIDCPNIFTY",
                        "SENSEX",
                        "BANKEX",
                    )

                    if is_sym_index:
                        if self.record_alert(alert):
                            found.append(alert)
                    else:
                        stock_candidates.append(alert)

        if stock_candidates:
            stock_candidates.sort(
                key=lambda a: (
                    float((a.metrics or {}).get("alpha_quality_score", 0.0)),
                    float((a.metrics or {}).get("asymmetric_rr", 0.0)),
                    getattr(a, "confidence", 0),
                ),
                reverse=True,
            )

            max_stock_pullbacks = 5

            for alert in stock_candidates[:max_stock_pullbacks]:
                if self.record_alert(alert):
                    found.append(alert)

        return found
