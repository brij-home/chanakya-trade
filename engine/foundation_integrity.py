"""engine/foundation_integrity.py — Read-only Foundation Integrity Sentinel & safe archive/quarantine helper.

Checks the 6 bedrock layers without fabricating data or mutating live DBs by default:
  1. DB integrity, WAL mode, migration tracking, and schema CHECK constraint coverage.
  2. Consolidated topology split-brain (legacy DBs written beside consolidated stores) & orphan sidecars.
  3. IV surface quality (NULL provenance, out-of-range IV, negative/inverted DTE, duplicates).
  4. Alerts & learning hygiene (LEGACY_UNVERIFIED share, CORRUPTED_TRAILED_SL rows, flat regime collapse, P0 defects).
  5. OMS & TCO hygiene (non-positive prices, sub-Rs 4 penny legs, >500 bps distortion, clean vs raw comparison).
  6. ACI conformal saturation, effective-dated market-rule boundaries, and warehouse footprint.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_dir
from engine.db_pool import open_sqlite_connection
from market.instruments import get_fno_lot_size
from market.rule_schedule import cash_continuous_close, derivative_close, intraday_squareoff_cutoff
from market.single_flight_cache import BoundedTTLCache
from storage.consolidated_topology import CONSOLIDATED_STORES

logger = logging.getLogger("engine.foundation_integrity")

# Cache expensive PRAGMA quick_check results keyed by (abs_path, size, mtime_ns) for 5 minutes.
# Any DB file modification invalidates the entry immediately; force_quick_check bypasses it.
_QUICK_CHECK_CACHE = BoundedTTLCache(ttl_seconds=300.0, max_size=32, name="foundation_quick_check")


def reset_all() -> None:
    """Clear quick-check cache for hermetic test isolation."""
    _QUICK_CHECK_CACHE.clear()


SCHEMA_CHECK_TARGETS: tuple[tuple[str, str], ...] = (
    ("alerts.db", "alerts"),
    ("alerts.db", "pattern_outcomes"),
    ("alerts.db", "trade_episodes"),
    ("oms.db", "orders_ledger"),
    ("oms.db", "execution_tco_logs"),
    ("iv_history.db", "iv_daily_surface"),
)

PENNY_OPTION_MIN_PX: float = 4.0
EXTREME_TCO_BPS_THRESHOLD: float = 500.0
FLAT_REGIME_COLLAPSE_PCT: float = 85.0
LEGACY_UNVERIFIED_WARN_PCT: float = 25.0
WAREHOUSE_FILE_WARN_COUNT: int = 2000


@dataclass
class IntegrityIssue:
    code: str
    severity: str  # "P0" | "P1" | "P2"
    layer: str
    message: str
    count: int = 1
    details: dict[str, Any] = field(default_factory=dict)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def _table_ddl(conn: sqlite3.Connection, table: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return str(row[0] or "") if row else ""


def _check_db_health(
    root: Path, issues: list[IntegrityIssue], *, force_quick_check: bool = False
) -> dict[str, Any]:
    checked: dict[str, Any] = {}
    targets = sorted(
        {
            "oms.db",
            "alerts.db",
            "platform.db",
            "eod_bars.db",
            "iv_history.db",
            "instrument_master.db",
            "market_data.db",
        }
    )
    for db_name in targets:
        p = root / db_name
        if not p.exists():
            continue
        st = p.stat()
        qc_key = f"{p.resolve()}:{st.st_size}:{st.st_mtime_ns}"
        cached_qc = None if force_quick_check else _QUICK_CHECK_CACHE.get(qc_key)
        conn = open_sqlite_connection(p, timeout_sec=5.0, read_only=True, row_factory=None)
        try:
            if cached_qc is not None:
                qc = str(cached_qc)
            else:
                qc = str((conn.execute("PRAGMA quick_check").fetchone() or ["ERROR"])[0])
                _QUICK_CHECK_CACHE.set(qc_key, qc)
            jm = str((conn.execute("PRAGMA journal_mode").fetchone() or [""])[0]).lower()
            has_mig = _table_exists(conn, "_schema_migrations")
            checked[db_name] = {
                "size_mb": round(st.st_size / (1024 * 1024), 2),
                "journal_mode": jm,
                "quick_check": qc,
                "quick_check_cached": cached_qc is not None,
                "has_migrations_table": has_mig,
            }
            if qc != "ok":
                issues.append(
                    IntegrityIssue(
                        code=f"DB_CORRUPT:{db_name}",
                        severity="P0",
                        layer="L1_STORAGE",
                        message=f"PRAGMA quick_check failed for {db_name}: {qc}",
                    )
                )
            if jm != "wal":
                issues.append(
                    IntegrityIssue(
                        code=f"DB_NOT_WAL:{db_name}",
                        severity="P2",
                        layer="L1_STORAGE",
                        message=f"{db_name} journal_mode is {jm!r} (expected 'wal').",
                    )
                )
        finally:
            conn.close()

    missing_checks: list[str] = []
    for db_name, table in SCHEMA_CHECK_TARGETS:
        p = root / db_name
        if not p.exists():
            continue
        conn = open_sqlite_connection(p, timeout_sec=5.0, read_only=True, row_factory=None)
        try:
            if not _table_exists(conn, table):
                continue
            ddl = _table_ddl(conn, table).upper()
            if "CHECK" not in ddl:
                missing_checks.append(f"{db_name}.{table}")
        finally:
            conn.close()
    if missing_checks:
        issues.append(
            IntegrityIssue(
                code="SCHEMA_MISSING_CHECK_CONSTRAINTS",
                severity="P1",
                layer="L2_SCHEMA",
                message=(
                    f"{len(missing_checks)} live tables lack SQL CHECK constraints "
                    f"(rebuild required to enforce at DB layer)."
                ),
                count=len(missing_checks),
                details={"tables": missing_checks},
            )
        )
    return {"databases": checked, "tables_without_check_constraints": missing_checks}


def _check_split_brain_and_orphans(root: Path, issues: list[IntegrityIssue]) -> dict[str, Any]:
    active_legacy: list[dict[str, Any]] = []
    for spec in CONSOLIDATED_STORES.values():
        target = root / spec.filename
        if not target.exists():
            continue
        for src_name in spec.source_dbs:
            src = root / src_name
            if src.exists() and src.stat().st_size > 0:
                active_legacy.append(
                    {
                        "legacy_file": src_name,
                        "target_ssot": spec.filename,
                        "size_mb": round(src.stat().st_size / (1024 * 1024), 3),
                        "mtime_utc": datetime.fromtimestamp(
                            src.stat().st_mtime, tz=IST
                        ).isoformat(),
                    }
                )
    if active_legacy:
        issues.append(
            IntegrityIssue(
                code="LEGACY_DB_SPLIT_BRAIN",
                severity="P1",
                layer="L1_STORAGE",
                message=(
                    f"{len(active_legacy)} legacy DB files coexist beside consolidated SSOT stores."
                ),
                count=len(active_legacy),
                details={"files": [x["legacy_file"] for x in active_legacy]},
            )
        )

    orphans = sorted(
        p.name
        for p in root.glob("*.db-*")
        if (p.name.endswith("-shm") or p.name.endswith("-wal"))
        and not (root / p.name[:-4]).exists()
    )
    if orphans:
        issues.append(
            IntegrityIssue(
                code="ORPHAN_DB_SIDECARS",
                severity="P2",
                layer="L1_STORAGE",
                message=f"{len(orphans)} orphan .db-shm/-wal sidecars have no base .db file.",
                count=len(orphans),
                details={"files": orphans},
            )
        )
    return {"active_legacy_dbs": active_legacy, "orphan_sidecars": orphans}


def _check_iv_surface(root: Path, issues: list[IntegrityIssue]) -> dict[str, Any]:
    p = root / "iv_history.db"
    if not p.exists():
        return {"status": "MISSING"}
    conn = open_sqlite_connection(p, timeout_sec=5.0, read_only=True, row_factory=None)
    try:
        if not _table_exists(conn, "iv_daily_surface"):
            return {"status": "MISSING_TABLE"}
        cols = _table_columns(conn, "iv_daily_surface")
        total = int(conn.execute("SELECT COUNT(*) FROM iv_daily_surface").fetchone()[0])
        null_prov = (
            int(
                conn.execute(
                    "SELECT COUNT(*) FROM iv_daily_surface "
                    "WHERE source_provenance IS NULL OR length(trim(source_provenance)) = 0"
                ).fetchone()[0]
            )
            if "source_provenance" in cols
            else total
        )
        bad_iv = int(
            conn.execute(
                "SELECT COUNT(*) FROM iv_daily_surface "
                "WHERE atm_iv_30d <= 0 OR atm_iv_30d > 200 "
                + (
                    "OR (atm_iv_7d IS NOT NULL AND (atm_iv_7d <= 0 OR atm_iv_7d > 200))"
                    if "atm_iv_7d" in cols
                    else ""
                )
            ).fetchone()[0]
        )
        bad_dte = int(
            conn.execute(
                "SELECT COUNT(*) FROM iv_daily_surface "
                "WHERE (near_dte IS NOT NULL AND near_dte < 0) "
                "OR (next_dte IS NOT NULL AND next_dte < 0) "
                "OR (near_dte IS NOT NULL AND next_dte IS NOT NULL AND next_dte < near_dte)"
            ).fetchone()[0]
        )
        from engine.iv_surface_core import MAX_ABS_SKEW_25D, MAX_ABS_TERM_SLOPE

        _skew_preds = []
        _skew_params: list[float] = []
        if "skew_25d" in cols:
            _skew_preds.append("(skew_25d IS NOT NULL AND ABS(skew_25d) > ?)")
            _skew_params.append(MAX_ABS_SKEW_25D)
        if "term_structure_slope" in cols:
            _skew_preds.append(
                "(term_structure_slope IS NOT NULL AND ABS(term_structure_slope) > ?)"
            )
            _skew_params.append(MAX_ABS_TERM_SLOPE)
        bad_skew_or_slope = (
            int(
                conn.execute(
                    f"SELECT COUNT(*) FROM iv_daily_surface WHERE {' OR '.join(_skew_preds)}",
                    tuple(_skew_params),
                ).fetchone()[0]
            )
            if _skew_preds
            else 0
        )
        distinct_days = int(
            conn.execute("SELECT COUNT(DISTINCT session_date) FROM iv_daily_surface").fetchone()[0]
        )
        if bad_skew_or_slope > 0:
            issues.append(
                IntegrityIssue(
                    code="IV_EXTREME_SKEW_OR_SLOPE",
                    severity="P2",
                    layer="L2_DATA_QUALITY",
                    message=(
                        f"{bad_skew_or_slope} iv_daily_surface rows exceed SSOT skew/slope bounds "
                        f"(|skew|>{MAX_ABS_SKEW_25D}, |slope|>{MAX_ABS_TERM_SLOPE})."
                    ),
                    count=bad_skew_or_slope,
                )
            )
        if bad_iv > 0:
            issues.append(
                IntegrityIssue(
                    code="IV_OUT_OF_RANGE",
                    severity="P0",
                    layer="L2_DATA_QUALITY",
                    message=f"{bad_iv} iv_daily_surface rows have out-of-range IV (<=0 or >200).",
                    count=bad_iv,
                )
            )
        if bad_dte > 0:
            issues.append(
                IntegrityIssue(
                    code="IV_INVALID_DTE",
                    severity="P0",
                    layer="L2_DATA_QUALITY",
                    message=f"{bad_dte} iv_daily_surface rows have negative or inverted DTE.",
                    count=bad_dte,
                )
            )
        if null_prov > 0:
            issues.append(
                IntegrityIssue(
                    code="IV_NULL_PROVENANCE",
                    severity="P1",
                    layer="L2_DATA_QUALITY",
                    message=f"{null_prov} iv_daily_surface rows have NULL/blank source_provenance.",
                    count=null_prov,
                )
            )
        return {
            "status": "AVAILABLE",
            "total_rows": total,
            "distinct_sessions": distinct_days,
            "null_provenance_rows": null_prov,
            "out_of_range_iv_rows": bad_iv,
            "invalid_dte_rows": bad_dte,
            "extreme_skew_or_slope_rows": bad_skew_or_slope,
        }
    finally:
        conn.close()


def _check_alerts_and_learning(root: Path, issues: list[IntegrityIssue]) -> dict[str, Any]:
    p = root / "alerts.db"
    if not p.exists():
        return {"status": "MISSING"}
    conn = open_sqlite_connection(p, timeout_sec=5.0, read_only=True, row_factory=sqlite3.Row)
    try:
        out: dict[str, Any] = {"status": "AVAILABLE"}
        if _table_exists(conn, "pattern_outcomes"):
            cols = _table_columns(conn, "pattern_outcomes")
            total_po = int(conn.execute("SELECT COUNT(*) FROM pattern_outcomes").fetchone()[0])
            legacy_po = (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM pattern_outcomes "
                        "WHERE provenance IS NULL OR provenance = 'LEGACY_UNVERIFIED'"
                    ).fetchone()[0]
                )
                if "provenance" in cols
                else total_po
            )
            legacy_pct = round(100.0 * legacy_po / total_po, 1) if total_po > 0 else 0.0
            out["pattern_outcomes_total"] = total_po
            out["pattern_outcomes_legacy_unverified"] = legacy_po
            out["pattern_outcomes_legacy_pct"] = legacy_pct
            if total_po > 0 and legacy_pct >= LEGACY_UNVERIFIED_WARN_PCT:
                issues.append(
                    IntegrityIssue(
                        code="LEGACY_UNVERIFIED_OUTCOMES",
                        severity="P1",
                        layer="L2_DATA_QUALITY",
                        message=(
                            f"{legacy_po}/{total_po} ({legacy_pct}%) pattern_outcomes are "
                            "LEGACY_UNVERIFIED and should be archived."
                        ),
                        count=legacy_po,
                    )
                )

        if _table_exists(conn, "trade_episodes"):
            total_ep = int(conn.execute("SELECT COUNT(*) FROM trade_episodes").fetchone()[0])
            corrupted_ep = int(
                conn.execute(
                    "SELECT COUNT(*) FROM trade_episodes "
                    "WHERE provenance = 'CORRUPTED_TRAILED_SL' OR ABS(r_multiple) > 10.0"
                ).fetchone()[0]
            )
            has_sd = "session_date" in _table_columns(conn, "trade_episodes")
            where_recent = "WHERE session_date >= '2026-12-20'" if has_sd else ""
            top_pair_row = conn.execute(
                f"SELECT vix_regime, day_archetype, COUNT(*) AS cnt FROM trade_episodes "
                f"{where_recent} GROUP BY vix_regime, day_archetype ORDER BY cnt DESC LIMIT 1"
            ).fetchone()
            recent_ep_total = (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM trade_episodes WHERE session_date >= '2026-12-20'"
                    ).fetchone()[0]
                )
                if has_sd
                else total_ep
            )
            legacy_flat_cnt = (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM trade_episodes WHERE session_date < '2026-12-20' "
                        "AND vix_regime='NORMAL_IV' AND day_archetype='NORMAL_DAY'"
                    ).fetchone()[0]
                )
                if has_sd
                else 0
            )
            top_label = (
                f"{top_pair_row['vix_regime']}|{top_pair_row['day_archetype']}"
                if top_pair_row
                else ""
            )
            top_cnt = int(top_pair_row["cnt"]) if top_pair_row else 0
            top_pct = round(100.0 * top_cnt / recent_ep_total, 1) if recent_ep_total > 0 else 0.0
            out.update(
                {
                    "trade_episodes_total": total_ep,
                    "trade_episodes_recent_total": recent_ep_total,
                    "trade_episodes_legacy_flat": legacy_flat_cnt,
                    "trade_episodes_corrupted": corrupted_ep,
                    "trade_episodes_top_regime_pair": top_label,
                    "trade_episodes_top_regime_pct": top_pct,
                }
            )
            if corrupted_ep > 0:
                issues.append(
                    IntegrityIssue(
                        code="CORRUPTED_TRADE_EPISODES",
                        severity="P0",
                        layer="L2_DATA_QUALITY",
                        message=f"{corrupted_ep} trade_episodes are CORRUPTED_TRAILED_SL or |R|>10.",
                        count=corrupted_ep,
                    )
                )
            if recent_ep_total >= 30 and top_pct >= FLAT_REGIME_COLLAPSE_PCT:
                issues.append(
                    IntegrityIssue(
                        code="FLAT_REGIME_COLLAPSE",
                        severity="P1",
                        layer="L3_TRUTH_NO_DEFAULTS",
                        message=f"{top_cnt}/{recent_ep_total} ({top_pct}%) recent trade_episodes share one flat regime label ({top_label}).",
                        count=top_cnt,
                        details={
                            "top_regime_pair": top_label,
                            "pct": top_pct,
                            "legacy_pre_2026_12_20_flat_count": legacy_flat_cnt,
                        },
                    )
                )

        if _table_exists(conn, "alerts"):
            try:
                from scripts.audit_alerts_sanity import P0_DEFECTS, _decode_row, scan_alert_dict

                rows = conn.execute("SELECT * FROM alerts ORDER BY rowid DESC LIMIT 250").fetchall()
                defect_counts: Counter[str] = Counter()
                for r in rows:
                    try:
                        payload = _decode_row(r)
                        for code in scan_alert_dict(payload):
                            defect_counts[code] += 1
                    except (ValueError, TypeError, json.JSONDecodeError) as exc_dec:
                        logger.debug("[FoundationIntegrity] Alert decode skipped: %s", exc_dec)
                        defect_counts["ALERT_DECODE_ERROR"] += 1
                p0_found = {k: v for k, v in defect_counts.items() if k in P0_DEFECTS}
                out["alerts_audited"] = len(rows)
                out["alerts_p0_defects"] = p0_found
                if p0_found:
                    issues.append(
                        IntegrityIssue(
                            code="ALERTS_P0_SANITY_DEFECTS",
                            severity="P0",
                            layer="L2_DATA_QUALITY",
                            message=f"P0 alert sanity defects found: {p0_found}",
                            count=sum(p0_found.values()),
                            details=p0_found,
                        )
                    )
            except Exception as exc_san:
                logger.warning("[FoundationIntegrity] Alert sanity scan skipped: %s", exc_san)
        return out
    finally:
        conn.close()


def _check_oms_tco(root: Path, issues: list[IntegrityIssue]) -> dict[str, Any]:
    p = root / "oms.db"
    if not p.exists():
        return {"status": "MISSING"}
    conn = open_sqlite_connection(p, timeout_sec=5.0, read_only=True, row_factory=sqlite3.Row)
    try:
        if not _table_exists(conn, "execution_tco_logs"):
            return {"status": "MISSING_TABLE"}
        bad_px = int(
            conn.execute(
                "SELECT COUNT(*) FROM execution_tco_logs "
                "WHERE arrival_price IS NULL OR arrival_price <= 0 "
                "OR fill_price IS NULL OR fill_price <= 0 OR quantity <= 0"
            ).fetchone()[0]
        )
        penny_rows = conn.execute(
            "SELECT mode, COUNT(*) AS cnt FROM execution_tco_logs "
            "WHERE UPPER(COALESCE(segment,'')) = 'OPTIONS' AND fill_price < ? GROUP BY mode",
            (PENNY_OPTION_MIN_PX,),
        ).fetchall()
        penny_by_mode = {str(r["mode"]): int(r["cnt"]) for r in penny_rows}
        extreme_rows = conn.execute(
            "SELECT mode, COUNT(*) AS cnt FROM execution_tco_logs "
            "WHERE ABS(total_tco_bps) > ? GROUP BY mode",
            (EXTREME_TCO_BPS_THRESHOLD,),
        ).fetchall()
        extreme_by_mode = {str(r["mode"]): int(r["cnt"]) for r in extreme_rows}
        if bad_px > 0:
            issues.append(
                IntegrityIssue(
                    code="TCO_NON_POSITIVE_PRICE_OR_QTY",
                    severity="P0",
                    layer="L2_DATA_QUALITY",
                    message=f"{bad_px} execution_tco_logs rows have non-positive price/quantity.",
                    count=bad_px,
                )
            )
        live_penny = {k: v for k, v in penny_by_mode.items() if k.upper() != "REPLAY"}
        live_extreme = {k: v for k, v in extreme_by_mode.items() if k.upper() != "REPLAY"}
        if live_penny:
            issues.append(
                IntegrityIssue(
                    code="TCO_PENNY_OPTION_CONTAMINATION",
                    severity="P2",
                    layer="L5_PROVENANCE_METRICS",
                    message=(
                        f"Sub-Rs {PENNY_OPTION_MIN_PX:.0f} LIVE/PAPER option legs: {live_penny} "
                        "(isolated by summarize_execution_tco; REPLAY excluded)"
                    ),
                    count=sum(live_penny.values()),
                    details={"by_mode": penny_by_mode},
                )
            )
        if live_extreme:
            issues.append(
                IntegrityIssue(
                    code="TCO_EXTREME_BPS_OUTLIERS",
                    severity="P2",
                    layer="L5_PROVENANCE_METRICS",
                    message=(
                        f"LIVE/PAPER TCO rows above {EXTREME_TCO_BPS_THRESHOLD:.0f} bps: "
                        f"{live_extreme}"
                    ),
                    count=sum(live_extreme.values()),
                    details={"by_mode": extreme_by_mode},
                )
            )
        return {
            "status": "AVAILABLE",
            "bad_price_or_qty_rows": bad_px,
            "penny_option_rows_by_mode": penny_by_mode,
            "extreme_bps_rows_by_mode": extreme_by_mode,
        }
    finally:
        conn.close()


def _check_aci_state(root: Path, issues: list[IntegrityIssue]) -> dict[str, Any]:
    p = root / "calibration" / "aci_state.json"
    if not p.exists():
        return {"status": "MISSING"}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[FoundationIntegrity] Failed reading aci_state.json: %s", exc)
        return {"status": "ERROR", "error": str(exc)}
    target = float(raw.get("target_alpha") or 0.2)
    by_reg = raw.get("alpha_by_regime") or {}
    pinned = {k: float(v) for k, v in by_reg.items() if float(v) <= 0.05 or float(v) >= 0.50}
    if pinned:
        issues.append(
            IntegrityIssue(
                code="ACI_ALPHA_PINNED_AT_BOUND",
                severity="P1",
                layer="L6_RUNTIME_CONTROLS",
                message=(
                    f"Conformal ACI alpha pinned near hard bound (target={target}): {pinned}. "
                    "Bucket by (sleeve, regime) rather than single GLOBAL pool."
                ),
                count=len(pinned),
                details={"pinned": pinned, "target_alpha": target},
            )
        )
    return {"status": "AVAILABLE", "target_alpha": target, "alpha_by_regime": by_reg}


def _check_market_rule_boundaries(issues: list[IntegrityIssue]) -> dict[str, Any]:
    lot_dec31 = get_fno_lot_size("SENSEX", expiry_date=date(2026, 12, 31))
    lot_jan01 = get_fno_lot_size("SENSEX", expiry_date=date(2027, 1, 1))
    dc_pre = derivative_close(date(2026, 12, 6), expiring_index=False)
    dc_post = derivative_close(date(2026, 12, 7), expiring_index=False)
    dc_exp = derivative_close(date(2026, 12, 7), expiring_index=True)
    cc_pre = cash_continuous_close(date(2026, 12, 6), cas_eligible=True)
    cc_post = cash_continuous_close(date(2026, 12, 7), cas_eligible=True)
    sq_post = intraday_squareoff_cutoff(date(2026, 12, 7), is_derivative=True)
    ok = (
        lot_dec31 == 20
        and lot_jan01 == 25
        and str(dc_pre) == "15:40:00"
        and str(dc_post) == "15:45:00"
        and str(dc_exp) == "15:30:00"
        and str(cc_pre) == "15:15:00"
        and str(cc_post) == "15:30:00"
        and str(sq_post) == "15:30:00"
    )
    if not ok:
        issues.append(
            IntegrityIssue(
                code="MARKET_RULE_BOUNDARY_MISMATCH",
                severity="P0",
                layer="L4_LOGIC_SSOT",
                message="Effective-dated SENSEX lot or CAS 2.0 session rule check failed.",
            )
        )
    return {
        "ok": ok,
        "sensex_lot_2026_12_31": lot_dec31,
        "sensex_lot_2027_01_01": lot_jan01,
        "deriv_close_2026_12_06": str(dc_pre),
        "deriv_close_2026_12_07": str(dc_post),
        "deriv_close_expiring_2026_12_07": str(dc_exp),
        "cash_close_cas_2026_12_06": str(cc_pre),
        "cash_close_cas_2026_12_07": str(cc_post),
    }


def _check_warehouse_footprint(root: Path, issues: list[IntegrityIssue]) -> dict[str, Any]:
    wh = root / "warehouse"
    if not wh.exists():
        return {"status": "MISSING"}
    all_files = [f for f in wh.rglob("*") if f.is_file()]
    files = [f for f in all_files if f.suffix.lower() == ".parquet"]
    lock_count = sum(1 for f in all_files if f.suffix.lower() == ".lock")
    total_bytes = 0
    existing_parquet_count = 0
    dir_counts: dict[Path, int] = {}
    for f in files:
        try:
            total_bytes += f.stat().st_size
            existing_parquet_count += 1
            dir_counts[f.parent] = dir_counts.get(f.parent, 0) + 1
        except OSError:
            continue
    tot_mb = round(total_bytes / (1024 * 1024), 1)
    multi_file_dirs = sum(1 for c in dir_counts.values() if c > 1)
    excess_files = sum(c - 1 for c in dir_counts.values() if c > 1)
    if excess_files >= 500 or multi_file_dirs >= 200:
        lock_note = f" (+{lock_count} lock sidecars)" if lock_count else ""
        issues.append(
            IntegrityIssue(
                code="WAREHOUSE_SMALL_FILE_BLOAT",
                severity="P2",
                layer="L5_PROVENANCE_METRICS",
                message=(
                    f"warehouse/ has {multi_file_dirs} fragmented dirs ({excess_files} excess files "
                    f"across {existing_parquet_count} total{lock_note}, {tot_mb} MB); "
                    "run scripts/compact_lake.py --compact-warehouse --execute offline."
                ),
                count=excess_files,
            )
        )
    return {
        "status": "AVAILABLE",
        "files": existing_parquet_count,
        "multi_file_dirs": multi_file_dirs,
        "excess_fragment_files": excess_files,
        "size_mb": tot_mb,
    }


def run_foundation_integrity_audit(
    data_root: Optional[Path] = None,
    *,
    force_quick_check: bool = False,
) -> dict[str, Any]:
    """Run read-only Foundation Integrity Sentinel across layers L1–L6."""
    root = Path(data_root) if data_root else app_data_dir()
    issues: list[IntegrityIssue] = []
    checks = {
        "db_health": _check_db_health(root, issues, force_quick_check=force_quick_check),
        "split_brain_and_orphans": _check_split_brain_and_orphans(root, issues),
        "iv_surface": _check_iv_surface(root, issues),
        "alerts_and_learning": _check_alerts_and_learning(root, issues),
        "oms_tco": _check_oms_tco(root, issues),
        "aci_state": _check_aci_state(root, issues),
        "market_rule_boundaries": _check_market_rule_boundaries(issues),
        "warehouse": _check_warehouse_footprint(root, issues),
    }
    has_p0 = any(i.severity == "P0" for i in issues)
    has_p1 = any(i.severity == "P1" for i in issues)
    verdict = "CRITICAL" if has_p0 else ("DEGRADED" if has_p1 or issues else "HEALTHY")
    norm_status = "FAIL" if has_p0 else ("WARN" if has_p1 or issues else "OK")
    now_iso = datetime.now(IST).isoformat()

    def _is_check_ok(key: str, val: Any) -> bool:
        if not isinstance(val, dict):
            return False
        if key == "db_health":
            dbs = val.get("databases") or {}
            return (
                bool(dbs)
                and all(isinstance(d, dict) and d.get("quick_check") == "ok" for d in dbs.values())
                and not val.get("tables_without_check_constraints")
            )
        if key == "split_brain_and_orphans":
            return not (val.get("active_legacy_dbs") or val.get("orphan_sidecars"))
        if key == "market_rule_boundaries":
            return val.get("ok") is True
        return val.get("status") in ("OK", "AVAILABLE")

    return {
        "status": norm_status,
        "verdict": verdict,
        "as_of_ist": now_iso,
        "timestamp": now_iso,
        "data_root": str(root),
        "checks_ok": sum(1 for k, v in checks.items() if _is_check_ok(k, v)),
        "checks_total": len(checks),
        "issue_counts": {
            "P0": sum(1 for i in issues if i.severity == "P0"),
            "P1": sum(1 for i in issues if i.severity == "P1"),
            "P2": sum(1 for i in issues if i.severity == "P2"),
        },
        "issues": [asdict(i) for i in issues],
        "checks": checks,
    }


def plan_foundation_remediation(data_root: Optional[Path] = None) -> dict[str, Any]:
    """Read-only dry-run plan for non-destructive archiving/quarantine and orphan cleanup."""
    root = Path(data_root) if data_root else app_data_dir()
    report = run_foundation_integrity_audit(root)
    iv = report["checks"]["iv_surface"]
    al = report["checks"]["alerts_and_learning"]
    sb = report["checks"]["split_brain_and_orphans"]
    return {
        "data_root": str(root),
        "mode": "DRY_RUN_PLAN",
        "actions": {
            "archive_corrupted_trade_episodes": int(al.get("trade_episodes_corrupted") or 0),
            "archive_legacy_unverified_pattern_outcomes": int(
                al.get("pattern_outcomes_legacy_unverified") or 0
            ),
            "quarantine_iv_out_of_range_or_bad_dte": int(iv.get("out_of_range_iv_rows") or 0)
            + int(iv.get("invalid_dte_rows") or 0),
            "quarantine_iv_null_provenance": int(iv.get("null_provenance_rows") or 0),
            "null_iv_extreme_skew_or_slope": int(iv.get("extreme_skew_or_slope_rows") or 0),
            "remove_orphan_db_sidecars": list(sb.get("orphan_sidecars") or []),
            "manual_cutover_legacy_dbs": [
                x["legacy_file"] for x in (sb.get("active_legacy_dbs") or [])
            ],
        },
        "verdict_before": report["verdict"],
    }


from engine.foundation_remediation import (
    apply_foundation_remediation as apply_foundation_remediation,
)
