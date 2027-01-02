"""engine/eod_quality.py — SSOT for EOD provenance, UDiFF reconciliation, anomaly audit & sync history.

Eliminates:
  - Unlabelled OHLCV rows mixing Fyers/yfinance(auto_adjust)/UDiFF bases.
  - Silent equity staleness hidden behind 4-index health checks.
  - In-memory-only DataSyncScheduler completion latches lost on restart.
  - Unaudited corporate-action jumps, renamed-ticker collisions, and MCX/COMEX unit clashes.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

from config.constants import IST
from config.paths import app_data_path
from engine.db_pool import open_sqlite_connection
from engine.sync_runs_ledger import (
    _platform_db_path as _platform_db_path,
    ensure_sync_runs_schema as ensure_sync_runs_schema,
    get_last_successful_sync_dates as get_last_successful_sync_dates,
    get_recent_sync_runs as get_recent_sync_runs,
    record_sync_run as record_sync_run,
    reset_all as _reset_sync_runs,
)

logger = logging.getLogger("engine.eod_quality")

_SCHEMA_INIT_PATHS: set[str] = set()
_SCHEMA_LOCK = threading.Lock()

_COMMODITY_ROOTS: frozenset[str] = frozenset(
    {
        "GOLD",
        "GOLDM",
        "SILVER",
        "SILVERM",
        "CRUDEOIL",
        "CRUDEOILM",
        "NATURALGAS",
        "NATGASMINI",
        "COPPER",
        "ZINC",
        "ALUMINIUM",
        "LEAD",
    }
)
_CRYPTO_SUFFIXES = ("USDT", "BUSD", "BTC", "ETH")
_OHLCV_EXTRA_COLS: tuple[tuple[str, str], ...] = (
    ("source", "TEXT"),
    ("exchange", "TEXT"),
    ("asset_class", "TEXT"),
    ("delivery_qty", "REAL"),
    ("delivery_pct", "REAL"),
    ("is_adjusted", "INTEGER"),
    ("ingested_at", "TEXT"),
)
_META_EXTRA_COLS: tuple[tuple[str, str], ...] = (
    ("exchange", "TEXT"),
    ("asset_class", "TEXT"),
    ("status", "TEXT"),
)
_FUND_EXTRA_COLS: tuple[tuple[str, str], ...] = (("source", "TEXT"), ("fiscal_period", "TEXT"))


def _eod_db_path() -> Path:
    from engine.eod_store import _get_db_path

    return _get_db_path()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def _ensure_columns(
    conn: sqlite3.Connection, table: str, specs: tuple[tuple[str, str], ...]
) -> int:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not exists:
        return 0
    existing = _table_columns(conn, table)
    added = 0
    for col, col_type in specs:
        if col not in existing:
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {col_type}')
            added += 1
    return added


def ensure_eod_quality_schema(
    conn: sqlite3.Connection, *, db_key: str | None = None
) -> dict[str, int]:
    """Idempotently add provenance/metadata columns and quarantine table (zero table rewrite)."""
    if db_key and db_key in _SCHEMA_INIT_PATHS:
        return {"already_initialized": 1}
    added = 0
    added += _ensure_columns(conn, "ohlcv_daily", _OHLCV_EXTRA_COLS)
    added += _ensure_columns(conn, "symbol_meta", _META_EXTRA_COLS)
    added += _ensure_columns(conn, "company_fundamentals", _FUND_EXTRA_COLS)
    added += _ensure_columns(conn, "company_forensics", _FUND_EXTRA_COLS)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS eod_data_quality_quarantine (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            reason TEXT NOT NULL,
            severity TEXT NOT NULL,
            action_taken TEXT NOT NULL,
            old_close REAL,
            new_close REAL,
            details_json TEXT,
            detected_at TEXT NOT NULL,
            UNIQUE(symbol, trade_date, reason)
        )
        """
    )
    conn.commit()
    if db_key:
        with _SCHEMA_LOCK:
            _SCHEMA_INIT_PATHS.add(db_key)
    return {"columns_added": added}


