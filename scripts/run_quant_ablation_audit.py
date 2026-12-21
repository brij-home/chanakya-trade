"""scripts/run_quant_ablation_audit.py — Honest Parallel Futures, Spot & Option-Tape Ablation Audit.

Evaluates registered DETECTOR_FAMILIES across REAL stored Parquet warehouse/lake bars:
  - Strictly excludes dead/zero-volume flat bars (`V == 0` or `high == low`).
  - Applies volatility risk floor (`max(risk_mult * ATR14, min_risk_pct * close)`).
  - Maps spot signals onto matched expired option timestamps (never signals raw decaying CE/PE).
  - Deduplicates correlated index trades by `(session_date, direction)` when requested.
  - Reports Gross R, Cost R, Net R, Cost-Aware BE A/B, Bailey-LdP DSR-L (2014),
    LdP-Porcu DSR-LS (2026), eigenvalue effective trials N_eff, MinTRL, and CPCV/PBO.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config.encoding import fix_windows_console  # noqa: E402

fix_windows_console()

from analysis.technical import atr_array  # noqa: E402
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
from engine.statistical_governance import (  # noqa: E402
    compute_deflated_sharpe_ratio,
    compute_effective_num_trials,
)
from market.instruments import get_fno_lot_size  # noqa: E402

DEFAULT_AUDIT_SYMBOLS = ("NIFTY26DECFUT", "BANKNIFTY26DECFUT")


def _filter_liquid_bars(df: pd.DataFrame, *, require_volume: bool = True) -> pd.DataFrame:
    """Keep strictly active intraday session bars (09:15-15:25 IST) excluding flat dead bars."""
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if isinstance(out.index, pd.DatetimeIndex):
        out = out.between_time("09:15", "15:25")
    if require_volume and "volume" in out.columns and float(out["volume"].sum()) > 0:
        out = out[out["volume"] > 0]
    if {"high", "low"}.issubset(out.columns):
        out = out[out["high"] > out["low"]]
    return out


def _build_risk_series(df: pd.DataFrame, *, risk_mult: float, min_risk_pct: float) -> pd.Series:
    h = df["high"].to_numpy(dtype=np.float64)
    l = df["low"].to_numpy(dtype=np.float64)
    c = df["close"].to_numpy(dtype=np.float64)
    atr = atr_array(h, l, c, period=14, smoothing="wilder", min_periods=1)
    r_arr = np.maximum(atr * float(risk_mult), c * float(min_risk_pct))
    return pd.Series(r_arr, index=df.index, dtype=np.float64)


def _eval_family(
    fam_name: str,
    fam_fn: Any,
    bars_by_sym: dict[str, pd.DataFrame],
    *,
    horizon_bars: int,
    pt_r: float,
    sl_r: float,
    risk_mult: float,
    min_risk_pct: float,
    segment: str,
    slippage_bps: float,
    n_families: int,
    eod_exit: bool,
    dedup_by_date: bool,
    require_volume: bool,
    option_bars_by_sym: dict[str, pd.DataFrame] | None = None,
) -> tuple[dict[str, Any], list[float], dict[Any, float]]:
    gross_r_all: list[float] = []
    cost_r_all: list[float] = []
    all_r: list[float] = []
    all_r_be: list[float] = []
    dated_rows: list[tuple[Any, str, float, float, float]] = []
    daily_pnl_map: dict[Any, float] = {}
    per_sym_oos: list[float] = []
    best_stage_votes: dict[str, int] = {}
    verdict_votes: dict[str, int] = {}
    total_trades = 0
    total_entries = 0

    for sym, df in bars_by_sym.items():
        eff_qty = int(get_fno_lot_size(sym) or 1)
        eff_exch = "BFO" if any(k in sym for k in ("SENSEX", "BANKEX")) else "NFO"
        risk_s = _build_risk_series(df, risk_mult=risk_mult, min_risk_pct=min_risk_pct)
        opt_df = (option_bars_by_sym or {}).get(sym)
        opt_ts = (
            opt_df.index.to_numpy(dtype="datetime64[ns]").view("int64")
            if (
                opt_df is not None
                and not opt_df.empty
                and isinstance(opt_df.index, pd.DatetimeIndex)
            )
            else None
        )
        df_ts = (
            df.index.to_numpy(dtype="datetime64[ns]").view("int64")
            if isinstance(df.index, pd.DatetimeIndex)
            else None
        )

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
            if not delayed_idx:
                continue

            # Map underlying spot signals onto matched option contract timestamps when provided
            if opt_df is not None and opt_ts is not None and df_ts is not None:
                mapped_idx = sorted(
                    {
                        int(np.searchsorted(opt_ts, int(df_ts[si]), side="left"))
                        for si in delayed_idx
                    }
                )
                mapped_idx = [oi for oi in mapped_idx if 0 <= oi < len(opt_df) - 1]
                eval_df = opt_df
                eval_dir = "BULLISH"
                eval_risk = _build_risk_series(
                    opt_df, risk_mult=risk_mult, min_risk_pct=max(min_risk_pct, 0.05)
                )
                eval_seg = "OPTIONS"
            else:
                mapped_idx = delayed_idx
                eval_df = df
                eval_dir = direction
                eval_risk = risk_s
                eval_seg = segment

            tb_base = evaluate_triple_barrier_outcomes(
                eval_df,
                mapped_idx,
                direction=eval_dir,
                horizon_bars=horizon_bars,
                pt_r=pt_r,
                sl_r=sl_r,
                risk_series=eval_risk,
                segment=eval_seg,
                slippage_bps=slippage_bps,
                quantity=eff_qty,
                exchange=eff_exch,
                skip_dead_bars=require_volume,
                min_risk_pct=min_risk_pct,
                eod_exit=eod_exit,
            )
            has_dt = isinstance(eval_df.index, pd.DatetimeIndex)
            for oc in tb_base.get("outcomes") or []:
                if not isinstance(oc, dict) or oc.get("net_r") is None:
                    continue
                nr = float(oc["net_r"])
                gr = float(oc.get("gross_r", nr))
                cr = float(oc.get("cost_r", gr - nr))
                all_r.append(nr)
                gross_r_all.append(gr)
                cost_r_all.append(cr)
                if has_dt:
                    d_key = eval_df.index[int(oc["entry_idx"])].date()
                    dated_rows.append((d_key, direction, gr, cr, nr))
                    daily_pnl_map[d_key] = daily_pnl_map.get(d_key, 0.0) + nr
            total_trades += int(tb_base.get("trades") or 0)

            tb_be = evaluate_triple_barrier_outcomes(
                eval_df,
                mapped_idx,
                direction=eval_dir,
                horizon_bars=horizon_bars,
                pt_r=pt_r,
                sl_r=sl_r,
                risk_series=eval_risk,
                segment=eval_seg,
                slippage_bps=slippage_bps,
                quantity=eff_qty,
                breakeven_trigger_r=1.5,
                cost_aware_be=True,
                exchange=eff_exch,
                skip_dead_bars=require_volume,
                min_risk_pct=min_risk_pct,
                eod_exit=eod_exit,
            )
            for oc in tb_be.get("outcomes") or []:
                if isinstance(oc, dict) and oc.get("net_r") is not None:
                    all_r_be.append(float(oc["net_r"]))

            if opt_df is None:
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

    if dedup_by_date and dated_rows:
        rdf = pd.DataFrame(dated_rows, columns=["date", "dir", "gross_r", "cost_r", "net_r"])
        grp = rdf.groupby(["date", "dir"], as_index=False)[["gross_r", "cost_r", "net_r"]].mean()
        eval_net_r = grp["net_r"].to_numpy(dtype=float).tolist()
        eval_gross_r = grp["gross_r"].to_numpy(dtype=float).tolist()
        eval_cost_r = grp["cost_r"].to_numpy(dtype=float).tolist()
    else:
        eval_net_r = all_r
        eval_gross_r = gross_r_all
        eval_cost_r = cost_r_all

    dsr_res = compute_deflated_sharpe_ratio(eval_net_r, n_trials=n_families, min_obs=30)
    mean_gross_r = round(sum(eval_gross_r) / len(eval_gross_r), 4) if eval_gross_r else None
    mean_cost_r = round(sum(eval_cost_r) / len(eval_cost_r), 4) if eval_cost_r else None
    mean_net_r = round(sum(eval_net_r) / len(eval_net_r), 4) if eval_net_r else None
    mean_be_r = round(sum(all_r_be) / len(all_r_be), 4) if all_r_be else None
    win_rate_pct = (
        round(100.0 * sum(1 for x in eval_net_r if x > 0) / len(eval_net_r), 2)
        if eval_net_r
        else None
    )
    mean_oos_r = round(sum(per_sym_oos) / len(per_sym_oos), 4) if per_sym_oos else None

    row = {
        "family": fam_name,
        "signals": total_entries,
        "non_overlapping_trades": total_trades,
        "eval_observations": len(eval_net_r),
        "dedup_by_date": bool(dedup_by_date),
        "pooled_win_rate_pct": win_rate_pct,
        "gross_expectancy_r": mean_gross_r,
        "cost_expectancy_r": mean_cost_r,
        "pooled_net_expectancy_r": mean_net_r,
        "pooled_cost_be_net_r": mean_be_r,
        "be_delta_r": (
            round(mean_be_r - (sum(all_r) / len(all_r)), 4)
            if (mean_be_r is not None and all_r)
            else None
        ),
        "mean_ablation_heldout_r": mean_oos_r,
        "dsr_probability": dsr_res.dsr_probability,
        "dsr_ls_probability": dsr_res.dsr_ls_probability,
        "min_trl": dsr_res.min_trl,
        "dsr_passes_p05": dsr_res.passes_p05,
        "dsr_status": dsr_res.status,
        "verdict_votes": verdict_votes,
        "recommended_stages": best_stage_votes,
    }
    return row, eval_net_r, daily_pnl_map


def discover_expired_option_contracts(
    *,
    interval: str = "5m",
    root_prefix: str = "",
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
    risk_mult: float = 1.8,
    min_risk_pct: float = 0.0018,
    segment: str = "FUTURES",
    slippage_bps: float = 1.5,
    eod_exit: bool = False,
    dedup_by_date: bool = True,
    max_workers: int = 4,
    provenance: str = "OFF-MARKET/WAREHOUSE",
    option_bars_by_sym: dict[str, pd.DataFrame] | None = None,
) -> dict[str, Any]:
    """Run parallel honest Stage 0->3 ablation + CPCV/PBO + DSR-L/DSR-LS + N_eff over warehouse bars."""
    hw = HistoricalWarehouse()
    req_vol = str(segment).upper() in ("FUTURES", "FUT", "OPTIONS", "OPT", "FNO")
    bars_by_sym: dict[str, pd.DataFrame] = {}
    vol_check: dict[str, bool] = {}
    for sym in symbols:
        df = hw.load_bars(sym, interval)
        if df is not None and not df.empty and len(df) >= 120:
            clean = _filter_liquid_bars(df, require_volume=req_vol)
            sub = clean.tail(tail_bars).copy() if tail_bars > 0 else clean
            if len(sub) >= 80:
                bars_by_sym[sym] = sub
                vol_check[sym] = "volume" in sub.columns and float(sub["volume"].sum()) > 0

    n_families = len(DETECTOR_FAMILIES)
    family_rows: list[dict[str, Any]] = []
    cpcv_matrix: list[list[float]] = []
    daily_by_fam: dict[str, dict[Any, float]] = {}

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
                risk_mult=risk_mult,
                min_risk_pct=min_risk_pct,
                segment=segment,
                slippage_bps=slippage_bps,
                n_families=n_families,
                eod_exit=eod_exit,
                dedup_by_date=dedup_by_date,
                require_volume=req_vol,
                option_bars_by_sym=option_bars_by_sym,
            ): fam_name
            for fam_name, fam_fn in DETECTOR_FAMILIES.items()
        }
        for fut in concurrent.futures.as_completed(futs):
            row, eval_r, d_map = fut.result()
            family_rows.append(row)
            if len(eval_r) >= 24:
                cpcv_matrix.append(eval_r)
            if d_map:
                daily_by_fam[row["family"]] = d_map
            print(
                f"[ablation-audit] {row['family']:<26} n={row['eval_observations']:<4} "
                f"gross={row['gross_expectancy_r']} cost={row['cost_expectancy_r']} "
                f"net={row['pooled_net_expectancy_r']} dsr_l={row['dsr_probability']} "
                f"dsr_ls={row['dsr_ls_probability']}",
                flush=True,
            )

    # Compute eigenvalue-clustered effective trial count N_eff and empirical SR variance
    n_eff = float(n_families)
    sr_trials_std: float | None = None
    if len(daily_by_fam) >= 2:
        mat_df = pd.DataFrame({k: pd.Series(v) for k, v in daily_by_fam.items()}).fillna(0.0)
        if len(mat_df) >= 5:
            n_eff = compute_effective_num_trials(mat_df.to_numpy().T)
            sr_list = []
            for col in mat_df.columns:
                vals = mat_df[col].to_numpy(dtype=float)
                sd = float(np.std(vals, ddof=1))
                if sd > 1e-9:
                    sr_list.append(float(np.mean(vals)) / sd)
            if len(sr_list) >= 2:
                sr_trials_std = float(np.std(sr_list, ddof=1))

    for row in family_rows:
        d_map = daily_by_fam.get(row["family"])
        if d_map and len(d_map) >= 30:
            r_neff = compute_deflated_sharpe_ratio(
                list(d_map.values()),
                n_trials=n_eff,
                sr_trials_std=sr_trials_std,
                min_obs=30,
            )
            row["n_eff_dsr_l"] = r_neff.dsr_probability
            row["n_eff_dsr_ls"] = r_neff.dsr_ls_probability
            row["n_eff_min_trl"] = r_neff.min_trl
        else:
            row["n_eff_dsr_l"] = None
            row["n_eff_dsr_ls"] = None
            row["n_eff_min_trl"] = None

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
        "risk_mult": risk_mult,
        "min_risk_pct": min_risk_pct,
        "pt_r": pt_r,
        "sl_r": sl_r,
        "horizon_bars": horizon_bars,
        "eod_exit": eod_exit,
        "dedup_by_date": dedup_by_date,
        "symbols_loaded": {sym: len(df) for sym, df in bars_by_sym.items()},
        "symbol_has_volume": vol_check,
        "families_tested": n_families,
        "n_eff_trials": n_eff,
        "cpcv_pbo": cpcv_summary,
        "scorecard": family_rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="ChanakyaTrade Honest Warehouse Ablation Audit")
    parser.add_argument("--interval", default="5m")
    parser.add_argument("--segment", default="FUTURES")
    parser.add_argument("--symbols", default="NIFTY26DECFUT,BANKNIFTY26DECFUT")
    parser.add_argument("--tail-bars", type=int, default=1200)
    parser.add_argument("--slippage-bps", type=float, default=1.5)
    parser.add_argument("--risk-mult", type=float, default=1.8)
    parser.add_argument("--min-risk-pct", type=float, default=0.0018)
    parser.add_argument("--pt-r", type=float, default=2.5)
    parser.add_argument("--sl-r", type=float, default=1.0)
    parser.add_argument("--horizon-bars", type=int, default=18)
    parser.add_argument("--eod-exit", action="store_true")
    parser.add_argument("--no-dedup", action="store_true")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    syms = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip())
    report = run_warehouse_ablation_audit(
        symbols=syms,
        interval=args.interval,
        tail_bars=args.tail_bars,
        horizon_bars=args.horizon_bars,
        pt_r=args.pt_r,
        sl_r=args.sl_r,
        risk_mult=args.risk_mult,
        min_risk_pct=args.min_risk_pct,
        segment=args.segment,
        slippage_bps=args.slippage_bps,
        eod_exit=bool(args.eod_exit),
        dedup_by_date=not bool(args.no_dedup),
        max_workers=args.workers,
    )
    print(f"Provenance: {report['provenance']} | N_eff={report['n_eff_trials']}")
    print(f"Loaded: {report['symbols_loaded']} vol={report['symbol_has_volume']}")
    print(f"CPCV PBO Summary: {report['cpcv_pbo']}")
    print(
        f"{'FAMILY':<26} {'N':>4} {'WR%':>5} {'GROSS':>7} {'COST':>6} {'NET_R':>7} "
        f"{'DSR_L':>6} {'DSR_LS':>6} {'NEFF_L':>6}"
    )
    for row in report["scorecard"]:
        print(
            f"{row['family']:<26} "
            f"{row['eval_observations']:>4} "
            f"{str(row['pooled_win_rate_pct'] or '-'):>5} "
            f"{str(row['gross_expectancy_r'] if row['gross_expectancy_r'] is not None else '-'):>7} "
            f"{str(row['cost_expectancy_r'] if row['cost_expectancy_r'] is not None else '-'):>6} "
            f"{str(row['pooled_net_expectancy_r'] if row['pooled_net_expectancy_r'] is not None else '-'):>7} "
            f"{str(row['dsr_probability'] if row['dsr_probability'] is not None else '-'):>6} "
            f"{str(row['dsr_ls_probability'] if row['dsr_ls_probability'] is not None else '-'):>6} "
            f"{str(row['n_eff_dsr_l'] if row['n_eff_dsr_l'] is not None else '-'):>6}"
        )
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
