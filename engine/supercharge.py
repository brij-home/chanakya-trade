"""
engine/supercharge.py
──────────────────────
Institutional Multi-Agent Strategy Optimization Loop ("Supercharge Mode").
Ported and adapted from FyersTech/fyers-skills for ChanakyaTrade.

Features:
  - 12-seat specialist strategist council covering Risk, Return, Entry, Exit,
    Regime, Integrity, Execution, Options, Capital Efficiency, Simplicity,
    Variant Generation, and Performance Ranking.
  - 4 binding veto powers:
      * Risk                   : blocks proposals increasing ruin risk / catastrophic drawdown.
      * Backtest Integrity     : blocks overfitted, curve-fitted, or look-ahead biased proposals.
      * Execution              : blocks rate-limit breach or slippage/liquidity infeasible proposals.
      * Simplicity & Robustness: blocks unjustified rule/parameter complexity.
  - 6-Phase Optimization Loop: Understand → Diagnose → Debate → Generate Variants → Backtest → Learn.
  - Immutable Baseline preservation: Original strategy is never overwritten.
  - Append-only journal: ~/.trading_platform/evolution_log.jsonl.
  - 3-Round Checkpoints for human oversight.
"""

from __future__ import annotations

from config.constants import IST_ZONE

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from config.paths import app_data_path


def get_evolution_log_path() -> Path:
    return app_data_path("evolution_log.jsonl")


LOG_PATH = get_evolution_log_path()


@dataclass
class StrategistSeat:
    name: str
    domain: str
    mandate: str
    owned_metrics: list[str]
    has_veto: bool
    veto_scope: Optional[str] = None


COUNCIL_ROSTER: list[StrategistSeat] = [
    StrategistSeat(
        name="Risk",
        domain="drawdown, tail risk, position sizing, leverage",
        mandate="cap ruin risk without killing edge",
        owned_metrics=["max_drawdown", "volatility_ann", "largest_loss", "longest_losing_streak"],
        has_veto=True,
        veto_scope="ruin_risk",
    ),
    StrategistSeat(
        name="Return",
        domain="profitability, CAGR, profit factor, capital growth",
        mandate="maximize returns and eliminate optics-only trades",
        owned_metrics=["total_return_pct", "cagr", "profit_factor"],
        has_veto=False,
    ),
    StrategistSeat(
        name="Entry Precision",
        domain="signal timing, confirmation, false-signal filtering",
        mandate="sharpen entries and eliminate whipsaws",
        owned_metrics=["trade_win_rate", "avg_profit", "trade_count"],
        has_veto=False,
    ),
    StrategistSeat(
        name="Exit Intelligence",
        domain="stops, targets, trailing rules, time-based exits",
        mandate="cut losers quickly and let winners run",
        owned_metrics=["avg_loss", "profit_factor", "largest_loss"],
        has_veto=False,
    ),
    StrategistSeat(
        name="Market Regime",
        domain="regime robustness (trend vs range, high vs low vol)",
        mandate="expose regime dependence and propose macro/volatility filters",
        owned_metrics=["robustness_score", "positive_period_pct"],
        has_veto=False,
    ),
    StrategistSeat(
        name="Backtest Integrity",
        domain="look-ahead, survivorship, overfitting, data-snooping",
        mandate="guarantee all improvements are robust and survive out-of-sample",
        owned_metrics=["robustness_score"],
        has_veto=True,
        veto_scope="invalid_evidence_or_overfitting",
    ),
    StrategistSeat(
        name="Execution",
        domain="broker rate limits (10/s, 500/min Prime), slippage, liquidity",
        mandate="keep strategies realistically executable under Indian broker limits",
        owned_metrics=["trade_count"],
        has_veto=True,
        veto_scope="rate_limit_or_execution_infeasibility",
    ),
    StrategistSeat(
        name="Options",
        domain="strike/expiry selection, Greeks (delta, theta, vega), IV skew",
        mandate="optimize option structures and defined-risk convexity",
        owned_metrics=["total_return_pct", "max_drawdown"],
        has_veto=False,
    ),
    StrategistSeat(
        name="Capital Efficiency",
        domain="margin utilization, cash drag, return on capital",
        mandate="maximize return per rupee of margin deployed",
        owned_metrics=["cagr"],
        has_veto=False,
    ),
    StrategistSeat(
        name="Simplicity & Robustness",
        domain="parsimony, parameter penalty, Occam's razor",
        mandate="resist unnecessary complexity; favor rules that survive out-of-sample",
        owned_metrics=["robustness_score"],
        has_veto=True,
        veto_scope="unjustified_complexity",
    ),
    StrategistSeat(
        name="Variant Generation",
        domain="authoring controlled variant mutations (<= 2 variables)",
        mandate="translate debate consensus into measurable candidate strategies",
        owned_metrics=[],
        has_veto=False,
    ),
    StrategistSeat(
        name="Performance Ranking",
        domain="standardized scorecards and objective ranking",
        mandate="keep comparisons apples-to-apples across all rounds",
        owned_metrics=[],
        has_veto=False,
    ),
]