def _safe_opt_float(val: Any) -> float | None:
    """Parse an optional finite float (rejecting None, NaN, inf, and pandas <NA>)."""
    if val is None:
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def classify_symbol_asset_class(symbol: str) -> tuple[str, str]:
    """Return deterministic ``(asset_class, exchange)`` for EOD classification."""
    s = str(symbol or "").upper().strip()
    if (
        s.startswith("CRYPTO:")
        or any(s.endswith(sfx) for sfx in _CRYPTO_SUFFIXES)
        or s in {"BTC", "ETH", "BNB", "SOL", "XRP", "DOGE"}
    ):
        return "CRYPTO", "CRYPTO"
    if s in {
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "INDIAVIX",
        "NIFTY 50",
        "NIFTY BANK",
        "INDIA VIX",
    }:
        return "INDEX", "NSE"
    if s in {"SENSEX", "BANKEX", "FOCIT"}:
        return "INDEX", "BSE"
    if s in _COMMODITY_ROOTS:
        return "COMMODITY", "MCX"
    if s.endswith(("CE", "PE", "FUT")) and any(ch.isdigit() for ch in s):
        ex = "BFO" if s.startswith(("SENSEX", "BANKEX")) else "NFO"
        return "DERIVATIVE", ex
    return "EQUITY", "NSE"


