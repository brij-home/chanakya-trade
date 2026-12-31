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

from datetime import datetime
import logging
import re
from typing import Any, Optional, Sequence

import numpy as np
import pandas as pd

from engine.charges import calculate_transaction_charges
from market.ohlcv_utils import ensure_tz_naive_index, ensure_tz_naive_series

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
    df = ensure_tz_naive_index(df)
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
            index=pd.DatetimeIndex(
                ensure_tz_naive_series(t_idx.loc[valid_mask], tz_convert="Asia/Kolkata")
            ),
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
                    out = ensure_tz_naive_index(df_direct.copy())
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
                            df_out = ensure_tz_naive_index(df_hw.copy())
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
    skip_dead_bars: bool = False,
    min_risk_pct: float = 0.0,
    eod_exit: bool = False,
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
    vol_arr = bars[cols["volume"]].to_numpy(dtype=np.float64) if "volume" in cols else None
    has_dt_idx = isinstance(bars.index, pd.DatetimeIndex)
    date_arr = bars.index.date if has_dt_idx else None
    n_bars = len(close_arr)
    slip_frac = max(0.0, float(slippage_bps)) / 10_000.0
    is_short = str(direction).upper() in ("BEARISH", "SHORT", "SELL")
    ch_exch = "BSE" if str(exchange).upper() in ("BSE", "BFO") else "NSE"

    if risk_series is not None:
        risk_arr = risk_series.to_numpy(dtype=np.float64)
    else:
        from analysis.technical import atr_array

        risk_arr = atr_array(
            high_arr, low_arr, close_arr, period=14, smoothing="wilder", min_periods=1
        )
    if min_risk_pct > 0.0:
        risk_arr = np.maximum(risk_arr, close_arr * float(min_risk_pct))

    outcomes: list[dict[str, Any]] = []
    last_exit_bar = -1

    for raw_idx in sorted(set(int(i) for i in entry_indices)):
        if raw_idx < 0 or raw_idx >= n_bars - 1:
            continue
        # Non-overlapping path guard (purge overlapping signal entries inside active trade window)
        if raw_idx <= last_exit_bar:
            continue
        if skip_dead_bars:
            if vol_arr is not None and (
                not np.isfinite(vol_arr[raw_idx]) or float(vol_arr[raw_idx]) <= 0.0
            ):
                continue
            if float(high_arr[raw_idx]) <= float(low_arr[raw_idx]):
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
        entry_date = date_arr[raw_idx] if (eod_exit and date_arr is not None) else None

        for b in range(raw_idx + 1, end_bar + 1):
            if entry_date is not None and date_arr[b] != entry_date:
                exit_bar = b - 1
                raw_exit = float(close_arr[exit_bar])
                barrier_hit = "EOD_EXIT"
                break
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
        raw_gross_pnl = (raw_entry - raw_exit if is_short else raw_exit - raw_entry) * quantity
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
                price=buy_px, quantity=quantity, segment=charge_seg, side="BUY", exchange=ch_exch
            ).total_charges
            + calculate_transaction_charges(
                price=sell_px, quantity=quantity, segment=charge_seg, side="SELL", exchange=ch_exch
            ).total_charges
        )
        net_pnl = gross_pnl - charges
        risk_denom = max(unit_risk * quantity, 1e-9)
        gross_r = raw_gross_pnl / risk_denom
        net_r = net_pnl / risk_denom
        cost_r = gross_r - net_r
        outcomes.append(
            {
                "entry_idx": raw_idx,
                "exit_idx": exit_bar,
                "barrier": barrier_hit,
                "gross_r": round(float(gross_r), 4),
                "cost_r": round(float(cost_r), 4),
                "net_r": round(float(net_r), 4),
                "charges": round(charges, 4),
            }
        )

    r_vals = [o["net_r"] for o in outcomes]
    g_vals = [o["gross_r"] for o in outcomes]
    c_vals = [o["cost_r"] for o in outcomes]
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
        "gross_expectancy_r": round(float(np.mean(g_vals)), 4) if n_trades > 0 else None,
        "cost_expectancy_r": round(float(np.mean(c_vals)), 4) if n_trades > 0 else None,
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
    skip_dead_bars: bool = False,
    min_risk_pct: float = 0.0,
    eod_exit: bool = False,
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
            cost_aware_be=cost_aware_be,
            exchange=exchange,
            skip_dead_bars=skip_dead_bars,
            min_risk_pct=min_risk_pct,
            eod_exit=eod_exit,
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


def combinatorial_purged_cv_pbo(
    variant_returns: Sequence[Sequence[float]],
    *,
    n_groups: int = 6,
    purge_bars: int = 1,
) -> dict[str, Any]:
    """
    Estimate Probability of Backtest Overfitting (PBO) using Combinatorial Purged Cross-Validation
    across `n_groups` chronological blocks of variant return trials (Bailey et al.), with explicit
    boundary purging between IS and OOS blocks.
    """
    from itertools import combinations

    if not variant_returns or len(variant_returns) < 2:
        return {"status": "UNCALIBRATED", "pbo": None, "combinations": 0}
    min_len = min(len(r) for r in variant_returns)
    eff_groups = max(4, min(int(n_groups), min_len // 2))
    if min_len < eff_groups * 2:
        return {"status": "UNCALIBRATED", "pbo": None, "combinations": 0}

    mat = np.asarray([list(r)[:min_len] for r in variant_returns], dtype=float)
    idx_groups = np.array_split(np.arange(min_len), eff_groups)
    half = eff_groups // 2
    purge_w = max(0, int(purge_bars))
    logits: list[float] = []
    overfit_count = 0

    for is_groups in combinations(range(eff_groups), half):
        oos_groups = [g for g in range(eff_groups) if g not in is_groups]
        raw_is = np.concatenate([idx_groups[g] for g in is_groups])
        oos_idx = np.concatenate([idx_groups[g] for g in oos_groups])
        if purge_w > 0 and len(oos_idx) > 0:
            # Purge IS observations within +/- purge_w of any OOS block boundary
            oos_bounds: set[int] = set()
            for g in oos_groups:
                blk = idx_groups[g]
                if len(blk) > 0:
                    for b_val in (int(blk[0]), int(blk[-1])):
                        for off in range(-purge_w, purge_w + 1):
                            oos_bounds.add(b_val + off)
            is_idx = np.array([i for i in raw_is if int(i) not in oos_bounds], dtype=int)
            if len(is_idx) < 4:
                is_idx = raw_is
        else:
            is_idx = raw_is

        def _sharpe_vec(sub: np.ndarray) -> np.ndarray:
            mu = np.mean(sub, axis=1)
            sd = np.std(sub, axis=1, ddof=1)
            return np.where(sd > 1e-9, mu / sd, 0.0)

        is_scores = _sharpe_vec(mat[:, is_idx])
        oos_scores = _sharpe_vec(mat[:, oos_idx])
        best_is = int(np.argmax(is_scores))
        rank_oos = float(np.sum(oos_scores <= oos_scores[best_is])) / float(len(oos_scores) + 1)
        rank_oos = min(0.99, max(0.01, rank_oos))
        logits.append(float(np.log(rank_oos / (1.0 - rank_oos))))
        if rank_oos < 0.5:
            overfit_count += 1

    n_comb = len(logits)
    pbo = overfit_count / float(n_comb)
    return {
        "status": "CALIBRATED",
        "pbo": round(pbo, 4),
        "combinations": n_comb,
        "median_logit": round(float(np.median(logits)), 4),
        "is_overfit_risk": bool(pbo > 0.50),
    }
