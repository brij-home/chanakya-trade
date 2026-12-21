"""research/portfolio_dsr_sweep.py — Single-Pass 280-Expiry Combined GG4 + Non-GG4 DSR Sweep.

Loads `lake/fno_history` + index spot ONCE into memory and evaluates:
  1. Baseline GG4 (S1..S4 with SSOT S2_SL_CREDIT_MULT=0.70 & hydrated meta-features)
  2. GAMMA_BLAST / ORB_BREAKOUT / STRAT_CONTEXT_FILTERED / LEVEL_ARMED_TRIGGER
     30m pure DEBIT_VERTICAL carry sweeps (trail bars, lot scaling, limit-chase vs crossing,
     min expected-move-to-cost gate, 1.0x vs 1.5x slippage stress)
  3. Combined orthogonal portfolio metrics: daily correlation, N_eff, Sharpe, Max DD%,
     2024-25 vs 2026 Blind OOS, DSR-L (2014), DSR-LS (2026), and MinTRL.

Zero Fyers Prime API calls — 100% local DuckDB Parquet.
"""

from __future__ import annotations

import bisect
import json
from datetime import date, time as dt_time
from typing import Any, Sequence

import numpy as np
import pandas as pd

from alpha.vrp import compute_realized_vol_20d
from config.constants import BSE_INDEX_OPTION_ROOTS
from config.encoding import fix_windows_console
from config.quant_policy import S2_SL_CREDIT_MULT
from engine.detector_tournament import DETECTOR_FAMILIES, _apply_execution_delay
from engine.statistical_governance import (
    compute_deflated_sharpe_ratio,
    compute_effective_num_trials,
)
from market.calendar import get_trading_dte
from market.instruments import get_fno_lot_size
from market.rule_schedule import intraday_squareoff_cutoff
from research.accelerated_replay import ReplayTradeRecord, _extract_atm_iv_and_skew
from research.gg4_replay import _list_opt_month_partitions, _load_index_spot_bars
from research.gg4_session import (
    ALL_GG4_INDICES,
    GG4ReplayConfig,
    _build_session_chain_index,
    _pick_strike_by_delta,
    _settle_spread_trade,
    _simulate_exit_walk,
    evaluate_gg4_session,
)
from research.non_gg4_spread_replay import _compute_pf, _resample_30m_spot
from storage.market_lake import get_market_lake

_REQUIRED_OPT_COLS = frozenset(
    ("ts", "symbol", "underlying", "expiry_date", "strike", "option_type", "close")
)
_SWEEP_FAMILIES: tuple[str, ...] = (
    "GAMMA_BLAST",
    "ORB_BREAKOUT",
    "STRAT_CONTEXT_FILTERED",
    "LEVEL_ARMED_TRIGGER",
)


def _precompute_signals_30m(
    bars_30m: dict[str, pd.DataFrame], families: Sequence[str]
) -> dict[tuple[str, str, date], list[tuple[pd.Timestamp, str]]]:
    """O(1) lookup keyed by `(family, underlying, session_date)` -> sorted `(ts, direction)`."""
    out: dict[tuple[str, str, date], list[tuple[pd.Timestamp, str]]] = {}
    for fam in families:
        fn = DETECTOR_FAMILIES.get(fam)
        if fn is None:
            continue
        for sym, df30 in bars_30m.items():
            if df30.empty or len(df30) < 40:
                continue
            ts_dir: dict[pd.Timestamp, str] = {}
            for d in ("BULLISH", "BEARISH"):
                try:
                    raw = (
                        fn(df30, direction=d, max_eval_bars=4000)
                        if fam == "LEVEL_ARMED_TRIGGER"
                        else fn(df30, direction=d)
                    )
                    delayed = _apply_execution_delay(raw, len(df30), 1)
                except Exception:
                    delayed = []
                for idx in delayed:
                    tv = pd.Timestamp(df30.index[idx])
                    if tv not in ts_dir:
                        ts_dir[tv] = d
            for tv, d in sorted(ts_dir.items()):
                out.setdefault((fam, sym, tv.date()), []).append((tv, d))
    return out


