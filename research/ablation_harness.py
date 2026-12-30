"""research/ablation_harness.py — Causal Stage-Ablation, Filter-Cost & Confounder Harness.

Answers the core Goodhart & LLM-illusion question rigorously:
  Does adding ``PARTICIPATION``, ``OPTIONS``, ``DEPTH``, or ``LLM`` *actually* improve
  net expectancy after costs and missed-move opportunity cost (Type II error), *within*
  comparable VIX/DTE/direction strata (confounder control)?

Zero Fabrication Invariant:
  - Evaluates ONLY caller-supplied observed events; missing ``net_r`` values stay excluded.
  - Emits ``INSUFFICIENT_EVIDENCE`` below ``min_obs`` rather than guessing keep/drop verdicts.
  - Reuses ``engine.statistical_governance.compute_deflated_sharpe_ratio`` for DSR-L/DSR-LS.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

import numpy as np

from engine.statistical_governance import compute_deflated_sharpe_ratio

DEFAULT_STAGE_ORDER: tuple[str, ...] = (
    "BASELINE",
    "PARTICIPATION",
    "OPTIONS",
    "DEPTH",
    "LLM",
)


@dataclass(frozen=True)
class CandidateEventRecord:
    event_id: str
    symbol: str
    is_index: bool
    direction: str  # BULLISH | BEARISH | NEUTRAL
    dte_bucket: str  # 0DTE | WEEKLY | MONTHLY | UNKNOWN
    time_bucket: str  # OPEN | MIDDAY | CLOSE_VWAP | UNKNOWN
    vix_regime: str  # LOW | NORMAL | HIGH | UNAVAILABLE
    is_big_move: bool
    net_r: Optional[float]
    stage_passes: dict[str, bool] = field(default_factory=dict)
    stage_latency_ms: dict[str, float] = field(default_factory=dict)
    net_pnl_inr: Optional[float] = None


def _coerce_event(item: CandidateEventRecord | Mapping[str, Any]) -> CandidateEventRecord:
    if isinstance(item, CandidateEventRecord):
        return item
    raw_r = item.get("net_r")
    net_r = float(raw_r) if raw_r is not None else None
    raw_pnl = item.get("net_pnl_inr")
    net_pnl = float(raw_pnl) if raw_pnl is not None else None
    return CandidateEventRecord(
        event_id=str(item.get("event_id") or ""),
        symbol=str(item.get("symbol") or "").upper().strip(),
        is_index=bool(item.get("is_index", False)),
        direction=str(item.get("direction") or "NEUTRAL").upper().strip(),
        dte_bucket=str(item.get("dte_bucket") or "UNKNOWN").upper().strip(),
        time_bucket=str(item.get("time_bucket") or "UNKNOWN").upper().strip(),
        vix_regime=str(item.get("vix_regime") or "UNAVAILABLE").upper().strip(),
        is_big_move=bool(item.get("is_big_move", False)),
        net_r=net_r if (net_r is not None and np.isfinite(net_r)) else None,
        stage_passes={str(k).upper(): bool(v) for k, v in (item.get("stage_passes") or {}).items()},
        stage_latency_ms={
            str(k).upper(): float(v) for k, v in (item.get("stage_latency_ms") or {}).items()
        },
        net_pnl_inr=net_pnl if (net_pnl is not None and np.isfinite(net_pnl)) else None,
    )


def _compute_confounder_residual_lift(
    prev_events: Sequence[CandidateEventRecord],
    stage: str,
    *,
    min_per_side: int = 3,
) -> dict[str, Any]:
    """Weighted within-stratum mean net_r(passed) - mean net_r(blocked) across (vix, dte, dir)."""
    strata: dict[tuple[str, str, str], tuple[list[float], list[float]]] = defaultdict(
        lambda: ([], [])
    )
    for ev in prev_events:
        if ev.net_r is None:
            continue
        passed = bool(ev.stage_passes.get(stage, False))
        key = (ev.vix_regime, ev.dte_bucket, ev.direction)
        if passed:
            strata[key][0].append(ev.net_r)
        else:
            strata[key][1].append(ev.net_r)

    weighted_sum = 0.0
    total_weight = 0
    used_strata = 0
    for _key, (p_vals, b_vals) in strata.items():
        if len(p_vals) < min_per_side or len(b_vals) < min_per_side:
            continue
        diff = float(np.mean(p_vals) - np.mean(b_vals))
        w = len(p_vals) + len(b_vals)
        weighted_sum += diff * w
        total_weight += w
        used_strata += 1

    if total_weight == 0:
        return {
            "status": "INSUFFICIENT_STRATA",
            "conditional_lift_r": None,
            "strata_used": 0,
        }
    return {
        "status": "OK",
        "conditional_lift_r": round(weighted_sum / total_weight, 4),
        "strata_used": used_strata,
        "observations_weighted": total_weight,
    }


def _evaluate_stage_stats(
    all_events: Sequence[CandidateEventRecord],
    admitted: Sequence[CandidateEventRecord],
    prev_admitted: Optional[Sequence[CandidateEventRecord]],
    *,
    stage: str,
    n_trials: int,
    min_obs: int,
    min_stratum_side: int,
) -> dict[str, Any]:
    total_big_moves = sum(1 for e in all_events if e.is_big_move)
    admitted_big_moves = sum(1 for e in admitted if e.is_big_move)
    false_alerts = len(admitted) - admitted_big_moves
    missed_big_moves = total_big_moves - admitted_big_moves

    precision = (admitted_big_moves / len(admitted) * 100.0) if admitted else None
    recall = (admitted_big_moves / total_big_moves * 100.0) if total_big_moves > 0 else None

    r_vals = np.asarray([e.net_r for e in admitted if e.net_r is not None], dtype=float)
    avg_r = float(np.mean(r_vals)) if len(r_vals) > 0 else None
    total_r = float(np.sum(r_vals)) if len(r_vals) > 0 else None

    prev_r_vals = (
        np.asarray([e.net_r for e in prev_admitted if e.net_r is not None], dtype=float)
        if prev_admitted is not None
        else np.asarray([], dtype=float)
    )
    delta_avg_r = (
        round(avg_r - float(np.mean(prev_r_vals)), 4)
        if (avg_r is not None and len(prev_r_vals) > 0)
        else None
    )
    delta_total_r = (
        round(total_r - float(np.sum(prev_r_vals)), 4)
        if (total_r is not None and len(prev_r_vals) > 0)
        else None
    )

    missed_winners_r = 0.0
    if prev_admitted is not None:
        adm_ids = {id(e) for e in admitted}
        for e in prev_admitted:
            if id(e) not in adm_ids and e.net_r is not None and e.net_r > 0:
                missed_winners_r += e.net_r

    dsr_l = None
    dsr_ls = None
    if len(r_vals) >= max(20, min_obs):
        dsr_res = compute_deflated_sharpe_ratio(r_vals, n_trials=n_trials, min_obs=20)
        dsr_l = dsr_res.dsr_probability
        dsr_ls = dsr_res.dsr_ls_probability

    lat_vals = [
        e.stage_latency_ms[stage]
        for e in (prev_admitted or all_events)
        if stage in e.stage_latency_ms
    ]
    avg_lat = round(float(np.mean(lat_vals)), 2) if lat_vals else None

    conf_check = (
        _compute_confounder_residual_lift(prev_admitted, stage, min_per_side=min_stratum_side)
        if prev_admitted is not None
        else {"status": "BASELINE_STAGE", "conditional_lift_r": None, "strata_used": 0}
    )

    # Recommendation logic (never declares KEEP without sufficient sample & positive lift)
    if prev_admitted is None:
        verdict = "BASELINE"
    elif len(prev_r_vals) < min_obs or len(r_vals) < max(5, min_obs // 2):
        verdict = "INSUFFICIENT_EVIDENCE"
    else:
        cond_lift = conf_check.get("conditional_lift_r")
        if (delta_total_r is not None and delta_total_r > 0) and (
            cond_lift is None or cond_lift > 0
        ):
            verdict = "KEEP"
        else:
            verdict = "REDUNDANT_OR_COSTS_EDGE"

    return {
        "stage": stage,
        "admitted_count": len(admitted),
        "r_observed_count": int(len(r_vals)),
        "admitted_big_moves": admitted_big_moves,
        "false_alerts": false_alerts,
        "missed_big_moves": missed_big_moves,
        "precision_pct": round(precision, 2) if precision is not None else None,
        "recall_pct": round(recall, 2) if recall is not None else None,
        "avg_net_r": round(avg_r, 4) if avg_r is not None else None,
        "total_net_r": round(total_r, 4) if total_r is not None else None,
        "delta_avg_net_r_vs_prev": delta_avg_r,
        "delta_total_net_r_vs_prev": delta_total_r,
        "blocked_positive_r_cost": round(missed_winners_r, 4)
        if prev_admitted is not None
        else None,
        "dsr_l": dsr_l,
        "dsr_ls": dsr_ls,
        "avg_added_latency_ms": avg_lat,
        "confounder_check": conf_check,
        "recommendation": verdict,
    }


def run_causal_ablation(
    events: Sequence[CandidateEventRecord | Mapping[str, Any]],
    *,
    stage_order: Sequence[str] = DEFAULT_STAGE_ORDER,
    min_obs: int = 20,
    min_stratum_side: int = 3,
) -> dict[str, Any]:
    """Run cumulative stage-by-stage ablation with filter-cost & confounder diagnostics."""
    coerced = [_coerce_event(e) for e in events]
    stages = [str(s).upper().strip() for s in stage_order if s]
    if not coerced or not stages:
        return {
            "status": "NO_DATA",
            "total_events": len(coerced),
            "stages": [],
            "segments": {},
        }

    n_trials = max(1, len(stages))
    stage_reports: list[dict[str, Any]] = []
    cumulative_pool: list[CandidateEventRecord] = list(coerced)
    prev_pool: Optional[list[CandidateEventRecord]] = None

    for st in stages:
        admitted = [e for e in cumulative_pool if bool(e.stage_passes.get(st, False))]
        stage_reports.append(
            _evaluate_stage_stats(
                coerced,
                admitted,
                prev_pool,
                stage=st,
                n_trials=n_trials,
                min_obs=min_obs,
                min_stratum_side=min_stratum_side,
            )
        )
        prev_pool = admitted
        cumulative_pool = admitted

    final_pool = cumulative_pool

    # Segments evaluated across final cumulative admitted pool vs total universe
    def _group_by(key_fn) -> dict[str, Any]:
        buckets: dict[str, list[CandidateEventRecord]] = defaultdict(list)
        for ev in coerced:
            buckets[str(key_fn(ev))].append(ev)
        out: dict[str, Any] = {}
        final_ids = {id(e) for e in final_pool}
        for k, grp in sorted(buckets.items()):
            adm = [e for e in grp if id(e) in final_ids]
            r_vals = np.asarray([e.net_r for e in adm if e.net_r is not None], dtype=float)
            out[k] = {
                "total_events": len(grp),
                "final_admitted": len(adm),
                "avg_net_r": round(float(np.mean(r_vals)), 4) if len(r_vals) > 0 else None,
                "total_net_r": round(float(np.sum(r_vals)), 4) if len(r_vals) > 0 else None,
            }
        return out

    return {
        "status": "OK",
        "total_events": len(coerced),
        "total_big_moves": sum(1 for e in coerced if e.is_big_move),
        "stage_order": stages,
        "stages": stage_reports,
        "segments": {
            "asset_class": _group_by(lambda e: "INDEX" if e.is_index else "STOCK"),
            "direction": _group_by(lambda e: e.direction),
            "dte_bucket": _group_by(lambda e: e.dte_bucket),
            "time_bucket": _group_by(lambda e: e.time_bucket),
            "vix_regime": _group_by(lambda e: e.vix_regime),
        },
        "provenance": "OBSERVED_EVENT_ABLATION",
    }


_INDEX_ROOTS: frozenset[str] = frozenset(
    {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"}
)


def load_observed_trade_episodes(
    *,
    db_path: Optional[Any] = None,
    allowed_provenance: Sequence[str] = ("ALERT_FORWARD_PATH",),
) -> list[CandidateEventRecord]:
    """Read-only loader mapping ``alerts.db:trade_episodes`` to ``CandidateEventRecord``.

    Strictly excludes unverified/corrupted provenance rows and tags forward-path
    alert outcomes transparently (never claims reconciled broker fills).
    """
    import sqlite3
    from pathlib import Path

    from config.paths import app_data_path
    from storage.consolidated_topology import resolve_store_path

    if db_path is not None:
        target = Path(db_path)
    else:
        target = resolve_store_path("alerts", "chanakya_ledger.db")
        if not target.exists():
            target = app_data_path("alerts.db")
    if not target.exists():
        return []

    prov_allow = tuple(str(p).upper().strip() for p in allowed_provenance if p)
    placeholders = ",".join("?" for _ in prov_allow)
    con = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        has_tbl = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_episodes'"
        ).fetchone()
        if not has_tbl:
            return []
        rows = con.execute(
            f"SELECT episode_id, symbol, direction, r_multiple, vix_regime, vpin_regime, "
            f"day_archetype, provenance FROM trade_episodes "
            f"WHERE UPPER(COALESCE(provenance,'')) IN ({placeholders})",
            prov_allow,
        ).fetchall()
    finally:
        con.close()

    out: list[CandidateEventRecord] = []
    for r in rows:
        raw_r = r["r_multiple"]
        if raw_r is None:
            continue
        try:
            r_val = float(raw_r)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(r_val):
            continue
        sym = str(r["symbol"] or "").upper().strip()
        raw_dir = str(r["direction"] or "NEUTRAL").upper().strip()
        if raw_dir in ("LONG", "BUY", "BULL", "BULLISH"):
            norm_dir = "BULLISH"
        elif raw_dir in ("SHORT", "SELL", "BEAR", "BEARISH"):
            norm_dir = "BEARISH"
        else:
            norm_dir = "NEUTRAL"
        vix_r = str(r["vix_regime"] or "UNAVAILABLE").upper().strip()
        vpin_r = str(r["vpin_regime"] or "UNAVAILABLE").upper().strip()
        is_idx = sym in _INDEX_ROOTS
        out.append(
            CandidateEventRecord(
                event_id=str(r["episode_id"] or ""),
                symbol=sym,
                is_index=is_idx,
                direction=norm_dir,
                dte_bucket="UNKNOWN",
                time_bucket="UNKNOWN",
                vix_regime=vix_r,
                is_big_move=(r_val >= 1.5),
                net_r=r_val,
                stage_passes={
                    "BASELINE": True,
                    "VIX_VERIFIED": (vix_r not in ("", "UNAVAILABLE", "UNKNOWN")),
                    "VPIN_NON_TOXIC": (vpin_r != "HIGH_TOXICITY"),
                    "INDEX_ONLY": is_idx,
                },
            )
        )
    return out


def main() -> int:
    """CLI entrypoint: evaluate real ``trade_episodes`` causal ablation read-only."""
    import json

    from config.encoding import fix_windows_console

    fix_windows_console()
    episodes = load_observed_trade_episodes()
    report = run_causal_ablation(
        episodes,
        stage_order=("BASELINE", "VIX_VERIFIED", "VPIN_NON_TOXIC", "INDEX_ONLY"),
        min_obs=20,
    )
    report["source"] = "alerts.db:trade_episodes (ALERT_FORWARD_PATH_ONLY)"
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
