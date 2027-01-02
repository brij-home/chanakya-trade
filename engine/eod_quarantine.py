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


_POWER10_FACTORS: tuple[float, ...] = (10.0, 100.0, 0.1, 0.01)


def _match_power10_factor(neighbor_mid: float, bar_close: float, tol: float = 0.08) -> float | None:
    """Return exact power-of-10 scale factor f such that bar_close * f ~= neighbor_mid, else None."""
    if neighbor_mid <= 0.0 or bar_close <= 0.0:
        return None
    raw_ratio = neighbor_mid / bar_close
    for f in _POWER10_FACTORS:
        if abs(raw_ratio / f - 1.0) <= tol:
            return f
    return None


def repair_power_of_10_split_glitches(
    *,
    db_path: Path | None = None,
    max_run_days: int = 3,
    symbols: list[str] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Audit-logged repair for bounded 1..N-day power-of-10 split double-adjustment glitches.

    Safety contract:
      - Requires BOTH immediate bracketing sessions (before run & after run) to exist and agree
        within +/-15%.
      - Requires EVERY bar in the contiguous run to match the SAME exact power-of-10 factor
        (10x, 100x, 0.1x, or 0.01x within +/-8%) on close price AND show an inverse volume shift
        of >= 3x when both neighbor and glitch volumes are positive.
      - Archives the full original OHLCV snapshot into ``eod_data_quality_quarantine`` BEFORE
        rescaling OHLC by ``factor`` and volume by ``1/factor`` inside one SQLite transaction.
    """
    target_db = db_path or _eod_db_path()
    conn = open_sqlite_connection(target_db, timeout_sec=20.0)
    now_iso = datetime.now(IST).isoformat()
    matched: list[dict[str, Any]] = []
    try:
        ensure_eod_quality_schema(conn, db_key=str(target_db.resolve()))
        if symbols:
            sym_list = sorted({str(s).strip() for s in symbols if str(s).strip()})
        else:
            sym_list = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT symbol FROM ohlcv_daily ORDER BY symbol"
                ).fetchall()
            ]
        for sym in sym_list:
            rows = conn.execute(
                "SELECT date, open, high, low, close, volume FROM ohlcv_daily WHERE symbol=? ORDER BY date",
                (sym,),
            ).fetchall()
            n = len(rows)
            if n < 3:
                continue
            i = 1
            while i < n - 1:
                p_date, _po, _ph, _pl, p_close, p_vol = rows[i - 1]
                cur_close = rows[i][4]
                if not (p_close and cur_close and float(p_close) > 0 and float(cur_close) > 0):
                    i += 1
                    continue
                factor = _match_power10_factor(float(p_close), float(cur_close))
                if factor is None:
                    i += 1
                    continue
                # Extend contiguous run matching same exact power-of-10 factor
                run_end = i
                while run_end + 1 < n - 1 and (run_end - i + 1) < max_run_days:
                    nxt_close = rows[run_end + 1][4]
                    if (
                        nxt_close
                        and float(nxt_close) > 0
                        and _match_power10_factor(float(p_close), float(nxt_close)) == factor
                    ):
                        run_end += 1
                    else:
                        break
                # Verify right-side bracket agrees with left-side bracket within +/-15%
                n_date, _no, _nh, _nl, n_close, n_vol = rows[run_end + 1]
                if not (n_close and float(n_close) > 0):
                    i = run_end + 1
                    continue
                bracket_ratio = float(p_close) / float(n_close)
                if not (0.85 <= bracket_ratio <= 1.18):
                    i = run_end + 1
                    continue
                mid = 0.5 * (float(p_close) + float(n_close))
                # Verify every bar in run matches factor vs midpoint and exhibits inverse volume shift when volume present
                valid_run = True
                for k in range(i, run_end + 1):
                    _d, o_k, h_k, l_k, c_k, v_k = rows[k]
                    if not (o_k and h_k and l_k and c_k and min(o_k, h_k, l_k, c_k) > 0):
                        valid_run = False
                        break
                    if _match_power10_factor(mid, float(c_k)) != factor:
                        valid_run = False
                        break
                    if p_vol and n_vol and v_k and min(p_vol, n_vol, v_k) > 0:
                        nbr_vol = 0.5 * (float(p_vol) + float(n_vol))
                        # Expect volume to be scaled inversely by ~factor (allow >=3x threshold)
                        expected_vol_ratio = factor  # e.g., price 10x too low -> vol 10x too high
                        actual_vol_ratio = float(v_k) / nbr_vol
                        if expected_vol_ratio > 1.0 and actual_vol_ratio < 3.0:
                            valid_run = False
                            break
                        if expected_vol_ratio < 1.0 and actual_vol_ratio > (1.0 / 3.0):
                            valid_run = False
                            break
                if not valid_run:
                    i = run_end + 1
                    continue
                for k in range(i, run_end + 1):
                    d_k, o_k, h_k, l_k, c_k, v_k = rows[k]
                    new_o = round(float(o_k) * factor, 6)
                    new_h = round(float(h_k) * factor, 6)
                    new_l = round(float(l_k) * factor, 6)
                    new_c = round(float(c_k) * factor, 6)
                    new_v = int(round(float(v_k) / factor)) if v_k is not None else None
                    rec = {
                        "symbol": sym,
                        "trade_date": str(d_k),
                        "factor": factor,
                        "old_close": float(c_k),
                        "new_close": new_c,
                        "old_volume": int(v_k) if v_k is not None else None,
                        "new_volume": new_v,
                        "prev_date": str(p_date),
                        "prev_close": float(p_close),
                        "next_date": str(n_date),
                        "next_close": float(n_close),
                    }
                    matched.append(rec)
                    if dry_run:
                        continue
                    conn.execute(
                        """
                        INSERT INTO eod_data_quality_quarantine (
                            symbol, trade_date, reason, severity, action_taken,
                            old_close, new_close, details_json, detected_at
                        ) VALUES (?, ?, 'SPLIT_DOUBLE_ADJUST_GLITCH', 'P1', 'RESCALED_OHLCV_POWER10', ?, ?, ?, ?)
                        ON CONFLICT(symbol, trade_date, reason) DO UPDATE SET
                            severity = excluded.severity,
                            action_taken = excluded.action_taken,
                            old_close = excluded.old_close,
                            new_close = excluded.new_close,
                            details_json = excluded.details_json,
                            detected_at = excluded.detected_at
                        """,
                        (
                            sym,
                            str(d_k),
                            float(c_k),
                            new_c,
                            json.dumps(
                                {
                                    "factor": factor,
                                    "orig_ohlcv": [
                                        float(o_k),
                                        float(h_k),
                                        float(l_k),
                                        float(c_k),
                                        v_k,
                                    ],
                                    "repaired_ohlcv": [new_o, new_h, new_l, new_c, new_v],
                                    "prev_date": str(p_date),
                                    "prev_close": float(p_close),
                                    "next_date": str(n_date),
                                    "next_close": float(n_close),
                                }
                            ),
                            now_iso,
                        ),
                    )
                    conn.execute(
                        "UPDATE ohlcv_daily SET open=?, high=?, low=?, close=?, volume=? WHERE symbol=? AND date=?",
                        (new_o, new_h, new_l, new_c, new_v, sym, str(d_k)),
                    )
                i = run_end + 1
        if not dry_run:
            conn.commit()
        return {
            "status": "DRY_RUN" if dry_run else "OK",
            "matched_count": len(matched),
            "repaired_count": 0 if dry_run else len(matched),
            "bars": matched,
        }
    finally:
        conn.close()
