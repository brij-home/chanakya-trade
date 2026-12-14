"""
engine/options_replay.py
────────────────────────
Research-only expired F&O replay loader and Purged Walk-Forward Triple-Barrier
evaluator (with exact Apr-2026 statutory charges + slippage).

Per docs/SAFETY_CONTRACTS.md:
- Expired option history supports research replay only; missing Greeks stay null.
- Never fabricates current constant-tenor IV rank or claims live alpha from backtests.
- Samples below minimum outcomes or one-sided winning samples stay UNCALIBRATED.
"""

from __future__ import annotations

from datetime import datetime, time as dtime
import logging
from pathlib import Path
import re
from typing import Any, Optional, Sequence

import numpy as np
import pandas as pd

from config.constants import (
    AblationStage,
    AblationVerdict,
    DataAvailabilityStatus,
    is_bullish_direction,
)
from engine.charges import calculate_transaction_charges

logger = logging.getLogger("engine.options_replay")

_OPTION_CONTRACT_SYMBOL_RE = re.compile(r"^(?:[A-Z]+[_:])?[A-Z0-9&-]+?\d+[A-Z0-9]*?(?:CE|PE)$")


def is_canonical_option_contract_symbol(symbol: str) -> bool:
    """Return True strictly for strike/expiry-qualified CE/PE option contracts (never spot equities like RELIANCE)."""
    clean = str(symbol or "").upper().strip()
    if not clean or len(clean) < 7:
        return False
    return bool(_OPTION_CONTRACT_SYMBOL_RE.match(clean))


def load_expired_option_bars(
    symbol: str,
    *,
    exchange: str = "NFO",
    interval: str = "5minute",
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    broker: Any = None,
) -> pd.DataFrame:
    """Fetch expired derivative bars via Fyers get_expired_fno_history without filling nulls."""
    brk = broker
    if brk is None:
        from brokers.session import get_data_broker

        brk = get_data_broker()

    if brk is None or not hasattr(brk, "get_expired_fno_history"):
        empty = pd.DataFrame()
        empty.attrs["provenance"] = "UNAVAILABLE"
        empty.attrs["constant_tenor_iv_available"] = False
        return empty

    rows = brk.get_expired_fno_history(
        symbol=symbol,
        exchange=exchange,
        interval=interval,
        from_date=from_date,
        to_date=to_date,
        include_oi=True,
        include_greeks=True,
    )
    if not rows:
        empty = pd.DataFrame()
        empty.attrs["provenance"] = "UNAVAILABLE"
        empty.attrs["constant_tenor_iv_available"] = False
        return empty

    df = pd.DataFrame(rows)
    if "date" in df.columns:
        df = df.sort_values("date").set_index("date")
    if isinstance(df.index, pd.DatetimeIndex) and df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    df.attrs["provenance"] = "RESEARCH_ONLY_EXPIRED_FNO"
    df.attrs["constant_tenor_iv_available"] = False
    return df


def load_warehouse_option_bars_batch(
    underlyings: Sequence[str],
    *,
    tick_warehouse: Any = None,
    historical_warehouse: Any = None,
    interval: str = "5min",
    min_bars: int = 30,
) -> dict[str, pd.DataFrame]:
    """Single-pass batch option tape loader across multiple underlyings (avoids repeated dir walks)."""
    targets = [str(u or "").upper().strip() for u in underlyings if str(u or "").strip()]
    results: dict[str, pd.DataFrame] = {}
    if not targets:
        return results

    def _empty_df() -> pd.DataFrame:
        e = pd.DataFrame()
        e.attrs["provenance"] = "UNAVAILABLE"
        e.attrs["constant_tenor_iv_available"] = False
        return e

    def _finalize_bars(cand: str, ticks_df: pd.DataFrame) -> Optional[pd.DataFrame]:
        if ticks_df is None or len(ticks_df) < min_bars or "ltp" not in ticks_df.columns:
            return None
        if "timestamp" not in ticks_df.columns:
            return None
        t_idx = pd.to_datetime(ticks_df["timestamp"], unit="ms", errors="coerce", utc=True)
        valid_mask = t_idx.notna()
        if int(valid_mask.sum()) < min_bars:
            return None
        ltp_s = pd.Series(
            pd.to_numeric(ticks_df.loc[valid_mask, "ltp"], errors="coerce").to_numpy(),
            index=t_idx.loc[valid_mask].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None),
        ).dropna()
        if len(ltp_s) < min_bars:
            return None
        ohlc = ltp_s.resample(interval).ohlc().dropna()
        if "volume" in ticks_df.columns:
            vol_s = (
                pd.Series(
                    pd.to_numeric(ticks_df.loc[valid_mask, "volume"], errors="coerce")
                    .fillna(0.0)
                    .to_numpy(),
                    index=ltp_s.index,
                )
                .resample(interval)
                .max()
                .diff()
                .clip(lower=0.0)
                .fillna(0.0)
            )
            ohlc["volume"] = vol_s.reindex(ohlc.index).fillna(0.0)
        else:
            ohlc["volume"] = 0.0
        if len(ohlc) >= min_bars:
            ohlc.attrs["provenance"] = "TICK_WAREHOUSE_OPTION_TAPE"
            ohlc.attrs["contract_symbol"] = cand
            ohlc.attrs["constant_tenor_iv_available"] = False
            return ohlc
        return None

    remaining: list[str] = []
    for sym_u in targets:
        if is_canonical_option_contract_symbol(sym_u):
            try:
                hw = historical_warehouse
                if hw is None:
                    from engine.historical_warehouse import historical_warehouse as _hw

                    hw = _hw
                df_direct = hw.load_bars(sym_u, interval="5m")
                if df_direct is not None and len(df_direct) >= min_bars:
                    out = df_direct.copy()
                    if isinstance(out.index, pd.DatetimeIndex) and out.index.tz is not None:
                        out.index = out.index.tz_localize(None)
                    out.attrs["provenance"] = "EXPIRED_OPTION_TAPE"
                    out.attrs["contract_symbol"] = sym_u
                    results[sym_u] = out
                    continue
            except Exception as exc_hw:
                logger.debug(
                    "[OptionsReplay] Direct option bar lookup skipped for %s: %s", sym_u, exc_hw
                )
        remaining.append(sym_u)

    # 1b. Scan persisted 5m expired option bar datasets in HistoricalWarehouse
    if remaining:
        try:
            hw = historical_warehouse
            if hw is None:
                from engine.historical_warehouse import historical_warehouse as _hw

                hw = _hw
            bar_root = getattr(hw, "base_dir", None)
            root_5m = (bar_root / "5m") if bar_root is not None else None
            if root_5m is not None and root_5m.exists():
                sorted_rem_hw = sorted(remaining, key=len, reverse=True)
                hw_patterns = {
                    u: re.compile(rf"^(?:[A-Z]+[_:])?{re.escape(u)}(?=\d)") for u in sorted_rem_hw
                }
                hw_cands: dict[str, list[str]] = {u: [] for u in sorted_rem_hw}
                for entry in root_5m.iterdir():
                    cand_name = entry.stem if entry.is_file() else entry.name
                    cand_u = cand_name.upper()
                    if not is_canonical_option_contract_symbol(cand_u):
                        continue
                    matched_u = next(
                        (u for u in sorted_rem_hw if hw_patterns[u].match(cand_u)), None
                    )
                    if matched_u:
                        hw_cands[matched_u].append(cand_u)
                still_rem: list[str] = []
                for sym_u in remaining:
                    best_hw = _empty_df()
                    for cand_u in sorted(hw_cands.get(sym_u) or [], reverse=True)[:6]:
                        df_hw = hw.load_bars(cand_u, interval="5m")
                        if (
                            df_hw is not None
                            and len(df_hw) >= min_bars
                            and len(df_hw) > len(best_hw)
                        ):
                            df_out = df_hw.copy()
                            if (
                                isinstance(df_out.index, pd.DatetimeIndex)
                                and df_out.index.tz is not None
                            ):
                                df_out.index = df_out.index.tz_localize(None)
                            df_out.attrs["provenance"] = "EXPIRED_OPTION_TAPE"
                            df_out.attrs["contract_symbol"] = cand_u
                            df_out.attrs["constant_tenor_iv_available"] = False
                            best_hw = df_out
                    if len(best_hw) >= min_bars:
                        results[sym_u] = best_hw
                    else:
                        still_rem.append(sym_u)
                remaining = still_rem
        except Exception as exc_hw_dir:
            logger.debug(
                "[OptionsReplay] HistoricalWarehouse expired option scan skipped: %s", exc_hw_dir
            )

    if remaining:
        try:
            wh = tick_warehouse
            if wh is None:
                from engine.tick_warehouse import get_tick_warehouse

                wh = get_tick_warehouse()
            base_dir = getattr(wh, "base_dir", None)
            if base_dir is not None and base_dir.exists():
                date_dirs = sorted(
                    (
                        d.name
                        for d in base_dir.iterdir()
                        if d.is_dir() and d.name.startswith("date=")
                    ),
                    reverse=True,
                )[:3]
                per_sym_cands: dict[str, list[tuple[int, str, str]]] = {u: [] for u in remaining}
                sorted_rem = sorted(remaining, key=len, reverse=True)
                sym_patterns = {
                    u: re.compile(rf"^(?:[A-Z]+[_:])?{re.escape(u)}(?=\d)") for u in sorted_rem
                }
                for p_name in date_dirs:
                    d_str = p_name.replace("date=", "")
                    parts_root = wh._get_partition_path(d_str) / "parts"
                    if not parts_root.exists():
                        continue
                    for sym_dir in parts_root.iterdir():
                        if not sym_dir.is_dir():
                            continue
                        cand = sym_dir.name.upper()
                        if not is_canonical_option_contract_symbol(cand):
                            continue
                        matched_u = next(
                            (u for u in sorted_rem if sym_patterns[u].match(cand)), None
                        )
                        if not matched_u:
                            continue
                        seg_cnt = sum(1 for f in sym_dir.iterdir() if f.suffix == ".parquet")
                        if seg_cnt > 0:
                            per_sym_cands[matched_u].append((seg_cnt, d_str, cand))
                for sym_u, cands in per_sym_cands.items():
                    best_bars = _empty_df()
                    for _, d_str, cand in sorted(cands, reverse=True)[:3]:
                        ticks_df = wh.query_ticks(cand, date_str=d_str, as_dataframe=True)
                        ohlc = _finalize_bars(cand, ticks_df)
                        if ohlc is not None and len(ohlc) > len(best_bars):
                            best_bars = ohlc
                    results[sym_u] = best_bars
        except Exception as exc_wh:
            logger.debug("[OptionsReplay] Batch TickWarehouse option discovery skipped: %s", exc_wh)

    for sym_u in targets:
        if sym_u not in results:
            results[sym_u] = _empty_df()
    return results


