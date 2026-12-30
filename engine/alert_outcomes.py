"""Evidence-qualified terminal outcomes for alert-path detector calibration.

These records describe a market-price path from an immutable setup anchor. They
are not broker fills, realized account P&L, or evidence of execution quality.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import math
from typing import Any, Optional

from engine.alert_expiry import is_alert_option_premium_level, is_option_seller

logger = logging.getLogger(__name__)

_PARTIAL_EXIT_MILESTONES = frozenset(
    {
        "T0_5_ACHIEVED",
        "DE_RISK_0_5R",
        "T1_ACHIEVED",
        "T2_ACHIEVED",
        "T3_ACHIEVED",
        "BREAKEVEN_LOCKED",
    }
)


@dataclass(frozen=True)
class TerminalForwardOutcome:
    """A terminal mark-to-market observation with immutable entry and stop anchors."""

    entry_price: float
    initial_stop_loss: float
    exit_price: float
    pnl_points: float
    pnl_pct: float
    realized_r: float
    outcome_mode: str = "TERMINAL"


def _resolve_anchor_and_unscaled_r(
    alert: Any, exit_price: Any
) -> Optional[tuple[float, float, float, float, float, float]]:
    """Validate triggered setup anchors and compute unscaled terminal PnL and R."""
    if not bool(getattr(alert, "has_triggered", False)):
        return None

    direction = str(getattr(alert, "direction", "")).upper().strip()
    # A neutral or multi-leg payoff cannot be inferred from one quoted price.
    if direction not in {"BULLISH", "BEARISH", "BULL", "BEAR", "LONG", "SHORT", "BUY", "SELL"}:
        return None

    is_option = is_alert_option_premium_level(alert)
    if is_option:
        entry_raw = getattr(alert, "initial_entry_premium", None) or getattr(
            alert, "trigger_level", None
        )
    else:
        entry_raw = getattr(alert, "trigger_level", None)

    stop_raw = getattr(alert, "initial_stop_loss", None)
    try:
        entry = float(entry_raw)
        stop = float(stop_raw)
        exit_value = float(exit_price)
    except (TypeError, ValueError):
        return None

    if not all(math.isfinite(value) and value > 0 for value in (entry, stop, exit_value)):
        return None

    short_payoff = (is_option and is_option_seller(alert)) or (
        not is_option and direction in ("BEARISH", "BEAR", "SHORT", "SELL")
    )
    if short_payoff:
        if stop <= entry:
            return None
        pnl_points = entry - exit_value
    else:
        if stop >= entry:
            return None
        pnl_points = exit_value - entry

    initial_risk = abs(entry - stop)
    if initial_risk <= 0:
        return None
    realized_r = pnl_points / initial_risk
    pnl_pct = pnl_points / entry * 100.0
    if not math.isfinite(realized_r) or realized_r < -5.0 or realized_r > 25.0:
        return None
    return entry, stop, exit_value, pnl_points, pnl_pct, realized_r


def calculate_terminal_forward_outcome(
    alert: Any, exit_price: Any
) -> Optional[TerminalForwardOutcome]:
    """Calculate a conservative terminal R only when the path is unscaled.

    Excludes alerts with partial-scale milestones so callers requiring pure
    single-exit terminal observations retain exact unscaled path semantics.
    """
    resolved = _resolve_anchor_and_unscaled_r(alert, exit_price)
    if resolved is None:
        return None

    milestones = {
        str(value).upper() for value in (getattr(alert, "achieved_milestones", None) or [])
    }
    stage = str(getattr(alert, "stage", "")).upper()
    target_status = str(getattr(alert, "target_status", "")).upper()
    if "RUNNER" in stage or "RUNNER" in target_status:
        return None
    if milestones.intersection(_PARTIAL_EXIT_MILESTONES) or any(
        marker in stage or marker in target_status for marker in _PARTIAL_EXIT_MILESTONES
    ):
        return None

    entry, stop, exit_value, pnl_points, pnl_pct, realized_r = resolved
    return TerminalForwardOutcome(
        entry_price=entry,
        initial_stop_loss=stop,
        exit_price=exit_value,
        pnl_points=pnl_points,
        pnl_pct=pnl_pct,
        realized_r=realized_r,
        outcome_mode="TERMINAL",
    )


def calculate_blended_forward_outcome(
    alert: Any, exit_price: Any
) -> Optional[TerminalForwardOutcome]:
    """Calculate realized R across unscaled AND partial-scale / runner alert paths.

    Fixes survivor/loser telemetry bias where scaled winners (DE_RISK_0_5R,
    T0_5_ACHIEVED, T1_ACHIEVED, T2_ACHIEVED, BREAKEVEN_LOCKED, RUNNER) were
    silently dropped from calibration while unscaled stop-outs were recorded.
    """
    resolved = _resolve_anchor_and_unscaled_r(alert, exit_price)
    if resolved is None:
        return None
    entry, stop, exit_value, pnl_points, pnl_pct, residual_r = resolved

    milestones = {
        str(value).upper() for value in (getattr(alert, "achieved_milestones", None) or [])
    }
    stage = str(getattr(alert, "stage", "")).upper()
    target_status = str(getattr(alert, "target_status", "")).upper()
    has_partial = bool(
        "RUNNER" in stage
        or "RUNNER" in target_status
        or milestones.intersection(_PARTIAL_EXIT_MILESTONES)
        or any(marker in stage or marker in target_status for marker in _PARTIAL_EXIT_MILESTONES)
    )
    if not has_partial:
        return TerminalForwardOutcome(
            entry_price=entry,
            initial_stop_loss=stop,
            exit_price=exit_value,
            pnl_points=pnl_points,
            pnl_pct=pnl_pct,
            realized_r=residual_r,
            outcome_mode="TERMINAL",
        )

    # Reconstruct conservative tranche weights matching alert_evaluator milestones:
    # - T0.5 / DE_RISK_0_5R scales 35% at +0.75R (or +1.15R for long options)
    # - T1_ACHIEVED scales remaining portion up to 50% total at +2.0R
    # - T2_ACHIEVED scales an additional 25% at +4.0R
    # If neither T0.5 nor T1 nor T2 fired (e.g. BE-locked runner), treat 100% at exit_value.
    initial_risk = abs(entry - stop)
    is_option = is_alert_option_premium_level(alert)
    direction = str(getattr(alert, "direction", "")).upper().strip()
    short_payoff = (is_option and is_option_seller(alert)) or (
        not is_option and direction in ("BEARISH", "BEAR", "SHORT", "SELL")
    )
    t1_target = getattr(alert, "target_level", None)
    t1_r = 2.0
    if t1_target is not None:
        try:
            t1_f = float(t1_target)
            if math.isfinite(t1_f) and t1_f > 0:
                calc_t1_r = ((entry - t1_f) if short_payoff else (t1_f - entry)) / initial_risk
                if 0.5 <= calc_t1_r <= 10.0:
                    t1_r = calc_t1_r
        except (TypeError, ValueError) as e_suppressed:
            logger.debug(f"[alert_outcomes] Non-fatal exception suppressed: {e_suppressed}")

    booked_weight = 0.0
    booked_r = 0.0
    if "T0_5_ACHIEVED" in milestones or "DE_RISK_0_5R" in milestones:
        t0_5_r = 1.15 if (is_option and not short_payoff) else 0.75
        booked_weight += 0.35
        booked_r += 0.35 * min(t0_5_r, max(t1_r * 0.6, 0.5))
    if "T1_ACHIEVED" in milestones or "T1_ACHIEVED" in stage or "T1_ACHIEVED" in target_status:
        w1 = max(0.0, 0.50 - booked_weight)
        if w1 > 0:
            booked_weight += w1
            booked_r += w1 * t1_r
    if "T2_ACHIEVED" in milestones or "T2_ACHIEVED" in stage or "T2_ACHIEVED" in target_status:
        w2 = min(0.25, max(0.0, 1.0 - booked_weight))
        if w2 > 0:
            booked_weight += w2
            booked_r += w2 * max(t1_r * 2.0, 4.0)

    rem_weight = max(0.0, 1.0 - booked_weight)
    blended_r = round(booked_r + rem_weight * residual_r, 4)
    if not math.isfinite(blended_r) or blended_r < -5.0 or blended_r > 25.0:
        return None
    blended_pts = blended_r * initial_risk
    blended_pct = (blended_pts / entry) * 100.0
    return TerminalForwardOutcome(
        entry_price=entry,
        initial_stop_loss=stop,
        exit_price=exit_value,
        pnl_points=blended_pts,
        pnl_pct=blended_pct,
        realized_r=blended_r,
        outcome_mode="BLENDED_TRANCHE",
    )


def record_terminal_forward_outcome(
    alert: Any,
    outcome: Optional[TerminalForwardOutcome],
    *,
    event: str,
) -> None:
    """Persist one explicitly labeled terminal forward-path sample when eligible."""
    if outcome is None:
        logger.info(
            "[AlertOutcomes] Detector calibration skipped for %s at %s: "
            "no complete unscaled terminal path with immutable entry/stop anchors",
            getattr(alert, "alert_id", "unknown"),
            event,
        )
        return

    if (
        not bool(getattr(alert, "is_live", False))
        or str(getattr(alert, "environment", "")).upper() != "LIVE"
        or getattr(alert, "_last_price_provenance", None) == "SYNTHETIC_BS_PROXY"
    ):
        logger.info(
            "[AlertOutcomes] Detector calibration skipped for non-live/synthetic alert %s at %s",
            getattr(alert, "alert_id", "unknown"),
            event,
        )
        return

    realized_r = outcome.realized_r
    # Scratch band [-0.15R, +0.15R]: prevents +0.01R breakeven scratches (pre-STT)
    # from inflating win-rate and masking reverse-payoff dynamics.
    result = "WIN" if realized_r > 0.15 else "LOSS" if realized_r < -0.15 else "FLAT"
    aid_str = str(getattr(alert, "alert_id", ""))
    atype_str = str(getattr(alert, "alert_type", ""))
    try:
        from engine.detector_circuit_breaker import detector_circuit_breaker

        if detector_circuit_breaker.has_recorded_outcome(aid_str, atype_str) is True:
            logger.debug(
                "[AlertOutcomes] Terminal forward outcome already persisted for %s (%s) at %s; skipping duplicate replay.",
                aid_str,
                atype_str,
                event,
            )
        else:
            detector_circuit_breaker.record_outcome(
                alert_id=aid_str,
                symbol=str(getattr(alert, "symbol", "")),
                alert_type=atype_str,
                outcome=result,
                realized_r=realized_r,
                provenance=(
                    "ALERT_FORWARD_PATH_BLENDED"
                    if getattr(outcome, "outcome_mode", "TERMINAL") == "BLENDED_TRANCHE"
                    else "ALERT_FORWARD_PATH_TERMINAL"
                ),
            )
    except Exception as exc:
        # Outcome persistence must never fabricate success. The close itself is
        # already persisted; retain a trace if calibration persistence fails.
        logger.error(
            "[AlertOutcomes] Could not persist terminal forward outcome for %s at %s: %s",
            getattr(alert, "alert_id", "unknown"),
            event,
            exc,
            exc_info=True,
        )

    try:
        from engine.e_process_monitor import get_e_process_monitor

        get_e_process_monitor().record_observation(
            atype_str,
            float(realized_r),
            record_id=f"{aid_str}:{atype_str}" if aid_str else None,
        )
    except Exception as exc_ep:
        logger.debug("[AlertOutcomes] E-process monitor update skipped: %s", exc_ep)

    try:
        from engine.meta_labeler import stage_telemetry_store

        metrics_d = getattr(alert, "metrics", None)
        metrics_d = dict(metrics_d) if isinstance(metrics_d, dict) else {}
        fb_d = (getattr(alert, "details", None) or {}).get("feature_bus")
        tel_feats: dict[str, Any] = {}
        if isinstance(fb_d, dict):
            tel_feats.update(
                {
                    k: fb_d[k]
                    for k in (
                        "vwap_dist_atr",
                        "vwap_slope_atr",
                        "ema20_slope_atr",
                        "move_3b_atr",
                        "normalized_roc",
                        "roc_acceleration",
                        "bb_width_slope_pct",
                        "tod_rvol",
                    )
                    if k in fb_d
                }
            )
        if metrics_d.get("rvol") is not None:
            tel_feats.setdefault("tod_rvol", metrics_d.get("rvol"))
        tel_feats["realized_r"] = round(float(realized_r), 4)
        tel_feats["alert_type"] = str(getattr(alert, "alert_type", "") or "").upper()
        stage_telemetry_store.record_stage_event(
            alert_id=str(getattr(alert, "alert_id", "")),
            symbol=str(getattr(alert, "symbol", "")),
            stage=str(getattr(alert, "stage", event) or event),
            features=tel_feats,
            provenance_class="FORWARD_PATH_OBSERVATION",
            armed_at=getattr(alert, "original_call_time", None),
            triggered_at=getattr(alert, "triggered_at", None) or getattr(alert, "created_at", None),
            spot_at_event=float(outcome.exit_price),
            target_level=getattr(alert, "target_level", None),
            stop_loss=outcome.initial_stop_loss,
            reason_code=event,
        )
        conformal_iv = metrics_d.get("conformal_interval")
        if (
            isinstance(conformal_iv, (list, tuple))
            and len(conformal_iv) == 2
            and result in ("WIN", "LOSS")
        ):
            from engine.meta_labeler import update_aci_coverage

            p_lo_iv, p_hi_iv = float(conformal_iv[0]), float(conformal_iv[1])
            y_obs = 1.0 if result == "WIN" else 0.0
            # Strict empirical conformal band coverage without degenerate 0.50 escape clause
            covered = p_lo_iv <= y_obs <= p_hi_iv
            update_aci_coverage(
                covered,
                regime=str(
                    metrics_d.get("unified_regime_state")
                    or metrics_d.get("directional_regime")
                    or metrics_d.get("regime")
                    or "GLOBAL"
                ),
                sleeve=str(getattr(alert, "alert_type", "") or "").upper() or None,
            )
    except Exception as exc_tel:
        logger.debug("[AlertOutcomes] Stage telemetry attribution skipped: %s", exc_tel)
