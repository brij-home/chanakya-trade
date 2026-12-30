"""research/edge_expansion_lab.py — Local Zero-API Empirical Profit-Edge Lab.

Runs 4 concrete, strictly causal experiments on real local data:
  1. GG4 Sleeve Concentration & Friction-Reduction Lab (tick-rounded 280-expiry lake):
     compares All-4 (`S1..S4`) vs `S1+S3` core vs `S2/S4` high-credit-to-TCO filtered
     vs passive maker execution (0.5x slippage) vs stressed crossing (1.5x slippage).
  2. Overnight vs Intraday Drift & Opening Gap-Fade (10 yrs `eod_bars.db`, Apr-2026 Fut STT):
     tests Close->Open vs Open->Close decomposition & causal gap-fade with blind 2024-26 OOS.
  3. Single-Stock "In-Play" 5m ORB (Zarattini-Barbon-Aziz test on local F&O stock 5m bars).
  4. Suppressed-Candidate Gate Audit (`shadow_candidates.json`): checks what forward local
     price data exists to score avoided losers vs missed winners per gate.

Usage:
    .venv\\Scripts\\python.exe -m research.edge_expansion_lab
"""

from __future__ import annotations

import json
import math
from collections import Counter
from datetime import date
from typing import Any, Sequence

import numpy as np
import pandas as pd

from config.constants import IST
from config.encoding import fix_windows_console
from config.paths import app_data_path
from engine.statistical_governance import compute_deflated_sharpe_ratio
from research.gg4_replay import GG4ReplayConfig, run_gg4_historical_replay
from research.proven_edge_lab import (
    _fut_roundtrip_cost_bps,
    _load_daily_series_from_eod_db,
    run_orb_inplay_ablation,
)
from storage.market_lake import get_market_lake


def _portfolio_stats(trades: Sequence[Any], *, label: str, n_trials: float = 4.0) -> dict[str, Any]:
    if not trades:
        return {"label": label, "trades": 0}
    df = pd.DataFrame(
        [
            {
                "d": t.trigger_time[:10],
                "pnl": float(t.net_pnl_inr),
                "chg": float(t.charges_inr),
                "slip": float(t.slippage_inr),
                "r": float(t.net_r),
            }
            for t in trades
        ]
    )
    gains = float(df.loc[df["pnl"] > 0, "pnl"].sum())
    losses = abs(float(df.loc[df["pnl"] < 0, "pnl"].sum()))
    pf = round(gains / losses, 3) if losses > 0 else None
    daily = df.groupby("d")[["pnl", "r"]].sum().sort_index()
    arr_r = daily["r"].to_numpy(dtype=float)
    mu, sd = float(np.mean(arr_r)), float(np.std(arr_r, ddof=1)) if len(arr_r) > 1 else 0.0
    ann_sr = round((mu / sd) * math.sqrt(252.0), 3) if sd > 1e-12 else 0.0
    eq = 500_000.0 + daily["pnl"].cumsum().to_numpy(dtype=float)
    peak = np.maximum.accumulate(np.maximum(eq, 500_000.0))
    max_dd = round(float(np.min((eq - peak) / peak) * 100.0), 2)
    net_inr = float(df["pnl"].sum())
    friction = float(df["chg"].sum() + df["slip"].sum())
    dsr = compute_deflated_sharpe_ratio(arr_r, n_trials=n_trials, min_obs=20)
    return {
        "label": label,
        "trades": len(df),
        "days": len(daily),
        "pf": pf,
        "ann_sharpe": ann_sr,
        "max_dd_pct": max_dd,
        "net_pnl_inr": round(net_inr, 0),
        "friction_inr": round(friction, 0),
        "friction_pct_of_net": round((friction / net_inr) * 100.0, 1) if net_inr > 0 else None,
        "dsr_l": dsr.dsr_probability,
        "dsr_ls": dsr.dsr_ls_probability,
    }