def load_warehouse_option_bars(
    underlying: str,
    *,
    tick_warehouse: Any = None,
    historical_warehouse: Any = None,
    interval: str = "5min",
    min_bars: int = 30,
) -> pd.DataFrame:
    """Load authentic recorded option OHLC bars from local TickWarehouse/HistoricalWarehouse.

    Never fabricates synthetic option prices. Returns an empty DataFrame with
    attrs['provenance'] == 'UNAVAILABLE' if fewer than `min_bars` valid option bars exist.
    """
    sym_u = str(underlying or "").upper().strip()
    if not sym_u:
        empty = pd.DataFrame()
        empty.attrs["provenance"] = "UNAVAILABLE"
        empty.attrs["constant_tenor_iv_available"] = False
        return empty
    return load_warehouse_option_bars_batch(
        [sym_u],
        tick_warehouse=tick_warehouse,
        historical_warehouse=historical_warehouse,
        interval=interval,
        min_bars=min_bars,
    )[sym_u]


def evaluate_triple_barrier_outcomes(
    bars: pd.DataFrame,
    entry_indices: Sequence[int],
    *,
    direction: str = "BULLISH",
    horizon_bars: int = 12,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    risk_series: Optional[pd.Series] = None,
    segment: str = "FNO",
    slippage_bps: float = 5.0,
    quantity: int = 1,
    breakeven_trigger_r: Optional[float] = None,
    trail_lock_r: float = 0.0,
    cost_aware_be: bool = False,
    exchange: str = "NFO",
) -> dict[str, Any]:
    """Evaluate causal Triple-Barrier (+pt_r*R vs -sl_r*R vs horizon_bars) net of charges & slippage."""
    if bars is None or bars.empty or not entry_indices:
        return {
            "status": "UNCALIBRATED",
            "trades": 0,
            "net_expectancy_r": None,
            "win_rate_pct": None,
            "outcomes": [],
        }

    cols = {str(c).lower(): c for c in bars.columns}
    if not {"high", "low", "close"}.issubset(cols.keys()):
        raise ValueError("bars DataFrame must contain high, low, close columns")

    high_arr = bars[cols["high"]].to_numpy(dtype=np.float64)
    low_arr = bars[cols["low"]].to_numpy(dtype=np.float64)
    close_arr = bars[cols["close"]].to_numpy(dtype=np.float64)
    n_bars = len(close_arr)
    slip_frac = max(0.0, float(slippage_bps)) / 10_000.0
    is_short = str(direction).upper() in ("BEARISH", "SHORT", "SELL")

    if risk_series is not None:
        risk_arr = risk_series.to_numpy(dtype=np.float64)
    else:
        tr = np.maximum(
            high_arr - low_arr,
            np.maximum(
                np.abs(high_arr - np.roll(close_arr, 1)),
                np.abs(low_arr - np.roll(close_arr, 1)),
            ),
        )
        tr[0] = high_arr[0] - low_arr[0]
        risk_arr = pd.Series(tr).rolling(14, min_periods=1).mean().to_numpy(dtype=np.float64)

    outcomes: list[dict[str, Any]] = []
    last_exit_bar = -1

    for raw_idx in sorted(set(int(i) for i in entry_indices)):
        if raw_idx < 0 or raw_idx >= n_bars - 1:
            continue
        # Non-overlapping path guard (purge overlapping signal entries inside active trade window)
        if raw_idx <= last_exit_bar:
            continue

        raw_entry = float(close_arr[raw_idx])
        unit_risk = float(risk_arr[raw_idx])
        if raw_entry <= 0 or not np.isfinite(unit_risk) or unit_risk <= 0:
            continue

        eff_entry = raw_entry * (1.0 - slip_frac if is_short else 1.0 + slip_frac)
        tp_level = eff_entry - pt_r * unit_risk if is_short else eff_entry + pt_r * unit_risk
        sl_level = eff_entry + sl_r * unit_risk if is_short else eff_entry - sl_r * unit_risk
        active_sl = sl_level
        be_locked = False

        end_bar = min(n_bars - 1, raw_idx + max(1, int(horizon_bars)))
        exit_bar = end_bar
        raw_exit = float(close_arr[end_bar])
        barrier_hit = "TIME_STOP"

        for b in range(raw_idx + 1, end_bar + 1):
            hi = float(high_arr[b])
            lo = float(low_arr[b])
            if is_short:
                if hi >= active_sl:
                    exit_bar = b
                    raw_exit = active_sl
                    barrier_hit = "BE_TRAIL_HIT" if be_locked else "SL_HIT"
                    break
                if lo <= tp_level:
                    exit_bar, raw_exit, barrier_hit = b, tp_level, "PT_HIT"
                    break
                if breakeven_trigger_r is not None and not be_locked:
                    if lo <= eff_entry - float(breakeven_trigger_r) * unit_risk:
                        active_sl = min(active_sl, eff_entry - float(trail_lock_r) * unit_risk)
                        be_locked = True
            else:
                if lo <= active_sl:
                    exit_bar = b
                    raw_exit = active_sl
                    barrier_hit = "BE_TRAIL_HIT" if be_locked else "SL_HIT"
                    break
                if hi >= tp_level:
                    exit_bar, raw_exit, barrier_hit = b, tp_level, "PT_HIT"
                    break
                if breakeven_trigger_r is not None and not be_locked:
                    if hi >= eff_entry + float(breakeven_trigger_r) * unit_risk:
                        be_target = eff_entry + float(trail_lock_r) * unit_risk
                        if cost_aware_be and str(segment or "OPTIONS").upper().strip() in (
                            "FNO",
                            "OPT",
                            "OPTIONS",
                        ):
                            try:
                                be_target = max(
                                    be_target,
                                    _compute_option_cost_be_price(
                                        eff_entry, quantity, exchange=exchange, tick_buffer=1
                                    ),
                                )
                            except Exception as exc_be:
                                logger.debug(
                                    "[OptionsReplay] Cost-BE adjustment skipped: %s", exc_be
                                )
                        active_sl = max(active_sl, be_target)
                        be_locked = True

        last_exit_bar = exit_bar
        eff_exit = raw_exit * (1.0 + slip_frac if is_short else 1.0 - slip_frac)
        gross_pnl = (eff_entry - eff_exit if is_short else eff_exit - eff_entry) * quantity

        buy_px = eff_exit if is_short else eff_entry
        sell_px = eff_entry if is_short else eff_exit
        seg_u = str(segment or "OPTIONS").upper().strip()
        charge_seg: Any = (
            "OPTIONS"
            if seg_u in ("FNO", "OPT", "OPTIONS")
            else ("FUTURES" if seg_u in ("FUT", "FUTURES") else seg_u)
        )
        charges = float(
            calculate_transaction_charges(
                price=buy_px, quantity=quantity, segment=charge_seg, side="BUY"
            ).total_charges
            + calculate_transaction_charges(
                price=sell_px, quantity=quantity, segment=charge_seg, side="SELL"
            ).total_charges
        )
        net_pnl = gross_pnl - charges
        net_r = net_pnl / max(unit_risk * quantity, 1e-9)
        outcomes.append(
            {
                "entry_idx": raw_idx,
                "exit_idx": exit_bar,
                "barrier": barrier_hit,
                "net_r": round(float(net_r), 4),
                "charges": round(charges, 4),
            }
        )

    r_vals = [o["net_r"] for o in outcomes]
    n_trades = len(r_vals)
    wins = sum(1 for r in r_vals if r > 0)
    losses = sum(1 for r in r_vals if r <= 0)

    # SAFETY_CONTRACTS: <30 trades OR one-sided winning sample stays UNCALIBRATED
    if n_trades < 30 or (losses == 0 and wins > 0):
        status = "UNCALIBRATED"
    else:
        status = "CALIBRATED"

    return {
        "status": status,
        "trades": n_trades,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / n_trades) * 100.0, 2) if n_trades > 0 else None,
        "net_expectancy_r": round(float(np.mean(r_vals)), 4) if n_trades > 0 else None,
        "outcomes": outcomes,
    }


