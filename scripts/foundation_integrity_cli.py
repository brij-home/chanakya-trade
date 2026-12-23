"""scripts/foundation_integrity_cli.py — CLI for ChanakyaTrade Foundation Integrity Sentinel.

Usage:
  python scripts/foundation_integrity_cli.py --check [--strict] [--json]
  python scripts/foundation_integrity_cli.py --plan-remediation [--json]
  python scripts/foundation_integrity_cli.py --apply-remediation --offline-confirmed
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.encoding import fix_windows_console  # noqa: E402
from engine.foundation_integrity import (  # noqa: E402
    apply_foundation_remediation,
    plan_foundation_remediation,
    run_foundation_integrity_audit,
)
from engine.foundation_schema_rebuild import rebuild_tables_with_check_constraints  # noqa: E402


def main() -> int:
    fix_windows_console()
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="Run read-only audit (default).")
    group.add_argument("--plan-remediation", action="store_true", help="Dry-run remediation plan.")
    group.add_argument(
        "--apply-remediation",
        action="store_true",
        help="Archive/quarantine corrupt rows (requires --offline-confirmed).",
    )
    group.add_argument(
        "--rebuild-constraints",
        action="store_true",
        help="Rebuild existing tables to enforce SQL CHECK constraints (requires --offline-confirmed).",
    )
    parser.add_argument(
        "--offline-confirmed",
        action="store_true",
        help="Confirm uvicorn/worker_runner are stopped before mutating DBs.",
    )
    parser.add_argument("--strict", action="store_true", help="Exit non-zero on DEGRADED/CRITICAL.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args()

    if args.plan_remediation:
        plan = plan_foundation_remediation()
        print(json.dumps(plan, indent=2))
        return 0

    if args.apply_remediation:
        res = apply_foundation_remediation(offline_confirmed=bool(args.offline_confirmed))
        print(json.dumps(res, indent=2))
        return 0

    if args.rebuild_constraints:
        res = rebuild_tables_with_check_constraints(offline_confirmed=bool(args.offline_confirmed))
        print(json.dumps(res, indent=2))
        return 0

    report = run_foundation_integrity_audit()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"Foundation Integrity Verdict: [{report['verdict']}] "
            f"(P0={report['issue_counts']['P0']} P1={report['issue_counts']['P1']} "
            f"P2={report['issue_counts']['P2']})"
        )
        print(f"Data Root: {report['data_root']}")
        for issue in report["issues"]:
            print(f"  [{issue['severity']}] {issue['layer']} | {issue['code']}: {issue['message']}")
        mr = report["checks"].get("market_rule_boundaries") or {}
        print(
            f"Market Rules: ok={mr.get('ok')} | SENSEX Dec31={mr.get('sensex_lot_2026_12_31')} "
            f"Jan01={mr.get('sensex_lot_2027_01_01')} | CAS Dec07 deriv_close={mr.get('deriv_close_2026_12_07')}"
        )

    if args.strict:
        if report["verdict"] == "CRITICAL":
            return 2
        if report["verdict"] == "DEGRADED":
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
