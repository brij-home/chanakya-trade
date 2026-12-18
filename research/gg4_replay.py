"""
research/gg4_replay.py
──────────────────────
Canonical Golden Goose 4-Sleeve (S1, S2, S3, S4) Intraday 5-Minute DuckDB Replay
& Purged Walk-Forward Meta-Model Calibration Runner.

Delegates per-session simulation cleanly to ``research/gg4_session.py`` while keeping
this module strictly focused on bulk Parquet/DuckDB orchestration and OOS aggregation.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from pathlib import Path
from typing import Optional, Sequence

import pandas as pd

from alpha.meta_model import train_lgbm_purged_meta_model
from config.constants import BSE_INDEX_OPTION_ROOTS, IST_ZONE
from market.calendar import get_trading_dte
from market.ohlcv_utils import ensure_tz_naive_index
from research.accelerated_replay import (
    ReplayConfig,
    ReplayTradeRecord,
    SleeveCalibrationMetrics,
    _compute_sleeve_metrics,
)
from research.gg4_session import (
    ALL_GG4_INDICES,
    GG4_SLEEVE_ORDER,
    GG4CalibrationResult,
    GG4ReplayConfig,
    evaluate_gg4_session,
)
from storage.market_lake import DuckDBMarketLake, get_market_lake

logger = logging.getLogger("research.gg4_replay")
_REQUIRED_OPT_COLS = frozenset(
    ("ts", "symbol", "underlying", "expiry_date", "strike", "option_type", "close")
)


def _load_index_spot_bars(
    lake: DuckDBMarketLake, underlyings: Sequence[str]
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """Load real 5m and daily index spot bars cleanly in 2 bulk DuckDB scans."""
    bars_5m: dict[str, pd.DataFrame] = {}
    bars_day: dict[str, pd.DataFrame] = {}
    u_list = sorted({str(u).upper().strip() for u in underlyings if str(u).strip()})
    if not u_list:
        return bars_5m, bars_day
    con = lake._open_duckdb()
    try:
        ohlcv_dir = lake.base_dir / "ohlcv"
        ph = ", ".join("?" for _ in u_list)
        sources = []
        for exch in ("NSE", "BSE"):
            idx_dir = ohlcv_dir / f"exchange={exch}" / "instrument=INDEX"
            if idx_dir.exists():
                gp = (idx_dir / "**" / "*.parquet").as_posix().replace("'", "''")
                sources.append(
                    f"SELECT upper(symbol) AS sym, interval, ts, open, high, low, close, volume "
                    f"FROM read_parquet('{gp}', union_by_name=true) "
                    f"WHERE upper(symbol) IN ({ph}) AND interval IN ('5m', 'day')"
                )
        if not sources:
            return bars_5m, bars_day
        df_all = con.execute(
            " UNION ALL ".join(sources) + " ORDER BY sym ASC, interval ASC, ts ASC",
            u_list * len(sources),
        ).df()
        if df_all is None or df_all.empty:
            return bars_5m, bars_day
        df_all["ts"] = pd.to_datetime(df_all["ts"])
        for (sym_u, iv), grp in df_all.groupby(["sym", "interval"], sort=False):
            sub = (
                grp.drop(columns=["sym", "interval"])
                .drop_duplicates(subset=["ts"], keep="last")
                .set_index("ts")
            )
            clean = ensure_tz_naive_index(sub, tz_convert="Asia/Kolkata")
            (bars_5m if iv == "5m" else bars_day)[str(sym_u)] = clean
    finally:
        con.close()
    return bars_5m, bars_day


def _list_opt_month_partitions(lake: DuckDBMarketLake) -> list[tuple[str, str, Path]]:
    """Discover chronological `(year-month, exchange, leaf_dir)` under `fno_history` OPT."""
    fno_root = lake.base_dir / "fno_history"
    if not fno_root.exists():
        return []
    out: list[tuple[str, str, Path]] = []
    seen: set[tuple[str, str, Path]] = set()
    for exch in ("NFO", "BFO"):
        opt_dir = fno_root / f"exchange={exch}" / "instrument=OPT"
        if not opt_dir.exists():
            continue
        for p in opt_dir.rglob("*.parquet"):
            leaf = p.parent
            ym = f"{leaf.parent.name.replace('year=', '')}-{leaf.name.replace('month=', '')}"
            item = (ym, exch, leaf)
            if item not in seen:
                seen.add(item)
                out.append(item)
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def run_gg4_historical_replay(
    *,
    lake: Optional[DuckDBMarketLake] = None,
    config: Optional[GG4ReplayConfig] = None,
) -> GG4CalibrationResult:
    """Execute full multi-index 5m GG4 historical replay & purged walk-forward LGBM calibration."""
    cfg = config or GG4ReplayConfig()
    active_lake = lake or get_market_lake()
    bars_5m, bars_day = _load_index_spot_bars(active_lake, cfg.underlyings)
    partitions = _list_opt_month_partitions(active_lake)
    if cfg.max_months is not None and cfg.max_months > 0:
        partitions = partitions[: int(cfg.max_months)]

    seen_session_expiries: dict[tuple[str, date], str] = {}
    all_trades: list[ReplayTradeRecord] = []
    seen_expiries: set[tuple[str, str]] = set()
    u_list = [u.upper() for u in cfg.underlyings]
    ph = ", ".join("?" for _ in u_list)

    con = active_lake._open_duckdb()
    try:
        for p_idx, (_ym, exch, leaf_dir) in enumerate(partitions, start=1):
            glob_p = (leaf_dir / "*.parquet").as_posix().replace("'", "''")
            cols = {
                str(r[0]).lower()
                for r in con.execute(
                    f"DESCRIBE SELECT * FROM read_parquet('{glob_p}', union_by_name=true)"
                ).fetchall()
            }
            if not _REQUIRED_OPT_COLS.issubset(cols):
                logger.info("[GG4Replay] Skipping non-option schema partition %s (%s)", _ym, exch)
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
                seen_expiries.add((und, str(exp_str)))
                exp_d = date.fromisoformat(str(exp_str))
                cal_exch = "BSE" if und in BSE_INDEX_OPTION_ROOTS else "NSE"
                spot_all, day_all = bars_5m[und], bars_day[und]

                for sess_d, grp_day in grp_exp.groupby("sess_date", sort=True):
                    if sess_d > exp_d:
                        continue
                    dte_tr = get_trading_dte(sess_d, exp_d, exchange=cal_exch)
                    if dte_tr not in (0, 2, 3, 4):
                        continue
                    prev_exp = seen_session_expiries.get((und, sess_d))
                    if prev_exp is not None and prev_exp != str(exp_str):
                        continue
                    seen_session_expiries[(und, sess_d)] = str(exp_str)
                    all_trades.extend(
                        evaluate_gg4_session(
                            und=und,
                            opt_exchange=exch,
                            exp_str=str(exp_str),
                            session_date=sess_d,
                            dte_trading=dte_tr,
                            spot_day_bars=spot_all.loc[spot_all.index.date == sess_d],
                            daily_prior=day_all.loc[day_all.index.date < sess_d],
                            opt_day_df=grp_day,
                            cfg=cfg,
                        )
                    )
            if p_idx % 10 == 0 or p_idx == len(partitions):
                logger.info(
                    "[GG4Replay] Progress: %d/%d partitions, %d expiries, %d trades",
                    p_idx,
                    len(partitions),
                    len(seen_expiries),
                    len(all_trades),
                )
    finally:
        con.close()

    all_trades.sort(key=lambda t: t.trigger_time)
    replay_cfg_proxy = ReplayConfig(
        initial_capital_inr=cfg.initial_capital_inr,
        slippage_stress_multipliers=cfg.slippage_stress_multipliers,
    )
    by_sleeve: dict[str, list[ReplayTradeRecord]] = {s: [] for s in GG4_SLEEVE_ORDER}
    for t in all_trades:
        by_sleeve.setdefault(t.sleeve, []).append(t)

    sleeve_metrics: dict[str, SleeveCalibrationMetrics] = {
        s: _compute_sleeve_metrics(s, by_sleeve.get(s, []), config=replay_cfg_proxy)
        for s in GG4_SLEEVE_ORDER
    }
    port_m = _compute_sleeve_metrics("GG4_PORTFOLIO", all_trades, config=replay_cfg_proxy)
    meta_records = [
        {
            "trigger_time": t.trigger_time,
            "sleeve": t.sleeve,
            "net_r": t.net_r,
            "net_pnl_inr": t.net_pnl_inr,
            "status": "CLOSED",
            "features": t.features,
        }
        for t in all_trades
    ]
    meta_art = train_lgbm_purged_meta_model(
        meta_records,
        n_splits=cfg.n_meta_splits,
        purge_bars=cfg.purge_bars,
        embargo_bars=cfg.embargo_bars,
        outcomes_already_net_of_cost=True,
        initial_capital_inr=cfg.initial_capital_inr,
        provenance="GG4_5M_DUCKDB_REAL_REPLAY",
    )
    promoted = [s for s, m in sleeve_metrics.items() if m.status == "PROMOTED_SHADOW"]
    parked = [s for s, m in sleeve_metrics.items() if m.status != "PROMOTED_SHADOW"]
    meta_art.profit_factor_after_tco = port_m.profit_factor_after_tco
    meta_art.max_drawdown_pct = port_m.max_drawdown_pct
    meta_art.sharpe = port_m.sharpe
    meta_art.promoted_sleeves = tuple(promoted)
    meta_art.parked_sleeves = tuple(parked)
    meta_art.sleeve_summary = {
        s: {
            "status": m.status,
            "sample_count": m.sample_count,
            "win_rate_pct": m.win_rate_pct,
            "profit_factor_after_tco": m.profit_factor_after_tco,
            "sharpe": m.sharpe,
            "max_drawdown_pct": m.max_drawdown_pct,
            "net_pnl_inr": m.total_net_pnl_inr,
            "stress_1_5x_pf": m.stress_pf_by_mult.get("1.5x"),
        }
        for s, m in sleeve_metrics.items()
    }
    return GG4CalibrationResult(
        evaluated_at=datetime.now(IST_ZONE).isoformat(),
        sessions_evaluated=len(seen_session_expiries),
        expiries_evaluated=len(seen_expiries),
        total_trades=len(all_trades),
        trades=all_trades,
        sleeve_metrics=sleeve_metrics,
        portfolio_pf_after_tco=port_m.profit_factor_after_tco,
        portfolio_sharpe=port_m.sharpe,
        portfolio_max_dd_pct=port_m.max_drawdown_pct,
        portfolio_net_pnl_inr=port_m.total_net_pnl_inr,
        meta_artifact=meta_art,
        promoted_sleeves=promoted,
        parked_sleeves=parked,
        data_summary={
            "underlyings": list(cfg.underlyings),
            "partitions_scanned": len(partitions),
            "broker_plan": cfg.broker_plan,
        },
    )


__all__ = [
    "ALL_GG4_INDICES",
    "GG4CalibrationResult",
    "GG4ReplayConfig",
    "GG4_SLEEVE_ORDER",
    "run_gg4_historical_replay",
]