def _estimate_debit_roundtrip_cost_per_unit(
    entry_debit: float, *, quantity: int, opt_exchange: str, slippage_bps: float
) -> float:
    """Quick conservative roundtrip friction estimate (Rs/unit) for edge-to-cost gating."""
    qty = max(1, int(quantity))
    # 4 orders x Rs 15 Prime brokerage + 18% GST + ~0.20% STT/exch/stamp + slippage on 2 legs
    fixed_rs = 4.0 * 15.0 * 1.18
    pct_rs = entry_debit * qty * (0.0022 + 4.0 * (slippage_bps / 10_000.0))
    return (fixed_rs + pct_rs) / qty


def _run_family_config(
    *,
    fam: str,
    sessions_cache: list[dict[str, Any]],
    sig_by_day: dict[tuple[str, str, date], list[tuple[pd.Timestamp, str]]],
    cfg_slip_mult: float,
    spot_trail_bars: int,
    sl_frac: float,
    tp_mult: float,
    num_lots: int,
    min_edge_cost_ratio: float,
) -> list[ReplayTradeRecord]:
    cfg = GG4ReplayConfig(
        underlyings=ALL_GG4_INDICES,
        base_half_spread_bps=8.0 * cfg_slip_mult,
        mpp_impact_bps=4.0 * cfg_slip_mult,
        persist_tco_logs=False,
        s2_sl_credit_mult=S2_SL_CREDIT_MULT,
    )
    trades: list[ReplayTradeRecord] = []
    for sess in sessions_cache:
        dte_tr = sess["dte_tr"]
        if dte_tr < 1:
            continue
        und = sess["und"]
        sess_d = sess["sess_d"]
        day_sigs = sig_by_day.get((fam, und, sess_d))
        if not day_sigs:
            continue
        exp_spot = sess["exp_spot"]
        bar_pos_map = sess["bar_pos_map"]
        ts_keys_exp = sess["ts_keys_exp"]
        snaps_exp = sess["snaps_exp"]
        rv20 = sess["rv20"]
        day_closes = sess["day_closes"]
        ema20_arr = sess["ema20_arr"]
        lot_sz = sess["lot_sz"]
        sq_t = sess["sq_t"]
        exch = sess["exch"]
        exp_str = sess["exp_str"]

        for sig_ts, direction in day_sigs:
            entry_pos = bar_pos_map.get(sig_ts)
            if entry_pos is None:
                cands = [p for t, p in bar_pos_map.items() if t >= sig_ts and t.date() == sess_d]
                entry_pos = min(cands) if cands else None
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
            is_bull = direction == "BULLISH"
            ot = "CE" if is_bull else "PE"
            long_leg = _pick_strike_by_delta(snap, opt_type=ot, target_abs_delta=0.60)
            short_leg = (
                _pick_strike_by_delta(
                    snap,
                    opt_type=ot,
                    target_abs_delta=0.25,
                    min_strike=(long_leg["strike"] + 1.0 if is_bull else None),
                    max_strike=(long_leg["strike"] - 1.0 if not is_bull else None),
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
            qty = lot_sz * num_lots
            slip_bps = cfg.base_half_spread_bps + cfg.mpp_impact_bps * float(
                np.clip(max(rv20, atm_iv) / 15.0, 0.85, 2.25)
            )
            if min_edge_cost_ratio > 0.0:
                est_cost = _estimate_debit_roundtrip_cost_per_unit(
                    deb, quantity=qty, opt_exchange=exch, slippage_bps=slip_bps
                )
                max_gain = min(width - deb, deb * (tp_mult - 1.0))
                if (max_gain / max(0.05, est_cost)) < min_edge_cost_ratio:
                    continue
            legs = [(long_leg, "BUY"), (short_leg, "SELL")]
            ex_ts, ex_marks = _simulate_exit_walk(
                legs=legs,
                flow_type="NET_DEBIT",
                sl_prem=deb * sl_frac,
                tp_prem=min(width, deb * tp_mult),
                entry_idx=entry_pos,
                spot_bars=exp_spot,
                ema20_arr=ema20_arr,
                snaps_by_ts=snaps_exp,
                ts_keys=ts_keys_exp,
                sq_time=sq_t,
                spot_trail_dir=(direction if spot_trail_bars > 0 else None),
                spot_trail_bars=max(1, spot_trail_bars),
            )
            trades.append(
                _settle_spread_trade(
                    sleeve=fam,
                    underlying=und,
                    opt_exchange=exch,
                    expiry_date=exp_str,
                    session_date=sess_d,
                    trigger_ts=pd.Timestamp(exp_spot.index[entry_pos]),
                    exit_ts=ex_ts,
                    structure="BULL_CALL_SPREAD" if is_bull else "BEAR_PUT_SPREAD",
                    regime="DEBIT_CARRY",
                    legs=legs,
                    entry_marks={c["symbol"]: float(c["ltp"]) for c, _ in legs},
                    exit_marks=ex_marks,
                    quantity=qty,
                    risk_inr=max(1000.0, deb * (1.0 - sl_frac) * qty),
                    slippage_bps=slip_bps,
                    features={"vrp": round(float(atm_iv - rv20), 3), "dte": float(dte_tr)},
                    cfg=cfg,
                )
            )
            break  # max 1 trade per (family, underlying, session)
    return trades


def _summarize_trades(
    name: str, trades: list[ReplayTradeRecord], n_trials: float
) -> dict[str, Any]:
    if not trades:
        return {"name": name, "n": 0}
    df = pd.DataFrame(
        [
            {
                "d": t.trigger_time[:10],
                "pnl": t.net_pnl_inr,
                "r": t.net_r,
                "chg": t.charges_inr,
                "slip": t.slippage_inr,
            }
            for t in trades
        ]
    )
    daily_r = df.groupby("d")["r"].sum()
    daily_pnl = df.groupby("d")["pnl"].sum()
    eq = daily_pnl.cumsum()
    dd_inr = float((eq.cummax().clip(lower=0.0) - eq).max())
    dd_pct = round(100.0 * dd_inr / 500_000.0, 2)
    rs = daily_r.to_numpy(dtype=float)
    r25 = daily_r[daily_r.index < "2026-01-01"].to_numpy(dtype=float)
    r26 = daily_r[daily_r.index >= "2026-01-01"].to_numpy(dtype=float)
    ann_sh = (
        round(float(np.mean(daily_pnl) / max(1e-9, np.std(daily_pnl, ddof=1)) * np.sqrt(252)), 3)
        if len(daily_pnl) > 2
        else 0.0
    )
    dsr = compute_deflated_sharpe_ratio(rs, n_trials=n_trials, min_obs=20)
    return {
        "name": name,
        "raw_n": len(trades),
        "days": len(daily_r),
        "wr%": round(100.0 * float(np.mean(df["pnl"] > 0)), 2),
        "pf": _compute_pf(df["pnl"].tolist()),
        "net_inr": round(float(df["pnl"].sum()), 0),
        "dd%": dd_pct,
        "sh_act": ann_sh,
        "avg_d_r": round(float(np.mean(rs)), 4),
        "r_24_25": round(float(np.mean(r25)), 4) if len(r25) else None,
        "r_26_oos": round(float(np.mean(r26)), 4) if len(r26) else None,
        "dsr_l": dsr.dsr_probability,
        "dsr_ls": dsr.dsr_ls_probability,
        "min_trl": dsr.min_trl,
    }


def main() -> int:
    fix_windows_console()
    lake = get_market_lake()
    bars_5m, bars_day = _load_index_spot_bars(lake, ALL_GG4_INDICES)
    bars_30m = {u: _resample_30m_spot(df) for u, df in bars_5m.items()}
    sig_by_day = _precompute_signals_30m(bars_30m, _SWEEP_FAMILIES)
    for f in _SWEEP_FAMILIES:
        cnt = sum(len(v) for (ff, _, _), v in sig_by_day.items() if ff == f)
        print(f"[sweep] precomputed 30m signals {f}: {cnt}", flush=True)

    # Single-pass DuckDB load -> GG4 baseline trades + cached expiry sessions for non-GG4 sweeps
    cfg_gg4 = GG4ReplayConfig(s2_sl_credit_mult=S2_SL_CREDIT_MULT, persist_tco_logs=False)
    gg4_trades: list[ReplayTradeRecord] = []
    sessions_cache: list[dict[str, Any]] = []
    seen_session_expiries: dict[tuple[str, date], str] = {}
    u_list = [u.upper() for u in ALL_GG4_INDICES]
    ph = ", ".join("?" for _ in u_list)

    con = lake._open_duckdb()
    try:
        parts = _list_opt_month_partitions(lake)
        for p_idx, (_ym, exch, leaf_dir) in enumerate(parts, start=1):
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
                ts_keys_exp, snaps_exp = _build_session_chain_index(grp_exp)
                if not ts_keys_exp:
                    continue

                for sess_d, grp_day in grp_exp.groupby("sess_date", sort=True):
                    if sess_d > exp_d:
                        continue
                    dte_tr = get_trading_dte(sess_d, exp_d, exchange=cal_exch)
                    daily_prior = day_all.loc[day_all.index.date < sess_d]
                    if dte_tr in (0, 2, 3, 4):
                        prev_exp = seen_session_expiries.get((und, sess_d))
                        if prev_exp is None or prev_exp == str(exp_str):
                            seen_session_expiries[(und, sess_d)] = str(exp_str)
                            gg4_trades.extend(
                                evaluate_gg4_session(
                                    und=und,
                                    opt_exchange=exch,
                                    exp_str=str(exp_str),
                                    session_date=sess_d,
                                    dte_trading=dte_tr,
                                    spot_day_bars=spot_all.loc[spot_all.index.date == sess_d],
                                    daily_prior=daily_prior,
                                    opt_day_df=grp_day,
                                    cfg=cfg_gg4,
                                )
                            )
                    if dte_tr >= 1 and len(daily_prior) >= 21:
                        # O(1) lookup: cache only sessions where at least one target 30m signal fired
                        if not any((f, und, sess_d) in sig_by_day for f in _SWEEP_FAMILIES):
                            continue
                        rv20 = compute_realized_vol_20d(daily_prior)
                        exp_spot = spot_all.loc[
                            (spot_all.index.date >= sess_d) & (spot_all.index.date <= exp_d)
                        ]
                        if rv20 and rv20 > 0 and not exp_spot.empty:
                            dc = exp_spot["close"].to_numpy(dtype=np.float64)
                            sessions_cache.append(
                                {
                                    "und": und,
                                    "exch": exch,
                                    "exp_str": str(exp_str),
                                    "sess_d": sess_d,
                                    "dte_tr": dte_tr,
                                    "rv20": float(rv20),
                                    "exp_spot": exp_spot,
                                    "day_closes": dc,
                                    "ema20_arr": pd.Series(dc)
                                    .ewm(span=20, adjust=False)
                                    .mean()
                                    .to_numpy(dtype=np.float64),
                                    "bar_pos_map": {
                                        pd.Timestamp(t): idx for idx, t in enumerate(exp_spot.index)
                                    },
                                    "ts_keys_exp": ts_keys_exp,
                                    "snaps_exp": snaps_exp,
                                    "lot_sz": get_fno_lot_size(und, expiry_date=exp_d),
                                    "sq_t": min(
                                        intraday_squareoff_cutoff(exp_d, is_derivative=True),
                                        dt_time(14, 55),
                                    ),
                                }
                            )
            if p_idx % 10 == 0 or p_idx == len(parts):
                print(
                    f"[sweep] scan {p_idx}/{len(parts)} cached={len(sessions_cache)} gg4={len(gg4_trades)}",
                    flush=True,
                )
    finally:
        con.close()

    print(
        f"[sweep] cached {len(sessions_cache)} signal-active sessions; gg4_trades={len(gg4_trades)}",
        flush=True,
    )

    out: dict[str, Any] = {
        "gg4_baseline_s2_070": _summarize_trades("GG4_S2_070", gg4_trades, n_trials=4),
        "gammas_ablation": [],
        "edge_cost_ablation": [],
        "combined_portfolios": [],
    }

    # 1. GAMMA_BLAST parameter & slippage stress sweep
    gamma_best_trades: list[ReplayTradeRecord] = []
    for label, slip_m, trail, sl_f, tp_m, lots, ecr in [
        ("GB_t4_l2_1.0x", 1.0, 4, 0.55, 2.35, 2, 0.0),
        ("GB_t6_l2_1.0x", 1.0, 6, 0.55, 2.35, 2, 0.0),
        ("GB_notrail_l2_1.0x", 1.0, 0, 0.55, 2.35, 2, 0.0),
        ("GB_t4_l2_1.5x_STRESS", 1.5, 4, 0.55, 2.35, 2, 0.0),
        ("GB_t4_l2_0.5x_LIMIT", 0.5, 4, 0.55, 2.35, 2, 0.0),
        ("GB_t4_l3_ecr4_1.0x", 1.0, 4, 0.55, 2.50, 3, 4.0),
        ("GB_t4_l2_ecr4_1.5x", 1.5, 4, 0.55, 2.50, 2, 4.0),
    ]:
        tr = _run_family_config(
            fam="GAMMA_BLAST",
            sessions_cache=sessions_cache,
            sig_by_day=sig_by_day,
            cfg_slip_mult=slip_m,
            spot_trail_bars=trail,
            sl_frac=sl_f,
            tp_mult=tp_m,
            num_lots=lots,
            min_edge_cost_ratio=ecr,
        )
        out["gammas_ablation"].append(_summarize_trades(label, tr, n_trials=4))
        if label == "GB_t4_l2_1.0x":
            gamma_best_trades = tr

    # 2. ORB / STRAT / LEVEL_ARMED_TRIGGER edge-to-cost & limit-chase sweep
    lat_trades: list[ReplayTradeRecord] = []
    for fam in ("ORB_BREAKOUT", "STRAT_CONTEXT_FILTERED", "LEVEL_ARMED_TRIGGER"):
        for slip_m, ecr, lots, tag in [
            (1.0, 0.0, 2, "base_1.0x"),
            (1.0, 4.0, 2, "ecr4_1.0x"),
            (0.5, 4.0, 3, "ecr4_lim0.5x_l3"),
        ]:
            tr = _run_family_config(
                fam=fam,
                sessions_cache=sessions_cache,
                sig_by_day=sig_by_day,
                cfg_slip_mult=slip_m,
                spot_trail_bars=4,
                sl_frac=0.55,
                tp_mult=2.35,
                num_lots=lots,
                min_edge_cost_ratio=ecr,
            )
            out["edge_cost_ablation"].append(_summarize_trades(f"{fam}_{tag}", tr, n_trials=4))
            if fam == "LEVEL_ARMED_TRIGGER" and tag == "base_1.0x":
                lat_trades = tr

    # 3. Combined orthogonal portfolio correlations, N_eff & DSR-L / DSR-LS
    gb_stress = _run_family_config(
        fam="GAMMA_BLAST",
        sessions_cache=sessions_cache,
        sig_by_day=sig_by_day,
        cfg_slip_mult=1.5,
        spot_trail_bars=4,
        sl_frac=0.55,
        tp_mult=2.35,
        num_lots=2,
        min_edge_cost_ratio=0.0,
    )
    for port_name, p_trades, sleeves_used in [
        ("GG4_ONLY", gg4_trades, ("GG4",)),
        ("GG4+GAMMA_BLAST_1.0x", gg4_trades + gamma_best_trades, ("GG4", "GB")),
        ("GG4+GAMMA_BLAST_1.5x_STRESS", gg4_trades + gb_stress, ("GG4", "GB")),
        (
            "GG4+GAMMA_BLAST+LEVEL_ARMED",
            gg4_trades + gamma_best_trades + lat_trades,
            ("GG4", "GB", "LAT"),
        ),
    ]:
        # Compute N_eff across grouped sleeve daily PnL
        s_map: dict[str, dict[str, float]] = {}
        for t in p_trades:
            grp_name = "GG4" if t.sleeve.startswith("S") else t.sleeve
            s_map.setdefault(grp_name, {})
            d_k = t.trigger_time[:10]
            s_map[grp_name][d_k] = s_map[grp_name].get(d_k, 0.0) + t.net_r
        mat_df = pd.DataFrame({k: pd.Series(v) for k, v in s_map.items()}).fillna(0.0)
        n_eff = (
            compute_effective_num_trials(mat_df.to_numpy().T) if len(mat_df.columns) >= 2 else 1.0
        )
        summ = _summarize_trades(port_name, p_trades, n_trials=max(4.0, n_eff))
        summ["n_eff"] = n_eff
        summ["corr_matrix"] = mat_df.corr().round(3).to_dict() if len(mat_df.columns) >= 2 else {}
        out["combined_portfolios"].append(summ)

    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
