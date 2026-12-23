"""
engine/pipeline/engine_parts/scanner_loops.py — Start/stop polling controls, in-flight guardian, and index scanner loop.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import TYPE_CHECKING, Any

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScannerLoopsMixin:
    def start_polling(self, interval_seconds: int = 45) -> None:
        """Starts background evaluation loop with decoupled high-frequency in-flight guardian."""
        if self._is_running:
            return
        self._is_running = True
        self._shutdown_flushed = False
        self._stop_event.clear()
        from config.discovery_policy import get_discovery_policy

        start_policy = get_discovery_policy()
        if start_policy.allows("CRYPTO"):
            self._init_crypto_stream_listener()
        else:
            logger.info(
                "FILTERED_BY_FOCUS crypto listener skipped under discovery_profile=%s",
                start_policy.profile,
            )
        self._init_domestic_stream_listener()
        seed_symbols = {
            "NSE:NIFTY50-INDEX",
            "NSE:NIFTYBANK-INDEX",
            "NSE:FINNIFTY-INDEX",
            "NSE:MIDCPNIFTY-INDEX",
            "BSE:SENSEX-INDEX",
            "NSE:INDIAVIX-INDEX",
        }
        if start_policy.allows("COMMODITY"):
            seed_symbols.update({"MCX:CRUDEOIL", "MCX:NATURALGAS", "MCX:GOLD", "MCX:SILVER"})

        # Seed F&O equity underlyings only when focus policy admits stock discovery
        if not start_policy.index_gg4_desk and start_policy.allows("FNO_STOCK"):
            try:
                from analysis.universe import THEMATIC_PRESETS

                fno_list = THEMATIC_PRESETS.get("fno_universe", {}).get("symbols", [])
                for s in fno_list:
                    clean_s = str(s).strip().upper()
                    if clean_s:
                        seed_symbols.add(f"NSE:{clean_s}")
                logger.info(
                    f"[AutoAlertEngine] Proactively seeded {len(fno_list)} F&O underlying stocks into real-time WebSocket pool"
                )
            except Exception as e_fno_ws:
                logger.debug(f"[AutoAlertEngine] F&O WebSocket seeding notice: {e_fno_ws}")

        with self._lock:
            for a in self._alerts:
                if not a.is_invalidated and not a.is_archived:
                    sym = self._lookup_sym(a)
                    if sym and " " not in sym:
                        seed_symbols.add(sym)
                    if getattr(a, "contract_symbol", None) and " " not in a.contract_symbol:
                        seed_symbols.add(a.contract_symbol)

        self._auto_subscribe_stream(list(seed_symbols))
        self._poller_thread = threading.Thread(
            target=self._run_loop,
            args=(interval_seconds,),
            name="AutoAlertEnginePoller",
            daemon=True,
        )
        self._poller_thread.start()

        fast_interval = float(os.environ.get("AUTO_ALERT_FAST_TIER_INTERVAL", "3.5"))
        self._in_flight_guardian_thread = threading.Thread(
            target=self._run_in_flight_guardian_loop,
            args=(fast_interval,),
            name="AutoAlertInFlightGuardian",
            daemon=True,
        )

        self._in_flight_guardian_thread.start()

        # Dedicated High-Frequency Index Options Scanner (runs every 10.0s during active market session)

        self._index_scanner_thread = threading.Thread(
            target=self._run_index_scanner_loop,
            args=(10.0,),
            name="AutoAlertIndexScanner",
            daemon=True,
        )

        self._index_scanner_thread.start()

        # Dedicated Non-Blocking Alert Persistence Worker (coalesces burst disk writes)

        self._save_worker_thread = threading.Thread(
            target=self._run_save_worker,
            name="AutoAlertPersistenceWorker",
            daemon=True,
        )

        self._save_worker_thread.start()

        logger.info(
            f"[AutoAlertEngine] Background poller started (interval={interval_seconds}s) + In-Flight Guardian ({fast_interval:.1f}s) + Index Scanner (10.0s) + Persistence Worker"
        )

    def stop_polling(self) -> None:
        """Stops background loop cleanly."""

        self._is_running = False

        self._stop_event.set()

        # Deregister live tick stream callbacks to eliminate listener memory leaks

        if getattr(self, "_domestic_listener_initialized", False):
            try:
                from market.websocket import ws_manager

                ws_manager.off_tick(self._on_domestic_tick)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] off_tick error: {e_suppressed}")

            self._domestic_listener_initialized = False

        if getattr(self, "_crypto_listener_initialized", False):
            try:
                from market.crypto_stream import crypto_stream

                crypto_stream.off_tick(self._on_crypto_tick)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] crypto off_tick error: {e_suppressed}")

            self._crypto_listener_initialized = False

        if self._poller_thread and self._poller_thread.is_alive():
            try:
                self._poller_thread.join(timeout=1.5)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        self._poller_thread = None

        if self._in_flight_guardian_thread and self._in_flight_guardian_thread.is_alive():
            try:
                self._in_flight_guardian_thread.join(timeout=1.0)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        self._in_flight_guardian_thread = None

        if (
            hasattr(self, "_index_scanner_thread")
            and self._index_scanner_thread
            and self._index_scanner_thread.is_alive()
        ):
            try:
                self._index_scanner_thread.join(timeout=1.0)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        self._index_scanner_thread = None

        # Synchronous persistence flush on shutdown

        try:
            self._save(sync=True)
            self._shutdown_flushed = True

        except Exception as e_flush:
            logger.debug(f"[AutoAlertEngine] Shutdown save flush notice: {e_flush}")

        if (
            hasattr(self, "_save_worker_thread")
            and self._save_worker_thread
            and self._save_worker_thread.is_alive()
        ):
            try:
                self._save_worker_thread.join(timeout=1.0)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        self._save_worker_thread = None

        impulse_executor = getattr(self, "_impulse_scan_executor", None)
        if impulse_executor is not None:
            try:
                aae_facade()._shutdown_executor_nonblocking(impulse_executor)
            except Exception as e_suppressed:
                logger.debug(
                    f"[AutoAlertEngine] Impulse executor shutdown suppressed: {e_suppressed}"
                )
            self._impulse_scan_executor = None

        index_executor = getattr(self, "_index_scan_executor", None)
        if index_executor is not None:
            try:
                aae_facade()._shutdown_executor_nonblocking(index_executor)
            except Exception as e_suppressed:
                logger.debug(
                    f"[AutoAlertEngine] Index scan executor shutdown suppressed: {e_suppressed}"
                )
            self._index_scan_executor = None

        scan_pools = getattr(self, "_persistent_scan_pools", None)
        if isinstance(scan_pools, dict) and scan_pools:
            for pool_key, entry in list(scan_pools.items()):
                try:
                    pool_exec = entry[0] if isinstance(entry, tuple) else entry
                    aae_facade()._shutdown_executor_nonblocking(pool_exec)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[AutoAlertEngine] Persistent pool {pool_key} shutdown suppressed: {e_suppressed}"
                    )
            scan_pools.clear()

        logger.info("[AutoAlertEngine] Background poller stopped cleanly")
        if os.environ.get("CHANAKYA_TESTING") != "1" and not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                from engine.host_sentinel import host_sentinel

                host_sentinel.allow_sleep()
            except Exception as e_sentinel:
                logger.debug(f"[AutoAlertEngine] Host sentinel stop cleanup note: {e_sentinel}")

    def _run_in_flight_guardian_loop(self, interval: float = 3.0) -> None:
        """

        High-Frequency In-Flight Trade Guardian Thread (Decoupled Sub-3-Second Monitor).

        Dedicated exclusively to monitoring active in-flight trades (IGNITED or active partial milestones).

        Does NOT run heavy universe scans. Fetches micro-batch quotes in <50ms with URGENT priority

        and immediately evaluates invalidations, target milestones, and trailing ratchets with sub-second reactivity.

        """

        logger.info(
            "[AutoAlertEngine] High-Frequency In-Flight Guardian thread active (interval=%.1fs)",
            interval,
        )

        while self._is_running and not self._stop_event.is_set():
            try:
                # 1. Quick lock inspection: are there any active in-flight trades or PRIMED radar candidates?

                with self._lock:
                    active_trades = [
                        a
                        for a in self._alerts
                        if not a.is_archived
                        and not a.is_invalidated
                        and a.stage
                        not in (
                            "INVALIDATED",
                            "COMPLETED",
                            "EXPIRED",
                            "TARGET_ACHIEVED",
                            "RUNNER_EXIT",
                            "EARLY_WARNING",
                            "STALK",
                            "PRIMED",
                        )
                        and not (a.environment == "TEST" or not a.is_live)
                    ]

                    # Fast-Tier (3-5s): Dedicated to active in-flight trades + current-session PRIMED radar (<0.35% proximity)

                    today_str = aae_facade().datetime.now(IST).strftime("%Y-%m-%d")

                    fast_radar = [
                        a
                        for a in self._alerts
                        if not a.is_invalidated
                        and not a.is_archived
                        and a.stage == "PRIMED"
                        and (not a.created_at or a.created_at[:10] >= today_str)
                        and not (a.environment == "TEST" or not a.is_live)
                    ]

                    monitored_trades = active_trades + fast_radar

                if not monitored_trades:
                    # Sleep when no active in-flight positions or pending primed radar setups

                    self._stop_event.wait(interval)

                    continue

                # 2. Extract active exchanges from currently monitored setups

                active_exchanges = list({(a.exchange or "NSE").upper() for a in monitored_trades})

                # Only evaluate open markets (exempt 24x7 crypto)

                from market.calendar import is_market_open

                open_exchanges = [
                    e
                    for e in active_exchanges
                    if e in ("CRYPTO", "BINANCE", "DERIBIT") or is_market_open(e)
                ]

                if not open_exchanges:
                    self._stop_event.wait(interval)

                    continue

                # 3. Single unified high-priority quote batch for active and primed setups (pure WebSocket stream, zero REST calls)

                try:
                    quotes_map = self._batch_refresh_quotes(
                        monitored_trades, priority="URGENT", ws_only=True
                    )

                except TypeError:
                    quotes_map = self._batch_refresh_quotes(monitored_trades)

                # 4. Sub-second evaluation of breakouts, safety, and target milestones using the shared quotes map:

                if fast_radar:
                    self.check_and_ignite_early_warnings(
                        exchanges=open_exchanges, quotes_map=quotes_map
                    )

                if active_trades:
                    self.check_and_alert_invalidations(
                        exchanges=open_exchanges, quotes_map=quotes_map
                    )

                    self.check_and_alert_in_flight_decay(
                        exchanges=open_exchanges, quotes_map=quotes_map
                    )

                    self.check_and_alert_targets_and_trailing(
                        exchanges=open_exchanges,
                        quotes_map=quotes_map,
                        skip_early_warning_check=bool(fast_radar),
                    )

                # 5. Deterministic Phase 1B B14 Portfolio MTM & Feed Heartbeat Circuit Breaker Check
                if os.environ.get("CHANAKYA_TESTING") != "1":
                    try:
                        from engine.kill_switch import get_portfolio_circuit_breaker
                        from market.feed_watchdog import get_feed_watchdog

                        pcb = get_portfolio_circuit_breaker()
                        wd = get_feed_watchdog()
                        if wd is not None and hasattr(wd, "seconds_since_last_tick"):
                            ws_age = float(wd.seconds_since_last_tick() or 0.0)
                            if ws_age > 0:
                                pcb.evaluate_l5_infra(ws_age_seconds=ws_age)
                    except Exception as e_cb:
                        logger.debug(f"[AutoAlertEngine] Circuit breaker heartbeat note: {e_cb}")

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] In-Flight Guardian tick error: {e}")

            self._stop_event.wait(interval)

    def _run_index_scanner_loop(self, interval: float = 10.0) -> None:
        """

        High-Frequency Dedicated Index Options Scanner Thread (Sub-10s Latency).

        Dedicated exclusively to scanning the 5 liquid Indian indices:

        NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX.

        Decoupled from the heavy 45s equity universe poller, ensuring index breakout

        and reversal ignition signals fire within seconds of crossing key levels.

        """

        logger.info(
            f"[AutoAlertEngine] High-Frequency Index Options Scanner thread active (interval={interval:.1f}s)"
        )

        # Bounded cold-boot readiness barrier (up to 10s) so initial live scan waits for
        # OCM chains & MarketMatrix backfill rather than hitting 10-12s detector timeouts.
        is_test_runner_boot = bool(
            os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
        )
        if not is_test_runner_boot and self._is_running and not self._stop_event.is_set():
            try:
                import threading
                import time

                from engine.market_matrix import get_market_matrix
                from engine.session_rehydrator import (
                    ensure_session_rehydrated,
                    is_session_rehydrated,
                )
                from market.oc_manager import get_oc_manager

                if not is_session_rehydrated():
                    threading.Thread(
                        target=lambda: ensure_session_rehydrated(allow_rest_gap_fill=True),
                        daemon=True,
                        name="IndexLoop-SessionRehydrate",
                    ).start()

                ocm_boot = get_oc_manager()
                mm_boot = get_market_matrix()
                deadline_boot = time.monotonic() + 15.0
                while (
                    self._is_running
                    and not self._stop_event.is_set()
                    and time.monotonic() < deadline_boot
                ):
                    has_chain = any(
                        bool(ocm_boot.get_cached_chain(s)) for s in ("NIFTY", "BANKNIFTY", "SENSEX")
                    )
                    rehydrated = is_session_rehydrated()
                    has_bars = (
                        mm_boot.get_completed_bar_count("NIFTY", "5m") >= 5
                        or mm_boot.get_completed_bar_count("BANKNIFTY", "5m") >= 5
                    ) and (mm_boot.get_completed_bar_count("NIFTY", "1m") >= 5 or rehydrated)
                    if has_chain and has_bars and rehydrated:
                        break
                    self._stop_event.wait(0.5)
            except Exception as exc_boot:
                logger.debug(f"[AutoAlertEngine] Index scanner warmup barrier skipped: {exc_boot}")

        while self._is_running and not self._stop_event.is_set():
            try:
                now_ist = aae_facade().datetime.now(IST)

                from market.calendar import is_market_open

                from market.rule_schedule import intraday_entry_cutoff as _idx_entry_cutoff

                _idx_cutoff_t = _idx_entry_cutoff(now_ist.date(), is_derivative=True)
                # Active equity/NFO index window: 09:15:05 IST through effective-dated derivative entry cutoff
                is_active_index_window = (
                    is_market_open("NSE", ref_dt=now_ist)
                    and (
                        now_ist.hour > 9
                        or (
                            now_ist.hour == 9
                            and (
                                now_ist.minute > 15
                                or (now_ist.minute == 15 and now_ist.second >= 5)
                            )
                        )
                    )
                    and now_ist.time() <= _idx_cutoff_t
                )

                from engine.alert_preferences import alert_preferences

                fno_allowed = not (
                    alert_preferences.is_segment_globally_disabled("FNO")
                    or alert_preferences.is_segment_globally_disabled("FNO_INDEX")
                )

                if is_active_index_window and fno_allowed:
                    try:
                        _idx_policy = aae_facade().get_discovery_policy()
                        index_targets = list(
                            aae_facade().resolve_desk_index_roots(
                                _idx_policy,
                                getattr(
                                    self,
                                    "_watched_indices",
                                    ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"],
                                ),
                            )
                        )

                        quotes_map = self._get_cycle_quotes(index_targets)

                        chains_map: dict[str, Any] = {}
                        ohlcv_map: dict[str, Any] = {}
                        try:
                            from market.oc_manager import get_oc_manager

                            oc_mgr = get_oc_manager()
                            for _isym in index_targets:
                                _ch = oc_mgr.get_cached_chain(_isym)
                                if _ch:
                                    chains_map[_isym] = _ch
                        except Exception as e_oc_w:
                            logger.debug(f"[AutoAlertEngine] Index chain warm skipped: {e_oc_w}")
                        try:
                            from market.ohlcv_utils import get_fresh_ram_candles

                            for _isym in index_targets:
                                _ex = self._resolve_index_exchange(_isym)
                                _df5 = get_fresh_ram_candles(
                                    _isym,
                                    timeframe="5m",
                                    limit=80,
                                    exchange=_ex,
                                    max_age_sec=720.0,
                                    min_bars=5,
                                )
                                if _df5 is None:
                                    _df5 = self._get_cached_index_ohlcv(
                                        _isym, interval="5minute", exchange=_ex
                                    )
                                if _df5 is not None and not _df5.empty:
                                    ohlcv_map[f"{_isym}:5m"] = _df5
                                    _canon_isym = aae_facade().canonical_alert_symbol(_isym)
                                    ohlcv_map[f"{_canon_isym}:5m"] = _df5
                                    ohlcv_map[_isym] = _df5
                                    try:
                                        from engine.feature_bus import compute_shared_features

                                        compute_shared_features(_canon_isym, _df5, timeframe="5m")
                                    except Exception as e_fb_warm:
                                        logger.debug(
                                            f"[AutoAlertEngine] FeatureStore warm skipped for {_canon_isym}: {e_fb_warm}"
                                        )
                        except Exception as e_oh_w:
                            logger.debug(f"[AutoAlertEngine] Index OHLCV warm skipped: {e_oh_w}")

                        # Scan opening drives during the opening window (09:15 to 09:35 IST)
                        if now_ist.hour == 9 and now_ist.minute <= 35:
                            self.scan_opening_drives(quotes_map=quotes_map, indices_only=True)

                        # Run core independent index detectors concurrently across pre-warmed caches
                        import concurrent.futures

                        _idx_exec = getattr(self, "_index_scan_executor", None)
                        if _idx_exec is None:
                            _idx_exec = concurrent.futures.ThreadPoolExecutor(
                                max_workers=6, thread_name_prefix="idx-loop-worker"
                            )
                            self._index_scan_executor = _idx_exec

                        _idx_tasks = [
                            (
                                "index_micro_scalp",
                                lambda qm=quotes_map, cm=dict(chains_map), om=dict(ohlcv_map), ts=list(index_targets): (
                                    self.scan_index_micro_scalp(
                                        quotes_map=qm,
                                        chains_map=cm,
                                        ohlcv_map=om,
                                        target_symbols=ts,
                                    )
                                ),
                            ),
                            (
                                "index_contagion",
                                lambda qm=quotes_map: self.scan_index_contagion(quotes_map=qm),
                            ),
                            (
                                "smt_sweeps",
                                lambda qm=quotes_map, cm=dict(chains_map): self.scan_smt_sweeps(
                                    quotes_map=qm, chains_map=cm
                                ),
                            ),
                            (
                                "index_calls",
                                lambda qm=quotes_map, cm=dict(chains_map), om=dict(ohlcv_map), ts=list(index_targets): (
                                    self.scan_index_call_setups(
                                        quotes_map=qm,
                                        chains_map=cm,
                                        ohlcv_map=om,
                                        target_symbols=ts,
                                    )
                                ),
                            ),
                            (
                                "index_puts",
                                lambda qm=quotes_map, cm=dict(chains_map), om=dict(ohlcv_map), ts=list(index_targets): (
                                    self.scan_index_put_setups(
                                        quotes_map=qm,
                                        chains_map=cm,
                                        ohlcv_map=om,
                                        target_symbols=ts,
                                    )
                                ),
                            ),
                            (
                                "gamma_blasts",
                                lambda qm=quotes_map, cm=dict(chains_map): self.scan_gamma_blasts(
                                    indices_only=True, quotes_map=qm, chains_map=cm
                                ),
                            ),
                        ]
                        _futs = [
                            _idx_exec.submit(self._run_detector_singleflight, name, fn)
                            for name, fn in _idx_tasks
                        ]
                        _, _not_done_idx = concurrent.futures.wait(_futs, timeout=14.0)
                        if _not_done_idx:
                            from engine.scan_scheduler import retire_executor_if_stalled

                            retire_executor_if_stalled(
                                self, "_index_scan_executor", list(_not_done_idx)
                            )

                        # High-Frequency Index Precursor Coiling Radar (10s dedicated scan)
                        if not _idx_policy.index_gg4_desk:
                            try:
                                self.scan_precursor_radars(segment="INDEX", top_n=5)

                            except Exception as e_pr:
                                logger.debug(
                                    f"[AutoAlertEngine] HF Index precursor scan error: {e_pr}"
                                )

                        _is_pullback_window = (
                            now_ist.hour > 10 or (now_ist.hour == 10 and now_ist.minute >= 15)
                        ) and (now_ist.hour < 14 or (now_ist.hour == 14 and now_ist.minute <= 30))

                        if _is_pullback_window:
                            try:
                                self.scan_trend_day_pullbacks(
                                    indices_only=True, quotes_map=quotes_map
                                )

                            except Exception as e_pb:
                                logger.debug(
                                    f"[AutoAlertEngine] HF Index trend pullback error: {e_pb}"
                                )

                        # S2_PM_PB_CR window (11:45 - 14:15 IST): run fast 10s IB/S2 index scan
                        _is_s2_pb_window = (
                            (now_ist.hour == 11 and now_ist.minute >= 45)
                            or (now_ist.hour in (12, 13))
                            or (now_ist.hour == 14 and now_ist.minute <= 15)
                        )
                        if _is_s2_pb_window:
                            try:
                                self.scan_initial_balance_setups(
                                    quotes_map=quotes_map,
                                    ohlcv_map=ohlcv_map,
                                    chains_map=chains_map,
                                    indices_only=True,
                                )
                            except Exception as e_s2:
                                logger.debug(
                                    f"[AutoAlertEngine] HF Index S2 IB pullback error: {e_s2}"
                                )

                        # S1_0DTE_BO_EMA opens at 12:35 IST; run fast 10s index thrust scan from 12:35 through Power Hour
                        _is_s1_0dte_pm = (now_ist.hour == 12 and now_ist.minute >= 35) or (
                            now_ist.hour == 13 and now_ist.minute < 15
                        )
                        _is_power_hour = (
                            (now_ist.hour == 13 and now_ist.minute >= 15)
                            or (now_ist.hour == 14)
                            or (now_ist.hour == 15 and now_ist.minute <= 10)
                        )

                        if _is_s1_0dte_pm:
                            try:
                                self.scan_afternoon_thrusts(
                                    indices_only=True,
                                    quotes_map=quotes_map,
                                    targets=index_targets,
                                    ohlcv_map=ohlcv_map,
                                )
                            except Exception as e_s1:
                                logger.debug(
                                    f"[AutoAlertEngine] S1 0DTE PM thrust scan error: {e_s1}"
                                )

                        if _is_power_hour:
                            try:
                                # Dedicated Power Hour squeeze scan — re-evaluates midday coils

                                # built during 11:30–13:15 for PM breakout ignition.

                                # scan_squeeze_breakouts() internally prioritizes index targets.

                                self.scan_squeeze_breakouts(
                                    targets=index_targets, quotes_map=quotes_map
                                )

                                self.scan_afternoon_thrusts(
                                    indices_only=True,
                                    quotes_map=quotes_map,
                                    targets=index_targets,
                                    ohlcv_map=ohlcv_map,
                                )

                            except Exception as e_ph:
                                logger.debug(
                                    f"[AutoAlertEngine] Power Hour squeeze scan error: {e_ph}"
                                )

                    except Exception as e_fast:
                        logger.debug(f"[AutoAlertEngine] HF Index scan error: {e_fast}")

                # MCX Commodity Fast Scan during Golden Hours (17:30 - 22:30 IST)

                is_golden_hours_window = (
                    is_market_open("MCX", ref_dt=now_ist)
                    and (now_ist.hour > 17 or (now_ist.hour == 17 and now_ist.minute >= 30))
                    and (now_ist.hour < 22 or (now_ist.hour == 22 and now_ist.minute <= 30))
                )

                commodity_allowed = not alert_preferences.is_segment_globally_disabled("COMMODITY")

                if is_golden_hours_window and commodity_allowed:
                    try:
                        comm_targets = (
                            self.watched_commodities
                            if getattr(self, "watched_commodities", None)
                            else ["CRUDEOIL", "NATURALGAS", "GOLD", "SILVER", "COPPER", "ZINC"]
                        )
                        self.scan_commodities_now(targets=comm_targets)

                    except Exception as e_comm_fast:
                        logger.debug(
                            f"[AutoAlertEngine] HF MCX Golden Hours scan error: {e_comm_fast}"
                        )

            except Exception as e_loop:
                logger.warning(f"[AutoAlertEngine] HF Index/MCX scan loop error: {e_loop}")

            # Relax polling when neither daytime index nor evening golden hours are active

            idx_sleep = (
                interval
                if (is_active_index_window or is_golden_hours_window)
                else max(interval, 30.0)
            )

            self._stop_event.wait(idx_sleep)
