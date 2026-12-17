"""
engine/pipeline/engine_parts/scan_nfo_prep.py — NFO scan cycle target selection, OHLCV batch, FeatureBus & chain warmup.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Optional

from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanNfoPrepMixin:
    def _scan_equity_nfo_prepare(self, state: Any) -> Optional[list[Any]]:
        targets = state.targets
        session = aae_facade().get_current_ist_session()
        is_test = (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        if not session.get("equity_nfo") and not is_test:
            logger.debug(
                "[AutoAlertEngine] scan_equity_nfo_now skipped: Market session is closed for domestic Equity & NFO."
            )
            return []

        _cycle_t0 = aae_facade().time.perf_counter()
        _stage_timings: dict[str, float] = {}
        _t_stage = _cycle_t0

        _cycle_policy = aae_facade().get_discovery_policy()
        _is_gg4_desk = _cycle_policy.index_gg4_desk
        _is_screener_desk = _cycle_policy.index_screener_desk
        # Step 1: Pre-fetch cycle quotes map (< 300ms) for watched universe
        _cycle_q_syms = aae_facade().resolve_desk_quote_symbols(
            _cycle_policy, self.watched_equities if _is_screener_desk else None
        )
        quotes_map = (
            self._get_cycle_quotes(_cycle_q_syms) if _cycle_q_syms else self._get_cycle_quotes()
        )
        _stage_timings["quotes"] = round(aae_facade().time.perf_counter() - _t_stage, 2)
        _t_stage = aae_facade().time.perf_counter()
        chains_map: dict[str, Any] = {}
        ohlcv_map: dict[str, Any] = {}

        # Step 1.2: Pre-warm chains_map and ohlcv_map for all active index contracts
        try:
            from engine.pipeline.universe_scheduler import warm_index_cycle_context

            warm_index_cycle_context(
                aae_facade().resolve_desk_index_roots(
                    _cycle_policy, getattr(self, "_watched_indices", None)
                ),
                chains_map=chains_map,
                ohlcv_map=ohlcv_map,
                resolve_exchange_fn=self._resolve_index_exchange,
                get_index_ohlcv_fn=self._get_cached_index_ohlcv,
            )
        except Exception as _e_chain_warm:
            logger.debug(f"[AutoAlertEngine] Pre-warming chains_map suppressed: {_e_chain_warm}")
        _stage_timings["idx_warm"] = round(aae_facade().time.perf_counter() - _t_stage, 2)
        _t_stage = aae_facade().time.perf_counter()

        # Step 1.3: Single-Pass Shared OHLCV + FeatureBus Snapshot for Top F&O Equities
        if not is_test and not _is_gg4_desk:
            try:
                _eq_pool = list(self.watched_equities)
                _ram_frames = self._get_ram_5m_ohlcv_map(_eq_pool)
                if _ram_frames:
                    ohlcv_map.update(_ram_frames)
                _batch_focus: list[str] = []
                try:
                    from engine.market_matrix import get_market_matrix

                    _batch_focus.extend(get_market_matrix().get_top_velocity_symbols(top_n=35))
                except Exception as _e_tv:
                    logger.debug(f"[AutoAlertEngine] Top velocity symbols lookup skipped: {_e_tv}")
                for _cand_eq in _eq_pool[:35]:
                    _c_clean = aae_facade().canonical_alert_symbol(_cand_eq).upper()
                    if _c_clean not in _batch_focus:
                        _batch_focus.append(_c_clean)
                _batch_focus = _batch_focus[:40]
                if _batch_focus:
                    try:
                        from engine.eod_store import get_cached_ohlcv_batch

                        _daily_batch = get_cached_ohlcv_batch(_batch_focus, days=60)
                        for _bsym, _bdf in (_daily_batch or {}).items():
                            if _bdf is not None and len(_bdf) > 0:
                                _bc = aae_facade().canonical_alert_symbol(_bsym).upper()
                                ohlcv_map.setdefault(_bc, _bdf)
                                ohlcv_map.setdefault(f"{_bc}:day", _bdf)
                    except Exception as _e_batch:
                        logger.debug(f"[AutoAlertEngine] Batch EOD snapshot skipped: {_e_batch}")
            except Exception as _e_warm_eq:
                logger.debug(f"[AutoAlertEngine] Single-pass equity snapshot skipped: {_e_warm_eq}")
        _stage_timings["eq_ohlcv"] = round(aae_facade().time.perf_counter() - _t_stage, 2)
        _t_stage = aae_facade().time.perf_counter()

        # Step 1.5: Dynamic Top Mover Prioritization via bounded pipeline scheduler:
        from engine.streaming_screener import run_cycle_streaming_screener_sync

        stream_coil_focus, stream_ign_focus = run_cycle_streaming_screener_sync(
            self,
            is_test=is_test,
            is_gg4_desk=_is_gg4_desk,
        )

        if (
            quotes_map
            and not _is_gg4_desk
            and not getattr(self, "_override_watched_equities", False)
        ):
            try:
                from engine.pipeline.universe_scheduler import prioritize_equities_by_velocity

                self._prioritized_equities = prioritize_equities_by_velocity(
                    list(self.watched_equities),
                    quotes_map,
                    rotate_tbt=True,
                    ohlcv_map=ohlcv_map,
                )
            except Exception as e_sort:
                logger.debug(f"[AutoAlertEngine] Dynamic equity prioritization skipped: {e_sort}")

        # Step 1.8: In-Memory Universe Velocity Rotator (Frontier 4):
        try:
            active_cycle_targets = self._get_prioritized_targets(
                max_targets=35, quotes_map=quotes_map, ohlcv_map=ohlcv_map
            )
        except TypeError:
            active_cycle_targets = self._get_prioritized_targets(max_targets=35)
        _stage_timings["targets"] = round(aae_facade().time.perf_counter() - _t_stage, 2)
        _t_stage = aae_facade().time.perf_counter()

        # Step 1.8b: Pre-compute Shared FeatureBus vectors ONLY for prioritized cycle symbols
        features_map: dict[str, Any] = {}
        try:
            from engine.feature_bus import compute_shared_features
            from engine.pipeline.universe_scheduler import precompute_cycle_features

            _feat_syms = list(
                getattr(
                    self,
                    "_watched_indices",
                    ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"),
                )
            ) + list(active_cycle_targets or ())
            features_map = precompute_cycle_features(
                ohlcv_map,
                active_symbols=_feat_syms,
                compute_fn=compute_shared_features,
            )
        except Exception as _e_fb:
            logger.debug(f"[AutoAlertEngine] Cycle FeatureBus warmup skipped: {_e_fb}")
        self._last_cycle_features_map = features_map
        self._last_cycle_ohlcv_map = ohlcv_map
        self._last_cycle_ohlcv_map_ts = aae_facade().time.monotonic()
        _stage_timings["features"] = round(aae_facade().time.perf_counter() - _t_stage, 2)
        _t_stage = aae_facade().time.perf_counter()

        # Step 1.9: Bounded concurrent chains_map pre-warm ONLY for active moving targets
        if active_cycle_targets:
            try:
                from engine.pipeline.universe_scheduler import warm_cycle_target_chains

                _idx_w_set = {
                    aae_facade().canonical_alert_symbol(s).upper()
                    for s in getattr(
                        self,
                        "_watched_indices",
                        ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"),
                    )
                }
                _chain_candidates: list[str] = []
                for _tgt in active_cycle_targets:
                    _c_tgt = aae_facade().canonical_alert_symbol(_tgt).upper()
                    if _c_tgt not in _idx_w_set and quotes_map:
                        _q_w = (
                            quotes_map.get(f"NSE:{_c_tgt}")
                            or quotes_map.get(_c_tgt)
                            or quotes_map.get(_tgt)
                        )
                        if (
                            _q_w is not None
                            and abs(float(getattr(_q_w, "change_pct", 0.0) or 0.0)) < 0.35
                        ):
                            continue
                    _chain_candidates.append(_tgt)
                self._active_cycle_shared_equities = (
                    aae_facade().time.monotonic() + 35.0,
                    [
                        c
                        for c in (_chain_candidates or ())
                        if aae_facade().canonical_alert_symbol(c).upper() not in _idx_w_set
                    ],
                )
                warm_cycle_target_chains(
                    _chain_candidates,
                    chains_map=chains_map,
                    watched_indices=tuple(_idx_w_set),
                    max_equity_chains=0 if _is_gg4_desk else (8 if _is_screener_desk else 10),
                    max_workers=3,
                    wall_budget_sec=8.0,
                )
                try:
                    from engine.pipeline.universe_scheduler import (
                        prewarm_expiry_week_next_month_chains,
                    )

                    prewarm_expiry_week_next_month_chains(
                        _chain_candidates,
                        chains_map=chains_map,
                        watched_indices=tuple(_idx_w_set),
                        wall_budget_sec=4.0,
                    )
                except Exception as _e_nm:
                    logger.debug(
                        f"[AutoAlertEngine] Next-month expiry chain pre-warm skipped: {_e_nm}"
                    )
            except Exception as _ce_tgt:
                logger.debug(f"[AutoAlertEngine] Bounded tgt_chains warm skipped: {_ce_tgt}")
        _stage_timings["tgt_chains"] = round(aae_facade().time.perf_counter() - _t_stage, 2)
        _t_stage = aae_facade().time.perf_counter()

        # Step 1.9b: Stagger heavy secondary scanners out of the very first cold-boot cycle (t=0)
        # so Fast Tier + Index + core Breakout/SMC finish well inside the 45s SLA without FyersRateGate starvation.
        if not is_test and not getattr(self, "_cold_stagger_seeded", False):
            self._cold_stagger_seeded = True
            if not hasattr(self, "_detector_last_run"):
                self._detector_last_run = {}
            _now_stagger = aae_facade().time.time()
            _stagger_map = {
                "institutional_reversal": 35.0,
                "chart_patterns": 45.0,
                "defined_risk_neutral": 35.0,
                "patterns": 60.0,
                "pairs_arbitrage": 85.0,
                "asymmetric": 85.0,
                "precursor": 85.0,
            }
            for _s_name, _s_off in _stagger_map.items():
                if _s_name not in self._detector_last_run:
                    self._detector_last_run[_s_name] = _now_stagger - _s_off

            if not getattr(self, "_intraday_prewarm_started", False) and not _is_gg4_desk:
                self._intraday_prewarm_started = True
                _eq_watched = list(getattr(self, "watched_equities", []) or [])
                _neutral_seeds = [
                    s
                    for s in ("RELIANCE", "TCS", "INFY", "BSE", "MCX", "HDFCBANK")
                    if s in _eq_watched
                ]
                _warm_syms = list(
                    dict.fromkeys(
                        list(
                            aae_facade().resolve_desk_index_roots(
                                _cycle_policy,
                                ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"),
                            )
                        )
                        + self._rank_candidates_by_velocity(
                            _eq_watched,
                            quotes_map=quotes_map,
                        )[:14]
                        + _neutral_seeds
                    )
                )

                def _bg_warm_15m() -> None:
                    for w_sym in _warm_syms:
                        stop_ev = getattr(self, "_stop_event", None)
                        if stop_ev is not None and stop_ev.is_set():
                            break
                        clean_w = aae_facade().canonical_alert_symbol(w_sym)
                        exch_w = "BSE" if clean_w in ("SENSEX", "BANKEX") else "NSE"
                        self._get_shared_intraday_df(
                            clean_w,
                            exch_w,
                            interval="15m",
                            days=5,
                            min_bars=15,
                            is_test_env=False,
                        )
                        aae_facade().time.sleep(0.12)

                threading.Thread(
                    target=_bg_warm_15m, daemon=True, name="chanakya-intraday-prewarm"
                ).start()

        # Step 1.95 (Milestone D): Pre-Trigger Armed Level State Machine & TBT Scout Promotion
        # Guarded under an explicit 12s deadline in UniverseScheduler so REST hydration/enrichment cannot starve Step 2.
        pre_armed_results: list[AutoAlert] = []
        if not is_test:
            try:
                from engine.pipeline.universe_scheduler import run_armed_radar_pretrigger_pass

                _idx_arm_roots = list(
                    aae_facade().resolve_desk_index_roots(
                        _cycle_policy, getattr(self, "_watched_indices", None)
                    )
                )
                shadow_syms = list(
                    dict.fromkeys(
                        _idx_arm_roots
                        + list(stream_coil_focus)
                        + list(stream_ign_focus)
                        + (
                            []
                            if _is_gg4_desk
                            else list(active_cycle_targets[:20] if active_cycle_targets else [])
                        )
                    )
                )
                pre_armed_results.extend(
                    run_armed_radar_pretrigger_pass(
                        shadow_syms=shadow_syms,
                        ohlcv_map=ohlcv_map,
                        features_map=features_map,
                        quotes_map=quotes_map,
                        get_shared_intraday_df_fn=self._get_shared_intraday_df,
                        generate_alert_id_fn=aae_facade().generate_alert_id,
                        alert_cls=aae_facade().AutoAlert,
                        enrich_fno_fn=self._enrich_fno_contract_if_applicable,
                        record_alert_fn=self.record_alert,
                        pool_tls=getattr(self, "_pool_tls", None),
                        budget_sec=12.0,
                    )
                )
            except Exception as e_arm:
                logger.debug(f"[AutoAlertEngine] Pre-trigger armed radar pass note: {e_arm}")

        _stage_timings["armed_radar"] = round(aae_facade().time.perf_counter() - _t_stage, 2)
        _t_stage = aae_facade().time.perf_counter()
        if "_cycle_policy" in locals():
            state._cycle_policy = locals()["_cycle_policy"]
        if "_cycle_t0" in locals():
            state._cycle_t0 = locals()["_cycle_t0"]
        if "_is_gg4_desk" in locals():
            state._is_gg4_desk = locals()["_is_gg4_desk"]
        if "_is_screener_desk" in locals():
            state._is_screener_desk = locals()["_is_screener_desk"]
        if "_stage_timings" in locals():
            state._stage_timings = locals()["_stage_timings"]
        if "_t_stage" in locals():
            state._t_stage = locals()["_t_stage"]
        if "active_cycle_targets" in locals():
            state.active_cycle_targets = locals()["active_cycle_targets"]
        if "chains_map" in locals():
            state.chains_map = locals()["chains_map"]
        if "is_test" in locals():
            state.is_test = locals()["is_test"]
        if "ohlcv_map" in locals():
            state.ohlcv_map = locals()["ohlcv_map"]
        if "pre_armed_results" in locals():
            state.pre_armed_results = locals()["pre_armed_results"]
        if "quotes_map" in locals():
            state.quotes_map = locals()["quotes_map"]
        return None

    def scan_equity_nfo_now(self, targets: Optional[list[str]] = None) -> list[AutoAlert]:
        """Run all orthogonal equity and F&O detectors across cached cycle market data."""
        from engine.pipeline.engine_parts.scan_nfo_state import NfoScanState

        state = NfoScanState(targets=targets)
        early = self._scan_equity_nfo_prepare(state)
        if early is not None:
            return early
        return self._scan_equity_nfo_execute(state)
