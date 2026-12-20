"""scripts/run_quant_ablation_audit.py — Honest Parallel Futures & Option-Tape Ablation Audit.

Evaluates all registered DETECTOR_FAMILIES across REAL stored Parquet warehouse bars
with actual volume > 0 (e.g., NIFTY26DECFUT, BANKNIFTY26DECFUT, expired option tapes),
realistic segment slippage (1.5 bps index futures default), Bailey-Lopez de Prado DSR,
Combinatorial Purged CV (PBO), and an exit-policy A/B check (fixed 2R/1R vs cost-aware BE).
"""

from __future__ import annotations

import argparse
import concurrent.futures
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
    "NIFTY26DECFUT",
    "BANKNIFTY26DECFUT",
    "BANKEX26DECFUT",
)


def _eval_family(
    fam_name: str,
    fam_fn: Any,
    bars_by_sym: dict[str, pd.DataFrame],
    *,
    horizon_bars: int,
    pt_r: float,
    sl_r: float,
    segment: str,
    slippage_bps: float,
    n_families: int,
) -> tuple[dict[str, Any], list[float]]:
    all_r: list[float] = []
    all_r_be: list[float] = []
    per_sym_oos: list[float] = []
    best_stage_votes: dict[str, int] = {}
    verdict_votes: dict[str, int] = {}
    total_trades = 0
    total_entries = 0

    for sym, df in bars_by_sym.items():
        eff_qty = int(get_fno_lot_size(sym) or 1)
        eff_exch = "BFO" if any(k in sym for k in ("SENSEX", "BANKEX")) else "NFO"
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
                tb_base = evaluate_triple_barrier_outcomes(
                    df,
                    delayed_idx,
                    direction=direction,
                    horizon_bars=horizon_bars,
                    pt_r=pt_r,
                    sl_r=sl_r,
                    segment=segment,
                    slippage_bps=slippage_bps,
                    quantity=eff_qty,
                    exchange=eff_exch,
                )
                for oc in tb_base.get("outcomes") or []:
                    if isinstance(oc, dict) and oc.get("net_r") is not None:
                        all_r.append(float(oc["net_r"]))
                total_trades += int(tb_base.get("trades") or 0)

                tb_be = evaluate_triple_barrier_outcomes(
                    df,
                    delayed_idx,
                    direction=direction,
                    horizon_bars=horizon_bars,
                    pt_r=pt_r,
                    sl_r=sl_r,
                    segment=segment,
                    slippage_bps=slippage_bps,
                    quantity=eff_qty,
                    breakeven_trigger_r=1.0,
                    cost_aware_be=True,
                    exchange=eff_exch,
                )
                for oc in tb_be.get("outcomes") or []:
                    if isinstance(oc, dict) and oc.get("net_r") is not None:
                        all_r_be.append(float(oc["net_r"]))

            abl = run_staged_detector_ablation(
                df,
                raw_sig,
                symbol=sym,
                direction=direction,
                horizon_bars=horizon_bars,
                pt_r=pt_r,
                sl_r=sl_r,
                segment=segment,
                slippage_bps=slippage_bps,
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
    mean_be_r = round(sum(all_r_be) / len(all_r_be), 4) if all_r_be else None
    win_rate_pct = round(100.0 * sum(1 for x in all_r if x > 0) / len(all_r), 2) if all_r else None
    mean_oos_r = round(sum(per_sym_oos) / len(per_sym_oos), 4) if per_sym_oos else None

    row = {
        "family": fam_name,
        "signals": total_entries,
        "non_overlapping_trades": total_trades,
        "pooled_win_rate_pct": win_rate_pct,
        "pooled_net_expectancy_r": mean_net_r,
        "pooled_cost_be_net_r": mean_be_r,
        "be_delta_r": (
            round(mean_be_r - mean_net_r, 4)
            if (mean_be_r is not None and mean_net_r is not None)
            else None
        ),
        "mean_ablation_heldout_r": mean_oos_r,
        "dsr_probability": dsr_res.dsr_probability,
        "dsr_passes_p05": dsr_res.passes_p05,
        "dsr_status": dsr_res.status,
        "verdict_votes": verdict_votes,
        "recommended_stages": best_stage_votes,
    }
    return row, all_r


def discover_expired_option_contracts(
    *,
    interval: str = "5m",
    root_prefix: str = "",
    min_bars: int = 80,
) -> tuple[str, ...]:
    """Discover real archived expired option directories matching `<ROOT>...<STRIKE><CE|PE>`."""
    import re

    from config.paths import app_data_path

    wh_dir = app_data_path("warehouse", interval)
    if not wh_dir.exists():
        return ()
    pat = re.compile(r"\d+(CE|PE)$")
    pfx = root_prefix.upper().strip()
    found: list[str] = []
    for p in sorted(wh_dir.iterdir()):
        if not p.is_dir():
            continue
        name = p.name.upper()
        if not pat.search(name):
            continue
        if pfx and not name.startswith(pfx):
            continue
        if any(p.glob("*.parquet")):
            found.append(p.name)
    return tuple(found)


def run_warehouse_ablation_audit(
    *,
    symbols: tuple[str, ...] = DEFAULT_AUDIT_SYMBOLS,
    interval: str = "5m",
    tail_bars: int = 1200,
    horizon_bars: int = 18,
    pt_r: float = 2.5,
    sl_r: float = 1.0,
    segment: str = "FUTURES",
    slippage_bps: float = 1.5,
    max_workers: int = 4,
    provenance: str = "OFF-MARKET/WAREHOUSE",
) -> dict[str, Any]:
    """Run parallel honest Stage 0->3 ablation + CPCV/PBO + DSR + cost-BE A/B over warehouse bars."""
    hw = HistoricalWarehouse()
    bars_by_sym: dict[str, pd.DataFrame] = {}
    vol_check: dict[str, bool] = {}
    for sym in symbols:
        df = hw.load_bars(sym, interval)
        if df is not None and not df.empty and len(df) >= 120:
            sub = df.tail(tail_bars).copy() if tail_bars > 0 else df
            bars_by_sym[sym] = sub
            has_v = "volume" in sub.columns and float(sub["volume"].sum()) > 0
            vol_check[sym] = has_v

    n_families = len(DETECTOR_FAMILIES)
    family_rows: list[dict[str, Any]] = []
    cpcv_matrix: list[list[float]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
        futs = {
            pool.submit(
                _eval_family,
                fam_name,
                fam_fn,
                bars_by_sym,
                horizon_bars=horizon_bars,
                pt_r=pt_r,
                sl_r=sl_r,
                segment=segment,
                slippage_bps=slippage_bps,
                n_families=n_families,
            ): fam_name
            for fam_name, fam_fn in DETECTOR_FAMILIES.items()
        }
        for fut in concurrent.futures.as_completed(futs):
            row, all_r = fut.result()
            family_rows.append(row)
            if len(all_r) >= 24:
                cpcv_matrix.append(all_r)
            print(
                f"[ablation-audit] {row['family']:<28} trades={row['non_overlapping_trades']:<4} "
                f"net_r={row['pooled_net_expectancy_r']} be_r={row['pooled_cost_be_net_r']} "
                f"delta={row['be_delta_r']} dsr_p={row['dsr_probability']}",
                flush=True,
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
        "provenance": provenance,
        "interval": interval,
        "segment": segment,
        "slippage_bps": slippage_bps,
        "pt_r": pt_r,
        "sl_r": sl_r,
        "horizon_bars": horizon_bars,
        "symbols_loaded": {sym: len(df) for sym, df in bars_by_sym.items()},
        "symbol_has_volume": vol_check,
        "families_tested": n_families,
        "cpcv_pbo": cpcv_summary,
        "scorecard": family_rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="ChanakyaTrade Honest Warehouse Ablation Audit")
    parser.add_argument("--interval", default="5m")
    parser.add_argument("--segment", default="FUTURES")
    parser.add_argument("--symbols", default="NIFTY26DECFUT,BANKNIFTY26DECFUT,BANKEX26DECFUT")
    parser.add_argument("--tail-bars", type=int, default=1200)
    parser.add_argument("--slippage-bps", type=float, default=1.5)
    parser.add_argument("--pt-r", type=float, default=2.5)
    parser.add_argument("--sl-r", type=float, default=1.0)
    parser.add_argument("--horizon-bars", type=int, default=18)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument(
        "--expired-options",
        action="store_true",
        help="Auto-discover archived expired option parquets (tagged RESEARCH_ONLY_EXPIRED_FNO).",
    )
    parser.add_argument(
        "--option-root",
        default="",
        help="Optional root prefix filter when --expired-options is set (e.g. BANKNIFTY26NOV).",
    )
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    if args.expired_options:
        syms = discover_expired_option_contracts(
            interval=args.interval, root_prefix=args.option_root
        )
        eff_seg = "OPTIONS"
        eff_prov = "RESEARCH_ONLY_EXPIRED_FNO"
    else:
        syms = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip())
        eff_seg = args.segment
        eff_prov = "OFF-MARKET/WAREHOUSE"
    report = run_warehouse_ablation_audit(
        symbols=syms,
        interval=args.interval,
        tail_bars=args.tail_bars,
        horizon_bars=args.horizon_bars,
        pt_r=args.pt_r,
        sl_r=args.sl_r,
        segment=eff_seg,
        slippage_bps=args.slippage_bps,
        max_workers=args.workers,
        provenance=eff_prov,
    )
    print(f"Provenance: {report['provenance']}")
    print(
        f"Loaded symbols ({args.interval}, {report['segment']}, slip={args.slippage_bps}bps): {report['symbols_loaded']} vol={report['symbol_has_volume']}"
    )
    print(f"CPCV PBO Summary: {report['cpcv_pbo']}")
    print(
        f"{'FAMILY':<28} {'TRADES':>6} {'WR%':>6} {'NET_R':>8} {'BE_R':>8} {'BE_D':>7} {'DSR_P':>7}"
    )
    for row in report["scorecard"]:
        print(
            f"{row['family']:<28} "
            f"{row['non_overlapping_trades']:>6} "
            f"{str(row['pooled_win_rate_pct'] or '-'):>6} "
            f"{str(row['pooled_net_expectancy_r'] if row['pooled_net_expectancy_r'] is not None else '-'):>8} "
            f"{str(row['pooled_cost_be_net_r'] if row['pooled_cost_be_net_r'] is not None else '-'):>8} "
            f"{str(row['be_delta_r'] if row['be_delta_r'] is not None else '-'):>7} "
            f"{str(row['dsr_probability'] if row['dsr_probability'] is not None else '-'):>7}"
        )
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
