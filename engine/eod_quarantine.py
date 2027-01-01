"""engine/eod_quarantine.py — Safe non-destructive quarantine for zero-volume EOD spike bars.

Separated from ``engine/eod_quality.py`` so both modules remain concise (<800 lines).
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from config.constants import IST
from engine.db_pool import open_sqlite_connection
from engine.eod_quality import _eod_db_path, ensure_eod_quality_schema


def quarantine_zero_volume_spike_bars(
    *,
    since_date: str = "2026-01-01",
    db_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Archive & remove proven zero-volume isolated >1.5x spike bars (e.g. yfinance holiday splits).

    Safety contract:
      - Strictly requires ``volume = 0`` (never touches any real traded bar).
      - Strictly requires BOTH neighboring trading sessions to exist and agree within +/-18%.
      - Strictly requires the bracketed bar to deviate by >1.5x or <0.65x from neighbor midpoint.
      - Archives full details into ``eod_data_quality_quarantine`` before deleting from ``ohlcv_daily``.
    """
    target_db = db_path or _eod_db_path()
    conn = open_sqlite_connection(target_db, timeout_sec=15.0)
    now_iso = datetime.now(IST).isoformat()
    matched: list[dict[str, Any]] = []
    try:
        ensure_eod_quality_schema(conn, db_key=str(target_db.resolve()))
        rows = conn.execute(
            """
            SELECT symbol, date, close, prev_date, prev_close, next_date, next_close, volume, source
            FROM (
                SELECT symbol, date, close, volume, source,
                       LAG(date) OVER (PARTITION BY symbol ORDER BY date) AS prev_date,
                       LAG(close) OVER (PARTITION BY symbol ORDER BY date) AS prev_close,
                       LEAD(date) OVER (PARTITION BY symbol ORDER BY date) AS next_date,
                       LEAD(close) OVER (PARTITION BY symbol ORDER BY date) AS next_close
                FROM ohlcv_daily
                WHERE date >= ?
            )
            WHERE volume = 0 AND prev_close > 0 AND next_close > 0 AND close > 0
              AND (prev_close / next_close) BETWEEN 0.85 AND 1.18
              AND (close / ((prev_close + next_close) / 2.0) > 1.5
                   OR close / ((prev_close + next_close) / 2.0) < 0.65)
            ORDER BY date, symbol
            """,
            (since_date,),
        ).fetchall()
        for sym, d_s, cl, p_d, p_c, n_d, n_c, vol, src in rows:
            mid = (float(p_c) + float(n_c)) / 2.0
            ratio = round(float(cl) / mid, 4) if mid > 0 else 0.0
            rec = {
                "symbol": str(sym),
                "trade_date": str(d_s),
                "bad_close": float(cl),
                "neighbor_midpoint": round(mid, 2),
                "ratio": ratio,
                "volume": int(vol or 0),
                "source": str(src or "UNKNOWN"),
            }
            matched.append(rec)
            if dry_run:
                continue
            conn.execute(
                """
                INSERT INTO eod_data_quality_quarantine (
                    symbol, trade_date, reason, severity, action_taken,
                    old_close, new_close, details_json, detected_at
                ) VALUES (?, ?, 'ZERO_VOL_ISOLATED_SPIKE', 'P1', 'REMOVED_ZERO_VOL_SPIKE', ?, NULL, ?, ?)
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
                            "bad_source": str(src or "UNKNOWN"),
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
                    "UPDATE symbol_meta SET last_date=?, bar_count=?, last_close=?, updated_at=? WHERE symbol=?",
                    (mr[0], int(mr[1]), float(lc[0]) if lc else None, now_iso, sym),
                )
        if not dry_run:
            conn.commit()
        return {
            "status": "DRY_RUN" if dry_run else "OK",
            "matched_count": len(matched),
            "removed_count": 0 if dry_run else len(matched),
            "bars": matched,
        }
    finally:
        conn.close()