def purged_walk_forward_score(
    bars: pd.DataFrame,
    entry_indices: Sequence[int],
    *,
    direction: str = "BULLISH",
    n_folds: int = 3,
    horizon_bars: int = 12,
    embargo_bars: int = 12,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    risk_series: Optional[pd.Series] = None,
    segment: str = "FNO",
    slippage_bps: float = 5.0,
    quantity: int = 1,
    breakeven_trigger_r: Optional[float] = None,
    trail_lock_r: float = 0.0,
    cost_aware_be: bool = False,
    exchange: str = "NFO",
) -> dict[str, Any]:
    """Chronological Purged & Embargoed Walk-Forward evaluation across held-out folds."""
    if bars is None or len(bars) < max(30, n_folds * 15):
        return {
            "status": "UNCALIBRATED",
            "folds": [],
            "heldout_trades": 0,
            "heldout_wins": 0,
            "heldout_losses": 0,
            "heldout_expectancy_r": None,
            "outcomes": [],
        }

    fold_size = len(bars) // n_folds
    gap = max(0, int(embargo_bars)) + max(1, int(horizon_bars))
    folds: list[dict[str, Any]] = []
    all_oos_r: list[float] = []
    all_oos_outcomes: list[dict[str, Any]] = []
    oos_wins = 0
    oos_losses = 0

    for k in range(n_folds):
        test_start = k * fold_size
        test_end = len(bars) if k == n_folds - 1 else (k + 1) * fold_size
        # Purge/embargo boundaries ensure test entries stay inside strictly disjoint test span
        local_entries = [
            i - test_start
            for i in entry_indices
            if (test_start + (gap if k > 0 else 0)) <= i < (test_end - 1)
        ]
        slice_df = bars.iloc[test_start:test_end]
        slice_risk = risk_series.iloc[test_start:test_end] if risk_series is not None else None
        ev = evaluate_triple_barrier_outcomes(
            slice_df,
            local_entries,
            direction=direction,
            horizon_bars=horizon_bars,
            pt_r=pt_r,
            sl_r=sl_r,
            risk_series=slice_risk,
            segment=segment,
            slippage_bps=slippage_bps,
            quantity=quantity,
            breakeven_trigger_r=breakeven_trigger_r,
            trail_lock_r=trail_lock_r,
        )
        fold_r = [o["net_r"] for o in ev["outcomes"]]
        all_oos_r.extend(fold_r)
        for o in ev["outcomes"]:
            mapped = dict(o)
            mapped["entry_idx"] = test_start + int(o["entry_idx"])
            mapped["exit_idx"] = test_start + int(o["exit_idx"])
            mapped["fold"] = k + 1
            all_oos_outcomes.append(mapped)
        oos_wins += int(ev.get("wins", 0))
        oos_losses += int(ev.get("losses", 0))
        folds.append(
            {
                "fold": k + 1,
                "test_rows": len(slice_df),
                "trades": ev["trades"],
                "expectancy_r": ev["net_expectancy_r"],
            }
        )

    total_oos = len(all_oos_r)
    status = "CALIBRATED" if (total_oos >= 30 and oos_losses > 0) else "UNCALIBRATED"
    return {
        "status": status,
        "heldout_trades": total_oos,
        "heldout_wins": oos_wins,
        "heldout_losses": oos_losses,
        "heldout_expectancy_r": round(float(np.mean(all_oos_r)), 4) if total_oos > 0 else None,
        "folds": folds,
        "outcomes": all_oos_outcomes,
    }


def run_detector_ablation_comparison(
    bars: pd.DataFrame,
    baseline_entries: Sequence[int],
    enriched_entries: Sequence[int],
    *,
    direction: str = "BULLISH",
    horizon_bars: int = 12,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    segment: str = "FNO",
    slippage_bps: float = 5.0,
    quantity: int = 1,
) -> dict[str, Any]:
    """Compare baseline price-only entries vs enriched/filtered entries via Triple-Barrier outcomes."""
    base_res = evaluate_triple_barrier_outcomes(
        bars,
        baseline_entries,
        direction=direction,
        horizon_bars=horizon_bars,
        pt_r=pt_r,
        sl_r=sl_r,
        segment=segment,
        slippage_bps=slippage_bps,
        quantity=quantity,
    )
    enr_res = evaluate_triple_barrier_outcomes(
        bars,
        enriched_entries,
        direction=direction,
        horizon_bars=horizon_bars,
        pt_r=pt_r,
        sl_r=sl_r,
        segment=segment,
        slippage_bps=slippage_bps,
        quantity=quantity,
    )
    both_calibrated = base_res["status"] == "CALIBRATED" and enr_res["status"] == "CALIBRATED"
    delta_r = (
        round(float(enr_res["net_expectancy_r"]) - float(base_res["net_expectancy_r"]), 4)
        if base_res.get("net_expectancy_r") is not None
        and enr_res.get("net_expectancy_r") is not None
        else None
    )
    return {
        "status": "CALIBRATED" if both_calibrated else "UNCALIBRATED",
        "baseline": {k: v for k, v in base_res.items() if k != "outcomes"},
        "enriched": {k: v for k, v in enr_res.items() if k != "outcomes"},
        "expectancy_delta_r": delta_r,
        "improved": bool(both_calibrated and delta_r is not None and delta_r > 0),
    }


def _compute_causal_rvol_array(bars: pd.DataFrame) -> np.ndarray:
    """Strictly causal expanding time-of-day median (or rolling 20-bar) RVOL ratio."""
    import bisect

    n = len(bars)
    if n == 0 or "volume" not in bars.columns:
        return np.zeros(n, dtype=float)
    vol_arr = bars["volume"].to_numpy(dtype=float)
    vol_s = pd.Series(vol_arr)
    ma20 = vol_s.rolling(20, min_periods=5).mean().replace(0.0, np.nan)
    base_arr = (vol_s / ma20).fillna(1.0).to_numpy(dtype=float)
    if not isinstance(bars.index, pd.DatetimeIndex):
        return base_arr

    tod_vals = np.empty(n, dtype=float)
    by_time: dict[Any, list[float]] = {}
    for i, (t_val, v_val) in enumerate(zip(bars.index.time, vol_arr)):
        b_i = float(base_arr[i])
        pos = by_time.get(t_val)
        if pos and v_val > 0:
            m = len(pos)
            mid = m // 2
            med = pos[mid] if (m & 1) else 0.5 * (pos[mid - 1] + pos[mid])
            ratio = float(v_val / med)
            tod_vals[i] = ratio if ratio > b_i else b_i
        else:
            tod_vals[i] = b_i
        if v_val > 0:
            if pos is None:
                by_time[t_val] = [float(v_val)]
            else:
                bisect.insort(pos, float(v_val))
    return tod_vals


