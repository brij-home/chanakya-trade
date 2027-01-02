"""
alpha/delivery_panic_scanner.py
───────────────────────────────
Read-only, strictly causal post-close scanner built from the two statistically
validated swing edges on official NSE UDiFF CM + 10-year EOD history (2027-01-02):

  1. DELIVERY_PANIC_BOUNCE (Lab 3 + Lab 4):
       - Official NSE udiff_cm delivery_pct z-score >= 2.0 (vs prior 20d, lagged 1d)
       - Sharp down day: ret_1d < -2.5%
       - Verified H1+H2 excess alpha: 10d +106.9 bps (t=+3.34), 20d +145.7 bps (t=+3.21)
       - Upgraded to HIGH_CONFLUENCE when ALSO close > SMA(200) and 3-day flush <= -2.5 ATR
         (Lab 4 10Y OOS: +86.2 bps 5d gross, +76.3 bps net FUT, t=+3.19).

  2. LOW_DELIVERY_CHURN_VETO (Lab 3 negative control):
       - Official NSE udiff_cm delivery_pct z-score <= -1.5
       - Verified H1+H2 drag: 5d -33.2 bps (t=-4.63 across n=4,760) -> AVOID / veto swings.

Zero broker calls, zero mutations, zero Telegram dispatches (RESEARCH_ONLY_READ_ONLY).

Usage:
    .venv\\Scripts\\python.exe -m alpha.delivery_panic_scanner
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import duckdb
import numpy as np
import pandas as pd

from config.constants import IST_ZONE
from config.paths import app_data_path

MIN_MEDIAN_TURNOVER_INR = 2.5e8  # ₹25 Cr median 20d turnover
MIN_CLOSE_INR = 50.0
MIN_TRADES = 500
MIN_HISTORY_DAYS = 20


@dataclass(frozen=True)
class DeliveryPanicCandidate:
    symbol: str
    session_date: str
    bucket: str  # "HIGH_CONFLUENCE" | "DELIVERY_PANIC_BOUNCE" | "DELIVERY_SPIKE_WATCH" | "LOW_DELIVERY_CHURN_VETO"
    close: float
    ret_1d_pct: float
    delivery_pct: float
    delivery_z: float
    turnover_cr: float
    above_sma200: Optional[bool] = None
    flush_z3: Optional[float] = None
    avg_trade_size_z: Optional[float] = None
    rationale: str = ""


@dataclass(frozen=True)
class DeliveryPanicScanResult:
    status: str  # "OK" | "UNAVAILABLE"
    provenance: str
    as_of_ist: str
    latest_session_date: Optional[str]
    liquid_universe_count: int
    high_confluence: list[DeliveryPanicCandidate] = field(default_factory=list)
    panic_bounces: list[DeliveryPanicCandidate] = field(default_factory=list)
    watch_list: list[DeliveryPanicCandidate] = field(default_factory=list)
    low_delivery_vetoes: list[DeliveryPanicCandidate] = field(default_factory=list)
    low_delivery_veto_map: dict[str, float] = field(default_factory=dict)
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def scan_delivery_panic_from_df(
    df: pd.DataFrame,
    *,
    sma200_by_symbol: Optional[dict[str, float]] = None,
    atr14_pct_by_symbol: Optional[dict[str, float]] = None,
    ret3_by_symbol: Optional[dict[str, float]] = None,
    as_of_ist: Optional[str] = None,
    max_vetoes: int = 25,
) -> DeliveryPanicScanResult:
    """Pure causal scan on official UDiFF CM rows (required cols: ts, symbol, close, turnover, trades, delivery_pct)."""
    ts_now = as_of_ist or datetime.now(IST_ZONE).isoformat()
    req_cols = {"ts", "symbol", "close", "turnover", "trades", "delivery_pct"}
    if df is None or df.empty or not req_cols.issubset(df.columns):
        return DeliveryPanicScanResult(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=ts_now,
            latest_session_date=None,
            liquid_universe_count=0,
            reason="Missing required UDiFF CM columns or empty input.",
        )

    work = df.copy()
    work["ts"] = pd.to_datetime(work["ts"])
    work = work.drop_duplicates(subset=["symbol", "ts"], keep="last").sort_values(["symbol", "ts"])
    work = work[
        (work["close"] >= MIN_CLOSE_INR)
        & (work["turnover"] > 0)
        & (work["trades"] >= MIN_TRADES)
        & (work["delivery_pct"] > 0)
    ]
    if work.empty:
        return DeliveryPanicScanResult(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=ts_now,
            latest_session_date=None,
            liquid_universe_count=0,
            reason="No liquid EQ rows remained after liquidity/delivery filters.",
        )

    # Filter strictly to liquid stocks with sufficient causal rolling baseline
    med_to = work.groupby("symbol")["turnover"].median()
    cnt_d = work.groupby("symbol")["ts"].count()
    keep = med_to[(med_to >= MIN_MEDIAN_TURNOVER_INR) & (cnt_d >= MIN_HISTORY_DAYS)].index
    work = work[work["symbol"].isin(keep)].copy()
    if work.empty:
        return DeliveryPanicScanResult(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=ts_now,
            latest_session_date=None,
            liquid_universe_count=0,
            reason="Insufficient liquid symbol history for 20d delivery z-score baseline.",
        )

    work["ats"] = work["turnover"] / work["trades"].clip(lower=1)
    g = work.groupby("symbol", sort=False)
    # Strictly lagged 1d rolling baselines (zero lookahead!)
    work["del_mu"] = g["delivery_pct"].transform(
        lambda s: s.shift(1).rolling(20, min_periods=15).mean()
    )
    work["del_sd"] = g["delivery_pct"].transform(
        lambda s: s.shift(1).rolling(20, min_periods=15).std(ddof=1)
    )
    work["ats_mu"] = g["ats"].transform(lambda s: s.shift(1).rolling(20, min_periods=15).mean())
    work["ats_sd"] = g["ats"].transform(
        lambda s: s.shift(1).rolling(20, min_periods=15).std(ddof=1)
    )
    work["del_z"] = (work["delivery_pct"] - work["del_mu"]) / work["del_sd"].replace(0.0, np.nan)
    work["ats_z"] = (work["ats"] - work["ats_mu"]) / work["ats_sd"].replace(0.0, np.nan)
    work["ret_1d_pct"] = g["close"].pct_change() * 100.0
    if ret3_by_symbol is None:
        work["ret_3d_pct"] = g["close"].pct_change(3) * 100.0
    else:
        work["ret_3d_pct"] = work["symbol"].map(lambda s: float(ret3_by_symbol.get(s, np.nan)))

    latest_ts = work["ts"].max()
    latest_str = str(latest_ts)[:10]
    today = work[work["ts"] == latest_ts].dropna(subset=["del_z", "ret_1d_pct"]).copy()

    sma_map = sma200_by_symbol or {}
    atr_map = atr14_pct_by_symbol or {}

    hi_conf: list[DeliveryPanicCandidate] = []
    bounces: list[DeliveryPanicCandidate] = []
    watches: list[DeliveryPanicCandidate] = []
    vetoes: list[DeliveryPanicCandidate] = []

    for r in today.itertuples(index=False):
        sym = str(r.symbol)
        cl = float(r.close)
        r1 = float(r.ret_1d_pct)
        dz = float(r.del_z)
        az = float(r.ats_z) if np.isfinite(r.ats_z) else None
        to_cr = float(r.turnover) / 1e7

        sma200 = sma_map.get(sym)
        above_200 = bool(cl > sma200) if sma200 and sma200 > 0 else None
        atr_pct = atr_map.get(sym)
        r3_pct = float(r.ret_3d_pct) if np.isfinite(r.ret_3d_pct) else None
        flush_z3 = (
            round(r3_pct / (atr_pct * 100.0), 2)
            if (r3_pct is not None and atr_pct and atr_pct > 0)
            else None
        )

        if dz >= 2.0 and r1 < -2.5:
            is_circuit_lock = r1 <= -9.5 or float(r.delivery_pct) >= 98.0
            is_high = bool(
                not is_circuit_lock
                and above_200 is True
                and flush_z3 is not None
                and flush_z3 <= -2.5
            )
            bucket = "HIGH_CONFLUENCE" if is_high else "DELIVERY_PANIC_BOUNCE"
            if is_circuit_lock:
                rat = "CAUTION: lower-circuit/lock risk (ret<=-9.5% or del>=98%) — wait for unlock before entry."
            elif is_high:
                rat = "Institutional delivery capitulation + >SMA200 3d ATR flush (Lab 3 + Lab 4 confluence)."
            else:
                rat = "Official UDiFF delivery spike on sharp red day (Lab 3: +107 bps 10d excess, t=+3.34)."
            cand = DeliveryPanicCandidate(
                symbol=sym,
                session_date=latest_str,
                bucket=bucket,
                close=round(cl, 2),
                ret_1d_pct=round(r1, 2),
                delivery_pct=round(float(r.delivery_pct), 2),
                delivery_z=round(dz, 2),
                turnover_cr=round(to_cr, 1),
                above_sma200=above_200,
                flush_z3=flush_z3,
                avg_trade_size_z=round(az, 2) if az is not None else None,
                rationale=rat,
            )
            (hi_conf if is_high else bounces).append(cand)
        elif dz >= 1.5 and r1 < -2.0 and above_200 is True:
            watches.append(
                DeliveryPanicCandidate(
                    symbol=sym,
                    session_date=latest_str,
                    bucket="DELIVERY_SPIKE_WATCH",
                    close=round(cl, 2),
                    ret_1d_pct=round(r1, 2),
                    delivery_pct=round(float(r.delivery_pct), 2),
                    delivery_z=round(dz, 2),
                    turnover_cr=round(to_cr, 1),
                    above_sma200=above_200,
                    flush_z3=flush_z3,
                    avg_trade_size_z=round(az, 2) if az is not None else None,
                    rationale="Elevated delivery on pullback inside uptrend (>SMA200).",
                )
            )
        elif dz <= -1.5:
            vetoes.append(
                DeliveryPanicCandidate(
                    symbol=sym,
                    session_date=latest_str,
                    bucket="LOW_DELIVERY_CHURN_VETO",
                    close=round(cl, 2),
                    ret_1d_pct=round(r1, 2),
                    delivery_pct=round(float(r.delivery_pct), 2),
                    delivery_z=round(dz, 2),
                    turnover_cr=round(to_cr, 1),
                    above_sma200=above_200,
                    flush_z3=flush_z3,
                    avg_trade_size_z=round(az, 2) if az is not None else None,
                    rationale="Speculative low-delivery churn (Lab 3: -33 bps 5d excess, t=-4.63) -> avoid swings.",
                )
            )

    hi_conf.sort(key=lambda c: c.delivery_z, reverse=True)
    bounces.sort(key=lambda c: c.delivery_z, reverse=True)
    watches.sort(key=lambda c: c.delivery_z, reverse=True)
    vetoes.sort(key=lambda c: c.delivery_z)

    return DeliveryPanicScanResult(
        status="OK",
        provenance="RESEARCH_ONLY_READ_ONLY",
        as_of_ist=ts_now,
        latest_session_date=latest_str,
        liquid_universe_count=int(len(keep)),
        high_confluence=hi_conf,
        panic_bounces=bounces,
        watch_list=watches,
        low_delivery_vetoes=vetoes[:max_vetoes],
        low_delivery_veto_map={c.symbol: c.delivery_z for c in vetoes},
    )


def _compute_eod_trend_maps(
    symbols: list[str], db_path: Path
) -> tuple[dict[str, float], dict[str, float]]:
    """Compute lagged SMA(200) and Wilder ATR(14)/close from eod_bars.db read-only."""
    from engine.db_pool import open_sqlite_connection

    sma_map: dict[str, float] = {}
    atr_map: dict[str, float] = {}
    if not db_path.exists() or not symbols:
        return sma_map, atr_map
    conn = open_sqlite_connection(db_path, timeout_sec=10.0)
    try:
        for sym in symbols:
            rows = conn.execute(
                "SELECT high, low, close FROM ohlcv_daily WHERE symbol=? AND close > 0 ORDER BY date DESC LIMIT 220",
                (sym,),
            ).fetchall()
            if len(rows) < 25:
                continue
            rows.reverse()
            arr = np.array(rows, dtype=float)
            hi, lo, cl = arr[:, 0], arr[:, 1], arr[:, 2]
            if len(cl) >= 200:
                sma_map[sym] = float(np.mean(cl[-200:]))
            if len(cl) >= 16:
                pc = cl[:-1]
                tr = np.maximum(
                    hi[1:] - lo[1:],
                    np.maximum(np.abs(hi[1:] - pc), np.abs(lo[1:] - pc)),
                )
                # Wilder EWM alpha=1/14
                atr = float(
                    pd.Series(tr)
                    .ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False)
                    .mean()
                    .iloc[-2]
                )
                if cl[-2] > 0 and np.isfinite(atr):
                    atr_map[sym] = atr / float(cl[-2])
    finally:
        conn.close()
    return sma_map, atr_map


def run_delivery_panic_scan(
    *,
    udiff_cm_dir: Optional[Path] = None,
    eod_db_path: Optional[Path] = None,
    lookback_days: int = 90,
) -> DeliveryPanicScanResult:
    """Execute read-only post-close scan over local official NSE UDiFF CM Parquet lake."""
    cm_dir = (
        Path(udiff_cm_dir)
        if udiff_cm_dir
        else app_data_path("warehouse", "lake", "udiff_cm", "exchange=NSE")
    )
    if not cm_dir.exists():
        return DeliveryPanicScanResult(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=datetime.now(IST_ZONE).isoformat(),
            latest_session_date=None,
            liquid_universe_count=0,
            reason=f"Official NSE UDiFF CM directory not found: {cm_dir}",
        )

    glob_p = cm_dir.as_posix().replace("'", "''")
    con = duckdb.connect()
    try:
        df = con.execute(
            f"""
            SELECT ts, symbol, close, turnover, trades, delivery_pct
            FROM read_parquet('{glob_p}/**/*.parquet', hive_partitioning=true, union_by_name=true)
            WHERE series = 'EQ' AND close >= {MIN_CLOSE_INR} AND delivery_pct > 0
              AND CAST(ts AS DATE) >= (SELECT MAX(CAST(ts AS DATE)) - INTERVAL {int(lookback_days)} DAY
                                       FROM read_parquet('{glob_p}/**/*.parquet', hive_partitioning=true, union_by_name=true))
            ORDER BY symbol, ts
            """
        ).df()
    finally:
        con.close()

    # Load SMA200/ATR14 only for candidate symbols matching delivery spikes on the latest session
    prelim = scan_delivery_panic_from_df(df)
    if prelim.status != "OK":
        return prelim
    db_p = Path(eod_db_path) if eod_db_path else app_data_path("eod_bars.db")
    enrich_syms = sorted(
        {c.symbol for c in (prelim.panic_bounces + prelim.high_confluence + prelim.watch_list)}
        | {str(s) for s in df[df["ts"] == df["ts"].max()]["symbol"].unique()}
    )
    # Only query symbols with delivery_z candidate hits to keep scan <2s
    hit_syms = sorted({str(s) for s in df[(df["ts"] == df["ts"].max())]["symbol"].unique()})
    # Narrow using prelim bounces + latest rows that had large negative ret_1d
    g_tmp = df.sort_values(["symbol", "ts"]).copy()
    g_tmp["r1"] = g_tmp.groupby("symbol")["close"].pct_change() * 100.0
    neg_today = set(
        g_tmp[(g_tmp["ts"] == g_tmp["ts"].max()) & (g_tmp["r1"] <= -1.8)]["symbol"].astype(str)
    )
    query_syms = sorted((neg_today | {c.symbol for c in prelim.panic_bounces}) & set(hit_syms))
    sma_map, atr_map = _compute_eod_trend_maps(query_syms, db_p)
    del enrich_syms
    return scan_delivery_panic_from_df(
        df,
        sma200_by_symbol=sma_map,
        atr14_pct_by_symbol=atr_map,
    )


def main() -> int:
    res = run_delivery_panic_scan()
    print(json.dumps(res.to_dict(), indent=2))
    return 0 if res.status == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
