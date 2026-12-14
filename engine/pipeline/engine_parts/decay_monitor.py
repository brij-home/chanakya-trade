"""
engine/pipeline/engine_parts/decay_monitor.py — In-flight decay detection and stagnation exits.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
from typing import TYPE_CHECKING, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineDecayMonitorMixin:
    def check_and_alert_in_flight_decay(
        self,
        exchanges: Optional[list[str]] = None,
        quotes_map: Optional[dict[str, float]] = None,
    ) -> list[AutoAlert]:
        """

        Scans all active (non-invalidated, non-completed) alerts against live market price to detect:

          1. Danger Zone Proximity: >= 70% risk budget consumed or within <= 1.5% of Stop-Loss.

          2. Theta Decay Stagnation: Option positions active >= 15m with P&L <= 0%.

        Dispatches high-priority IN_FLIGHT_WARNING alerts with strict one-shot latching.

        """

        from engine.alert_evaluator import evaluate_alert_in_flight_decay

        now_dt = aae_facade().datetime.now(IST)

        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")

        warning_alerts: list[AutoAlert] = []

        exch_filter = {e.upper() for e in exchanges} if exchanges else None

        def _is_fresh_undispatched(alert_obj: AutoAlert) -> bool:

            if getattr(alert_obj, "stage", "") != "IGNITED":
                return False

            if getattr(alert_obj, "telegram_dispatched", False):
                return False

            if getattr(alert_obj, "alert_id", "").startswith(("latch-test", "test-", "mock-")):
                return False

            call_ts = (
                getattr(alert_obj, "triggered_at", None)
                or getattr(alert_obj, "original_call_time", None)
                or getattr(alert_obj, "created_at", None)
                or ""
            )

            if not call_ts:
                return True

            clean_ts = str(call_ts).replace(" IST", "").strip()[:19]

            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    call_dt = aae_facade().datetime.strptime(clean_ts, fmt).replace(tzinfo=IST)

                    return (now_dt - call_dt).total_seconds() < 60.0

                except ValueError as e_parse:
                    logger.debug(
                        f"[auto_alert_engine] Datetime format parse note for {clean_ts}: {e_parse}"
                    )

            return False

        with self._lock:
            active_alerts = [
                a
                for a in self._alerts
                if not a.is_invalidated
                and not a.is_archived
                and a.stage
                not in (
                    "INVALIDATED",
                    "COMPLETED",
                    "IN_FLIGHT_WARNING",
                    "EARLY_WARNING",
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "TARGET_ACHIEVED",
                    "FINAL_TARGET",
                    "TIME_STOP_EXIT",
                    "TIME_STOP_SCRATCH",
                )
                and (
                    a.stage
                    in (
                        "IGNITED",
                        "TRAILING_UPDATE",
                        "T0_5_ACHIEVED",
                        "DE_RISK_0_5R",
                        "BREAKEVEN_LOCKED",
                    )
                    or getattr(a, "triggered_at", None) is not None
                )
                and not getattr(a, "in_flight_warning_sent", False)
                and getattr(a, "target_status", "")
                not in (
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "FINAL_ACHIEVED",
                    "TARGET_ACHIEVED",
                    "TIME_STOP_EXIT",
                )
                and not any(
                    m in (getattr(a, "achieved_milestones", []) or [])
                    for m in (
                        "T1_ACHIEVED",
                        "T2_ACHIEVED",
                        "FINAL_ACHIEVED",
                        "TARGET_ACHIEVED",
                    )
                )
                and not (a.environment == "TEST" or not a.is_live)
                and (not exch_filter or (a.exchange or "NSE").upper() in exch_filter)
                and not _is_fresh_undispatched(a)
            ]

        # Batch-refresh all in-flight alert symbols in ONE get_quote() call if not provided.

        inflight_ltp_batch = (
            quotes_map if quotes_map is not None else self._batch_refresh_quotes(active_alerts)
        )

        for alert in active_alerts:
            try:
                # Resolve LTP from pre-fetched batch map — O(1), no network call

                lookup_sym = self._lookup_sym(alert)

                cur_quote_ltp = inflight_ltp_batch.get(lookup_sym)

                if cur_quote_ltp and cur_quote_ltp > 0:
                    alert.ltp = cur_quote_ltp

                eval_res = evaluate_alert_in_flight_decay(alert, current_ltp=cur_quote_ltp)

                if not eval_res or not eval_res.triggered:
                    # 0DTE Afternoon Theta-Stagnation Scratch Bailout:

                    # Specialized check post-13:30 IST on Thursdays (Nifty) and Fridays (Sensex)

                    # If position stagnates within ±0.15% for > 15m without reaching Target 1,

                    # emit a THETA_STAGNATION_SCRATCH recommendation to exit at -5% to -10%.

                    now_dt = aae_facade().datetime.now(IST)

                    is_post_1330 = now_dt.hour > 13 or (now_dt.hour == 13 and now_dt.minute >= 30)

                    clean_u = (
                        (alert.symbol or "")
                        .replace("NSE:", "")
                        .replace("NFO:", "")
                        .replace("BSE:", "")
                        .strip()
                        .upper()
                    )

                    # Shared explicit 0DTE resolution only (no weekday+name guesses per SAFETY_CONTRACTS.md)
                    is_index_0dte = bool(
                        getattr(alert, "dte", None) == 0
                        or getattr(alert, "is_0dte", False)
                        or (isinstance(alert.metrics, dict) and alert.metrics.get("is_0dte"))
                        or (
                            getattr(alert, "expiry_date", None)
                            and str(getattr(alert, "expiry_date"))[:10]
                            == now_dt.strftime("%Y-%m-%d")
                        )
                    )

                    is_opt = bool(
                        alert.option_type
                        or alert.strike
                        or "OPTION" in str(alert.alert_type).upper()
                        or "GAMMA" in str(alert.alert_type).upper()
                    )

                    if is_post_1330 and is_index_0dte and is_opt:
                        created_dt = None

                        clean_ts = (
                            (
                                getattr(alert, "original_call_time", None)
                                or getattr(alert, "triggered_at", None)
                                or getattr(alert, "created_at", "")
                                or ""
                            )
                            .replace(" IST", "")
                            .strip()[:19]
                        )

                        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                            try:
                                created_dt = (
                                    aae_facade()
                                    .datetime.strptime(clean_ts, fmt)
                                    .replace(tzinfo=IST)
                                )

                                break

                            except ValueError as e:
                                logger.debug(
                                    f"[AutoAlertEngine] Datetime parse attempt suppressed: {e}"
                                )

                        is_swing = any(
                            s in str(getattr(alert, "time_horizon", "") or "").upper()
                            or s
                            in str(
                                (getattr(alert, "actionable_plan", {}) or {}).get(
                                    "time_horizon", ""
                                )
                            ).upper()
                            for s in ("SWING", "POSITIONAL")
                        )
                        if created_dt and not is_swing:
                            elapsed_sec = (now_dt - created_dt).total_seconds()

                            if elapsed_sec >= 900.0:  # > 15 minutes
                                ref_spot = (
                                    alert.underlying_spot
                                    or (
                                        alert.metrics.get("spot")
                                        if isinstance(alert.metrics, dict)
                                        else None
                                    )
                                    or alert.trigger_level
                                )

                                cur_spot = (
                                    inflight_ltp_batch.get(f"NSE:{clean_u}")
                                    or inflight_ltp_batch.get(clean_u)
                                    or alert.underlying_spot
                                )

                                is_stagnant = False

                                if ref_spot and cur_spot and ref_spot > 0:
                                    spot_change_pct = abs(cur_spot - ref_spot) / ref_spot * 100.0

                                    is_stagnant = spot_change_pct <= 0.15

                                elif alert.pnl_pct is not None:
                                    is_stagnant = -10.0 <= alert.pnl_pct <= 2.0

                                else:
                                    is_stagnant = True

                                if is_stagnant and getattr(alert, "target_status", "") not in (
                                    "T1_ACHIEVED",
                                    "T2_ACHIEVED",
                                    "TARGET_ACHIEVED",
                                ):
                                    elapsed_m = int(elapsed_sec // 60)

                                    from engine.alert_evaluator import InFlightWarningEvaluation

                                    eval_res = InFlightWarningEvaluation(
                                        triggered=True,
                                        warning_type="THETA_STAGNATION_SCRATCH",
                                        reason=(
                                            f"0DTE post-13:30 IST stagnation: Spot unmoved within ±0.15% for {elapsed_m}m without reaching T1."
                                        ),
                                        coaching_decision="THETA_STAGNATION_SCRATCH",
                                        current_ltp=cur_quote_ltp or alert.ltp,
                                        entry_price=alert.trigger_level,
                                        stop_loss=alert.stop_loss,
                                        risk_consumed_pct=50.0,
                                        pnl_pct=alert.pnl_pct or -5.0,
                                        headline=f"⚡ [THETA SCRATCH BAILOUT] {alert.symbol}: Post-13:30 Stagnation Scratch ({elapsed_m}m)",
                                        summary=(
                                            f"0DTE afternoon theta cliff: Position active for {elapsed_m}m post-13:30 IST with spot stagnant (±0.15%) without reaching T1. "
                                            f"DECISION: THETA_STAGNATION_SCRATCH. Scratch trade immediately at -5% to -10% to prevent terminal theta evaporation."
                                        ),
                                    )

                    elif is_opt and (dtime(11, 30) <= now_dt.time() < dtime(14, 0)):
                        # General Options / Intraday Midday Stagnation Scratch (11:30–14:00 IST):
                        # Exempt MCX commodities / Crypto (23:30 IST / 24x7 sessions) and >= 14 DTE contracts
                        _exch_st = str(getattr(alert, "exchange", "") or "").upper()
                        _seg_st = str(getattr(alert, "segment", "") or "").upper()
                        _dte_st = (getattr(alert, "metrics", {}) or {}).get("dte")
                        _is_comm_or_crypto_st = _exch_st in (
                            "MCX",
                            "CRYPTO",
                            "BINANCE",
                            "DERIBIT",
                        ) or _seg_st in ("COMMODITY", "CRYPTO")
                        _is_long_dte_st = _dte_st is not None and int(_dte_st) >= 14
                        if _is_comm_or_crypto_st or _is_long_dte_st:
                            created_dt = None
                        else:
                            created_dt = None

                            clean_ts = (
                                (
                                    getattr(alert, "original_call_time", None)
                                    or getattr(alert, "triggered_at", None)
                                    or getattr(alert, "created_at", "")
                                    or ""
                                )
                                .replace(" IST", "")
                                .strip()[:19]
                            )

                            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                                try:
                                    created_dt = (
                                        aae_facade()
                                        .datetime.strptime(clean_ts, fmt)
                                        .replace(tzinfo=IST)
                                    )

                                    break

                                except ValueError as e:
                                    logger.debug(
                                        f"[AutoAlertEngine] Datetime parse attempt suppressed: {e}"
                                    )

                        is_swing = any(
                            s in str(getattr(alert, "time_horizon", "") or "").upper()
                            or s
                            in str(
                                (getattr(alert, "actionable_plan", {}) or {}).get(
                                    "time_horizon", ""
                                )
                            ).upper()
                            for s in ("SWING", "POSITIONAL")
                        )
                        if created_dt and not is_swing:
                            elapsed_sec = (now_dt - created_dt).total_seconds()

                            if elapsed_sec >= 2700.0:  # >= 45 minutes
                                is_flat = False

                                pnl = alert.pnl_pct

                                if pnl is not None:
                                    is_flat = -8.0 <= pnl <= 5.0

                                elif alert.r_multiple is not None:
                                    is_flat = -0.25 <= float(alert.r_multiple) <= 0.25

                                else:
                                    is_flat = True

                                if is_flat and getattr(alert, "target_status", "") not in (
                                    "T1_ACHIEVED",
                                    "T2_ACHIEVED",
                                    "TARGET_ACHIEVED",
                                ):
                                    elapsed_m = int(elapsed_sec // 60)

                                    from engine.alert_evaluator import InFlightWarningEvaluation

                                    _pnl_stag = float(alert.pnl_pct or 0.0)
                                    _is_early_cut_stag = _pnl_stag <= -2.0
                                    _dec_stag = (
                                        "EXIT AT CMP (EARLY CUT · STAGNATION)"
                                        if _is_early_cut_stag
                                        else "VELOCITY_STAGNATION_SCRATCH"
                                    )
                                    _hl_stag = (
                                        f"⏱️ [VELOCITY STAGNATION CUT] {alert.symbol}: Midday Stagnation ({elapsed_m}m)"
                                        if _is_early_cut_stag
                                        else f"⏱️ [VELOCITY STAGNATION SCRATCH] {alert.symbol}: Midday Stagnation ({elapsed_m}m)"
                                    )

                                    eval_res = InFlightWarningEvaluation(
                                        triggered=True,
                                        warning_type="VELOCITY_STAGNATION_SCRATCH",
                                        reason=(
                                            f"Midday lull velocity stagnation: Position active for {elapsed_m}m without directional progress."
                                        ),
                                        coaching_decision=_dec_stag,
                                        current_ltp=cur_quote_ltp or alert.ltp,
                                        entry_price=alert.trigger_level,
                                        stop_loss=alert.stop_loss,
                                        risk_consumed_pct=30.0,
                                        pnl_pct=_pnl_stag,
                                        headline=_hl_stag,
                                        summary=(
                                            f"Midday momentum dryup: Position active for {elapsed_m}m without reaching T1. "
                                            f"DECISION: {'EXIT AT CMP (EARLY CUT)' if _is_early_cut_stag else 'VELOCITY_STAGNATION_SCRATCH'}."
                                        ),
                                    )

                if not eval_res or not eval_res.triggered:
                    continue

                with self._lock:
                    alert.in_flight_warning_sent = True

                    alert.in_flight_warning_reason = eval_res.reason

                    alert.in_flight_warning_at = now_iso

                    alert.updated_at = now_iso

                    alert.stage = "IN_FLIGHT_WARNING"

                    alert.headline = eval_res.headline

                    alert.summary = eval_res.summary

                    alert.trailing_decision = eval_res.coaching_decision

                    if eval_res.pnl_pct is not None:
                        alert.pnl_pct = max(-100.0, min(1000.0, float(eval_res.pnl_pct)))

                    else:
                        alert.pnl_pct = None

                    if (
                        eval_res.coaching_decision == "THETA_STAGNATION_SCRATCH"
                        or "THETA_STAGNATION_SCRATCH" in str(eval_res.summary)
                        or "THETA SCRATCH BAILOUT" in str(eval_res.headline)
                    ):
                        alert.theta_scratch_recommended = True

                        alert.stagnation_bailout_reason = eval_res.summary

                        if hasattr(alert, "record_audit"):
                            alert.record_audit(
                                "THETA_STAGNATION_SCRATCH",
                                f"0DTE afternoon theta stagnation scratch recommended at {eval_res.pnl_pct:+.1f}%.",
                                actor="THETA_SENTINEL",
                                details={
                                    "pnl_pct": eval_res.pnl_pct,
                                    "coaching_decision": eval_res.coaching_decision,
                                    "reason": eval_res.reason,
                                },
                            )

                    if eval_res.hedge_plan:
                        if not isinstance(alert.metrics, dict):
                            alert.metrics = {}

                        alert.metrics["in_flight_hedge_plan"] = eval_res.hedge_plan

                        if hasattr(alert, "record_audit"):
                            alert.record_audit(
                                "IN_FLIGHT_HEDGE_SHIFT",
                                f"In-flight theta defense: {eval_res.hedge_plan.get('guidance', '')}",
                                actor="DECAY_EVALUATOR",
                                details=eval_res.hedge_plan,
                            )

                    self._save()

                self._dispatch(alert)

                warning_alerts.append(alert)

                logger.warning(
                    f"[AutoAlertEngine] Alert {alert.alert_id} IN-FLIGHT WARNING: {eval_res.reason}"
                )

            except Exception as e:
                logger.debug(
                    f"[AutoAlertEngine] In-flight decay check error for {alert.symbol}: {e}"
                )

        return warning_alerts
