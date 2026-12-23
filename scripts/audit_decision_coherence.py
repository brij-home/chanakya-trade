"""
scripts/audit_decision_coherence.py
───────────────────────────────────
Replays persisted alerts from `alerts.db` through the canonical `DecisionEnvelope`
and prints a severity-grouped coherence report across all detectors.

Usage:
    .venv\\Scripts\\python.exe scripts/audit_decision_coherence.py --limit 250
    .venv\\Scripts\\python.exe scripts/audit_decision_coherence.py --since 2026-12-23 --fail-on-p0
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import zlib
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.paths import app_data_path  # noqa: E402
from engine.contracts.decision_envelope import build_envelope_from_alert  # noqa: E402


def _decode_row(row: sqlite3.Row) -> dict | None:
    if row["payload_z"]:
        try:
            obj = json.loads(zlib.decompress(row["payload_z"]).decode("utf-8"))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    if row["payload_json"]:
        try:
            obj = json.loads(row["payload_json"])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Replay alerts.db through DecisionEnvelope invariants."
    )
    parser.add_argument("--limit", type=int, default=250, help="Max recent alerts to scan.")
    parser.add_argument(
        "--since", type=str, default="", help="Optional YYYY-MM-DD prefix filter on created_at."
    )
    parser.add_argument(
        "--fail-on-p0", action="store_true", help="Exit 1 if any P0 contradiction is found."
    )
    args = parser.parse_args()

    db = app_data_path("alerts.db")
    if not db.exists():
        print(f"UNAVAILABLE: {db} not found")
        return 0

    from engine.db_pool import open_sqlite_connection

    conn = open_sqlite_connection(db, timeout_sec=10.0, read_only=True)
    try:
        if args.since:
            cur = conn.execute(
                "SELECT alert_id, alert_type, stage, status, created_at, payload_z, payload_json "
                "FROM alerts WHERE created_at >= ? ORDER BY rowid DESC LIMIT ?",
                (args.since, max(1, args.limit)),
            )
        else:
            cur = conn.execute(
                "SELECT alert_id, alert_type, stage, status, created_at, payload_z, payload_json "
                "FROM alerts ORDER BY rowid DESC LIMIT ?",
                (max(1, args.limit),),
            )
        rows = cur.fetchall()
    finally:
        conn.close()

    counts: Counter[str] = Counter()
    sev_by_code: dict[str, str] = {}
    det_by_code: dict[str, Counter[str]] = {}
    examples: dict[str, str] = {}
    p0_total = 0

    for r in rows:
        raw = _decode_row(r)
        if not raw:
            continue
        raw.setdefault("alert_id", r["alert_id"])
        raw.setdefault("alert_type", r["alert_type"])
        raw.setdefault("stage", r["stage"])
        raw.setdefault("status", r["status"])
        env = build_envelope_from_alert(raw)
        for v in env.validate():
            counts[v.code] += 1
            sev_by_code[v.code] = v.severity
            det_by_code.setdefault(v.code, Counter())[env.detector_type] += 1
            if v.code not in examples:
                examples[v.code] = f"{env.envelope_id} ({env.detector_type}): {v.message}"
            if v.severity == "P0":
                p0_total += 1

    print(f"Scanned {len(rows)} alert(s) from {db}")
    if not counts:
        print("OK: zero DecisionEnvelope contradictions detected.")
        return 0

    for code, cnt in counts.most_common():
        top_det = ", ".join(f"{k}:{val}" for k, val in det_by_code[code].most_common(4))
        print(f"  [{sev_by_code[code]}] {cnt:4d}  {code:<30s} [{top_det}]")
        print(f"          e.g. {examples[code]}")

    if args.fail_on_p0 and p0_total > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