def run_staged_detector_ablation(
    bars: pd.DataFrame,
    raw_entries: Sequence[int],
    *,
    symbol: Optional[str] = None,
    direction: str = "BULLISH",
    horizon_bars: int = 12,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    segment: str = "FUTURES",
    slippage_bps: float = 5.0,
    quantity: Optional[int] = None,
    n_folds: int = 4,
    embargo_bars: Optional[int] = None,
    min_rvol: float = 1.25,
    max_vpin: float = 0.85,
    min_er: float = 0.20,
    event_elevated_mask: Optional[Sequence[bool]] = None,
) -> dict[str, Any]:
    """Evaluate marginal causal filter lift across 4 staged feature ablations with Purged WF + DSR.

    Stages (cumulative):
      0. STAGE_0_PRICE_BASELINE: raw price triggers only.
      1. STAGE_1_PARTICIPATION: Stage 0 + causal TOD/rolling volume RVOL >= `min_rvol`.
      2. STAGE_2_MICROSTRUCTURE: Stage 1 + causal `vpin_bar <= max_vpin` & aligned `ofi_bar`.
      3. STAGE_3_REGIME_AND_CONTEXT: Stage 2 + causal `er_12 >= min_er`, HTF EMA alignment & event mask.
    """
    from engine.feature_bus import compute_causal_bar_microstructure

    eff_qty = int(quantity) if quantity is not None else 0
    if eff_qty <= 0 and symbol:
        try:
            from market.instruments import get_fno_lot_size

            eff_qty = int(get_fno_lot_size(str(symbol)) or 0)
        except Exception as exc_lot:
            logger.debug("[OptionsReplay] Lot resolution skipped for %s: %s", symbol, exc_lot)
            eff_qty = 0
    eff_qty = max(1, eff_qty)

    n = len(bars) if bars is not None else 0
    if bars is None or n < 5:
        return {
            "status": DataAvailabilityStatus.UNCALIBRATED.value,
            "stages": {},
            "recommended_stage": None,
            "keep_feature_verdict": AblationVerdict.INSUFFICIENT_SAMPLE.value,
        }

    dir_u = str(direction or "BULLISH").upper()
    is_bull = is_bullish_direction(dir_u)
    clean_raw = sorted({int(i) for i in raw_entries if 0 <= int(i) < n})
    micro = compute_causal_bar_microstructure(bars)
    rvol_arr = _compute_causal_rvol_array(bars)
    has_vol = (
        "volume" in bars.columns
        and float(pd.to_numeric(bars["volume"], errors="coerce").fillna(0.0).sum()) > 0
    )
    vpin_arr = micro.get("vpin_bar", np.zeros(n, dtype=float))
    ofi_arr = micro.get("ofi_bar", np.zeros(n, dtype=float))
    er_arr = micro.get("er_12", np.full(n, 0.5, dtype=float))
    htf_arr = micro.get("htf_ema_diff_atr", np.zeros(n, dtype=float))
    evt_arr = (
        [bool(x) for x in event_elevated_mask]
        if event_elevated_mask is not None and len(event_elevated_mask) == n
        else None
    )

    stage_0 = clean_raw
    stage_1 = [i for i in stage_0 if (not has_vol or float(rvol_arr[i]) >= float(min_rvol))]
    stage_2 = [
        i
        for i in stage_1
        if (
            not has_vol
            or (
                float(vpin_arr[i]) <= float(max_vpin)
                and (float(ofi_arr[i]) >= -0.05 if is_bull else float(ofi_arr[i]) <= 0.05)
            )
        )
    ]
    stage_3 = [
        i
        for i in stage_2
        if float(er_arr[i]) >= float(min_er)
        and (float(htf_arr[i]) >= -0.25 if is_bull else float(htf_arr[i]) <= 0.25)
        and (evt_arr is None or not evt_arr[i])
    ]

    stage_defs: list[tuple[str, list[int]]] = [
        (AblationStage.PRICE_BASELINE.value, stage_0),
        (AblationStage.PARTICIPATION.value, stage_1),
        (AblationStage.MICROSTRUCTURE.value, stage_2),
        (AblationStage.REGIME_AND_CONTEXT.value, stage_3),
    ]

    n_trials = len(stage_defs)
    euler_gamma = 0.5772156649
    z_max_exp = float(
        (1.0 - euler_gamma) * np.sqrt(2.0 * np.log(n_trials))
        + euler_gamma / max(1e-6, np.sqrt(2.0 * np.log(n_trials)))
    )

    stages_out: dict[str, dict[str, Any]] = {}
    base_exp_r: Optional[float] = None
    base_oos_r: Optional[float] = None
    base_cal = False

    for stage_name, idxs in stage_defs:
        tb_res = evaluate_triple_barrier_outcomes(
            bars,
            idxs,
            direction=dir_u,
            horizon_bars=horizon_bars,
            pt_r=pt_r,
            sl_r=sl_r,
            segment=segment,
            slippage_bps=slippage_bps,
            quantity=eff_qty,
        )
        eff_embargo = max(1, int(horizon_bars if embargo_bars is None else embargo_bars))
        pwf_res = purged_walk_forward_score(
            bars,
            idxs,
            direction=dir_u,
            n_folds=n_folds,
            horizon_bars=horizon_bars,
            embargo_bars=eff_embargo,
            pt_r=pt_r,
            sl_r=sl_r,
            segment=segment,
            slippage_bps=slippage_bps,
            quantity=eff_qty,
        )
        trades = int(tb_res.get("trades") or 0)
        net_exp = tb_res.get("net_expectancy_r")
        oos_exp = pwf_res.get("heldout_expectancy_r")
        cal = tb_res.get("status") == DataAvailabilityStatus.CALIBRATED.value
        dsr_z = (
            round(float(net_exp) * float(np.sqrt(max(1, trades))) - z_max_exp, 4)
            if (cal and net_exp is not None)
            else None
        )
        if stage_name == AblationStage.PRICE_BASELINE.value:
            base_exp_r = net_exp
            base_oos_r = oos_exp
            base_cal = cal

        exp_delta = (
            round(float(net_exp) - float(base_exp_r), 4)
            if (net_exp is not None and base_exp_r is not None)
            else None
        )
        oos_delta = (
            round(float(oos_exp) - float(base_oos_r), 4)
            if (oos_exp is not None and base_oos_r is not None)
            else None
        )
        stages_out[stage_name] = {
            "status": (
                DataAvailabilityStatus.CALIBRATED.value
                if cal
                else DataAvailabilityStatus.UNCALIBRATED.value
            ),
            "entry_count": len(idxs),
            "trades": trades,
            "win_rate_pct": tb_res.get("win_rate_pct"),
            "net_expectancy_r": net_exp,
            "heldout_expectancy_r": oos_exp,
            "profit_factor": tb_res.get("profit_factor"),
            "deflated_sharpe_z": dsr_z,
            "expectancy_delta_vs_baseline_r": exp_delta,
            "heldout_delta_vs_baseline_r": oos_delta,
        }

    calibrated_filtered = [
        (name, info)
        for name, info in stages_out.items()
        if name != AblationStage.PRICE_BASELINE.value
        and info["status"] == DataAvailabilityStatus.CALIBRATED.value
    ]
    all_calibrated = [
        (name, info)
        for name, info in stages_out.items()
        if info["status"] == DataAvailabilityStatus.CALIBRATED.value
    ]
    if not base_cal or not calibrated_filtered:
        recommended_stage = all_calibrated[-1][0] if all_calibrated else None
        verdict = AblationVerdict.INSUFFICIENT_SAMPLE.value
        any_cal = bool(all_calibrated)
    else:
        any_cal = True
        best_stage, best_info = max(
            all_calibrated,
            key=lambda kv: (
                float(
                    kv[1]["heldout_expectancy_r"]
                    if kv[1]["heldout_expectancy_r"] is not None
                    else -999.0
                ),
                float(
                    kv[1]["net_expectancy_r"] if kv[1]["net_expectancy_r"] is not None else -999.0
                ),
                float(
                    kv[1]["deflated_sharpe_z"] if kv[1]["deflated_sharpe_z"] is not None else -999.0
                ),
            ),
        )
        recommended_stage = best_stage
        best_filtered = max(
            calibrated_filtered,
            key=lambda kv: (
                float(kv[1]["heldout_delta_vs_baseline_r"] or 0.0),
                float(kv[1]["expectancy_delta_vs_baseline_r"] or 0.0),
            ),
        )
        oos_d = float(best_filtered[1].get("heldout_delta_vs_baseline_r") or 0.0)
        exp_d = float(best_filtered[1].get("expectancy_delta_vs_baseline_r") or 0.0)
        best_dsr = float(best_filtered[1].get("deflated_sharpe_z") or -999.0)
        if (
            best_stage != AblationStage.PRICE_BASELINE.value
            and oos_d > 0.0
            and exp_d > 0.0
            and best_dsr > 0.0
        ):
            verdict = AblationVerdict.KEEP.value
        elif oos_d < -0.05 and exp_d < -0.05:
            verdict = AblationVerdict.PRUNE.value
        else:
            verdict = AblationVerdict.NEUTRAL.value

    return {
        "status": (
            DataAvailabilityStatus.CALIBRATED.value
            if any_cal
            else DataAvailabilityStatus.UNCALIBRATED.value
        ),
        "direction": dir_u,
        "stages": stages_out,
        "recommended_stage": recommended_stage,
        "keep_feature_verdict": verdict,
    }


def _compute_option_cost_be_price(
    entry_price: float,
    quantity: int,
    *,
    exchange: str = "NFO",
    tick_buffer: int = 1,
) -> float:
    """Compute option breakeven tick covering Apr-2026 0.15% Option STT + fees + tick slip."""
    from engine.executable_risk_reward import calculate_cost_aware_breakeven_tick

    ch_exch = "BSE" if str(exchange).upper() in ("BSE", "BFO") else "NSE"
    qty = max(1, int(quantity or 65))
    buy_charges = float(
        calculate_transaction_charges(
            price=entry_price, quantity=qty, segment="OPTIONS", side="BUY", exchange=ch_exch
        ).total_charges
    )
    total_cost = (entry_price * qty) + buy_charges
    cost_be = calculate_cost_aware_breakeven_tick(
        remaining_qty=qty,
        remaining_cost_basis=total_cost,
        total_entry_cost=total_cost,
        prior_net_exit_proceeds=0.0,
        tick_size=0.05,
        segment="OPTIONS",
        exchange=ch_exch,
    )
    if cost_be is not None and cost_be > entry_price:
        return round(float(cost_be) + max(0, int(tick_buffer)) * 0.05, 2)
    return round(entry_price * 1.008 + max(0, int(tick_buffer)) * 0.05, 2)


