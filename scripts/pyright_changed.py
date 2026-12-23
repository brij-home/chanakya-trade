"""
scripts/pyright_changed.py
──────────────────────────
Ratcheted static type-check helper for ChanakyaTrade (Phase 3).

Runs pyright (via `.venv` module or `npx.cmd pyright` fallback) strictly on
explicitly passed Python files (or current `git diff --name-only` files) so new
code enforces typing without flooding legacy modules.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


def _find_pyright_cmd() -> list[str]:
    if shutil.which("pyright"):
        return ["pyright"]
    npx = shutil.which("npx.cmd") or shutil.which("npx")
    if npx:
        return [npx, "--yes", "pyright"]
    raise RuntimeError(
        "pyright not found. Install via `pip install pyright` or ensure Node/npx is available."
    )


def _git_changed_py(repo_root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--name-only", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for line in proc.stdout.splitlines():
        rel = line.strip()
        if rel.endswith(".py") and (repo_root / rel).exists():
            out.append(rel)
    return sorted(set(out))


def main(argv: list[str]) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    targets = [a for a in argv[1:] if a.endswith(".py") and (repo_root / a).exists()]
    if not targets:
        targets = _git_changed_py(repo_root)
    if not targets:
        print("No Python target files to type-check.")
        return 0
    cmd = [*_find_pyright_cmd(), "--level", "error", *targets]
    print(f"Running: {' '.join(cmd)}")
    return subprocess.run(cmd, cwd=str(repo_root), check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
