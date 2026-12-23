"""
engine/smt_paired_benchmark.py
──────────────────────────────
Strictly Causal Paired Sibling-Bar Walk-Forward Evaluator for SMT_SWEEP.

Replaces single-symbol proxy approximations (`FAILED_SWEEP_REVERSAL`) with an exact
inter-index paired test:
  - Aligns primary (e.g. NIFTY) and sibling (e.g. BANKNIFTY) strictly on shared timestamps.
  - Evaluates liquidity sweeps on bar `t-1` reclaimed on bar `t` ONLY when sibling fails
    to confirm (zero look-ahead; entry delayed to `t+delay_bars` open).
  - Applies explicit stop-loss and target exits inside `[entry, entry + max_hold_bars]`.
  - Deducts statutory slippage + basis-point friction without fabricating prices or wins.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class PairedSMTWalkForwardResult:
    provenance: str
    primary_symbol: str
    sibling_symbol: str
    aligned_bars: int
    trades: int
    wins: int
    losses: int
    flats: int
    win_rate_pct: float
    avg_win_r: float
    avg_loss_r: float
    payoff_ratio: float
    gross_expectancy_r: float
    net_expectancy_r: float
    slippage_bps_roundtrip: float
    status: str  # "OK" | "INSUFFICIENT_DATA"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_paired_smt_walkforward(
    primary_bars: pd.DataFrame,
    sibling_bars: pd.DataFrame,
    *,
    primary_symbol: str = "NIFTY",
    sibling_symbol: str = "BANKNIFTY",
    lookback: int = 20,
    min_wick_ratio: float = 0.28,
    rr_target: float = 2.0,
    max_hold_bars: int = 12,
    delay_bars: int = 1,
    slippage_bps_roundtrip: float = 16.0,
    scratch_band_r: float = 0.15,
) -> PairedSMTWalkForwardResult:
    """Run a strictly causal paired sibling-bar walk-forward evaluation for SMT_SWEEP."""
    if primary_bars is None or sibling_bars is None or primary_bars.empty or sibling_bars.empty:
        return PairedSMTWalkForwardResult(
            provenance="RESEARCH_ONLY_PAIRED_WALK_FORWARD",
            primary_symbol=primary_symbol,
            sibling_symbol=sibling_symbol,
            aligned_bars=0,
            trades=0,
            wins=0,
            losses=0,
            flats=0,
            win_rate_pct=0.0,
            avg_win_r=0.0,
            avg_loss_r=0.0,
            payoff_ratio=0.0,
            gross_expectancy_r=0.0,
            net_expectancy_r=0.0,
            slippage_bps_roundtrip=slippage_bps_roundtrip,
            status="INSUFFICIENT_DATA",
        )

    p = primary_bars.rename(columns={c: c.lower() for c in primary_bars.columns})
    s = sibling_bars.rename(columns={c: c.lower() for c in sibling_bars.columns})
    common_idx = p.index.intersection(s.index).sort_values()
    if len(common_idx) < lookback + max_hold_bars + delay_bars + 2:
        return PairedSMTWalkForwardResult(
            provenance="RESEARCH_ONLY_PAIRED_WALK_FORWARD",
            primary_symbol=primary_symbol,
            sibling_symbol=sibling_symbol,
            aligned_bars=len(common_idx),
            trades=0,
            wins=0,
            losses=0,
            flats=0,
            win_rate_pct=0.0,
            avg_win_r=0.0,
            avg_loss_r=0.0,
            payoff_ratio=0.0,
            gross_expectancy_r=0.0,
            net_expectancy_r=0.0,
            slippage_bps_roundtrip=slippage_bps_roundtrip,
            status="INSUFFICIENT_DATA",
        )

    p = p.loc[common_idx]
    s = s.loc[common_idx]
    po = p["open"].to_numpy(dtype=np.float64)
    ph = p["high"].to_numpy(dtype=np.float64)
    pl = p["low"].to_numpy(dtype=np.float64)
    pc = p["close"].to_numpy(dtype=np.float64)
    sh = s["high"].to_numpy(dtype=np.float64)
    sl = s["low"].to_numpy(dtype=np.float64)

    gross_rs: list[float] = []
    net_rs: list[float] = []
    n = len(common_idx)
    last_exit = -1

    for i in range(lookback, n - max_hold_bars - delay_bars - 1):
        if i <= last_exit:
            continue

        p_prev_lo = float(np.min(pl[i - lookback : i]))
        p_prev_hi = float(np.max(ph[i - lookback : i]))
        s_prev_lo = float(np.min(sl[i - lookback : i]))
        s_prev_hi = float(np.max(sh[i - lookback : i]))

        rng = max(1e-6, ph[i] - pl[i])
        l_wick = (min(po[i], pc[i]) - pl[i]) / rng
        u_wick = (ph[i] - max(po[i], pc[i])) / rng

        # Bullish SMT spring: primary sweeps prior low & reclaims; sibling holds higher low
        bull_smt = (
            (pl[i] < p_prev_lo)
            and (pc[i] > p_prev_lo)
            and (l_wick >= min_wick_ratio)
            and (sl[i] > s_prev_lo)
        )
        # Bearish SMT upthrust: primary sweeps prior high & closes below; sibling fails to break high
        bear_smt = (
            (ph[i] > p_prev_hi)
            and (pc[i] < p_prev_hi)
            and (u_wick >= min_wick_ratio)
            and (sh[i] < s_prev_hi)
        )

        if not bull_smt and not bear_smt:
            continue

        entry_i = i + delay_bars
        entry_px = float(po[entry_i])
        if entry_px <= 0:
            continue

        if bull_smt:
            stop_px = float(pl[i])
            risk = entry_px - stop_px
            if risk <= 0:
                continue
            target_px = entry_px + rr_target * risk
            exit_px = float(pc[entry_i + max_hold_bars])
            last_exit = entry_i + max_hold_bars
            for j in range(entry_i, entry_i + max_hold_bars + 1):
                if pl[j] <= stop_px:
                    exit_px = stop_px
                    last_exit = j
                    break
                if ph[j] >= target_px:
                    exit_px = target_px
                    last_exit = j
                    break
            g_r = (exit_px - entry_px) / risk
        else:
            stop_px = float(ph[i])
            risk = stop_px - entry_px
            if risk <= 0:
                continue
            target_px = entry_px - rr_target * risk
            exit_px = float(pc[entry_i + max_hold_bars])
            last_exit = entry_i + max_hold_bars
            for j in range(entry_i, entry_i + max_hold_bars + 1):
                if ph[j] >= stop_px:
                    exit_px = stop_px
                    last_exit = j
                    break
                if pl[j] <= target_px:
                    exit_px = target_px
                    last_exit = j
                    break
            g_r = (entry_px - exit_px) / risk

        cost_pts = entry_px * (slippage_bps_roundtrip / 10000.0)
        n_r = g_r - (cost_pts / risk)
        gross_rs.append(float(g_r))
        net_rs.append(float(n_r))

    if not net_rs:
        return PairedSMTWalkForwardResult(
            provenance="RESEARCH_ONLY_PAIRED_WALK_FORWARD",
            primary_symbol=primary_symbol,
            sibling_symbol=sibling_symbol,
            aligned_bars=n,
            trades=0,
            wins=0,
            losses=0,
            flats=0,
            win_rate_pct=0.0,
            avg_win_r=0.0,
            avg_loss_r=0.0,
            payoff_ratio=0.0,
            gross_expectancy_r=0.0,
            net_expectancy_r=0.0,
            slippage_bps_roundtrip=slippage_bps_roundtrip,
            status="OK",
        )

    wins = [r for r in net_rs if r > scratch_band_r]
    losses = [r for r in net_rs if r < -scratch_band_r]
    flats = len(net_rs) - len(wins) - len(losses)
    aw = float(np.mean(wins)) if wins else 0.0
    al = float(np.mean(losses)) if losses else 0.0
    pr = (aw / abs(al)) if (wins and losses and al != 0.0) else 0.0
    wr = (len(wins) / max(1, len(wins) + len(losses))) * 100.0

    return PairedSMTWalkForwardResult(
        provenance="RESEARCH_ONLY_PAIRED_WALK_FORWARD",
        primary_symbol=primary_symbol,
        sibling_symbol=sibling_symbol,
        aligned_bars=n,
        trades=len(net_rs),
        wins=len(wins),
        losses=len(losses),
        flats=flats,
        win_rate_pct=round(wr, 2),
        avg_win_r=round(aw, 3),
        avg_loss_r=round(al, 3),
        payoff_ratio=round(pr, 2),
        gross_expectancy_r=round(float(np.mean(gross_rs)), 4),
        net_expectancy_r=round(float(np.mean(net_rs)), 4),
        slippage_bps_roundtrip=slippage_bps_roundtrip,
        status="OK",
    )