def run_gg4_ablation() -> dict[str, Any]:
    """Compare baseline GG4 tick-rounded vs S1+S3 core vs passive (0.5x slip) vs stress (1.5x slip)."""
    base = run_gg4_historical_replay(config=GG4ReplayConfig(persist_tco_logs=False))
    passive = run_gg4_historical_replay(
        config=GG4ReplayConfig(base_half_spread_bps=4.0, mpp_impact_bps=2.0, persist_tco_logs=False)
    )
    stress = run_gg4_historical_replay(
        config=GG4ReplayConfig(
            base_half_spread_bps=12.0, mpp_impact_bps=6.0, persist_tco_logs=False
        )
    )

    def _subset(res: Any, sleeves: tuple[str, ...]) -> list[Any]:
        s_set = set(sleeves)
        return [t for t in res.trades if t.sleeve in s_set]

    # Post-hoc filter: credit-to-TCO >= 8x on NET_CREDIT sleeves (S2, S3, S4)
    def _credit_tco_filtered(trades: Sequence[Any], min_ratio: float = 8.0) -> list[Any]:
        out = []
        for t in trades:
            if t.sleeve == "S1_0DTE_BO_EMA":
                out.append(t)
                continue
            est_credit = float(t.entry_price) * float(t.quantity)
            est_tco = float(t.charges_inr) + float(t.slippage_inr)
            if est_tco <= 0 or (est_credit / est_tco) >= min_ratio:
                out.append(t)
        return out

    return {
        "all_4_tick_rounded_1_0x": _portfolio_stats(base.trades, label="ALL_4_1.0x"),
        "all_4_credit_tco_ge_8x": _portfolio_stats(
            _credit_tco_filtered(base.trades, 8.0), label="ALL_4_TCO8x"
        ),
        "s1_s3_core_only_1_0x": _portfolio_stats(
            _subset(base, ("S1_0DTE_BO_EMA", "S3_0DTE_GEX_FLY")), label="S1_S3_1.0x"
        ),
        "s1_s3_s4_no_s2_1_0x": _portfolio_stats(
            _subset(base, ("S1_0DTE_BO_EMA", "S3_0DTE_GEX_FLY", "S4_0DTE_CONDOR_COMB")),
            label="S1_S3_S4_1.0x",
        ),
        "all_4_passive_maker_0_5x": _portfolio_stats(passive.trades, label="ALL_4_PASSIVE_0.5x"),
        "all_4_stress_1_5x": _portfolio_stats(stress.trades, label="ALL_4_STRESS_1.5x"),
        "s1_s3_passive_0_5x": _portfolio_stats(
            _subset(passive, ("S1_0DTE_BO_EMA", "S3_0DTE_GEX_FLY")), label="S1_S3_PASSIVE_0.5x"
        ),
    }


def run_overnight_intraday_and_gap_fade() -> dict[str, Any]:
    """Decompose 10-year index & F&O returns into Overnight vs Intraday + test causal gap-fade."""
    daily = _load_daily_series_from_eod_db(
        ["NIFTY 50", "NIFTY BANK", "RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN"],
        min_bars=500,
    )
    cost_bps_one_way = _fut_roundtrip_cost_bps(1_000_000.0, date(2026, 12, 24), slip_bps_side=3.0)
    cost_bps_rt = 2.0 * cost_bps_one_way

    decomp: dict[str, Any] = {}
    gap_trades_all: list[tuple[pd.Timestamp, float]] = []

    for sym, df in sorted(daily.items()):
        o = df["open"].astype(float)
        c = df["close"].astype(float)
        prev_c = c.shift(1)
        ov_ret = ((o - prev_c) / prev_c).dropna()
        id_ret = ((c - o) / o).dropna()
        decomp[sym] = {
            "n_days": int(len(id_ret)),
            "overnight_ann_pct": round(float(ov_ret.mean() * 252.0 * 100.0), 2),
            "intraday_ann_pct": round(float(id_ret.mean() * 252.0 * 100.0), 2),
        }
        if sym in ("NIFTY 50", "NIFTY BANK"):
            gap_pct = ((o - prev_c) / prev_c) * 100.0
            for ts, gp, idr in zip(df.index, gap_pct.tolist(), id_ret.reindex(df.index).tolist()):
                if not (math.isfinite(gp) and math.isfinite(idr)):
                    continue
                if abs(gp) >= 0.40:
                    # Causal gap-fade: fade direction of opening gap across open->close session
                    sig = -1.0 if gp > 0 else 1.0
                    net_bps = sig * (idr * 10_000.0) - cost_bps_rt
                    gap_trades_all.append((ts, net_bps))

    gap_trades_all.sort(key=lambda x: x[0])
    if gap_trades_all:
        gdf = pd.DataFrame(gap_trades_all, columns=["ts", "bps"])
        split = int(len(gdf) * 0.70)

        def _gstats(sub: pd.DataFrame, lbl: str) -> dict[str, Any]:
            arr = sub["bps"].to_numpy(dtype=float)
            w, lo = arr[arr > 0], arr[arr < 0]
            dsr = compute_deflated_sharpe_ratio(arr, n_trials=4, min_obs=20)
            return {
                "label": lbl,
                "trades": len(arr),
                "start": sub["ts"].iloc[0].strftime("%Y-%m-%d"),
                "end": sub["ts"].iloc[-1].strftime("%Y-%m-%d"),
                "win_rate_pct": round(100.0 * len(w) / len(arr), 2),
                "avg_net_bps": round(float(arr.mean()), 2),
                "pf": round(float(w.sum() / abs(lo.sum())), 3) if len(lo) else None,
                "dsr_ls": dsr.dsr_ls_probability,
            }

        gap_summary = {
            "cost_bps_roundtrip": round(cost_bps_rt, 2),
            "full": _gstats(gdf, "FULL"),
            "in_sample": _gstats(gdf.iloc[:split], "IS"),
            "blind_oos": _gstats(gdf.iloc[split:], "BLIND_OOS"),
        }
    else:
        gap_summary = {"trades": 0}

    return {"decomposition": decomp, "index_gap_fade_0_40pct": gap_summary}


