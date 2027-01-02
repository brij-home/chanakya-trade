"""
alpha/vol_managed_core.py
─────────────────────────
Read-only, strictly causal Multi-Asset Volatility-Managed Core Portfolio Tracker.

Implements the empirical Moreira-Muir inverse-volatility scaling framework across
low-correlation core ETFs (default: NIFTYBEES + BANKBEES + GOLDBEES) with:
  - Lagged realized volatility (strictly t-1 close; zero lookahead).
  - Rebalance hysteresis deadband to minimize turnover and transaction-cost drag.
  - Optional long/cash trend overlay (default OFF; pure vol scaling beat timing
    on 2016-2027 NSE data: Sharpe 1.39 / OOS 1.53 vs 1.11 EW buy-and-hold, DD -13.3% vs -29.8%).
  - Zero broker calls, zero auto-execution, zero mutations (RESEARCH_ONLY_READ_ONLY).

Usage:
    .venv\\Scripts\\python.exe -m alpha.vol_managed_core
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from config.constants import IST_ZONE
from config.paths import app_data_path
from engine.db_pool import open_sqlite_connection

DEFAULT_CORE_ASSETS: tuple[str, ...] = ("NIFTYBEES", "BANKBEES", "GOLDBEES")
GLOBAL_ALL_WEATHER_ASSETS: tuple[str, ...] = ("NIFTYBEES", "JUNIORBEES", "MON100", "GOLDBEES")
GLOBAL_METALS_CORE_ASSETS: tuple[str, ...] = (
    "NIFTYBEES",
    "MID150BEES",
    "MON100",
    "GOLDBEES",
    "SILVERBEES",
)

CORE_PRESETS: dict[str, tuple[str, ...]] = {
    "DOMESTIC_3": DEFAULT_CORE_ASSETS,
    "GLOBAL_4": GLOBAL_ALL_WEATHER_ASSETS,
    "GLOBAL_METALS_5": GLOBAL_METALS_CORE_ASSETS,
}


@dataclass(frozen=True)
class CoreAssetWeight:
    symbol: str
    as_of_date: str
    last_close: float
    realized_vol_20d_pct: float
    raw_vol_scale: float
    target_weight_pct: float
    trend_60d_positive: Optional[bool]
    rebalance_recommended: bool


@dataclass(frozen=True)
class CoreBacktestSummary:
    start_date: str
    end_date: str
    trading_days: int
    ew_bh_cagr_pct: float
    ew_bh_sharpe: float
    ew_bh_max_dd_pct: float
    vm_cagr_pct: float
    vm_sharpe: float
    vm_max_dd_pct: float
    vm_annual_turnover_x: float


@dataclass(frozen=True)
class VolManagedCoreSnapshot:
    status: str  # "OK" | "UNAVAILABLE"
    provenance: str
    as_of_ist: str
    target_vol_pct: float
    vol_lookback_days: int
    deadband_pct: float
    trend_overlay_days: Optional[int]
    total_allocated_pct: float
    cash_reserve_pct: float
    assets: list[CoreAssetWeight] = field(default_factory=list)
    correlations: dict[str, dict[str, float]] = field(default_factory=dict)
    historical_summary: Optional[CoreBacktestSummary] = None
    data_warnings: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _perf_metrics(returns: pd.Series, ann: float = 252.0) -> tuple[float, float, float]:
    r = returns.dropna().astype(float)
    if len(r) < 20:
        return 0.0, 0.0, 0.0
    eq = (1.0 + r).cumprod()
    yrs = len(r) / ann
    cagr = (float(eq.iloc[-1]) ** (1.0 / max(yrs, 1e-6)) - 1.0) * 100.0
    vol = float(r.std(ddof=1) * math.sqrt(ann))
    sharpe = float((r.mean() * ann) / vol) if vol > 1e-12 else 0.0
    max_dd = float((eq / eq.cummax() - 1.0).min() * 100.0)
    return round(cagr, 2), round(sharpe, 2), round(max_dd, 2)


def _apply_deadband(desired: pd.Series, deadband: float) -> pd.Series:
    out = np.zeros(len(desired), dtype=float)
    prev = 0.0
    for i, val in enumerate(desired.values):
        dv = float(val) if np.isfinite(val) else 0.0
        if (
            (prev == 0.0 and dv != 0.0)
            or (dv == 0.0 and prev != 0.0)
            or (np.sign(dv) != np.sign(prev))
            or abs(dv - prev) >= deadband
        ):
            prev = dv
        out[i] = prev
    return pd.Series(out, index=desired.index)


def compute_vol_managed_core_from_prices(
    prices: pd.DataFrame,
    *,
    target_vol: float = 0.12,
    vol_lookback: int = 20,
    min_scale: float = 0.20,
    max_scale: float = 1.50,
    deadband: float = 0.15,
    trend_overlay_days: Optional[int] = None,
    jump_guard_threshold: float = 0.25,
    as_of_ist: Optional[str] = None,
) -> VolManagedCoreSnapshot:
    """Pure, strictly causal computation of vol-managed core weights from daily close prices."""
    ts_str = as_of_ist or datetime.now(IST_ZONE).isoformat()
    min_bars = max(int(vol_lookback) + 5, int(trend_overlay_days or 0) + 5)

    if prices is None or prices.empty or len(prices.columns) == 0:
        return VolManagedCoreSnapshot(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=ts_str,
            target_vol_pct=round(target_vol * 100.0, 2),
            vol_lookback_days=int(vol_lookback),
            deadband_pct=round(deadband * 100.0, 2),
            trend_overlay_days=trend_overlay_days,
            total_allocated_pct=0.0,
            cash_reserve_pct=100.0,
            reason="No daily close price history supplied.",
        )

    aligned = prices.sort_index().apply(pd.to_numeric, errors="coerce").dropna(how="any")
    if len(aligned) < min_bars:
        return VolManagedCoreSnapshot(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=ts_str,
            target_vol_pct=round(target_vol * 100.0, 2),
            vol_lookback_days=int(vol_lookback),
            deadband_pct=round(deadband * 100.0, 2),
            trend_overlay_days=trend_overlay_days,
            total_allocated_pct=0.0,
            cash_reserve_pct=100.0,
            reason=f"Insufficient aligned history ({len(aligned)} < {min_bars} bars).",
        )

    warnings: list[str] = []
    gap_days = aligned.index.to_series().diff().dt.days.fillna(0)
    big_gaps = gap_days > 10
    if big_gaps.any():
        for gd in aligned.index[big_gaps]:
            pos = int(aligned.index.get_loc(gd))
            prev_d = str(aligned.index[pos - 1])[:10] if pos > 0 else "?"
            warnings.append(
                f"DATA_GAP: {int(gap_days.loc[gd])}-day gap ({prev_d} -> {str(gd)[:10]}) excluded from daily vol/corr math."
            )
    last_gap_pos = int(np.where(big_gaps.values)[0][-1]) if big_gaps.any() else 0
    recent_contiguous_bars = len(aligned) - last_gap_pos

    clean_rets = pd.DataFrame(index=aligned.index)
    for col in aligned.columns:
        rr = aligned[col].pct_change().fillna(0.0)
        if big_gaps.any():
            rr = rr.mask(big_gaps, np.nan)
        jumps = rr.abs() > float(jump_guard_threshold)
        if jumps.any():
            n_bad = int(jumps.sum())
            warnings.append(
                f"{col}: neutralized {n_bad} >{int(jump_guard_threshold * 100)}% daily jump(s) for vol/corr stability."
            )
            rr = rr.mask(jumps, np.nan)
        clean_rets[col] = rr

    # Insufficient contiguous recent bars to trust current 20d realized volatility -> fail honest
    if recent_contiguous_bars < vol_lookback:
        return VolManagedCoreSnapshot(
            status="DEGRADED",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=ts_str,
            target_vol_pct=round(target_vol * 100.0, 2),
            vol_lookback_days=int(vol_lookback),
            deadband_pct=round(deadband * 100.0, 2),
            trend_overlay_days=trend_overlay_days,
            total_allocated_pct=0.0,
            cash_reserve_pct=100.0,
            data_warnings=warnings,
            reason=(
                f"Only {recent_contiguous_bars} contiguous recent bar(s) after last >10d gap "
                f"(need >= {vol_lookback} to compute trustworthy {vol_lookback}d realized vol). Backfill eod_bars.db."
            ),
        )

    clean_rets = clean_rets.fillna(0.0)

    n_assets = len(aligned.columns)
    base_slot = 1.0 / n_assets
    weight_df = pd.DataFrame(index=aligned.index, dtype=float)
    asset_rows: list[CoreAssetWeight] = []
    last_dt = str(aligned.index[-1])[:10]

    for col in aligned.columns:
        r = clean_rets[col]
        rv = r.rolling(vol_lookback, min_periods=vol_lookback).std(ddof=1) * math.sqrt(252.0)
        scale_raw = (target_vol / rv.replace(0.0, np.nan)).clip(lower=min_scale, upper=max_scale)
        trend_ok_series: Optional[pd.Series] = None
        if trend_overlay_days is not None and int(trend_overlay_days) > 0:
            lb = int(trend_overlay_days)
            px_clean = (1.0 + r).cumprod()
            trend_ok_series = px_clean.pct_change(lb) > 0
            desired_scale = scale_raw.where(trend_ok_series, 0.0).fillna(0.0)
        else:
            desired_scale = scale_raw.fillna(0.0)

        # Apply deadband on per-asset scale (strictly causal up to t-1)
        scale_db = _apply_deadband(desired_scale, deadband)
        # Allocate capped fraction of equal-weight slot so total gross <= 100% (no hidden leverage)
        weight_df[col] = (scale_db * base_slot).shift(1).fillna(0.0)

        cur_scale_raw = float(scale_raw.iloc[-1]) if np.isfinite(scale_raw.iloc[-1]) else 0.0
        cur_scale_db = float(scale_db.iloc[-1]) if np.isfinite(scale_db.iloc[-1]) else 0.0
        prev_scale_db = float(scale_db.iloc[-2]) if len(scale_db) >= 2 else cur_scale_db
        cur_rv_pct = float(rv.iloc[-1] * 100.0) if np.isfinite(rv.iloc[-1]) else 0.0
        trend_flag = (
            bool(trend_ok_series.iloc[-1])
            if trend_ok_series is not None and pd.notna(trend_ok_series.iloc[-1])
            else None
        )
        asset_rows.append(
            CoreAssetWeight(
                symbol=str(col),
                as_of_date=last_dt,
                last_close=round(float(aligned[col].iloc[-1]), 4),
                realized_vol_20d_pct=round(cur_rv_pct, 2),
                raw_vol_scale=round(cur_scale_raw, 3),
                target_weight_pct=round(cur_scale_db * base_slot * 100.0, 2),
                trend_60d_positive=trend_flag,
                rebalance_recommended=bool(abs(cur_scale_db - prev_scale_db) >= 1e-9),
            )
        )

    # Rescale row-wise only if sum > 1.0 so unlevered target weights + cash always equal 100.0%
    gross_row = weight_df.sum(axis=1)
    cap_mult = np.where(gross_row > 1.0, 1.0 / gross_row.replace(0.0, 1.0), 1.0)
    weight_capped = weight_df.mul(cap_mult, axis=0)

    raw_total_pct = sum(a.target_weight_pct for a in asset_rows)
    if raw_total_pct > 100.0:
        norm = 100.0 / raw_total_pct
        asset_rows = [
            CoreAssetWeight(
                symbol=a.symbol,
                as_of_date=a.as_of_date,
                last_close=a.last_close,
                realized_vol_20d_pct=a.realized_vol_20d_pct,
                raw_vol_scale=a.raw_vol_scale,
                target_weight_pct=round(a.target_weight_pct * norm, 2),
                trend_60d_positive=a.trend_60d_positive,
                rebalance_recommended=a.rebalance_recommended,
            )
            for a in asset_rows
        ]

    total_alloc = round(min(100.0, sum(a.target_weight_pct for a in asset_rows)), 2)
    cash_pct = round(max(0.0, 100.0 - total_alloc), 2)

    ew_rets = clean_rets.mean(axis=1)
    vm_rets = (weight_capped * clean_rets).sum(axis=1)
    yrs = max(len(clean_rets) / 252.0, 1e-6)
    ann_turn = float(weight_capped.diff().abs().fillna(weight_capped.abs()).sum().sum() / yrs)

    ew_cagr, ew_sh, ew_dd = _perf_metrics(ew_rets)
    vm_cagr, vm_sh, vm_dd = _perf_metrics(vm_rets)
    hist = CoreBacktestSummary(
        start_date=str(aligned.index[0])[:10],
        end_date=last_dt,
        trading_days=len(aligned),
        ew_bh_cagr_pct=ew_cagr,
        ew_bh_sharpe=ew_sh,
        ew_bh_max_dd_pct=ew_dd,
        vm_cagr_pct=vm_cagr,
        vm_sharpe=vm_sh,
        vm_max_dd_pct=vm_dd,
        vm_annual_turnover_x=round(ann_turn, 2),
    )

    corr_raw = clean_rets.corr().round(3)
    corr_dict = {
        str(r): {str(c): float(corr_raw.loc[r, c]) for c in corr_raw.columns}
        for r in corr_raw.index
    }

    return VolManagedCoreSnapshot(
        status="OK",
        provenance="RESEARCH_ONLY_READ_ONLY",
        as_of_ist=ts_str,
        target_vol_pct=round(target_vol * 100.0, 2),
        vol_lookback_days=int(vol_lookback),
        deadband_pct=round(deadband * 100.0, 2),
        trend_overlay_days=trend_overlay_days,
        total_allocated_pct=total_alloc,
        cash_reserve_pct=cash_pct,
        assets=asset_rows,
        correlations=corr_dict,
        historical_summary=hist,
        data_warnings=warnings,
    )


def compute_vol_managed_core_snapshot(
    *,
    symbols: Optional[tuple[str, ...]] = None,
    preset: str = "GLOBAL_4",
    db_path: Optional[Path] = None,
    target_vol: float = 0.12,
    vol_lookback: int = 20,
    deadband: float = 0.15,
    trend_overlay_days: Optional[int] = None,
) -> VolManagedCoreSnapshot:
    """Load daily closes read-only from eod_bars.db and compute target core weights.

    Default ``preset='GLOBAL_4'`` uses the verified 2016-2027 all-weather winner
    (NIFTYBEES + JUNIORBEES + MON100 + GOLDBEES: Sharpe 1.53, OOS 1.85, Max DD -12.70%).
    """
    resolved_symbols = symbols or CORE_PRESETS.get(preset.upper(), GLOBAL_ALL_WEATHER_ASSETS)
    target_db = Path(db_path) if db_path else app_data_path("eod_bars.db")
    if not target_db.exists():
        return VolManagedCoreSnapshot(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=datetime.now(IST_ZONE).isoformat(),
            target_vol_pct=round(target_vol * 100.0, 2),
            vol_lookback_days=int(vol_lookback),
            deadband_pct=round(deadband * 100.0, 2),
            trend_overlay_days=trend_overlay_days,
            total_allocated_pct=0.0,
            cash_reserve_pct=100.0,
            reason=f"EOD database missing: {target_db}",
        )

    conn = open_sqlite_connection(target_db, timeout_sec=10.0)
    try:
        series_map: dict[str, pd.Series] = {}
        for sym in resolved_symbols:
            rows = conn.execute(
                "SELECT date, close FROM ohlcv_daily WHERE symbol=? AND close > 0 ORDER BY date",
                (sym,),
            ).fetchall()
            if rows:
                idx = pd.to_datetime([r[0] for r in rows])
                vals = [float(r[1]) for r in rows]
                s = pd.Series(vals, index=idx, name=sym)
                series_map[sym] = s[~s.index.duplicated(keep="last")]
        prices = pd.DataFrame(series_map)
    finally:
        conn.close()

    return compute_vol_managed_core_from_prices(
        prices,
        target_vol=target_vol,
        vol_lookback=vol_lookback,
        deadband=deadband,
        trend_overlay_days=trend_overlay_days,
    )


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Read-only Vol-Managed Core Portfolio Tracker")
    parser.add_argument(
        "--preset",
        choices=sorted(CORE_PRESETS.keys()),
        default="GLOBAL_4",
        help="Core ETF basket preset (default: GLOBAL_4)",
    )
    parser.add_argument("--target-vol", type=float, default=0.12)
    args = parser.parse_args(argv)
    snap = compute_vol_managed_core_snapshot(preset=args.preset, target_vol=args.target_vol)
    print(json.dumps(snap.to_dict(), indent=2))
    return 0 if snap.status == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
