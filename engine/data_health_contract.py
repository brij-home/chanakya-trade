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
from storage.consolidated_topology import resolve_consolidated_mode_readonly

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


def _latest_parquet_trade_date(ds_dir: Path) -> str:
    """Read true max `ts` (or `trade_date`/`date`) from the newest Parquet files instead of mtime."""
    pqs = sorted(ds_dir.rglob("*.parquet"), key=lambda f: f.stat().st_mtime, reverse=True)[:8]
    if not pqs:
        return ""
    try:
        import pyarrow.compute as pc
        import pyarrow.parquet as pq

        best = ""
        for f in pqs:
            schema_names = set(pq.read_schema(f).names)
            col = next(
                (c for c in ("ts", "trade_date", "session_date", "date") if c in schema_names), None
            )
            if not col:
                continue
            tbl = pq.read_table(f, columns=[col])
            if tbl.num_rows == 0:
                continue
            mx_val = pc.max(tbl[col]).as_py()
            if mx_val is None:
                continue
            mx_s = mx_val.strftime("%Y-%m-%d") if hasattr(mx_val, "strftime") else str(mx_val)[:10]
            if mx_s > best:
                best = mx_s
        if best:
            return best
    except Exception as exc:
        logger.debug(
            "[data_health_contract] Parquet max date read fallback for %s: %s", ds_dir, exc
        )
    return datetime.fromtimestamp(max(f.stat().st_mtime for f in pqs), tz=IST).strftime("%Y-%m-%d")