def evaluate_option_greek_barrier_outcomes(
    spot_bars: pd.DataFrame,
    entry_indices: Sequence[int],
    *,
    expired_option_bars: Optional[pd.DataFrame] = None,
    direction: str = "BULLISH",
    horizon_bars: int = 24,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    quantity: int = 65,
    exchange: str = "NFO",
    delta_init: float = 0.55,
    gamma_coeff: float = 0.00035,
    bid_ask_spread_bps: float = 25.0,
    breakeven_trigger_r: Optional[float] = 1.15,
    is_0dte: bool = False,
) -> dict[str, Any]:
    """Option barrier evaluator with Delta/Gamma curvature, intraday Charm bleed,
    bid-ask spread friction, Apr-2026 0.15% Option STT, and delayed cost-aware breakeven lock.

    Uses authentic expired/recorded option OHLC directly when available (`EXPIRED_OPTION_TAPE`),
    otherwise annotates research proxy outputs explicitly (`RESEARCH_PROXY_DELTA_GAMMA_CHARM`).
    """
    if expired_option_bars is not None and len(expired_option_bars) >= 30:
        tape_res = evaluate_triple_barrier_outcomes(
            expired_option_bars,
            entry_indices,
            direction="BULLISH",
            horizon_bars=horizon_bars,
            pt_r=pt_r,
            sl_r=sl_r,
            segment="OPTIONS",
            slippage_bps=max(bid_ask_spread_bps * 0.5, 10.0),
            quantity=quantity,
            breakeven_trigger_r=breakeven_trigger_r,
            cost_aware_be=True,
            exchange=exchange,
        )
        tape_res["provenance"] = str(
            expired_option_bars.attrs.get("provenance") or "EXPIRED_OPTION_TAPE"
        )
        return tape_res

    if spot_bars is None or len(spot_bars) < 20 or not entry_indices:
        return {
            "status": "UNCALIBRATED",
            "provenance": "UNAVAILABLE",
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "net_expectancy_r": None,
            "outcomes": [],
        }

    cols = {str(c).lower(): c for c in spot_bars.columns}
    close_arr = spot_bars[cols["close"]].to_numpy(dtype=np.float64)
    high_arr = spot_bars[cols["high"]].to_numpy(dtype=np.float64)
    low_arr = spot_bars[cols["low"]].to_numpy(dtype=np.float64)
    n_bars = len(close_arr)

    tr = np.maximum(
        high_arr - low_arr,
        np.maximum(
            np.abs(high_arr - np.roll(close_arr, 1)),
            np.abs(low_arr - np.roll(close_arr, 1)),
        ),
    )
    tr[0] = high_arr[0] - low_arr[0]
    atr_arr = pd.Series(tr).rolling(14, min_periods=1).mean().to_numpy(dtype=np.float64)
    risk_arr = np.maximum(atr_arr * 2.2, close_arr * 0.0018)

    is_short = str(direction).upper() in ("BEARISH", "SHORT", "SELL")
    spread_frac = max(0.0, float(bid_ask_spread_bps)) / 10_000.0
    ch_exch = "BSE" if str(exchange).upper() in ("BSE", "BFO") else "NSE"

    outcomes: list[dict[str, Any]] = []
    last_exit = -1
    has_dt_idx = isinstance(spot_bars.index, pd.DatetimeIndex)

    for raw_idx in sorted(set(int(i) for i in entry_indices)):
        if raw_idx <= last_exit or raw_idx < 0 or raw_idx >= n_bars - 1:
            continue
        spot_0 = float(close_arr[raw_idx])
        spot_risk = float(risk_arr[raw_idx])
        if spot_0 <= 0 or spot_risk <= 0:
            continue

        prem_0 = max(20.0, spot_0 * 0.01)
        eff_entry = prem_0 * (1.0 + 0.5 * spread_frac)
        opt_unit_risk = max(2.0, delta_init * spot_risk)
        opt_sl = eff_entry - sl_r * opt_unit_risk
        opt_pt = eff_entry + pt_r * opt_unit_risk
        cost_be = _compute_option_cost_be_price(
            eff_entry, quantity, exchange=exchange, tick_buffer=1
        )
        active_sl = opt_sl
        be_locked = False
        end_b = min(n_bars - 1, raw_idx + max(1, int(horizon_bars)))
        exit_b = end_b
        raw_exit_prem = eff_entry
        barrier_hit = "TIME_STOP"

        for b in range(raw_idx + 1, end_b + 1):
            fav_spot = float(spot_0 - low_arr[b]) if is_short else float(high_arr[b] - spot_0)
            adv_spot = float(high_arr[b] - spot_0) if is_short else float(spot_0 - low_arr[b])
            cls_spot = float(spot_0 - close_arr[b]) if is_short else float(close_arr[b] - spot_0)

            bars_held = b - raw_idx
            is_pm = bool(
                has_dt_idx and spot_bars.index[b].hour >= 13 and spot_bars.index[b].minute >= 30
            )
            charm_mult = 2.2 if (is_0dte or is_pm) else 1.0
            theta_drag = prem_0 * 0.00055 * charm_mult * bars_held

            def _map_opt_px(d_s: float, _drag: float = theta_drag) -> float:
                gamma_term = 0.5 * gamma_coeff * (d_s * abs(d_s)) * (prem_0 / 150.0)
                return max(0.05, prem_0 + delta_init * d_s + gamma_term - _drag)

            hi_prem = _map_opt_px(fav_spot)
            lo_prem = _map_opt_px(-adv_spot)
            cls_prem = _map_opt_px(cls_spot)

            if lo_prem <= active_sl:
                exit_b, raw_exit_prem = b, active_sl
                barrier_hit = "BE_TRAIL_HIT" if be_locked else "SL_HIT"
                break
            if hi_prem >= opt_pt:
                exit_b, raw_exit_prem = b, opt_pt
                barrier_hit = "PT_HIT"
                break
            if breakeven_trigger_r is not None and not be_locked:
                if hi_prem >= eff_entry + float(breakeven_trigger_r) * opt_unit_risk:
                    active_sl = max(active_sl, cost_be)
                    be_locked = True
            raw_exit_prem = cls_prem

        last_exit = exit_b
        eff_exit = max(0.05, raw_exit_prem * (1.0 - 0.5 * spread_frac))
        gross_pnl = (eff_exit - eff_entry) * quantity
        charges = float(
            calculate_transaction_charges(
                price=eff_entry, quantity=quantity, segment="OPTIONS", side="BUY", exchange=ch_exch
            ).total_charges
            + calculate_transaction_charges(
                price=eff_exit, quantity=quantity, segment="OPTIONS", side="SELL", exchange=ch_exch
            ).total_charges
        )
        net_pnl = gross_pnl - charges
        net_r = net_pnl / max(opt_unit_risk * quantity, 1e-9)
        outcomes.append(
            {
                "entry_idx": raw_idx,
                "exit_idx": exit_b,
                "barrier": barrier_hit,
                "net_r": round(float(net_r), 4),
                "charges": round(charges, 4),
                "be_locked": be_locked,
            }
        )

    r_vals = [o["net_r"] for o in outcomes]
    n_trades = len(r_vals)
    wins = sum(1 for r in r_vals if r > 0)
    losses = sum(1 for r in r_vals if r <= 0)
    status = "UNCALIBRATED" if (n_trades < 30 or (losses == 0 and wins > 0)) else "CALIBRATED"
    return {
        "status": status,
        "provenance": "RESEARCH_PROXY_DELTA_GAMMA_CHARM",
        "trades": n_trades,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / n_trades) * 100.0, 2) if n_trades > 0 else None,
        "net_expectancy_r": round(float(np.mean(r_vals)), 4) if n_trades > 0 else None,
        "outcomes": outcomes,
    }


