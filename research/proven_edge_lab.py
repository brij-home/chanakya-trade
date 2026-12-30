"""research/proven_edge_lab.py — Causal Benchmark Lab for Peer-Reviewed Quant Edges.

Evaluates two proven low-overfit institutional strategy families directly on real local
ChanakyaTrade data (`eod_bars.db` + `warehouse/lake/ohlcv/`) with zero API calls:
  1. Low-Turnover Volatility-Targeted TSMOM (Moskowitz-Ooi-Pedersen + Moreira-Muir)
     on multi-year daily index/F&O bars with Apr-2026 futures STT (0.05% sell) & slippage.
  2. Catalyst/RVOL-Gated "In-Play" 5m ORB + ATR Trailing Stop (Zarattini-Barbon-Aziz)
     compared head-to-head against naive un-gated 5m ORB with identical costs.

Reports honest out-of-sample PF, Sharpe, Max DD%, turnover, DSR-L (2014), DSR-LS (2026),
effective trials N_eff, and MinTRL. Never fabricates data or guarantees alpha.

Usage:
    .venv\\Scripts\\python.exe -m research.proven_edge_lab
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, time as dt_time
from typing import Any, Optional, Sequence

import numpy as np
import pandas as pd

from config.constants import IST
from config.encoding import fix_windows_console
from config.paths import app_data_path
from engine.charges import calculate_transaction_charges
from engine.statistical_governance import compute_deflated_sharpe_ratio
from market.ohlcv_utils import ensure_tz_naive_index
from storage.market_lake import get_market_lake


def _load_daily_series_from_eod_db(
    symbols: Sequence[str], *, min_bars: int = 300
) -> dict[str, pd.DataFrame]:
    eod_path = app_data_path("eod_bars.db")
    if not eod_path.exists():
        return {}
    conn = sqlite3.connect(f"file:{eod_path}?mode=ro", uri=True)
    out: dict[str, pd.DataFrame] = {}
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(ohlcv_daily)").fetchall()]
        date_col = "trade_date" if "trade_date" in cols else ("date" if "date" in cols else "ts")
        sym_col = "symbol"
        for sym in symbols:
            rows = conn.execute(
                f'SELECT "{date_col}", open, high, low, close, volume FROM ohlcv_daily '
                f'WHERE UPPER("{sym_col}") = ? ORDER BY "{date_col}" ASC',
                (sym.upper(),),
            ).fetchall()
            if len(rows) < min_bars:
                continue
            df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
            df["date"] = pd.to_datetime(df["date"])
            df = df.drop_duplicates(subset=["date"], keep="last").set_index("date").sort_index()
            for c in ("open", "high", "low", "close", "volume"):
                df[c] = pd.to_numeric(df[c], errors="coerce")
            df = df.dropna(subset=["close"])
            if len(df) >= min_bars:
                out[sym.upper()] = df
    finally:
        conn.close()
    return out


def _fut_roundtrip_cost_bps(
    notional: float, trade_date: date, *, slip_bps_side: float = 4.0
) -> float:
    """Compute realistic Indian Futures turnover cost bps (Apr-2026 STT 0.05% sell + Prime + slip)."""
    # One-way turnover cost in bps approximated via calculate_transaction_charges on notional=price*1
    buy_chg = calculate_transaction_charges(
        price=max(10.0, notional),
        quantity=1,
        segment="FUTURES",
        side="BUY",
        exchange="NFO",
        broker="FYERS",
        broker_plan="PRIME",
        trade_date=trade_date,
    ).total_charges
    sell_chg = calculate_transaction_charges(
        price=max(10.0, notional),
        quantity=1,
        segment="FUTURES",
        side="SELL",
        exchange="NFO",
        broker="FYERS",
        broker_plan="PRIME",
        trade_date=trade_date,
    ).total_charges
    avg_one_way_bps = ((float(buy_chg) + float(sell_chg)) / (2.0 * max(1.0, notional))) * 10_000.0
    return avg_one_way_bps + float(slip_bps_side)


def run_vol_targeted_tsmom(
    daily_bars: dict[str, pd.DataFrame],
    *,
    lookback_days: int = 63,
    vol_window: int = 20,
    target_ann_vol: float = 0.12,
    rebalance_band: float = 0.25,
    slip_bps_side: float = 4.0,
    max_leverage: float = 1.5,
    holdout_frac: float = 0.30,
    apply_pit_mask: bool = False,
) -> dict[str, Any]:
    """Evaluate strictly causal Volatility-Targeted TSMOM across daily F&O universe."""
    if not daily_bars:
        return {"status": "NO_DATA"}

    all_daily_rets: dict[str, pd.Series] = {}
    turnover_list: list[float] = []
    # Reference notional ~Rs 10L per futures position for realistic flat Rs 15 brokerage dilution
    cost_bps_one_way = _fut_roundtrip_cost_bps(
        1_000_000.0, date(2026, 12, 24), slip_bps_side=slip_bps_side
    )

    for sym, df in daily_bars.items():
        close = df["close"].astype(float)
        ret = close.pct_change().fillna(0.0)
        # Strictly causal signal at t-1 close governs position held across return t
        mom = close.pct_change(lookback_days).shift(1)
        rv_ann = (ret.rolling(vol_window, min_periods=15).std(ddof=1) * math.sqrt(252.0)).shift(1)
        raw_sign = np.sign(mom).replace(0.0, 0.0)
        vol_scale = (target_ann_vol / rv_ann.clip(lower=0.05)).clip(upper=max_leverage)
        raw_pos = (raw_sign * vol_scale).fillna(0.0).to_numpy(dtype=float)

        # Banded rebalancing kills unnecessary turnover & STT bleed
        pos = np.zeros_like(raw_pos)
        cur = 0.0
        for i in range(len(raw_pos)):
            tgt = raw_pos[i]
            if np.sign(tgt) != np.sign(cur) or abs(tgt - cur) >= rebalance_band:
                cur = tgt
            pos[i] = cur
        pos_s = pd.Series(pos, index=df.index)
        if apply_pit_mask and sym not in ("NIFTY 50", "NIFTY BANK", "NIFTY", "BANKNIFTY", "SENSEX"):
            from market.pit_universe import is_fno_eligible_as_of

            pit_ok = np.array(
                [1.0 if is_fno_eligible_as_of(sym, ts.date())[0] else 0.0 for ts in df.index],
                dtype=float,
            )
            pos_s = pos_s * pit_ok
        turn = pos_s.diff().abs().fillna(0.0)
        turnover_list.append(float(turn.mean() * 252.0))
        cost_ret = turn * (cost_bps_one_way / 10_000.0)
        net_ret = (pos_s * ret) - cost_ret
        all_daily_rets[sym] = net_ret

    panel = pd.DataFrame(all_daily_rets).fillna(0.0).sort_index()
    # Equal-risk across active symbols
    port = panel.mean(axis=1)
    # Trim warmup
    port = port.iloc[max(lookback_days, vol_window) + 2 :]
    if len(port) < 120:
        return {"status": "INSUFFICIENT_HISTORY", "n_days": len(port)}

    split_idx = int(len(port) * (1.0 - holdout_frac))
    full_m = _summarize_daily_returns(port, n_trials=4, label="FULL")
    is_m = _summarize_daily_returns(port.iloc[:split_idx], n_trials=4, label="IN_SAMPLE")
    oos_m = _summarize_daily_returns(port.iloc[split_idx:], n_trials=4, label="BLIND_OOS")
    return {
        "strategy": f"VOL_TARGET_TSMOM_{lookback_days}D",
        "symbols": sorted(daily_bars.keys()),
        "cost_bps_one_way": round(cost_bps_one_way, 2),
        "avg_ann_one_way_turnover": round(float(np.mean(turnover_list)), 2),
        "full": full_m,
        "in_sample": is_m,
        "blind_oos": oos_m,
    }


def _summarize_daily_returns(rets: pd.Series, *, n_trials: float, label: str) -> dict[str, Any]:
    arr = rets.to_numpy(dtype=float)
    mu = float(np.mean(arr))
    sd = float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0
    ann_ret = mu * 252.0 * 100.0
    ann_vol = sd * math.sqrt(252.0) * 100.0
    sharpe = (mu / sd) * math.sqrt(252.0) if sd > 1e-12 else 0.0
    eq = np.cumprod(1.0 + arr)
    peak = np.maximum.accumulate(eq)
    max_dd = float(np.min((eq / np.maximum(peak, 1e-9)) - 1.0) * 100.0)
    gains = float(np.sum(arr[arr > 0]))
    losses = abs(float(np.sum(arr[arr < 0])))
    pf = round(gains / losses, 3) if losses > 0 else None
    dsr = compute_deflated_sharpe_ratio(arr, n_trials=n_trials, min_obs=30)
    return {
        "label": label,
        "n_days": int(len(arr)),
        "start": rets.index[0].strftime("%Y-%m-%d"),
        "end": rets.index[-1].strftime("%Y-%m-%d"),
        "ann_return_pct": round(ann_ret, 2),
        "ann_vol_pct": round(ann_vol, 2),
        "sharpe": round(sharpe, 3),
        "profit_factor": pf,
        "max_dd_pct": round(max_dd, 2),
        "dsr_l": dsr.dsr_probability,
        "dsr_ls": dsr.dsr_ls_probability,
        "min_trl_days": dsr.min_trl,
    }


def _load_5m_index_bars_from_lake() -> dict[str, pd.DataFrame]:
    lake = get_market_lake()
    ohlcv_dir = lake.base_dir / "ohlcv"
    out: dict[str, pd.DataFrame] = {}
    con = lake._open_duckdb()
    try:
        for exch, syms in (
            ("NSE", ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")),
            ("BSE", ("SENSEX",)),
        ):
            idx_dir = ohlcv_dir / f"exchange={exch}" / "instrument=INDEX"
            if not idx_dir.exists():
                continue
            gp = (idx_dir / "**" / "*.parquet").as_posix().replace("'", "''")
            ph = ", ".join("?" for _ in syms)
            df = con.execute(
                f"SELECT upper(symbol) AS sym, ts, open, high, low, close, volume "
                f"FROM read_parquet('{gp}', union_by_name=true) "
                f"WHERE upper(symbol) IN ({ph}) AND interval = '5m' "
                f"ORDER BY sym ASC, ts ASC",
                list(syms),
            ).df()
            if df is None or df.empty:
                continue
            df["ts"] = pd.to_datetime(df["ts"])
            for sym_u, grp in df.groupby("sym", sort=False):
                sub = (
                    grp.drop(columns=["sym"])
                    .drop_duplicates(subset=["ts"], keep="last")
                    .set_index("ts")
                )
                out[str(sym_u)] = ensure_tz_naive_index(sub, tz_convert="Asia/Kolkata")
    finally:
        con.close()
    return out


def run_orb_inplay_ablation(
    bars_5m: dict[str, pd.DataFrame],
    *,
    inplay_only: bool,
    min_gap_pct: float = 0.35,
    min_or_rvol: float = 1.6,
    trail_atr_mult: float = 2.0,
    cost_bps_roundtrip: float = 10.0,
) -> dict[str, Any]:
    """Compare causal 5m ORB + ATR trailing stop: naive vs Zarattini 'In-Play' catalyst gate."""
    from analysis.technical import atr_array

    trades_r: list[float] = []
    trades_bps: list[float] = []
    dates_out: list[date] = []

    for sym, df in sorted(bars_5m.items()):
        if len(df) < 100 or not isinstance(df.index, pd.DatetimeIndex):
            continue
        o = df["open"].to_numpy(dtype=float)
        h = df["high"].to_numpy(dtype=float)
        l = df["low"].to_numpy(dtype=float)
        c = df["close"].to_numpy(dtype=float)
        v = df["volume"].to_numpy(dtype=float) if "volume" in df.columns else np.zeros(len(df))
        atr = np.maximum(atr_array(h, l, c, period=14, smoothing="wilder", min_periods=1), 1e-6)
        has_vol = float(np.sum(v)) > 0

        by_day: dict[date, list[int]] = {}
        for idx, d in enumerate(df.index.date):
            by_day.setdefault(d, []).append(idx)
        day_keys = sorted(by_day.keys())

        prior_or_vols: list[float] = []
        prior_close: Optional[float] = None

        for d in day_keys:
            idxs = by_day[d]
            if len(idxs) < 12:
                prior_close = float(c[idxs[-1]])
                continue
            or_idx = idxs[0]  # Strict 5-minute opening range (Zarattini-Barbon-Aziz)
            or_hi, or_lo, or_open = float(h[or_idx]), float(l[or_idx]), float(o[or_idx])
            or_rng = or_hi - or_lo
            or_vol = float(v[or_idx])
            gap_pct = (
                ((or_open - prior_close) / prior_close) * 100.0
                if (prior_close is not None and prior_close > 0)
                else 0.0
            )
            med_or_vol = float(np.median(prior_or_vols[-20:])) if len(prior_or_vols) >= 5 else 0.0
            or_rvol = (or_vol / med_or_vol) if (has_vol and med_or_vol > 0) else 1.0
            prior_or_vols.append(or_vol)
            prior_close = float(c[idxs[-1]])

            if or_rng <= 1e-6:
                continue
            if inplay_only:
                is_gap_play = abs(gap_pct) >= min_gap_pct
                is_vol_play = has_vol and or_rvol >= min_or_rvol
                if not (is_gap_play or is_vol_play):
                    continue

            # One breakout trade per symbol per day max (strict causal next-bar open entry)
            entered = False
            for k_pos, j in enumerate(idxs[1:-1], start=1):
                t_j = df.index[j].time()
                if t_j >= dt_time(11, 30):
                    break
                direction = 0
                if c[j] > or_hi:
                    direction = 1
                elif c[j] < or_lo:
                    direction = -1
                if direction == 0:
                    continue
                if inplay_only and abs(gap_pct) >= min_gap_pct and np.sign(gap_pct) != direction:
                    continue
                ent_j = idxs[k_pos + 1]
                entry_px = float(o[ent_j])
                init_stop = float(or_lo if direction == 1 else or_hi)
                risk_pts = abs(entry_px - init_stop)
                if risk_pts <= 1e-6:
                    continue
                # ATR trailing stop, no fixed premature TP, flat by 15:15
                best_px = entry_px
                trail_stop = init_stop
                exit_px = float(c[idxs[-1]])
                for m in idxs[k_pos + 1 :]:
                    t_m = df.index[m].time()
                    if direction == 1:
                        if l[m] <= trail_stop:
                            exit_px = trail_stop
                            break
                        best_px = max(best_px, float(h[m]))
                        trail_stop = max(trail_stop, best_px - trail_atr_mult * float(atr[m]))
                    else:
                        if h[m] >= trail_stop:
                            exit_px = trail_stop
                            break
                        best_px = min(best_px, float(l[m]))
                        trail_stop = min(trail_stop, best_px + trail_atr_mult * float(atr[m]))
                    if t_m >= dt_time(15, 15):
                        exit_px = float(c[m])
                        break

                raw_bps = direction * ((exit_px - entry_px) / entry_px) * 10_000.0
                net_bps = raw_bps - float(cost_bps_roundtrip)
                cost_r = (entry_px * (cost_bps_roundtrip / 10_000.0)) / risk_pts
                net_r = (direction * (exit_px - entry_px) / risk_pts) - cost_r
                trades_r.append(float(net_r))
                trades_bps.append(float(net_bps))
                dates_out.append(d)
                entered = True
                break
            if not entered:
                continue

    if not trades_r:
        return {"variant": "IN_PLAY_ORB" if inplay_only else "NAIVE_ORB", "trades": 0}
    arr_r = np.asarray(trades_r, dtype=float)
    wins = arr_r[arr_r > 0]
    losses = arr_r[arr_r < 0]
    pf = round(float(wins.sum() / abs(losses.sum())), 3) if len(losses) > 0 else None
    dsr = compute_deflated_sharpe_ratio(arr_r, n_trials=4, min_obs=20)
    return {
        "variant": "IN_PLAY_ORB_TRAIL" if inplay_only else "NAIVE_ORB_TRAIL",
        "trades": int(len(arr_r)),
        "win_rate_pct": round(100.0 * len(wins) / len(arr_r), 2),
        "avg_win_r": round(float(wins.mean()), 3) if len(wins) else 0.0,
        "avg_loss_r": round(float(losses.mean()), 3) if len(losses) else 0.0,
        "expectancy_r": round(float(arr_r.mean()), 4),
        "avg_net_bps": round(float(np.mean(trades_bps)), 2),
        "profit_factor": pf,
        "dsr_l": dsr.dsr_probability,
        "dsr_ls": dsr.dsr_ls_probability,
    }


def main() -> int:
    fix_windows_console()
    universe = [
        "NIFTY 50",
        "NIFTY BANK",
        "RELIANCE",
        "HDFCBANK",
        "ICICIBANK",
        "INFY",
        "TCS",
        "SBIN",
        "AXISBANK",
        "LT",
        "BHARTIARTL",
        "BAJFINANCE",
        "KOTAKBANK",
        "ITC",
        "HINDUNILVR",
    ]
    daily = _load_daily_series_from_eod_db(universe, min_bars=300)
    stock_universe = [s for s in universe if s not in ("NIFTY 50", "NIFTY BANK")]
    all_dates = [df.index.min().date() for df in daily.values() if len(df) > 0]
    end_dates = [df.index.max().date() for df in daily.values() if len(df) > 0]
    pit_audit: dict[str, Any] = {"status": "NO_DATA"}
    if all_dates and end_dates:
        from market.pit_universe import audit_backtest_universe_biases

        pit_audit = audit_backtest_universe_biases(
            stock_universe,
            start_date=min(all_dates),
            end_date=max(end_dates),
        )
    tsmom_63 = run_vol_targeted_tsmom(daily, lookback_days=63, apply_pit_mask=True)
    tsmom_126 = run_vol_targeted_tsmom(daily, lookback_days=126, apply_pit_mask=True)

    bars_5m = _load_5m_index_bars_from_lake()
    orb_naive = run_orb_inplay_ablation(bars_5m, inplay_only=False)
    orb_inplay = run_orb_inplay_ablation(bars_5m, inplay_only=True)

    out = {
        "evaluated_at": pd.Timestamp.now(tz=IST).isoformat(),
        "daily_symbols_loaded": len(daily),
        "pit_universe_audit": pit_audit,
        "tsmom_63d": tsmom_63,
        "tsmom_126d": tsmom_126,
        "orb_naive": orb_naive,
        "orb_inplay": orb_inplay,
    }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
