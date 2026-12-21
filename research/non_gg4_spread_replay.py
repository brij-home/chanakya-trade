"""research/non_gg4_spread_replay.py — Reusable 280-Expiry Defined-Risk Spread Replay for Non-GG4 Detectors.

Reuses canonical DuckDB lake loaders and spread settlement helpers from
``research/gg4_replay.py`` and ``research/gg4_session.py`` (zero duplication, zero API calls).
Evaluates top 30m non-GG4 detectors (`ORB_BREAKOUT`, `GAMMA_BLAST`, `VWAP_PULLBACK`,
`STRAT_CONTEXT_FILTERED`) mapped onto real matched `CE`/`PE` vertical spreads from
`lake/fno_history` under Apr-2026 STT (`0.15%`), Fyers Prime (`Rs 15/order`),
1.0x vs 1.5x slippage stress, `(date, direction)` deduplication, DSR-L, DSR-LS, and N_eff.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import date, time as dt_time
from typing import Any, Optional, Sequence

import numpy as np
import pandas as pd

from alpha.vrp import compute_realized_vol_20d
from config.constants import BSE_INDEX_OPTION_ROOTS
from engine.detector_tournament import DETECTOR_FAMILIES, _apply_execution_delay
from engine.statistical_governance import (
    compute_deflated_sharpe_ratio,
    compute_effective_num_trials,
)
from market.calendar import get_trading_dte
from market.instruments import get_fno_lot_size
from market.rule_schedule import intraday_squareoff_cutoff
from research.accelerated_replay import (
    ReplayTradeRecord,
    _extract_atm_iv_and_skew,
)
from research.gg4_replay import _list_opt_month_partitions, _load_index_spot_bars
from research.gg4_session import (
    ALL_GG4_INDICES,
    GG4ReplayConfig,
    _build_session_chain_index,
    _pick_strike_by_delta,
    _settle_spread_trade,
    _simulate_exit_walk,
)
from storage.market_lake import DuckDBMarketLake, get_market_lake

TARGET_NON_GG4_FAMILIES: tuple[str, ...] = (
    "ORB_BREAKOUT",
    "GAMMA_BLAST",
    "VWAP_PULLBACK",
    "STRAT_CONTEXT_FILTERED",
)
_REQUIRED_OPT_COLS = frozenset(
    ("ts", "symbol", "underlying", "expiry_date", "strike", "option_type", "close")
)


@dataclass(frozen=True)
class SpreadFamilySummary:
    family: str
    raw_trades: int
    dedup_obs: int
    win_rate_pct: float
    net_expectancy_r: float
    profit_factor: float
    net_pnl_inr: float
    charges_inr: float
    slippage_inr: float
    dsr_l: Optional[float]
    dsr_ls: Optional[float]
    min_trl: Optional[int]
    stress_1_5x_pf: float
    stress_1_5x_net_r: float


def _resample_30m_spot(df_5m: pd.DataFrame) -> pd.DataFrame:
    if df_5m is None or df_5m.empty:
        return pd.DataFrame()
    clean = df_5m.between_time("09:15", "15:25")
    r = (
        clean.resample("30min")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna()
    )
    return r.between_time("09:15", "15:00")


def _build_30m_signal_map(
    bars_30m: dict[str, pd.DataFrame],
    families: Sequence[str],
) -> dict[str, dict[str, dict[pd.Timestamp, str]]]:
    """Precompute causal 30m signals once per (family, underlying, timestamp -> direction)."""
    out: dict[str, dict[str, dict[pd.Timestamp, str]]] = {}
    for fam in families:
        fn = DETECTOR_FAMILIES.get(fam)
        if fn is None:
            continue
        fam_map: dict[str, dict[pd.Timestamp, str]] = {}
        for sym, df30 in bars_30m.items():
            if df30.empty or len(df30) < 40:
                continue
            ts_dir: dict[pd.Timestamp, str] = {}
            for direction in ("BULLISH", "BEARISH"):
                try:
                    raw = fn(df30, direction=direction)
                    delayed = _apply_execution_delay(raw, len(df30), 1)
                except Exception:
                    delayed = []
                for idx in delayed:
                    ts_val = pd.Timestamp(df30.index[idx])
                    # Preserve first unambiguous direction if rare collision occurs
                    if ts_val not in ts_dir:
                        ts_dir[ts_val] = direction
            fam_map[sym] = ts_dir
        out[fam] = fam_map
    return out


def _compute_pf(pnls: Sequence[float]) -> float:
    gw = sum(x for x in pnls if x > 0.0)
    gl = abs(sum(x for x in pnls if x <= 0.0))
    if gl <= 1e-9:
        return round(gw, 3) if gw > 0 else 0.0
    return round(gw / gl, 3)


def run_non_gg4_spread_replay(
    *,
    lake: Optional[DuckDBMarketLake] = None,
    families: Sequence[str] = TARGET_NON_GG4_FAMILIES,
    underlyings: Sequence[str] = ALL_GG4_INDICES,
    slippage_mult: float = 1.0,
    max_months: Optional[int] = None,
    prefer_credit_when_vrp_pos: bool = True,
) -> dict[str, Any]:
    """Replay causal 30m non-GG4 signals on real 280-expiry defined-risk vertical spreads."""
    active_lake = lake or get_market_lake()
    bars_5m, bars_day = _load_index_spot_bars(active_lake, underlyings)
    bars_30m = {u: _resample_30m_spot(df) for u, df in bars_5m.items()}
    sig_map = _build_30m_signal_map(bars_30m, families)

    cfg = GG4ReplayConfig(
        underlyings=tuple(underlyings),
        base_half_spread_bps=8.0 * float(slippage_mult),
        mpp_impact_bps=4.0 * float(slippage_mult),
        persist_tco_logs=False,
    )
    partitions = _list_opt_month_partitions(active_lake)
    if max_months is not None and max_months > 0:
        partitions = partitions[: int(max_months)]

    u_list = [u.upper() for u in underlyings]
    ph = ", ".join("?" for _ in u_list)
    seen_session_expiries: dict[tuple[str, date], str] = {}
    all_trades: list[ReplayTradeRecord] = []

    con = active_lake._open_duckdb()
    try:
        for _ym, exch, leaf_dir in partitions:
            glob_p = (leaf_dir / "*.parquet").as_posix().replace("'", "''")
            cols = {
                str(r[0]).lower()
                for r in con.execute(
                    f"DESCRIBE SELECT * FROM read_parquet('{glob_p}', union_by_name=true)"
                ).fetchall()
            }
            if not _REQUIRED_OPT_COLS.issubset(cols):
                continue
            opt_cols = [
                "ts",
                "symbol",
                "upper(underlying) AS underlying",
                "expiry_date",
                "strike",
                "upper(option_type) AS option_type",
                "close",
                "oi" if "oi" in cols else "0.0 AS oi",
                "iv" if "iv" in cols else "NULL AS iv",
                "delta" if "delta" in cols else "NULL AS delta",
                "gamma" if "gamma" in cols else "NULL AS gamma",
            ]
            df_m = con.execute(
                f"SELECT {', '.join(opt_cols)} FROM read_parquet('{glob_p}', union_by_name=true) "
                f"WHERE underlying IS NOT NULL AND expiry_date IS NOT NULL "
                f"AND upper(underlying) IN ({ph}) AND upper(option_type) IN ('CE', 'PE') "
                f"ORDER BY underlying ASC, expiry_date ASC, ts ASC",
                u_list,
            ).df()
            if df_m is None or df_m.empty:
                continue
            df_m["ts"] = pd.to_datetime(df_m["ts"])
            if df_m["ts"].dt.tz is not None:
                df_m["ts"] = df_m["ts"].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
            df_m["sess_date"] = df_m["ts"].dt.date

            for (und, exp_str), grp_exp in df_m.groupby(["underlying", "expiry_date"], sort=True):
                if not exp_str or und not in bars_5m or und not in bars_day:
                    continue
                exp_d = date.fromisoformat(str(exp_str))
                cal_exch = "BSE" if und in BSE_INDEX_OPTION_ROOTS else "NSE"
                spot_all, day_all = bars_5m[und], bars_day[und]
                # Pre-index full expiry chain ONCE for multi-day carry exit simulation
                ts_keys_exp, snaps_exp = _build_session_chain_index(grp_exp)
                if not ts_keys_exp:
                    continue

                for sess_d, grp_day in grp_exp.groupby("sess_date", sort=True):
                    if sess_d > exp_d:
                        continue
                    dte_tr = get_trading_dte(sess_d, exp_d, exchange=cal_exch)
                    if dte_tr < 1:  # Non-0DTE carry spreads (avoids GG4 0DTE slot overlap)
                        continue
                    prev_exp = seen_session_expiries.get((und, sess_d))
                    if prev_exp is not None and prev_exp != str(exp_str):
                        continue
                    seen_session_expiries[(und, sess_d)] = str(exp_str)

                    daily_prior = day_all.loc[day_all.index.date < sess_d]
                    if len(daily_prior) < 21:
                        continue
                    rv20 = compute_realized_vol_20d(daily_prior)
                    if rv20 is None or rv20 <= 0:
                        continue
                    # Allow carry up to 14:55 IST on expiry day (multi-day vertical inside expiry tape)
                    exp_spot_bars = spot_all.loc[
                        (spot_all.index.date >= sess_d) & (spot_all.index.date <= exp_d)
                    ]
                    if exp_spot_bars.empty:
                        continue
                    lot_sz = get_fno_lot_size(und, expiry_date=exp_d)
                    sq_t = min(
                        intraday_squareoff_cutoff(exp_d, is_derivative=True), dt_time(14, 55)
                    )
                    day_closes = exp_spot_bars["close"].to_numpy(dtype=np.float64)
                    ema20_arr = (
                        pd.Series(day_closes)
                        .ewm(span=20, adjust=False)
                        .mean()
                        .to_numpy(dtype=np.float64)
                    )
                    bar_pos_map = {
                        pd.Timestamp(t): idx for idx, t in enumerate(exp_spot_bars.index)
                    }

                    for fam in families:
                        fam_ts_dir = (sig_map.get(fam) or {}).get(und) or {}
                        if not fam_ts_dir:
                            continue
                        fired_today = False
                        for sig_ts, direction in sorted(fam_ts_dir.items()):
                            if fired_today or sig_ts.date() != sess_d:
                                continue
                            # Match first available 5m bar >= 30m signal timestamp
                            entry_pos = bar_pos_map.get(sig_ts)
                            if entry_pos is None:
                                cands_p = [
                                    p
                                    for t, p in bar_pos_map.items()
                                    if t >= sig_ts and t.date() == sess_d
                                ]
                                entry_pos = min(cands_p) if cands_p else None
                            if entry_pos is None:
                                continue
                            snap_pos = bisect.bisect_right(ts_keys_exp, sig_ts) - 1
                            snap = snaps_exp[ts_keys_exp[snap_pos]] if snap_pos >= 0 else None
                            if not snap:
                                continue
                            spot = float(day_closes[entry_pos])
                            atm_iv, _ = _extract_atm_iv_and_skew(snap, spot)
                            if atm_iv is None or atm_iv <= 0:
                                continue
                            vrp = float(atm_iv - rv20)
                            is_bull = direction == "BULLISH"
                            use_credit = bool(prefer_credit_when_vrp_pos and vrp > 1.5)
                            slip_bps = cfg.base_half_spread_bps + cfg.mpp_impact_bps * float(
                                np.clip(max(rv20, atm_iv) / 15.0, 0.85, 2.25)
                            )

                            if use_credit:
                                ot = "PE" if is_bull else "CE"
                                short_leg = _pick_strike_by_delta(
                                    snap, opt_type=ot, target_abs_delta=0.25
                                )
                                long_leg = (
                                    _pick_strike_by_delta(
                                        snap,
                                        opt_type=ot,
                                        target_abs_delta=0.10,
                                        max_strike=(short_leg["strike"] - 1.0 if is_bull else None),
                                        min_strike=(
                                            short_leg["strike"] + 1.0 if not is_bull else None
                                        ),
                                    )
                                    if short_leg
                                    else None
                                )
                                if not short_leg or not long_leg:
                                    continue
                                cred = float(short_leg["ltp"]) - float(long_leg["ltp"])
                                width = abs(float(short_leg["strike"]) - float(long_leg["strike"]))
                                if cred < 6.0 or width <= cred + 10.0:
                                    continue
                                legs = [(short_leg, "SELL"), (long_leg, "BUY")]
                                qty = lot_sz * 2
                                ex_ts, ex_marks = _simulate_exit_walk(
                                    legs=legs,
                                    flow_type="NET_CREDIT",
                                    sl_prem=cred * 1.65,
                                    tp_prem=cred * 0.40,
                                    entry_idx=entry_pos,
                                    spot_bars=exp_spot_bars,
                                    ema20_arr=ema20_arr,
                                    snaps_by_ts=snaps_exp,
                                    ts_keys=ts_keys_exp,
                                    sq_time=sq_t,
                                    spot_trail_dir=None,
                                )
                                all_trades.append(
                                    _settle_spread_trade(
                                        sleeve=fam,
                                        underlying=und,
                                        opt_exchange=exch,
                                        expiry_date=str(exp_str),
                                        session_date=sess_d,
                                        trigger_ts=pd.Timestamp(exp_spot_bars.index[entry_pos]),
                                        exit_ts=ex_ts,
                                        structure="BULL_PUT_SPREAD"
                                        if is_bull
                                        else "BEAR_CALL_SPREAD",
                                        regime="VRP_POS_CARRY",
                                        legs=legs,
                                        entry_marks={c["symbol"]: float(c["ltp"]) for c, _ in legs},
                                        exit_marks=ex_marks,
                                        quantity=qty,
                                        risk_inr=max(1000.0, cred * 0.65 * qty),
                                        slippage_bps=slip_bps,
                                        features={"vrp": round(vrp, 3), "dte": float(dte_tr)},
                                        cfg=cfg,
                                    )
                                )
                            else:
                                ot = "CE" if is_bull else "PE"
                                long_leg = _pick_strike_by_delta(
                                    snap, opt_type=ot, target_abs_delta=0.60
                                )
                                short_leg = (
                                    _pick_strike_by_delta(
                                        snap,
                                        opt_type=ot,
                                        target_abs_delta=0.25,
                                        min_strike=(long_leg["strike"] + 1.0 if is_bull else None),
                                        max_strike=(
                                            long_leg["strike"] - 1.0 if not is_bull else None
                                        ),
                                    )
                                    if long_leg
                                    else None
                                )
                                if not long_leg or not short_leg:
                                    continue
                                deb = float(long_leg["ltp"]) - float(short_leg["ltp"])
                                width = abs(float(long_leg["strike"]) - float(short_leg["strike"]))
                                if deb < 5.0 or (width - deb) < deb * 0.50:
                                    continue
                                legs = [(long_leg, "BUY"), (short_leg, "SELL")]
                                qty = lot_sz * 2
                                ex_ts, ex_marks = _simulate_exit_walk(
                                    legs=legs,
                                    flow_type="NET_DEBIT",
                                    sl_prem=deb * 0.55,
                                    tp_prem=min(width, deb * 2.35),
                                    entry_idx=entry_pos,
                                    spot_bars=exp_spot_bars,
                                    ema20_arr=ema20_arr,
                                    snaps_by_ts=snaps_exp,
                                    ts_keys=ts_keys_exp,
                                    sq_time=sq_t,
                                    spot_trail_dir=direction,
                                    spot_trail_bars=4,
                                )
                                all_trades.append(
                                    _settle_spread_trade(
                                        sleeve=fam,
                                        underlying=und,
                                        opt_exchange=exch,
                                        expiry_date=str(exp_str),
                                        session_date=sess_d,
                                        trigger_ts=pd.Timestamp(exp_spot_bars.index[entry_pos]),
                                        exit_ts=ex_ts,
                                        structure="BULL_CALL_SPREAD"
                                        if is_bull
                                        else "BEAR_PUT_SPREAD",
                                        regime="DEBIT_CARRY",
                                        legs=legs,
                                        entry_marks={c["symbol"]: float(c["ltp"]) for c, _ in legs},
                                        exit_marks=ex_marks,
                                        quantity=qty,
                                        risk_inr=max(1000.0, deb * 0.45 * qty),
                                        slippage_bps=slip_bps,
                                        features={"vrp": round(vrp, 3), "dte": float(dte_tr)},
                                        cfg=cfg,
                                    )
                                )
                            fired_today = True
    finally:
        con.close()

    by_fam: dict[str, list[ReplayTradeRecord]] = {f: [] for f in families}
    for t in all_trades:
        by_fam.setdefault(t.sleeve, []).append(t)

    daily_maps: dict[str, dict[str, float]] = {}
    summary: dict[str, dict[str, Any]] = {}
    for fam in families:
        ts = by_fam.get(fam, [])
        if not ts:
            summary[fam] = {"raw_trades": 0}
            continue
        df_t = pd.DataFrame(
            [
                {
                    "d": t.trigger_time[:10],
                    "dir": "BULL" if ("CALL" in t.structure or "BULL" in t.structure) else "BEAR",
                    "net_r": t.net_r,
                    "pnl": t.net_pnl_inr,
                    "chg": t.charges_inr,
                    "slip": t.slippage_inr,
                    "yr": int(t.trigger_time[:4]),
                }
                for t in ts
            ]
        )
        dedup = df_t.groupby(["d", "dir"], as_index=False)["net_r"].mean()
        d_map = df_t.groupby("d")["net_r"].mean().to_dict()
        daily_maps[fam] = d_map
        rs = dedup["net_r"].to_numpy(dtype=float)
        r25 = dedup[dedup["d"] < "2026-01-01"]["net_r"].to_numpy(dtype=float)
        r26 = dedup[dedup["d"] >= "2026-01-01"]["net_r"].to_numpy(dtype=float)
        dsr_r = compute_deflated_sharpe_ratio(rs, n_trials=len(families), min_obs=20)
        summary[fam] = {
            "raw_trades": len(ts),
            "dedup_obs": len(dedup),
            "win_rate_pct": round(100.0 * float(np.mean(rs > 0)), 2),
            "net_expectancy_r": round(float(np.mean(rs)), 4),
            "r_2024_25": round(float(np.mean(r25)), 4) if len(r25) else None,
            "r_2026_oos": round(float(np.mean(r26)), 4) if len(r26) else None,
            "profit_factor": _compute_pf(df_t["pnl"].tolist()),
            "net_pnl_inr": round(float(df_t["pnl"].sum()), 2),
            "charges_inr": round(float(df_t["chg"].sum()), 2),
            "slippage_inr": round(float(df_t["slip"].sum()), 2),
            "dsr_l": dsr_r.dsr_probability,
            "dsr_ls": dsr_r.dsr_ls_probability,
            "min_trl": dsr_r.min_trl,
        }

    n_eff = float(len(families))
    combo_dsr = None
    if len(daily_maps) >= 2:
        mat_df = pd.DataFrame({k: pd.Series(v) for k, v in daily_maps.items()}).fillna(0.0)
        n_eff = compute_effective_num_trials(mat_df.to_numpy().T)
        combo_d = mat_df.mean(axis=1)
        combo_nz = combo_d[combo_d != 0.0].to_numpy(dtype=float)
        c_res = compute_deflated_sharpe_ratio(combo_nz, n_trials=n_eff, min_obs=20)
        combo_dsr = {
            "active_days": len(combo_nz),
            "mean_net_r": round(float(np.mean(combo_nz)), 4),
            "sr_obs": c_res.sr_observed,
            "dsr_l_neff": c_res.dsr_probability,
            "dsr_ls_neff": c_res.dsr_ls_probability,
            "min_trl_neff": c_res.min_trl,
        }

    return {
        "slippage_mult": slippage_mult,
        "prefer_credit_when_vrp_pos": prefer_credit_when_vrp_pos,
        "total_trades": len(all_trades),
        "n_eff_trials": n_eff,
        "combo_portfolio": combo_dsr,
        "families": summary,
    }


if __name__ == "__main__":
    import json

    from config.encoding import fix_windows_console

    fix_windows_console()
    res = run_non_gg4_spread_replay()
    print(json.dumps(res, indent=2))
