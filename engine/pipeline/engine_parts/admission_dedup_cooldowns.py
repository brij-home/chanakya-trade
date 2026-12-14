"""
engine/pipeline/engine_parts/admission_dedup_cooldowns.py — Directional/commodity/index cooldown and regime pacing filters.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineAdmissionDedupCooldownsMixin:
    def _adm_dedup_cooldowns(self, state: Any) -> Optional[bool]:
        alert = state.alert
        _is_same_session = state._is_same_session
        alert_dt_date = state.alert_dt_date
        c_str = state.c_str
        clean_target = state.clean_target
        event_bus = state.event_bus
        is_sim = state.is_sim
        now = state.now
        pattern_learning_engine = state.pattern_learning_engine
        t = state.t
        to_dispatch = state.to_dispatch
        from engine.alert_preferences import alert_preferences

        if alert.stage in ("IGNITED", "EARLY_WARNING"):
            # 2b-1. Per-Symbol Session Setup Quota (Max 3 entries per symbol per day to stop chop churn)

            sym_session_key = f"SESSION_COUNT:{clean_target}:{alert_dt_date}"

            sym_count = int(self._cooldowns.get(sym_session_key, 0))

            if sym_count >= 3 and clean_target not in aae_facade()._INDEX_SYMS_SET:
                logger.info(
                    f"[AutoAlertEngine] 🛑 Daily setup quota reached for {clean_target} ({sym_count}/3 entries today). "
                    f"Suppressing {alert.alert_type} to prevent overtrading consolidation chop."
                )

                return False

            def _is_recent_unbanked_trade(cand_a: Any) -> bool:

                if cand_a.stage in (
                    "INVALIDATED",
                    "COMPLETED",
                    "EXPIRED",
                    "TARGET_ACHIEVED",
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "TRAILING_UPDATE",
                    "RUNNER_EXIT",
                ):
                    return False

                try:
                    c_str = (cand_a.created_at or "").replace(" IST", "").strip()

                    cand_dt = aae_facade().datetime.fromisoformat(c_str)
                    if cand_dt.tzinfo is None:
                        cand_dt = cand_dt.replace(tzinfo=IST)

                    cand_ts = cand_dt.timestamp()

                    # 25-minute lock for index options, 45 minutes for equities

                    max_lock = 1500.0 if clean_target in aae_facade()._INDEX_SYMS_SET else 2700.0

                    if (now - cand_ts) >= max_lock:
                        return False

                except Exception as e_suppressed:
                    logger.debug(
                        f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                    )

                return True

            active_diff_detector = None

            if (
                clean_target not in aae_facade()._INDEX_SYMS_SET
                and alert.alert_type != "AFTERNOON_THRUST"
            ):
                active_diff_detector = next(
                    (
                        a
                        for a in self._alerts
                        if a.symbol.replace("NSE:", "")
                        .replace("BSE:", "")
                        .replace("MCX:", "")
                        .replace("NFO:", "")
                        .strip()
                        .upper()
                        == clean_target
                        and a.direction == alert.direction
                        and a.alert_type != alert.alert_type
                        and a.is_active
                        and not a.is_invalidated
                        and _is_recent_unbanked_trade(a)
                        and a.alert_id != alert.alert_id
                        and _is_same_session(a, alert_dt_date)
                    ),
                    None,
                )

            if active_diff_detector:
                confluence_radars = {
                    "PRECURSOR_RADAR",
                    "ASYMMETRIC_OPPORTUNITY",
                    "POCKET_PIVOT",
                    "SMC_SWEEP",
                    "VOLUME_PROFILE",
                    "SQUEEZE_BREAKOUT",
                    "SQUEEZE_BREAKDOWN",
                    "INTRADAY_SPARK",
                    "INTRADAY_BREAKOUT_SPARK",
                    "INTRADAY_BREAKDOWN_SPARK",
                    "VOLUME_EXPANSION",
                }

                # Multi-Horizon Independence:

                # If the active alert and incoming alert operate on distinct time horizon tiers

                # (e.g. MULTIBAGGER / SWING_MID vs INTRADAY), do not collapse or suppress them.

                _a_th = (getattr(active_diff_detector, "time_horizon", "") or "").upper()

                _inc_th = (getattr(alert, "time_horizon", "") or "").upper()

                _is_multi_horizon = bool(
                    _a_th
                    and _inc_th
                    and _a_th != _inc_th
                    and (
                        _a_th in ("MULTIBAGGER", "SWING_MID", "LONG_TERM", "POSITIONAL")
                        or _inc_th in ("MULTIBAGGER", "SWING_MID", "LONG_TERM", "POSITIONAL")
                    )
                )

                is_orthogonal_confluence = (
                    not _is_multi_horizon
                    and active_diff_detector.alert_type in confluence_radars
                    and alert.alert_type in confluence_radars
                )

                if is_orthogonal_confluence:
                    # Cross-Radar Confluence Aggregation: Elevate active alert to multi-model confluence

                    if not isinstance(active_diff_detector.metrics, dict):
                        active_diff_detector.metrics = {}

                    conf_types = active_diff_detector.metrics.setdefault(
                        "confluence_types", [active_diff_detector.alert_type]
                    )

                    if alert.alert_type not in conf_types:
                        conf_types.append(alert.alert_type)

                        old_conf = active_diff_detector.confidence

                        active_diff_detector.confidence = min(
                            99, max(active_diff_detector.confidence, alert.confidence) + 6
                        )

                        catalysts = active_diff_detector.metrics.setdefault(
                            "confluence_catalysts", []
                        )

                        if alert.summary and alert.summary not in catalysts:
                            catalysts.append(alert.summary)

                        # Actionable plan & levels inheritance if active plan was incomplete

                        if not active_diff_detector.actionable_plan and alert.actionable_plan:
                            active_diff_detector.actionable_plan = dict(alert.actionable_plan)

                        elif alert.actionable_plan and isinstance(alert.actionable_plan, dict):
                            for k, v in alert.actionable_plan.items():
                                if (
                                    k not in active_diff_detector.actionable_plan
                                    or not active_diff_detector.actionable_plan[k]
                                ):
                                    active_diff_detector.actionable_plan[k] = v

                        if (
                            not active_diff_detector.stop_loss
                            or active_diff_detector.stop_loss <= 0
                        ) and alert.stop_loss:
                            active_diff_detector.stop_loss = alert.stop_loss

                        if (
                            not active_diff_detector.target_level
                            or active_diff_detector.target_level <= 0
                        ) and alert.target_level:
                            active_diff_detector.target_level = alert.target_level

                        # If incoming is IGNITED while active was EARLY_WARNING, upgrade stage

                        if (
                            active_diff_detector.stage == "EARLY_WARNING"
                            and alert.stage == "IGNITED"
                        ):
                            active_diff_detector.stage = "IGNITED"

                            active_diff_detector.trigger_level = alert.trigger_level

                        types_str = " + ".join([t.replace("_", " ") for t in conf_types])

                        active_diff_detector.headline = (
                            f"💎 [CONFLUENCE APEX] {clean_target}: {types_str} @ ₹{alert.ltp:,.1f}"
                        )

                        logger.info(
                            f"[AutoAlertEngine] 💎 Confluence Apex formed for {clean_target}: "
                            f"Added {alert.alert_type} to existing {active_diff_detector.alert_type} "
                            f"(Conviction boosted: {old_conf} -> {active_diff_detector.confidence})"
                        )

                        self._save()

                        to_dispatch = active_diff_detector

                        try:
                            from web.sse import event_bus

                            event_bus.publish_sync(
                                "alerts",
                                {
                                    "type": "alert_confluence_update",
                                    "alert": active_diff_detector.to_dict(),
                                },
                            )

                        except Exception as e_suppressed:
                            logger.debug(
                                f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                            )

                    else:
                        logger.info(
                            f"[AutoAlertEngine] 🛑 Suppressed redundant {alert.alert_type} for {clean_target}: "
                            f"Active {active_diff_detector.alert_type} ({active_diff_detector.stage}) already tracking."
                        )

                    if not to_dispatch:
                        return False

                elif _is_multi_horizon:
                    # Multi-horizon setup: Allow both to coexist for multi-horizon confluence detection

                    pass

                else:
                    # Cross-Detector Active Trade Mutex: Suppress duplicate execution triggers

                    logger.info(
                        f"[AutoAlertEngine] 🛑 Active trade mutex: Suppressed {alert.alert_type} for {clean_target} "
                        f"(Already tracking active {active_diff_detector.alert_type} in {alert.direction} direction)."
                    )

                    return False

            if not to_dispatch:
                # Cooldown check: prevent duplicate same-direction alerts for the same stock today

                sym_sig = f"{clean_target}:{alert.direction}"

                last_sym_time = self._cooldowns.get(sym_sig, 0.0)

                if (now - last_sym_time) < self._cooldown_ttl:
                    has_active_today = any(
                        a.symbol.replace("NSE:", "")
                        .replace("BSE:", "")
                        .replace("MCX:", "")
                        .replace("NFO:", "")
                        .strip()
                        .upper()
                        == clean_target
                        and a.direction == alert.direction
                        and a.is_active
                        and a.alert_id != alert.alert_id
                        and _is_same_session(a, alert_dt_date)
                        for a in self._alerts
                    )

                    if has_active_today:
                        logger.info(
                            f"[AutoAlertEngine] 🛑 Suppressed redundant alert for {clean_target} ({alert.alert_type}): "
                            f"Active {alert.direction} trade already running within {int(self._cooldown_ttl / 60)}m window."
                        )

                        return False

        # 2bb. Base Commodity Canonicalization Gate:

        # Suppress mini/micro contract duplicates if base commodity has an active trade or recent alert

        commodity_canonical_map = {
            "SILVERM": "SILVER",
            "SILVERMIC": "SILVER",
            "GOLDM": "GOLD",
            "GOLDGUINEA": "GOLD",
            "CRUDEOILM": "CRUDEOIL",
        }

        if (
            not is_sim
            and not to_dispatch
            and clean_target in commodity_canonical_map
            and alert.stage in ("IGNITED", "EARLY_WARNING")
        ):
            root_comm = commodity_canonical_map[clean_target]

            has_root_active = any(
                a.symbol.strip().upper() == root_comm
                and a.is_active
                and not a.is_invalidated
                and a.stage not in ("INVALIDATED", "COMPLETED", "EXPIRED", "TARGET_ACHIEVED")
                for a in self._alerts
            )

            last_root_t = self._cooldowns.get(f"{root_comm}:{alert.direction}", 0.0)

            if has_root_active or (now - last_root_t) < 3600.0:
                logger.info(
                    f"[AutoAlertEngine] 🛑 Suppressed derivative commodity {clean_target} ({alert.alert_type}): "
                    f"Primary commodity {root_comm} is already active or recently alerted."
                )

                return False

        # 2bd. Institutional Index Alpha Funnel (Quality Over Quantity - Max 1-2 Active Index Trades):

        is_index_trade = (
            clean_target in aae_facade()._INDEX_SYMS_SET
            or getattr(alert, "segment", "") == "FNO_INDEX"
            or any(k in (alert.contract_symbol or "") for k in aae_facade()._INDEX_SYMS_SET)
        )

        if (
            not is_sim
            and not to_dispatch
            and is_index_trade
            and alert.stage
            in ("IGNITED", "EARLY_WARNING", "CONFIRMED", "TRIGGERED", "ACTIVE", "IN_FLIGHT")
        ):
            existing_active_indices = [
                a
                for a in self._alerts
                if a.alert_id != alert.alert_id
                and (
                    a.symbol.replace("NSE:", "")
                    .replace("BSE:", "")
                    .replace("NFO:", "")
                    .strip()
                    .upper()
                    in aae_facade()._INDEX_SYMS_SET
                    or (
                        getattr(a, "segment", "") == "FNO_INDEX"
                        and alert_preferences.is_fno_index_symbol_allowed(a.symbol)
                    )
                )
                and alert_preferences.is_fno_index_symbol_allowed(a.symbol)
                and a.is_active
                and not a.is_invalidated
                and a.stage
                in (
                    "IGNITED",
                    "EARLY_WARNING",
                    "CONFIRMED",
                    "TRIGGERED",
                    "ACTIVE",
                    "IN_FLIGHT",
                    "PARTIAL_PROFIT_TAKEN",
                )
                and a.stage
                not in (
                    "INVALIDATED",
                    "COMPLETED",
                    "EXPIRED",
                    "RUNNER_EXIT",
                    "PROFIT_SECURED",
                )
                and _is_same_session(a, alert_dt_date)
            ]

            # 1. Quality Floor: Reject low-conviction index noise (< 80 confidence)

            if (alert.confidence or 0) < 80 and not is_sim:
                logger.info(
                    f"[AutoAlertEngine] 🛑 Quality Over Quantity: Suppressed {clean_target} ({alert.alert_type}): "
                    f"Confidence {alert.confidence} is below institutional index floor (min 80)."
                )

                return False

            # 2. Thin Clone Proxy Suppression (BANKEX mirrors BANKNIFTY thinly; SENSEX stays independent
            # as a primary weekly-expiry benchmark — 120s bursts already dedup via macro_impulse_cluster_key):

            clone_map = {"BANKEX": "BANKNIFTY"}

            if clean_target in clone_map:
                prim_name = clone_map[clean_target]

                has_prim_active = any(
                    (
                        prim_name in a.symbol.upper()
                        or prim_name in (a.contract_symbol or "").upper()
                    )
                    and str(getattr(a, "direction", "")).upper()
                    == str(getattr(alert, "direction", "")).upper()
                    and not (getattr(a, "metrics", {}) or {}).get("shadow_only")
                    for a in existing_active_indices
                )

                if has_prim_active:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Suppressed derivative clone {clean_target}: "
                        f"Primary benchmark {prim_name} is already active. Preserving liquidity quality."
                    )

                    return False

            # 3. Quality Standard & Multi-Index Coherence Policy:

            # (Superseding concept removed — all high-quality signals run their full lifecycle and are shared with traders)

            if existing_active_indices:
                from engine.pipeline.coherence_gate import coherence_gate

                is_allowed, reason = coherence_gate.validate_multi_index_coherence(
                    alert, existing_active_indices
                )

                if not is_allowed:
                    return False

        # 2bd2. Session Entry Timing & Terminal Theta Cutoff Gate (Invariants 4 & 10):

        # Enforce 14:00 IST entry cutoff (13:45 IST on 0-DTE) and 09:16 AM opening lockout

        # for all intraday option buying setups to prevent terminal theta decay traps.

        if not is_sim and alert.stage in (
            "IGNITED",
            "EARLY_WARNING",
            "CONFIRMED",
            "TRIGGERED",
        ):
            from engine.pipeline.coherence_gate import coherence_gate

            is_timing_allowed, timing_reason = coherence_gate.validate_session_entry_window(alert)

            if not is_timing_allowed:
                logger.info(f"[AutoAlertEngine] 🛑 {timing_reason}")

                return False

        # 2be. Session Breakout Trap Pivot Guard (Closed-Loop Institutional Memory):

        # When a breakout has failed / stopped out at a key pivot earlier today,

        # entering a repeat naked position into that exact trap level has a high fakeout probability.

        # Policy: If within 0.6% of a session trap pivot:

        # - Mandate defined-risk spread (HEDGED_SPREAD_MANDATORY) to eliminate naked theta loss.

        # - Tag warning in metrics and actionable plan.

        if not is_sim and alert.stage in ("IGNITED", "EARLY_WARNING", "CONFIRMED"):
            try:
                from engine.learning_engine import pattern_learning_engine

                eval_price = alert.trigger_level or alert.ltp

                if eval_price and eval_price > 0:
                    is_near_trap, trap_info = pattern_learning_engine.is_near_session_trap_pivot(
                        clean_target, eval_price
                    )

                    if is_near_trap and trap_info:
                        if not isinstance(alert.metrics, dict):
                            alert.metrics = {}

                        alert.metrics["session_trap_pivot"] = trap_info

                        alert.metrics["trap_warning"] = (
                            f"Near session {trap_info.get('trap_type', 'TRAP')} pivot "
                            f"(₹{trap_info.get('pivot_price', 0):,.1f}). Defined-risk hedge mandated."
                        )

                        if alert.actionable_plan and isinstance(alert.actionable_plan, dict):
                            alert.actionable_plan["trap_warning"] = alert.metrics["trap_warning"]

                            alert.actionable_plan["execution_style_mandate"] = (
                                "HEDGED_SPREAD_MANDATORY"
                            )

                            alert.actionable_plan["hedged_spread_required"] = True

                        logger.info(
                            f"[AutoAlertEngine] ⚠️ {clean_target} near session trap pivot ₹{trap_info.get('pivot_price', 0):,.1f}. "
                            f"Defined-risk spread plan mandated."
                        )

            except Exception as _e_trap:
                logger.debug(f"[AutoAlertEngine] Trap pivot check error: {_e_trap}")

        # 2bf. Sector Concurrency & Concentration Guard (Cluster Diversification):

        # Firing 3+ simultaneous trades in the same sector (e.g. INFY, TCS, WIPRO in IT)

        # creates triple-beta systemic concentration.

        # Policy: Max 2 concurrent active trades per sector cluster.
        if "_is_same_session" in locals():
            state._is_same_session = locals()["_is_same_session"]
        if "alert_dt_date" in locals():
            state.alert_dt_date = locals()["alert_dt_date"]
        if "clean_target" in locals():
            state.clean_target = locals()["clean_target"]
        if "is_index_trade" in locals():
            state.is_index_trade = locals()["is_index_trade"]
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        if "now" in locals():
            state.now = locals()["now"]
        if "pattern_learning_engine" in locals():
            state.pattern_learning_engine = locals()["pattern_learning_engine"]
        if "sym_count" in locals():
            state.sym_count = locals()["sym_count"]
        if "sym_session_key" in locals():
            state.sym_session_key = locals()["sym_session_key"]
        if "sym_sig" in locals():
            state.sym_sig = locals()["sym_sig"]
        if "to_dispatch" in locals():
            state.to_dispatch = locals()["to_dispatch"]
        if "v" in locals():
            state.v = locals()["v"]
        return None
