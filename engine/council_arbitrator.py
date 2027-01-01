# engine/council_arbitrator.py
# Multi-Agent Council Pre-Screening Arbitrator
#
# Runs a 60-second interval arbitration panel that:
#   1. Collects fresh active alerts from the last 15 minutes (900s).
#   2. Evaluates F&O Desk hard vetoes (detector breaker HALTED, FutEq ban, toxic VPIN).
#   3. Scores surviving setups deterministically via a multi-factor matrix.
#   4. Selects Top 2-3 Setups of the Day (SOTD) and stamps council_rank.
#
# Scoring Matrix (deterministic, zero tokens):
#   - Base confidence (0-100): 40% weight
#   - R:R ratio (capped 6x): 25% weight
#   - Smart money score from metrics: 15% weight
#   - Spread-configured bonus: +5
#   - Expiry urgency bonus (weekly < 2 days): +3
#   - Benchmark alignment bonus: +4
#
# AGENTS.md invariant 15: Never invokes LLM on unfiltered scanner loops.

from __future__ import annotations

import contextlib
import logging
import threading
import time
from datetime import datetime

logger = logging.getLogger(__name__)
from config.constants import IST_ZONE as IST

_ARBITRATION_INTERVAL: float = 60.0
_SOTD_COUNT: int = 3
_FRESH_WINDOW: float = 900.0

_arb_lock = threading.Lock()
_last_arb_at: float = 0.0
_last_winners: list = []


def _score_alert(alert: object, nifty_posture: str = "NEUTRAL") -> float:
    try:
        conf = float(getattr(alert, "confidence", 60) or 60)
        ltp = float(getattr(alert, "ltp", 0) or 0)
        target = float(getattr(alert, "target_level", 0) or 0)
        sl = float(getattr(alert, "stop_loss", 0) or 0)
        metrics = getattr(alert, "metrics", {}) or {}
        direction = str(getattr(alert, "direction", "") or "")
        alert_type = str(getattr(alert, "alert_type", "") or "").upper()

        from engine.options_hedging import resolve_credit_spread_payoff

        _cs_arb = resolve_credit_spread_payoff(alert)
        if _cs_arb is not None:
            rr = min(_cs_arb["rr_ratio"], 6.0)
        elif ltp > 0 and target > 0 and sl > 0:
            risk = abs(ltp - sl)
            reward = abs(target - ltp)
            rr = min(reward / max(0.01, risk), 6.0)
        else:
            rr = 2.0

        sms = float(metrics.get("smart_money_score", 0) or 0)

        vix_bonus = 0.0
        action_plan = getattr(alert, "actionable_plan", {}) or {}
        preferred_vehicle = action_plan.get("preferred_vehicle", "") or ""
        if "SPREAD" in preferred_vehicle.upper():
            vix_bonus = 5.0

        expiry_bonus = 0.0
        expiry_date = getattr(alert, "expiry_date", None)
        if expiry_date:
            try:
                from dateutil.parser import parse as dateutil_parse

                exp_dt = dateutil_parse(str(expiry_date).replace(" IST", ""))
                days_to_exp = (exp_dt.date() - datetime.now(IST).date()).days
                if 0 < days_to_exp <= 2:
                    expiry_bonus = 3.0
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.council_arbitrator] Non-fatal exception suppressed: {e_suppressed}"
                )

        # ── Macro Direction & Anti-Whipsaw Alignment ─────────────────
        bench_bonus = 0.0
        if nifty_posture == "BULLISH":
            if direction == "BULLISH":
                bench_bonus = 6.0
            elif direction == "BEARISH":
                bench_bonus = -14.0  # Fighting macro trend
        elif nifty_posture == "BEARISH":
            if direction == "BEARISH":
                bench_bonus = 6.0
            elif direction == "BULLISH":
                bench_bonus = -14.0  # Fighting macro liquidation

        # ── Regime Filter: Suppress Stock Breakouts in Neutral/Choppy Markets ──
        regime_penalty = 0.0
        if "SQUEEZE" in alert_type and nifty_posture == "NEUTRAL":
            regime_penalty = -12.0  # Stock breakouts fail heavily in neutral/range chop

        # ── Asymmetric R:R & Limit Execution Reward ──────────────────
        rr_bonus = 0.0
        if rr >= 3.0:
            rr_bonus = 8.0  # Asymmetric trade setup
        elif rr < 1.8:
            rr_bonus = -8.0  # Inadequate risk-reward

        entry_bonus = 0.0
        if (
            action_plan.get("entry_type") == "LIMIT_ON_PULLBACK"
            or "optimal_entry_limit" in action_plan
            or "LIMIT" in str(action_plan.get("when_to_buy", "")).upper()
        ):
            entry_bonus = 5.0  # Non-FOMO limit pullback execution

        # ── Hard F&O Desk Vetoes (never crown HALTED / banned / toxic setups as SOTD) ──
        try:
            from engine.detector_circuit_breaker import detector_circuit_breaker

            cb_m = detector_circuit_breaker.get_metrics(alert_type)
            cb_st = str(getattr(cb_m, "status", "") or "").upper()
            if cb_st == "HALTED":
                return -1.0
            _raw_cb_m = getattr(cb_m, "confidence_multiplier", 1.0)
            cb_mult = float(_raw_cb_m) if _raw_cb_m is not None else 1.0
            if cb_mult <= 0.0:
                return -1.0
        except Exception:
            return -1.0  # Fail closed when breaker status cannot be verified

        from config.quant_policy import MWPL_BAN_ENTRY_PCT, VPIN_TOXIC_VETO

        vpin_val = metrics.get("vpin") or metrics.get("causal_vpin")
        if vpin_val is not None and float(vpin_val) >= VPIN_TOXIC_VETO:
            return -1.0
        mwpl_val = metrics.get("futeq_mwpl_pct") or metrics.get("mwpl_pct")
        if mwpl_val is not None and float(mwpl_val) >= MWPL_BAN_ENTRY_PCT:
            return -1.0
        if metrics.get("in_fno_ban") is True:
            return -1.0

        score = (
            conf * 0.35
            + rr * 10.0 * 0.25
            + sms * 0.15
            + vix_bonus
            + expiry_bonus
            + bench_bonus
            + regime_penalty
            + rr_bonus
            + entry_bonus
        ) * min(1.0, max(0.0, cb_mult))
        return round(max(0.0, min(100.0, score)), 2)
    except Exception:
        return 50.0


