"""
engine/pipeline/engine_parts/admission_cluster.py — Opposing direction conflict and sector cluster correlation governor.
"""

from __future__ import annotations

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


class EngineAdmissionClusterMixin:
    def _adm_cluster_and_conflicts(self, state: Any) -> Optional[bool]:
        alert = state.alert
        _deferred_supremacy_targets = state._deferred_supremacy_targets
        clean_target = state.clean_target
        is_idx_target = state.is_idx_target
        is_sim = state.is_sim
        now = state.now
        underlying_sym = state.underlying_sym
        if not is_sim:
            target_root = (
                underlying_sym
                if (is_idx_target and underlying_sym in aae_facade()._INDEX_SYMS_SET)
                else clean_target
            )

            def _same_conflict_underlying(item: AutoAlert) -> bool:
                i_sym = self._clean_sym(item.symbol)
                if i_sym == target_root or i_sym == clean_target:
                    return True
                i_und = (
                    (item.metrics or {}).get("underlying")
                    if isinstance(item.metrics, dict)
                    else None
                )
                if i_und and self._clean_sym(str(i_und)) == target_root:
                    return True
                if is_idx_target and (
                    i_sym.startswith(target_root)
                    or (getattr(item, "contract_symbol", "") or "").upper().startswith(target_root)
                ):
                    return True
                return False

            with self._lock:
                cand_alerts = list(self._get_alerts_by_underlying_unlocked(target_root))
                if clean_target != target_root:
                    seen_ids = {id(x) for x in cand_alerts}
                    for extra_a in self._get_alerts_by_underlying_unlocked(clean_target):
                        if id(extra_a) not in seen_ids:
                            cand_alerts.append(extra_a)
                for active_a in cand_alerts:
                    if not _same_conflict_underlying(active_a):
                        continue

                    if (
                        active_a.is_invalidated
                        or not getattr(active_a, "is_active", True)
                        or active_a.stage
                        in (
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
                    ):
                        continue

                    a_dir = (active_a.direction or "").upper()

                    new_dir = (alert.direction or "").upper()

                    is_opposite = (
                        a_dir in ("BULLISH", "LONG", "BUY")
                        and new_dir in ("BEARISH", "SHORT", "SELL")
                    ) or (
                        a_dir in ("BEARISH", "SHORT", "SELL")
                        and new_dir in ("BULLISH", "LONG", "BUY")
                    )

                    if not is_opposite:
                        a_opt = (getattr(active_a, "option_type", "") or "").upper()

                        new_opt = (getattr(alert, "option_type", "") or "").upper()

                        if a_opt and new_opt and a_opt != new_opt:
                            is_opposite = True

                    if is_opposite:
                        a_ts = float(getattr(active_a, "created_epoch", 0.0) or 0.0) or None
                        if a_ts is None:
                            try:
                                c_str = (active_a.created_at or "").replace(" IST", "").strip()
                                a_dt = aae_facade().datetime.fromisoformat(c_str)
                                if a_dt.tzinfo is None:
                                    a_dt = a_dt.replace(tzinfo=IST)
                                a_ts = a_dt.timestamp()
                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                                )

                        age_sec = (now - a_ts) if a_ts else 0.0

                        metrics_d = getattr(alert, "metrics", {}) or {}

                        sig_list = metrics_d.get("signals") or []

                        # Strictly require structural market-structure reversal (CHoCH/MSS/Sweep),
                        # not routine pullback or single-leg option OI tags, before ever superseding.
                        has_rev = bool(
                            metrics_d.get("choch")
                            or metrics_d.get("mss")
                            or metrics_d.get("pdh_sweep")
                            or metrics_d.get("pdl_sweep")
                            or metrics_d.get("has_structural_sweep")
                            or metrics_d.get("liquidity_sweep")
                            or metrics_d.get("is_utad_reversal")
                            or metrics_d.get("is_spring_reversal")
                            or metrics_d.get("is_institutional_thrust")
                            or (
                                alert.alert_type
                                in (
                                    "AFTERNOON_THRUST",
                                    "SMT_SWEEP",
                                    "TURTLE_SOUP_SWEEP",
                                )
                            )
                            or any(
                                s
                                in (
                                    "PDH_SUPPLY_REJECTION",
                                    "PDL_DEMAND_REJECTION",
                                    "FAILED_DAY_LOW_BREAKDOWN",
                                    "FAILED_DAY_HIGH_BREAKOUT",
                                    "DEMAND_ZONE_SWEEP",
                                    "SUPPLY_ZONE_SWEEP",
                                    "DOUBLE_TOP_BREAKDOWN",
                                    "DOUBLE_BOTTOM_BREAKOUT",
                                    "INTRADAY_CAPITULATION_REVERSAL",
                                    "INTRADAY_CAPITULATION_TOP",
                                )
                                for s in sig_list
                            )
                        )

                        # Directional Supremacy Check:

                        def _calc_score(a: AutoAlert) -> float:

                            conf = float(getattr(a, "confidence", 70) or 70)

                            rr = 2.0

                            if a.target_level > 0 and a.stop_loss > 0 and a.trigger_level > 0:
                                risk = abs(a.trigger_level - a.stop_loss)

                                reward = abs(a.target_level - a.trigger_level)

                                if risk > 0:
                                    rr = min(4.0, max(1.0, reward / risk))

                            return conf * rr

                        active_score = _calc_score(active_a)

                        incoming_score = _calc_score(alert)

                        # Un-triggered proximity watches (PRIMED / EARLY_WARNING / RADAR / is_watch_only)
                        # must NEVER invalidate or supersede an already-triggered active opposing trade.
                        _untriggered_watch_stages = ("EARLY_WARNING", "RADAR", "PRIMED", "WATCH")
                        _triggered_active_stages = (
                            "CONFIRMED",
                            "IGNITED",
                            "T0_5_ACHIEVED",
                            "T1_ACHIEVED",
                            "T2_ACHIEVED",
                            "DE_RISK_0_5R",
                            "BREAKEVEN_LOCKED",
                            "TRAILING_UPDATE",
                            "SPREAD_PROFIT_70",
                            "SPREAD_FREE_ROLL",
                            "PARTIAL_PROFIT",
                            "RUNNER",
                        )
                        _incoming_is_untriggered_watch = str(
                            getattr(alert, "stage", "") or ""
                        ).upper() in _untriggered_watch_stages or bool(
                            (getattr(alert, "actionable_plan", None) or {}).get(
                                "is_watch_only", False
                            )
                        )
                        _existing_is_triggered = str(
                            getattr(active_a, "stage", "") or ""
                        ).upper() in _triggered_active_stages or bool(
                            getattr(active_a, "has_triggered", False)
                        )

                        # Minimum 10m directional soak window before superseding an active in-flight trade
                        min_supremacy_age = 600.0 if is_idx_target else 300.0
                        has_supremacy = (
                            (not (_incoming_is_untriggered_watch and _existing_is_triggered))
                            and (age_sec >= min_supremacy_age)
                            and (
                                (has_rev and incoming_score >= active_score)
                                or incoming_score >= (active_score + 30)
                                or (
                                    alert.confidence >= active_a.confidence + 8
                                    and incoming_score >= (active_score + 15)
                                )
                            )
                        )

                        if has_supremacy:
                            # Stage supersession until AFTER Tier-1/Tier-2 scrutiny and all record_alert() gates pass,
                            # so a subsequently rejected candidate never kills a valid active trade.
                            _derisked_sup_stages = frozenset(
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
                            _is_active_derisked = (
                                getattr(active_a, "stage", "") in _derisked_sup_stages
                                or getattr(active_a, "status", "")
                                in ("TARGET_ACHIEVED", "COMPLETED")
                                or getattr(active_a, "target_status", "") == "TARGET_ACHIEVED"
                                or bool(getattr(active_a, "is_breakeven_ratcheted", False))
                            )
                            _deferred_supremacy_targets.append(
                                (
                                    active_a,
                                    _is_active_derisked,
                                    new_dir,
                                    incoming_score,
                                    active_score,
                                    list(sig_list or []),
                                )
                            )

                        elif age_sec < 1800.0:  # 30 minutes
                            logger.info(
                                f"[AutoAlertEngine] 🛑 Active Opposing Direction Conflict for {target_root}: "
                                f"Existing active {a_dir} alert ({active_a.alert_id}) is in-flight ({age_sec / 60:.1f}m old, score={active_score:.0f} vs {incoming_score:.0f}). "
                                f"Suppressed weaker contradictory {new_dir} alert ({alert.alert_type})."
                            )

                            return False

        # 0a. Test Runner Detection

        is_test_runner = (
            is_sim
            or (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        # 00f-3. Sector Cluster Correlation Governor (Leading RS Leader Selection)

        # Prevents correlated portfolio crowding (e.g. 3-4 simultaneous IT or Banking breakouts).

        # Selects the single strongest Relative Strength / TOD-RVOL leader and attaches defined-risk hedge for followers.

        # Stocks F&O pacing: increase capacity by +1 per hour per session if Apex!

        if not is_sim and not is_idx_target:
            try:
                from analysis.universe import get_stock_sector

                sec_id, sec_name = get_stock_sector(clean_target)

                if sec_id and sec_id != "index":
                    if isinstance(alert.metrics, dict):
                        alert.metrics["sector_id"] = sec_id

                        alert.metrics["sector_name"] = sec_name

                    with self._lock:
                        active_sector_leaders = [
                            a
                            for a in self._get_active_alerts_unlocked()
                            if not a.is_invalidated
                            and getattr(a, "is_active", True)
                            and a.stage
                            not in (
                                "INVALIDATED",
                                "COMPLETED",
                                "EXPIRED",
                                "TARGET_ACHIEVED",
                                "RUNNER_EXIT",
                                "CANCELLED",
                                "SETUP_DISQUALIFIED",
                            )
                            and (getattr(a, "metrics", {}) or {}).get("sector_id") == sec_id
                            and self._clean_sym(a.symbol) != clean_target
                        ]

                        existing_leader = (
                            active_sector_leaders[0] if active_sector_leaders else None
                        )

                        incoming_rvol = float(
                            (alert.metrics or {}).get("tod_rvol")
                            or (alert.metrics or {}).get("rvol")
                            or 0.0
                        )

                        leader_rvol = (
                            float(
                                (existing_leader.metrics or {}).get("tod_rvol")
                                or (existing_leader.metrics or {}).get("rvol")
                                or 0.0
                            )
                            if existing_leader
                            else 0.0
                        )

                        incoming_conf = getattr(alert, "confidence", 0) or 0

                        leader_conf = (
                            getattr(existing_leader, "confidence", 0) or 0 if existing_leader else 0
                        )

                        is_apex_candidate = bool(
                            (alert.metrics or {}).get("is_apex_confluence")
                            or incoming_conf >= 90
                            or (alert.metrics or {}).get("conviction_tier") == "APEX_CONFLUENCE"
                        )

                        # Check if incoming candidate is decisively stronger leader promotion

                        is_stronger_leader = bool(
                            existing_leader
                            and incoming_rvol >= 1.25
                            and incoming_conf >= leader_conf
                            and (
                                (leader_rvol > 0 and incoming_rvol >= 1.25 * leader_rvol)
                                or (incoming_conf >= leader_conf + 5)
                            )
                        )

                        if is_stronger_leader:
                            logger.info(
                                f"[AutoAlertEngine] 👑 Sector Leader Promoted for {sec_name}: {clean_target} "
                                f"(RVOL {incoming_rvol:.1f}x, Conf {incoming_conf}%) promoted over "
                                f"{existing_leader.symbol} (RVOL {leader_rvol:.1f}x, Conf {leader_conf}%)."
                            )

                            if isinstance(alert.metrics, dict):
                                alert.metrics["is_sector_leader"] = True

                                alert.metrics["promoted_over"] = existing_leader.symbol

                                alert.metrics["is_concurrent_sector_setup"] = True

                                alert.metrics["concurrent_sector_peer"] = existing_leader.symbol

                            if hasattr(alert, "record_audit"):
                                alert.record_audit(
                                    "SECTOR_LEADER_PROMOTED",
                                    f"Promoted as sector leader over {existing_leader.symbol}",
                                    actor="SECTOR_GOVERNOR",
                                    details={"promoted_over": existing_leader.symbol},
                                )

                        elif len(active_sector_leaders) >= 2:
                            has_actionable_plan = bool(
                                alert.actionable_plan
                                and isinstance(alert.actionable_plan, dict)
                                and (
                                    alert.actionable_plan.get("recommended_entry")
                                    or alert.actionable_plan.get("entry_range")
                                    or alert.actionable_plan.get("stop_loss")
                                )
                            )

                            if not has_actionable_plan:
                                logger.info(
                                    f"[AutoAlertEngine] 🛑 SECTOR CLUSTER HELD for {clean_target}: "
                                    f"Sector '{sec_name}' already at max capacity ({len(active_sector_leaders)} active: "
                                    f"{[a.symbol for a in active_sector_leaders]}). "
                                    f"Suppressed to prevent correlated portfolio cluster risk."
                                )

                                if hasattr(alert, "record_audit"):
                                    alert.record_audit(
                                        "SECTOR_CLUSTER_HELD",
                                        f"Sector '{sec_name}' at max capacity ({len(active_sector_leaders)} active: {[a.symbol for a in active_sector_leaders]})",
                                        actor="SECTOR_GOVERNOR",
                                        details={
                                            "active_leaders": [
                                                a.symbol for a in active_sector_leaders
                                            ]
                                        },
                                    )

                                return False

                            else:
                                if isinstance(alert.metrics, dict):
                                    alert.metrics["sector_cluster_cap_reached"] = True

                                    alert.metrics["sector_concurrency_count"] = len(
                                        active_sector_leaders
                                    )

                                    alert.metrics["sector_concurrency_note"] = (
                                        f"Sector cluster limit reached ({sec_name}: {len(active_sector_leaders)} active). "
                                        f"Defined-risk hedge/spread recommended."
                                    )

                                alert.actionable_plan["sector_concurrency_warning"] = (
                                    f"Sector cluster limit reached ({sec_name}: {len(active_sector_leaders)} active). "
                                    f"Defined-risk hedge/spread recommended."
                                )

                                alert.actionable_plan["execution_style_mandate"] = (
                                    "HEDGED_SPREAD_MANDATORY"
                                )

                                logger.info(
                                    f"[AutoAlertEngine] ⚠️ Sector concurrency limit for {sec_name} reached "
                                    f"({len(active_sector_leaders)} active). Defined-risk hedge attached."
                                )

                        elif len(active_sector_leaders) == 1:
                            if is_apex_candidate:
                                logger.info(
                                    f"[AutoAlertEngine] 🤝 Sector Concurrency Apex Expansion: Allowed concurrent leader {clean_target} "
                                    f"alongside {existing_leader.symbol} in sector '{sec_name}' (Apex Confluence)."
                                )

                                if isinstance(alert.metrics, dict):
                                    alert.metrics["is_concurrent_sector_setup"] = True

                                    alert.metrics["concurrent_sector_peer"] = existing_leader.symbol

                            else:
                                logger.info(
                                    f"[AutoAlertEngine] 🛑 SECTOR CLUSTER FOLLOWER SUPPRESSED for {clean_target}: "
                                    f"Sector '{sec_name}' already led by {existing_leader.symbol} (RVOL {leader_rvol:.1f}x, Conf {leader_conf}%). "
                                    f"Follower {clean_target} (RVOL {incoming_rvol:.1f}x, Conf {incoming_conf}%) held to prevent correlated cluster risk."
                                )

                                if hasattr(alert, "record_audit"):
                                    alert.record_audit(
                                        "SECTOR_FOLLOWER_SUPPRESSED",
                                        f"Follower suppressed; sector already led by {existing_leader.symbol}",
                                        actor="SECTOR_GOVERNOR",
                                        details={"existing_leader": existing_leader.symbol},
                                    )

                                return False

                        else:
                            if isinstance(alert.metrics, dict):
                                alert.metrics["is_sector_leader"] = True

            except Exception as e_cluster:
                logger.debug(
                    f"[AutoAlertEngine] Sector cluster governor non-fatal error: {e_cluster}"
                )
        if "_deferred_supremacy_targets" in locals():
            state._deferred_supremacy_targets = locals()["_deferred_supremacy_targets"]
        if "c_str" in locals():
            state.c_str = locals()["c_str"]
        if "clean_target" in locals():
            state.clean_target = locals()["clean_target"]
        if "conf" in locals():
            state.conf = locals()["conf"]
        if "get_stock_sector" in locals():
            state.get_stock_sector = locals()["get_stock_sector"]
        if "incoming_rvol" in locals():
            state.incoming_rvol = locals()["incoming_rvol"]
        if "is_idx_target" in locals():
            state.is_idx_target = locals()["is_idx_target"]
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        if "is_test_runner" in locals():
            state.is_test_runner = locals()["is_test_runner"]
        if "now" in locals():
            state.now = locals()["now"]
        if "reward" in locals():
            state.reward = locals()["reward"]
        if "risk" in locals():
            state.risk = locals()["risk"]
        if "rr" in locals():
            state.rr = locals()["rr"]
        if "sec_id" in locals():
            state.sec_id = locals()["sec_id"]
        if "sec_name" in locals():
            state.sec_name = locals()["sec_name"]
        if "underlying_sym" in locals():
            state.underlying_sym = locals()["underlying_sym"]
        return None
