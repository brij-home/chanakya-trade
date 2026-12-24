"""Single read-only DataHealthContract manifest auditing all silent drift modes.

Checks in < 0.5s with zero mutations:
  1. `eod_bars.db` freshness for canonical `NIFTY`, `BANKNIFTY`, `SENSEX`, `INDIAVIX`.
  2. `warehouse/lake/udiff_cm` & `udiff_fo` latest partition date.
  3. `TickWarehouse` (`data/warehouse`): closed uncompacted parts, `oc_parts`, `.tmp`, closed locks.
  4. `HistoricalWarehouse`: illegal interval dirs (`m`, `bse`, `nse`, `nfo`, `bfo`, `mcx`, `5`).
  5. Fyers post-06:30 IST token freshness (read-only metadata check; zero logins).
  6. `shadow_candidates.json` unit-mismatch count on active rolling buffer.
  7. `oms.db` stale `SIMULATE` `OPEN` (>30d) / `PREVIEW` (>5d) + null `event_hash` count.
  8. `meta_label_model.json` skill qualification status & BSS.
  9. Live `BSE_FO` master Jan 2027+ `SENSEX` lot size (`== 25`).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
from typing import Any

from config.constants import EXCHANGE_TOKENS, IST
from config.env_flags import use_consolidated_dbs
from config.paths import app_data_path
from engine.db_pool import open_sqlite_connection

logger = logging.getLogger("engine.data_health_contract")

_CANONICAL_EOD_ROOTS = ("NIFTY", "BANKNIFTY", "SENSEX", "INDIAVIX")
_ILLEGAL_WAREHOUSE_DIRS = frozenset(EXCHANGE_TOKENS | {"m", "5", "1"})


def _check_eod_freshness(expected_date: str) -> dict[str, Any]:
    db = app_data_path("eod_bars.db")
    if not db.exists():
        return {"status": "UNAVAILABLE", "reason": "eod_bars.db missing"}
    con = open_sqlite_connection(db, timeout_sec=5.0, read_only=True, row_factory=None)
    try:
        rows = {}
        stale = []
        for sym in _CANONICAL_EOD_ROOTS:
            r = con.execute("SELECT MAX(date) FROM ohlcv_daily WHERE symbol=?", (sym,)).fetchone()
            mx = str(r[0]) if r and r[0] else ""
            rows[sym] = mx or None
            if not mx or mx < expected_date:
                stale.append(sym)
        return {
            "status": "OK" if not stale else "WARN",
            "expected_date": expected_date,
            "latest_by_symbol": rows,
            "stale_symbols": stale,
        }
    finally:
        con.close()


def _check_udiff_lake(expected_date: str) -> dict[str, Any]:
    lake_root = app_data_path("warehouse") / "lake"
    out: dict[str, Any] = {}
    stale = []
    for ds in ("udiff_cm", "udiff_fo"):
        ds_dir = lake_root / ds
        if not ds_dir.exists():
            out[ds] = None
            stale.append(ds)
            continue
        dates = []
        for p in ds_dir.rglob("date=*"):
            if p.is_dir():
                d_val = p.name.split("=", 1)[1][:10]
                if len(d_val) == 10:
                    dates.append(d_val)
                elif len(d_val) == 8 and d_val.isdigit():
                    dates.append(f"{d_val[:4]}-{d_val[4:6]}-{d_val[6:8]}")
        mx = max(dates) if dates else ""
        if not mx:
            pqs = list(ds_dir.rglob("*.parquet"))
            mx = (
                datetime.fromtimestamp(max(f.stat().st_mtime for f in pqs), tz=IST).strftime(
                    "%Y-%m-%d"
                )
                if pqs
                else ""
            )
        out[ds] = mx or None
        if not mx or mx < expected_date:
            stale.append(ds)
    return {
        "status": "OK" if not stale else "WARN",
        "expected_date": expected_date,
        "latest": out,
        "stale_datasets": stale,
    }


def _check_tick_warehouse(today_yyyymmdd: str) -> dict[str, Any]:
    tw_dir = Path(__file__).resolve().parent.parent / "data" / "warehouse"
    if not tw_dir.exists():
        return {"status": "UNAVAILABLE", "reason": "data/warehouse missing"}
    closed_uncomp = 0
    closed_oc_parts = 0
    closed_locks = 0
    for d in sorted(tw_dir.glob("date=*")):
        d_str = d.name.replace("date=", "").strip()
        if len(d_str) == 8 and d_str.isdigit() and d_str < today_yyyymmdd:
            parts = d / "parts"
            oc = d / "option_chains"
            if parts.exists():
                closed_uncomp += sum(1 for _ in parts.rglob("part-*.parquet"))
            if oc.exists():
                closed_oc_parts += sum(1 for _ in oc.rglob("part-*.parquet"))
            closed_locks += sum(1 for _ in d.rglob("compact.lock"))
    tmp_files = sum(1 for _ in tw_dir.rglob("*.tmp"))
    ok = closed_uncomp == 0 and closed_oc_parts == 0 and tmp_files == 0 and closed_locks == 0
    return {
        "status": "OK" if ok else "WARN",
        "closed_uncomp_parts": closed_uncomp,
        "closed_oc_parts": closed_oc_parts,
        "closed_compact_locks": closed_locks,
        "tmp_files": tmp_files,
    }


def _check_historical_warehouse_dirs() -> dict[str, Any]:
    hw_dir = app_data_path("warehouse")
    if not hw_dir.exists():
        return {"status": "UNAVAILABLE", "reason": "warehouse missing"}
    bad = sorted(
        d.name for d in hw_dir.iterdir() if d.is_dir() and d.name.lower() in _ILLEGAL_WAREHOUSE_DIRS
    )
    return {"status": "OK" if not bad else "WARN", "illegal_dirs": bad}


def _check_fyers_token_post_0630(now_ist: datetime) -> dict[str, Any]:
    tok_path = app_data_path("fyers.json")
    if not tok_path.exists():
        return {"status": "WARN", "authenticated": False, "reason": "fyers.json missing"}
    try:
        data = json.loads(tok_path.read_text(encoding="utf-8"))
        ts = float(data.get("timestamp") or data.get("ts") or 0.0)
        if ts <= 0:
            return {"status": "WARN", "authenticated": False, "reason": "token timestamp missing"}
        dt_tok = datetime.fromtimestamp(ts, tz=IST)
        today_reset = now_ist.replace(hour=6, minute=30, second=0, microsecond=0)
        latest_reset = today_reset if now_ist >= today_reset else today_reset - timedelta(days=1)
        fresh = dt_tok >= latest_reset
        return {
            "status": "OK" if fresh else "WARN",
            "authenticated": fresh,
            "token_at_ist": dt_tok.isoformat(),
            "reset_boundary_ist": latest_reset.isoformat(),
        }
    except Exception as exc:
        return {"status": "WARN", "authenticated": False, "reason": str(exc)[:120]}


def _check_shadow_buffer() -> dict[str, Any]:
    p = app_data_path("shadow_candidates.json")
    if not p.exists():
        return {"status": "OK", "total_rows": 0, "unit_mismatch_rows": 0}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else raw.get("candidates", [])
        mism = sum(
            1
            for x in items
            if isinstance(x, dict)
            and str(x.get("eval_status") or x.get("outcome") or "").upper()
            == "UNIT_MISMATCH_SKIPPED"
        )
        return {
            "status": "OK" if mism == 0 else "WARN",
            "total_rows": len(items),
            "unit_mismatch_rows": mism,
        }
    except Exception as exc:
        return {"status": "WARN", "reason": str(exc)[:120]}


def _check_oms_health(now_ist: datetime) -> dict[str, Any]:
    oms = app_data_path("oms.db" if use_consolidated_dbs() else "orders.db")
    if not oms.exists():
        return {"status": "UNAVAILABLE", "reason": f"{oms.name} missing"}
    con = open_sqlite_connection(oms, timeout_sec=5.0, read_only=True, row_factory=None)
    try:
        cut_open = (now_ist - timedelta(days=30)).astimezone().isoformat()
        cut_prev = (now_ist - timedelta(days=5)).astimezone().isoformat()
        stale = con.execute(
            "SELECT COUNT(*) FROM orders_ledger WHERE mode='SIMULATE' AND "
            "((status='OPEN' AND created_at < ?) OR (status='PREVIEW' AND created_at < ?))",
            (cut_open, cut_prev),
        ).fetchone()[0]
        null_h = con.execute(
            "SELECT COUNT(*) FROM order_events WHERE event_hash IS NULL OR event_hash = ''"
        ).fetchone()[0]
        ok = stale == 0 and null_h == 0
        return {
            "status": "OK" if ok else "WARN",
            "db": oms.name,
            "stale_simulate_orders": int(stale),
            "null_event_hashes": int(null_h),
        }
    except Exception as exc:
        return {"status": "WARN", "reason": str(exc)[:120]}
    finally:
        con.close()


def _check_meta_label_model() -> dict[str, Any]:
    p = app_data_path("meta_label_model.json")
    if not p.exists():
        return {"status": "UNAVAILABLE", "reason": "meta_label_model.json missing"}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        st = str(d.get("status") or "UNKNOWN")
        bss = d.get("brier_skill_score")
        has_gate = d.get("base_rate_oos_brier") is not None and bss is not None
        return {
            "status": "OK" if has_gate else "WARN",
            "model_status": st,
            "oos_brier_score": d.get("oos_brier_score"),
            "base_rate_oos_brier": d.get("base_rate_oos_brier"),
            "brier_skill_score": bss,
            "trained_at": d.get("trained_at"),
        }
    except Exception as exc:
        return {"status": "WARN", "reason": str(exc)[:120]}


def _check_jan2027_sensex_lot() -> dict[str, Any]:
    try:
        from datetime import date
        from market.instruments import get_fno_lot_size

        dec_lot = get_fno_lot_size("SENSEX", expiry_date=date(2026, 12, 31))
        jan_lot = get_fno_lot_size("SENSEX", expiry_date=date(2027, 1, 7))
        ok = dec_lot == 20 and jan_lot == 25
        return {
            "status": "OK" if ok else "FAIL",
            "sensex_2026_12_lot": dec_lot,
            "sensex_2027_01_lot": jan_lot,
        }
    except Exception as exc:
        return {"status": "WARN", "reason": str(exc)[:120]}


def evaluate_data_health_contract(*, now_dt: datetime | None = None) -> dict[str, Any]:
    """Run all 9 read-only data & operational integrity checks and return one manifest."""
    from market.calendar import get_latest_trading_day

    now_ist = now_dt or datetime.now(IST)
    now_ist = now_ist.replace(tzinfo=IST) if now_ist.tzinfo is None else now_ist.astimezone(IST)
    expected_eod = get_latest_trading_day(exchange="NSE").isoformat()
    today_yyyymmdd = now_ist.strftime("%Y%m%d")

    checks = {
        "eod_bars": _check_eod_freshness(expected_eod),
        "udiff_lake": _check_udiff_lake(expected_eod),
        "tick_warehouse": _check_tick_warehouse(today_yyyymmdd),
        "historical_warehouse_dirs": _check_historical_warehouse_dirs(),
        "fyers_auth_post_0630": _check_fyers_token_post_0630(now_ist),
        "shadow_candidates": _check_shadow_buffer(),
        "oms_ledger": _check_oms_health(now_ist),
        "meta_label_model": _check_meta_label_model(),
        "jan2027_sensex_lot": _check_jan2027_sensex_lot(),
    }
    statuses = [str(v.get("status", "WARN")) for v in checks.values()]
    overall = (
        "FAIL" if "FAIL" in statuses else ("OK" if all(s == "OK" for s in statuses) else "WARN")
    )
    return {
        "status": overall,
        "as_of_ist": now_ist.isoformat(),
        "env_consolidated_dbs": use_consolidated_dbs(),
        "discovery_profile": os.environ.get("SESSION_FOCUS_MODE", ""),
        "checks_ok": sum(1 for s in statuses if s == "OK"),
        "checks_total": len(checks),
        "checks": checks,
    }