def _engine_lock_ctx(engine: object):
    """Acquire AutoAlertEngine.lock_guard() or _lock when available; nullcontext for test doubles."""
    guard = getattr(engine, "lock_guard", None)
    if callable(guard):
        return guard()
    raw_lock = getattr(engine, "_lock", None)
    if raw_lock is not None:
        return raw_lock
    return contextlib.nullcontext()


def run_council_arbitration(engine: object) -> list:
    global _last_arb_at, _last_winners

    now = time.time()
    with _arb_lock:
        if (now - _last_arb_at) < _ARBITRATION_INTERVAL:
            return _last_winners[:]

    try:
        with _engine_lock_ctx(engine):
            alerts = list(getattr(engine, "_alerts", []) or [])
    except Exception:
        return []

    fresh_cutoff = now - _FRESH_WINDOW
    candidates = []
    for a in alerts:
        if getattr(a, "is_invalidated", False) or getattr(a, "is_archived", False):
            continue
        if getattr(a, "stage", "") not in ("IGNITED", "EARLY_WARNING", "ACTIVE", "PRIMED"):
            continue
        raw_created = getattr(a, "created_at", "") or ""
        created_at_str = str(raw_created).replace(" IST", "").strip()
        try:
            from dateutil.parser import parse as dateutil_parse

            parsed_dt = dateutil_parse(created_at_str)
            if parsed_dt.tzinfo is not None:
                created_epoch = parsed_dt.timestamp()
            elif "IST" in str(raw_created):
                created_epoch = parsed_dt.replace(tzinfo=IST).timestamp()
            else:
                created_epoch = parsed_dt.timestamp()
        except Exception:
            created_epoch = now

        if created_epoch >= fresh_cutoff:
            candidates.append(a)

    if not candidates:
        with _arb_lock:
            _last_arb_at = now
            _last_winners = []
        return []

    nifty_posture = "NEUTRAL"
    try:
        from market.indices import get_market_snapshot

        snap = get_market_snapshot()
        nifty_posture = snap.posture
    except Exception as e_suppressed:
        logger.debug(f"[engine.council_arbitrator] Non-fatal exception suppressed: {e_suppressed}")

    scored = [(a, _score_alert(a, nifty_posture)) for a in candidates]
    # Exclude hard-vetoed alerts (score < 0) from SOTD winners
    scored = [(a, s) for a, s in scored if s >= 0.0]
    scored.sort(key=lambda x: x[1], reverse=True)
    winners = scored[:_SOTD_COUNT]

    winner_ids: list = []
    with _engine_lock_ctx(engine):
        for rank, (alert, score) in enumerate(winners, start=1):
            alert_id = getattr(alert, "alert_id", "")
            action_plan = getattr(alert, "actionable_plan", None)
            if not isinstance(action_plan, dict):
                try:
                    alert.actionable_plan = {}
                    action_plan = alert.actionable_plan
                except Exception:
                    action_plan = {}

            action_plan["council_rank"] = rank
            action_plan["council_score"] = score
            action_plan["council_approved"] = True
            action_plan["is_apex_sotd"] = True
            try:
                alert.is_apex_sotd = True
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.council_arbitrator] Non-fatal exception suppressed: {e_suppressed}"
                )
            action_plan["council_note"] = (
                "🏆 APEX SOTD #%d: Selected by Institutional Council arbitration (score %.1f). "
                "Benchmark: %s. Highest conviction setup in session." % (rank, score, nifty_posture)
            )
            winner_ids.append(alert_id)
            logger.info(
                "[CouncilArbitrator] SOTD #%d: %s %s %s (score=%.1f, conf=%s)",
                rank,
                getattr(alert, "symbol", "?"),
                getattr(alert, "direction", "?"),
                getattr(alert, "alert_type", "?"),
                score,
                getattr(alert, "confidence", "?"),
            )

        winner_set = set(winner_ids)
        for a in candidates:
            if getattr(a, "alert_id", "") not in winner_set:
                action_plan = getattr(a, "actionable_plan", None)
                if isinstance(action_plan, dict):
                    action_plan["council_approved"] = False

    try:
        engine._save()
    except Exception as e_suppressed:
        logger.debug(f"[engine.council_arbitrator] Non-fatal exception suppressed: {e_suppressed}")

    with _arb_lock:
        _last_arb_at = now
        _last_winners = winner_ids[:]

    logger.info(
        "[CouncilArbitrator] Arbitration complete: %d candidates -> %d SOTD winners. Benchmark: %s",
        len(candidates),
        len(winner_ids),
        nifty_posture,
    )
    return winner_ids


def should_run_arbitration() -> bool:
    with _arb_lock:
        return (time.time() - _last_arb_at) >= _ARBITRATION_INTERVAL


def get_last_winners() -> list:
    with _arb_lock:
        return _last_winners[:]
