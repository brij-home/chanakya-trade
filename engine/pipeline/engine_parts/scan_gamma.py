"""
engine/pipeline/engine_parts/scan_gamma.py — Expiry-day gamma blast detector facade.
"""

from __future__ import annotations

from collections import defaultdict
import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanGammaMixin:
    def scan_gamma_blasts(
        self,
        indices_only: bool = False,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
    ) -> list[AutoAlert]:
        """Scans watched indices and high-turnover F&O leaders for Gamma Blast inflection.



        Indices are prioritized and unthrottled.

        Stock options enforce institutional segment gating, quality sorting, and

        anti-storm pacing (at most 2-3 highest-conviction alerts per scan cycle).

        """

        from market.options import get_options_chain

        from market.quotes import get_ltp

        from engine.alert_preferences import alert_preferences

        fno_stock_allowed = alert_preferences.is_segment_allowed("FNO_STOCK")

        fno_index_allowed = alert_preferences.is_segment_allowed("FNO_INDEX")

        found: list[AutoAlert] = []

        stock_candidates: list[AutoAlert] = []

        now_ist = aae_facade().datetime.now(IST)
        from market.calendar import is_market_open

        # Only run during active equity/NFO session (09:16 – 15:25 IST) on open trading days
        is_active_session = is_market_open("FNO", ref_dt=now_ist) and (
            (now_ist.hour > 9 or (now_ist.hour == 9 and now_ist.minute >= 16))
            and (now_ist.hour < 15 or (now_ist.hour == 15 and now_ist.minute <= 25))
        )
        is_test_runner = os.environ.get("CHANAKYA_TESTING") == "1" or bool(
            os.environ.get("PYTEST_CURRENT_TEST")
        )

        if not is_active_session and not is_test_runner:
            return []

        if targets is not None:
            pass
        elif indices_only:
            targets = list(self._watched_indices) if fno_index_allowed else []
        else:
            targets = []
            if fno_index_allowed:
                targets.extend(list(self._watched_indices))
            if fno_stock_allowed:
                targets.extend(
                    self._get_focused_equity_universe(
                        quotes_map, bucket="derivatives_oi_leaders", cap=35
                    )
                )

        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(targets)

        eval_targets: list[
            tuple[str, str, str, float, Any, bool, float, float, float, Any, Any]
        ] = []
        is_testing_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        # Pre-filter equities by quote velocity BEFORE slow REST/VWAP lookups and batch-load EOD cache once
        ranked_targets: list[str] = []
        raw_stocks: list[tuple[float, str]] = []
        for sym in targets:
            clean_s = aae_facade().canonical_alert_symbol(sym)
            if clean_s in aae_facade()._INDEX_SYMS_SET:
                ranked_targets.append(sym)
                continue
            if not fno_stock_allowed:
                continue
            if not is_testing_env:
                from engine.position_sizer import get_lot_size

                if get_lot_size(clean_s) <= 1:
                    continue
            exch_s = self._resolve_index_exchange(sym)
            q_s = (
                (
                    quotes_map.get(f"{exch_s}:{sym}" if ":" not in sym else sym)
                    or quotes_map.get(sym)
                    or quotes_map.get(clean_s)
                )
                if quotes_map
                else None
            )
            chg_s = abs(float(getattr(q_s, "change_pct", 0.0) or 0.0)) if q_s else 0.0
            if (
                not is_testing_env
                and q_s is not None
                and getattr(q_s, "change_pct", None) is not None
                and chg_s < 0.35
            ):
                continue
            raw_stocks.append((chg_s, sym))

        if not is_testing_env and len(raw_stocks) > 16:
            raw_stocks.sort(key=lambda item: item[0], reverse=True)
            raw_stocks = raw_stocks[:16]
        ranked_targets.extend(sym for _, sym in raw_stocks)

        try:
            from engine.eod_store import get_cached_ohlcv_batch

            _gamma_clean = [aae_facade().canonical_alert_symbol(s) for s in ranked_targets]
            _gamma_eod_cache = get_cached_ohlcv_batch(_gamma_clean, days=5) if _gamma_clean else {}
        except Exception as e_eod_batch:
            logger.debug(f"[AutoAlertEngine] Gamma batch EOD cache load skipped: {e_eod_batch}")
            _gamma_eod_cache = {}

        for sym in ranked_targets:
            if not self._pool_has_budget(2.0):
                break
            clean_sym = aae_facade().canonical_alert_symbol(sym)

            is_sym_index = clean_sym in (
                "NIFTY",
                "BANKNIFTY",
                "FINNIFTY",
                "MIDCPNIFTY",
                "SENSEX",
                "BANKEX",
            )

            # Skip equity targets if FNO_STOCK is disabled in preferences

            if not is_sym_index and not fno_stock_allowed:
                continue

            try:
                exch = self._resolve_index_exchange(sym)

                lookup_sym = f"{exch}:{sym}" if ":" not in sym else sym

                q_obj = (
                    (quotes_map.get(lookup_sym) or quotes_map.get(sym) or quotes_map.get(clean_sym))
                    if quotes_map
                    else None
                )

                spot = (
                    float(getattr(q_obj, "last_price", 0.0) or getattr(q_obj, "ltp", 0.0) or 0.0)
                    if q_obj
                    else 0.0
                )

                if spot <= 0 and self._pool_has_budget(2.5):
                    spot = get_ltp(lookup_sym) or 0.0

                if spot <= 0:
                    continue

                vwap_val = float(getattr(q_obj, "vwap", 0.0) or 0.0) if q_obj else 0.0

                if vwap_val <= 0:
                    try:
                        from engine.market_matrix import get_market_matrix

                        _df_mm = get_market_matrix().get_candles_df(
                            clean_sym, timeframe="5m", limit=80, fallback_to_warehouse=False
                        )
                        if _df_mm is not None and len(_df_mm) >= 3:
                            from engine.feature_bus import compute_shared_features

                            _fb_g = compute_shared_features(clean_sym, _df_mm)
                            if isinstance(_fb_g, dict) and float(_fb_g.get("vwap") or 0.0) > 0:
                                vwap_val = float(_fb_g["vwap"])
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                        )

                day_high_val = float(getattr(q_obj, "high", 0.0) or 0.0) if q_obj else 0.0

                day_low_val = float(getattr(q_obj, "low", 0.0) or 0.0) if q_obj else 0.0

                # Resolve Previous Day High/Low (PDH/PDL) strictly from cache (no slow sequential REST)
                prev_day_high_val = (
                    float(
                        getattr(q_obj, "prev_day_high", 0.0)
                        or getattr(q_obj, "prev_high", 0.0)
                        or 0.0
                    )
                    if q_obj
                    else 0.0
                )

                prev_day_low_val = (
                    float(
                        getattr(q_obj, "prev_day_low", 0.0)
                        or getattr(q_obj, "prev_low", 0.0)
                        or 0.0
                    )
                    if q_obj
                    else 0.0
                )

                if prev_day_low_val <= 0 or prev_day_high_val <= 0:
                    try:
                        df_d = self._pick_df(_gamma_eod_cache, clean_sym, sym)
                        if df_d is None or len(df_d) < 2:
                            try:
                                from engine.eod_store import get_eod_df

                                df_d = get_eod_df(clean_sym, days=5)
                            except Exception as e_eod_single:
                                logger.debug(
                                    f"[AutoAlertEngine] EOD cache miss for {clean_sym}: {e_eod_single}"
                                )
                                df_d = None

                        if df_d is not None and len(df_d) >= 2:
                            col_h = "high" if "high" in df_d.columns else "High"

                            col_l = "low" if "low" in df_d.columns else "Low"

                            if prev_day_high_val <= 0:
                                prev_day_high_val = float(df_d[col_h].iloc[-2])

                            if prev_day_low_val <= 0:
                                prev_day_low_val = float(df_d[col_l].iloc[-2])

                    except Exception as e_suppressed:
                        logger.debug(
                            f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                        )

                eval_targets.append(
                    (
                        sym,
                        clean_sym,
                        exch,
                        spot,
                        q_obj,
                        is_sym_index,
                        vwap_val,
                        day_high_val,
                        day_low_val,
                        prev_day_high_val if prev_day_high_val > 0 else None,
                        prev_day_low_val if prev_day_low_val > 0 else None,
                    )
                )

            except Exception as e_pre:
                logger.debug(f"[AutoAlertEngine] Gamma pre-filter error for {sym}: {e_pre}")

        if eval_targets and not is_testing_env and chains_map is not None:
            try:
                from engine.pipeline.universe_scheduler import prewarm_expiry_week_next_month_chains

                prewarm_expiry_week_next_month_chains(
                    [t[1] for t in eval_targets if not t[5]],
                    chains_map=chains_map,
                    now_ist=now_ist,
                    wall_budget_sec=3.5,
                )
            except Exception as e_nm_pw:
                logger.debug(f"[AutoAlertEngine] Gamma expiry-week pre-warm skipped: {e_nm_pw}")

        def _eval_gamma_sym(item):

            (
                sym,
                clean_sym,
                exch,
                spot,
                q_obj,
                is_sym_index,
                vwap_val,
                day_high_val,
                day_low_val,
                prev_day_high_val,
                prev_day_low_val,
            ) = item

            local_idx: list[AutoAlert] = []

            local_stock: list[AutoAlert] = []

            try:
                if not self._pool_has_budget(0.5):
                    return (local_idx, local_stock)
                clean_sym = aae_facade().canonical_alert_symbol(sym)
                from engine.market_data_bus import get_chain_cached_first

                chain = get_chain_cached_first(
                    sym,
                    chains_map=chains_map,
                    allow_rest_fallback=(is_testing_env or chains_map is None),
                )

                if not chain or not self._pool_has_budget(0.5):
                    return (local_idx, local_stock)

                chains_to_scan = [chain]

                # SEBI Physical Delivery Rollover Guard for single stocks:

                if not is_sym_index:
                    try:
                        from engine.alert_expiry import (
                            is_monthly_physical_expiry_week,
                            resolve_recommended_derivative_expiry,
                        )

                        from market.options import get_expiries

                        first_exp = getattr(chain[0], "expiry", None) if chain else None

                        if first_exp and is_monthly_physical_expiry_week(
                            str(first_exp), symbol=clean_sym, ref_dt=now_ist
                        ):
                            next_exp_cached = (
                                chains_map.get(f"{clean_sym}:next_month_expiry")
                                if chains_map is not None
                                else None
                            )
                            if next_exp_cached:
                                next_chain = chains_map.get(
                                    f"{clean_sym}:next_month:{next_exp_cached}"
                                )
                            else:
                                avail_exps = get_expiries(clean_sym)

                                exp_res = resolve_recommended_derivative_expiry(
                                    symbol=clean_sym,
                                    instrument_type="OPTION",
                                    available_expiries=avail_exps,
                                    ref_dt=now_ist,
                                )

                                if exp_res.get("is_next_month_routed"):
                                    next_exp_str = exp_res.get("recommended_expiry")
                                    next_chain = get_options_chain(clean_sym, expiry=next_exp_str)
                                else:
                                    next_chain = None

                            if next_exp_cached or (locals().get("exp_res") or {}).get(
                                "is_next_month_routed"
                            ):
                                if next_chain and any(
                                    float(getattr(c, "last_price", 0.0) or 0.0) > 0
                                    for c in next_chain
                                ):
                                    # Exclusively scan next-month chain; discard current-month dying series
                                    chains_to_scan = [next_chain]
                                else:
                                    # Next-month unavailable; suppress stock options completely during expiry week
                                    logger.info(
                                        f"[AutoAlertEngine] {clean_sym} in expiry week: Suppressed near-month options to prevent SEBI delivery risk."
                                    )
                                    chains_to_scan = []
                    except Exception as e_next:
                        logger.debug(
                            f"[AutoAlertEngine] Next month option routing check for {sym}: {e_next}"
                        )

                for active_chain in chains_to_scan:
                    if not self._pool_has_budget(0.4):
                        break
                    alerts = aae_facade().detect_gamma_blast(
                        sym,
                        spot,
                        active_chain,
                        vwap=vwap_val if vwap_val > 0 else None,
                        day_high=day_high_val if day_high_val > 0 else None,
                        day_low=day_low_val if day_low_val > 0 else None,
                        prev_day_high=prev_day_high_val,
                        prev_day_low=prev_day_low_val,
                        quotes_map=quotes_map,
                    )

                    for a in alerts:
                        if exch == "BSE":
                            a.exchange = "BFO"

                        if is_sym_index:
                            local_idx.append(a)

                        else:
                            local_stock.append(a)

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Gamma scan error for {sym}: {e}")

            return (local_idx, local_stock)

        if eval_targets:
            # Prioritize Top 8 single-stock gamma candidates to prevent massive parallel chain queries

            is_testing = (
                os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            )

            idx_eval = [t for t in eval_targets if t[5]]  # is_sym_index

            stk_eval = [t for t in eval_targets if not t[5]]

            if not is_testing and len(stk_eval) > 8:

                def _stk_gamma_rank(item):

                    q = item[4]

                    c_pct = abs(float(getattr(q, "change_pct", 0.0) or 0.0)) if q else 0.0

                    s = item[3]

                    hi = item[7]

                    lo = item[8]

                    score = c_pct * 3.0

                    if s > 0 and hi > 0 and abs(s - hi) / hi <= 0.003:
                        score += 15.0

                    elif s > 0 and lo > 0 and abs(s - lo) / lo <= 0.003:
                        score += 15.0

                    return score

                stk_eval.sort(key=_stk_gamma_rank, reverse=True)

                eval_targets = idx_eval + stk_eval[:8]

            import concurrent.futures

            regime_info = None

            try:
                from analysis.regime_governor import classify_market_regime

                regime_info = classify_market_regime()

            except Exception:
                regime_info = None

            pool_tls = getattr(self, "_pool_tls", None)
            outer_deadline = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
            gamma_pool_timeout = 14.0
            if outer_deadline is not None:
                gamma_pool_timeout = max(
                    1.0, min(14.0, outer_deadline - aae_facade().time.monotonic() - 2.0)
                )
            gamma_eval_deadline = aae_facade().time.monotonic() + gamma_pool_timeout
            gamma_cancel_event = threading.Event()

            def _eval_gamma_bounded(item):
                if (
                    gamma_cancel_event.is_set()
                    or aae_facade().time.monotonic() >= gamma_eval_deadline
                ):
                    return ([], [])
                prev_dl = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
                prev_cancel = (
                    getattr(pool_tls, "cancel_event", None) if pool_tls is not None else None
                )
                prev_rate_dl = None
                set_rate_dl = None
                try:
                    from market.fyers_rate_gate import set_thread_rate_deadline as _set_rate_dl

                    set_rate_dl = _set_rate_dl
                    prev_rate_dl = _set_rate_dl(gamma_eval_deadline)
                except Exception:
                    set_rate_dl = None
                if pool_tls is not None:
                    pool_tls.deadline = gamma_eval_deadline
                    pool_tls.cancel_event = gamma_cancel_event
                try:
                    if gamma_cancel_event.is_set():
                        return ([], [])
                    return _eval_gamma_sym(item)
                finally:
                    if pool_tls is not None:
                        pool_tls.deadline = prev_dl
                        pool_tls.cancel_event = prev_cancel
                    if set_rate_dl is not None:
                        set_rate_dl(prev_rate_dl)

            if len(eval_targets) <= 4:
                for tgt in eval_targets:
                    if outer_deadline is not None and aae_facade().time.monotonic() >= (
                        outer_deadline - 1.5
                    ):
                        break
                    try:
                        idx_alerts, stk_alerts = _eval_gamma_bounded(tgt)
                    except Exception as e_g:
                        logger.debug(f"[AutoAlertEngine] Gamma inline eval error: {e_g}")
                        continue
                    if regime_info and regime_info.regime == "INSTITUTIONAL_DISTRIBUTION":
                        idx_alerts = [a for a in idx_alerts if a.direction != "BULLISH"]
                        stk_alerts = [a for a in stk_alerts if a.direction != "BULLISH"]
                    for a in idx_alerts:
                        if outer_deadline is not None and aae_facade().time.monotonic() >= (
                            outer_deadline - 1.5
                        ):
                            break
                        if self.record_alert(a):
                            found.append(a)
                    stock_candidates.extend(stk_alerts)
            else:
                executor, is_persistent = aae_facade()._get_persistent_engine_pool(
                    self,
                    "gamma_pool",
                    max_workers=12,
                    thread_name_prefix="chanakya-gamma-pool",
                )
                future_to_tgt: dict[Any, Any] = {}
                try:
                    future_to_tgt = {
                        executor.submit(_eval_gamma_bounded, tgt): tgt for tgt in eval_targets
                    }
                    for fut in concurrent.futures.as_completed(
                        future_to_tgt, timeout=gamma_pool_timeout
                    ):
                        try:
                            idx_alerts, stk_alerts = fut.result()
                        except Exception as e_g:
                            logger.debug(f"[AutoAlertEngine] Gamma worker error: {e_g}")
                            continue
                        if regime_info and regime_info.regime == "INSTITUTIONAL_DISTRIBUTION":
                            idx_alerts = [a for a in idx_alerts if a.direction != "BULLISH"]
                            stk_alerts = [a for a in stk_alerts if a.direction != "BULLISH"]
                        for a in idx_alerts:
                            if outer_deadline is not None and aae_facade().time.monotonic() >= (
                                outer_deadline - 1.5
                            ):
                                break
                            if self.record_alert(a):
                                found.append(a)
                        stock_candidates.extend(stk_alerts)
                except concurrent.futures.TimeoutError:
                    gamma_cancel_event.set()
                    aae_facade()._cancel_pending_futures(future_to_tgt.keys(), owner=self)
                    logger.info(
                        f"[AutoAlertEngine] Gamma blast pool timeout ({gamma_pool_timeout:.1f}s) reached; proceeding with {len(found)} index and {len(stock_candidates)} stock candidates."
                    )
                finally:
                    gamma_cancel_event.set()
                    if not is_persistent:
                        aae_facade()._shutdown_executor_nonblocking(executor)

        # Anti-storm pacing & daily sector cap for stock options:

        # UI Alert Screen: up to 5 signals per sector per day (ranked by confidence)

        # Telegram: up to 2 per sector per day (enforced separately in _dispatch)

        if stock_candidates:
            today_key = now_ist.strftime("%Y-%m-%d")
            pool_tls = getattr(self, "_pool_tls", None)
            outer_deadline = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
            gamma_record_deadline = aae_facade().time.monotonic() + 20.0
            if outer_deadline is not None:
                gamma_record_deadline = min(gamma_record_deadline, outer_deadline - 1.0)

            stock_by_sec: dict[str, list[AutoAlert]] = defaultdict(list)

            for a in stock_candidates:
                sec = (getattr(a, "metrics", {}) or {}).get("sector_id")

                if not sec or sec == "index":
                    try:
                        from analysis.universe import get_stock_sector

                        sec, _ = get_stock_sector(a.symbol)

                    except Exception:
                        sec = "broad_market"

                stock_by_sec[sec].append(a)

            for idx_sec, (sec_id, cand_list) in enumerate(stock_by_sec.items()):
                if idx_sec > 0 and aae_facade().time.monotonic() >= gamma_record_deadline:
                    logger.debug(
                        f"[AutoAlertEngine] Gamma stock recording budget reached after {idx_sec}/{len(stock_by_sec)} sectors."
                    )
                    break
                if not hasattr(self, "_sector_ui_counts"):
                    self._sector_ui_counts = defaultdict(lambda: defaultdict(int))

                sec_ui_count = self._sector_ui_counts[today_key][sec_id]

                if sec_ui_count >= aae_facade()._UI_SECTOR_CAP:
                    logger.debug(
                        f"[AutoAlertEngine] Suppressed gamma stock options for sector '{sec_id}': "
                        f"UI daily quota ({aae_facade()._UI_SECTOR_CAP}/{aae_facade()._UI_SECTOR_CAP}) already fulfilled ({today_key})"
                    )

                    continue

                cand_list.sort(
                    key=lambda a: (
                        1 if a.stage == "IGNITED" else 0,
                        a.confidence,
                        float((a.metrics or {}).get("vol_oi_ratio", 0.0) or 0.0),
                    ),
                    reverse=True,
                )

                best_gamma = cand_list[0]

                from bot.alert_templates import shorten_sector_name

                rank = sec_ui_count + 1

                sec_name = (best_gamma.metrics or {}).get("sector_name", sec_id.upper())

                short_sec = shorten_sector_name(sec_name).upper() or sec_id.upper()

                leader_badge = f" [🏆 {short_sec} #{rank}/{aae_facade()._UI_SECTOR_CAP}]"

                if f" [{short_sec}]" in best_gamma.headline:
                    best_gamma.headline = best_gamma.headline.replace(f" [{short_sec}]", "")

                if leader_badge not in best_gamma.headline:
                    best_gamma.headline += leader_badge

                if best_gamma.actionable_plan and isinstance(best_gamma.actionable_plan, dict):
                    best_gamma.actionable_plan["sector_daily_leader"] = (
                        f"{rank}/{aae_facade()._UI_SECTOR_CAP} Daily Sector Cap"
                    )

                if self.record_alert(best_gamma):
                    self._sector_daily_dispatched[today_key].add(sec_id)

                    self._sector_ui_counts[today_key][sec_id] += 1

                    found.append(best_gamma)

        return found
