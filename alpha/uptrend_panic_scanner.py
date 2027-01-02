"""
alpha/uptrend_panic_scanner.py
──────────────────────────────
Read-only, strictly causal post-close F&O stock scanner implementing the
verified Lab 4 Uptrend Panic Reversal edge (2016–2027, 40 heavyweights):

  - Condition: close > lagged SMA(200) AND 3-day return <= -2.5 × lagged Wilder ATR(14)
  - 10Y Full: +61.3 bps 5d gross (t=+2.90), excess vs NIFTY +43.8 bps (t=+2.33)
  - OOS (2023–2027, n=161): +86.2 bps gross, +76.3 bps net FUT (t=+3.19)
  - Control: Without close > SMA(200), edge collapsed to -8.3 bps.

Adds fail-closed F&O eligibility, ban/MWPL, event-risk shield tags, canonical
lot sizing, and optional official NSE UDiFF CM delivery z-score enrichment
(flagging LOW_DELIVERY_CHURN_VETO when delivery_z <= -1.5).

Zero broker calls, zero mutations, zero Telegram dispatches (RESEARCH_ONLY_READ_ONLY).

Usage:
    .venv\\Scripts\\python.exe -m alpha.uptrend_panic_scanner
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import duckdb
import numpy as np
import pandas as pd

from config.constants import IST_ZONE
from config.paths import app_data_path

_INDEX_ROOTS = frozenset(
    {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX", "INDIAVIX"}
)
_CURRENCY_ROOTS = frozenset({"USDINR", "EURINR", "GBPINR", "JPYINR", "EURUSD", "GBPUSD", "USDJPY"})
MIN_BARS_REQUIRED = 205
TRIGGER_FLUSH_Z3 = -2.5
WATCH_FLUSH_Z3 = -1.8
DELIVERY_CHURN_VETO_Z = -1.5
DELIVERY_SPIKE_BOOST_Z = 2.0


@dataclass(frozen=True)
class UptrendPanicCandidate:
    symbol: str
    session_date: str
    bucket: str  # "HIGH_CONFLUENCE" | "UPTREND_PANIC_TRIGGER" | "UPTREND_PULLBACK_WATCH" | "BLOCKED_COMPLIANCE"
    close: float
    sma200_prev: float
    pct_above_sma200: float
    ret_1d_pct: float
    ret_3d_pct: float
    atr14_prev: float
    atr14_prev_pct: float
    flush_z3: float
    lot_size: int
    notional_1lot_inr: float
    entry_ref: float
    sl_ref: float
    t1_ref: float
    t2_ref: float
    runner_ref: float
    no_chase_boundary: float
    fno_eligible: bool = True
    ban_status: str = "UNKNOWN"
    mwpl_tier: str = "UNAVAILABLE"
    mwpl_utilization_pct: Optional[float] = None
    event_shield_blocked: bool = False
    event_shield_reasons: list[str] = field(default_factory=list)
    delivery_pct: Optional[float] = None
    delivery_z: Optional[float] = None
    low_delivery_churn_caution: bool = False
    rationale: str = ""


@dataclass(frozen=True)
class UptrendPanicScanResult:
    status: str  # "OK" | "UNAVAILABLE"
    provenance: str
    as_of_ist: str
    latest_session_date: Optional[str]
    fno_universe_scanned: int
    high_confluence: list[UptrendPanicCandidate] = field(default_factory=list)
    triggers: list[UptrendPanicCandidate] = field(default_factory=list)
    watch_list: list[UptrendPanicCandidate] = field(default_factory=list)
    blocked_compliance: list[UptrendPanicCandidate] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def compute_wilder_atr14_prev(
    highs: np.ndarray, lows: np.ndarray, closes: np.ndarray
) -> Optional[float]:
    """Compute strictly lagged Wilder ATR(14) as of t-1 (never leaks bar t volatility)."""
    if len(closes) < 17:
        return None
    prev_c = closes[:-1]
    tr = np.maximum(
        highs[1:] - lows[1:],
        np.maximum(np.abs(highs[1:] - prev_c), np.abs(lows[1:] - prev_c)),
    )
    atr_series = pd.Series(tr).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    val = float(atr_series.iloc[-2])
    return val if np.isfinite(val) and val > 0 else None


def _default_delivery_lookup(
    symbols: list[str],
    *,
    as_of_date: str,
    udiff_cm_dir: Optional[Path] = None,
) -> dict[str, tuple[float, float]]:
    """Return {symbol: (delivery_pct, delivery_z)} from official NSE udiff_cm Parquet (lagged 20d z)."""
    cm_dir = (
        Path(udiff_cm_dir)
        if udiff_cm_dir
        else app_data_path("warehouse", "lake", "udiff_cm", "exchange=NSE")
    )
    if not cm_dir.exists() or not symbols:
        return {}
    glob_p = cm_dir.as_posix().replace("'", "''")
    syms_sql = ", ".join("'" + s.replace("'", "''") + "'" for s in sorted(set(symbols)))
    con = duckdb.connect()
    try:
        df = con.execute(
            f"""
            SELECT ts, symbol, delivery_pct
            FROM read_parquet('{glob_p}/**/*.parquet', hive_partitioning=true, union_by_name=true)
            WHERE series = 'EQ' AND delivery_pct > 0
              AND symbol IN ({syms_sql})
              AND CAST(ts AS DATE) <= DATE '{as_of_date}'
              AND CAST(ts AS DATE) >= DATE '{as_of_date}' - INTERVAL 90 DAY
            ORDER BY symbol, ts
            """
        ).df()
    except Exception:
        return {}
    finally:
        con.close()
    if df.empty:
        return {}
    df["ts"] = pd.to_datetime(df["ts"])
    df = df.drop_duplicates(subset=["symbol", "ts"], keep="last").sort_values(["symbol", "ts"])
    g = df.groupby("symbol", sort=False)
    df["mu"] = g["delivery_pct"].transform(lambda s: s.shift(1).rolling(20, min_periods=15).mean())
    df["sd"] = g["delivery_pct"].transform(
        lambda s: s.shift(1).rolling(20, min_periods=15).std(ddof=1)
    )
    df["dz"] = (df["delivery_pct"] - df["mu"]) / df["sd"].replace(0.0, np.nan)
    latest = df.groupby("symbol", sort=False).tail(1)
    out: dict[str, tuple[float, float]] = {}
    for row in latest.itertuples(index=False):
        if np.isfinite(row.dz) and str(row.ts)[:10] == as_of_date:
            out[str(row.symbol)] = (float(row.delivery_pct), float(row.dz))
    return out


def _default_compliance_check(symbol: str, session_date: str) -> dict:
    """Read-only F&O eligibility, ban/MWPL, and event-risk shield lookup (zero REST calls)."""
    from engine.event_risk_shield import evaluate_symbol_event_shield
    from market.instruments import get_fno_lot_size
    from market.pit_universe import is_fno_eligible_as_of

    as_of_d = date.fromisoformat(session_date[:10])
    ref_dt = datetime(as_of_d.year, as_of_d.month, as_of_d.day, 15, 45, tzinfo=IST_ZONE)
    eligible = bool(is_fno_eligible_as_of(symbol, as_of_d))
    shield = evaluate_symbol_event_shield(symbol, as_of_dt=ref_dt, include_network_calendar=False)
    lot = int(get_fno_lot_size(symbol))
    mwpl = shield.get("mwpl_tier") or {}
    return {
        "fno_eligible": eligible,
        "lot_size": max(1, lot),
        "ban_status": str(shield.get("ban_status") or "UNKNOWN"),
        "mwpl_tier": str(mwpl.get("tier") or "UNAVAILABLE"),
        "mwpl_utilization_pct": mwpl.get("mwpl_utilization_pct"),
        "event_shield_blocked": bool(shield.get("block_fresh_entry", False)),
        "event_shield_reasons": list(shield.get("reasons") or []),
    }


def scan_uptrend_panic_from_bars(
    bars_by_symbol: dict[str, pd.DataFrame],
    *,
    delivery_by_symbol: Optional[dict[str, tuple[float, float]]] = None,
    compliance_fn=None,
    as_of_ist: Optional[str] = None,
) -> UptrendPanicScanResult:
    """Pure strictly causal scan across {symbol: DataFrame[date, high, low, close]}."""
    ts_now = as_of_ist or datetime.now(IST_ZONE).isoformat()
    if not bars_by_symbol:
        return UptrendPanicScanResult(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=ts_now,
            latest_session_date=None,
            fno_universe_scanned=0,
            reason="No F&O stock EOD bars supplied.",
        )

    del_map = delivery_by_symbol or {}
    comp_cb = compliance_fn or _default_compliance_check

    scanned = 0
    max_date = ""
    hi_conf: list[UptrendPanicCandidate] = []
    triggers: list[UptrendPanicCandidate] = []
    watches: list[UptrendPanicCandidate] = []
    blocked: list[UptrendPanicCandidate] = []

    # Compute global latest session date across scanned symbols; skip stale symbols
    max_date = ""
    for sym, df in bars_by_symbol.items():
        if df is not None and len(df) >= MIN_BARS_REQUIRED:
            d_s = str(df["date"].max())[:10]
            if d_s > max_date:
                max_date = d_s

    for sym, df in sorted(bars_by_symbol.items()):
        if df is None or len(df) < MIN_BARS_REQUIRED:
            continue
        work = df.sort_values("date").drop_duplicates(subset=["date"], keep="last")
        if len(work) < MIN_BARS_REQUIRED:
            continue
        sess_date = str(work["date"].iloc[-1])[:10]
        if max_date and sess_date != max_date:
            continue
        hi = work["high"].to_numpy(dtype=float)
        lo = work["low"].to_numpy(dtype=float)
        cl = work["close"].to_numpy(dtype=float)
        if not np.all(np.isfinite(cl[-MIN_BARS_REQUIRED:])) or cl[-1] <= 0 or cl[-2] <= 0:
            continue
        if cl[-4] <= 0:
            continue

        scanned += 1

        # Strictly lagged trend (t-200 .. t-1) and Wilder ATR(14) (up to t-1)
        sma200_prev = float(np.mean(cl[-201:-1]))
        if sma200_prev <= 0 or cl[-1] <= sma200_prev:
            continue
        atr14_prev = compute_wilder_atr14_prev(hi, lo, cl)
        if atr14_prev is None or atr14_prev <= 0:
            continue
        atr14_prev_pct = atr14_prev / cl[-2]
        ret_1d = (cl[-1] / cl[-2]) - 1.0
        ret_3d = (cl[-1] / cl[-4]) - 1.0
        flush_z3 = ret_3d / atr14_prev_pct
        if flush_z3 > WATCH_FLUSH_Z3:
            continue

        comp = comp_cb(sym, sess_date)
        lot = int(comp.get("lot_size") or 1)
        fno_eligible = bool(comp.get("fno_eligible", True))
        ban_status = str(comp.get("ban_status") or "UNKNOWN")
        event_blocked = bool(comp.get("event_shield_blocked", False))
        reasons = list(comp.get("event_shield_reasons") or [])

        del_pair = del_map.get(sym)
        del_pct = round(del_pair[0], 2) if del_pair is not None else None
        del_z = round(del_pair[1], 2) if del_pair is not None else None
        churn_caution = bool(del_z is not None and del_z <= DELIVERY_CHURN_VETO_Z)

        entry_ref = round(float(cl[-1]), 2)
        risk = max(0.05, 1.5 * atr14_prev)
        sl_ref = round(max(0.05, entry_ref - risk), 2)
        t1_ref = round(entry_ref + 2.0 * risk, 2)
        t2_ref = round(entry_ref + 4.0 * risk, 2)
        runner_ref = round(entry_ref + 6.0 * risk, 2)
        no_chase = round(entry_ref + 0.35 * atr14_prev, 2)

        is_trigger = flush_z3 <= TRIGGER_FLUSH_Z3
        is_blocked = (not fno_eligible) or ban_status == "BANNED" or event_blocked
        is_high = bool(
            is_trigger
            and not is_blocked
            and not churn_caution
            and del_z is not None
            and del_z >= DELIVERY_SPIKE_BOOST_Z
        )

        if is_blocked:
            bucket = "BLOCKED_COMPLIANCE"
            rat = f"Excluded by compliance gate (eligible={fno_eligible}, ban={ban_status}, shield={reasons})."
        elif is_high:
            bucket = "HIGH_CONFLUENCE"
            rat = "Uptrend panic flush (<= -2.5 ATR, >SMA200) + official UDiFF delivery spike (Lab 3 + Lab 4)."
        elif is_trigger:
            bucket = "UPTREND_PANIC_TRIGGER"
            rat = "Uptrend 3d ATR flush (Lab 4 OOS: +76.3 bps net FUT, t=+3.19)." + (
                " CAUTION: low-delivery churn (delZ<=-1.5, -33 bps drag)." if churn_caution else ""
            )
        else:
            bucket = "UPTREND_PULLBACK_WATCH"
            rat = "Pullback approaching -2.5 ATR flush threshold above lagged SMA(200)."

        cand = UptrendPanicCandidate(
            symbol=sym,
            session_date=sess_date,
            bucket=bucket,
            close=entry_ref,
            sma200_prev=round(sma200_prev, 2),
            pct_above_sma200=round(((cl[-1] / sma200_prev) - 1.0) * 100.0, 2),
            ret_1d_pct=round(ret_1d * 100.0, 2),
            ret_3d_pct=round(ret_3d * 100.0, 2),
            atr14_prev=round(atr14_prev, 2),
            atr14_prev_pct=round(atr14_prev_pct * 100.0, 2),
            flush_z3=round(flush_z3, 2),
            lot_size=lot,
            notional_1lot_inr=round(entry_ref * lot, 2),
            entry_ref=entry_ref,
            sl_ref=sl_ref,
            t1_ref=t1_ref,
            t2_ref=t2_ref,
            runner_ref=runner_ref,
            no_chase_boundary=no_chase,
            fno_eligible=fno_eligible,
            ban_status=ban_status,
            mwpl_tier=str(comp.get("mwpl_tier") or "UNAVAILABLE"),
            mwpl_utilization_pct=comp.get("mwpl_utilization_pct"),
            event_shield_blocked=event_blocked,
            event_shield_reasons=reasons,
            delivery_pct=del_pct,
            delivery_z=del_z,
            low_delivery_churn_caution=churn_caution,
            rationale=rat,
        )
        if bucket == "BLOCKED_COMPLIANCE":
            blocked.append(cand)
        elif bucket == "HIGH_CONFLUENCE":
            hi_conf.append(cand)
        elif bucket == "UPTREND_PANIC_TRIGGER":
            triggers.append(cand)
        else:
            watches.append(cand)

    hi_conf.sort(key=lambda c: c.flush_z3)
    triggers.sort(key=lambda c: c.flush_z3)
    watches.sort(key=lambda c: c.flush_z3)
    blocked.sort(key=lambda c: c.flush_z3)

    if scanned == 0:
        return UptrendPanicScanResult(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=ts_now,
            latest_session_date=None,
            fno_universe_scanned=0,
            reason=f"No F&O stock had >= {MIN_BARS_REQUIRED} clean daily bars.",
        )

    return UptrendPanicScanResult(
        status="OK",
        provenance="RESEARCH_ONLY_READ_ONLY",
        as_of_ist=ts_now,
        latest_session_date=max_date,
        fno_universe_scanned=scanned,
        high_confluence=hi_conf,
        triggers=triggers,
        watch_list=watches,
        blocked_compliance=blocked,
    )


def run_uptrend_panic_scan(
    *,
    eod_db_path: Optional[Path] = None,
    udiff_cm_dir: Optional[Path] = None,
) -> UptrendPanicScanResult:
    """Execute read-only post-close scan across the canonical NSE F&O stock universe."""
    from engine.db_pool import open_sqlite_connection
    from market.instruments import COMMODITY_SYMBOLS, STANDARD_LOT_SIZES

    db_p = Path(eod_db_path) if eod_db_path else app_data_path("eod_bars.db")
    if not db_p.exists():
        return UptrendPanicScanResult(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=datetime.now(IST_ZONE).isoformat(),
            latest_session_date=None,
            fno_universe_scanned=0,
            reason=f"eod_bars.db not found: {db_p}",
        )

    excluded = _INDEX_ROOTS | _CURRENCY_ROOTS | set(COMMODITY_SYMBOLS)
    fno_stocks = sorted(s for s in STANDARD_LOT_SIZES if s not in excluded)
    bars_by_symbol: dict[str, pd.DataFrame] = {}
    conn = open_sqlite_connection(db_p, timeout_sec=10.0)
    try:
        for sym in fno_stocks:
            rows = conn.execute(
                "SELECT date, high, low, close FROM ohlcv_daily "
                "WHERE symbol=? AND close > 0 AND (exchange IS NULL OR exchange='NSE') "
                "ORDER BY date DESC LIMIT 225",
                (sym,),
            ).fetchall()
            if len(rows) >= MIN_BARS_REQUIRED:
                rows.reverse()
                bars_by_symbol[sym] = pd.DataFrame(rows, columns=["date", "high", "low", "close"])
    finally:
        conn.close()

    if not bars_by_symbol:
        return UptrendPanicScanResult(
            status="UNAVAILABLE",
            provenance="RESEARCH_ONLY_READ_ONLY",
            as_of_ist=datetime.now(IST_ZONE).isoformat(),
            latest_session_date=None,
            fno_universe_scanned=0,
            reason="No F&O stock had >= 205 daily bars in eod_bars.db.",
        )

    max_date = max(str(df["date"].iloc[-1])[:10] for df in bars_by_symbol.values())
    del_map = _default_delivery_lookup(
        list(bars_by_symbol.keys()),
        as_of_date=max_date,
        udiff_cm_dir=udiff_cm_dir,
    )
    return scan_uptrend_panic_from_bars(bars_by_symbol, delivery_by_symbol=del_map)


def main() -> int:
    res = run_uptrend_panic_scan()
    print(json.dumps(res.to_dict(), indent=2))
    return 0 if res.status == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
