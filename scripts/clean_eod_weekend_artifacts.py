"""Lossless dry-run-by-default cleaner for corrupt non-crypto weekend rows in eod_bars.db.

Preserves:
  - All 24/7 crypto symbols (via canonical `market.instruments.CRYPTO_SYMBOLS` + USDT/CRYPTO: checks).
  - All genuine exchange special weekend sessions (>= 100 distinct non-crypto symbols on that date,
    e.g. Budget Day 2025-02-01 / 2026-02-01 and Diwali Muhurat sessions).

Exports every removed row verbatim to `DATA_ROOT/backups/eod_weekend_artifacts_<ts>.json`
before deleting inside an explicit SQLite transaction (`BEGIN IMMEDIATE`).

Usage:
    .venv\\Scripts\\python.exe -m scripts.clean_eod_weekend_artifacts
    .venv\\Scripts\\python.exe -m scripts.clean_eod_weekend_artifacts --apply
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import date, datetime
from typing import Optional

from config.constants import IST
from config.paths import app_data_path
from engine.db_pool import open_sqlite_connection
from engine.storage.atomic_json import atomic_write_json
from market.instruments import CRYPTO_SYMBOLS


def _is_crypto_symbol(symbol: str) -> bool:
    s = str(symbol or "").upper().strip()
    if not s:
        return False
    if s.startswith("CRYPTO:") or s.endswith(("USDT", "USDC", "-USD")):
        return True
    base = s.split(":", 1)[-1]
    return base in CRYPTO_SYMBOLS or s in CRYPTO_SYMBOLS


def _is_weekend_iso(date_str: str) -> bool:
    s = str(date_str or "")[:10]
    if len(s) != 10:
        return False
    try:
        return date.fromisoformat(s).weekday() >= 5
    except ValueError:
        return False


def clean_eod_weekend_artifacts(
    *,
    apply: bool = False,
    min_special_session_symbols: int = 100,
) -> dict:
    eod_path = app_data_path("eod_bars.db")
    if not eod_path.exists():
        return {"status": "MISSING_EOD_DB", "path": str(eod_path)}

    conn = open_sqlite_connection(eod_path, timeout_sec=15.0)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(ohlcv_daily)").fetchall()]
        if "date" not in cols or "symbol" not in cols:
            return {"status": "UNEXPECTED_SCHEMA", "columns": cols}

        # Find all weekend dates present in ohlcv_daily
        all_dates = [r[0] for r in conn.execute("SELECT DISTINCT date FROM ohlcv_daily").fetchall()]
        wknd_dates = sorted(d for d in all_dates if _is_weekend_iso(str(d)))
        if not wknd_dates:
            return {"status": "CLEAN", "candidate_rows": 0}

        ph = ",".join("?" for _ in wknd_dates)
        sym_rows = conn.execute(
            f"SELECT date, symbol FROM ohlcv_daily WHERE date IN ({ph})",
            wknd_dates,
        ).fetchall()

        non_crypto_syms_by_date: dict[str, set[str]] = {}
        for d, sym in sym_rows:
            if not _is_crypto_symbol(str(sym)):
                non_crypto_syms_by_date.setdefault(str(d), set()).add(str(sym))

        special_dates = sorted(
            d
            for d, syms in non_crypto_syms_by_date.items()
            if len(syms) >= min_special_session_symbols
        )
        corrupt_dates = sorted(
            d
            for d, syms in non_crypto_syms_by_date.items()
            if 0 < len(syms) < min_special_session_symbols
        )
        if not corrupt_dates:
            return {
                "status": "CLEAN",
                "preserved_special_sessions": special_dates,
                "candidate_rows": 0,
            }

        ph_c = ",".join("?" for _ in corrupt_dates)
        all_c_rows = conn.execute(
            f"SELECT rowid, * FROM ohlcv_daily WHERE date IN ({ph_c}) ORDER BY date, symbol",
            corrupt_dates,
        ).fetchall()
        full_cols = ["rowid", *cols]
        sym_idx = full_cols.index("symbol")

        candidates: list[dict] = []
        target_rowids: list[int] = []
        by_sym = Counter()
        for row in all_c_rows:
            sym = str(row[sym_idx])
            if _is_crypto_symbol(sym):
                continue
            target_rowids.append(int(row[0]))
            by_sym[sym] += 1
            candidates.append(dict(zip(full_cols, row)))

        report = {
            "status": "DRY_RUN" if not apply else "APPLIED",
            "eod_path": str(eod_path),
            "preserved_special_sessions": special_dates,
            "corrupt_weekend_dates_count": len(corrupt_dates),
            "candidate_rows": len(candidates),
            "top_symbols": dict(by_sym.most_common(25)),
            "backup_path": None,
            "deleted_rows": 0,
        }
        if not apply or not target_rowids:
            return report

        ts = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
        backup_path = app_data_path("backups", f"eod_weekend_artifacts_{ts}.json")
        atomic_write_json(
            backup_path,
            {
                "exported_at": datetime.now(IST).isoformat(),
                "source_db": str(eod_path),
                "preserved_special_sessions": special_dates,
                "columns": cols,
                "rows": candidates,
            },
            indent=1,
        )
        report["backup_path"] = str(backup_path)

        conn.execute("BEGIN IMMEDIATE")
        deleted = 0
        for i in range(0, len(target_rowids), 500):
            chunk = target_rowids[i : i + 500]
            ph_del = ",".join("?" for _ in chunk)
            cur = conn.execute(f"DELETE FROM ohlcv_daily WHERE rowid IN ({ph_del})", chunk)
            deleted += int(cur.rowcount or 0)
        conn.commit()
        report["deleted_rows"] = deleted
        return report
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean corrupt non-crypto weekend rows from eod_bars.db"
    )
    parser.add_argument("--apply", action="store_true", default=False)
    args = parser.parse_args(argv)
    print(json.dumps(clean_eod_weekend_artifacts(apply=bool(args.apply)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
