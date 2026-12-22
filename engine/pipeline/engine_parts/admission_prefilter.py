"""
engine/pipeline/engine_parts/admission_prefilter.py — Pre-lock policy, Tier-1 sanity, session timing & lockout gates.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
import os
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
    MULTI_SESSION_HORIZONS,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineAdmissionPrefilterMixin:
    def _adm_prefilter(self, state: Any) -> Optional[bool]:
        alert = state.alert
        skip_post_mortem = state.skip_post_mortem
        bypass_tier1 = state.bypass_tier1
        _alert_date = self._alert_date

        _is_same_session = self._is_same_session

        now = aae_facade().time.time()

        now_t = aae_facade().datetime.now(IST).time()

        to_dispatch = None

        clean_target = self._clean_sym(alert.symbol)

        underlying_sym = (
            (alert.metrics or {}).get("underlying") if isinstance(alert.metrics, dict) else None
        )

        if not underlying_sym:
            for _idx_k in sorted(aae_facade()._INDEX_SYMS_SET, key=len, reverse=True):
                if clean_target.startswith(_idx_k):
                    underlying_sym = _idx_k

                    break

        if not underlying_sym:
            try:
                from market.quotes import _OPTION_PATTERN

                m = _OPTION_PATTERN.match(clean_target)

                underlying_sym = m.group(1) if m else clean_target

            except Exception:
                underlying_sym = clean_target

        env_val = str(getattr(alert, "environment", "") or "").upper()
        prov_val = str(
            (getattr(alert, "metrics", None) or {}).get("data_provenance", "")
            if isinstance(getattr(alert, "metrics", None), dict)
            else ""
        ).upper()
        is_sim = (
            (env_val in ("TEST", "SIMULATION"))
            or alert.alert_id.startswith(("test-", "sim-"))
            or prov_val in ("SYNTHETIC", "MOCK", "TEST")
        )

        is_test_runner = bool(
            ("PYTEST_CURRENT_TEST" in os.environ)
            or (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
        )

        # 00-POLICY: Unified Signal Policy Authority Gate

        is_fresh_setup = (
            not alert.is_invalidated
            and alert.stage
            not in ("TRAILING_UPDATE", "T1_ACHIEVED", "TARGET_ACHIEVED", "COMPLETED", "EXPIRED")
            and "TARGET" not in (alert.target_status or "")
        )

        _pre_policy_res = None
        _pre_policy_fp = None

        if is_fresh_setup and not is_sim:
            # Enrich with SharedFeatureBus BEFORE Policy & Snapshot so 00-POLICY sees live ATR/RVOL/AMT/lead-lag
            try:
                from engine.signal_enrichment import enrich_alert_with_feature_bus

                enrich_alert_with_feature_bus(alert)
            except Exception as e_fb:
                logger.debug(f"[AutoAlertEngine] Pre-policy feature bus enrichment note: {e_fb}")

            try:
                from engine.decision_snapshot import build_decision_snapshot_from_alert
                from engine.signal_policy import (
                    CURRENT_SIGNAL_POLICY_VERSION,
                    evaluate_candidate_policy,
                    build_policy_context_from_alert,
                )

                _ep_id = str(getattr(alert, "episode_id", "") or f"{alert.alert_id}-ep1")
                alert.episode_id = _ep_id
                alert.decision_version = int(getattr(alert, "decision_version", 1) or 1)
                _snap = build_decision_snapshot_from_alert(
                    alert, policy_version=CURRENT_SIGNAL_POLICY_VERSION
                )
                alert.decision_snapshot = _snap.to_dict()
                if isinstance(alert.metrics, dict):
                    alert.metrics["_decision_snapshot_hash"] = _snap.snapshot_hash
                    alert.metrics["_episode_id"] = _ep_id
                    alert.metrics["_decision_version"] = alert.decision_version

                policy_ctx = build_policy_context_from_alert(alert)

                policy_res = evaluate_candidate_policy(policy_ctx, alert)

                if policy_res.decision != "ACCEPT":
                    if hasattr(alert, "record_audit"):
                        if (
                            policy_res.blocking_gate
                            and policy_res.blocking_gate.gate_name == "QUALITY_GATE"
                        ):
                            alert.record_audit(
                                "QUALITY_GATE_VETOED",
                                policy_res.blocking_gate.reason,
                                actor="QUALITY_GATE",
                                details=policy_res.to_dict(),
                            )

                        event_lbl = (
                            "POLICY_HOLD" if policy_res.decision == "HOLD" else "POLICY_VETO"
                        )
                        alert.record_audit(
                            event_lbl,
                            policy_res.blocking_gate.reason
                            if policy_res.blocking_gate
                            else f"Blocked by signal policy ({policy_res.decision})",
                            actor="SIGNAL_POLICY_AUTHORITY",
                            details=policy_res.to_dict(),
                        )

                    logger.info(
                        f"[AutoAlertEngine] Signal Policy {policy_res.decision} for {alert.symbol} ({alert.alert_type}): "
                        f"{policy_res.blocking_gate.reason if policy_res.blocking_gate else 'Blocked'}"
                    )
                    try:
                        from engine.shadow_evaluator import shadow_evaluator

                        _bg_name = (
                            policy_res.blocking_gate.gate_name
                            if policy_res.blocking_gate
                            else str(policy_res.decision)
                        )
                        _bg_reason = (
                            policy_res.blocking_gate.reason
                            if policy_res.blocking_gate
                            else f"Blocked by signal policy ({policy_res.decision})"
                        )
                        shadow_evaluator.record_suppressed_candidate_once(
                            alert=alert,
                            suppressed_by_gate=f"SIGNAL_POLICY:{_bg_name}",
                            suppression_reason=_bg_reason,
                            feature_snapshot=_snap.to_feature_vector()
                            if hasattr(_snap, "to_feature_vector")
                            else {},
                        )
                    except Exception as e_shadow_pol:
                        logger.debug(
                            f"[AutoAlertEngine] Shadow capture on policy block skipped: {e_shadow_pol}"
                        )

                    return False

                else:
                    if hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "POLICY_ACCEPT",
                            f"Signal policy accepted ({policy_res.conviction_tier})",
                            actor="SIGNAL_POLICY_AUTHORITY",
                            details=policy_res.to_dict(),
                        )
                    from engine.pipeline.gate_evaluator import compute_alert_policy_fingerprint

                    _pre_policy_res = policy_res
                    _pre_policy_fp = compute_alert_policy_fingerprint(alert)

            except Exception as e_policy:
                logger.warning(
                    f"[AutoAlertEngine] Signal policy evaluation failed closed for {alert.symbol}: {e_policy}"
                )
                return False

        # 00-SANITY. Fast Tier-1 Deterministic Mathematical Sanity Gate (< 2ms, zero REST / zero AI)

        is_fresh_setup = (
            not alert.is_invalidated
            and alert.stage
            not in ("TRAILING_UPDATE", "T1_ACHIEVED", "TARGET_ACHIEVED", "COMPLETED", "EXPIRED")
            and "TARGET" not in (alert.target_status or "")
        )

        if is_fresh_setup and not is_sim:
            passed, failure_reason, _ = self._verify_tier1_cached(alert)

            if not passed:
                logger.info(
                    f"[AutoAlertEngine] Tier-1 Sanity Veto for {alert.symbol} ({alert.alert_type}): {failure_reason}"
                )

                return False

        # 00-FUT. Institutional Invariant Gate: Zero Futures Signals (Naked or Hedge)

        _c_sym = str(getattr(alert, "contract_symbol", "") or "").upper()

        _d_type = str(getattr(alert, "derivative_type", "") or "").upper()

        _p_veh = str(getattr(alert, "preferred_vehicle", "") or "").upper()

        _i_type = str(getattr(alert, "instrument_type", "") or "").upper()

        _p_deriv = str(getattr(alert, "primary_deriv", "") or "").upper()

        _aid_u = str(getattr(alert, "alert_id", "") or "").upper()

        _sym_u = str(getattr(alert, "symbol", "") or "").upper()

        _is_commodity_or_crypto = (
            str(getattr(alert, "exchange", "") or "").upper()
            in ("MCX", "CRYPTO", "BINANCE", "DERIBIT")
            or str(getattr(alert, "segment", "") or "").upper() in ("COMMODITY", "CRYPTO")
            or clean_target
            in ("COPPER", "ZINC", "ALUMINIUM", "LEAD", "GOLD", "SILVER", "CRUDEOIL", "NATURALGAS")
        )

        if not _is_commodity_or_crypto and (
            _d_type == "FUT"
            or _p_veh == "FUTURES"
            or _i_type == "FUTURES"
            or _p_deriv == "FUT"
            or _c_sym.endswith("FUT")
            or _c_sym.endswith("-FUT")
            or ":FUT" in _c_sym
            or ":FUT" in _sym_u
            or _sym_u.endswith("FUT")
            or "-FUT-" in _aid_u
            or _aid_u.endswith("-FUT")
        ):
            logger.info(
                f"[AutoAlertEngine] 🛑 Zero-Futures Invariant Veto: Blocking future signal {alert.symbol} ({_c_sym})"
            )

            return False

        # 00-0. Centralized Signal Data Integrity Invariant Gate

        if hasattr(alert, "validate_data_integrity") and callable(
            getattr(alert, "validate_data_integrity")
        ):
            try:
                res = alert.validate_data_integrity()

                if isinstance(res, (tuple, list)) and len(res) >= 2:
                    is_valid, inv_reason = res[0], res[1]

                    if not is_valid:
                        logger.warning(
                            f"[AutoAlertEngine] 🛑 Data Integrity Veto for {clean_target} ({alert.alert_type}): {inv_reason}"
                        )

                        try:
                            from engine.telemetry import record_event

                            record_event(
                                event_type="DATA_INTEGRITY_VETO",
                                component="auto_alert_engine",
                                reason=f"Data integrity veto: {inv_reason}",
                                severity="WARNING",
                                priority="P2",
                                details={
                                    "symbol": clean_target,
                                    "alert_id": alert.alert_id,
                                    "alert_type": alert.alert_type,
                                    "reason": inv_reason,
                                },
                            )

                        except Exception as e:
                            logger.debug(f"[AutoAlertEngine] emit_telemetry_event suppressed: {e}")

                        return False

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        # 00-CB. Institutional Detector Degradation Circuit Breaker & Kelly Governor

        if not is_sim:
            try:
                from engine.detector_circuit_breaker import detector_circuit_breaker

                allowed, multiplier, reason = detector_circuit_breaker.evaluate_alert_allowed(
                    alert.alert_type
                )

                if not allowed:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Detector Circuit Breaker HALTED for {clean_target} ({alert.alert_type}): {reason}"
                    )

                    return False

                if not isinstance(alert.details, dict):
                    alert.details = {}
                if "_raw_base_confidence" not in alert.details and alert.confidence is not None:
                    alert.details["_raw_base_confidence"] = int(alert.confidence)
                alert.details["_cb_multiplier"] = float(multiplier)

                if multiplier != 1.0:
                    orig_conf = int(alert.details.get("_raw_base_confidence", alert.confidence))

                    discounted = int(round(orig_conf * multiplier))
                    alert.confidence = max(1, min(92, discounted))

                    if multiplier < 1.0 and hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "CIRCUIT_BREAKER_PROBATION",
                            f"Detector probation: applied {multiplier:.2f}x confidence multiplier ({orig_conf} -> {alert.confidence}). {reason}",
                            actor="CIRCUIT_BREAKER",
                        )

            except Exception as e_cb:
                logger.warning(
                    f"[AutoAlertEngine] Detector circuit breaker check failed closed for {alert.alert_type}: {e_cb}"
                )
                return False

        # 00-RUNWAY through 00d-3: Delegated Pre-Scrutiny Validation, Feed Integrity & Normalization Stages
        from engine.pipeline.record_stages import run_pre_scrutiny_record_stages

        if not run_pre_scrutiny_record_stages(
            alert,
            clean_target=clean_target,
            underlying_sym=underlying_sym,
            is_sim=is_sim,
        ):
            return False

        # 00e. Tier-1 Deterministic Mathematical Sanity Gate (Perimeter Gate)

        # MUST run before any lock acquisition, deduplication, or state mutation (e.g. Step 1c).

        # Ensures mathematically invalid setups or macro-conflicting setups are vetoed in <2ms with 0 tokens.

        is_fresh_setup = (
            not alert.is_invalidated
            and alert.stage
            not in ("TRAILING_UPDATE", "T1_ACHIEVED", "TARGET_ACHIEVED", "COMPLETED", "EXPIRED")
            and "TARGET" not in (alert.target_status or "")
        )

        if is_fresh_setup and not is_sim:
            passed, failure_reason, sanity_flags = self._verify_tier1_cached(alert)

            if not passed:
                logger.info(
                    f"[AutoAlertEngine] 🛑 Tier-1 Sanity Perimeter Veto for {alert.symbol} ({alert.alert_type}): {failure_reason}"
                )

                return False

        # 00f-0 through 00f-1d: Delegated Post-Stop Lockout, Quarantine, Failure Breaker & Thesis Shield
        from engine.pipeline.record_stages import evaluate_post_stop_and_quarantine_gates

        _quarantine_ok, is_idx_target = evaluate_post_stop_and_quarantine_gates(
            self,
            alert,
            clean_target=clean_target,
            underlying_sym=underlying_sym,
            is_sim=is_sim,
            now_ts=now,
        )
        if not _quarantine_ok:
            return False

        # 00f-2. Active Opposing Direction Conflict Gate (Simultaneous Hedging / Whipsaw Defense):

        # Prevents contradictory in-flight recommendations on the same underlying within 30 minutes
        # across both Equity F&O AND Index F&O (NIFTY/BANKNIFTY/MIDCPNIFTY/FINNIFTY/SENSEX/BANKEX).
        _deferred_supremacy_targets: list[tuple[Any, bool, str, float, float, list[Any]]] = []
        if "_OPTION_PATTERN" in locals():
            state._OPTION_PATTERN = locals()["_OPTION_PATTERN"]
        if "_alert_date" in locals():
            state._alert_date = locals()["_alert_date"]
        if "_deferred_supremacy_targets" in locals():
            state._deferred_supremacy_targets = locals()["_deferred_supremacy_targets"]
        if "_idx_k" in locals():
            state._idx_k = locals()["_idx_k"]
        if "_is_same_session" in locals():
            state._is_same_session = locals()["_is_same_session"]
        if "_pre_policy_fp" in locals():
            state._pre_policy_fp = locals()["_pre_policy_fp"]
        if "_pre_policy_res" in locals():
            state._pre_policy_res = locals()["_pre_policy_res"]
        if "clean_target" in locals():
            state.clean_target = locals()["clean_target"]
        if "compute_alert_policy_fingerprint" in locals():
            state.compute_alert_policy_fingerprint = locals()["compute_alert_policy_fingerprint"]
        if "detector_circuit_breaker" in locals():
            state.detector_circuit_breaker = locals()["detector_circuit_breaker"]
        if "enrich_alert_with_feature_bus" in locals():
            state.enrich_alert_with_feature_bus = locals()["enrich_alert_with_feature_bus"]
        if "failure_reason" in locals():
            state.failure_reason = locals()["failure_reason"]
        if "is_fresh_setup" in locals():
            state.is_fresh_setup = locals()["is_fresh_setup"]
        if "is_idx_target" in locals():
            state.is_idx_target = locals()["is_idx_target"]
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        if "is_test_runner" in locals():
            state.is_test_runner = locals()["is_test_runner"]
        if "m" in locals():
            state.m = locals()["m"]
        if "now" in locals():
            state.now = locals()["now"]
        if "now_t" in locals():
            state.now_t = locals()["now_t"]
        if "passed" in locals():
            state.passed = locals()["passed"]
        if "sanity_flags" in locals():
            state.sanity_flags = locals()["sanity_flags"]
        if "shadow_evaluator" in locals():
            state.shadow_evaluator = locals()["shadow_evaluator"]
        if "to_dispatch" in locals():
            state.to_dispatch = locals()["to_dispatch"]
        if "underlying_sym" in locals():
            state.underlying_sym = locals()["underlying_sym"]
        return None

    def _adm_session_and_lockout(self, state: Any) -> Optional[bool]:
        alert = state.alert
        _OPTION_PATTERN = state._OPTION_PATTERN
        clean_target = state.clean_target
        is_sim = state.is_sim
        is_test_runner = state.is_test_runner
        m = state.m
        now_t = state.now_t
        underlying_sym = state.underlying_sym
        # 0a-0. Hard Fail-Closed Gate: Suppress Domestic Equity/NFO INTRADAY Setups Outside Market Hours

        # Intraday execution setups belong strictly to active trading sessions (09:15–15:30 IST).

        # Live domestic intraday setups must NEVER be recorded when markets are closed.

        # Non-intraday setups (SWING_SHORT, SWING_MID, POSITIONAL, MULTIBAGGER) can be planned off-market.

        if (
            not is_test_runner
            and (alert.time_horizon or "").upper() == "INTRADAY"
            and (alert.exchange or "NSE").upper() in ("NSE", "BSE", "NFO", "BFO", "")
            and alert.stage in ("IGNITED", "EARLY_WARNING")
        ):
            from engine.alerts import _is_market_hours

            if not _is_market_hours(alert.exchange or "NSE"):
                logger.info(
                    f"[AutoAlertEngine] 🛑 Suppressed off-market intraday alert for {clean_target} ({alert.alert_type}): "
                    f"Domestic market ({alert.exchange or 'NSE'}) is closed. Intraday execution signals are strictly "
                    f"reserved for active market hours (09:15–15:30 IST)."
                )

                return False

        # 0a-1. Market Session Timing Gate (Opening Range Discovery & Closing Cutoff)

        if (
            not is_test_runner
            and alert.stage in ("IGNITED", "EARLY_WARNING")
            and alert.alert_type
            in (
                "OPTIONS_MOMENTUM",
                "GAMMA_BLAST",
                "SQUEEZE_BREAKOUT",
                "SQUEEZE_BREAKDOWN",
                "INTRADAY_SPARK",
                "INTRADAY_BREAKOUT_SPARK",
                "INTRADAY_BREAKDOWN_SPARK",
                "VOLUME_EXPANSION",
                "INTRADAY_MOVER_IGNITED",
            )
        ):
            # 09:15 - 09:18 IST: Morning Opening Discovery Quiet Window (3-min auction settlement)

            # From 09:18 onwards, opening range is formed; allow verified high-volume momentum and index explosions.

            is_idx_alert = (getattr(alert, "segment", "") == "FNO_INDEX") or clean_target in (
                "NIFTY",
                "BANKNIFTY",
                "FINNIFTY",
                "MIDCPNIFTY",
                "SENSEX",
                "BANKEX",
            )

            quiet_cutoff = dtime(9, 18) if is_idx_alert else dtime(9, 20)

            if dtime(9, 15) <= now_t < quiet_cutoff:
                logger.info(
                    f"[AutoAlertEngine] 🛑 Suppressed opening auction breakout alert for {clean_target} ({alert.alert_type}): "
                    f"Market Opening Quiet Window (09:15–{(quiet_cutoff.strftime('%H:%M') if hasattr(quiet_cutoff, 'strftime') else str(quiet_cutoff))} IST) active to avoid auction whipsaws."
                )

                return False

            positional_exempt_types = (
                "SWING_TRADE",
                "POSITIONAL",
                "PRECURSOR_RADAR",
                "ASYMMETRIC_OPPORTUNITY",
                "MULTIBAGGER",
            )
            _is_positional = (
                alert.alert_type in positional_exempt_types
                or (getattr(alert, "time_horizon", "") or "").upper() in MULTI_SESSION_HORIZONS
            )

            _opt_entry_cutoff, _close_t, _is_exp_idx = self._resolve_intraday_option_runway(
                alert, clean_target, is_idx_alert, aae_facade().datetime.now(IST).date()
            )

            # Effective-dated closing cutoff for domestic equity/NFO intraday options

            if (
                alert.exchange in ("NSE", "BSE", "NFO", "BFO", "")
                and alert.alert_type in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
                and not _is_positional
                and now_t >= _opt_entry_cutoff
            ):
                logger.info(
                    f"[AutoAlertEngine] 🛑 Suppressed late-session intraday option alert for {clean_target} ({alert.alert_type}): "
                    f"Post-{_opt_entry_cutoff.strftime('%H:%M')} IST cutoff active (close={_close_t.strftime('%H:%M')}, expiring_index={_is_exp_idx})."
                )

                return False

            # ── Intraday Session Runway Cutoff Gates ─────────────────────────

            # Intraday trades must have sufficient session runway before effective-dated segment close.

            intraday_stock_momentum_types = (
                "OPTIONS_MOMENTUM",
                "GAMMA_BLAST",
                "SQUEEZE_BREAKOUT",
                "SQUEEZE_BREAKDOWN",
                "INTRADAY_SPARK",
                "INTRADAY_BREAKOUT_SPARK",
                "INTRADAY_BREAKDOWN_SPARK",
                "VOLUME_EXPANSION",
                "INTRADAY_MOVER_IGNITED",
            )

            _is_domestic_equity_nfo = alert.exchange in ("NSE", "BSE", "NFO", "BFO", "")

            _is_commodity_currency = alert.exchange in ("MCX", "CDS") or getattr(
                alert, "segment", ""
            ) in ("COMMODITY", "CURRENCY", "CRYPTO")

            _is_index_hedge = is_idx_alert

            # Runway Cutoff Gates dynamically aligned with effective-dated derivative close
            _close_mins = _close_t.hour * 60 + _close_t.minute
            _ew_mins = max(14 * 60 + 15, _close_mins - 45)
            _ent_mins = max(14 * 60 + 45, _close_mins - 25)
            _ew_cutoff_t = dtime(_ew_mins // 60, _ew_mins % 60)
            _entry_cutoff_t = dtime(_ent_mins // 60, _ent_mins % 60)

            if (
                now_t >= _ew_cutoff_t
                and alert.stage == "EARLY_WARNING"
                and alert.alert_type in intraday_stock_momentum_types
                and _is_domestic_equity_nfo
                and not _is_index_hedge
                and not _is_positional
                and not _is_commodity_currency
            ):
                logger.info(
                    f"[AutoAlertEngine] 🛑 Suppressed late-afternoon early-warning radar for {clean_target} ({alert.alert_type}): "
                    f"Post-{_ew_cutoff_t.strftime('%H:%M')} IST Radar Cutoff Gate active — insufficient runway before {_close_t.strftime('%H:%M')} IST close."
                )

                return False

            if (
                now_t >= _entry_cutoff_t
                and alert.alert_type in intraday_stock_momentum_types
                and _is_domestic_equity_nfo
                and not _is_index_hedge
                and not _is_positional
                and not _is_commodity_currency
            ):
                logger.info(
                    f"[AutoAlertEngine] 🛑 Suppressed late-afternoon momentum entry for {clean_target} ({alert.alert_type}): "
                    f"Post-{_entry_cutoff_t.strftime('%H:%M')} IST Entry Cutoff Gate active — insufficient time runway before {_close_t.strftime('%H:%M')} IST close."
                )

                return False

        # 0. Closed-Loop Invalidation Lockout Guard (Negative Feedback Loop)

        if not is_sim:
            underlying_sym = (
                (alert.metrics or {}).get("underlying") if isinstance(alert.metrics, dict) else None
            )

            if not underlying_sym:
                try:
                    from market.quotes import _OPTION_PATTERN

                    m = _OPTION_PATTERN.match(clean_target)

                    underlying_sym = m.group(1) if m else clean_target

                except Exception:
                    underlying_sym = clean_target

            try:
                from engine.learning_engine import (
                    is_alert_exempt_from_symbol_lockout,
                    pattern_learning_engine,
                )

                if not is_alert_exempt_from_symbol_lockout(alert):
                    for candidate_sym in set([clean_target, underlying_sym, alert.symbol]):
                        if not candidate_sym:
                            continue

                        is_locked, lock_reason = pattern_learning_engine.is_symbol_locked_out(
                            candidate_sym, direction=alert.direction, ltp=alert.ltp
                        )

                        if is_locked:
                            logger.info(
                                f"[AutoAlertEngine] 🛑 Suppressed alert insertion for locked-out {candidate_sym} ({alert.alert_type}): {lock_reason}"
                            )

                            return False

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Lockout check exception: {e}")
        if "_is_market_hours" in locals():
            state._is_market_hours = locals()["_is_market_hours"]
        if "clean_target" in locals():
            state.clean_target = locals()["clean_target"]
        if "is_locked" in locals():
            state.is_locked = locals()["is_locked"]
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        if "lock_reason" in locals():
            state.lock_reason = locals()["lock_reason"]
        if "pattern_learning_engine" in locals():
            state.pattern_learning_engine = locals()["pattern_learning_engine"]
        if "underlying_sym" in locals():
            state.underlying_sym = locals()["underlying_sym"]
        return None
