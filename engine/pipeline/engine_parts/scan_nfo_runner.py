"""
engine/pipeline/engine_parts/scan_nfo_runner.py — Concurrent detector fan-out, regime router, commodities & currency scans.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
import threading
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    INDEX_GG4_DESK_DETECTORS,
    INDEX_SCREENER_DESK_DETECTORS,
    IST,
)
from config.discovery_policy import discovery_desk
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanNfoRunnerMixin:
    def _scan_equity_nfo_execute(self, state: Any) -> list[Any]:
        _cycle_policy = state._cycle_policy
        _cycle_t0 = state._cycle_t0
        _is_gg4_desk = state._is_gg4_desk
        _is_screener_desk = state._is_screener_desk
        _stage_timings = state._stage_timings
        _t_stage = state._t_stage
        active_cycle_targets = state.active_cycle_targets
        chains_map = state.chains_map
        is_test = state.is_test
        ohlcv_map = state.ohlcv_map
        pre_armed_results = state.pre_armed_results
        quotes_map = state.quotes_map
        # Step 2: Concurrent evaluation of all orthogonal detectors (bounded soft deadline inside 45s SLA)
        import concurrent.futures

        _scan_sla_sec = 45.0
        _worker_soft_deadline = aae_facade().time.monotonic() + (_scan_sla_sec - 8.0)
        _detector_timings: dict[str, float] = {}
        _detector_timings_lock = threading.Lock()

        def _safe_run(name: str, fn) -> list[AutoAlert]:
            tls = getattr(self, "_pool_tls", None)
            prev_deadline = getattr(tls, "deadline", None) if tls is not None else None
            if aae_facade().time.monotonic() >= (_worker_soft_deadline - 1.0):
                return []
            if tls is not None:
                tls.deadline = _worker_soft_deadline
            prev_rate_dl = None
            set_rate_dl = None
            try:
                from market.fyers_rate_gate import set_thread_rate_deadline as _set_rate_dl

                set_rate_dl = _set_rate_dl
                prev_rate_dl = _set_rate_dl(_worker_soft_deadline)
            except Exception:
                set_rate_dl = None
            _dt0 = aae_facade().time.perf_counter()
            try:
                return self._run_detector_singleflight(name, fn)
            finally:
                with _detector_timings_lock:
                    _detector_timings[name] = round(aae_facade().time.perf_counter() - _dt0, 2)
                if tls is not None:
                    tls.deadline = prev_deadline
                if set_rate_dl is not None:
                    set_rate_dl(prev_rate_dl)

        # Fast Tier: Core real-time detectors (executed every cycle: 10s - 15s)

        tasks = [
            (
                "index_micro_scalp",
                lambda: self.scan_index_micro_scalp(
                    quotes_map=quotes_map, chains_map=chains_map, ohlcv_map=ohlcv_map
                ),
            ),
            *(
                [
                    (
                        "mtf_ote_stoch_scalp",
                        lambda: self.scan_mtf_ote_stoch_scalps(
                            quotes_map=quotes_map,
                            chains_map=chains_map,
                            ohlcv_map=ohlcv_map,
                        ),
                    )
                ]
                if self._should_run_detector("mtf_ote_stoch_scalp", 15.0)
                else []
            ),
            (
                "0dte_gamma_unpin",
                lambda: self.scan_0dte_gamma_unpin(quotes_map=quotes_map, chains_map=chains_map),
            ),
            (
                "smt_sweeps",
                lambda: self.scan_smt_sweeps(
                    quotes_map=quotes_map, chains_map=chains_map, ohlcv_map=ohlcv_map
                ),
            ),
            (
                "index_calls",
                lambda: self.scan_index_call_setups(
                    quotes_map=quotes_map, chains_map=chains_map, ohlcv_map=ohlcv_map
                ),
            ),
            (
                "index_puts",
                lambda: self.scan_index_put_setups(
                    quotes_map=quotes_map, chains_map=chains_map, ohlcv_map=ohlcv_map
                ),
            ),
            (
                "opening_drives",
                lambda: self.scan_opening_drives(
                    quotes_map=quotes_map,
                    indices_only=_is_gg4_desk,
                ),
            ),
            ("index_contagion", lambda: self.scan_index_contagion(quotes_map=quotes_map)),
            (
                "thematic_sympathy",
                lambda: self.scan_thematic_peer_sympathy(quotes_map=quotes_map),
            ),
            ("circuits", lambda: self.scan_circuits(quotes_map=quotes_map)),
            (
                "afternoon_thrusts",
                lambda: self.scan_afternoon_thrusts(
                    quotes_map=quotes_map,
                    targets=active_cycle_targets,
                    ohlcv_map=ohlcv_map,
                ),
            ),
            ("order_book_thrusts", lambda: self.scan_order_book_thrusts(quotes_map=quotes_map)),
        ]

        if self._should_run_detector("squeeze", 45.0):
            tasks.append(
                (
                    "squeeze",
                    lambda: self.scan_squeeze_breakouts(
                        quotes_map=quotes_map,
                        targets=active_cycle_targets,
                        ohlcv_map=ohlcv_map,
                    ),
                )
            )

        if self._should_run_detector("pre_inflection", 180.0):
            tasks.append(
                ("pre_inflection", lambda: self.scan_pre_inflection_dryup(quotes_map=quotes_map))
            )

        # Cadence-Paced Tier: Medium-frequency intraday detectors (45s - 60s cadence)

        if self._should_run_detector("sparks", 45.0):
            tasks.append(
                (
                    "sparks",
                    lambda: self.scan_intraday_mover_sparks(
                        quotes_map=quotes_map,
                        targets=active_cycle_targets,
                        ohlcv_map=ohlcv_map,
                    ),
                )
            )

        if self._should_run_detector("orb", 60.0):
            tasks.append(
                (
                    "orb",
                    lambda: self.scan_opening_range_breakouts(
                        quotes_map=quotes_map,
                        targets=active_cycle_targets,
                        ohlcv_map=ohlcv_map,
                    ),
                )
            )

        if self._should_run_detector("options_momentum", 45.0):
            tasks.append(
                (
                    "options_momentum",
                    lambda: self.scan_options_momentum_breakouts(
                        quotes_map=quotes_map,
                        chains_map=chains_map,
                        ohlcv_map=ohlcv_map,
                    ),
                )
            )

        if self._should_run_detector("gamma_blasts", 45.0):
            tasks.append(
                (
                    "gamma_blasts",
                    lambda: self.scan_gamma_blasts(
                        quotes_map=quotes_map,
                        chains_map=chains_map,
                        targets=active_cycle_targets,
                    ),
                )
            )

        if self._should_run_detector("trend_pullback", 45.0):
            tasks.append(
                (
                    "trend_pullback",
                    lambda: self.scan_trend_day_pullbacks(
                        quotes_map=quotes_map, ohlcv_map=ohlcv_map
                    ),
                )
            )

        if self._should_run_detector("initial_balance", 60.0):
            tasks.append(
                (
                    "initial_balance",
                    lambda: self.scan_initial_balance_setups(
                        quotes_map=quotes_map, ohlcv_map=ohlcv_map, chains_map=chains_map
                    ),
                )
            )

        if self._should_run_detector("turtle_soup", 60.0):
            tasks.append(
                (
                    "turtle_soup",
                    lambda: self.scan_turtle_soup_sweeps(
                        quotes_map=quotes_map, ohlcv_map=ohlcv_map
                    ),
                )
            )

        if self._should_run_detector("predator_sweeps", 75.0):
            tasks.append(
                (
                    "predator_sweeps",
                    lambda: self.scan_predator_liquidity_sweeps(
                        quotes_map=quotes_map, ohlcv_map=ohlcv_map
                    ),
                )
            )

        if self._should_run_detector("smc_ob_retest", 60.0):
            tasks.append(
                (
                    "smc_ob_retest",
                    lambda: self.scan_smc_orderblock_retests(
                        quotes_map=quotes_map, ohlcv_map=ohlcv_map
                    ),
                )
            )

        if self._should_run_detector("breakout_retest", 45.0):
            tasks.append(
                (
                    "breakout_retest",
                    lambda: self.scan_breakout_retests(quotes_map=quotes_map, ohlcv_map=ohlcv_map),
                )
            )

        if self._should_run_detector("institutional_reversal", 60.0):
            tasks.append(
                (
                    "institutional_reversal",
                    lambda: self.scan_institutional_reversals(
                        quotes_map=quotes_map, ohlcv_map=ohlcv_map
                    ),
                )
            )

        if self._should_run_detector("chart_patterns", 75.0):
            tasks.append(
                (
                    "chart_patterns",
                    lambda: self.scan_chart_pattern_setups(
                        quotes_map=quotes_map, ohlcv_map=ohlcv_map
                    ),
                )
            )

        if self._should_run_detector("strat_scalps", 30.0):
            tasks.append(
                (
                    "strat_scalps",
                    lambda: self.scan_strat_scalps(quotes_map=quotes_map, ohlcv_map=ohlcv_map),
                )
            )

        if self._should_run_detector("darvas_box", 60.0):
            tasks.append(
                (
                    "darvas_box",
                    lambda: self.scan_darvas_boxes(quotes_map=quotes_map, ohlcv_map=ohlcv_map),
                )
            )

        if self._should_run_detector("order_flow_divergence", 45.0):
            tasks.append(
                (
                    "order_flow_divergence",
                    lambda: self.scan_order_flow_divergences(
                        quotes_map=quotes_map, ohlcv_map=ohlcv_map
                    ),
                )
            )

        # Defined-risk neutral runs every 60s during 10:15-10:40 0DTE window, 150-240s otherwise
        now_dt_sched = aae_facade().datetime.now(IST)
        curr_t_sched = now_dt_sched.time()
        is_trinity_0dte_am = dtime(10, 15) <= curr_t_sched <= dtime(10, 40)
        is_midday_compression = dtime(11, 45) <= curr_t_sched <= dtime(13, 15)
        neutral_cadence = (
            60.0 if is_trinity_0dte_am else (150.0 if is_midday_compression else 240.0)
        )

        if self._should_run_detector("defined_risk_neutral", neutral_cadence):
            tasks.append(
                (
                    "defined_risk_neutral",
                    lambda: self.scan_defined_risk_neutral(
                        quotes_map=quotes_map,
                        chains_map=chains_map,
                        ohlcv_map=ohlcv_map,
                    ),
                )
            )

        if self._should_run_detector("alpha_sleeves", 120.0):
            tasks.append(("alpha_sleeves", self.scan_alpha_sleeves))

        from market.rule_schedule import is_cas_derivative_dispersion_window

        _pos_cadence = 120.0 if is_cas_derivative_dispersion_window(now_dt_sched) else 900.0
        if self._should_run_detector("index_positional", _pos_cadence):
            tasks.append(
                (
                    "index_positional",
                    lambda: self.scan_index_positional_setups(
                        quotes_map=quotes_map,
                        chains_map=chains_map,
                        use_local_cache=True,
                    ),
                )
            )

        if self._should_run_detector("incubation_triggers", 60.0):
            tasks.append(
                (
                    "incubation_triggers",
                    lambda: self.scan_incubation_triggers(quotes_map=quotes_map),
                )
            )

        # Macro / Multi-Stock Scanners (90s - 300s cadence)

        if self._should_run_detector("patterns", 90.0):
            tasks.append(("patterns", lambda: self.scan_pattern_coilings(quotes_map=quotes_map)))

        if self._should_run_detector("pairs_arbitrage", 120.0):
            tasks.append(
                ("pairs_arbitrage", lambda: self.scan_pairs_arbitrage(quotes_map=quotes_map))
            )

        if self._should_run_detector("asymmetric", 120.0):
            # Prioritize top liquid targets during active session to preserve 18s SLA

            active_asym_targets = active_cycle_targets if not is_test else None

            tasks.append(
                (
                    "asymmetric",
                    lambda: self.scan_asymmetric_opportunities(
                        quotes_map=quotes_map,
                        targets=active_asym_targets,
                    ),
                )
            )

        session_focus = _cycle_policy.profile
        if _is_gg4_desk:
            tasks = [t for t in tasks if t[0] in INDEX_GG4_DESK_DETECTORS]
        elif _is_screener_desk:
            tasks = [t for t in tasks if t[0] in INDEX_SCREENER_DESK_DETECTORS]

        # Consolidate duplicate index scans: when the dedicated 10s _index_scanner_thread is alive,
        # avoid re-running the exact same index-only detectors in the outer loop.
        _idx_thread = getattr(self, "_index_scanner_thread", None)
        if not is_test and _idx_thread is not None and _idx_thread.is_alive():
            _hf_owned = {
                "index_micro_scalp",
                "index_contagion",
                "smt_sweeps",
                "index_calls",
                "index_puts",
            }
            if _is_gg4_desk:
                _hf_owned.add("gamma_blasts")
            tasks = [t for t in tasks if t[0] not in _hf_owned]
        if (
            not _is_gg4_desk
            and not _is_screener_desk
            and self._should_run_detector("precursor", 120.0)
        ):
            active_targets = active_cycle_targets if not is_test else None
            tasks.append(
                (
                    "precursor",
                    lambda: self.scan_precursor_radars(
                        segment="FNO" if session_focus == "FNO_PRIORITY" else "ALL",
                        top_n=8,
                        universe=active_targets,
                        quotes_map=quotes_map,
                    ),
                )
            )
        if session_focus in ("FNO_PRIORITY", "FNO_ONLY") and not is_test:
            cash_distracting_detectors = {"circuits", "incubation_triggers", "pairs_arbitrage"}
            tasks = [t for t in tasks if t[0] not in cash_distracting_detectors]

        now_ist = aae_facade().datetime.now(IST)

        curr_t = now_ist.time()

        # Step 2.5: Dynamic Regime-Adaptive Strategy Router (Flaw 8)

        # Actively pivots execution to high-probability setups demanded by the current macro regime

        # Ensure GG4 index sleeve & core index detectors always submit ahead of heavy equity pools.
        _gg4_priority_detectors = {
            "initial_balance",
            "defined_risk_neutral",
            "afternoon_thrusts",
            "0dte_gamma_unpin",
            "index_micro_scalp",
            "smt_sweeps",
        }
        tasks.sort(key=lambda t: 0 if t[0] in _gg4_priority_detectors else 1)

        try:
            from analysis.regime_governor import classify_market_regime

            current_regime = classify_market_regime()

            if current_regime.regime == "INSTITUTIONAL_DISTRIBUTION" and not is_test:
                dist_priority = {
                    "index_puts",
                    "mtf_ote_stoch_scalp",
                    "sparks",
                    "smc_ob_retest",
                    "turtle_soup",
                    "predator_sweeps",
                    "gamma_blasts",
                }

                tasks.sort(
                    key=lambda t: (
                        0 if t[0] in _gg4_priority_detectors else 1,
                        0 if t[0] in dist_priority else 1,
                    )
                )

                logger.info(
                    "[AutoAlertEngine] Dynamic Strategy Router: INSTITUTIONAL_DISTRIBUTION active. "
                    "Pivoting desk to Index Puts, Short Sparks & Supply OB retests."
                )

            elif current_regime.regime == "BALANCED_CHOP" and not is_test:
                chop_priority = {
                    "smc_ob_retest",
                    "mtf_ote_stoch_scalp",
                    "turtle_soup",
                    "defined_risk_neutral",
                    "pairs_arbitrage",
                    "patterns",
                }

                tasks.sort(
                    key=lambda t: (
                        0 if t[0] in _gg4_priority_detectors else 1,
                        0 if t[0] in chop_priority else 1,
                    )
                )

                logger.info(
                    "[AutoAlertEngine] Dynamic Strategy Router: BALANCED_CHOP active. "
                    "Prioritizing SMC OB retests, Turtle Soup sweeps, and Defined-Risk Neutral spreads."
                )

        except Exception as e_router:
            logger.debug(f"[AutoAlertEngine] Dynamic strategy router fallback: {e_router}")

        # Midday Chop Window (11:30 - 13:00 IST) Regime Policy

        is_midday_chop = (dtime(11, 30) <= curr_t <= dtime(13, 0)) and not is_test

        if is_midday_chop:
            curr_t_display = (
                curr_t.strftime("%H:%M:%S") if hasattr(curr_t, "strftime") else str(curr_t)
            )

            logger.debug(
                f"[AutoAlertEngine] Midday chop window active ({curr_t_display}). "
                "Prioritizing range-bound defined-risk neutral, SMC retests, and cointegration pairs."
            )

        # Step 2.6: Upstream 3Cs Context & WHEN Session Perimeter Task Gating
        if not is_test:
            # 1. Opening Drive window: only valid 09:15 - 10:15 IST
            if curr_t >= dtime(10, 15):
                tasks = [t for t in tasks if t[0] != "opening_drives"]

            # 2. Opening Range Breakout (ORB) window: only valid 09:30 - 11:30 IST
            if curr_t < dtime(9, 30) or curr_t >= dtime(11, 30):
                tasks = [t for t in tasks if t[0] != "orb"]

            # 3. Afternoon Thrusts (`S1_0DTE_BO_EMA` opens at 12:35) & 0-DTE Gamma Unpin (post-12:45)
            if curr_t < dtime(12, 35):
                tasks = [t for t in tasks if t[0] != "afternoon_thrusts"]
            if curr_t < dtime(12, 45):
                tasks = [t for t in tasks if t[0] != "0dte_gamma_unpin"]

            # 4. Midday Compression / Theta Chop Window (11:30 - 13:15 IST):
            # Suppress aggressive naked opening breakout detectors (68% false-breakout trap rate).
            # Retain defined-risk neutral, SMC Order Block retests, pattern coiling, and high-catalyst sparks.
            if dtime(11, 30) <= curr_t < dtime(13, 15):
                midday_suppress = {"orb", "opening_drives"}
                tasks = [t for t in tasks if t[0] not in midday_suppress]

            # 5. Edgeless Chop Gate (Level 1 3Cs): disarm directional breakouts upfront
            try:
                from engine.market_regime_gate import evaluate_market_regime

                reg_snap = evaluate_market_regime()
                if reg_snap and reg_snap.is_edgeless:
                    edgeless_suppress = {"orb", "options_momentum", "opening_drives"}
                    tasks = [t for t in tasks if t[0] not in edgeless_suppress]
            except Exception as _e_reg:
                logger.debug(f"[AutoAlertEngine] Upstream market regime gate check error: {_e_reg}")

            # 6. Circuit-Breaker HALTED Pre-Filter: avoid wasting worker pool / REST quota on HALTED single-type scanners
            try:
                from engine.detector_circuit_breaker import detector_circuit_breaker

                _cb_task_map = {
                    "options_momentum": "OPTIONS_MOMENTUM",
                    "gamma_blasts": "GAMMA_BLAST",
                    "index_calls": "INDEX_CALL_SETUP",
                    "index_puts": "INDEX_PUT_SETUP",
                    "index_micro_scalp": "INDEX_MICRO_SCALP",
                    "mtf_ote_stoch_scalp": "MTF_OTE_STOCH_SCALP",
                }
                halted_tasks = {
                    t_name
                    for t_name, a_type in _cb_task_map.items()
                    if getattr(detector_circuit_breaker.get_metrics(a_type), "status", "")
                    == "HALTED"
                }
                if halted_tasks:
                    tasks = [t for t in tasks if t[0] not in halted_tasks]
                    logger.debug(
                        "[AutoAlertEngine] Skipped HALTED detectors before scan dispatch: %s",
                        sorted(halted_tasks),
                    )
            except Exception as _e_cb_pre:
                logger.debug(f"[AutoAlertEngine] Circuit-breaker pre-filter skipped: {_e_cb_pre}")

        # Post-cutoff: gate new intraday entries 15m before active derivative close.
        from market.rule_schedule import intraday_entry_cutoff

        _scan_cutoff = intraday_entry_cutoff(now_ist.date(), is_derivative=True)
        is_post_1515_cutoff = (curr_t >= _scan_cutoff) and not is_test

        if is_post_1515_cutoff:
            intraday_only_detectors = {
                "index_micro_scalp",
                "mtf_ote_stoch_scalp",
                "opening_drives",
                "index_contagion",
                "thematic_sympathy",
                "gamma_blasts",
                "options_momentum",
                "sparks",
                "circuits",
                "squeeze",
                "afternoon_thrusts",
                "orb",
                "predator_sweeps",
                "turtle_soup",
                "defined_risk_neutral",
            }

            tasks = [t for t in tasks if t[0] not in intraday_only_detectors]

            curr_t_display = (
                curr_t.strftime("%H:%M:%S") if hasattr(curr_t, "strftime") else str(curr_t)
            )

            logger.info(
                f"[AutoAlertEngine] Post-15:00 IST cutoff active ({curr_t_display}). "
                "Intraday momentum/scalp detectors suppressed prior to broker MIS square-off window."
            )

        results: list[AutoAlert] = list(pre_armed_results)
        _stage_timings["prep_filter"] = round(aae_facade().time.perf_counter() - _t_stage, 2)
        _t_det_pool = aae_facade().time.perf_counter()

        # Allow all ~26 active detectors to launch concurrently at t=0s using a persistent pool
        # so timed-out cycles never leak 28 new threads per cycle.
        pool_workers = min(28, max(16, len(tasks)))
        if getattr(self, "_cycle_llm_scrutiny_lock", None) is None:
            self._cycle_llm_scrutiny_lock = threading.Lock()
        self._cycle_llm_scrutiny_budget = [2]
        executor, is_persistent = aae_facade()._get_persistent_engine_pool(
            self,
            "equity_nfo_main_pool",
            max_workers=pool_workers,
            thread_name_prefix="chanakya-scan-worker",
        )
        future_to_name: dict[Any, str] = {}
        try:
            future_to_name = {executor.submit(_safe_run, name, fn): name for name, fn in tasks}
            try:
                # SLA protection: Cap total scan cycle wait to prevent desk freeze (45.0s scan SLA)
                for fut in concurrent.futures.as_completed(future_to_name, timeout=45.0):
                    try:
                        res = fut.result()
                        if res:
                            results.extend(res)
                    except Exception as e_task:
                        task_name = future_to_name.get(fut, "unknown")
                        logger.warning(
                            f"[AutoAlertEngine] Scanner worker '{task_name}' failed: {e_task}"
                        )
            except concurrent.futures.TimeoutError:
                aae_facade()._cancel_pending_futures(future_to_name.keys(), owner=self)
                stalled = [name for fut, name in future_to_name.items() if not fut.done()]
                logger.warning(
                    f"[AutoAlertEngine] Scan cycle timeout (45.0s) reached! {len(stalled)} detectors stalled: {stalled}. "
                    f"Proceeding safely with {len(results)} alerts from completed detectors."
                )
        finally:
            self._cycle_llm_scrutiny_budget = None
            if not is_persistent:
                # NON-BLOCKING SHUTDOWN: cancels queued tasks and never freezes the main thread on exit
                aae_facade()._shutdown_executor_nonblocking(executor)

        _stage_timings["detectors"] = round(aae_facade().time.perf_counter() - _t_det_pool, 2)
        _cycle_total = round(aae_facade().time.perf_counter() - _cycle_t0, 2)
        if _cycle_total > 25.0:
            with _detector_timings_lock:
                _slowest = sorted(_detector_timings.items(), key=lambda kv: kv[1], reverse=True)[:5]
            _stalled_now = [name for fut, name in future_to_name.items() if not fut.done()]
            logger.warning(
                "[AutoAlertEngine] Slow scan cycle (total=%.2fs > 25.0s): stages=%s slowest_detectors=%s pending=%s",
                _cycle_total,
                _stage_timings,
                _slowest,
                _stalled_now,
            )

        return results

    @discovery_desk("COMMODITY")
    def scan_commodities_now(self, targets: Optional[list[str]] = None) -> list[AutoAlert]:
        """

        Scans liquid MCX commodities (Crude Oil, Gold, Silver, Natural Gas, Copper, Zinc)

        for high-asymmetry session breakouts, VWAP reclaims, and US session volatility expansion.

        Active during post-equity session (15:30 - 23:30 IST).

        """

        from engine.detectors.commodity import detect_commodity_breakouts

        universe = targets if targets is not None else list(self.watched_commodities)
        if targets is None:
            try:
                from market.fyers_screener_funnel import merge_screener_priority

                universe = merge_screener_priority(
                    universe, top_screener_n=len(universe), bucket="commodity_movers"
                )
            except Exception as e_com_scr:
                logger.debug(f"[AutoAlertEngine] Commodity screener ordering skipped: {e_com_scr}")

        alerts = detect_commodity_breakouts(universe=universe)

        found: list[AutoAlert] = []

        for a in alerts:
            if self.record_alert(a):
                found.append(a)

        # Retry any previously throttled commodity alerts if pacing cooldown has elapsed

        self._retry_pacing_throttled_alerts()

        return found

    @discovery_desk("CURRENCY")
    def scan_currency_now(self) -> list[AutoAlert]:
        """

        Scans liquid Currency pairs (USDINR, EURINR, GBPINR) for post-equity breakouts.

        Active during post-equity session (15:30 - 17:00 IST).

        """

        from engine.detectors.currency import detect_currency_breakouts

        alerts = detect_currency_breakouts(universe=self.watched_currencies)

        found: list[AutoAlert] = []

        for a in alerts:
            if self.record_alert(a):
                found.append(a)

        return found