def load_warehouse_option_chain_snapshots_batch(
    underlyings: Sequence[str],
    *,
    warehouse_roots: Optional[Sequence[Path]] = None,
    min_timestamps: int = 8,
) -> dict[str, pd.DataFrame]:
    """Load archived multi-strike option_chains parquets across TickWarehouse & HistoricalWarehouse roots."""
    targets = [str(u or "").upper().strip() for u in underlyings if str(u or "").strip()]
    results: dict[str, pd.DataFrame] = {}
    if not targets:
        return results

    roots: list[Path] = []
    if warehouse_roots is not None:
        roots.extend(Path(r) for r in warehouse_roots)
    else:
        from config.paths import app_data_path

        for cand_root in (Path("data/warehouse"), app_data_path("warehouse")):
            if cand_root not in roots:
                roots.append(cand_root)

    for sym_u in targets:
        frames: list[pd.DataFrame] = []
        seen_files: set[str] = set()
        for root in roots:
            if not root.exists():
                continue
            for p_dir in sorted(root.iterdir()):
                if not p_dir.is_dir() or not p_dir.name.startswith("date="):
                    continue
                sym_dir = p_dir / "option_chains" / sym_u
                if not sym_dir.is_dir():
                    continue
                for pf in sorted(sym_dir.glob("*.parquet")):
                    key = str(pf.resolve())
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    try:
                        df_p = pd.read_parquet(pf)
                        if df_p is not None and not df_p.empty:
                            frames.append(df_p)
                    except Exception as exc_pq:
                        logger.debug(
                            "[OptionsReplay] Option chain parquet skipped %s: %s", pf, exc_pq
                        )

        if not frames:
            continue
        chain = pd.concat(frames, ignore_index=True)
        if "timestamp" not in chain.columns:
            continue
        dt_s = pd.to_datetime(chain["timestamp"], unit="ms", errors="coerce", utc=True)
        chain = chain.loc[dt_s.notna()].copy()
        if chain.empty:
            continue
        dt_ist = dt_s.loc[chain.index].dt.tz_convert("Asia/Kolkata")
        mins = dt_ist.dt.hour * 60 + dt_ist.dt.minute
        chain = chain.loc[(mins >= 9 * 60 + 20) & (mins <= 15 * 60 + 25)].copy()
        if chain.empty or chain["timestamp"].nunique() < min_timestamps:
            continue
        chain["dt_ist"] = dt_ist.loc[chain.index].dt.tz_localize(None)

        # Backfill missing historical snapshot spot strictly via vectorized Put-Call Parity
        has_missing_spot = "spot" not in chain.columns or int(chain["spot"].notna().sum()) == 0
        if has_missing_spot:
            bid_v = (
                chain["bid"].fillna(0.0).to_numpy(dtype=float)
                if "bid" in chain.columns
                else np.zeros(len(chain))
            )
            ask_v = (
                chain["ask"].fillna(0.0).to_numpy(dtype=float)
                if "ask" in chain.columns
                else np.zeros(len(chain))
            )
            ltp_v = (
                chain["ltp"].fillna(0.0).to_numpy(dtype=float)
                if "ltp" in chain.columns
                else np.zeros(len(chain))
            )
            mid_v = np.where((bid_v > 0) & (ask_v > 0), 0.5 * (bid_v + ask_v), ltp_v)
            tmp_m = pd.DataFrame(
                {
                    "timestamp": chain["timestamp"].to_numpy(),
                    "strike": chain["strike"].to_numpy(dtype=float),
                    "option_type": chain["option_type"].astype(str).to_numpy(),
                    "mid": mid_v,
                }
            )
            ce_m = tmp_m[tmp_m["option_type"] == "CE"].drop_duplicates(["timestamp", "strike"])
            pe_m = tmp_m[tmp_m["option_type"] == "PE"].drop_duplicates(["timestamp", "strike"])
            merged_cp = ce_m.merge(pe_m, on=["timestamp", "strike"], suffixes=("_ce", "_pe"))
            if not merged_cp.empty:
                merged_cp["abs_diff"] = (merged_cp["mid_ce"] - merged_cp["mid_pe"]).abs()
                merged_cp["parity_spot"] = (
                    merged_cp["strike"] + merged_cp["mid_ce"] - merged_cp["mid_pe"]
                )
                cnts = merged_cp.groupby("timestamp")["strike"].transform("count")
                merged_cp = merged_cp[cnts >= 3]
                if not merged_cp.empty:
                    best_idx = merged_cp.groupby("timestamp")["abs_diff"].idxmin()
                    spot_map = (
                        merged_cp.loc[best_idx].set_index("timestamp")["parity_spot"].to_dict()
                    )
                    chain["spot"] = chain["timestamp"].map(spot_map)
                else:
                    chain["spot"] = np.nan
            else:
                chain["spot"] = np.nan
            chain.attrs["spot_source"] = "PARITY_INFERRED"
        else:
            chain.attrs["spot_source"] = "RECORDED_SPOT"

        chain = (
            chain.dropna(subset=["spot"])
            .sort_values(["timestamp", "strike", "option_type"])
            .reset_index(drop=True)
        )
        if chain["timestamp"].nunique() >= min_timestamps:
            chain.attrs["provenance"] = "WAREHOUSE_OPTION_CHAIN_TAPE"
            chain.attrs["underlying"] = sym_u
            results[sym_u] = chain
    return results


def _chain_leg_quote(tbl: Any, strike: float) -> tuple[float, float, float]:
    """Return executable (bid, ask, abs_delta) from a dict cache or single side option-chain slice."""
    if isinstance(tbl, dict):
        return tbl.get(strike, (0.0, 0.0, 0.0))
    if tbl.empty or strike not in tbl.index:
        return (0.0, 0.0, 0.0)
    r = tbl.loc[strike]
    if isinstance(r, pd.DataFrame):
        r = r.iloc[0]
    bid = (
        float(r["bid"])
        if pd.notna(r.get("bid")) and float(r["bid"]) > 0
        else float(r.get("ltp") or 0.0)
    )
    ask = (
        float(r["ask"])
        if pd.notna(r.get("ask")) and float(r["ask"]) > 0
        else float(r.get("ltp") or 0.0)
    )
    delta = abs(float(r["delta"])) if pd.notna(r.get("delta")) else 0.0
    return (bid, ask, delta)


def _side_quote_map(tbl: pd.DataFrame) -> dict[float, tuple[float, float, float]]:
    """Pre-extract O(1) float quote tuples keyed by strike for fast replay walks."""
    qmap: dict[float, tuple[float, float, float]] = {}
    if tbl.empty:
        return qmap
    strikes = tbl.index.to_numpy(dtype=float)
    bids = tbl["bid"].to_numpy(dtype=float) if "bid" in tbl.columns else np.zeros(len(tbl))
    asks = tbl["ask"].to_numpy(dtype=float) if "ask" in tbl.columns else np.zeros(len(tbl))
    ltps = tbl["ltp"].to_numpy(dtype=float) if "ltp" in tbl.columns else np.zeros(len(tbl))
    deltas = tbl["delta"].to_numpy(dtype=float) if "delta" in tbl.columns else np.zeros(len(tbl))
    for k, b, a, l, d in zip(strikes, bids, asks, ltps, deltas):
        l_f = float(l) if np.isfinite(l) and l > 0 else 0.0
        b_f = float(b) if np.isfinite(b) and b > 0 else l_f
        a_f = float(a) if np.isfinite(a) and a > 0 else l_f
        d_f = abs(float(d)) if np.isfinite(d) else 0.0
        qmap[float(k)] = (b_f, a_f, d_f)
    return qmap