def reconcile_eod_with_udiff_cm(
    *,
    trade_dates: list[str] | None = None,
    mismatch_pct_threshold: float = 0.5,
    only_existing_symbols: bool = True,
    db_path: Path | None = None,
    lake_root: Path | None = None,
) -> dict[str, Any]:
    """Reconcile ``eod_bars.db`` equity bars against official NSE ``udiff_cm`` Parquet archives.

    - Uses ``series='EQ'`` preferentially (falls back to ``BE``/``SM``/``ST`` only when absent).
    - Records any pre-existing close diverging by > ``mismatch_pct_threshold``% into
      ``eod_data_quality_quarantine`` before updating to official exchange close/volume/delivery.
    - Never fabricates missing rows or touches non-equity/crypto/index series.
    """
    import pyarrow.parquet as pq

    t0 = time.monotonic()
    cm_dir = (lake_root or (app_data_path("warehouse") / "lake")) / "udiff_cm" / "exchange=NSE"
    if not cm_dir.exists():
        return {"status": "UNAVAILABLE", "reason": "udiff_cm NSE lake missing"}

    parquet_files = sorted(cm_dir.rglob("*.parquet"), key=lambda f: f.stat().st_mtime, reverse=True)
    if not parquet_files:
        return {"status": "UNAVAILABLE", "reason": "no udiff_cm parquet files found"}

    wanted = set(trade_dates) if trade_dates else None
    target_db = db_path or _eod_db_path()
    conn = open_sqlite_connection(target_db, timeout_sec=30.0)
    now_iso = datetime.now(IST).isoformat()
    stats: dict[str, Any] = {
        "status": "OK",
        "dates_reconciled": [],
        "rows_upserted": 0,
        "rows_updated": 0,
        "rows_inserted": 0,
        "mismatches_quarantined": 0,
        "delivery_enriched": 0,
    }
    try:
        ensure_eod_quality_schema(conn, db_key=str(target_db.resolve()))
        existing_syms = {
            str(r[0]).upper()
            for r in conn.execute("SELECT DISTINCT symbol FROM ohlcv_daily").fetchall()
        }
        seen_dates: set[str] = set()
        for pf in parquet_files:
            try:
                tbl = pq.read_table(pf)
            except Exception as exc_pq:
                logger.debug("[eod_quality] Skipping unreadable parquet %s: %s", pf.name, exc_pq)
                continue
            df = tbl.to_pandas()
            if df.empty or "ts" not in df.columns or "symbol" not in df.columns:
                continue
            df["d_iso"] = df["ts"].astype(str).str[:10]
            for d_iso, day_df in df.groupby("d_iso", sort=True):
                if wanted is not None and d_iso not in wanted:
                    continue
                if d_iso in seen_dates:
                    continue
                # Rank EQ ahead of BE/SM/ST and take one canonical row per symbol
                work = day_df.copy()
                work["symbol"] = work["symbol"].astype(str).str.upper().str.strip()
                if only_existing_symbols:
                    work = work[work["symbol"].isin(existing_syms)]
                if work.empty:
                    continue
                ser_rank = {"EQ": 0, "BE": 1, "BZ": 2, "SM": 3, "ST": 4}
                work["_rank"] = (
                    work["series"].astype(str).str.upper().str.strip().map(ser_rank).fillna(9)
                    if "series" in work.columns
                    else 0
                )
                work = work.sort_values("_rank").drop_duplicates(subset=["symbol"], keep="first")

                # Fetch existing closes for mismatch detection in one query
                existing_rows = {
                    str(r[0]): (float(r[1]), str(r[2] or ""))
                    for r in conn.execute(
                        "SELECT symbol, close, source FROM ohlcv_daily WHERE date = ?",
                        (d_iso,),
                    ).fetchall()
                }
                to_upsert: list[tuple[Any, ...]] = []
                to_quarantine: list[tuple[Any, ...]] = []
                affected_syms: list[str] = []
                for row in work.itertuples(index=False):
                    sym = str(row.symbol)
                    o = float(getattr(row, "open", 0.0) or 0.0)
                    h = float(getattr(row, "high", 0.0) or 0.0)
                    lo = float(getattr(row, "low", 0.0) or 0.0)
                    c = float(getattr(row, "close", 0.0) or 0.0)
                    if min(o, h, lo, c) <= 0 or h < lo:
                        continue
                    v = int(_safe_opt_float(getattr(row, "volume", 0)) or 0)
                    tov_opt = _safe_opt_float(getattr(row, "turnover", None))
                    tov = tov_opt if tov_opt is not None else float(c * v)
                    dq = _safe_opt_float(getattr(row, "delivery_qty", None))
                    dp = _safe_opt_float(getattr(row, "delivery_pct", None))
                    if dp is not None:
                        stats["delivery_enriched"] += 1
                    prev_entry = existing_rows.get(sym)
                    if prev_entry is not None:
                        prev_close, prev_src = prev_entry
                        pct_diff = abs(prev_close - c) / c * 100.0 if c > 0 else 0.0
                        if pct_diff > mismatch_pct_threshold:
                            to_quarantine.append(
                                (
                                    sym,
                                    d_iso,
                                    "UDIFF_CLOSE_MISMATCH",
                                    "P1" if pct_diff > 5.0 else "P2",
                                    "RECONCILED_TO_OFFICIAL_UDIFF_CM",
                                    prev_close,
                                    c,
                                    json.dumps(
                                        {
                                            "prev_source": prev_src or "UNKNOWN",
                                            "pct_diff": round(pct_diff, 3),
                                            "volume_udiff": v,
                                        }
                                    ),
                                    now_iso,
                                )
                            )
                        stats["rows_updated"] += 1
                    else:
                        stats["rows_inserted"] += 1
                    to_upsert.append(
                        (
                            sym,
                            d_iso,
                            o,
                            max(h, o, c),
                            min(lo, o, c),
                            c,
                            v,
                            tov,
                            "NSE_UDIFF_CM",
                            "NSE",
                            "EQUITY",
                            dq,
                            dp,
                            0,
                            now_iso,
                        )
                    )
                    affected_syms.append(sym)

                if to_quarantine:
                    conn.executemany(
                        """
                        INSERT INTO eod_data_quality_quarantine (
                            symbol, trade_date, reason, severity, action_taken,
                            old_close, new_close, details_json, detected_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(symbol, trade_date, reason) DO UPDATE SET
                            severity = excluded.severity,
                            action_taken = excluded.action_taken,
                            old_close = excluded.old_close,
                            new_close = excluded.new_close,
                            details_json = excluded.details_json,
                            detected_at = excluded.detected_at
                        """,
                        to_quarantine,
                    )
                    stats["mismatches_quarantined"] += len(to_quarantine)

                if to_upsert:
                    conn.executemany(
                        """
                        INSERT INTO ohlcv_daily (
                            symbol, date, open, high, low, close, volume, turnover,
                            source, exchange, asset_class, delivery_qty, delivery_pct,
                            is_adjusted, ingested_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(symbol, date) DO UPDATE SET
                            open=excluded.open,
                            high=excluded.high,
                            low=excluded.low,
                            close=excluded.close,
                            volume=excluded.volume,
                            turnover=excluded.turnover,
                            source=excluded.source,
                            exchange=excluded.exchange,
                            asset_class=excluded.asset_class,
                            delivery_qty=COALESCE(excluded.delivery_qty, ohlcv_daily.delivery_qty),
                            delivery_pct=COALESCE(excluded.delivery_pct, ohlcv_daily.delivery_pct),
                            is_adjusted=excluded.is_adjusted,
                            ingested_at=excluded.ingested_at
                        """,
                        to_upsert,
                    )
                    # Keep symbol_meta.last_date / last_close / bar_count synchronized
                    for sym in affected_syms:
                        mr = conn.execute(
                            "SELECT MAX(date), MIN(date), COUNT(*) FROM ohlcv_daily WHERE symbol=?",
                            (sym,),
                        ).fetchone()
                        if mr and mr[0]:
                            lc = conn.execute(
                                "SELECT close FROM ohlcv_daily WHERE symbol=? AND date=?",
                                (sym, mr[0]),
                            ).fetchone()
                            conn.execute(
                                "UPDATE symbol_meta SET last_date=?, first_date=?, bar_count=?, "
                                "last_close=?, exchange='NSE', asset_class='EQUITY', updated_at=? "
                                "WHERE symbol=?",
                                (
                                    mr[0],
                                    mr[1],
                                    int(mr[2]),
                                    float(lc[0]) if lc else None,
                                    now_iso,
                                    sym,
                                ),
                            )
                    stats["rows_upserted"] += len(to_upsert)
                    seen_dates.add(d_iso)
                    stats["dates_reconciled"].append(d_iso)
            if wanted is not None and wanted.issubset(seen_dates):
                break
        conn.commit()
    finally:
        conn.close()

    stats["dates_reconciled"] = sorted(stats["dates_reconciled"])
    stats["duration_ms"] = int((time.monotonic() - t0) * 1000)
    record_sync_run(
        job_name="reconcile_eod_udiff_cm",
        session_date=(
            stats["dates_reconciled"][-1] if stats["dates_reconciled"] else date.today().isoformat()
        ),
        status="SUCCESS" if stats["rows_upserted"] > 0 else "SKIPPED",
        rows_ok=stats["rows_upserted"],
        duration_ms=stats["duration_ms"],
    )
    return stats


