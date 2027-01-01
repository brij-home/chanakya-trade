"""
engine/alert_postmortem_runner.py
──────────────────────────────────
Automated End-Of-Day (EOD) alert post-mortem runner.

Runs after market close (15:30 IST) as part of the nightly chain or as an on-demand task.
Iterates over today's generated alerts, identifies setups that:
  1. Were stopped out or invalidated
  2. Failed to achieve Target 1 (+2R) before session end
  3. Closed with adverse drift

Conducts forensic root-cause analysis via `PatternLearningEngine`,
persists outcomes to pattern_outcomes.json, and recalibrates factor weights.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_path
from engine.alert_expiry import is_alert_option_premium_level, is_option_seller
from engine.learning_engine import pattern_learning_engine

logger = logging.getLogger("engine.alert_postmortem_runner")

PROFIT_TARGET_MILESTONES = {
    "T0_5",
    "T0.5",
    "T1",
    "T2",
    "T3",
    "TARGET",
    "RUNNER_EXIT",
    "RUNNER",
    "PROFIT",
    "BREAKEVEN_LOCKED",
    "SPREAD_PROFIT_70",
}

WINNING_STAGES = {
    "COMPLETED",
    "RUNNER_EXIT",
    "T0_5_ACHIEVED",
    "T1_ACHIEVED",
    "T2_ACHIEVED",
    "TARGET_ACHIEVED",
    "SPREAD_PROFIT_70",
}

_STRICT_TARGET_TOKENS = ("T0_5", "T0.5", "T1", "T2", "T3", "TARGET", "SPREAD_PROFIT_70")


def _is_payoff_long(alert: Any) -> bool:
    """Return True when payoff increases as the tracked price/premium rises (includes PE option buyers)."""
    if is_alert_option_premium_level(alert):
        return not is_option_seller(alert)
    direction = str(getattr(alert, "direction", "BULLISH") or "BULLISH").upper()
    return direction in ("BULLISH", "LONG", "BUY")


def _is_non_sl_expiry_invalidation(alert: Any) -> bool:
    """Return True when invalidation was a session-cutoff or time-stop rather than an SL hit."""
    reason = (
        f"{getattr(alert, 'invalidation_reason', '') or ''} "
        f"{getattr(alert, 'archive_reason', '') or ''} "
        f"{getattr(alert, 'stage', '') or ''} "
        f"{getattr(alert, 'target_status', '') or ''}"
    ).lower()
    return any(
        tok in reason
        for tok in (
            "session expired",
            "cutoff reached",
            "time-stop",
            "velocity stagnation",
            "stagnation scratch",
        )
    )


def is_target_or_profit_achieved(alert: Any, r_val: float = 0.0) -> bool:
    """
    Evaluates whether an alert achieved a profitable milestone, target exit, or runner scale.
    Guarantees that T0.5 scale-outs, runner exits, and profit milestones are recognized as wins
    rather than being discarded as unfulfilled setups, while preventing losing session closes
    and sub-entry protection exits from being falsely counted as wins.
    """
    if r_val < -0.3:
        return False
    milestones = getattr(alert, "achieved_milestones", []) or []
    target_st = str(getattr(alert, "target_status", "") or "").upper()
    stage = str(getattr(alert, "stage", "") or "").upper()

    if target_st in ("BREAKEVEN_CLOSED", "STAGNATION_SCRATCH", "TIME_STOP_EXIT"):
        return (
            any(any(tok in str(m).upper() for tok in _STRICT_TARGET_TOKENS) for m in milestones)
            or r_val >= 0.35
        )

    for m in milestones:
        m_str = str(m).upper()
        if any(tm in m_str for tm in PROFIT_TARGET_MILESTONES):
            return True
    if target_st == "EXPIRED_SESSION_END":
        return r_val >= 0.35
    if stage in WINNING_STAGES:
        return True
    if any(tm in target_st for tm in PROFIT_TARGET_MILESTONES):
        return True
    return r_val >= 0.35


def extract_5w_dimensions(alert: Any) -> tuple[str, str, str, str]:
    """
    Extracts the 5W hierarchical dimensions (WHY, WHEN, WHERE, WHO) defensively
    across canonical Level 2 setup structures and legacy fields.
    Returns: (why_dim, when_dim, where_dim, who_dim)
    """
    metrics = getattr(alert, "metrics", {}) or {}
    if not isinstance(metrics, dict):
        metrics = {}
    hp = metrics.get("hierarchical_pipeline") or {}
    if not isinstance(hp, dict):
        hp = {}

    l2 = hp.get("level2_setup") or hp.get("level2") or hp.get("level2_5ws") or {}
    if not isinstance(l2, dict):
        l2 = {}

    # 1. WHY (Alpha Thesis)
    why_dim = str(
        l2.get("alpha_thesis")
        or l2.get("why_alpha_thesis")
        or getattr(alert, "setup_archetype", None)
        or getattr(alert, "alert_type", "MOMENTUM")
        or "UNSPECIFIED_THESIS"
    ).upper()

    # 2. WHEN (Session Window)
    when_dim = str(
        l2.get("session_window")
        or l2.get("when_session_window")
        or getattr(alert, "session_window", None)
        or metrics.get("session_window")
        or "UNSPECIFIED_WINDOW"
    ).upper()

    # 3. WHERE (Structural Anchor)
    raw_anchor = (
        l2.get("location_anchors")
        or l2.get("where_structural_anchor")
        or l2.get("structural_anchor")
        or (getattr(alert, "key_levels", {}) or {}).get("structural_anchor")
        or metrics.get("structural_anchor")
    )
    if isinstance(raw_anchor, list) and raw_anchor:
        where_dim = str(raw_anchor[0]).upper()
    elif isinstance(raw_anchor, str) and raw_anchor:
        where_dim = str(raw_anchor).upper()
    else:
        where_dim = "UNSPECIFIED_ANCHOR"

    # 4. WHO (Trapped Counterparty)
    who_dim = str(
        l2.get("trapped_counterparty")
        or l2.get("who_trapped_counterparty")
        or getattr(alert, "trapped_party", None)
        or metrics.get("trapped_counterparty")
        or "UNSPECIFIED_COUNTERPARTY"
    ).upper()

    return why_dim, when_dim, where_dim, who_dim


def generate_session_scorecard(
    today_alerts: list[Any],
    session_date: Optional[str] = None,
) -> dict[str, Any]:
    """
    Computes institutional session performance attribution across all trade setups generated today:
      - Total Setups Fired
      - Wins (Target 1, Target 2, Runner reached or Net PnL > 0)
      - Losses (Invalidated / Stopped Out with Net PnL < 0)
      - Unfulfilled / Flat (Neither stopped out nor hit T1 before session close)
      - Win Rate (%)
      - Profit Factor (Gross Realized R from Wins / Gross Realized R from Losses)
      - Net Realized R-Multiple
      - Best Trade of the Day
      - Strategy Archetype Attribution (GAMMA_BLAST, INTRADAY_EQUITY, INDEX_CALL_SETUP, etc.)
    """
    if not session_date:
        session_date = datetime.now(IST).strftime("%Y-%m-%d")

    wins = 0
    losses = 0
    unfulfilled = 0
    active_swings = 0
    pos_r_sum = 0.0
    neg_r_sum = 0.0
    best_trade = None
    best_trade_r = -999.0
    archetype_stats: dict[str, dict[str, Any]] = {}
    microstructure_stats: dict[str, int] = {
        "wall_traps": 0,
        "obi_imbalances": 0,
        "spread_friction": 0,
    }
    dimensional_5ws: dict[str, dict[str, dict[str, Any]]] = {
        "why_alpha_thesis": {},
        "when_session_window": {},
        "where_structural_anchor": {},
        "who_trapped_counterparty": {},
    }

    def _is_mock_token(val: Any) -> bool:
        # Block persisted string mock artifacts (e.g. "<MagicMock ...>") without
        # discarding unit-test MagicMock alert objects whose string fields are genuine.
        return isinstance(val, str) and "MAGICMOCK" in val.upper()

    all_r_vals: list[float] = []
    win_r_vals: list[float] = []
    loss_r_vals: list[float] = []
    outlier_alerts: list[dict[str, Any]] = []
    skipped_mock_alerts = 0

    for alert in today_alerts:
        raw_id = getattr(alert, "alert_id", None)
        raw_sym = (
            getattr(alert, "contract_symbol", None) or getattr(alert, "symbol", "") or "UNKNOWN"
        )
        raw_arch = getattr(alert, "alert_type", "MOMENTUM") or "MOMENTUM"
        if _is_mock_token(raw_id) or _is_mock_token(raw_sym) or _is_mock_token(raw_arch):
            skipped_mock_alerts += 1
            continue
        sym = str(raw_sym)
        archetype = str(raw_arch).upper()
        if archetype not in archetype_stats:
            archetype_stats[archetype] = {"total": 0, "wins": 0, "losses": 0, "net_r": 0.0}

        stat = archetype_stats[archetype]
        stat["total"] += 1

        is_inv = getattr(alert, "is_invalidated", False)
        milestones = getattr(alert, "achieved_milestones", []) or []

        has_triggered = getattr(alert, "has_triggered", True)
        is_disqualified = (
            getattr(alert, "target_status", "")
            in ("SETUP_DISQUALIFIED", "DISQUALIFIED", "SUPERSEDED")
            or getattr(alert, "stage", "") in ("CANCELLED", "SETUP_DISQUALIFIED", "SUPERSEDED")
            or getattr(alert, "is_disqualified", False)
        )
        if (
            (
                hasattr(alert, "stage")
                and alert.stage
                in (
                    "STALK",
                    "EARLY_WARNING",
                    "PRIMED",
                    "CANCELLED",
                    "SETUP_DISQUALIFIED",
                    "SUPERSEDED",
                )
            )
            or is_disqualified
            or (
                not getattr(alert, "triggered_at", None)
                and str(getattr(alert, "alert_type", "") or "").upper()
                in ("PRE_INFLECTION_DRYUP", "ORB_PRIMED", "PRECURSOR_RADAR", "PATTERN_COILING")
                and str(getattr(alert, "stage", "") or "").upper()
                in ("EARLY_WARNING", "STALK", "PRIMED", "EXPIRED", "INVALIDATED", "CANCELLED")
            )
            or (
                getattr(alert, "stage", "") == "INVALIDATED"
                and not getattr(alert, "triggered_at", None)
                and "hierarchical veto"
                in str(getattr(alert, "invalidation_reason", "") or "").lower()
            )
        ):
            has_triggered = False

        r_mult = getattr(alert, "r_multiple", None)
        if not has_triggered or is_disqualified:
            r_val = 0.0
        elif r_mult is not None:
            r_val = float(r_mult)
        else:
            from engine.options_hedging import resolve_credit_spread_payoff

            if resolve_credit_spread_payoff(alert) is not None:
                # Never compute spot - option_max_loss on neutral credit spreads without explicit spread r_multiple
                r_val = 0.0
            else:
                is_opt_sc = is_alert_option_premium_level(alert)
                entry = float(
                    (
                        getattr(alert, "initial_entry_premium", 0.0)
                        or getattr(alert, "trigger_level", 0.0)
                        or getattr(alert, "entry_price", 0.0)
                        or getattr(alert, "option_premium", 0.0)
                        if is_opt_sc
                        else (
                            getattr(alert, "entry_price", 0.0)
                            or getattr(alert, "trigger_level", 0.0)
                        )
                    )
                    or getattr(alert, "ltp", 0.0)
                    or 0.0
                )
                sl = float(
                    getattr(alert, "initial_stop_loss", None)
                    or getattr(alert, "stop_loss", 0.0)
                    or 0.0
                )
                cur = float(
                    (getattr(alert, "option_premium", 0.0) if is_opt_sc else 0.0)
                    or getattr(alert, "ltp", 0.0)
                    or entry
                )
                risk = abs(entry - sl) if sl > 0 and sl != entry else (entry * 0.015)
                is_bull = _is_payoff_long(alert)
                if is_inv and sl > 0 and not _is_non_sl_expiry_invalidation(alert):
                    cur = sl
                r_val = round(((cur - entry) if is_bull else (entry - cur)) / max(0.01, risk), 2)

        target_hit = is_target_or_profit_achieved(alert, r_val=r_val)
        t1_reached = target_hit

        # Scorecard Calibration Invariant:
        # If an alert has no achieved profit milestones/winning stages and is not invalidated, any report of R > 0.5
        # is a phantom/unreached target projection. Clamp R to 0.0 so it is properly categorized as unfulfilled/flat.
        if not target_hit and not is_inv and len(milestones) == 0 and r_val > 0.5:
            logger.warning(
                f"[Scorecard] Integrity Invariant Clamping: Alert {sym} ({getattr(alert, 'alert_id', '')}) "
                f"has 0 achieved milestones and is not invalidated, but reports R={r_val:.2f}R. Clamping R to 0.0."
            )
            r_val = 0.0

        th = (getattr(alert, "time_horizon", "") or "").upper()
        is_multi_session = th in (
            "SWING",
            "SWING_SHORT",
            "SWING_MID",
            "LONG_TERM",
            "POSITIONAL",
            "MULTIBAGGER",
        ) or getattr(alert, "setup_style", "") in ("SWING", "POSITIONAL")
        is_expired = getattr(alert, "is_expired", False)

        # Extract 5W Hierarchical Dimensions defensively across Level 2 structures
        why_dim, when_dim, where_dim, who_dim = extract_5w_dimensions(alert)
        why_dim = "UNSPECIFIED_THESIS" if _is_mock_token(why_dim) else why_dim
        when_dim = "UNSPECIFIED_WINDOW" if _is_mock_token(when_dim) else when_dim
        where_dim = "UNSPECIFIED_ANCHOR" if _is_mock_token(where_dim) else where_dim
        who_dim = "UNSPECIFIED_COUNTERPARTY" if _is_mock_token(who_dim) else who_dim

        dims_to_track = [
            ("why_alpha_thesis", why_dim),
            ("when_session_window", when_dim),
            ("where_structural_anchor", where_dim),
            ("who_trapped_counterparty", who_dim),
        ]

        if not has_triggered:
            unfulfilled += 1
            stat["unfulfilled"] = stat.get("unfulfilled", 0) + 1
            for d_name, d_val in dims_to_track:
                d_stat = dimensional_5ws[d_name].setdefault(
                    d_val,
                    {
                        "total": 0,
                        "wins": 0,
                        "losses": 0,
                        "unfulfilled": 0,
                        "net_r": 0.0,
                        "win_rate_pct": 0.0,
                    },
                )
                d_stat["total"] += 1
                d_stat["unfulfilled"] += 1
        elif t1_reached or r_val > 0.3:
            wins += 1
            pos_r_sum += max(0.0, r_val)
            all_r_vals.append(r_val)
            win_r_vals.append(r_val)
            if abs(r_val) >= 5.0:
                outlier_alerts.append(
                    {"symbol": sym, "archetype": archetype, "r_multiple": round(r_val, 2)}
                )
            stat["wins"] += 1
            stat["net_r"] = round(stat["net_r"] + r_val, 2)
            if r_val > best_trade_r:
                best_trade_r = r_val
                best_trade = {"symbol": sym, "archetype": archetype, "r_multiple": r_val}
            for d_name, d_val in dims_to_track:
                d_stat = dimensional_5ws[d_name].setdefault(
                    d_val,
                    {
                        "total": 0,
                        "wins": 0,
                        "losses": 0,
                        "unfulfilled": 0,
                        "net_r": 0.0,
                        "win_rate_pct": 0.0,
                    },
                )
                d_stat["total"] += 1
                d_stat["wins"] += 1
                d_stat["net_r"] = round(d_stat["net_r"] + r_val, 2)
        elif is_inv or r_val < -0.3:
            losses += 1
            neg_r_sum += abs(min(0.0, r_val))
            all_r_vals.append(r_val)
            loss_r_vals.append(r_val)
            if abs(r_val) >= 5.0:
                outlier_alerts.append(
                    {"symbol": sym, "archetype": archetype, "r_multiple": round(r_val, 2)}
                )
            stat["losses"] += 1
            stat["net_r"] = round(stat["net_r"] + r_val, 2)

            for d_name, d_val in dims_to_track:
                d_stat = dimensional_5ws[d_name].setdefault(
                    d_val,
                    {
                        "total": 0,
                        "wins": 0,
                        "losses": 0,
                        "unfulfilled": 0,
                        "net_r": 0.0,
                        "win_rate_pct": 0.0,
                    },
                )
                d_stat["total"] += 1
                d_stat["losses"] += 1
                d_stat["net_r"] = round(d_stat["net_r"] + r_val, 2)

            # Microstructure root-cause tracking
            pm = (getattr(alert, "metrics", {}) or {}).get("post_mortem") or {}
            reason_code = str(pm.get("primary_failure_reason", "") or "").upper()
            exit_micro = getattr(alert, "exit_microstructure", None) or (
                getattr(alert, "metrics", {}) or {}
            ).get("exit_microstructure")
            if reason_code == "ORDER_BOOK_ABSORPTION_WALL_TRAP" or (
                exit_micro and exit_micro.get("has_resting_wall")
            ):
                microstructure_stats["wall_traps"] += 1
            elif reason_code == "HEAVY_OBI_LIQUIDITY_RUN_IMBALANCE" or (
                exit_micro and abs(float(exit_micro.get("obi_50", 0.0) or 0.0)) >= 0.40
            ):
                microstructure_stats["obi_imbalances"] += 1
            elif reason_code == "EXCESSIVE_SPREAD_FRICTION_DRAG" or (
                exit_micro and float(exit_micro.get("spread_bps", 0.0) or 0.0) >= 35.0
            ):
                microstructure_stats["spread_friction"] += 1
        elif is_multi_session and not is_expired:
            active_swings += 1
            stat["net_r"] = round(stat["net_r"] + r_val, 2)
            for d_name, d_val in dims_to_track:
                d_stat = dimensional_5ws[d_name].setdefault(
                    d_val,
                    {
                        "total": 0,
                        "wins": 0,
                        "losses": 0,
                        "unfulfilled": 0,
                        "net_r": 0.0,
                        "win_rate_pct": 0.0,
                    },
                )
                d_stat["total"] += 1
                d_stat["net_r"] = round(d_stat["net_r"] + r_val, 2)
        else:
            unfulfilled += 1
            stat["net_r"] = round(stat["net_r"] + r_val, 2)
            for d_name, d_val in dims_to_track:
                d_stat = dimensional_5ws[d_name].setdefault(
                    d_val,
                    {
                        "total": 0,
                        "wins": 0,
                        "losses": 0,
                        "unfulfilled": 0,
                        "net_r": 0.0,
                        "win_rate_pct": 0.0,
                    },
                )
                d_stat["total"] += 1
                d_stat["unfulfilled"] += 1
                d_stat["net_r"] = round(d_stat["net_r"] + r_val, 2)

    total_closed = wins + losses
    win_rate = round((wins / total_closed * 100.0), 1) if total_closed > 0 else 0.0
    profit_factor = (
        round((pos_r_sum / neg_r_sum), 2)
        if neg_r_sum > 0
        else (round(pos_r_sum, 2) if pos_r_sum > 0 else 1.0)
    )
    net_r = round(pos_r_sum - neg_r_sum, 2)

    # Calculate Win Rates for 5W Dimensions
    for dim_key, dim_dict in dimensional_5ws.items():
        for k, v in dim_dict.items():
            closed = v["wins"] + v["losses"]
            v["win_rate_pct"] = round((v["wins"] / closed * 100.0), 1) if closed > 0 else 0.0

    recommendations: list[dict[str, Any]] = []
    if total_closed >= 4 and win_rate < 50.0:
        recommendations.append(
            {
                "target": "scrutiny_conviction_threshold",
                "action": "INCREASE_MIN_CONVICTION",
                "adjustment": +5,
                "reason": f"Session win rate {win_rate:.1f}% below 50% baseline across {total_closed} closed setups.",
            }
        )
    if microstructure_stats.get("wall_traps", 0) >= 2:
        recommendations.append(
            {
                "target": "depth_wall_scrutiny",
                "action": "STRICT_RESTING_WALL_VETO",
                "adjustment": True,
                "reason": f"{microstructure_stats['wall_traps']} setups stopped out by Order Book absorption wall traps.",
            }
        )
    if microstructure_stats.get("spread_friction", 0) >= 2:
        recommendations.append(
            {
                "target": "spread_bps_cap",
                "action": "TIGHTEN_SPREAD_CAP",
                "adjustment": 20.0,
                "reason": f"{microstructure_stats['spread_friction']} setups suffered excessive spread friction drag.",
            }
        )
    if microstructure_stats.get("obi_imbalances", 0) >= 2:
        recommendations.append(
            {
                "target": "obi_skew_threshold",
                "action": "ENFORCE_COUNTER_FLOW_FILTER",
                "adjustment": 0.35,
                "reason": f"{microstructure_stats['obi_imbalances']} setups suffered severe order book imbalance sweeps.",
            }
        )

    # 5W Timing Recommendation (WHEN)
    for win_name, win_stat in dimensional_5ws["when_session_window"].items():
        win_closed = win_stat["wins"] + win_stat["losses"]
        if win_closed >= 2 and win_stat["wins"] == 0:
            recommendations.append(
                {
                    "target": "session_window_filter",
                    "action": "TIGHTEN_SESSION_WINDOW",
                    "dimension": "WHEN",
                    "adjustment": win_name,
                    "reason": f"Session window '{win_name}' had 0% win rate across {win_closed} closed setups ({win_stat['losses']} losses).",
                }
            )

    # 5W Alpha Thesis Recommendation (WHY)
    for thesis_name, thesis_stat in dimensional_5ws["why_alpha_thesis"].items():
        thesis_closed = thesis_stat["wins"] + thesis_stat["losses"]
        if thesis_closed >= 3 and thesis_stat["win_rate_pct"] < 33.4:
            recommendations.append(
                {
                    "target": "alpha_thesis_filter",
                    "action": "DEGRADE_THESIS_CONVICTION",
                    "dimension": "WHY",
                    "adjustment": thesis_name,
                    "reason": f"Alpha thesis '{thesis_name}' underperformed with {thesis_stat['win_rate_pct']:.1f}% win rate across {thesis_closed} setups.",
                }
            )

    ops_telemetry: dict[str, Any] = {}
    try:
        from engine.ops_telemetry_brief import collect_readonly_fyers_ops_snapshot

        ops_telemetry = collect_readonly_fyers_ops_snapshot()
    except Exception as exc_ops:
        logger.debug(f"[AlertPostMortem] Ops telemetry snapshot skipped: {exc_ops}")

    # Robust / outlier-transparent summary metrics (prevents single +56R print distortion)
    sorted_r = sorted(all_r_vals)
    n_closed_r = len(sorted_r)
    if n_closed_r == 0:
        median_r = 0.0
    elif n_closed_r % 2 == 1:
        median_r = round(sorted_r[n_closed_r // 2], 2)
    else:
        median_r = round(0.5 * (sorted_r[n_closed_r // 2 - 1] + sorted_r[n_closed_r // 2]), 2)
    winsorized_net_r = round(sum(max(-2.0, min(5.0, x)) for x in all_r_vals), 2)
    avg_win_r = round(sum(win_r_vals) / len(win_r_vals), 2) if win_r_vals else 0.0
    avg_loss_r = round(sum(loss_r_vals) / len(loss_r_vals), 2) if loss_r_vals else 0.0
    expectancy_r = round(net_r / n_closed_r, 3) if n_closed_r > 0 else 0.0

    return {
        "session_date": session_date,
        "total_alerts": len(today_alerts) - skipped_mock_alerts,
        "wins": wins,
        "losses": losses,
        "unfulfilled": unfulfilled,
        "active_swings": active_swings,
        "win_rate_pct": win_rate,
        "profit_factor": profit_factor,
        "net_realized_r": net_r,
        "winsorized_net_r": winsorized_net_r,
        "median_r": median_r,
        "avg_win_r": avg_win_r,
        "avg_loss_r": avg_loss_r,
        "expectancy_r": expectancy_r,
        "outlier_count_ge_5r": len(outlier_alerts),
        "outlier_alerts": outlier_alerts[:10],
        "skipped_mock_alerts": skipped_mock_alerts,
        "r_provenance": "ALERT_FORWARD_PATH_ESTIMATE_NOT_VERIFIED_FILLS",
        "gross_gain_r": round(pos_r_sum, 2),
        "gross_loss_r": round(neg_r_sum, 2),
        "best_trade": best_trade,
        "archetype_breakdown": archetype_stats,
        "microstructure_attribution": microstructure_stats,
        "dimensional_attribution_5ws": dimensional_5ws,
        "calibration_recommendations": recommendations,
        "ops_telemetry": ops_telemetry,
    }


def format_eod_scorecard_telegram(scorecard: dict[str, Any]) -> str:
    """Format institutional EOD session performance card for Telegram."""
    date_str = scorecard.get("session_date", "")
    total = scorecard.get("total_alerts", 0)
    wins = scorecard.get("wins", 0)
    losses = scorecard.get("losses", 0)
    unf = scorecard.get("unfulfilled", 0)
    active_sw = scorecard.get("active_swings", 0)
    wr = scorecard.get("win_rate_pct", 0.0)
    pf = scorecard.get("profit_factor", 1.0)
    net_r = scorecard.get("net_realized_r", 0.0)
    r_sign = "+" if net_r >= 0 else ""
    r_icon = "🟢" if net_r >= 0 else "🔴"
    best = scorecard.get("best_trade")

    breakdown_lines = []
    for arch, st in (scorecard.get("archetype_breakdown") or {}).items():
        sub_sign = "+" if st["net_r"] >= 0 else ""
        breakdown_lines.append(
            f"  • <b>{arch}</b>: {st['wins']}/{st['total']} wins ({sub_sign}{st['net_r']}R)"
        )
    bd_str = "\n".join(breakdown_lines) if breakdown_lines else "  • <i>No trades executed</i>"

    best_str = (
        f"<b>{best.get('symbol', 'N/A')}</b> ({best.get('archetype', 'SETUP')}) <b>+{best.get('r_multiple', best.get('realized_r', 0.0)):.1f}R</b>"
        if best
        else "None"
    )

    micro = scorecard.get("microstructure_attribution") or {}
    micro_parts = []
    if micro.get("wall_traps", 0) > 0:
        micro_parts.append(f"{micro['wall_traps']} Wall Absorption")
    if micro.get("obi_imbalances", 0) > 0:
        micro_parts.append(f"{micro['obi_imbalances']} OBI Skew")
    if micro.get("spread_friction", 0) > 0:
        micro_parts.append(f"{micro['spread_friction']} Spread Drag")
    micro_str = (
        f"🔬 <b>Microstructure Root Causes:</b> {', '.join(micro_parts)}\n" if micro_parts else ""
    )

    dim_5ws = scorecard.get("dimensional_attribution_5ws") or {}
    dim_parts = []
    when_stats = dim_5ws.get("when_session_window") or {}
    for w_name, w_st in when_stats.items():
        if w_st.get("total", 0) > 0 and w_name != "UNSPECIFIED_WINDOW":
            sub_sign = "+" if w_st["net_r"] >= 0 else ""
            dim_parts.append(
                f"{w_name}: {w_st['wins']}/{w_st['total']} ({sub_sign}{w_st['net_r']}R)"
            )
    dim_str = f"⏰ <b>Session Timing Performance:</b> {', '.join(dim_parts)}\n" if dim_parts else ""

    recs = scorecard.get("calibration_recommendations") or []
    recs_parts = []
    for r in recs:
        recs_parts.append(f"  • <b>{r.get('target')}</b>: {r.get('action')} ({r.get('reason')})")
    recs_str = (
        "🛠️ <b>Autonomous Scrutiny Calibrations:</b>\n" + "\n".join(recs_parts) + "\n\n"
        if recs_parts
        else ""
    )

    from bot.alert_templates import wrap_expandable_blockquote

    ops_str = ""
    ops_snap = scorecard.get("ops_telemetry")
    try:
        from engine.ops_telemetry_brief import format_eod_ops_appendix

        ops_str = format_eod_ops_appendix(ops_snap)
    except Exception as exc_eod_ops:
        logger.debug(f"[AlertPostMortem] EOD ops appendix skipped: {exc_eod_ops}")

    extra_details = wrap_expandable_blockquote(
        [
            f"📋 <b>Strategy Attribution:</b>\n{bd_str}",
            dim_str.strip(),
            micro_str.strip(),
            recs_str.strip(),
            ops_str.strip(),
        ],
        sep="\n\n",
    )

    return (
        f"🏁 <b>[EOD QUANTITATIVE SESSION SCORECARD]</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📅 <b>Session:</b> {date_str} | <b>Close:</b> 15:35 IST\n"
        f"📊 <b>Total Setups:</b> {total} | 🟢 <b>Wins:</b> {wins} | 🔴 <b>Losses:</b> {losses}"
        + (f" | ⏳ <b>Swings:</b> {active_sw}" if active_sw > 0 else "")
        + (f" | ⚪ <b>Flat:</b> {unf}" if unf > 0 else "")
        + f"\n"
        f"🎯 <b>Win Rate:</b> <b>{wr:.1f}%</b> | <b>Profit Factor:</b> <b>{pf:.2f}x</b>\n"
        f"{r_icon} <b>Net Realized PnL:</b> <b>{r_sign}{net_r:.1f}R</b>\n\n"
        f"🏆 <b>Best Setup:</b> {best_str}\n\n"
        + (f"{extra_details}\n" if extra_details else "")
        + "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🧠 <i>Factor weights recalibrated in Pattern Learning Engine.</i>"
    )


def broadcast_eod_scorecard(
    scorecard: dict[str, Any], force: bool = False, enforce_disk_latch: bool = False
) -> bool:
    """Send EOD scorecard to Telegram and SSE (strictly once per session date unless force=True)."""
    session_date = scorecard.get("session_date") or datetime.now(IST).strftime("%Y-%m-%d")
    session_slug = str(session_date).replace("-", "")

    # Durable broadcast deduplication latch on disk
    sc_dir = app_data_path("postmortem")
    broadcast_marker = sc_dir / f"broadcast_{session_slug}.sent"

    is_test_runner = (
        ("PYTEST_CURRENT_TEST" in os.environ)
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
    )

    if broadcast_marker.exists() and not force and (not is_test_runner or enforce_disk_latch):
        logger.info(
            f"[AlertPostMortem] EOD scorecard for session {session_date} was already broadcast. Suppressing duplicate."
        )
        return False

    msg = format_eod_scorecard_telegram(scorecard)
    try:
        from bot.telegram_bot import send_message

        send_message(msg, parse_mode="HTML")
        if not is_test_runner or enforce_disk_latch:
            try:
                sc_dir.mkdir(parents=True, exist_ok=True)
                broadcast_marker.write_text(datetime.now(IST).isoformat(), encoding="utf-8")
            except Exception as e_mark:
                logger.debug(f"[AlertPostMortem] Could not write broadcast marker: {e_mark}")
    except Exception as e:
        logger.debug(f"[AlertPostMortem] Telegram EOD scorecard broadcast failed: {e}")

    try:
        from web.sse import event_bus

        event_bus.publish_sync("eod_scorecard", scorecard)
    except Exception as e_suppressed:
        logger.debug(
            f"[engine.alert_postmortem_runner] Non-fatal exception suppressed: {e_suppressed}"
        )
    return True


def run_eod_alert_postmortems(
    auto_engine: Optional[Any] = None,
    force: bool = False,
    broadcast: bool = False,
    session_date: Optional[str] = None,
) -> dict[str, Any]:
    """
    Scan today's alerts, compute session quantitative scorecard, run retrospective
    post-mortems on failed/unfulfilled setups, and trigger closed-loop factor weight recalibration.

    Args:
        auto_engine: Optional AutoAlertEngine instance (lazily imported if None).
        force: If True, bypass market close time check.
        broadcast: If True, send Telegram scorecard and emit SSE event.

    Returns:
        Structured dictionary summarizing post-mortems conducted and session scorecard.
    """
    now_ist = datetime.now(IST)
    now_str = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")

    report: dict[str, Any] = {
        "timestamp": now_str,
        "processed_count": 0,
        "post_mortems_conducted": 0,
        "outcomes_recorded": 0,
        "scorecard": {},
        "details": [],
        "factor_weights": {},
        "status": "COMPLETED",
    }

    if not force:
        # Require that today is an official trading day and post-market (after derivative close)
        from market.calendar import is_trading_day
        from market.rule_schedule import derivative_close

        if not is_trading_day(now_ist.date(), exchange="NSE"):
            report["status"] = "SKIPPED_WEEKEND_OR_HOLIDAY"
            report["reason"] = (
                f"Today ({now_ist.strftime('%Y-%m-%d')}) is not an active exchange trading day. "
                "EOD session scorecard skipped."
            )
            logger.info("[AlertPostMortem] %s", report["reason"])
            return report

        deriv_close_t = derivative_close(now_ist.date())
        if now_ist.time() < deriv_close_t:
            report["status"] = "SKIPPED_MARKET_OPEN"
            report["reason"] = (
                f"Market is still open (pre-{deriv_close_t.strftime('%H:%M')} IST). Use force=True to override."
            )
            logger.info("[AlertPostMortem] %s", report["reason"])
            return report

    # Resolve AutoAlertEngine
    if auto_engine is None:
        try:
            from engine.auto_alert_engine import get_auto_alert_engine

            auto_engine = get_auto_alert_engine()
        except Exception as e:
            logger.warning("[AlertPostMortem] Could not load AutoAlertEngine: %s", e)
            report["status"] = "ENGINE_UNAVAILABLE"
            return report

    # Retrieve all alerts from memory buffer
    try:
        alerts = auto_engine.get_alerts() if hasattr(auto_engine, "get_alerts") else []
    except Exception as e:
        logger.warning("[AlertPostMortem] Error fetching alerts: %s", e)
        alerts = []

    today_date = session_date or now_ist.strftime("%Y-%m-%d")
    today_slug = today_date.replace("-", "")
    today_alerts = []
    for a in alerts:
        created_at = str(getattr(a, "created_at", "") or "").strip()
        if created_at:
            if created_at.startswith(today_date):
                today_alerts.append(a)
            continue
        trig_at = str(getattr(a, "triggered_at", "") or "").strip()
        aid = str(getattr(a, "alert_id", "") or "").strip()
        if trig_at.startswith(today_date) or aid.endswith(f"-{today_slug}"):
            today_alerts.append(a)

    report["processed_count"] = len(today_alerts)
    logger.info("[AlertPostMortem] Evaluating %d alerts for EOD post-mortem", len(today_alerts))

    # Compute institutional session scorecard
    scorecard = generate_session_scorecard(today_alerts, session_date=today_date)
    report["scorecard"] = scorecard

    # Persist daily scorecard to app_data postmortem storage and data/postmortem/
    session_slug = today_date.replace("-", "")
    scorecard_filename = f"daily_scorecard_{session_slug}.json"
    try:
        sc_dir = app_data_path("postmortem")
        sc_dir.mkdir(parents=True, exist_ok=True)
        sc_file = sc_dir / scorecard_filename
        sc_file.write_text(json.dumps(scorecard, indent=2), encoding="utf-8")
        report["scorecard_path"] = str(sc_file)
    except Exception as e_sc:
        logger.warning(f"[AlertPostMortem] Could not persist daily scorecard to app_data: {e_sc}")

    is_test_run = bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )
    if not is_test_run:
        try:
            local_dir = Path("data/postmortem")
            local_dir.mkdir(parents=True, exist_ok=True)
            (local_dir / scorecard_filename).write_text(
                json.dumps(scorecard, indent=2), encoding="utf-8"
            )
        except Exception as e_local:
            logger.debug(f"[AlertPostMortem] Optional local scorecard save note: {e_local}")

    # Phase E: Daily 16:00 IST Contract-Note / Broker-Tradebook vs execution_tco_logs reconciliation
    try:
        from config.constants import TRADING_MODE as _CFG_MODE
        from engine.contract_note_reconciler import reconcile_contract_note_vs_tco

        eff_mode = str(os.environ.get("TRADING_MODE") or _CFG_MODE or "").strip().upper()
        if eff_mode in ("EXECUTE", "LIVE"):
            broker_trades: list[dict[str, Any]] | None = None
            acct_id = ""
            try:
                from brokers.session import get_execution_broker

                broker = get_execution_broker()
                acct_id = str(
                    getattr(broker, "account_id", "") or getattr(broker, "client_id", "") or ""
                )
                if broker is not None and hasattr(broker, "get_trades"):
                    raw_trades = broker.get_trades()
                    if isinstance(raw_trades, list):
                        broker_trades = raw_trades
            except Exception as e_brk:
                logger.debug(
                    "[AlertPostMortem] Broker tradebook unavailable for EOD recon: %s", e_brk
                )

            recon_res = reconcile_contract_note_vs_tco(
                session_date=today_date,
                contract_trades=broker_trades,
                account_id=acct_id,
                persist=True,
            )
            report["contract_note_reconciliation"] = recon_res
    except Exception as e_recon:
        logger.debug(f"[AlertPostMortem] Contract-note EOD reconciliation skipped: {e_recon}")

    if broadcast and len(today_alerts) > 0:
        broadcast_eod_scorecard(scorecard, force=force)

    for alert in today_alerts:
        alert_id = getattr(alert, "alert_id", "") or str(getattr(alert, "id", ""))
        symbol = getattr(alert, "symbol", "") or ""
        is_invalidated = getattr(alert, "is_invalidated", False)
        achieved_milestones = getattr(alert, "achieved_milestones", []) or []
        t1_reached = any("T1" in str(m) for m in achieved_milestones)

        th = (getattr(alert, "time_horizon", "") or "").upper()
        is_multi_session = th in (
            "SWING",
            "SWING_SHORT",
            "SWING_MID",
            "LONG_TERM",
            "POSITIONAL",
            "MULTIBAGGER",
        ) or getattr(alert, "setup_style", "") in ("SWING", "POSITIONAL")
        is_expired = getattr(alert, "is_expired", False)

        # Multi-session swing setups that are neither invalidated nor expired are still active across calendar days.
        # Do not record premature UNFULFILLED_EOD post-mortems on Day 1.
        if is_multi_session and not is_invalidated and not is_expired:
            logger.info(
                f"[AlertPostMortem] Skipping premature EOD evaluation for active swing setup {alert_id} ({th})"
            )
            continue

        # Untriggered radar setups (never entered into market) do not conduct invalidation post-mortems
        has_triggered = getattr(alert, "has_triggered", True)
        is_disqualified = (
            getattr(alert, "target_status", "")
            in ("SETUP_DISQUALIFIED", "DISQUALIFIED", "SUPERSEDED")
            or getattr(alert, "stage", "") in ("CANCELLED", "SETUP_DISQUALIFIED", "SUPERSEDED")
            or getattr(alert, "is_disqualified", False)
        )
        if (
            (
                hasattr(alert, "stage")
                and alert.stage
                in (
                    "STALK",
                    "EARLY_WARNING",
                    "PRIMED",
                    "CANCELLED",
                    "SETUP_DISQUALIFIED",
                    "SUPERSEDED",
                )
            )
            or is_disqualified
            or (
                not getattr(alert, "triggered_at", None)
                and str(getattr(alert, "alert_type", "") or "").upper()
                in ("PRE_INFLECTION_DRYUP", "ORB_PRIMED", "PRECURSOR_RADAR", "PATTERN_COILING")
                and str(getattr(alert, "stage", "") or "").upper()
                in ("EARLY_WARNING", "STALK", "PRIMED", "EXPIRED", "INVALIDATED", "CANCELLED")
            )
            or (
                getattr(alert, "stage", "") == "INVALIDATED"
                and not getattr(alert, "triggered_at", None)
                and "hierarchical veto"
                in str(getattr(alert, "invalidation_reason", "") or "").lower()
            )
        ):
            has_triggered = False
        if not has_triggered or is_disqualified:
            continue

        # We evaluate setups that were invalidated, expired, or closed without hitting target
        target_hit = is_target_or_profit_achieved(alert)
        stg = str(getattr(alert, "stage", "") or getattr(alert, "status", "")).upper()
        is_session_exit = "SESSION_CLOSE" in stg or "TIME_STOP" in stg or "SCRATCH" in stg
        needs_postmortem = (
            is_invalidated
            or (not target_hit and is_expired)
            or (not is_multi_session and not target_hit)
        )
        if not needs_postmortem:
            continue

        try:
            entry = float(
                getattr(alert, "entry_price", 0.0)
                or getattr(alert, "trigger_level", 0.0)
                or getattr(alert, "ltp", 0.0)
                or 0.0
            )
            is_opt = bool(
                getattr(alert, "option_type", None) or getattr(alert, "contract_symbol", None)
            )

            # Resolve appropriate exit price
            if is_invalidated and getattr(alert, "stop_loss", None) and alert.stop_loss > 0:
                exit_price = float(alert.stop_loss)
            else:
                exit_price = float(getattr(alert, "ltp", 0.0) or entry)

            # If for an option alert exit_price is in spot coordinates, clamp to premium SL
            if is_opt and entry > 0 and exit_price > 3.0 * entry:
                exit_price = float(getattr(alert, "stop_loss", entry * 0.72) or (entry * 0.72))

            exchange = getattr(alert, "exchange", "NSE")

            # 1. Resolve R-multiple using strictly same-unit stop-loss anchor
            _plan_map = getattr(alert, "actionable_plan", None)
            _plan_map = _plan_map if isinstance(_plan_map, dict) else {}
            _opt_pmap = (
                _plan_map.get("option_plan")
                if isinstance(_plan_map.get("option_plan"), dict)
                else {}
            )

            def _parse_sl_num(val: Any) -> float:
                if val is None or isinstance(val, bool):
                    return 0.0
                try:
                    return float(str(val).replace("₹", "").replace(",", "").strip())
                except (TypeError, ValueError):
                    return 0.0

            def _pick_same_unit_sl(ref_entry: float, require_loss_side: bool = False) -> float:
                _is_long_payoff = (
                    _is_payoff_long(alert)
                    if is_opt
                    else (getattr(alert, "direction", "BULLISH") in ("BULLISH", "LONG", "BUY"))
                )
                _cands = (
                    _opt_pmap.get("initial_sl_premium"),
                    _plan_map.get("initial_invalidation_stop"),
                    getattr(alert, "initial_stop_loss", None),
                    _plan_map.get("stop_loss"),
                    getattr(alert, "tactical_sl", None),
                    getattr(alert, "stop_loss", None),
                )
                for _c in _cands:
                    _cf = _parse_sl_num(_c)
                    if _cf <= 0:
                        continue
                    # Reject spot-coordinate stops (> 3.5x option entry) when evaluating option premium
                    if is_opt and ref_entry > 0 and _cf > (3.5 * ref_entry):
                        continue
                    if require_loss_side and ref_entry > 0:
                        _on_loss = (_cf < ref_entry) if _is_long_payoff else (_cf > ref_entry)
                        if not _on_loss or abs(ref_entry - _cf) < (
                            ref_entry * (0.03 if is_opt else 0.0025)
                        ):
                            continue
                    return _cf
                return 0.0

            r_mult = getattr(alert, "r_multiple", None)
            _init_sl_raw = _parse_sl_num(getattr(alert, "initial_stop_loss", None))
            _sl_unit_corrupted = bool(is_opt and entry > 0 and _init_sl_raw > (3.5 * entry))
            if r_mult is None or r_mult == 0.0 or _sl_unit_corrupted:
                sl = _pick_same_unit_sl(entry, require_loss_side=True) or _pick_same_unit_sl(entry)
                if sl > 0 and sl != entry:
                    risk = abs(entry - sl)
                    is_bull = (
                        _is_payoff_long(alert)
                        if is_opt
                        else (getattr(alert, "direction", "BULLISH") in ("BULLISH", "LONG", "BUY"))
                    )
                    # For profitable trailing exits, prefer observed live/option_premium over stop
                    _eff_exit = exit_price
                    if is_opt and getattr(alert, "option_premium", None):
                        _op = _parse_sl_num(getattr(alert, "option_premium", None))
                        if _op > 0 and _op <= (3.5 * entry):
                            _eff_exit = _op
                    r_mult = round(
                        ((_eff_exit - entry) if is_bull else (entry - _eff_exit)) / max(0.01, risk),
                        2,
                    )
                elif r_mult is None:
                    r_mult = 0.0

            _inv_reason_l = str(getattr(alert, "invalidation_reason", "") or "").lower()
            is_profitable_trailing_exit = bool(
                is_invalidated
                and r_mult is not None
                and float(r_mult) >= 0.3
                and any(
                    k in _inv_reason_l
                    for k in ("trailing", "runner", "profit secured", "breakeven")
                )
            )

            # 2. Conduct forensic invalidation post-mortem ONLY if genuine adverse invalidation
            # Normal session square-offs (SESSION_CLOSE_EXIT, TIME_STOP_EXIT) with r_mult >= -0.2
            # and profitable trailing runner exits are NOT invalidations!
            pm = None
            should_run_invalidation_pm = (is_invalidated and not is_profitable_trailing_exit) or (
                not target_hit
                and not is_session_exit
                and not is_profitable_trailing_exit
                and (r_mult is not None and float(r_mult) <= -0.5)
            )

            if should_run_invalidation_pm:
                pm = pattern_learning_engine.conduct_invalidation_post_mortem(
                    alert=alert,
                    exit_price=exit_price,
                    exchange=exchange,
                )
                report["post_mortems_conducted"] += 1

            # 3. Determine clean outcome label
            if is_profitable_trailing_exit:
                outcome_label = "WIN_TRAILING_STOP"
            elif is_invalidated or (r_mult is not None and float(r_mult) <= -0.5):
                outcome_label = "STOPPED_OUT"
            elif target_hit or (r_mult is not None and float(r_mult) >= 0.3):
                outcome_label = "PROFIT_TARGET"
            elif is_session_exit:
                outcome_label = "SESSION_CLOSE"
            else:
                outcome_label = "UNFULFILLED_EOD"

            # 4. Extract unified 5W dimensions and record into trade learning history
            why_dim, when_dim, where_dim, who_dim = extract_5w_dimensions(alert)

            pattern_learning_engine.record_trade_outcome(
                alert_id=alert_id,
                symbol=symbol,
                archetype=why_dim,
                entry_price=entry,
                exit_price=exit_price,
                outcome=outcome_label,
                realized_rr=r_mult,
                factors_present=getattr(alert, "matched_factors", []),
                alpha_thesis=why_dim,
                session_window=when_dim,
                structural_anchor=where_dim,
                trapped_counterparty=who_dim,
            )
            report["outcomes_recorded"] += 1

            report["details"].append(
                {
                    "alert_id": alert_id,
                    "symbol": symbol,
                    "outcome": outcome_label,
                    "realized_rr": r_mult,
                    "root_cause": (
                        getattr(pm, "root_cause_analysis", None)
                        or getattr(pm, "root_cause", None)
                        or (
                            "Normal Session Close Cutoff"
                            if is_session_exit
                            else "EOD Session Close"
                        )
                    ),
                }
            )
        except Exception as exc:
            logger.debug("[AlertPostMortem] Error conducting post-mortem for %s: %s", symbol, exc)

    # 3. Recalibrate factor weights based on updated outcomes
    try:
        updated_weights = pattern_learning_engine.recalibrate_factor_weights()
        report["factor_weights"] = updated_weights
        logger.info("[AlertPostMortem] Recalibrated factor weights: %s", updated_weights)
    except Exception as exc:
        logger.warning("[AlertPostMortem] Recalibration error: %s", exc)

    # 4. Autonomous Market Mover Learning: Ingest pre-blast fingerprints from today's top runners
    try:
        learned_movers = pattern_learning_engine.scan_and_learn_from_market_movers()
        report["learned_movers_count"] = len(learned_movers)
        if learned_movers:
            logger.info(
                f"[AlertPostMortem] Ingested {len(learned_movers)} new explosive mover fingerprints into pattern memory."
            )
    except Exception as exc:
        logger.warning(f"[AlertPostMortem] Mover learning error: {exc}")

    # 5. Continuous Experience Replay: Ingest all evaluated session setups into Episodic Trade Memory Store
    episodic_ingested = 0
    try:
        from engine.episodic_memory import get_episodic_memory_store, TradeEpisode
        from engine.daily_levels import daily_levels_store

        mem_store = get_episodic_memory_store()
        for alert in today_alerts:
            alert_id = getattr(alert, "alert_id", "") or str(getattr(alert, "id", ""))
            from engine.alert_identity import canonical_alert_symbol

            clean_sym = canonical_alert_symbol(str(getattr(alert, "symbol", "") or "")).upper()
            has_trig = getattr(alert, "has_triggered", True)
            is_dq = (
                getattr(alert, "target_status", "")
                in ("SETUP_DISQUALIFIED", "DISQUALIFIED", "SUPERSEDED")
                or getattr(alert, "stage", "") in ("CANCELLED", "SETUP_DISQUALIFIED", "SUPERSEDED")
                or getattr(alert, "is_disqualified", False)
            )
            # Prevent PAPER/SHADOW/TEST synthetic alerts from contaminating live episodic memory
            _ep_env = str(getattr(alert, "environment", "") or "").upper().strip()
            if not (bool(getattr(alert, "is_live", False)) and _ep_env == "LIVE"):
                continue
            if not has_trig or is_dq or not clean_sym:
                continue

            _atype_ep = str(getattr(alert, "alert_type", "") or "").upper()
            _dir_ep = str(getattr(alert, "direction", "") or "").upper()
            # Never divide spot drift by a tight breakeven boundary on neutral multi-leg
            # spreads (Iron Condor / Strangle / Credit Spread) — that turns 1% spot moves
            # into fake -8R losses. Use bounded spread max_loss if recorded, else skip.
            if _dir_ep == "NEUTRAL" or _atype_ep in (
                "DEFINED_RISK_NEUTRAL",
                "IRON_CONDOR",
                "SHORT_STRADDLE",
                "SHORT_STRANGLE",
                "CREDIT_SPREAD",
            ):
                _ep_plan = getattr(alert, "actionable_plan", None) or {}
                _ep_spread = (
                    _ep_plan.get("hedged_spread")
                    if isinstance(_ep_plan, dict)
                    and isinstance(_ep_plan.get("hedged_spread"), dict)
                    else None
                )
                _sp_max_loss = float(
                    (_ep_spread or {}).get("max_loss")
                    or (_ep_plan.get("max_loss") if isinstance(_ep_plan, dict) else 0.0)
                    or 0.0
                )
                if _sp_max_loss <= 0:
                    logger.debug(
                        "[AlertPostMortem] Skipping neutral spread episodic spot-R for %s "
                        "(no bounded max_loss available; avoids breakeven-distance distortion).",
                        alert_id,
                    )
                    continue

            is_opt_ep = is_alert_option_premium_level(alert)
            entry_p = float(
                (
                    getattr(alert, "initial_entry_premium", 0.0)
                    or getattr(alert, "trigger_level", 0.0)
                    or getattr(alert, "entry_price", 0.0)
                    or getattr(alert, "option_premium", 0.0)
                    if is_opt_ep
                    else (
                        getattr(alert, "entry_price", 0.0) or getattr(alert, "trigger_level", 0.0)
                    )
                )
                or getattr(alert, "ltp", 0.0)
                or 0.0
            )
            _plan_d = getattr(alert, "actionable_plan", None)
            _plan_d = _plan_d if isinstance(_plan_d, dict) else {}
            _opt_pd = (
                _plan_d.get("option_plan") if isinstance(_plan_d.get("option_plan"), dict) else {}
            )
            is_long = _is_payoff_long(alert)

            # Resolve initial (pre-trail) SL strictly on the loss side of entry_p.
            # Prevents trailed +0.2% BE stops from collapsing the R denominator and creating -18R/+32R outliers.
            _sl_candidates = (
                _opt_pd.get("initial_sl_premium"),
                _plan_d.get("initial_invalidation_stop"),
                getattr(alert, "initial_stop_loss", None),
                _plan_d.get("stop_loss"),
                getattr(alert, "tactical_sl", None),
                getattr(alert, "stop_loss", None),
            )
            sl_p = 0.0
            for _cand in _sl_candidates:
                try:
                    _cf = float(str(_cand or 0.0).replace("₹", "").replace(",", "").strip())
                except (TypeError, ValueError):
                    continue
                if _cf <= 0:
                    continue
                if is_opt_ep and entry_p > 0 and _cf > (3.5 * entry_p):
                    continue
                _on_loss_side = (_cf < entry_p) if is_long else (_cf > entry_p)
                _min_risk_frac = 0.03 if is_opt_ep else 0.0025
                if _on_loss_side and abs(entry_p - _cf) >= (entry_p * _min_risk_frac):
                    sl_p = _cf
                    break
            if sl_p <= 0:
                logger.debug(
                    f"[AlertPostMortem] Skipping episodic R-multiple for {alert_id}: "
                    f"no valid pre-trail initial stop-loss on loss side of entry {entry_p}."
                )
                continue

            t1_p = float(
                getattr(alert, "target_level", 0.0) or getattr(alert, "target_1", 0.0) or 0.0
            )
            if entry_p <= 0:
                continue

            cur_p = float(
                (getattr(alert, "option_premium", 0.0) if is_opt_ep else 0.0)
                or getattr(alert, "ltp", 0.0)
                or entry_p
            )
            is_inv = getattr(alert, "is_invalidated", False)
            # Never clamp invalidated exits to exact sl_p — preserve real observed slippage/gap-through.

            direction = str(getattr(alert, "direction", "BULLISH")).upper()
            risk = abs(entry_p - sl_p)
            mark_r = round(
                ((cur_p - entry_p) if is_long else (entry_p - cur_p)) / max(0.01, risk),
                2,
            )
            # Align winning/runner terminal exits with recorded milestone/runner r_multiple
            # instead of overwriting a +3.07R runner exit with a stale EOD option decay quote.
            # Never clamp invalidated stop-outs: preserve observed loss slippage!
            _stage_ep = str(getattr(alert, "stage", "") or "").upper()
            _tstat_ep = str(getattr(alert, "target_status", "") or "").upper()
            _recorded_r = getattr(alert, "r_multiple", None)
            _is_terminal_win_exit = (not is_inv) and (
                _stage_ep in WINNING_STAGES
                or _tstat_ep
                in ("RUNNER_CLOSED", "T1_ACHIEVED", "T2_ACHIEVED", "TARGET_ACHIEVED", "COMPLETED")
            )
            realized_r = mark_r
            if _is_terminal_win_exit and _recorded_r is not None:
                try:
                    _rec_rf = float(_recorded_r)
                    if -10.0 <= _rec_rf <= 10.0 and _rec_rf != 0.0:
                        realized_r = round(_rec_rf, 2)
                except (TypeError, ValueError):
                    realized_r = mark_r

            milestones = getattr(alert, "achieved_milestones", []) or []
            t1_reached = any("T1" in str(m) for m in milestones) or any(
                "TARGET" in str(m) for m in milestones
            )

            if (t1_reached and realized_r > 0.0) or realized_r > 0.3:
                outcome_str = "WIN"
            elif is_inv or realized_r < -0.3:
                outcome_str = "LOSS"
            else:
                outcome_str = "BREAKEVEN"

            mfe_r = float(getattr(alert, "peak_mfe_r", 0.0) or 0.0)
            mae_r = float(getattr(alert, "peak_mae_r", 0.0) or 0.0)
            # Never fabricate mfe_r or mae_r when excursion telemetry was not observed.

            if outcome_str == "WIN" and realized_r >= 1.0 and mae_r <= 0.30:
                grade = "A+"
                lesson = "Institutional sniper execution: clean momentum expansion with minimal adverse excursion."
            elif outcome_str == "WIN" and mfe_r >= 1.50 and realized_r < 0.70:
                grade = "B+"
                lesson = (
                    f"Choked winner: reached +{mfe_r:.2f}R MFE but exited at +{realized_r:.2f}R; "
                    "review premature BE lock or early scale-out."
                )
            elif outcome_str == "WIN":
                grade = "A"
                lesson = "Target achieved according to trade blueprint. Adhered to profit milestone scaling."
            elif outcome_str == "BREAKEVEN":
                grade = "B"
                lesson = "Capital preserved in range contraction session; trailing breakeven lock prevented loss."
            elif outcome_str == "LOSS" and realized_r >= -1.05:
                grade = "C"
                lesson = "Disciplined risk gate stop-loss respected. Invalidation caught cleanly."
            else:
                grade = "F"
                lesson = "Adverse excursion exceeded tolerance or trade slipped past stop boundary."

            dl = daily_levels_store.get_levels(clean_sym)
            _metrics_map = getattr(alert, "metrics", None)
            _metrics_d = _metrics_map if isinstance(_metrics_map, dict) else {}
            _raw_arch = getattr(dl, "day_archetype", None) if dl else None
            if not _raw_arch or str(_raw_arch).upper() in ("", "UNKNOWN", "FORMING"):
                _ur_state = _metrics_d.get("unified_regime_state")
                if _ur_state and str(_ur_state).upper() not in ("", "UNAVAILABLE", "UNKNOWN"):
                    _raw_arch = str(_ur_state).upper()
                else:
                    _raw_arch = _metrics_d.get("day_archetype") or _metrics_d.get("regime")
            if (not _raw_arch or str(_raw_arch).upper() in ("", "UNKNOWN", "FORMING")) and hasattr(
                daily_levels_store, "get_initial_balance"
            ):
                try:
                    _ib = daily_levels_store.get_initial_balance(clean_sym)
                    _ib_arch = getattr(_ib, "day_archetype", None) if _ib else None
                    if _ib_arch and str(_ib_arch).upper() not in ("", "UNKNOWN", "FORMING"):
                        _raw_arch = _ib_arch
                except Exception as exc_ib_arch:
                    logger.debug("[AlertPostMortem] IB archetype lookup skipped: %s", exc_ib_arch)
            # Never fabricate NORMAL_DAY/NORMAL_VARIATION_DAY from bare OHLC without IB evidence.
            day_arch = str(_raw_arch or "UNAVAILABLE").upper()

            _raw_vix_reg = getattr(alert, "regime", None) or _metrics_d.get("vix_regime")
            if not _raw_vix_reg:
                _live_vix_val = _metrics_d.get("india_vix") or _metrics_d.get("vix")
                try:
                    if _live_vix_val is not None and float(_live_vix_val) > 0:
                        from config.quant_policy import classify_vix_regime

                        _raw_vix_reg = classify_vix_regime(float(_live_vix_val))
                except (TypeError, ValueError):
                    _raw_vix_reg = None
            vix_reg_str = str(_raw_vix_reg or "UNAVAILABLE").upper()

            _raw_vpin_reg = getattr(alert, "vpin_regime", None) or _metrics_d.get("vpin_regime")
            if not _raw_vpin_reg:
                _vpin_val = _metrics_d.get("vpin") or _metrics_d.get("vpin_toxicity")
                try:
                    if _vpin_val is not None:
                        from config.quant_policy import VPIN_TOXIC_VETO

                        _vf = float(_vpin_val)
                        _raw_vpin_reg = (
                            "HIGH_TOXICITY"
                            if _vf >= VPIN_TOXIC_VETO
                            else ("MODERATE_TOXICITY" if _vf >= 0.50 else "LOW_TOXICITY")
                        )
                except (TypeError, ValueError):
                    _raw_vpin_reg = None
            vpin_reg_str = str(_raw_vpin_reg or "UNAVAILABLE").upper()

            pnl_pts = round(cur_p - entry_p if is_long else entry_p - cur_p, 2)
            pnl_pct = round((pnl_pts / entry_p) * 100.0, 2) if entry_p > 0 else 0.0
            eer = round(max(0.0, min(1.0, realized_r / max(0.01, mfe_r))), 4) if mfe_r > 0 else 0.0
            exit_reason = (
                "T1_HIT"
                if outcome_str == "WIN"
                else ("STOPPED_OUT" if outcome_str == "LOSS" else "BREAKEVEN_EXIT")
            )

            _hold_mins = float(getattr(alert, "holding_duration_mins", 0.0) or 0.0)
            if _hold_mins <= 0.0:
                _t_start_raw = getattr(alert, "triggered_at", None) or getattr(
                    alert, "created_at", None
                )
                _explicit_end_raw = getattr(alert, "closed_at", None) or getattr(
                    alert, "invalidated_at", None
                )
                _t_end_raw = _explicit_end_raw or (
                    getattr(alert, "updated_at", None)
                    if (is_inv or _stage_ep in WINNING_STAGES)
                    else None
                )
                if _t_start_raw and _t_end_raw:
                    try:
                        _s_str = str(_t_start_raw).replace(" IST", "+05:30").replace("Z", "+00:00")
                        _e_str = str(_t_end_raw).replace(" IST", "+05:30").replace("Z", "+00:00")
                        _dt_s = datetime.fromisoformat(_s_str)
                        _dt_e = datetime.fromisoformat(_e_str)
                        if _dt_s.tzinfo is None:
                            _dt_s = _dt_s.replace(tzinfo=IST)
                        if _dt_e.tzinfo is None:
                            _dt_e = _dt_e.replace(tzinfo=IST)
                        _diff_m = (_dt_e - _dt_s).total_seconds() / 60.0
                        # Only trust updated_at fallback when >= 1.0m elapsed (avoids 5s write-bump artifacts).
                        _min_ok = 0.0 if _explicit_end_raw else 1.0
                        if _min_ok <= _diff_m <= 480.0 and _diff_m > 0.0:
                            _hold_mins = round(_diff_m, 1)
                    except (TypeError, ValueError) as exc_hm:
                        logger.debug("[AlertPostMortem] Hold-minutes parse skipped: %s", exc_hm)

            episode = TradeEpisode(
                episode_id=alert_id,
                session_date=today_date,
                symbol=clean_sym,
                direction=direction,
                entry_price=entry_p,
                exit_price=cur_p,
                stop_loss=sl_p,
                target_1=t1_p,
                pnl_pts=pnl_pts,
                pnl_pct=pnl_pct,
                r_multiple=realized_r,
                mfe_r=round(mfe_r, 2),
                mae_r=round(mae_r, 2),
                execution_efficiency=eer,
                vix_regime=vix_reg_str,
                day_archetype=day_arch,
                vpin_regime=vpin_reg_str,
                holding_duration_mins=_hold_mins,
                exit_reason=exit_reason,
                win_loss=outcome_str,
                narrative=f"[{grade}] {lesson}",
                provenance="ALERT_FORWARD_PATH",
                order_id=None,
                reconciled_digest=None,
            )
            mem_store.record_episode(episode)
            episodic_ingested += 1
            if (
                bool(getattr(alert, "is_live", False))
                and str(getattr(alert, "environment", "")).upper() == "LIVE"
            ):
                try:
                    from agent.persona_tracker import get_persona_tracker

                    get_persona_tracker().resolve_symbol_pending_calls(
                        clean_sym,
                        trade_direction=direction,
                        exit_price=cur_p,
                        realized_r=realized_r,
                        status=exit_reason,
                        provenance="FORWARD_PATH_OBSERVATION",
                        notes=f"PostMortem EOD {alert_id}",
                        horizon="INTRADAY",
                    )
                except Exception as exc_pt_res:
                    logger.debug(f"[AlertPostMortem] Persona outcome sync skipped: {exc_pt_res}")
    except Exception as e_mem:
        logger.warning(f"[AlertPostMortem] Episodic trade memory ingestion degraded: {e_mem}")

    report["episodic_memories_ingested"] = episodic_ingested

    return report