def build_option_chain_snapshots(chain_df: pd.DataFrame) -> list[dict[str, Any]]:
    """Build chronological ~5m option chain snapshots once for repeated multi-payoff replay."""
    if chain_df is None or chain_df.empty or "timestamp" not in chain_df.columns:
        return []
    uniq_ts = np.sort(chain_df["timestamp"].unique())
    kept_ts: list[int] = []
    for t_v in uniq_ts:
        ti = int(t_v)
        if not kept_ts or (ti - kept_ts[-1]) >= 270_000:
            kept_ts.append(ti)
    thinned = chain_df[chain_df["timestamp"].isin(kept_ts)]
    snapshots: list[dict[str, Any]] = []
    for ts_v, g in thinned.groupby("timestamp", sort=True):
        ce = g[g["option_type"] == "CE"].drop_duplicates("strike").set_index("strike")
        pe = g[g["option_type"] == "PE"].drop_duplicates("strike").set_index("strike")
        if len(ce) < 4 or len(pe) < 4:
            continue
        spot = float(g["spot"].iloc[0])
        exp_str = str(g["expiry"].iloc[0] or "") if "expiry" in g.columns else ""
        dt_val = (
            pd.Timestamp(g["dt_ist"].iloc[0])
            if "dt_ist" in g.columns
            else pd.to_datetime(int(ts_v), unit="ms", utc=True)
            .tz_convert("Asia/Kolkata")
            .tz_localize(None)
        )
        cg = (
            (ce["gamma"].fillna(0.0) * ce["oi"].fillna(0.0)).abs()
            if "gamma" in ce.columns and "oi" in ce.columns
            else pd.Series(dtype=float)
        )
        pg = (
            (pe["gamma"].fillna(0.0) * pe["oi"].fillna(0.0)).abs()
            if "gamma" in pe.columns and "oi" in pe.columns
            else pd.Series(dtype=float)
        )
        call_wall = (
            float(cg.idxmax()) if not cg.empty and cg.max() > 0 else float(ce.index[len(ce) // 2])
        )
        put_wall = (
            float(pg.idxmax()) if not pg.empty and pg.max() > 0 else float(pe.index[len(pe) // 2])
        )
        atm_k = (
            float(min(ce.index.intersection(pe.index), key=lambda k: abs(k - spot)))
            if len(ce.index.intersection(pe.index))
            else round(spot / 50.0) * 50.0
        )
        snapshots.append(
            {
                "ts": int(ts_v),
                "dt": dt_val,
                "date": dt_val.strftime("%Y-%m-%d"),
                "is_0dte": bool(exp_str and exp_str == dt_val.strftime("%Y-%m-%d")),
                "spot": spot,
                "atm": atm_k,
                "call_wall": call_wall,
                "put_wall": put_wall,
                "ce": ce,
                "pe": pe,
                "ce_map": _side_quote_map(ce),
                "pe_map": _side_quote_map(pe),
            }
        )
    return snapshots


def evaluate_option_chain_payoffs(
    chain_df: Optional[pd.DataFrame],
    entry_timestamps: Sequence[Any],
    *,
    direction: str = "BULLISH",
    structure: str = "CREDIT_VERTICAL",
    underlying: str = "NIFTY",
    lot_size: Optional[int] = None,
    horizon_bars: int = 12,
    broker: str = "fyers",
    broker_plan: str = "PRIME",
    prepared_snapshots: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Simulate real bid/ask + Apr-2026 costs across 4 defined option structures on archived chain tapes."""
    struct_u = str(structure or "CREDIT_VERTICAL").upper().strip()
    if not entry_timestamps or (
        prepared_snapshots is None and (chain_df is None or chain_df.empty)
    ):
        return {
            "status": "UNCALIBRATED",
            "structure": struct_u,
            "provenance": "UNAVAILABLE",
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "net_expectancy_r": None,
            "profit_factor": None,
            "outcomes": [],
        }

    und_u = str(underlying or "NIFTY").upper().strip()
    if lot_size is None:
        from market.instruments import get_fno_lot_size

        lot_size = int(get_fno_lot_size(und_u) or (65 if und_u == "NIFTY" else 30))
    exch = "BFO" if und_u in ("SENSEX", "BANKEX") else "NFO"
    wing_step = 500.0 if und_u in ("BANKNIFTY", "SENSEX", "BANKEX") else 200.0

    snapshots = (
        prepared_snapshots
        if prepared_snapshots is not None
        else build_option_chain_snapshots(chain_df)  # type: ignore[arg-type]
    )

    if len(snapshots) < 5:
        return {
            "status": "UNCALIBRATED",
            "structure": struct_u,
            "provenance": "WAREHOUSE_OPTION_CHAIN_TAPE",
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "net_expectancy_r": None,
            "profit_factor": None,
            "outcomes": [],
        }

    snap_times = np.array([s["dt"].value for s in snapshots], dtype=np.int64)

    def _charges(px: float, side: str, td: str) -> float:
        return float(
            calculate_transaction_charges(
                segment="OPTIONS",
                side=side,
                price=max(0.05, float(px)),
                quantity=int(lot_size),
                exchange=exch,
                broker=broker,
                broker_plan=broker_plan,
                trade_date=td,
            ).total_charges
        )

    def _pick_delta_strike(tbl: Any, target_d: float, fallback: float) -> float:
        if isinstance(tbl, dict):
            cand = [(abs(d - target_d), k) for k, (b, _, d) in tbl.items() if b > 0.5 and d > 0]
            return float(min(cand)[1]) if cand else fallback
        if "delta" not in tbl.columns:
            return fallback
        sub = tbl[tbl["delta"].notna() & (tbl.get("bid", 0).fillna(0) > 0.5)]
        if sub.empty:
            return fallback
        return float((sub["delta"].abs() - target_d).abs().idxmin())

    bull = str(direction).upper().strip() in ("BULLISH", "BULL", "LONG", "BUY")
    outcomes: list[dict[str, Any]] = []
    last_exit_idx = -1

    for raw_t in entry_timestamps:
        t_ns = (
            pd.Timestamp(raw_t).tz_localize(None).value
            if pd.Timestamp(raw_t).tzinfo is None
            else pd.Timestamp(raw_t).tz_convert("Asia/Kolkata").tz_localize(None).value
        )
        idx0 = int(np.searchsorted(snap_times, t_ns, side="left"))
        if idx0 <= last_exit_idx or idx0 >= len(snapshots) - 2:
            continue
        s0 = snapshots[idx0]
        # Same-session bounded forward horizon
        fwd = [
            x
            for x in snapshots[idx0 + 1 : idx0 + 1 + max(2, horizon_bars)]
            if x["date"] == s0["date"]
        ]
        if len(fwd) < 2:
            continue

        # Mandatory 0-DTE afternoon short-gamma protection (prevents 11:15+ expiry gamma spikes)
        if (
            struct_u in ("CREDIT_VERTICAL", "IRON_CONDOR")
            and s0["is_0dte"]
            and s0["dt"].time() >= dtime(11, 15)
        ):
            continue

        td = s0["date"]
        r_val: Optional[float] = None
        exit_idx = idx0 + len(fwd)

        if struct_u == "NAKED_LONG":
            raw_side = "ce" if bull else "pe"
            side_key = "ce_map" if bull else "pe_map"
            _, ask0, _ = _chain_leg_quote(s0.get(side_key, s0[raw_side]), s0["atm"])
            if ask0 <= 5.0:
                continue
            risk = max(ask0 * 0.25, 5.0)
            sl_p = ask0 - risk
            pt_p = ask0 + 2.0 * risk
            be_trigger = ask0 + 1.50 * risk  # Phase 0 delayed BE threshold
            be_armed = False
            exit_p = _chain_leg_quote(fwd[-1].get(side_key, fwd[-1][raw_side]), s0["atm"])[0]
            for j, x in enumerate(fwd, start=1):
                bid_x, _, _ = _chain_leg_quote(x.get(side_key, x[raw_side]), s0["atm"])
                if bid_x <= 0:
                    continue
                if bid_x >= be_trigger:
                    be_armed = True
                active_sl = max(sl_p, ask0 * 1.002) if be_armed else sl_p
                if bid_x <= active_sl or bid_x >= pt_p:
                    exit_p = bid_x
                    exit_idx = idx0 + j
                    break
            if exit_p > 0:
                cost = _charges(ask0, "BUY", td) + _charges(exit_p, "SELL", td)
                net_inr = (exit_p - ask0) * lot_size - cost
                r_val = net_inr / (risk * lot_size)

        elif struct_u == "DEBIT_VERTICAL":
            raw_side = "ce" if bull else "pe"
            side_key = "ce_map" if bull else "pe_map"
            k_long = s0["atm"]
            k_short = k_long + wing_step if bull else k_long - wing_step
            s0_side = s0.get(side_key, s0[raw_side])
            _, ask_l0, _ = _chain_leg_quote(s0_side, k_long)
            bid_s0, _, _ = _chain_leg_quote(s0_side, k_short)
            debit0 = ask_l0 - bid_s0
            if ask_l0 <= 5.0 or bid_s0 <= 0.5 or debit0 <= 10.0:
                continue
            risk_ds = max(debit0 * 0.50, 5.0)
            tp_ds = debit0 + min(wing_step - debit0, debit0) * 0.55
            sl_ds = debit0 - risk_ds
            cost = _charges(ask_l0, "BUY", td) + _charges(bid_s0, "SELL", td)
            last_l, last_s = ask_l0, bid_s0
            exit_val: Optional[float] = None
            for j, x in enumerate(fwd, start=1):
                xm = x.get(side_key, x[raw_side])
                lb, _, _ = _chain_leg_quote(xm, k_long)
                _, sa, _ = _chain_leg_quote(xm, k_short)
                if lb > 0 and sa > 0:
                    last_l, last_s = lb, sa
                    cur_v = lb - sa
                    if cur_v >= tp_ds or cur_v <= sl_ds:
                        exit_val = cur_v
                        exit_idx = idx0 + j
                        break
            if exit_val is None:
                exit_val = last_l - last_s
            cost += _charges(last_l, "SELL", td) + _charges(last_s, "BUY", td)
            net_inr = (exit_val - debit0) * lot_size - cost
            r_val = net_inr / (risk_ds * lot_size)

        elif struct_u == "CREDIT_VERTICAL":
            # Bull Put Credit Spread when bullish; Bear Call Credit Spread when bearish
            raw_side = "pe" if bull else "ce"
            side_key = "pe_map" if bull else "ce_map"
            s0_side = s0.get(side_key, s0[raw_side])
            k_short = _pick_delta_strike(s0_side, 0.22, s0["put_wall"] if bull else s0["call_wall"])
            k_wing = (k_short - wing_step) if bull else (k_short + wing_step)
            bid_sh0, _, _ = _chain_leg_quote(s0_side, k_short)
            ask_wg0, _, _ = _chain_leg_quote(s0_side, k_wing)
            credit0 = bid_sh0 - ask_wg0
            if bid_sh0 <= 4.0 or ask_wg0 <= 0.2 or credit0 <= 4.0:
                continue
            risk_cs = max(credit0 * 1.4, wing_step * 0.12)
            cost = _charges(bid_sh0, "SELL", td) + _charges(ask_wg0, "BUY", td)
            last_sa, last_lb = bid_sh0, ask_wg0
            close_cost: Optional[float] = None
            for j, x in enumerate(fwd, start=1):
                xm = x.get(side_key, x[raw_side])
                _, sa, _ = _chain_leg_quote(xm, k_short)
                lb, _, _ = _chain_leg_quote(xm, k_wing)
                spot_breach = (x["spot"] <= k_short) if bull else (x["spot"] >= k_short)
                if sa > 0 and lb > 0:
                    last_sa, last_lb = sa, lb
                    cur_c = sa - lb
                    if cur_c <= credit0 * 0.55 or cur_c >= credit0 * 1.85 or spot_breach:
                        close_cost = cur_c
                        exit_idx = idx0 + j
                        break
            if close_cost is None:
                close_cost = last_sa - last_lb
            cost += _charges(last_sa, "BUY", td) + _charges(last_lb, "SELL", td)
            net_inr = (credit0 - close_cost) * lot_size - cost
            r_val = net_inr / (risk_cs * lot_size)

        elif struct_u == "IRON_CONDOR":
            s0_ce = s0.get("ce_map", s0["ce"])
            s0_pe = s0.get("pe_map", s0["pe"])
            k_sc = _pick_delta_strike(s0_ce, 0.18, s0["call_wall"])
            k_sp = _pick_delta_strike(s0_pe, 0.18, s0["put_wall"])
            if k_sp >= k_sc:
                continue
            k_lc, k_lp = k_sc + wing_step, k_sp - wing_step
            sc_b, _, _ = _chain_leg_quote(s0_ce, k_sc)
            lc_a, _, _ = _chain_leg_quote(s0_ce, k_lc)
            sp_b, _, _ = _chain_leg_quote(s0_pe, k_sp)
            lp_a, _, _ = _chain_leg_quote(s0_pe, k_lp)
            ic_cr0 = (sc_b - lc_a) + (sp_b - lp_a)
            if min(sc_b, lc_a, sp_b, lp_a) <= 0.3 or ic_cr0 <= 6.0:
                continue
            risk_ic = max(ic_cr0 * 1.4, wing_step * 0.16)
            cost = sum(
                _charges(px, sd, td)
                for px, sd in ((sc_b, "SELL"), (lc_a, "BUY"), (sp_b, "SELL"), (lp_a, "BUY"))
            )
            last_legs = (sc_b, lc_a, sp_b, lp_a)
            close_ic: Optional[float] = None
            for j, x in enumerate(fwd, start=1):
                xce = x.get("ce_map", x["ce"])
                xpe = x.get("pe_map", x["pe"])
                _, ca, _ = _chain_leg_quote(xce, k_sc)
                cb, _, _ = _chain_leg_quote(xce, k_lc)
                _, pa, _ = _chain_leg_quote(xpe, k_sp)
                pb, _, _ = _chain_leg_quote(xpe, k_lp)
                spot_breach = x["spot"] <= k_sp or x["spot"] >= k_sc
                if min(ca, cb, pa, pb) > 0:
                    last_legs = (ca, cb, pa, pb)
                    cur_ic = (ca - cb) + (pa - pb)
                    if cur_ic <= ic_cr0 * 0.65 or cur_ic >= ic_cr0 * 1.85 or spot_breach:
                        close_ic = cur_ic
                        exit_idx = idx0 + j
                        break
            if close_ic is None:
                close_ic = (last_legs[0] - last_legs[1]) + (last_legs[2] - last_legs[3])
            cost += sum(
                _charges(px, sd, td)
                for px, sd in (
                    (last_legs[0], "BUY"),
                    (last_legs[1], "SELL"),
                    (last_legs[2], "BUY"),
                    (last_legs[3], "SELL"),
                )
            )
            net_inr = (ic_cr0 - close_ic) * lot_size - cost
            r_val = net_inr / (risk_ic * lot_size)

        if r_val is not None and np.isfinite(r_val):
            last_exit_idx = exit_idx
            outcomes.append(
                {
                    "entry_ts": str(s0["dt"]),
                    "exit_ts": str(snapshots[min(exit_idx, len(snapshots) - 1)]["dt"]),
                    "structure": struct_u,
                    "net_r": round(float(r_val), 4),
                }
            )

    r_vals = [o["net_r"] for o in outcomes]
    n_tr = len(r_vals)
    wins = sum(1 for r in r_vals if r > 0)
    losses = sum(1 for r in r_vals if r <= 0)
    gross_p = sum(r for r in r_vals if r > 0)
    gross_l = abs(sum(r for r in r_vals if r <= 0))
    pf = round(gross_p / gross_l, 3) if gross_l > 0 else (99.0 if gross_p > 0 else 0.0)
    cal = n_tr >= 30 and losses > 0 and wins > 0
    return {
        "status": "CALIBRATED" if cal else "UNCALIBRATED",
        "structure": struct_u,
        "provenance": "WAREHOUSE_OPTION_CHAIN_TAPE",
        "trades": n_tr,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / n_tr) * 100.0, 2) if n_tr > 0 else None,
        "net_expectancy_r": round(float(np.mean(r_vals)), 4) if n_tr > 0 else None,
        "profit_factor": pf if n_tr > 0 else None,
        "outcomes": outcomes,
    }


def replay_bars_through_bus(
    bars_df: pd.DataFrame,
    *,
    symbol: str,
    exchange: str = "NSE",
    interval: str = "5m",
    bus: Any = None,
    as_of_ts: Optional[datetime] = None,
) -> list[Any]:
    """
    Replay historical bars into `MarketEventBus` using identical `BarEvent` schema as live streams.
    Respects point-in-time cutoff `as_of_ts` so future bars are never replayed.
    """
    from market.event_bus import BarEvent, get_market_event_bus
    from storage.market_lake import session_regime_tag_for_date

    target_bus = bus or get_market_event_bus()
    if bars_df is None or bars_df.empty:
        return []
    df = bars_df.copy()
    if "ts" in df.columns and not isinstance(df.index, pd.DatetimeIndex):
        df = df.set_index(pd.to_datetime(df["ts"]))
    elif not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index)
    if df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    if as_of_ts is not None:
        cutoff = pd.Timestamp(as_of_ts)
        if cutoff.tz is not None:
            cutoff = cutoff.tz_localize(None)
        df = df.loc[df.index <= cutoff]

    events: list[BarEvent] = []
    for ts_val, row in df.sort_index().iterrows():
        dt_val = ts_val.to_pydatetime()
        ev = BarEvent(
            symbol=str(symbol).upper().strip(),
            exchange=str(exchange).upper().strip(),
            interval=str(interval).lower().strip(),
            ts=dt_val,
            open=float(row.get("open", row.get("close", 0.0))),
            high=float(row.get("high", row.get("close", 0.0))),
            low=float(row.get("low", row.get("close", 0.0))),
            close=float(row.get("close", 0.0)),
            volume=float(row.get("volume", 0.0) or 0.0),
            oi=float(row.get("oi", 0.0) or 0.0),
            official_close=(
                float(row["official_close"])
                if "official_close" in row and pd.notna(row["official_close"])
                else float(row.get("close", 0.0))
            ),
            expiry_settlement_price=(
                float(row["expiry_settlement_price"])
                if "expiry_settlement_price" in row and pd.notna(row["expiry_settlement_price"])
                else None
            ),
            session_regime_tag=str(
                row.get("session_regime_tag") or session_regime_tag_for_date(dt_val)
            ),
            provenance="REPLAY_BAR",
            seq=target_bus.next_seq(),
        )
        target_bus.publish_nowait(ev)
        events.append(ev)
    target_bus.drain_once(max_events=len(events) + 16)
    return events


def replay_option_chain_through_bus(
    snapshots: Sequence[dict[str, Any]],
    *,
    underlying: str,
    bus: Any = None,
) -> list[Any]:
    """Emit historical option-chain snapshots through `MarketEventBus` with live `OptionChainEvent` schema."""
    from config.constants import IST_ZONE as _IST_Z
    from market.event_bus import OptionChainEvent, get_market_event_bus

    target_bus = bus or get_market_event_bus()
    events: list[OptionChainEvent] = []
    for snap in snapshots:
        dt_raw = snap.get("dt") or snap.get("ts")
        dt_val = (
            pd.Timestamp(dt_raw).to_pydatetime()
            if dt_raw is not None
            else datetime.now(_IST_Z).replace(tzinfo=None)
        )
        contracts = tuple(list(snap.get("ce", [])) + list(snap.get("pe", [])))
        ev = OptionChainEvent(
            underlying=str(underlying).upper().strip(),
            expiry_date=str(snap.get("expiry_date") or snap.get("expiry") or ""),
            spot_price=float(snap.get("spot", 0.0) or 0.0),
            ts=dt_val,
            contracts=contracts,
            provenance="REPLAY_OPTION_CHAIN",
            seq=target_bus.next_seq(),
        )
        target_bus.publish_nowait(ev)
        events.append(ev)
    target_bus.drain_once(max_events=len(events) + 16)
    return events
