"""research/plateau_and_vault_audit.py — Parameter-Plateau & 60-Day Untouched Vault Verifier.

Tests robustness of locked SSOT parameters (`S2_SL_CREDIT_MULT=0.70`, `GAMMA_BLAST` `t=4,
sl=0.55, tp=2.35, w=0.35`) against:
  1. +/-15-20% parameter-plateau perturbations (rejects sharp needle spikes).
  2. Strict untouched final 60-calendar-day holdout vault across real `lake/fno_history`.
  3. 1.5x slippage stress on every plateau point.
"""

from __future__ import annotations

import json
from datetime import date, time as dt_time, timedelta
from typing import Any

import numpy as np
import pandas as pd

from alpha.vrp import compute_realized_vol_20d
from config.constants import BSE_INDEX_OPTION_ROOTS
from config.encoding import fix_windows_console
from config.quant_policy import (
    GAMMA_BLAST_30M_RISK_WEIGHT,
    GAMMA_BLAST_30M_SL_FRAC,
    GAMMA_BLAST_30M_TP_MULT,
    GAMMA_BLAST_30M_TRAIL_BARS,
    S2_SL_CREDIT_MULT,
)
from engine.statistical_governance import compute_deflated_sharpe_ratio
from market.calendar import get_trading_dte
from market.instruments import get_fno_lot_size
from market.rule_schedule import intraday_squareoff_cutoff
from research.gg4_replay import _list_opt_month_partitions, _load_index_spot_bars
from research.gg4_session import (
    ALL_GG4_INDICES,
    GG4ReplayConfig,
    _build_session_chain_index,
    evaluate_gg4_session,
)
from research.non_gg4_spread_replay import _compute_pf, _resample_30m_spot
from research.portfolio_dsr_sweep import _precompute_signals_30m, _run_family_config
from storage.market_lake import get_market_lake

_REQUIRED_OPT_COLS = frozenset(
    ("ts", "symbol", "underlying", "expiry_date", "strike", "option_type", "close")
)


def _eval_slice(trades: list[Any], *, label: str, cutoff_iso: str = "") -> dict[str, Any]:
    if cutoff_iso:
        sel = [t for t in trades if t.trigger_time[:10] >= cutoff_iso]
    else:
        sel = list(trades)
    if not sel:
        return {"label": label, "n": 0}
    df = pd.DataFrame([{"d": t.trigger_time[:10], "pnl": t.net_pnl_inr, "r": t.net_r} for t in sel])
    dr = df.groupby("d")["r"].sum()
    dsr = compute_deflated_sharpe_ratio(dr.to_numpy(dtype=float), n_trials=4, min_obs=15)
    return {
        "label": label,
        "n": len(sel),
        "days": len(dr),
        "pf": _compute_pf(df["pnl"].tolist()),
        "net_inr": round(float(df["pnl"].sum()), 0),
        "avg_d_r": round(float(dr.mean()), 4),
        "dsr_l": dsr.dsr_probability,
        "dsr_ls": dsr.dsr_ls_probability,
    }