def _check_udiff_lake(expected_date: str) -> dict[str, Any]:
    lake_root = app_data_path("warehouse") / "lake"
    out: dict[str, Any] = {}
    by_exchange: dict[str, str | None] = {}
    stale: list[str] = []
    specs = (
        ("udiff_cm", ("NSE", "BSE")),
        ("udiff_fo", ("NFO", "BFO")),
    )
    for ds, exchanges in specs:
        ds_dir = lake_root / ds
        if not ds_dir.exists():
            out[ds] = None
            stale.append(ds)
            for ex in exchanges:
                by_exchange[f"{ds}:{ex}"] = None
            continue
        ex_dates: list[str] = []
        any_ex_dir = False
        for ex in exchanges:
            ex_dir = ds_dir / f"exchange={ex}"
            if ex_dir.exists():
                any_ex_dir = True
                d_ex = _latest_parquet_trade_date(ex_dir)
                by_exchange[f"{ds}:{ex}"] = d_ex or None
                if d_ex:
                    ex_dates.append(d_ex)
                if not d_ex or d_ex < expected_date:
                    stale.append(f"{ds}:{ex}")
        if any_ex_dir:
            # Dataset min across present exchanges prevents BFO masking a lagging NFO file.
            mx = min(ex_dates) if ex_dates else ""
        else:
            dates = []
            for p in ds_dir.rglob("date=*"):
                if p.is_dir():
                    d_val = p.name.split("=", 1)[1][:10]
                    if len(d_val) == 10:
                        dates.append(d_val)
                    elif len(d_val) == 8 and d_val.isdigit():
                        dates.append(f"{d_val[:4]}-{d_val[4:6]}-{d_val[6:8]}")
            mx = max(dates) if dates else _latest_parquet_trade_date(ds_dir)
            if not mx or mx < expected_date:
                stale.append(ds)
        out[ds] = mx or None
    return {
        "status": "OK" if not stale else "WARN",
        "expected_date": expected_date,
        "latest": out,
        "by_exchange": by_exchange,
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
    import time as _time

    now_ts = _time.time()
    active_tmp_files = 0
    stale_tmp_files = 0
    for tmp_path in tw_dir.rglob("*.tmp"):
        try:
            age_s = now_ts - tmp_path.stat().st_mtime
        except OSError:
            continue
        if age_s >= 60.0:
            stale_tmp_files += 1
        else:
            active_tmp_files += 1
    ok = closed_uncomp == 0 and closed_oc_parts == 0 and stale_tmp_files == 0 and closed_locks == 0
    return {
        "status": "OK" if ok else "WARN",
        "closed_uncomp_parts": closed_uncomp,
        "closed_oc_parts": closed_oc_parts,
        "closed_compact_locks": closed_locks,
        "tmp_files": stale_tmp_files,
        "stale_tmp_files": stale_tmp_files,
        "active_tmp_files": active_tmp_files,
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


def _resolve_consolidated_mode_readonly() -> tuple[bool, str]:
    """Re-export SSOT detector from storage.consolidated_topology."""
    return resolve_consolidated_mode_readonly()


def _check_oms_health(now_ist: datetime, *, consolidated: bool | None = None) -> dict[str, Any]:
    use_cons = use_consolidated_dbs() if consolidated is None else consolidated
    oms = app_data_path("oms.db" if use_cons else "orders.db")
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


def _collect_extended_diagnostics(now_ist: datetime) -> dict[str, Any]:
    """Read-only metadata freshness & upcoming regulatory/model deadline snapshot."""
    diag: dict[str, Any] = {}

    # 1. Extended index EOD dates (FINNIFTY/MIDCPNIFTY/BANKEX)
    eod_db = app_data_path("eod_bars.db")
    if eod_db.exists():
        con = open_sqlite_connection(eod_db, timeout_sec=5.0, read_only=True, row_factory=None)
        try:
            diag["extended_index_eod"] = {
                s: (
                    con.execute("SELECT MAX(date) FROM ohlcv_daily WHERE symbol=?", (s,)).fetchone()
                    or [None]
                )[0]
                for s in ("FINNIFTY", "MIDCPNIFTY", "BANKEX")
            }
        except Exception as exc:
            diag["extended_index_eod"] = {"error": str(exc)[:100]}
        finally:
            con.close()

    # 2. IV surface provenance & date bounds
    iv_db = app_data_path("iv_history.db")
    if iv_db.exists():
        con = open_sqlite_connection(iv_db, timeout_sec=5.0, read_only=True, row_factory=None)
        try:
            rows = con.execute(
                "SELECT source_provenance, MIN(session_date), MAX(session_date), COUNT(*) "
                "FROM iv_daily_surface GROUP BY source_provenance"
            ).fetchall()
            diag["iv_surface_by_provenance"] = [
                {"source": r[0], "min_date": r[1], "max_date": r[2], "rows": int(r[3])}
                for r in rows
            ]
        except Exception as exc:
            diag["iv_surface_by_provenance"] = {"error": str(exc)[:100]}
        finally:
            con.close()

    # 3. Symbol master ages
    sm_dir = app_data_path("sym_master")
    if sm_dir.exists():
        diag["sym_master_dates"] = {
            f.name: datetime.fromtimestamp(f.stat().st_mtime, tz=IST).strftime("%Y-%m-%d %H:%M")
            for f in sorted(sm_dir.glob("*.json"))
        }

    # 4. Exchange metadata caches (F&O ban, Participant OI, Earnings)
    cache_dir = app_data_path("cache")
    caches: dict[str, Any] = {}
    for fn in ("fno_ban_latest.json", "participant_oi_latest.json"):
        fp = cache_dir / fn
        if fp.exists():
            try:
                payload = json.loads(fp.read_text(encoding="utf-8"))
                caches[fn] = payload.get("as_of_date")
            except Exception as exc:
                caches[fn] = f"error:{str(exc)[:60]}"
        else:
            caches[fn] = None
    earn_files = sorted(cache_dir.glob("events_earnings_*.json"))
    caches["latest_events_earnings"] = earn_files[-1].name if earn_files else None
    diag["exchange_caches"] = caches

    # 5. Scheduled NSE F&O universe changes & regulatory/model cliffs
    today_d = now_ist.date()
    try:
        from market.rule_schedule import get_scheduled_fno_universe_events

        diag["scheduled_fno_changes"] = get_scheduled_fno_universe_events(today_d)
    except Exception as exc:
        diag["scheduled_fno_changes"] = {"error": str(exc)[:100]}

    try:
        from datetime import date as _date
        from agent.llm_policy import get_model_deadline_warnings

        cliffs = list(get_model_deadline_warnings(today_d))
        for code, eff_s, summary in (
            (
                "BSE_FEE_REVISION",
                "2027-01-01",
                "BSE Notices 20261217-21/22: cash ₹375->₹300/Cr, SENSEX/BANKEX options ₹3,250->₹3,550/Cr.",
            ),
            (
                "JAN_2027_LOT_REVISION",
                "2027-01-01",
                "SENSEX 20->25 (BSE 20260930-58) & 35 NSE stock F&O lot revisions (NSE/FAOP/76657).",
            ),
            (
                "RBI_MPC_FEB_2027",
                "2027-02-05",
                "RBI 6th FY26-27 MPC meeting (Feb 3-5, 2027; policy resolution 2027-02-05, rbi.org.in).",
            ),
            (
                "CAS_PHASE_2_TRANSITION",
                "2027-02-08",
                "SEBI Phase 2 CAS Limit/Iceberg CTS-to-CAS carry-over rules activate.",
            ),
        ):
            days_left = (_date.fromisoformat(eff_s) - today_d).days
            if days_left >= -14:
                cliffs.append(
                    {
                        "code": code,
                        "effective_date": eff_s,
                        "days_remaining": days_left,
                        "status": "ACTIVE"
                        if days_left < 0
                        else ("URGENT" if days_left <= 14 else "UPCOMING"),
                        "summary": summary,
                    }
                )
        diag["upcoming_deadlines"] = cliffs
    except Exception as exc:
        diag["upcoming_deadlines"] = {"error": str(exc)[:100]}

    # 6. Non-secret .env drift & cached FYERS Prime entitlement verification
    tracked_env_keys = (
        "AI_PROVIDER",
        "SESSION_FOCUS_MODE",
        "FYERS_PLAN",
        "TRADING_MODE",
        "CHANAKYA_USE_CONSOLIDATED_DBS",
    )
    env_maps: dict[str, dict[str, str]] = {}
    for label, env_p in (
        ("repo", Path(__file__).resolve().parent.parent / ".env"),
        ("user", app_data_path(".env")),
    ):
        if not env_p.exists():
            continue
        parsed: dict[str, str] = {}
        try:
            for raw_ln in env_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = raw_ln.strip().lstrip("\ufeff")
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                ku = k.strip().upper()
                if ku in tracked_env_keys:
                    parsed[ku] = v.strip()
        except OSError as exc:
            logger.debug("[data_health_contract] .env drift check skipped for %s: %s", env_p, exc)
        env_maps[label] = parsed

    env_drift: dict[str, dict[str, str]] = {}
    if "repo" in env_maps and "user" in env_maps:
        for k in tracked_env_keys:
            rv = env_maps["repo"].get(k)
            uv = env_maps["user"].get(k)
            if rv and uv and rv != uv:
                env_drift[k] = {"repo": rv, "user": uv}
    diag["env_drift"] = env_drift

    configured_plan = (
        (
            os.environ.get("FYERS_PLAN")
            or env_maps.get("repo", {}).get("FYERS_PLAN")
            or env_maps.get("user", {}).get("FYERS_PLAN")
            or ""
        )
        .upper()
        .strip()
    )
    pm_path = app_data_path("fyers_profile_meta.json")
    profile_prime_status: dict[str, Any] = {
        "configured_plan": configured_plan or None,
        "verified_is_prime": None,
        "status": "UNVERIFIED",
    }
    if pm_path.exists():
        try:
            pm = json.loads(pm_path.read_text(encoding="utf-8"))
            vp = pm.get("is_prime")
            if isinstance(vp, bool):
                profile_prime_status["verified_is_prime"] = vp
                profile_prime_status["checked_at_ist"] = pm.get("checked_at_ist")
                if configured_plan == "PRIME" and not vp:
                    profile_prime_status["status"] = "MISMATCH"
                elif configured_plan == "STANDARD" and vp:
                    profile_prime_status["status"] = "MISMATCH"
                else:
                    profile_prime_status["status"] = "MATCH"
        except Exception as exc:
            profile_prime_status["error"] = str(exc)[:100]
    diag["fyers_prime_verification"] = profile_prime_status

    # 7. Fast durable sync-run history & EOD quarantine count (O(1) — zero 4M-row scan)
    try:
        from engine.eod_quality import get_last_successful_sync_dates

        diag["last_sync_runs"] = get_last_successful_sync_dates()
    except Exception as exc:
        diag["last_sync_runs"] = {"error": str(exc)[:100]}

    if eod_db.exists():
        con = open_sqlite_connection(eod_db, timeout_sec=5.0, read_only=True, row_factory=None)
        try:
            has_q = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='eod_data_quality_quarantine'"
            ).fetchone()
            q_cnt = (
                int(con.execute("SELECT COUNT(*) FROM eod_data_quality_quarantine").fetchone()[0])
                if has_q
                else 0
            )
            eq_fresh = int(
                con.execute(
                    "SELECT COUNT(*) FROM symbol_meta WHERE last_date >= ?",
                    (now_ist.strftime("%Y-%m-%d"),),
                ).fetchone()[0]
            )
            eq_total = int(con.execute("SELECT COUNT(*) FROM symbol_meta").fetchone()[0])
            diag["eod_quality_fast"] = {
                "symbols_tracked": eq_total,
                "symbols_at_today": eq_fresh,
                "quarantined_rows": q_cnt,
            }
        except Exception as exc:
            diag["eod_quality_fast"] = {"error": str(exc)[:100]}
        finally:
            con.close()

    # 8. NCL 15% Additional Exposure Margin monthly snapshot freshness (NCL/CMPT/77998)
    try:
        from market.ncl_exposure_margin import get_ncl_exposure_margin_snapshot

        ncl_snap = get_ncl_exposure_margin_snapshot()
        eff_str = str(ncl_snap.effective_date or "")[:10]
        if ncl_snap.provenance == "EMPTY_DEFAULT" or not ncl_snap.symbols:
            ncl_state, age_days = "MISSING", None
        else:
            try:
                age_days = (now_ist.date() - datetime.fromisoformat(eff_str).date()).days
            except ValueError:
                age_days = None
            ncl_state = (
                "STALE"
                if (age_days is not None and age_days > 45)
                else ("REFRESH_DUE" if (age_days is not None and age_days > 30) else "FRESH")
            )
        diag["ncl_exposure_margin"] = {
            "status": ncl_state,
            "effective_date": eff_str or None,
            "age_days": age_days,
            "symbols_count": len(ncl_snap.symbols),
            "circular_ref": ncl_snap.circular_ref or None,
        }
    except Exception as exc:
        diag["ncl_exposure_margin"] = {"status": "ERROR", "error": str(exc)[:100]}

    return diag


def format_data_health_alert_digest(manifest: dict[str, Any], *, max_days: int = 7) -> str | None:
    """Format a compact plain-text digest for urgent (<= max_days) cliffs & drift, or None."""
    diag = manifest.get("diagnostics") or {}
    lines: list[str] = []
    for item in diag.get("upcoming_deadlines") or []:
        if not isinstance(item, dict):
            continue
        days = item.get("days_remaining")
        if isinstance(days, int) and -1 <= days <= max_days:
            lines.append(
                f"- [{item.get('effective_date')}] {item.get('code')} ({days}d): {item.get('summary')}"
            )
    fno = diag.get("scheduled_fno_changes") or {}
    for ex in fno.get("exclusions") or []:
        days = ex.get("days_remaining")
        if isinstance(days, int) and -1 <= days <= max_days:
            lines.append(
                f"- [{ex.get('effective_date')}] F&O EXIT {ex.get('symbol')} ({days}d) - {ex.get('circular')}"
            )
    if diag.get("env_drift"):
        lines.append(f"- [CONFIG] .env drift keys: {', '.join(sorted(diag['env_drift']))}")
    pv = diag.get("fyers_prime_verification") or {}
    if pv.get("status") == "MISMATCH":
        lines.append(
            f"- [BROKER] FYERS_PLAN={pv.get('configured_plan')} vs profile.is_prime={pv.get('verified_is_prime')}"
        )
    ncl_em = diag.get("ncl_exposure_margin") or {}
    if ncl_em.get("status") in ("MISSING", "REFRESH_DUE", "STALE"):
        lines.append(
            f"- [NCL_MARGIN] Additional 15% exposure margin list is {ncl_em.get('status')} "
            f"(effective={ncl_em.get('effective_date')}, age={ncl_em.get('age_days')}d); update NCL_EXPOSURE_MARGIN_URL."
        )
    for add_ev in fno.get("additions") or []:
        days = add_ev.get("days_remaining")
        if isinstance(days, int) and 0 <= days <= max_days:
            lines.append(
                f"- [{add_ev.get('effective_date')}] F&O ADD {add_ev.get('symbol')} ({days}d) - verify live lot size"
            )
    if not lines:
        return None
    return "ChanakyaTrade Metadata & Deadline Digest:\n" + "\n".join(lines)


def maybe_dispatch_weekly_cliff_digest(
    manifest: dict[str, Any] | None = None,
    *,
    now_dt: datetime | None = None,
    max_days: int = 7,
) -> dict[str, Any]:
    """Dispatch once-per-ISO-week Telegram digest for urgent <=7d cliffs (skipped in tests)."""
    from config.env_flags import is_testing_env

    if is_testing_env():
        return {"status": "SKIPPED", "reason": "testing_env"}
    now_ist = now_dt or datetime.now(IST)
    now_ist = now_ist.replace(tzinfo=IST) if now_ist.tzinfo is None else now_ist.astimezone(IST)
    iso_year, iso_week, _ = now_ist.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"
    state_path = app_data_path("cache") / "deadline_digest_state.json"
    if state_path.exists():
        try:
            prev = json.loads(state_path.read_text(encoding="utf-8"))
            if prev.get("last_week_key") == week_key:
                return {"status": "SKIPPED", "reason": "already_sent_this_week", "week": week_key}
        except Exception as exc:
            logger.debug("[data_health_contract] Digest state read note: %s", exc)

    eff_manifest = manifest or evaluate_data_health_contract(now_dt=now_ist)
    msg = format_data_health_alert_digest(eff_manifest, max_days=max_days)
    if not msg:
        return {"status": "SKIPPED", "reason": "no_urgent_items", "week": week_key}

    try:
        from bot.telegram_bot import dispatch_audited_system_push
        from engine.storage.atomic_json import atomic_write_json

        sent = dispatch_audited_system_push(
            msg,
            source="data_health_cliff_digest",
            wait=True,
        )
        if sent:
            atomic_write_json(
                state_path,
                {"last_week_key": week_key, "sent_at_ist": now_ist.isoformat()},
                indent=2,
                fsync=False,
            )
            return {"status": "SENT", "week": week_key}
        return {"status": "DEFERRED", "reason": "telegram_unavailable", "week": week_key}
    except Exception as exc:
        logger.debug("[data_health_contract] Weekly cliff digest note: %s", exc)
        return {"status": "ERROR", "reason": str(exc)[:120]}


def evaluate_data_health_contract(*, now_dt: datetime | None = None) -> dict[str, Any]:
    """Run all 9 read-only data & operational integrity checks and return one manifest."""
    from datetime import time as _dtime
    from market.calendar import get_latest_completed_trading_day

    now_ist = now_dt or datetime.now(IST)
    now_ist = now_ist.replace(tzinfo=IST) if now_ist.tzinfo is None else now_ist.astimezone(IST)
    # EOD bars publish post-16:00 IST; exchange UDiFF F&O archives can drop up to ~20:45 IST on expiry days.
    expected_eod = get_latest_completed_trading_day(
        now_ist, exchange="NSE", publish_after=_dtime(16, 0)
    ).isoformat()
    expected_udiff = get_latest_completed_trading_day(
        now_ist, exchange="NSE", publish_after=_dtime(21, 0)
    ).isoformat()
    today_yyyymmdd = now_ist.strftime("%Y%m%d")
    cons_active, cons_source = _resolve_consolidated_mode_readonly()

    checks = {
        "eod_bars": _check_eod_freshness(expected_eod),
        "udiff_lake": _check_udiff_lake(expected_udiff),
        "tick_warehouse": _check_tick_warehouse(today_yyyymmdd),
        "historical_warehouse_dirs": _check_historical_warehouse_dirs(),
        "fyers_auth_post_0630": _check_fyers_token_post_0630(now_ist),
        "shadow_candidates": _check_shadow_buffer(),
        "oms_ledger": _check_oms_health(now_ist, consolidated=cons_active),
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
        "env_consolidated_dbs": cons_active,
        "env_consolidated_source": cons_source,
        "discovery_profile": os.environ.get("SESSION_FOCUS_MODE", ""),
        "checks_ok": sum(1 for s in statuses if s == "OK"),
        "checks_total": len(checks),
        "checks": checks,
        "diagnostics": _collect_extended_diagnostics(now_ist),
    }
