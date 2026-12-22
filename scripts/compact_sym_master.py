"""Compact Fyers sym_master/*.json files to ZSTD Parquet (non-destructive).

Reads ~/.trading_platform/sym_master/*.json using Polars / PyArrow and writes
ZSTD-compressed Parquet files under ~/.trading_platform/sym_master/parquet/.
Original JSON files remain untouched until downstream readers are switched.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.paths import app_data_path


def compact_sym_master(
    *, sym_dir: Path | None = None, out_dir: Path | None = None
) -> dict[str, dict]:
    import polars as pl

    src_root = sym_dir or app_data_path("sym_master")
    dst_root = out_dir or (src_root / "parquet")
    dst_root.mkdir(parents=True, exist_ok=True)
    report: dict[str, dict] = {}
    if not src_root.exists():
        return report

    for json_path in sorted(src_root.glob("*.json")):
        raw_bytes = json_path.stat().st_size
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            rows = [
                {"symbol": k, **(v if isinstance(v, dict) else {"value": v})}
                for k, v in raw.items()
            ]
        elif isinstance(raw, list):
            rows = [r for r in raw if isinstance(r, dict)]
        else:
            continue
        if not rows:
            continue
        df = pl.DataFrame(rows, infer_schema_length=None)
        pq_path = dst_root / f"{json_path.stem}.parquet"
        df.write_parquet(pq_path, compression="zstd", compression_level=9)
        pq_bytes = pq_path.stat().st_size
        ratio = raw_bytes / max(1, pq_bytes)
        report[json_path.name] = {
            "rows": df.height,
            "json_mb": round(raw_bytes / 1048576, 2),
            "parquet_mb": round(pq_bytes / 1048576, 2),
            "ratio_x": round(ratio, 2),
        }
        print(
            f"{json_path.name:15s} rows={df.height:7d}  "
            f"{raw_bytes / 1048576:6.2f} MB -> {pq_bytes / 1048576:5.2f} MB ({ratio:.1f}x)"
        )
    total_j = sum(v["json_mb"] for v in report.values())
    total_p = sum(v["parquet_mb"] for v in report.values())
    if total_j > 0:
        print(f"TOTAL: {total_j:.2f} MB -> {total_p:.2f} MB ({total_j / max(0.01, total_p):.1f}x)")
    return report


if __name__ == "__main__":
    compact_sym_master()
