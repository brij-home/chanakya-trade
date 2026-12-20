"""scripts/run_quant_ablation_audit.py — Offline Warehouse Stage 0->3 Ablation & CPCV/DSR Scorecard.

Evaluates all registered DETECTOR_FAMILIES across stored Parquet warehouse bars (5m)
without modifying production gates or fabricating sample edge.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config.encoding import fix_windows_console  # noqa: E402

fix_windows_console()

from engine.detector_tournament import (  # noqa: E402
    DETECTOR_FAMILIES,
    _apply_execution_delay,
)
from engine.historical_warehouse import HistoricalWarehouse  # noqa: E402
from engine.replay.options_ablation import run_staged_detector_ablation  # noqa: E402
from engine.replay.options_triple_barrier import (  # noqa: E402
    combinatorial_purged_cv_pbo,
    evaluate_triple_barrier_outcomes,
)
from engine.statistical_governance import compute_deflated_sharpe_ratio  # noqa: E402
from market.instruments import get_fno_lot_size  # noqa: E402

DEFAULT_AUDIT_SYMBOLS = (
    "NIFTY",
    "BANKNIFTY",
    "SENSEX",
    "RELIANCE",
    "HDFCBANK",
    "ICICIBANK",
    "INFY",
    "TCS",
)


def run_warehouse_ablation_audit(
    *,
    symbols: tuple[str, ...] = DEFAULT_AUDIT_SYMBOLS,
    interval: str = "5m",
    tail_bars: int = 2000,
    horizon_bars: int = 12,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    segment: str = "FUTURES",
) -> dict[str, Any]:
    """Run empirical Stage 0->3 ablation + CPCV/PBO + Bailey-LdP DSR over warehouse bars."""
    hw = HistoricalWarehouse()
    bars_by_sym: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        df = hw.load_bars(sym, interval)
        if df is not None and not df.empty and len(df) >= 120:
            bars_by_sym[sym] = df.tail(tail_bars).copy() if tail_bars > 0 else df

    n_families = len(DETECTOR_FAMILIES)
    family_rows: list[dict[str, Any]] = []
    cpcv_matrix: list[list[float]] = []

    for fam_name, fam_fn in DETECTOR_FAMILIES.items():
        all_r: list[float] = []
        per_sym_oos: list[float] = []
        best_stage_votes: dict[str, int] = {}
        verdict_votes: dict[str, int] = {}
        total_trades = 0
        total_entries = 0

        for sym, df in bars_by_sym.items():
            eff_qty = int(get_fno_lot_size(sym) or 1)
            eff_exch = "BFO" if sym in ("SENSEX", "BANKEX") else "NFO"
            for direction in ("BULLISH", "BEARISH"):
                try:
                    raw_sig = (
                        fam_fn(df, direction=direction, max_eval_bars=250)
                        if fam_name == "LEVEL_ARMED_TRIGGER"
                        else fam_fn(df, direction=direction)
                    )
                    delayed_idx = _apply_execution_delay(raw_sig, len(df), 1)
                except Exception:
                    raw_sig = []
                    delayed_idx = []
                total_entries += len(delayed_idx)
                if delayed_idx:
                    tb = evaluate_triple_barrier_outcomes(
                        df,
                        delayed_idx,
                        direction=direction,
                        horizon_bars=horizon_bars,
                        pt_r=pt_r,
                        sl_r=sl_r,
                        segment=segment,
                        slippage_bps=5.0,
                        quantity=eff_qty,
                        exchange=eff_exch,
                    )
                    for oc in tb.get("outcomes") or []:
                        if isinstance(oc, dict) and oc.get("net_r") is not None:
                            all_r.append(float(oc["net_r"]))
                    total_trades += int(tb.get("trades") or 0)

                abl = run_staged_detector_ablation(
                    df,
                    raw_sig,
                    symbol=sym,
                    direction=direction,
                    horizon_bars=horizon_bars,
                    pt_r=pt_r,
                    sl_r=sl_r,
                    segment=segment,
                    quantity=eff_qty,
                )
                rec = abl.get("recommended_stage")
                if rec:
                    best_stage_votes[rec] = best_stage_votes.get(rec, 0) + 1
                    st_info = (abl.get("stages") or {}).get(rec) or {}
                    if st_info.get("heldout_expectancy_r") is not None:
                        per_sym_oos.append(float(st_info["heldout_expectancy_r"]))
                vd = str(abl.get("keep_feature_verdict") or "INSUFFICIENT_SAMPLE")
                verdict_votes[vd] = verdict_votes.get(vd, 0) + 1

        dsr_res = compute_deflated_sharpe_ratio(all_r, n_trials=n_families, min_obs=30)
        mean_net_r = round(sum(all_r) / len(all_r), 4) if all_r else None
        win_rate_pct = (
            round(100.0 * sum(1 for x in all_r if x > 0) / len(all_r), 2) if all_r else None
        )
        mean_oos_r = round(sum(per_sym_oos) / len(per_sym_oos), 4) if per_sym_oos else None
        if len(all_r) >= 24:
            cpcv_matrix.append(all_r)

        print(
            f"[ablation-audit] {fam_name:<28} trades={total_trades:<4} net_r={mean_net_r} dsr_p={dsr_res.dsr_probability}",
            flush=True,
        )
        family_rows.append(
            {
                "family": fam_name,
                "signals": total_entries,
                "non_overlapping_trades": total_trades,
                "pooled_win_rate_pct": win_rate_pct,
                "pooled_net_expectancy_r": mean_net_r,
                "mean_ablation_heldout_r": mean_oos_r,
                "dsr_probability": dsr_res.dsr_probability,
                "dsr_passes_p05": dsr_res.passes_p05,
                "dsr_status": dsr_res.status,
                "verdict_votes": verdict_votes,
                "recommended_stages": best_stage_votes,
            }
        )

    family_rows.sort(
        key=lambda r: (
            1 if r["dsr_passes_p05"] else 0,
            float(r["pooled_net_expectancy_r"])
            if r["pooled_net_expectancy_r"] is not None
            else -999.0,
        ),
        reverse=True,
    )
    cpcv_summary = (
        combinatorial_purged_cv_pbo(cpcv_matrix, n_groups=6)
        if len(cpcv_matrix) >= 2
        else {"status": "UNCALIBRATED", "pbo": None, "combinations": 0}
    )

    return {
        "interval": interval,
        "symbols_loaded": {sym: len(df) for sym, df in bars_by_sym.items()},
        "families_tested": n_families,
        "cpcv_pbo": cpcv_summary,
        "scorecard": family_rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="ChanakyaTrade Warehouse Quant Ablation Audit")
    parser.add_argument("--interval", default="5m")
    parser.add_argument("--segment", default="FUTURES")
    parser.add_argument("--symbols", default="NIFTY,BANKNIFTY,SENSEX")
    parser.add_argument("--tail-bars", type=int, default=2000)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    syms = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip())
    report = run_warehouse_ablation_audit(
        symbols=syms, interval=args.interval, tail_bars=args.tail_bars, segment=args.segment
    )
    print(f"Loaded symbols ({args.interval}): {report['symbols_loaded']}")
    print(f"CPCV PBO Summary: {report['cpcv_pbo']}")
    print(
        f"{'FAMILY':<28} {'TRADES':>6} {'WR%':>6} {'NET_R':>8} {'OOS_R':>8} {'DSR_P':>7} {'PASS05':>6}"
    )
    for row in report["scorecard"]:
        print(
            f"{row['family']:<28} "
            f"{row['non_overlapping_trades']:>6} "
            f"{str(row['pooled_win_rate_pct'] or '-'):>6} "
            f"{str(row['pooled_net_expectancy_r'] if row['pooled_net_expectancy_r'] is not None else '-'):>8} "
            f"{str(row['mean_ablation_heldout_r'] if row['mean_ablation_heldout_r'] is not None else '-'):>8} "
            f"{str(row['dsr_probability'] if row['dsr_probability'] is not None else '-'):>7} "
            f"{str(row['dsr_passes_p05']):>6}"
        )
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