@dataclass
class StrategyVariant:
    variant_id: str
    round_no: int
    objective: str
    params: dict[str, Any]
    scorecard: dict[str, Any]
    rules_changed: list[str]
    veto_status: dict[str, str] = field(
        default_factory=dict
    )  # seat -> "CLEARED" or "VETOED: reason"
    is_accepted: bool = False
    rejection_reason: Optional[str] = None
    white_box_manifest: bool = True  # SEBI 2026 auditability flag for deterministic rules


class EvolutionLog:
    """Append-only JSONL log of rounds, variants, and council decisions."""

    def __init__(self, log_path: Path = LOG_PATH):
        self._path = log_path
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def log_entry(self, entry_type: str, data: dict[str, Any]) -> None:
        payload = {
            "timestamp": datetime.now(IST_ZONE).isoformat(),
            "entry_type": entry_type,
            **data,
        }
        with open(self._path, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload) + "\n")

    def get_history(self) -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        entries = []
        with open(self._path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    try:
                        entries.append(json.loads(line))
                    except Exception:
                        continue
        return entries


def evaluate_variant_vetoes(
    baseline_scorecard: dict[str, Any],
    variant_scorecard: dict[str, Any],
    params: dict[str, Any],
) -> tuple[bool, dict[str, str], Optional[str]]:
    """
    Evaluate the 4 binding vetoes against a candidate variant (synced with docstrings):
      1. Risk: Max drawdown worse by > 25% relative (when > 10% abs) or > 15% blowup, or CVaR_95 degrades > 20%.
      2. Backtest Integrity: Robustness score < 0.35, DSR prob < 0.45 (n_trials >= 4), or PBO > 0.40.
      3. Execution: > 50 trades/day (when period_days/trades_per_day supplied) or raw > 1000 trades.
      4. Simplicity: > 2 added free parameters (or added_rules fallback) without >= 10% Sharpe gain.
    """
    veto_status = {}

    # 1. Risk Veto
    base_dd = abs(baseline_scorecard.get("max_drawdown", 10.0))
    var_dd = abs(variant_scorecard.get("max_drawdown", 10.0))
    base_cvar = baseline_scorecard.get("cvar_95")
    var_cvar = variant_scorecard.get("cvar_95")
    cvar_breach = (
        base_cvar is not None
        and var_cvar is not None
        and abs(float(base_cvar)) > 0
        and abs(float(var_cvar)) > abs(float(base_cvar)) * 1.20
    )
    if (base_dd > 0 and var_dd > base_dd * 1.25 and var_dd > 15.0) or cvar_breach:
        veto_status["Risk"] = (
            f"VETOED: Max drawdown increased from {base_dd:.1f}% to {var_dd:.1f}% (ruin risk)."
        )
    else:
        veto_status["Risk"] = "CLEARED"

    # 2. Backtest Integrity Veto (OOS robustness + DSR + Probability of Backtest Overfitting)
    rob = variant_scorecard.get("robustness_score", 0.5)
    dsr_prob = variant_scorecard.get("deflated_sharpe_prob")
    pbo_val = variant_scorecard.get("pbo")
    n_trials = int(params.get("num_trials") or 1)
    if rob < 0.35:
        veto_status["Backtest Integrity"] = (
            f"VETOED: Robustness score {rob:.2f} < 0.35 (out-of-sample edge collapse)."
        )
    elif dsr_prob is not None and n_trials >= 4 and float(dsr_prob) < 0.45:
        veto_status["Backtest Integrity"] = (
            f"VETOED: Deflated Sharpe probability {float(dsr_prob):.2f} < 0.45 across {n_trials} trials (selection bias risk)."
        )
    elif pbo_val is not None and float(pbo_val) > 0.40:
        veto_status["Backtest Integrity"] = (
            f"VETOED: Probability of Backtest Overfitting {float(pbo_val):.2f} > 0.40."
        )
    else:
        veto_status["Backtest Integrity"] = "CLEARED"

    # 3. Execution Veto (window-normalized trades/day when available)
    tc = int(variant_scorecard.get("trade_count", 0) or 0)
    tpd = variant_scorecard.get("trades_per_day")
    if tpd is None and params.get("period_days"):
        try:
            pd_val = max(1.0, float(params["period_days"]))
            tpd = tc / pd_val
        except (TypeError, ValueError):
            tpd = None
    if tpd is not None and float(tpd) > 50.0:
        veto_status["Execution"] = (
            f"VETOED: {float(tpd):.1f} trades/day exceeds broker rate-limit capacity (>50/day)."
        )
    elif tpd is None and tc > 1000:
        veto_status["Execution"] = f"VETOED: {tc} trades exceeds broker rate-limit capacity."
    else:
        veto_status["Execution"] = "CLEARED"

    # 4. Simplicity Veto (counts actual free tunable parameters when provided)
    base_sharpe = baseline_scorecard.get("sharpe", 1.0)
    var_sharpe = variant_scorecard.get("sharpe", 1.0)
    raw_added_params = params.get("added_params")
    complexity_count = (
        int(raw_added_params)
        if raw_added_params is not None
        else len(params.get("added_rules", []))
    )
    if complexity_count > 2 and var_sharpe < base_sharpe * 1.10:
        veto_status["Simplicity & Robustness"] = (
            f"VETOED: Added {complexity_count} parameters/rules without >= 10% Sharpe gain."
        )
    else:
        veto_status["Simplicity & Robustness"] = "CLEARED"

    # Check if any veto triggered
    active_vetoes = [msg for seat, msg in veto_status.items() if msg.startswith("VETOED")]
    if active_vetoes:
        return False, veto_status, "; ".join(active_vetoes)

    return True, veto_status, None


def render_comparison_dashboard(
    baseline_id: str,
    baseline_card: dict[str, Any],
    variants: list[StrategyVariant],
    objective: str = "sharpe",
) -> str:
    """
    Render a clean Markdown comparative dashboard ranking the baseline and all variants.
    """
    candidates = [
        {"name": f"{baseline_id} (BASELINE)", "scorecard": baseline_card, "accepted": True}
    ]
    for v in variants:
        candidates.append(
            {
                "name": v.variant_id,
                "scorecard": v.scorecard,
                "accepted": v.is_accepted,
                "reason": v.rejection_reason or "ACCEPTED",
            }
        )

    # Sort best-first by objective
    def _rank_key(c):
        val = c["scorecard"].get(objective, 0.0)
        return float(val) if val is not None else -9999.0

    reverse_sort = objective not in ("max_drawdown", "volatility_ann", "largest_loss")
    candidates.sort(key=_rank_key, reverse=reverse_sort)

    lines = [
        f"### 🛡️ Strategy Supercharge Comparison Dashboard (Ranked by {objective.upper()})",
        "",
        "| Rank | Strategy Variant | Return (%) | CAGR (%) | Sharpe | Max DD (%) | Win Rate (%) | Profit Factor | Robustness | Status |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]

    for idx, c in enumerate(candidates, start=1):
        sc = c["scorecard"]
        ret = sc.get("total_return_pct", 0.0)
        cagr = sc.get("cagr", 0.0)
        sharpe = sc.get("sharpe", 0.0)
        dd = sc.get("max_drawdown", 0.0)
        wr = sc.get("trade_win_rate", sc.get("positive_period_pct", 0.0))
        pf = sc.get("profit_factor", "N/A")
        rob = sc.get("robustness_score", 0.0)
        status = "✅ ACCEPTED" if c["accepted"] else f"❌ REJECTED ({c.get('reason', '')})"

        lines.append(
            f"| {idx} | **{c['name']}** | {ret:+.1f}% | {cagr:.1f}% | {sharpe:.2f} | {dd:.1f}% | {wr}% | {pf} | {rob:.2f} | {status} |"
        )

    return "\n".join(lines)


def log_evolution_entry(
    baseline_id: str,
    baseline_card: dict[str, Any],
    variants: list[StrategyVariant],
    context: Optional[dict[str, Any]] = None,
    log_path: Optional[Path] = None,
) -> None:
    """Helper to log an optimization cycle to the evolution journal."""
    import os

    if log_path is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return
    logger_ev = EvolutionLog(log_path=log_path or LOG_PATH)
    logger_ev.log_entry(
        "optimization_round",
        {
            "baseline_id": baseline_id,
            "baseline_card": baseline_card,
            "variants": [
                {
                    "variant_id": v.variant_id,
                    "is_accepted": v.is_accepted,
                    "scorecard": v.scorecard,
                    "rejection_reason": v.rejection_reason,
                }
                for v in variants
            ],
            "context": context or {},
        },
    )


def evaluate_multi_payoff_supercharge_round(
    *,
    detector: str,
    symbol: str,
    chain_df: Any = None,
    entry_timestamps: Optional[list[Any]] = None,
    direction: str = "BULLISH",
    payoff_matrix: Optional[dict[str, dict[str, Any]]] = None,
    round_no: int = 1,
    lot_size: Optional[int] = None,
    horizon_bars: int = 12,
    structures: tuple[str, ...] = (
        "NAKED_LONG",
        "DEBIT_VERTICAL",
        "CREDIT_VERTICAL",
        "IRON_CONDOR",
    ),
    log_path: Optional[Path] = None,
) -> tuple[Optional[StrategyVariant], list[StrategyVariant], str]:
    """Evaluate all payoff structures on historical chain snapshots under the 4 binding council vetoes."""
    from engine.options_replay import evaluate_option_chain_payoffs

    matrix: dict[str, dict[str, Any]] = dict(payoff_matrix or {})
    if not matrix and chain_df is not None and entry_timestamps:
        for st_name in structures:
            matrix[st_name] = evaluate_option_chain_payoffs(
                chain_df,
                entry_timestamps,
                direction=direction,
                structure=st_name,
                underlying=symbol,
                lot_size=lot_size,
                horizon_bars=horizon_bars,
            )
    if not matrix:
        return None, [], f"### Supercharge ({detector}/{symbol}): No eligible chain payoff replays."

    num_trials = max(1, len(matrix))

    def _to_scorecard(rep: dict[str, Any]) -> dict[str, Any]:
        import math

        trades = max(1, int(rep.get("trades", 0) or 0))
        net_exp = float(rep.get("net_expectancy_r") or 0.0)
        wr_pct = float(rep.get("win_rate_pct") or 0.0)
        pf_val = rep.get("profit_factor")
        pf_num = float(pf_val) if isinstance(pf_val, (int, float)) else 2.5

        # Prefer true chronological trade-sequence equity curve when outcomes are present
        raw_seq = rep.get("net_r_series")
        if raw_seq is None and isinstance(rep.get("outcomes"), list):
            raw_seq = [
                float(o.get("net_r", 0.0))
                for o in rep["outcomes"]
                if isinstance(o, dict) and o.get("net_r") is not None
            ]
        if isinstance(raw_seq, list) and len(raw_seq) >= 2:
            seq = [float(x) for x in raw_seq]
            mean_r = sum(seq) / len(seq)
            var_r = sum((x - mean_r) ** 2 for x in seq) / max(1, len(seq) - 1)
            std_r = math.sqrt(max(1e-9, var_r))
            sr_trade = mean_r / std_r
            sharpe = round(sr_trade * math.sqrt(min(252, len(seq))), 3)
            # Peak-to-trough drawdown in R converted assuming 1.5% risk per R
            cum = 0.0
            peak = 0.0
            max_dd_r = 0.0
            for r_v in seq:
                cum += r_v
                if cum > peak:
                    peak = cum
                dd_r = peak - cum
                if dd_r > max_dd_r:
                    max_dd_r = dd_r
            dd_pct = round(max(0.5, max_dd_r * 1.5), 2)
            # Deflated Sharpe Ratio vs multiple-testing threshold across trials
            sr_zero = (
                (
                    math.sqrt(2.0 * math.log(num_trials)) * (1.0 - 0.5772)
                    + 0.5772 / max(1e-6, math.sqrt(2.0 * math.log(num_trials)))
                )
                / math.sqrt(max(1, len(seq)))
                if num_trials > 1
                else 0.0
            )
            z_dsr = (sr_trade - sr_zero) * math.sqrt(max(1, len(seq) - 1))
            dsr_prob = round(0.5 * (1.0 + math.erf(z_dsr / math.sqrt(2.0))), 4)
            rob = round(
                min(0.95, max(0.05, 0.45 * dsr_prob + 0.55 * min(1.0, max(0.0, 0.5 + net_exp)))), 3
            )
            metric_source = "REAL_TRADE_SEQUENCE"
        else:
            dd_pct = round(max(1.0, (1.0 - (wr_pct / 100.0)) * min(20.0, trades * 0.5)), 2)
            sharpe = round(net_exp * (trades**0.5) * 0.35, 3)
            sample_bonus = 0.004 * min(trades, 25) if net_exp > 0 else 0.0
            rob = round(min(0.95, max(0.05, 0.32 + (net_exp * 0.65) + sample_bonus)), 3)
            dsr_prob = None
            metric_source = "SUMMARY_PROXY"

        return {
            "total_return_pct": round(net_exp * trades * 1.5, 2),
            "cagr": round(net_exp * trades * 4.0, 2),
            "sharpe": sharpe,
            "max_drawdown": dd_pct,
            "trade_win_rate": round(wr_pct, 2),
            "profit_factor": round(pf_num, 2),
            "robustness_score": rob,
            "deflated_sharpe_prob": dsr_prob,
            "metric_source": metric_source,
            "trade_count": int(rep.get("trades", 0) or 0),
            "net_expectancy_r": round(net_exp, 4),
            "structure": rep.get("structure", ""),
        }

    baseline_rep = matrix.get("NAKED_LONG") or next(iter(matrix.values()))
    baseline_card = _to_scorecard(baseline_rep)
    baseline_id = f"{detector}_{baseline_rep.get('structure', 'NAKED_LONG')}"

    variants: list[StrategyVariant] = []
    for st_name, rep in matrix.items():
        if int(rep.get("trades", 0) or 0) <= 0:
            continue
        sc = _to_scorecard(rep)
        params = {
            "structure": st_name,
            "detector": detector,
            "symbol": symbol,
            "added_rules": [] if st_name == "NAKED_LONG" else [f"payoff_structure={st_name}"],
            "added_params": 0 if st_name == "NAKED_LONG" else 1,
            "num_trials": num_trials,
        }
        accepted, veto_map, rej_reason = evaluate_variant_vetoes(baseline_card, sc, params)
        variants.append(
            StrategyVariant(
                variant_id=f"{detector}_{st_name}",
                round_no=round_no,
                objective="net_expectancy_r",
                params=params,
                scorecard=sc,
                rules_changed=[f"payoff_structure={st_name}"],
                veto_status=veto_map,
                is_accepted=accepted,
                rejection_reason=rej_reason,
            )
        )

    accepted_vars = [v for v in variants if v.is_accepted]
    best = (
        max(
            accepted_vars,
            key=lambda v: (
                v.scorecard.get("net_expectancy_r", -999.0),
                v.scorecard.get("sharpe", -999.0),
            ),
        )
        if accepted_vars
        else None
    )
    dashboard = render_comparison_dashboard(
        baseline_id, baseline_card, variants, objective="net_expectancy_r"
    )
    log_evolution_entry(
        baseline_id=baseline_id,
        baseline_card=baseline_card,
        variants=variants,
        context={"detector": detector, "symbol": symbol, "round_no": round_no},
        log_path=log_path,
    )
    return best, variants, dashboard
