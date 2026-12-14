"""
engine/pipeline/engine_parts/scan_preopen_and_orb.py — Preopen bias & opening range breakout scans.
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


class EngineScanPreopenOrbMixin:
    def scan_preopen_bias(self) -> list[AutoAlert]:
        """Priority-0a: Pre-open GIFT Nifty directional bias scanner.



        Fires EARLY_WARNING CE/PE alerts at 09:05–09:14 IST based on GIFT Nifty

        premium/discount vs previous close. Gives traders a 5–10 minute head-start

        before the NSE opening bell (09:15 IST).



        Threshold: |gap| >= 0.30% triggers bias; >= 0.60% = STRONG signal.

        """

        from engine.alert_preferences import alert_preferences

        from engine.detectors.preopen_bias import detect_preopen_bias

        from market.options import get_options_chain

        if not alert_preferences.is_segment_allowed("FNO_INDEX"):
            return []

        now_dt = aae_facade().datetime.now(IST)

        is_preopen = now_dt.hour == 9 and 5 <= now_dt.minute <= 14

        is_test_runner = os.environ.get("CHANAKYA_TESTING") == "1" or bool(
            os.environ.get("PYTEST_CURRENT_TEST")
        )

        # Check and auto-trigger background model calibration if stale for today's session

        if is_preopen:
            try:
                from engine.calibration_runner import calibration_runner

                calibration_runner.auto_trigger_premarket_calibration()

            except Exception as e_cal:
                logger.debug(f"[AutoAlertEngine] Pre-market calibration auto-check: {e_cal}")

            try:
                from analysis.sector_rotation import (
                    get_directional_sector_constituents,
                    get_sector_rrg_matrix,
                )

                get_sector_rrg_matrix(use_cache=False)
                get_directional_sector_constituents()
                logger.info(
                    "[AutoAlertEngine] Pre-market Sector RRG Matrix & directional constituents pre-computed and cached."
                )
            except Exception as e_rrg_pre:
                logger.debug(f"[AutoAlertEngine] Pre-market RRG calculation notice: {e_rrg_pre}")

        if not is_preopen and not is_test_runner:
            return []

        found: list[AutoAlert] = []

        for sym in ("NIFTY", "BANKNIFTY"):
            try:
                from market.gift_nifty import get_gift_nifty

                from market.quotes import get_quote

                exch = self._resolve_index_exchange(sym)

                lookup_sym = f"{exch}:{sym}"

                # Fetch quote to get prev_close
                raw_q = get_quote(lookup_sym)
                q_obj = (
                    raw_q.get(lookup_sym) or raw_q.get(sym) if isinstance(raw_q, dict) else raw_q
                )
                prev_close = (
                    float(getattr(q_obj, "close", 0.0) or getattr(q_obj, "prev_close", 0.0) or 0.0)
                    if q_obj
                    else 0.0
                )
                gift_price = 0.0
                snap = get_gift_nifty(
                    nifty_spot=prev_close if sym == "NIFTY" else None,
                    allow_composite_fallback=True,
                )
                if snap and snap.ltp and snap.ltp > 0:
                    if sym == "NIFTY":
                        gift_price = snap.ltp
                    elif sym == "BANKNIFTY" and prev_close > 0:
                        # Implied BankNifty opening based on Gift Nifty % move
                        gift_price = prev_close * (1.0 + (snap.change_pct / 100.0))
                if gift_price <= 0 or prev_close <= 0:
                    continue
                from engine.detection_context import resolve_cycle_option_chain

                chain = resolve_cycle_option_chain(
                    sym,
                    get_options_chain_fn=get_options_chain,
                    is_idx=True,
                    allow_rest_on_miss=True,
                )
                alerts = detect_preopen_bias(
                    underlying=sym,
                    gift_futures_price=gift_price,
                    prev_close=prev_close,
                    chain=chain or [],
                )
                for a in alerts:
                    if self.record_alert(a):
                        found.append(a)
                        logger.info(f"[AutoAlertEngine] 🌅 Pre-Open Bias fired: {a.headline}")
            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Pre-open bias scan error for {sym}: {e}")

        # Single-Stock F&O Pre-Market Catalyst Scanner (09:08-09:14 IST)
        try:
            from engine.detectors.preopen_bias import detect_preopen_stock_catalyst
            from analysis.sector_rotation import (
                get_directional_sector_constituents,
                STOCK_SECTOR_MAP,
            )
            from market.daily_levels_store import daily_levels_store

            directional_constituents = get_directional_sector_constituents()
            bull_syms = directional_constituents.get("BULLISH", set())
            bear_syms = directional_constituents.get("BEARISH", set())

            watched_candidates = list(getattr(self, "watched_equities", []))
            if not watched_candidates:
                from analysis.universe import THEMATIC_PRESETS

                watched_candidates = THEMATIC_PRESETS.get("fno_universe", {}).get("symbols", [])[
                    :50
                ]

            pre_quotes = self._get_cycle_quotes(watched_candidates) or {}
            scored_candidates: list[tuple[float, str, float, float, Optional[str]]] = []

            for s_sym in watched_candidates:
                s_clean = s_sym.upper().replace(".NS", "").replace("NSE:", "").strip()
                dir_bias = (
                    "BULLISH"
                    if s_clean in bull_syms
                    else ("BEARISH" if s_clean in bear_syms else None)
                )

                q_obj = (
                    pre_quotes.get(f"NSE:{s_clean}")
                    or pre_quotes.get(s_clean)
                    or pre_quotes.get(s_sym)
                )
                preopen_px = 0.0
                prev_c = 0.0
                if q_obj:
                    preopen_px = float(
                        getattr(q_obj, "open", 0.0)
                        or getattr(q_obj, "last_price", 0.0)
                        or getattr(q_obj, "ltp", 0.0)
                        or 0.0
                    )
                    prev_c = float(
                        getattr(q_obj, "prev_close", 0.0) or getattr(q_obj, "close", 0.0) or 0.0
                    )
                else:
                    dl_level = daily_levels_store.get(s_clean)
                    if dl_level:
                        preopen_px = float(
                            getattr(dl_level, "preopen_price", 0.0)
                            or getattr(dl_level, "open", 0.0)
                            or 0.0
                        )
                        prev_c = float(
                            getattr(dl_level, "prev_close", 0.0)
                            or getattr(dl_level, "close", 0.0)
                            or 0.0
                        )

                if preopen_px > 0 and prev_c > 0:
                    g_pct = abs((preopen_px - prev_c) / prev_c * 100.0)
                    if g_pct >= 1.0:
                        scored_candidates.append((g_pct, s_clean, preopen_px, prev_c, dir_bias))

            # Rank by uncrossing gap magnitude and take top 10 most explosive pre-market candidates
            scored_candidates.sort(key=lambda x: x[0], reverse=True)
            for _, s_clean, preopen_px, prev_c, dir_bias in scored_candidates[:10]:
                sec_name = STOCK_SECTOR_MAP.get(s_clean, "Sector")
                cat_alert = detect_preopen_stock_catalyst(
                    symbol=s_clean,
                    preopen_price=preopen_px,
                    prev_close=prev_c,
                    direction_bias=dir_bias,
                    sector_name=sec_name,
                    rrg_quadrant=(
                        "LEADING/IMPROVING"
                        if dir_bias == "BULLISH"
                        else (
                            "LAGGING/WEAKENING" if dir_bias == "BEARISH" else "MOMENTUM_EXPANSION"
                        )
                    ),
                    min_gap_pct=1.0,
                )
                if cat_alert and self.record_alert(cat_alert):
                    found.append(cat_alert)
                    logger.info(
                        f"[AutoAlertEngine] 🌅 Pre-Open Stock Catalyst fired: {cat_alert.headline}"
                    )
        except Exception as e_stock_pre:
            logger.debug(f"[AutoAlertEngine] Pre-open stock catalyst scan error: {e_stock_pre}")

        return found

    def scan_opening_range_breakouts(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """

        Scans watched indices and high-liquidity equities for 15-minute Opening Range Breakouts (ORB-15).

        Active post-09:30 IST (09:30 - 11:30 IST) when opening range is fully established.

        """

        now_ist = aae_facade().datetime.now(IST)

        curr_t = now_ist.time()

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        if not is_test_env and (curr_t < dtime(9, 30) or curr_t > dtime(11, 30)):
            return []

        from market.quotes import get_ltp

        found: list[AutoAlert] = []

        if targets is None:
            targets = self._get_prioritized_targets(max_targets=25)

        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(targets)

        today_slug = now_ist.strftime("%Y%m%d")

        eval_orb_targets: list[
            tuple[str, str, float, Any, Optional[tuple[float, float, float, float]]]
        ] = []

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

                # Pre-filter for flat equities:

                if exch == "NSE" and sym not in self._watched_indices:
                    chg = abs(getattr(q, "change_pct", 0.0) or 0.0) if q else 0.0

                    if q is not None and getattr(q, "change_pct", None) is not None and chg < 0.25:
                        continue

                # L1 In-Session ORB levels check (09:15-09:30 range is static once formed)

                clean_sym_norm = (
                    sym.replace("NSE:", "").replace("BSE:", "").replace("MCX:", "").strip()
                )

                clean_k = f"{exch}:{clean_sym_norm}"

                cached = self._cached_orb_levels.get(clean_k)

                cached_levels: Optional[tuple[float, float, float, float]] = None

                if cached and cached[0] == today_slug:
                    _, orh, orl, rng, mid = cached

                    cached_levels = (orh, orl, rng, mid)

                    # If price is safely inside the opening range, it cannot be an ORB breakout - skip early!

                    if not is_test_env and (orl <= ltp <= orh):
                        continue

                eval_orb_targets.append((sym, exch, ltp, vwap_val, cached_levels))

            except Exception as e_orb_pre:
                logger.debug(f"[AutoAlertEngine] ORB pre-filter error for {sym}: {e_orb_pre}")

        def _eval_orb_sym(item):

            sym, exch, ltp, vwap_val, cached_levels = item

            try:
                df_5m = None

                levels = cached_levels

                clean_sym_norm = (
                    sym.replace("NSE:", "").replace("BSE:", "").replace("MCX:", "").strip()
                )

                clean_k = f"{exch}:{clean_sym_norm}"

                if not levels:
                    df_5m = self._get_cycle_ohlcv(
                        sym,
                        exch,
                        interval="5m",
                        ohlcv_map=ohlcv_map,
                        days=1,
                        min_bars=3,
                        is_test_env=is_test_env,
                    )

                    if df_5m is None or len(df_5m) < 3:
                        return None

                    from engine.detectors.orb import extract_opening_range

                    ext = extract_opening_range(df_5m, opening_minutes=15, ref_dt=now_ist)

                    if ext:
                        self._cached_orb_levels[clean_k] = (
                            today_slug,
                            ext[0],
                            ext[1],
                            ext[2],
                            ext[3],
                        )
                        self._save_orb_levels_to_disk(today_slug)

                        levels = ext

                    elif not is_test_env:
                        return None

                # Compute unified institutional volume profile without fake 1.0 defaults
                rvol_val: Optional[float] = None
                if df_5m is not None:
                    try:
                        from engine.index_flow_proxy import resolve_index_flow_dataframe
                        from engine.option_resolver import is_index_symbol

                        if is_index_symbol(clean_sym_norm):
                            aug_orb, _, _ = resolve_index_flow_dataframe(
                                clean_sym_norm,
                                df_5m,
                                timeframe="5m",
                                quotes_map=quotes_map,
                                allow_rest_futures=True,
                            )
                            if aug_orb is not None:
                                df_5m = aug_orb
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                        )
                    try:
                        from engine.daily_levels import compute_institutional_volume_profile

                        if "volume" in df_5m.columns and float(df_5m["volume"].sum()) > 0:
                            prof = compute_institutional_volume_profile(df_5m)
                            if prof and float(getattr(prof, "hybrid_rvol", 0.0) or 0.0) > 0:
                                rvol_val = prof.hybrid_rvol
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                        )
                else:
                    try:
                        from engine.detectors.intraday_spark import get_cached_avg_volume_20
                        from engine.auto_alert_engine import compute_time_of_day_rvol

                        q_sym = (
                            quotes_map.get(f"{exch}:{clean_sym_norm}")
                            or quotes_map.get(clean_sym_norm)
                            if quotes_map
                            else None
                        )
                        vol_now = int(getattr(q_sym, "volume", 0) or 0) if q_sym else 0
                        avg_vol_20 = get_cached_avg_volume_20(clean_sym_norm)
                        if vol_now > 0 and avg_vol_20 > 0:
                            rvol_val = compute_time_of_day_rvol(vol_now, avg_vol_20, ref_dt=now_ist)
                    except Exception as e_rvol:
                        logger.debug(
                            f"[AutoAlertEngine] ORB TOD-RVOL compute error for {sym}: {e_rvol}"
                        )

                return aae_facade().detect_opening_range_breakout(
                    sym,
                    df=df_5m,
                    ltp=ltp,
                    vwap=vwap_val,
                    exchange=exch,
                    rvol=rvol_val,
                    ref_time=now_ist,
                    orb_levels=levels,
                    ignore_time_gate=is_test_env,
                    quotes_map=quotes_map,
                )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] ORB scan error for {sym}: {e}")

                return None

        if eval_orb_targets:
            orb_candidates = [
                a
                for a in self._map_nonblocking(
                    eval_orb_targets,
                    _eval_orb_sym,
                    max_workers=10,
                    timeout_sec=12.0,
                    label="ORB",
                )
                if a is not None
            ]
            if orb_candidates:
                orb_candidates.sort(
                    key=lambda a: float(getattr(a, "confidence", 0) or 0), reverse=True
                )
                pool_tls = getattr(self, "_pool_tls", None)
                outer_dl = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
                orb_rec_deadline = aae_facade().time.monotonic() + 10.0
                if outer_dl is not None:
                    orb_rec_deadline = min(orb_rec_deadline, outer_dl - 7.0)
                for idx_orb, alert in enumerate(orb_candidates):
                    if outer_dl is not None and aae_facade().time.monotonic() >= (outer_dl - 7.0):
                        logger.debug(
                            f"[AutoAlertEngine] ORB outer scan budget guard reached before {idx_orb}/{len(orb_candidates)} alerts"
                        )
                        break
                    if idx_orb > 0 and aae_facade().time.monotonic() >= orb_rec_deadline:
                        logger.debug(
                            f"[AutoAlertEngine] ORB recording budget reached after {idx_orb}/{len(orb_candidates)} alerts"
                        )
                        break
                    if self.record_alert(alert):
                        found.append(alert)

        return found