def run_stock_inplay_orb_check() -> dict[str, Any]:
    """Test Zarattini 'In-Play' 5m ORB on local F&O single-stock 5m Parquet bars (if present)."""
    lake = get_market_lake()
    eq_dir = lake.base_dir / "ohlcv" / "exchange=NSE" / "instrument=EQ"
    if not eq_dir.exists():
        return {"status": "NO_EQ_5M_PARQUET_DIR"}
    gp = (eq_dir / "**" / "*.parquet").as_posix().replace("'", "''")
    con = lake._open_duckdb()
    try:
        cnt = con.execute(
            f"SELECT COUNT(DISTINCT upper(symbol)), COUNT(*) FROM read_parquet('{gp}', union_by_name=true) WHERE interval = '5m'"
        ).fetchone()
        n_syms, n_rows = int(cnt[0] or 0), int(cnt[1] or 0)
        if n_syms == 0 or n_rows == 0:
            return {"status": "NO_EQ_5M_BARS", "distinct_symbols": n_syms, "rows": n_rows}
        # Pick top 20 most complete liquid stocks
        top_syms = [
            r[0]
            for r in con.execute(
                f"SELECT upper(symbol) AS s, COUNT(*) AS c FROM read_parquet('{gp}', union_by_name=true) "
                f"WHERE interval = '5m' GROUP BY s HAVING c >= 500 ORDER BY c DESC LIMIT 20"
            ).fetchall()
        ]
        if not top_syms:
            return {"status": "INSUFFICIENT_EQ_5M_BARS", "distinct_symbols": n_syms, "rows": n_rows}
        ph = ", ".join("?" for _ in top_syms)
        df = con.execute(
            f"SELECT upper(symbol) AS sym, ts, open, high, low, close, volume "
            f"FROM read_parquet('{gp}', union_by_name=true) "
            f"WHERE interval = '5m' AND upper(symbol) IN ({ph}) ORDER BY sym, ts",
            top_syms,
        ).df()
    finally:
        con.close()

    from market.ohlcv_utils import ensure_tz_naive_index

    bars: dict[str, pd.DataFrame] = {}
    df["ts"] = pd.to_datetime(df["ts"])
    for sym_u, grp in df.groupby("sym", sort=False):
        sub = grp.drop(columns=["sym"]).drop_duplicates(subset=["ts"], keep="last").set_index("ts")
        bars[str(sym_u)] = ensure_tz_naive_index(sub, tz_convert="Asia/Kolkata")

    return {
        "status": "AVAILABLE",
        "stocks_tested": len(bars),
        "rows_loaded": len(df),
        "naive_orb": run_orb_inplay_ablation(bars, inplay_only=False, cost_bps_roundtrip=14.0),
        "inplay_orb": run_orb_inplay_ablation(
            bars, inplay_only=True, min_gap_pct=0.80, min_or_rvol=2.0, cost_bps_roundtrip=14.0
        ),
    }


def run_suppressed_gate_audit() -> dict[str, Any]:
    """Summarize persisted shadow_candidates.json veto counts and forward-evaluation outcomes."""
    p = app_data_path("shadow_candidates.json")
    if not p.exists():
        return {"status": "MISSING"}
    items = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(items, list):
        return {"status": "UNEXPECTED_FORMAT"}
    gate_counts = Counter(str(x.get("suppressed_by_gate") or "UNKNOWN") for x in items)
    by_gate: dict[str, dict[str, Any]] = {}
    for x in items:
        g = str(x.get("suppressed_by_gate") or "UNKNOWN")
        st = by_gate.setdefault(
            g,
            {"total": 0, "evaluated": 0, "avoided_loss": 0, "missed_win": 0, "net_outcomes_r": []},
        )
        st["total"] += 1
        if x.get("evaluated"):
            st["evaluated"] += 1
            r = x.get("net_outcome_r")
            if r is not None:
                rf = float(r)
                st["net_outcomes_r"].append(rf)
                if rf < 0:
                    st["avoided_loss"] += 1
                elif rf > 0:
                    st["missed_win"] += 1
    summary = {}
    for g, st in sorted(by_gate.items(), key=lambda kv: kv[1]["total"], reverse=True)[:12]:
        rs = st["net_outcomes_r"]
        summary[g] = {
            "total": st["total"],
            "evaluated": st["evaluated"],
            "avoided_loss": st["avoided_loss"],
            "missed_win": st["missed_win"],
            "avg_suppressed_r": round(float(np.mean(rs)), 3) if rs else None,
        }
    return {
        "total_candidates": len(items),
        "total_evaluated": sum(1 for x in items if x.get("evaluated")),
        "top_gates": dict(gate_counts.most_common(12)),
        "by_gate": summary,
    }


def main() -> int:
    fix_windows_console()
    out = {
        "evaluated_at": pd.Timestamp.now(tz=IST).isoformat(),
        "gg4_ablation": run_gg4_ablation(),
        "overnight_intraday_gap_fade": run_overnight_intraday_and_gap_fade(),
        "stock_inplay_orb": run_stock_inplay_orb_check(),
        "suppressed_gate_audit": run_suppressed_gate_audit(),
    }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