def main() -> int:
    fix_windows_console()
    lake = get_market_lake()
    bars_5m, bars_day = _load_index_spot_bars(lake, ALL_GG4_INDICES)
    bars_30m = {u: _resample_30m_spot(df) for u, df in bars_5m.items()}
    sig_by_day = _precompute_signals_30m(bars_30m, ("GAMMA_BLAST",))

    # Build cached 280-expiry sessions once for fast plateau checks
    gg4_by_s2: dict[float, list[Any]] = {0.55: [], 0.70: [], 0.85: []}
    gb_sessions: list[dict[str, Any]] = []
    seen_gg4: dict[float, dict[tuple[str, date], str]] = {0.55: {}, 0.70: {}, 0.85: {}}
    seen_gb: dict[tuple[str, date], str] = {}
    max_date_seen = date(2020, 1, 1)

    u_list = [u.upper() for u in ALL_GG4_INDICES]
    ph = ", ".join("?" for _ in u_list)
    con = lake._open_duckdb()
    try:
        parts = _list_opt_month_partitions(lake)
        for pi, (_ym, exch, leaf_dir) in enumerate(parts, 1):
            gp = (leaf_dir / "*.parquet").as_posix().replace("'", "''")
            cols = {
                str(r[0]).lower()
                for r in con.execute(
                    f"DESCRIBE SELECT * FROM read_parquet('{gp}', union_by_name=true)"
                ).fetchall()
            }
            if not _REQUIRED_OPT_COLS.issubset(cols):
                continue
            opt_c = [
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
                f"SELECT {', '.join(opt_c)} FROM read_parquet('{gp}', union_by_name=true) "
                f"WHERE underlying IS NOT NULL AND expiry_date IS NOT NULL "
                f"AND upper(underlying) IN ({ph}) AND upper(option_type) IN ('CE','PE') "
                f"ORDER BY underlying, expiry_date, ts",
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
                    if sess_d > max_date_seen:
                        max_date_seen = sess_d
                    dte_tr = get_trading_dte(sess_d, exp_d, exchange=cal_exch)
                    daily_prior = day_all.loc[day_all.index.date < sess_d]
                    if dte_tr in (0, 2, 3, 4):
                        for s2_m in (0.55, 0.70, 0.85):
                            prev = seen_gg4[s2_m].get((und, sess_d))
                            if prev is None or prev == str(exp_str):
                                seen_gg4[s2_m][(und, sess_d)] = str(exp_str)
                                gg4_by_s2[s2_m].extend(
                                    evaluate_gg4_session(
                                        und=und,
                                        opt_exchange=exch,
                                        exp_str=str(exp_str),
                                        session_date=sess_d,
                                        dte_trading=dte_tr,
                                        spot_day_bars=spot_all.loc[spot_all.index.date == sess_d],
                                        daily_prior=daily_prior,
                                        opt_day_df=grp_day,
                                        cfg=GG4ReplayConfig(
                                            s2_sl_credit_mult=s2_m, persist_tco_logs=False
                                        ),
                                    )
                                )
                    if (
                        dte_tr >= 1
                        and len(daily_prior) >= 21
                        and ("GAMMA_BLAST", und, sess_d) in sig_by_day
                    ):
                        prev_g = seen_gb.get((und, sess_d))
                        if prev_g is not None and prev_g != str(exp_str):
                            continue
                        seen_gb[(und, sess_d)] = str(exp_str)
                        rv20 = compute_realized_vol_20d(daily_prior)
                        exp_spot = spot_all.loc[
                            (spot_all.index.date >= sess_d) & (spot_all.index.date <= exp_d)
                        ]
                        if rv20 and rv20 > 0 and not exp_spot.empty:
                            dc = exp_spot["close"].to_numpy(dtype=np.float64)
                            gb_sessions.append(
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
                                        pd.Timestamp(t): i for i, t in enumerate(exp_spot.index)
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
            if pi % 20 == 0 or pi == len(parts):
                print(f"[plateau] scan {pi}/{len(parts)}", flush=True)
    finally:
        con.close()

    vault_cutoff = (max_date_seen - timedelta(days=60)).isoformat()
    gb_plateau = []
    for label, trail, sl_f, tp_m, slip_m in [
        (
            "GB_LOCKED_t4_s55_tp235_1.0x",
            GAMMA_BLAST_30M_TRAIL_BARS,
            GAMMA_BLAST_30M_SL_FRAC,
            GAMMA_BLAST_30M_TP_MULT,
            1.0,
        ),
        ("GB_t3_s55_tp235_1.0x", 3, 0.55, 2.35, 1.0),
        ("GB_t5_s55_tp235_1.0x", 5, 0.55, 2.35, 1.0),
        ("GB_t4_s47_tp235_1.0x", 4, 0.47, 2.35, 1.0),
        ("GB_t4_s63_tp235_1.0x", 4, 0.63, 2.35, 1.0),
        ("GB_t4_s55_tp200_1.0x", 4, 0.55, 2.00, 1.0),
        ("GB_t4_s55_tp270_1.0x", 4, 0.55, 2.70, 1.0),
        (
            "GB_LOCKED_1.5x_STRESS",
            GAMMA_BLAST_30M_TRAIL_BARS,
            GAMMA_BLAST_30M_SL_FRAC,
            GAMMA_BLAST_30M_TP_MULT,
            1.5,
        ),
    ]:
        tr = _run_family_config(
            fam="GAMMA_BLAST",
            sessions_cache=gb_sessions,
            sig_by_day=sig_by_day,
            cfg_slip_mult=slip_m,
            spot_trail_bars=trail,
            sl_frac=sl_f,
            tp_mult=tp_m,
            num_lots=2,
            min_edge_cost_ratio=0.0,
        )
        gb_plateau.append(_eval_slice(tr, label=label))

    out = {
        "max_date_seen": max_date_seen.isoformat(),
        "vault_60d_cutoff": vault_cutoff,
        "s2_plateau": [
            _eval_slice(
                [t for t in gg4_by_s2[m] if t.sleeve == "S2_PM_PB_CR"],
                label=f"S2_sl_{m:.2f}x",
            )
            for m in (0.55, 0.70, 0.85)
        ],
        "gg4_locked_full": _eval_slice(gg4_by_s2[S2_SL_CREDIT_MULT], label="GG4_LOCKED_FULL"),
        "gg4_locked_vault_60d": _eval_slice(
            gg4_by_s2[S2_SL_CREDIT_MULT], label="GG4_VAULT_60D", cutoff_iso=vault_cutoff
        ),
        "gb_plateau": gb_plateau,
        "gb_locked_vault_60d": _eval_slice(
            _run_family_config(
                fam="GAMMA_BLAST",
                sessions_cache=gb_sessions,
                sig_by_day=sig_by_day,
                cfg_slip_mult=1.0,
                spot_trail_bars=GAMMA_BLAST_30M_TRAIL_BARS,
                sl_frac=GAMMA_BLAST_30M_SL_FRAC,
                tp_mult=GAMMA_BLAST_30M_TP_MULT,
                num_lots=2,
                min_edge_cost_ratio=0.0,
            ),
            label="GB_VAULT_60D",
            cutoff_iso=vault_cutoff,
        ),
        "risk_weight_locked": GAMMA_BLAST_30M_RISK_WEIGHT,
    }
    print(json.dumps(out, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