def quarantine_corrupt_renamed_collision(
    symbol: str,
    trade_date: str,
    *,
    replacement_symbol: str,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Archive and remove a proven corrupt collision row (only when alias target exists cleanly)."""
    target_db = db_path or _eod_db_path()
    conn = open_sqlite_connection(target_db, timeout_sec=15.0)
    now_iso = datetime.now(IST).isoformat()
    try:
        ensure_eod_quality_schema(conn, db_key=str(target_db.resolve()))
        bad_row = conn.execute(
            "SELECT open, high, low, close, volume, turnover, source FROM ohlcv_daily "
            "WHERE symbol=? AND date=?",
            (symbol, trade_date),
        ).fetchone()
        good_row = conn.execute(
            "SELECT close, volume FROM ohlcv_daily WHERE symbol=? AND date=?",
            (replacement_symbol, trade_date),
        ).fetchone()
        if not bad_row or not good_row:
            return {"status": "SKIPPED", "reason": "bad_or_replacement_row_missing"}
        bad_close = float(bad_row[3])
        good_close = float(good_row[0])
        if bad_close > 0 and good_close > 0 and 0.5 <= (bad_close / good_close) <= 2.0:
            return {"status": "SKIPPED", "reason": "prices_consistent_no_collision"}
        conn.execute(
            """
            INSERT INTO eod_data_quality_quarantine (
                symbol, trade_date, reason, severity, action_taken,
                old_close, new_close, details_json, detected_at
            ) VALUES (?, ?, 'RENAMED_SYMBOL_COLLISION', 'P0', 'REMOVED_CORRUPT_ALIAS_ROW', ?, ?, ?, ?)
            ON CONFLICT(symbol, trade_date, reason) DO UPDATE SET
                severity = excluded.severity,
                action_taken = excluded.action_taken,
                old_close = excluded.old_close,
                new_close = excluded.new_close,
                details_json = excluded.details_json,
                detected_at = excluded.detected_at
            """,
            (
                symbol,
                trade_date,
                bad_close,
                good_close,
                json.dumps(
                    {
                        "replacement_symbol": replacement_symbol,
                        "bad_volume": int(bad_row[4]),
                        "good_volume": int(good_row[1]),
                        "bad_source": bad_row[6] or "UNKNOWN",
                    }
                ),
                now_iso,
            ),
        )
        conn.execute("DELETE FROM ohlcv_daily WHERE symbol=? AND date=?", (symbol, trade_date))
        conn.execute(
            "UPDATE symbol_meta SET status='RENAMED_ALIAS', asset_class='EQUITY', updated_at=? WHERE symbol=?",
            (now_iso, symbol),
        )
        mr = conn.execute(
            "SELECT MAX(date), COUNT(*) FROM ohlcv_daily WHERE symbol=?", (symbol,)
        ).fetchone()
        if mr and mr[0]:
            lc = conn.execute(
                "SELECT close FROM ohlcv_daily WHERE symbol=? AND date=?", (symbol, mr[0])
            ).fetchone()
            conn.execute(
                "UPDATE symbol_meta SET last_date=?, bar_count=?, last_close=? WHERE symbol=?",
                (mr[0], int(mr[1]), float(lc[0]) if lc else None, symbol),
            )
        conn.commit()
        return {
            "status": "QUARANTINED_AND_REMOVED",
            "symbol": symbol,
            "trade_date": trade_date,
            "old_close": bad_close,
            "canonical_symbol": replacement_symbol,
            "canonical_close": good_close,
        }
    finally:
        conn.close()


def quarantine_commodity_unit_outlier_bars(
    *,
    since_date: str = "2026-01-01",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Archive & remove proven isolated foreign-currency/unit collision bars on MCX commodities.

    Only removes a bar when BOTH adjacent trading days exist, agree within +/-18%
    (same currency/unit regime), and the bracketed bar deviates by > 4x from their midpoint.
    """
    target_db = db_path or _eod_db_path()
    conn = open_sqlite_connection(target_db, timeout_sec=15.0)
    now_iso = datetime.now(IST).isoformat()
    removed: list[dict[str, Any]] = []
    try:
        ensure_eod_quality_schema(conn, db_key=str(target_db.resolve()))
        syms = sorted(_COMMODITY_ROOTS)
        ph = ",".join("?" * len(syms))
        rows = conn.execute(
            f"""
            SELECT symbol, date, close, prev_date, prev_close, next_date, next_close, volume, source
            FROM (
                SELECT symbol, date, close, volume, source,
                       LAG(date) OVER (PARTITION BY symbol ORDER BY date) AS prev_date,
                       LAG(close) OVER (PARTITION BY symbol ORDER BY date) AS prev_close,
                       LEAD(date) OVER (PARTITION BY symbol ORDER BY date) AS next_date,
                       LEAD(close) OVER (PARTITION BY symbol ORDER BY date) AS next_close
                FROM ohlcv_daily
                WHERE symbol IN ({ph}) AND date >= ?
            )
            WHERE prev_close > 0 AND next_close > 0 AND close > 0
              AND (prev_close / next_close) BETWEEN 0.85 AND 1.18
              AND (close / ((prev_close + next_close) / 2.0) > 4.0
                   OR close / ((prev_close + next_close) / 2.0) < 0.25)
            ORDER BY date, symbol
            """,
            [*syms, since_date],
        ).fetchall()
        for sym, d_s, cl, p_d, p_c, n_d, n_c, vol, src in rows:
            mid = (float(p_c) + float(n_c)) / 2.0
            ratio = round(float(cl) / mid, 4) if mid > 0 else 0.0
            conn.execute(
                """
                INSERT INTO eod_data_quality_quarantine (
                    symbol, trade_date, reason, severity, action_taken,
                    old_close, new_close, details_json, detected_at
                ) VALUES (?, ?, 'COMMODITY_UNIT_COLLISION', 'P0', 'REMOVED_ISOLATED_UNIT_OUTLIER', ?, NULL, ?, ?)
                ON CONFLICT(symbol, trade_date, reason) DO UPDATE SET
                    severity = excluded.severity,
                    action_taken = excluded.action_taken,
                    old_close = excluded.old_close,
                    new_close = excluded.new_close,
                    details_json = excluded.details_json,
                    detected_at = excluded.detected_at
                """,
                (
                    str(sym),
                    str(d_s),
                    float(cl),
                    json.dumps(
                        {
                            "prev_date": str(p_d),
                            "prev_close": round(float(p_c), 4),
                            "next_date": str(n_d),
                            "next_close": round(float(n_c), 4),
                            "midpoint_ratio": ratio,
                            "volume": int(vol or 0),
                            "bad_source": src or "UNKNOWN",
                        }
                    ),
                    now_iso,
                ),
            )
            conn.execute("DELETE FROM ohlcv_daily WHERE symbol=? AND date=?", (sym, d_s))
            mr = conn.execute(
                "SELECT MAX(date), COUNT(*) FROM ohlcv_daily WHERE symbol=?", (sym,)
            ).fetchone()
            if mr and mr[0]:
                lc = conn.execute(
                    "SELECT close FROM ohlcv_daily WHERE symbol=? AND date=?", (sym, mr[0])
                ).fetchone()
                conn.execute(
                    "UPDATE symbol_meta SET last_date=?, bar_count=?, last_close=?, "
                    "asset_class='COMMODITY', exchange='MCX', updated_at=? WHERE symbol=?",
                    (mr[0], int(mr[1]), float(lc[0]) if lc else None, now_iso, sym),
                )
            removed.append(
                {
                    "symbol": str(sym),
                    "trade_date": str(d_s),
                    "bad_close": float(cl),
                    "neighbor_midpoint": round(mid, 2),
                    "ratio": ratio,
                }
            )
        conn.commit()
        return {"status": "OK", "removed_count": len(removed), "removed": removed}
    finally:
        conn.close()


def audit_eod_quality(
    *,
    since_date: str = "2026-01-01",
    expected_date: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only EOD quality scorecard (staleness, provenance, jumps, weekends, quarantine)."""
    from market.calendar import get_latest_completed_trading_day

    target_db = db_path or _eod_db_path()
    if not target_db.exists():
        return {"status": "UNAVAILABLE", "reason": "eod_bars.db missing"}
    exp_d = expected_date or get_latest_completed_trading_day(exchange="NSE").isoformat()
    conn = open_sqlite_connection(target_db, timeout_sec=15.0, read_only=True, row_factory=None)
    try:
        cols = _table_columns(conn, "ohlcv_daily")
        total_rows = int(conn.execute("SELECT COUNT(*) FROM ohlcv_daily").fetchone()[0])
        total_syms = int(
            conn.execute("SELECT COUNT(DISTINCT symbol) FROM ohlcv_daily").fetchone()[0]
        )
        env_bad = int(
            conn.execute(
                "SELECT COUNT(*) FROM ohlcv_daily WHERE high < low OR open <= 0 OR close <= 0 OR volume < 0"
            ).fetchone()[0]
        )

        # NIFTY500 breadth freshness
        n500_fresh = 0
        n500_total = 0
        try:
            from analysis.universe import get_universe

            n500 = [s.upper() for s in (get_universe("NIFTY500") or [])]
            if n500:
                ph = ",".join("?" * len(n500))
                n500_total = len(n500)
                n500_fresh = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM (SELECT symbol, MAX(date) AS mx FROM ohlcv_daily "
                        f"WHERE symbol IN ({ph}) GROUP BY symbol) WHERE mx >= ?",
                        [*n500, exp_d],
                    ).fetchone()[0]
                )
        except Exception as exc_n500:
            logger.debug("[eod_quality] NIFTY500 freshness note: %s", exc_n500)

        # Classified >35% jumps since since_date (separating multi-week bar gaps from 1-session anomalies)
        raw_jumps = conn.execute(
            "SELECT symbol, date, prev_date, close, pc FROM ("
            "  SELECT symbol, date, close, "
            "         LAG(date) OVER (PARTITION BY symbol ORDER BY date) AS prev_date, "
            "         LAG(close) OVER (PARTITION BY symbol ORDER BY date) AS pc "
            "  FROM ohlcv_daily WHERE date >= ?"
            ") WHERE pc > 0 AND (close / pc > 1.35 OR close / pc < 0.65) ORDER BY date DESC",
            (since_date,),
        ).fetchall()
        jump_buckets: dict[str, int] = {
            "COMMODITY_UNIT_COLLISION": 0,
            "DERIVATIVE_SWING": 0,
            "CRYPTO_VOLATILITY": 0,
            "EQUITY_SPLIT_OR_ANOMALY": 0,
            "EQUITY_GAP_DRIFT": 0,
        }
        eq_jump_samples: list[dict[str, Any]] = []
        for sym, d_s, prev_d_s, cl, pc in raw_jumps:
            ac, _ = classify_symbol_asset_class(str(sym))
            ratio = round(float(cl) / float(pc), 3)
            gap_days: int | None = None
            if prev_d_s:
                try:
                    gap_days = (
                        date.fromisoformat(str(d_s)[:10]) - date.fromisoformat(str(prev_d_s)[:10])
                    ).days
                except ValueError:
                    gap_days = None
            if ac == "COMMODITY":
                jump_buckets["COMMODITY_UNIT_COLLISION"] += 1
            elif ac == "DERIVATIVE":
                jump_buckets["DERIVATIVE_SWING"] += 1
            elif ac == "CRYPTO":
                jump_buckets["CRYPTO_VOLATILITY"] += 1
            elif gap_days is not None and gap_days > 10:
                jump_buckets["EQUITY_GAP_DRIFT"] += 1
            else:
                jump_buckets["EQUITY_SPLIT_OR_ANOMALY"] += 1
                if len(eq_jump_samples) < 15:
                    eq_jump_samples.append(
                        {
                            "symbol": str(sym),
                            "date": str(d_s),
                            "prev_date": str(prev_d_s) if prev_d_s else None,
                            "gap_days": gap_days,
                            "prev_close": round(float(pc), 2),
                            "close": round(float(cl), 2),
                            "ratio": ratio,
                        }
                    )

        # Quarantine table count
        q_cnt = 0
        has_q = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='eod_data_quality_quarantine'"
        ).fetchone()
        if has_q:
            q_cnt = int(
                conn.execute("SELECT COUNT(*) FROM eod_data_quality_quarantine").fetchone()[0]
            )

        fresh_pct = round((n500_fresh / n500_total) * 100.0, 1) if n500_total else None
        status = "OK" if (env_bad == 0 and (fresh_pct is None or fresh_pct >= 95.0)) else "WARN"
        return {
            "status": status,
            "expected_date": exp_d,
            "total_rows": total_rows,
            "total_symbols": total_syms,
            "envelope_violations": env_bad,
            "has_provenance_columns": {
                "source",
                "exchange",
                "asset_class",
                "delivery_pct",
                "is_adjusted",
            }.issubset(cols),
            "nifty500_fresh": n500_fresh,
            "nifty500_total": n500_total,
            "nifty500_fresh_pct": fresh_pct,
            "jumps_since": since_date,
            "jump_buckets": jump_buckets,
            "equity_jump_samples": eq_jump_samples,
            "quarantined_rows": q_cnt,
        }
    finally:
        conn.close()


def reset_all() -> None:
    """Clear in-memory schema initialization latches (for hermetic pytest isolation)."""
    with _SCHEMA_LOCK:
        _SCHEMA_INIT_PATHS.clear()
    _reset_sync_runs()
