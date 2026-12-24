"""Audit FAILED entries in fyers_expired_manifest.json and optionally mark them retryable.

Read-only by default. Never makes broker API calls.
Usage:
    .venv\\Scripts\\python.exe -m scripts.audit_expired_gaps
    .venv\\Scripts\\python.exe -m scripts.audit_expired_gaps --reset-failed
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from typing import Optional

from config.paths import app_data_path


def audit_expired_gaps(*, reset_failed: bool = False) -> dict:
    mf_path = app_data_path("warehouse", "lake", "_manifests", "fyers_expired_manifest.json")
    if not mf_path.exists():
        return {"status": "MISSING_MANIFEST", "path": str(mf_path)}

    raw = json.loads(mf_path.read_text(encoding="utf-8"))
    entries = raw.get("entries") or {}
    status_counts = Counter()
    failed_keys: list[str] = []
    failed_by_expiry = Counter()

    for k, v in entries.items():
        st = str((v or {}).get("status", "UNKNOWN")).upper()
        status_counts[st] += 1
        if st == "FAILED":
            failed_keys.append(k)
            parts = k.split("|")
            if len(parts) >= 2:
                failed_by_expiry[f"{parts[0]}|{parts[1]}"] += 1

    removed = 0
    if reset_failed and failed_keys:
        for k in failed_keys:
            entries.pop(k, None)
            removed += 1
        raw["entries"] = entries
        tmp = mf_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(raw, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, mf_path)

    return {
        "status": "RESET_FAILED" if (reset_failed and removed) else "AUDIT_ONLY",
        "manifest_path": str(mf_path),
        "counts": dict(status_counts),
        "failed_count": len(failed_keys),
        "failed_by_expiry": dict(failed_by_expiry.most_common(20)),
        "reset_count": removed,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Audit/reset FAILED Fyers expired F&O entries")
    parser.add_argument("--reset-failed", action="store_true", default=False)
    args = parser.parse_args(argv)
    print(json.dumps(audit_expired_gaps(reset_failed=bool(args.reset_failed)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
