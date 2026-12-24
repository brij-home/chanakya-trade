"""Safe retention pruner for DATA_ROOT/backups/snap-* snapshots (dry-run by default).

Usage:
    .venv\\Scripts\\python.exe -m scripts.prune_backups
    .venv\\Scripts\\python.exe -m scripts.prune_backups --keep 2 --apply
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Optional

from config.paths import app_data_path


def _dir_size_bytes(path: Path) -> int:
    if path.is_file():
        return int(path.stat().st_size)
    return sum(int(f.stat().st_size) for f in path.rglob("*") if f.is_file())


def prune_backup_snapshots(*, keep: int = 2, apply: bool = False) -> dict:
    bdir = app_data_path("backups")
    if not bdir.exists():
        return {"status": "NO_BACKUPS_DIR", "path": str(bdir)}

    snaps = sorted(
        (p for p in bdir.iterdir() if p.is_dir() and p.name.startswith("snap-")),
        key=lambda p: p.name,
        reverse=True,
    )
    keep_n = max(1, int(keep))
    kept = snaps[:keep_n]
    to_remove = snaps[keep_n:]
    reclaim_bytes = sum(_dir_size_bytes(p) for p in to_remove)

    if apply:
        for p in to_remove:
            shutil.rmtree(p)

    return {
        "status": "APPLIED" if apply else "DRY_RUN",
        "backups_dir": str(bdir),
        "keep": keep_n,
        "kept_snapshots": [p.name for p in kept],
        "remove_snapshots": [p.name for p in to_remove],
        "reclaim_mb": round(reclaim_bytes / (1024 * 1024), 2),
        "removed_count": len(to_remove) if apply else 0,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Prune old DATA_ROOT/backups/snap-* directories")
    parser.add_argument("--keep", type=int, default=2, help="Number of newest snapshots to keep")
    parser.add_argument("--apply", action="store_true", default=False)
    args = parser.parse_args(argv)
    print(json.dumps(prune_backup_snapshots(keep=args.keep, apply=bool(args.apply)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
