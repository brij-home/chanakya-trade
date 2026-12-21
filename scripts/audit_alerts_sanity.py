"""
scripts/audit_alerts_sanity.py
──────────────────────────────
Automated EOD Data-Sanity Canary for ChanakyaTrade (`alerts.db`).
Detects contract/lot/DTE/SL/fallback/OBI anomalies across persisted alerts
and exits non-zero when --strict finds P0 defects.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any
import zlib

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config.paths import app_data_path
from engine.db_pool import open_sqlite_connection

P0_DEFECTS: frozenset[str] = frozenset(
    {
        "LEG_EXPIRY_MISMATCH",
        "SENSEX_JAN2027_WRONG_LOT_20",
        "SPOT_IN_OPTION_PREMIUM",
        "OPT_TRIGGER_IS_SPOT",
        "OPT_T1_OVER_4.5X",
        "BEAR_SPOT_GEOM_BROKEN",
        "BULL_SPOT_GEOM_BROKEN",
        "QUANT_FALLBACK_STATUS_APPROVED",
        "REAL_EXPIRED_CONTRACT_AT_EMIT",
    }
)


def _decode_row(row: sqlite3.Row) -> dict[str, Any]:
    if row["payload_z"]:
        return json.loads(zlib.decompress(row["payload_z"]).decode("utf-8"))
    if row["payload_json"]:
        return json.loads(row["payload_json"])
    return dict(row)


def _norm_date(raw: Any) -> str:
    s = str(raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10] if len(s) >= 10 else ""


def scan_alert_dict(a: dict[str, Any], *, session_date: str = "") -> list[str]:
    """Return list of anomaly codes detected on a single alert dict."""
    issues: list[str] = []
    m = a.get("metrics") if isinstance(a.get("metrics"), dict) else {}
    p = a.get("actionable_plan") if isinstance(a.get("actionable_plan"), dict) else {}
    scr = m.get("scrutiny") if isinstance(m.get("scrutiny"), dict) else {}
    tbt_audit = m.get("tbt_depth_audit") if isinstance(m.get("tbt_depth_audit"), dict) else {}
    spread_obj = (
        a.get("hedged_spread")
        if isinstance(a.get("hedged_spread"), dict)
        else (p.get("hedged_spread") if isinstance(p.get("hedged_spread"), dict) else {})
    )

    sym = str(a.get("symbol") or "").upper()
    exch = str(a.get("exchange") or "").upper()
    csym = str(a.get("contract_symbol") or "")
    opt_t = a.get("option_type")
    dir_s = str(a.get("direction") or "").upper()
    trig = float(a.get("trigger_level") or 0)
    init_sl = float(a.get("initial_stop_loss") or 0)
    tact_sl = float(a.get("tactical_sl") or 0)
    t1 = float(a.get("target_level") or 0)
    conf = int(a.get("confidence") or 0)
    exp_d = _norm_date(a.get("expiry_date"))
    sd = _norm_date(session_date or a.get("session_date"))

    if exch in ("NFO", "BFO") and not csym and not opt_t:
        issues.append("UNCONTRACTED_NFO_BFO")

    op = a.get("option_premium")
    us = a.get("underlying_spot")
    if op and us and float(us) > 0 and abs(float(op) - float(us)) / float(us) < 0.05:
        issues.append("SPOT_IN_OPTION_PREMIUM")

    if csym and opt_t in ("CE", "PE") and trig > 0:
        if t1 > 0 and t1 > trig * 4.5:
            issues.append("OPT_T1_OVER_4.5X")
        if us and float(us) > 1000 and abs(trig - float(us)) / float(us) < 0.05:
            issues.append("OPT_TRIGGER_IS_SPOT")
        if not a.get("spot_no_chase_boundary") and not p.get("spot_no_chase_boundary"):
            issues.append("OPT_MISSING_SPOT_NO_CHASE")

    if (
        not csym
        and not opt_t
        and sym in ("NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY", "BANKEX")
        and trig > 0
    ):
        if init_sl > 0 and abs(init_sl - trig) / trig * 100 > 0.65:
            issues.append("WIDE_INDEX_INIT_SL")
        if tact_sl > 0 and abs(tact_sl - trig) / trig * 100 > 0.65:
            issues.append("WIDE_INDEX_TACTICAL_SL")

    if trig > 0 and init_sl > 0 and t1 > 0 and not csym and not opt_t and dir_s != "NEUTRAL":
        if dir_s == "BEARISH" and not (init_sl > trig > t1):
            issues.append("BEAR_SPOT_GEOM_BROKEN")
        if dir_s == "BULLISH" and not (init_sl < trig < t1):
            issues.append("BULL_SPOT_GEOM_BROKEN")

    aud = str(scr.get("auditor_model") or "").upper()
    if "FALLBACK" in aud and scr.get("status") == "APPROVED":
        issues.append("QUANT_FALLBACK_STATUS_APPROVED")
    if "FALLBACK" in aud and conf > 84:
        issues.append("QUANT_FALLBACK_CONF_GT_84")

    if exp_d and sd and exp_d < sd:
        issues.append("REAL_EXPIRED_CONTRACT_AT_EMIT")

    if (
        sym == "SENSEX"
        and exp_d >= "2027-01-01"
        and int(a.get("lot_size") or p.get("lot_size") or 0) == 20
    ):
        issues.append("SENSEX_JAN2027_WRONG_LOT_20")

    legs = spread_obj.get("legs") if isinstance(spread_obj.get("legs"), list) else []
    if legs and exp_d:
        leg_exps = {
            _norm_date(lg.get("expiry")) for lg in legs if isinstance(lg, dict) and lg.get("expiry")
        }
        if leg_exps and exp_d not in leg_exps:
            issues.append("LEG_EXPIRY_MISMATCH")

    obi = a.get("order_book_depth_imbalance")
    tbt_obi = tbt_audit.get("obi_50")
    if obi is not None and tbt_obi is not None:
        try:
            if float(obi) * float(tbt_obi) < 0 and abs(float(obi) - float(tbt_obi)) >= 0.2:
                issues.append("OBI_SIGN_CONFLICT")
        except (TypeError, ValueError):
            pass

    if m.get("tbt_verified") is False and str(tbt_audit.get("tbt_status") or "").upper() == "LIVE":
        issues.append("TBT_STATUS_LIVE_BUT_UNVERIFIED")

    return issues


def audit_db(db_path: Path | None = None, *, since_date: str | None = None) -> dict[str, Any]:
    target = db_path or app_data_path("alerts.db")
    if not target.exists():
        return {"ok": True, "total_alerts": 0, "issue_counts": {}, "p0_hits": {}}

    conn = open_sqlite_connection(target, timeout_sec=15.0, read_only=True, row_factory=sqlite3.Row)
    try:
        query = "SELECT * FROM alerts"
        params: list[Any] = []
        if since_date:
            query += " WHERE session_date >= ?"
            params.append(since_date.replace("-", ""))
        rows = conn.execute(query, tuple(params)).fetchall()
    finally:
        conn.close()

    counts: Counter[str] = Counter()
    p0_hits: dict[str, list[str]] = {}
    for row in rows:
        a = _decode_row(row)
        for iss in scan_alert_dict(a, session_date=str(row["session_date"])):
            counts[iss] += 1
            if iss in P0_DEFECTS:
                p0_hits.setdefault(iss, []).append(str(row["alert_id"]))

    return {
        "ok": len(p0_hits) == 0,
        "total_alerts": len(rows),
        "issue_counts": dict(counts.most_common()),
        "p0_hits": p0_hits,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="ChanakyaTrade EOD alerts.db Data-Sanity Canary")
    parser.add_argument(
        "--since", type=str, default=None, help="Only check session_date >= YYYYMMDD"
    )
    parser.add_argument("--strict", action="store_true", help="Exit 1 when any P0 defect is found")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args()

    report = audit_db(since_date=args.since)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Alerts scanned: {report['total_alerts']} | P0 clean: {report['ok']}")
        for code, cnt in report["issue_counts"].items():
            tag = "[P0]" if code in P0_DEFECTS else "[WARN]"
            print(f"  {tag:6s} {cnt:3d}x  {code}")
    return 1 if (args.strict and not report["ok"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
