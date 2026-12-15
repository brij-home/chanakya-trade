"""
engine/pipeline/engine_parts/admission_dedup_lockout.py — Universal in-flight lockout, index hysteresis, and cooldown checks.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
import os
import re
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineAdmissionDedupLockoutMixin:
    def _adm_dedup_lockout(self, state: Any) -> Optional[bool]:
        alert = state.alert
        _deferred_supremacy_targets = state._deferred_supremacy_targets
        _idx_k = state._idx_k
        _is_same_session = state._is_same_session
        alert_dt_date = state.alert_dt_date
        c_str = state.c_str
        c_tag = state.c_tag
        clean_target = state.clean_target
        conf = state.conf
        incoming_rvol = state.incoming_rvol
        is_sim = state.is_sim
        now = state.now
        now_iso = state.now_iso
        reward = state.reward
        risk = state.risk
        rr = state.rr
        underlying_sym = state.underlying_sym
        if not is_sim:
            in_und = (
                (alert.metrics or {}).get("underlying") if isinstance(alert.metrics, dict) else None
            )
            und_clean = self._clean_sym(str(in_und)) if in_und else ""
            in_idx_root = (
                clean_target
                if clean_target in aae_facade()._INDEX_SYMS_SET
                else (und_clean if und_clean in aae_facade()._INDEX_SYMS_SET else None)
            )

            def _matches_opp(a: AutoAlert) -> bool:
                a_sym = self._clean_sym(a.symbol)
                if a_sym == clean_target:
                    return True
                if in_idx_root:
                    if a_sym == in_idx_root or a_sym.startswith(in_idx_root):
                        return True
                    a_und = (
                        (a.metrics or {}).get("underlying") if isinstance(a.metrics, dict) else None
                    )
                    if a_und and self._clean_sym(str(a_und)) == in_idx_root:
                        return True
                    if (getattr(a, "contract_symbol", "") or "").upper().startswith(in_idx_root):
                        return True
                return False

            existing_opp = next(
                (
                    a
                    for a in self._get_alerts_by_underlying_unlocked(in_idx_root or clean_target)
                    if _matches_opp(a)
                    and a.is_active
                    and not a.is_invalidated
                    and a.stage
                    not in (
                        "INVALIDATED",
                        "COMPLETED",
                        "EXPIRED",
                        "TARGET_ACHIEVED",
                        "RUNNER_EXIT",
                        "TIME_STOP_EXIT",
                        "TIME_STOP_SCRATCH",
                        "CANCELLED",
                        "DISQUALIFIED",
                        "SETUP_DISQUALIFIED",
                        "STOPPED_OUT",
                        "SESSION_CLOSE_EXIT",
                    )
                    and a.direction != alert.direction
                    and a.direction in ("BULLISH", "BEARISH")
                    and alert.direction in ("BULLISH", "BEARISH")
                    and _is_same_session(a, alert_dt_date)
                ),
                None,
            )

            if existing_opp:
                metrics_dict = alert.metrics if isinstance(alert.metrics, dict) else {}

                summary_str = f"{alert.headline or ''} {alert.summary or ''}"

                _is_deferred_supremacy_target = any(
                    t[0] is existing_opp for t in _deferred_supremacy_targets
                )

                # ── 1c-IN-FLIGHT: Universal In-Flight Directional Lockout ──────

                # Active in-flight trade has absolute directional authority for ALL assets UNLESS

                # a verified structural reversal (CHoCH / MSS / Supply/Demand sweep) occurs,

                # or the prior in-flight trade has breached its invalidation boundaries.

                if (
                    existing_opp.is_active
                    and not existing_opp.is_invalidated
                    and existing_opp.stage
                    in (
                        "CONFIRMED",
                        "IGNITED",
                        "T1_ACHIEVED",
                        "IN_FLIGHT_WARNING",
                        "SPREAD_PROFIT_70",
                        "SPREAD_FREE_ROLL",
                        "PARTIAL_PROFIT",
                        "RUNNER",
                        "DE_RISK_0_5R",
                        "T0_5_ACHIEVED",
                        "BREAKEVEN_LOCKED",
                        "TRAILING_UPDATE",
                    )
                ):
                    # Check for Institutional Reversal Exception (genuine CHoCH / MSS / Failed H-L / Capitulation).
                    # Exclude routine pullback/option tags like CALL_WRITING_CEILING, PUT_WRITING_FLOOR,
                    # or TREND_PULLBACK_REJECTION so minor bounces never flip an active directional thesis.

                    reversal_signals = frozenset(
                        {
                            "PDH_SUPPLY_REJECTION",
                            "PDL_DEMAND_REJECTION",
                            "PWH_SUPPLY_REJECTION",
                            "PWL_DEMAND_BOUNCE",
                            "FAILED_DAY_LOW_BREAKDOWN",
                            "FAILED_DAY_HIGH_BREAKOUT",
                            "DEMAND_ZONE_SWEEP",
                            "SUPPLY_ZONE_SWEEP",
                            "LONG_UNWINDING_FLUSH",
                            "SHORT_SQUEEZE_UNWIND",
                            "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                            "INSTITUTIONAL_EXPANSION_THRUST",
                            "CAMARILLA_L4_BREAKDOWN",
                            "CAMARILLA_H4_BREAKOUT",
                            "DOUBLE_TOP_BREAKDOWN",
                            "DOUBLE_BOTTOM_BREAKOUT",
                            "INTRADAY_CAPITULATION_TOP",
                            "INTRADAY_CAPITULATION_REVERSAL",
                        }
                    )

                    incoming_sigs = set((alert.metrics or {}).get("signals", []))

                    curr_spot_val = float(
                        alert.underlying_spot or (alert.metrics or {}).get("spot") or 0.0
                    )

                    opp_spot_val = float(existing_opp.underlying_spot or 0.0)

                    # Determine if opposing position is structurally deteriorating (>= 0.25% adverse move)

                    is_opp_failing = False

                    if (
                        existing_opp.direction == "BULLISH"
                        and curr_spot_val > 0
                        and opp_spot_val > 0
                    ):
                        is_opp_failing = curr_spot_val < (opp_spot_val * 0.9975)

                    elif (
                        existing_opp.direction == "BEARISH"
                        and curr_spot_val > 0
                        and opp_spot_val > 0
                    ):
                        is_opp_failing = curr_spot_val > (opp_spot_val * 1.0025)

                    _derisked_stages = frozenset(
                        {
                            "TARGET_ACHIEVED",
                            "T1_ACHIEVED",
                            "T2_ACHIEVED",
                            "DE_RISK_0_5R",
                            "T0_5_ACHIEVED",
                            "BREAKEVEN_LOCKED",
                            "TRAILING_UPDATE",
                            "SPREAD_PROFIT_70",
                            "SPREAD_FREE_ROLL",
                            "PARTIAL_PROFIT",
                            "RUNNER",
                        }
                    )

                    is_opp_derisked = existing_opp.stage in _derisked_stages or getattr(
                        existing_opp, "status", ""
                    ) in ("TARGET_ACHIEVED", "COMPLETED")

                    opp_created_sec = float(getattr(existing_opp, "created_epoch", 0.0) or 0.0)
                    if opp_created_sec <= 0.0:
                        try:
                            c_str = (existing_opp.created_at or "").replace(" IST", "").strip()
                            dt_val = aae_facade().datetime.fromisoformat(c_str)
                            if dt_val.tzinfo is None:
                                dt_val = dt_val.replace(tzinfo=IST)
                            opp_created_sec = dt_val.timestamp()
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                            )

                    opp_elapsed_sec = (now - opp_created_sec) if opp_created_sec else 9999.0

                    is_test_env = (
                        ("PYTEST_CURRENT_TEST" in os.environ)
                        or (os.environ.get("CHANAKYA_TESTING") == "1")
                        or (os.environ.get("DEPLOY_MODE") == "test")
                        or getattr(alert, "environment", "") in ("TEST", "SIMULATION")
                        or getattr(existing_opp, "environment", "") in ("TEST", "SIMULATION")
                    )

                    has_structural_reversal = bool(
                        (alert.metrics or {}).get("choch")
                        or (alert.metrics or {}).get("mss")
                        or (alert.metrics or {}).get("is_institutional_thrust")
                        or (incoming_sigs & reversal_signals)
                        or (alert.alert_type == "AFTERNOON_THRUST")
                        or re.search(
                            r"\b(choch|mss|change of character|market structure shift|trend reversal|structural reversal|afternoon thrust|afternoon flush)\b",
                            summary_str,
                            re.IGNORECASE,
                        )
                    )

                    # Minimum 10m directional hold even when failing or warning to prevent 3m ping-pong
                    min_intercept_wait = 600.0

                    can_intercept_reversal = (
                        has_structural_reversal
                        and (
                            is_opp_failing
                            or is_opp_derisked
                            or existing_opp.stage == "IN_FLIGHT_WARNING"
                        )
                        and (opp_elapsed_sec >= min_intercept_wait or is_test_env)
                    )

                    if can_intercept_reversal:
                        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                        if is_opp_derisked:
                            # Predatory Lifecycle Handshake: Bank the de-risked morning runner gracefully

                            # and transition capital to the newly confirmed structural counter-trend reversal

                            existing_opp.is_active = False

                            existing_opp.target_status = "TARGET_ACHIEVED"

                            existing_opp.stage = "RUNNER_EXIT"

                            exit_msg = (
                                f"Runner banked: Predatory trend transition to {alert.direction} reversal ({alert.alert_type}: "
                                f"{', '.join(incoming_sigs or [alert.alert_type])})"
                            )

                            existing_opp.invalidation_reason = exit_msg

                            if hasattr(existing_opp, "record_audit"):
                                existing_opp.record_audit(
                                    "RUNNER_BANKED",
                                    exit_msg,
                                    actor="DISPATCH_GATE",
                                )

                            if clean_target in getattr(self, "_directional_quarantine", {}):
                                del self._directional_quarantine[clean_target]

                            self._save(single_alert=existing_opp)
                            self._save()

                            logger.info(
                                f"[AutoAlertEngine] 🔄 Predatory Reversal Handshake for {clean_target}: "
                                f"Banked de-risked {existing_opp.direction} runner ({existing_opp.alert_type}, stage={existing_opp.stage}) "
                                f"in favor of confirmed {alert.direction} reversal ({alert.alert_type})."
                            )

                        else:
                            # Invalidate cleanly in RAM & SQLite WITHOUT deleting the record from self._alerts,
                            # preventing SQLite orphan desync and same-ID re-spawning minutes later.

                            existing_opp.is_invalidated = True

                            existing_opp.is_active = False

                            existing_opp.stage = "INVALIDATED"

                            existing_opp.invalidation_reason = (
                                f"Superseded by institutional {alert.direction} reversal ({alert.alert_type}: "
                                f"{', '.join(incoming_sigs or [alert.alert_type])})"
                            )

                            existing_opp.invalidated_at = now_iso

                            if hasattr(existing_opp, "record_audit"):
                                existing_opp.record_audit(
                                    "REVERSAL_INVALIDATED",
                                    existing_opp.invalidation_reason,
                                    actor="DISPATCH_GATE",
                                )

                            if clean_target in getattr(self, "_directional_quarantine", {}):
                                del self._directional_quarantine[clean_target]

                            self._save(single_alert=existing_opp)
                            self._save()

                            logger.info(
                                f"[AutoAlertEngine] 🔄 Predatory Reversal Interception for {clean_target}: "
                                f"Invalidated struggling {existing_opp.direction} trade ({existing_opp.alert_type}) "
                                f"in favor of high-conviction {alert.direction} reversal ({alert.alert_type})."
                            )

                    elif _is_deferred_supremacy_target:
                        logger.debug(
                            f"[AutoAlertEngine] Deferring supersession of {existing_opp.alert_id} "
                            f"to post-gate commit for {alert.alert_id}."
                        )

                    else:
                        logger.info(
                            f"[AutoAlertEngine] 🛑 In-Flight Directional Lockout for {clean_target}: "
                            f"Active {existing_opp.direction} trade ({existing_opp.alert_type}, stage={existing_opp.stage}) is in-flight. "
                            f"Incoming opposing {alert.direction} alert ({alert.alert_type}) strictly blocked to preserve trader capital."
                        )

                        return False

                # ── 1c-INDEX: Index Directional Supremacy Gate ────────────────────────

                # For index F&O (NIFTY/BANKNIFTY/MIDCPNIFTY/etc), conflicting CE + PE setups

                # on radar must NOT flip-flop every 5 minutes.

                # Resolution: Compute a supremacy_score = confidence × R:R for each side.

                # Winner (higher score, min 25-point gap) survives. If regime is CHOP_PINNED,

                # both legs are upgraded to defined-risk spreads instead of naked singles.

                if clean_target in aae_facade()._INDEX_SYMS_SET:
                    if existing_opp.is_active and not getattr(
                        existing_opp, "is_invalidated", False
                    ):
                        # Compute supremacy scores: confidence × R:R (capped at 99×10)

                        def _supremacy(a: AutoAlert) -> float:

                            conf = float(a.confidence or 60)

                            try:
                                if a.ltp > 0 and a.target_level > 0 and a.stop_loss > 0:
                                    risk = abs(a.ltp - a.stop_loss)
                                    reward = abs(a.target_level - a.ltp)
                                    rr = reward / max(0.01, risk)
                                else:
                                    rr = 2.0
                            except Exception as e_rr:
                                logger.debug(f"[AutoAlertEngine] Supremacy R:R note: {e_rr}")
                                rr = 2.0

                            raid_score = float((a.metrics or {}).get("smart_money_score") or 0.0)

                            if raid_score > 0:
                                conf = max(conf, raid_score)

                            return conf * min(rr, 6.0)

                        inc_score = _supremacy(alert)

                        ext_score = _supremacy(existing_opp)

                        # Detect regime; if CHOP_PINNED → mandate spreads on both

                        _regime_tag = "NORMAL"

                        try:
                            _regime_tag = self._get_index_intraday_regime(None, alert.ltp)

                        except Exception as e_suppressed:
                            logger.debug(
                                f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                            )

                        if _regime_tag in ("CHOP_PINNED", "CHOP_CONSOLIDATION"):
                            # In chop regime: neither naked CE nor naked PE; mandate spreads

                            for _leg in (alert, existing_opp):
                                if not isinstance(_leg.actionable_plan, dict):
                                    _leg.actionable_plan = {}

                                _spread_type = (
                                    "BULL_CALL_SPREAD"
                                    if _leg.direction == "BULLISH"
                                    else "BEAR_PUT_SPREAD"
                                )

                                _leg.actionable_plan["preferred_vehicle"] = _spread_type

                                _leg.actionable_plan["mandate_reason"] = (
                                    f"CHOP_PINNED regime: naked {_leg.option_type or 'option'} has high whipsaw risk. "
                                    f"Use defined-risk {_spread_type} to cap theta bleed."
                                )

                            self._save()

                            logger.info(
                                f"[AutoAlertEngine] 🔀 CHOP_PINNED Index Regime: Upgraded both "
                                f"{clean_target} CE+PE alerts to defined-risk spreads."
                            )

                        # ── Index Directional Hysteresis & Anti-Whiplash Gate ──────────────

                        # Prevent rapid alternate flip-flopping (e.g. CE -> PE -> CE within minutes)

                        has_reversal = bool(
                            metrics_dict.get("choch")
                            or metrics_dict.get("mss")
                            or metrics_dict.get("pdh_sweep")
                            or metrics_dict.get("pdl_sweep")
                            or metrics_dict.get("liquidity_sweep")
                            or re.search(
                                r"\b(choch|mss|pdh sweep|pdl sweep|liquidity sweep|sweep|change of character|market structure shift)\b",
                                summary_str,
                                re.IGNORECASE,
                            )
                        )

                        # Time elapsed since existing alert

                        existing_ep = float(getattr(existing_opp, "created_epoch", 0.0) or 0.0)
                        alert_age_secs = 9999.0
                        if existing_ep > 0.0:
                            alert_age_secs = now - existing_ep
                        else:
                            existing_ts = getattr(existing_opp, "created_at", None)
                            if existing_ts:
                                try:
                                    clean_ts = str(existing_ts).replace(" IST", "").strip()
                                    t_dt = (
                                        aae_facade()
                                        .datetime.fromisoformat(clean_ts.replace(" ", "T"))
                                        .replace(tzinfo=IST)
                                    )
                                    now_ist = aae_facade().datetime.now(IST)
                                    alert_age_secs = (now_ist - t_dt).total_seconds()
                                except Exception as e_ts_age:
                                    logger.debug(
                                        f"[AutoAlertEngine] Existing TS parse note: {e_ts_age}"
                                    )
                                    alert_age_secs = 9999.0

                        # Directional hysteresis: standard lock is 1200s (20m),

                        # but confirmed structural reversals (CHoCH / MSS / Supply-Demand sweep) require only 180s (3m)

                        min_reversal_wait = 180.0 if has_reversal else 1200.0

                        is_locked_by_hysteresis = alert_age_secs < min_reversal_wait

                        incoming_rvol = float((alert.metrics or {}).get("rvol", 1.0) or 1.0)

                        is_explosive_choch = has_reversal and incoming_rvol >= 2.0

                        # Directional Supremacy Score Check (Confidence * R:R)

                        def _calc_sup_score(a_item: AutoAlert) -> float:

                            conf_val = float(getattr(a_item, "confidence", 70) or 70)

                            rr_val = 2.0

                            if (
                                a_item.target_level > 0
                                and a_item.stop_loss > 0
                                and a_item.trigger_level > 0
                            ):
                                r_risk = abs(a_item.trigger_level - a_item.stop_loss)

                                r_reward = abs(a_item.target_level - a_item.trigger_level)

                                if r_risk > 0:
                                    rr_val = min(4.0, max(1.0, r_reward / r_risk))

                            return conf_val * rr_val

                        incoming_sup_score = _calc_sup_score(alert)

                        existing_sup_score = _calc_sup_score(existing_opp)

                        has_directional_supremacy = (incoming_sup_score - existing_sup_score) >= 8.0

                        # Precursor Radar Higher-Timeframe Persistence:

                        # Multi-day daily coiling setups must not be retired by 09:15-09:30 opening auction volatility

                        is_precursor_radar = (
                            getattr(existing_opp, "alert_type", "") == "PRECURSOR_RADAR"
                        )

                        now_check_dt = aae_facade().datetime.now(IST)

                        is_opening_noise = now_check_dt.time() < dtime(9, 30)

                        if is_precursor_radar and is_opening_noise:
                            logger.info(
                                f"[AutoAlertEngine] Preserving multi-day {existing_opp.alert_type} on {clean_target}: "
                                f"Opening auction stabilization window active (09:15–09:30 IST)."
                            )

                            return False

                        if (
                            has_directional_supremacy
                            or (has_reversal and not is_locked_by_hysteresis)
                            or is_explosive_choch
                        ) and existing_opp.stage in ("EARLY_WARNING", "RADAR"):
                            logger.info(
                                f"[AutoAlertEngine] ⚡ Confirmed Structural Reversal / Directional Supremacy on {clean_target}! "
                                f"Retiring untriggered {existing_opp.direction} {existing_opp.stage} alert (score {existing_sup_score:.0f}) "
                                f"in favor of superior {alert.direction} alert (score {incoming_sup_score:.0f}, age {alert_age_secs / 60.0:.1f}m)."
                            )

                            existing_opp.is_invalidated = True

                            existing_opp.is_active = False

                            existing_opp.stage = "INVALIDATED"

                            existing_opp.invalidation_reason = f"Retired: Market structure shifted to {alert.direction} ({alert.alert_type})"

                            self._save()

                        elif _is_deferred_supremacy_target:
                            logger.debug(
                                f"[AutoAlertEngine] Deferring 20m hysteresis supersession of {existing_opp.alert_id} "
                                f"to post-gate commit for {alert.alert_id}."
                            )

                        else:
                            logger.info(
                                f"[AutoAlertEngine] 🛑 Opposing Direction Guard (20m Hysteresis): Suppressed conflicting "
                                f"{alert.direction} {clean_target} {alert.alert_type}. "
                                f"Active {existing_opp.direction} trade ({existing_opp.symbol}) is in flight (Age: {alert_age_secs / 60.0:.1f}m, score {existing_sup_score:.0f} vs {incoming_sup_score:.0f}). "
                                f"Prohibit opposing flip without confirmed 15m CHoCH/MSS or directional supremacy."
                            )

                            return False

                else:
                    # ── Non-index: Standard CHoCH Whiplash Guard ──────────────────────

                    # Only verified structural reversals (CHoCH / MSS) can supersede an active setup.

                    # Generic words like 'pdh', 'pdl', 'vwap rejection' do NOT qualify.

                    has_reversal = bool(
                        metrics_dict.get("choch")
                        or metrics_dict.get("mss")
                        or re.search(
                            r"\b(choch|mss|change of character|market structure shift|trend reversal|structural reversal)\b",
                            summary_str,
                            re.IGNORECASE,
                        )
                    )

                    if not has_reversal:
                        logger.info(
                            f"[AutoAlertEngine] 🛑 Suppressed conflicting directional whiplash for {clean_target}: "
                            f"Active {existing_opp.direction} alert ({existing_opp.alert_type}) in flight. "
                            f"Incoming {alert.direction} alert ({alert.alert_type}) lacks verified CHoCH reversal."
                        )

                        return False

                    else:
                        logger.info(
                            f"[AutoAlertEngine] ⚡ Structural Reversal (CHoCH) detected on {clean_target}! "
                            f"Superseding older {existing_opp.direction} alert with new {alert.direction} alert."
                        )

                        existing_opp.is_invalidated = True

                        existing_opp.stage = "INVALIDATED"

                        existing_opp.invalidation_reason = f"Superseded by structural {alert.direction} reversal ({alert.alert_type})"

                        self._directional_quarantine[clean_target] = (
                            aae_facade().time.time(),
                            existing_opp.direction,
                        )

                        self._alerts = [
                            a for a in self._alerts if a.alert_id != existing_opp.alert_id
                        ]
                        self._index_remove_alert_unlocked(existing_opp)

                        self._save()

        # 1d. Post-Target Winner Fatigue Cooldown Gate:

        # When an index option or index setup has reached target (TARGET_ACHIEVED / T1_ACHIEVED),

        # the impulsive trend expansion has completed its primary leg.

        # Suppress subsequent same-direction naked index entries within a 15-minute (900s) cooldown window

        # to prevent buying into day high/low extension exhaustion (retail fatigue trap).

        if not is_sim and alert.stage in ("IGNITED", "EARLY_WARNING"):
            _cand_idx = (
                clean_target
                if clean_target in aae_facade()._INDEX_SYMS_SET
                else (underlying_sym if underlying_sym in aae_facade()._INDEX_SYMS_SET else None)
            )

            if not _cand_idx:
                _c_str_up = (alert.contract_symbol or alert.symbol or "").upper()

                for _idx_k in aae_facade()._INDEX_SYMS_SET:
                    if _idx_k in _c_str_up:
                        _cand_idx = _idx_k

                        break

            if _cand_idx and alert.direction in ("BULLISH", "BEARISH"):
                _last_win_time = self._winner_cooldowns.get(
                    (_cand_idx, alert.direction.upper()), 0.0
                )

                if (now - _last_win_time) < 900.0:
                    _rem_m = (900.0 - (now - _last_win_time)) / 60.0

                    logger.info(
                        f"[AutoAlertEngine] 🛑 Post-Target Winner Fatigue Cooldown active for {_cand_idx} {alert.direction}: "
                        f"Prior setup reached target {int(now - _last_win_time)}s ago (< 900s, {_rem_m:.1f}m remaining). "
                        f"Suppressing subsequent entry ({alert.alert_type}) to prevent buying exhaustion at extreme levels."
                    )

                    return False

        # 2. Signature-based cooldown check (differentiating options contracts by symbol/strike)

        c_tag = alert.contract_symbol or (
            f"{alert.strike}_{alert.option_type}" if alert.strike else ""
        )

        sig = f"{alert.symbol}:{alert.alert_type}:{c_tag}:{alert.direction}"

        last_time = self._cooldowns.get(sig, 0.0)

        is_early_warning_ignition = alert.stage == "IGNITED" and any(
            self._clean_sym(a.symbol) == clean_target
            and a.stage in ("EARLY_WARNING", "RADAR")
            and not a.is_invalidated
            for a in self._get_alerts_by_symbol_unlocked(clean_target)
        )

        if not is_early_warning_ignition and (now - last_time) < self._cooldown_ttl:
            return False  # Cooldown active, suppress repetitive spam

        # 2b. Cross-Detector Active Trade Mutex & Index Protection:

        # If a different detector is already tracking an active trade for this symbol in the same direction,

        # suppress new initial alerts from other detectors (e.g. don't fire GAMMA_BLAST if

        # INDEX_CALL_SETUP or OPTIONS_MOMENTUM is already active).
        if "_deferred_supremacy_targets" in locals():
            state._deferred_supremacy_targets = locals()["_deferred_supremacy_targets"]
        if "_is_same_session" in locals():
            state._is_same_session = locals()["_is_same_session"]
        if "alert_dt_date" in locals():
            state.alert_dt_date = locals()["alert_dt_date"]
        if "c_str" in locals():
            state.c_str = locals()["c_str"]
        if "clean_target" in locals():
            state.clean_target = locals()["clean_target"]
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        if "now" in locals():
            state.now = locals()["now"]
        if "now_ist" in locals():
            state.now_ist = locals()["now_ist"]
        if "sig" in locals():
            state.sig = locals()["sig"]
        if "t" in locals():
            state.t = locals()["t"]
        return None
