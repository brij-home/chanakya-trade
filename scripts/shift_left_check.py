"""
scripts/shift_left_check.py
───────────────────────────
Institutional Shift-Left Quality & Safety Invariant Gateway for ChanakyaTrade.

Enforces zero-defect upfront validation before committing or pushing code:
  Tier 1: Static Code Hygiene (ruff lint + ruff format check)
  Tier 2: Core Safety Invariants (Rule 6 fail-closed OMS, Rule 10/23 pure data provenance,
          Rule 17 alert identity determinism, Rule 21 zero silent exception swallowing)
  Tier 3: Institutional Signal & Execution Pipeline Sanctity
  Tier 4: Full Fast Regression Suite (optional with --full)

Usage:
  python scripts/shift_left_check.py           # Standard Shift-Left gate (< 20s)
  python scripts/shift_left_check.py --fix     # Auto-fix lint & formatting issues upfront
  python scripts/shift_left_check.py --full    # Full pre-push gate including entire test suite
  python scripts/shift_left_check.py --install # Configure git core.hooksPath to .githooks
"""

from __future__ import annotations
import logging

logger = logging.getLogger("scripts.shift_left_check")


import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config.encoding import fix_windows_console

fix_windows_console()


def get_optimal_workers(file_count: int | None = None, max_cap: int = 8) -> int:
    """
    Computes optimal parallel test worker count based on machine topology and workload size.
    Leaves headroom for OS and disk I/O, defaults to 2 in CI environments.
    """
    if os.environ.get("GITHUB_ACTIONS"):
        return 2
    cpu = os.cpu_count() or 2
    machine_cap = max(2, min(cpu - 2, max_cap))
    if file_count is not None and file_count > 0:
        return max(2, min(file_count, machine_cap))
    return machine_cap


def get_python_exe() -> str:
    """Resolve python executable, preferring healthy virtualenv or system python on Windows."""
    venv_win = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
    venv_nix = ROOT_DIR / ".venv" / "bin" / "python"
    if venv_win.exists():
        try:
            res = subprocess.run(
                [str(venv_win), "-m", "ruff", "--version"],
                capture_output=True,
                timeout=5,
            )
            if res.returncode == 0:
                return str(venv_win)
        except Exception:
            pass
    if venv_nix.exists():
        return str(venv_nix)
    # If running on Windows, look for functional py -3.13 / py -3.12
    if sys.platform == "win32":
        import shutil

        if shutil.which("py"):
            for py_tag in ["-3.13", "-3.12"]:
                try:
                    res = subprocess.run(
                        ["py", py_tag, "-c", "import sys; print(sys.executable)"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if res.returncode == 0 and res.stdout.strip():
                        return res.stdout.strip()
                except Exception:
                    pass
    return sys.executable


def run_command(
    title: str,
    cmd_args: list[str],
    cwd: Path = ROOT_DIR,
    allow_failure: bool = False,
    timeout: float | None = 600.0,
    stream: bool = False,
    env_overrides: dict[str, str] | None = None,
) -> tuple[bool, float, str]:
    """Runs a command with optional real-time streaming, safety timeout, and returns (success, duration_seconds, output)."""
    print(f"\n[RUNNING] {title} ...", flush=True)
    start = time.perf_counter()
    lines: list[str] = []

    proc_env = None
    if env_overrides:
        proc_env = os.environ.copy()
        proc_env.update(env_overrides)

    try:
        proc = subprocess.Popen(
            cmd_args,
            cwd=str(cwd),
            env=proc_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

        def _reader() -> None:
            if proc.stdout:
                for line in iter(proc.stdout.readline, ""):
                    lines.append(line)
                    stripped = line.rstrip()
                    if stream and stripped:
                        print(f"   {stripped}", flush=True)
                proc.stdout.close()

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()
        reader_thread.join(timeout=timeout)

        if reader_thread.is_alive():
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                else:
                    proc.kill()
                proc.wait(timeout=5)
            except Exception as exc_kill:
                logger.debug(f"[shift_left_check] Process tree cleanup note: {exc_kill}")
            duration = time.perf_counter() - start
            print(f"  ❌ TIMEOUT ({duration:.2f}s exceeded {timeout}s limit): {title}", flush=True)
            return (
                False,
                duration,
                "".join(lines) + f"\n[ERROR] Command timed out after {timeout} seconds.",
            )

        try:
            returncode = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            returncode = 1

    except Exception as exc:
        duration = time.perf_counter() - start
        print(f"  ❌ ERROR ({duration:.2f}s): {title} ({exc})", flush=True)
        return False, duration, str(exc)

    duration = time.perf_counter() - start
    output = "".join(lines).strip()

    if returncode == 0:
        print(f"  ✅ PASS ({duration:.2f}s): {title}", flush=True)
        return True, duration, output
    else:
        if allow_failure:
            print(f"  ⚠️ WARN ({duration:.2f}s): {title}", flush=True)
            return True, duration, output
        print(f"  ❌ FAIL ({duration:.2f}s): {title}", flush=True)
        if not stream and output:
            for line in output.splitlines()[-25:]:
                print(f"     | {line}", flush=True)
        return False, duration, output


def install_hooks() -> bool:
    """Installs local git pre-commit and pre-push hooks targeting shift_left_check.py."""
    githooks_dir = ROOT_DIR / ".githooks"
    githooks_dir.mkdir(exist_ok=True)
    pre_commit_hook = githooks_dir / "pre-commit"
    pre_push_hook = githooks_dir / "pre-push"

    hook_script = """#!/bin/sh
# ChanakyaTrade Shift-Left Institutional Pre-Commit Gate
echo "🛡️  Running ChanakyaTrade Shift-Left Pre-Commit Gate..."

if [ -f ".venv/Scripts/python.exe" ] && .venv/Scripts/python.exe -m ruff --version >/dev/null 2>&1; then
    PYTHON_BIN=".venv/Scripts/python.exe"
elif command -v py >/dev/null 2>&1; then
    PYTHON_BIN="$(py -3.13 -c 'import sys; print(sys.executable)' 2>/dev/null || py -3.12 -c 'import sys; print(sys.executable)' 2>/dev/null || echo python)"
elif [ -f ".venv/bin/python" ]; then
    PYTHON_BIN=".venv/bin/python"
else
    PYTHON_BIN="python"
fi

"$PYTHON_BIN" scripts/shift_left_check.py
if [ $? -ne 0 ]; then
    echo "❌ Pre-commit check failed! Fix issues before committing or run: $PYTHON_BIN scripts/shift_left_check.py --fix"
    exit 1
fi
echo "✅ Shift-Left validation passed!"
exit 0
"""
    pre_commit_hook.write_text(hook_script, encoding="utf-8")

    pre_push_script = """#!/bin/sh
# ChanakyaTrade Shift-Left Institutional Pre-Push Parity Gate
echo "🛡️  Running ChanakyaTrade Shift-Left Pre-Push Parity Gate..."

if [ "$SKIP_PRE_PUSH" = "1" ] || [ "$FAST_PUSH" = "1" ]; then
    echo "⚡ FAST_PUSH/SKIP_PRE_PUSH detected — skipping pre-push gate."
    exit 0
fi

# Optimization: Skip pre-push if current tree was already verified by shift_left_check during pre-commit
CURRENT_TREE=$(git rev-parse "HEAD^{tree}" 2>/dev/null || git rev-parse "HEAD:" 2>/dev/null)
GIT_DIR=$(git rev-parse --git-dir 2>/dev/null || echo ".git")
if [ -f "$GIT_DIR/shift_left_verified_tree" ]; then
    VERIFIED_TREE=$(cat "$GIT_DIR/shift_left_verified_tree" 2>/dev/null)
    if [ -n "$CURRENT_TREE" ] && [ "$CURRENT_TREE" = "$VERIFIED_TREE" ]; then
        echo "⚡ Git tree ($CURRENT_TREE) was already verified by Shift-Left Gate — skipping redundant pre-push run."
        exit 0
    fi
fi

if [ -f ".venv/Scripts/python.exe" ] && .venv/Scripts/python.exe -m ruff --version >/dev/null 2>&1; then
    PYTHON_BIN=".venv/Scripts/python.exe"
elif command -v py >/dev/null 2>&1; then
    PYTHON_BIN="$(py -3.13 -c 'import sys; print(sys.executable)' 2>/dev/null || py -3.12 -c 'import sys; print(sys.executable)' 2>/dev/null || echo python)"
elif [ -f ".venv/bin/python" ]; then
    PYTHON_BIN=".venv/bin/python"
else
    PYTHON_BIN="python"
fi

"$PYTHON_BIN" scripts/shift_left_check.py
if [ $? -ne 0 ]; then
    echo "❌ Pre-push gate failed! Regression detected before push. Fix before pushing (or git push --no-verify if emergency)."
    exit 1
fi
echo "✅ Pre-push verification passed."
exit 0
"""
    pre_push_hook.write_text(pre_push_script, encoding="utf-8")

    try:
        import stat

        pre_commit_hook.chmod(pre_commit_hook.stat().st_mode | stat.S_IEXEC)
        pre_push_hook.chmod(pre_push_hook.stat().st_mode | stat.S_IEXEC)
    except Exception as e_suppressed:
        logger.debug(f"[scripts.shift_left_check] Non-fatal exception suppressed: {e_suppressed}")

    # Configure git
    res = subprocess.run(
        ["git", "config", "core.hooksPath", ".githooks"],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        print("✅ Configured git core.hooksPath -> .githooks (pre-commit & pre-push)")
        return True
    else:
        print(f"❌ Failed to configure git hooks: {res.stderr}")
        return False


_TOP_LEVEL_PACKAGE_PREFIXES: tuple[str, ...] = (
    "agent.",
    "analysis.",
    "app.",
    "bot.",
    "brokers.",
    "config.",
    "engine.",
    "market.",
    "scripts.",
    "ui.",
    "web.",
)

_TIMEZONE_SCOPED_PREFIXES: tuple[str, ...] = (
    "agent/",
    "analysis/",
    "app/",
    "bot/",
    "brokers/",
    "engine/",
    "market/",
    "web/",
    "tests/",
)

_NAIVE_DATETIME_NOW_RE = re.compile(r"\bdatetime\.now\(\s*\)")
_DATETIME_UTCNOW_RE = re.compile(r"\bdatetime\.utcnow\(")


def get_changed_files() -> tuple[list[str], str]:
    """Return `(changed_paths, diff_scope)` prioritizing staged -> working tree -> last commit."""
    res_cached = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
    )
    changed_files = [
        f.strip().replace("\\", "/") for f in res_cached.stdout.splitlines() if f.strip()
    ]
    if changed_files:
        return changed_files, "cached"

    res_work = subprocess.run(
        ["git", "diff", "--name-only", "HEAD"],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
    )
    changed_files = [
        f.strip().replace("\\", "/") for f in res_work.stdout.splitlines() if f.strip()
    ]
    if changed_files:
        return changed_files, "head"

    res_last = subprocess.run(
        ["git", "diff", "--name-only", "HEAD~1", "HEAD"],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
    )
    changed_files = [
        f.strip().replace("\\", "/") for f in res_last.stdout.splitlines() if f.strip()
    ]
    return changed_files, "last_commit"


_REVERSE_INDEX_MEM_CACHE: dict[
    Path, tuple[tuple[tuple[str, int, int], ...], dict[str, set[str]]]
] = {}


def _extract_test_file_refs(tf: Path) -> set[str]:
    """Parse a single test file AST and extract imported/patched top-level package refs."""
    src = tf.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(tf))
    referenced_mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                referenced_mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            referenced_mods.add(node.module)
            for alias in node.names:
                if alias.name != "*":
                    referenced_mods.add(f"{node.module}.{alias.name}")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.startswith(_TOP_LEVEL_PACKAGE_PREFIXES)
        ):
            parts = node.value.split(".")
            if len(parts) >= 2:
                referenced_mods.add(".".join(parts[:2]))
                if len(parts) >= 3:
                    referenced_mods.add(".".join(parts[:3]))
    return referenced_mods


def _resolve_rev_index_cache_path(base_dir: Path) -> Path | None:
    if base_dir.resolve() != (ROOT_DIR / "tests").resolve():
        return None
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        gd = Path(res.stdout.strip())
        if not gd.is_absolute():
            gd = (ROOT_DIR / gd).resolve()
        return gd / "shift_left_rev_index.json"
    except Exception:
        return None


def build_test_reverse_import_index(tests_dir: Path | None = None) -> dict[str, set[str]]:
    """Build dotted-module -> set[relative test path] index via AST imports and patch strings."""
    base_dir = tests_dir or (ROOT_DIR / "tests")
    rev_index: dict[str, set[str]] = {}
    if not base_dir.exists():
        return rev_index

    test_files = sorted(base_dir.glob("test_*.py"))
    sig: list[tuple[str, int, int]] = []
    file_stats: dict[str, tuple[Path, int, int]] = {}
    for tf in test_files:
        try:
            st = tf.stat()
            sig.append((tf.name, st.st_mtime_ns, st.st_size))
            file_stats[tf.name] = (tf, st.st_mtime_ns, st.st_size)
        except OSError as e_stat:
            logger.debug(f"[shift_left_check] Stat skipped for {tf.name}: {e_stat}")

    resolved_base = base_dir.resolve()
    sig_tuple = tuple(sig)
    mem_entry = _REVERSE_INDEX_MEM_CACHE.get(resolved_base)
    if mem_entry is not None and mem_entry[0] == sig_tuple:
        return {k: set(v) for k, v in mem_entry[1].items()}

    cache_path = _resolve_rev_index_cache_path(base_dir)
    disk_entries: dict[str, dict[str, object]] = {}
    disk_dirty = False
    if cache_path is not None and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                disk_entries = raw
        except Exception as e_disk:
            logger.debug(f"[shift_left_check] Ignoring unreadable rev-index cache: {e_disk}")

    new_disk_entries: dict[str, dict[str, object]] = {}
    for name, (tf, mtime_ns, size) in file_stats.items():
        try:
            rel_test = tf.relative_to(ROOT_DIR).as_posix()
        except ValueError:
            rel_test = f"tests/{name}"

        cached_file = disk_entries.get(name)
        if (
            isinstance(cached_file, dict)
            and cached_file.get("mtime_ns") == mtime_ns
            and cached_file.get("size") == size
            and isinstance(cached_file.get("mods"), list)
        ):
            referenced_mods = set(cached_file["mods"])
            new_disk_entries[name] = cached_file
        else:
            try:
                referenced_mods = _extract_test_file_refs(tf)
            except Exception as e_ast:
                logger.debug(f"[shift_left_check] AST parse skipped for {tf.name}: {e_ast}")
                continue
            disk_dirty = True
            new_disk_entries[name] = {
                "mtime_ns": mtime_ns,
                "size": size,
                "mods": sorted(referenced_mods),
            }

        for mod in referenced_mods:
            rev_index.setdefault(mod, set()).add(rel_test)

    if cache_path is not None and (disk_dirty or len(new_disk_entries) != len(disk_entries)):
        try:
            cache_path.write_text(json.dumps(new_disk_entries), encoding="utf-8")
        except Exception as e_save:
            logger.debug(f"[shift_left_check] Rev-index cache write skipped: {e_save}")

    _REVERSE_INDEX_MEM_CACHE[resolved_base] = (sig_tuple, {k: set(v) for k, v in rev_index.items()})
    return rev_index


def check_changed_diff_hygiene(
    changed_files: list[str] | None = None,
    diff_scope: str = "cached",
) -> tuple[bool, list[str]]:
    """Reject newly added timezone-naive `datetime.now()` / `datetime.utcnow()` in guarded paths."""
    if diff_scope == "cached":
        diff_cmd = ["git", "diff", "--cached", "-U0", "--", "*.py"]
    elif diff_scope == "head":
        diff_cmd = ["git", "diff", "HEAD", "-U0", "--", "*.py"]
    else:
        return True, []

    res = subprocess.run(
        diff_cmd,
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0 or not res.stdout:
        return True, []

    violations: list[str] = []
    curr_file = ""
    curr_lineno = 0
    for raw_line in res.stdout.splitlines():
        if raw_line.startswith("+++ b/"):
            curr_file = raw_line[6:].strip().replace("\\", "/")
            curr_lineno = 0
        elif raw_line.startswith("@@ "):
            m_hunk = re.search(r"\+(\d+)", raw_line)
            curr_lineno = int(m_hunk.group(1)) if m_hunk else 0
        elif raw_line.startswith("+") and not raw_line.startswith("+++"):
            added = raw_line[1:]
            if curr_file.startswith(_TIMEZONE_SCOPED_PREFIXES) and "# noqa: DTZ" not in added:
                stripped = added.lstrip()
                if not stripped.startswith(("#", '"""', "'''")):
                    # Mask string literals so error messages/docs mentioning `datetime.now()` do not false-positive
                    code_only = re.sub(
                        r'(?:"[^"\\]*(?:\\.[^"\\]*)*"|\'[^\'\\]*(?:\\.[^\'\\]*)*\')', '""', added
                    )
                    if _DATETIME_UTCNOW_RE.search(code_only):
                        violations.append(
                            f"{curr_file}:{curr_lineno}: deprecated naive `datetime.utcnow()` (use `datetime.now(timezone.utc)` or `datetime.now(IST)`)"
                        )
                    elif _NAIVE_DATETIME_NOW_RE.search(code_only) and (
                        ".replace(tzinfo=" not in code_only and ".astimezone(" not in code_only
                    ):
                        violations.append(
                            f"{curr_file}:{curr_lineno}: timezone-naive `datetime.now()` breaks on UTC CI runners (use `datetime.now(IST)`)"
                        )
            curr_lineno += 1

    return len(violations) == 0, violations


def check_frontend_if_changed(changed_files: list[str]) -> list[tuple[str, bool, float]]:
    """Run macos-app React hook audit, typecheck, and Vitest suite if frontend files changed."""
    fe_changed = [f for f in changed_files if f.startswith("macos-app/")]
    if not fe_changed:
        return []

    fe_dir = ROOT_DIR / "macos-app"
    if not (fe_dir / "package.json").exists():
        return []
    if not (fe_dir / "node_modules").exists():
        print(
            "\n[INFO] Frontend files modified, but macos-app/node_modules missing — skipping local frontend gate.",
            flush=True,
        )
        return []

    npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm_bin:
        print("\n[INFO] npm not found on PATH — skipping local frontend gate.", flush=True)
        return []

    fe_results: list[tuple[str, bool, float]] = []
    for label, script_name in (
        ("Frontend Hook AST Audit", "lint:hooks"),
        ("Frontend TypeScript Typecheck", "typecheck"),
        ("Frontend Vitest Suite", "test"),
    ):
        ok, dur, _ = run_command(
            f"Tier 1.5: {label}",
            [npm_bin, "run", script_name],
            cwd=fe_dir,
            timeout=180.0,
        )
        fe_results.append((label, ok, dur))
        if not ok:
            break
    return fe_results


def check_pyright_if_available(
    py_exe: str, changed_files: list[str]
) -> tuple[str, bool, float] | None:
    """Optionally run pyright on modified Python files if installed locally."""
    py_targets = [
        f
        for f in changed_files
        if f.endswith(".py") and f.startswith(_TIMEZONE_SCOPED_PREFIXES) and (ROOT_DIR / f).exists()
    ]
    if not py_targets:
        return None

    pyright_cmd: list[str] | None = None
    exe_path = shutil.which("pyright")
    if exe_path:
        pyright_cmd = [exe_path]
    else:
        probe = subprocess.run(
            [py_exe, "-m", "pyright", "--version"],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            pyright_cmd = [py_exe, "-m", "pyright"]

    if not pyright_cmd:
        return None

    ok, dur, _ = run_command(
        f"Tier 1.3: Pyright Scoped Check ({len(py_targets)} files)",
        [*pyright_cmd, *py_targets],
        timeout=60.0,
    )
    return ("Pyright Scoped Check", ok, dur)


def get_affected_test_suites(
    already_covered: set[str],
    changed_files: list[str] | None = None,
) -> list[tuple[str, str]]:
    """
    Dynamically identifies test suites impacted by currently staged or modified files.
    Combines direct test edits, stem matching, curated domain mappings, and AST reverse-imports.
    """
    if changed_files is None:
        changed_files, _ = get_changed_files()

    rev_index = (
        build_test_reverse_import_index() if any(f.endswith(".py") for f in changed_files) else {}
    )

    impacted: list[str] = []

    for path_str in changed_files:
        p = Path(path_str)
        # 1. Direct test file modification
        if (
            p.parts
            and p.parts[0] == "tests"
            and p.name.startswith("test_")
            and p.name.endswith(".py")
        ):
            rel_test = str(p).replace("\\", "/")
            if (ROOT_DIR / rel_test).exists():
                impacted.append(rel_test)

        # 2. Direct stem match in tests/
        stem = p.stem
        candidate = f"tests/test_{stem}.py"
        if (ROOT_DIR / candidate).exists():
            impacted.append(candidate)

        # 3. Reverse AST import / mock-patch lookup for Python source modules
        if path_str.endswith(".py") and not path_str.startswith("tests/"):
            mod_name = ".".join(p.with_suffix("").parts)
            if mod_name in rev_index:
                impacted.extend(sorted(rev_index[mod_name]))

        # 4. Known domain mappings
        if "alert_model" in stem or "auto_alert_engine" in stem or "interception_engine" in stem:
            for extra in [
                "tests/test_interception_engine.py",
                "tests/test_trap_and_conflict_controls.py",
                "tests/test_holistic_signals_rca.py",
                "tests/test_alert_calibration_and_enhancements.py",
            ]:
                if (ROOT_DIR / extra).exists():
                    impacted.append(extra)

        if "ws_subscription_manager" in stem:
            candidate = "tests/test_ws_subscription_manager.py"
            if (ROOT_DIR / candidate).exists():
                impacted.append(candidate)

        if "eod_report_generator" in stem or stem == "paths":
            candidate = "tests/test_eod_report_generator.py"
            if (ROOT_DIR / candidate).exists():
                impacted.append(candidate)

        if "nightly_chain" in stem or "mover_autopsy" in stem:
            candidate = "tests/test_nightly_chain.py"
            if (ROOT_DIR / candidate).exists():
                impacted.append(candidate)

        if "index_micro_scalp" in stem:
            candidate = "tests/test_index_micro_scalp_and_reversals.py"
            if (ROOT_DIR / candidate).exists():
                impacted.append(candidate)

    # Deduplicate and remove already covered suites
    unique_impacted: list[tuple[str, str]] = []
    seen = set()
    norm_covered = {c.replace("\\", "/") for c in already_covered}
    for t in impacted:
        norm = t.replace("\\", "/")
        if norm not in norm_covered and norm not in seen and (ROOT_DIR / norm).exists():
            seen.add(norm)
            unique_impacted.append((f"Tier 3.5: Impacted Suite ({Path(norm).name})", norm))

    return unique_impacted


def main() -> int:
    parser = argparse.ArgumentParser(
        description="ChanakyaTrade Shift-Left Institutional Quality & Safety Gateway"
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Auto-fix formatting and lint issues upfront with ruff",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Run full regression test suite in addition to invariant suites",
    )
    parser.add_argument(
        "--invariants-only",
        action="store_true",
        help="Run only Tier 2 institutional invariants suites",
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="Install git pre-commit hook in repository",
    )
    parser.add_argument(
        "--workers",
        "-n",
        type=int,
        default=None,
        help="Number of parallel pytest workers (default: auto-detected optimal)",
    )
    args = parser.parse_args()

    if args.install:
        return 0 if install_hooks() else 1

    py_exe = get_python_exe()
    workers = args.workers if args.workers and args.workers > 0 else get_optimal_workers()
    total_start = time.perf_counter()

    print("=" * 65)
    print("🛡️  CHANAKYATRADE SHIFT-LEFT INSTITUTIONAL QUALITY GATE")
    print(f"   Python:  {py_exe}")
    print(f"   Root:    {ROOT_DIR}")
    print(f"   Workers: {workers} parallel execution workers")
    print("=" * 65)

    if args.fix:
        print("\n[*] Auto-fixing code with ruff format & check --fix ...", flush=True)
        subprocess.run([py_exe, "-m", "ruff", "format", "."], cwd=str(ROOT_DIR))
        subprocess.run([py_exe, "-m", "ruff", "check", "--fix", "."], cwd=str(ROOT_DIR))
        print("[v] Auto-fix completed.", flush=True)

    results: list[tuple[str, bool, float]] = []

    # ── Tier 1: Static Hygiene & Linters ──────────────────────────────────────
    ok, dur, _ = run_command(
        "Tier 1: Ruff Lint Check",
        [py_exe, "-m", "ruff", "check", "."],
    )
    results.append(("Ruff Lint Check", ok, dur))
    if not ok:
        print(
            "\n💡 Hint: Run `python scripts/shift_left_check.py --fix` to auto-heal fixable lint errors."
        )
        return 1

    ok, dur, _ = run_command(
        "Tier 1: Ruff Format Check",
        [py_exe, "-m", "ruff", "format", "--check", "."],
    )
    results.append(("Ruff Format Check", ok, dur))
    if not ok:
        print("\n💡 Hint: Run `python scripts/shift_left_check.py --fix` to auto-format files.")
        return 1

    # ── Tier 2 & 3 Test Suites Definition ────────────────────────────────────
    invariant_suites = [
        (
            "Verified Market Safety Contracts",
            "tests/test_verified_market_safety.py",
        ),
        (
            "Operational Mode Authenticity & Server Authority",
            "tests/test_modes.py",
        ),
        (
            "Preflight Mode Truth & Safe Defaults",
            "tests/test_preflight_mode_truth.py",
        ),
        (
            "CSRF, Session & Web Security Invariants",
            "tests/test_csrf_and_security.py",
        ),
        (
            "Central Risk Limits & Notional Evaluation",
            "tests/test_risk_limits.py",
        ),
        (
            "Pretrade Fail-Closed Verification",
            "tests/test_pretrade_fail_closed.py",
        ),
        (
            "Alert Identity & Deduplication Invariants (Rule 17)",
            "tests/test_alert_identity_invariants.py",
        ),
        (
            "Zero Silent Swallowing & Observability Invariants (Rule 21)",
            "tests/test_observability_invariants.py",
        ),
        (
            "Pure Data Provenance & Zero Dummy Fallbacks (Rules 10, 23)",
            "tests/test_data_integrity_audit.py",
        ),
        (
            "Fail-Closed Order Execution & OMS Safety Boundary (Rule 6)",
            "tests/test_order_lifecycle.py",
        ),
        (
            "Live OMS Paper/Live Double-Submit Protection",
            "tests/test_live_oms_p3b.py",
        ),
        (
            "Order Gate Ordering & Unknown Freeze Recovery",
            "tests/test_order_gate_ordering.py",
        ),
        (
            "Reconciliation Contract Truthfulness",
            "tests/test_reconciliation_contract.py",
        ),
        (
            "Tool Permission Gate Enforcement",
            "tests/test_tool_permissions.py",
        ),
        (
            "Telegram Authorization & Emergency Flatten Gate",
            "tests/test_telegram_authorization.py",
        ),
        (
            "Sessions, CSRF & Postback Invariants",
            "tests/test_sessions_csrf_and_postbacks.py",
        ),
        (
            "OAuth Callback Hardening Invariants",
            "tests/test_oauth_callback_hardening.py",
        ),
        (
            "P1 & P2 Security, Broker & Execution Invariants (2026-11-03)",
            "tests/test_p1_p2_fixes_regression.py",
        ),
    ]
    invariant_files = [f for _, f in invariant_suites]

    pipeline_suites = [
        (
            "Alert Quality & Realtime Feed Verification",
            "tests/test_alert_quality_and_realtime_feed.py",
        ),
        (
            "Early Warning Interception & Proximity Promotion",
            "tests/test_interception_engine.py",
        ),
        (
            "Opposing Mutual Exclusion & Conflicting Ignition Gates",
            "tests/test_trap_and_conflict_controls.py",
        ),
        (
            "Holistic Signals RCA & Multi-Milestone Trailing",
            "tests/test_holistic_signals_rca.py",
        ),
        (
            "Hedged Spread & Sector Concurrency Limits",
            "tests/test_hedged_spread_and_concurrency.py",
        ),
        (
            "Index Adaptive Regime & Tiger Stalking Filter",
            "tests/test_index_adaptive_regime.py",
        ),
        (
            "Signal Data Integrity & Diffusion Calibration",
            "tests/test_signal_data_integrity.py",
        ),
        (
            "Signal Quality & Institutional Recommendations",
            "tests/test_signal_quality_recommendations.py",
        ),
    ]

    changed_files, diff_scope = get_changed_files()

    t_diff = time.perf_counter()
    diff_ok, diff_violations = check_changed_diff_hygiene(changed_files, diff_scope=diff_scope)
    diff_dur = time.perf_counter() - t_diff
    results.append(("Tier 1.2: Diff TZ Hygiene Guard", diff_ok, diff_dur))
    if not diff_ok:
        print("\n❌ Tier 1.2: Diff TZ Hygiene Guard failed:")
        for v in diff_violations:
            print(f"   • {v}")
        return 1
    print(f"  ✅ PASS ({diff_dur:.2f}s): Tier 1.2: Diff TZ Hygiene Guard")

    pyright_res = check_pyright_if_available(py_exe, changed_files)
    if pyright_res is not None:
        results.append(pyright_res)
        if not pyright_res[1]:
            return 1

    fe_results = check_frontend_if_changed(changed_files)
    if fe_results:
        results.extend(fe_results)
        if any(not ok_fe for _, ok_fe, _ in fe_results):
            return 1

    ci_test_env = {
        "KEYRING_DISABLE": "1",
        "PYTHONKEYRING_BACKEND": "keyring.backends.null.Keyring",
        "CHANAKYA_TESTING": "1",
    }

    covered_files = set(invariant_files) | {f for _, f in pipeline_suites}
    affected_suites = get_affected_test_suites(covered_files, changed_files=changed_files)
    affected_files = [f for _, f in affected_suites]

    if args.invariants_only:
        worker_count = (
            args.workers
            if args.workers and args.workers > 0
            else get_optimal_workers(len(invariant_files))
        )
        print(f"\n[INFO] Running Tier 2 Invariants with {worker_count} parallel workers:")
        for title, f in invariant_suites:
            print(f"   • {title} ({f})")

        ok, dur, _ = run_command(
            f"Tier 2: Core Safety Invariants ({len(invariant_suites)} suites, {worker_count}w)",
            [
                py_exe,
                "-m",
                "pytest",
                *invariant_files,
                "-n",
                str(worker_count),
                "--dist",
                "loadscope",
                "--maxfail=15",
                "-q",
                "--tb=line",
            ],
            timeout=300.0,
            stream=True,
            env_overrides=ci_test_env,
        )
        results.append(("Tier 2: Core Safety Invariants", ok, dur))
        if not ok:
            return 1

    elif not args.full:
        # ── Unified Shift-Left Pre-Commit Gate (Tier 2 + Tier 3 + Tier 3.5) ───────
        all_test_files = invariant_files + [f for _, f in pipeline_suites] + affected_files
        worker_count = (
            args.workers
            if args.workers and args.workers > 0
            else get_optimal_workers(len(all_test_files))
        )

        print(
            f"\n[INFO] Running Unified Shift-Left Test Gate with {worker_count} parallel workers ({len(all_test_files)} suites):"
        )
        print(f"   • Tier 2 Invariants ({len(invariant_suites)} suites):")
        for title, f in invariant_suites:
            print(f"     - {title} ({f})")
        print(f"   • Tier 3 Core Pipelines ({len(pipeline_suites)} suites):")
        for title, f in pipeline_suites:
            print(f"     - {title} ({f})")
        if affected_suites:
            print(f"   • Tier 3.5 Git-Impacted ({len(affected_suites)} suites):")
            for title, f in affected_suites:
                print(f"     - {title} ({f})")

        extra_msg = f" + {len(affected_files)} impacted" if affected_files else ""
        ok, dur, _ = run_command(
            f"Unified Shift-Left Gate ({len(invariant_suites) + len(pipeline_suites)} suites{extra_msg}, {worker_count}w)",
            [
                py_exe,
                "-m",
                "pytest",
                *all_test_files,
                "-n",
                str(worker_count),
                "--dist",
                "loadscope",
                "-o",
                "faulthandler_timeout=45",
                "--maxfail=15",
                "-q",
                "--tb=line",
            ],
            timeout=min(600.0, max(300.0, float(len(all_test_files)) * 1.5)),
            stream=True,
            env_overrides=ci_test_env,
        )
        results.append(("Unified Shift-Left Test Gate", ok, dur))
        if not ok:
            return 1
    else:
        # ── Tier 4: Full Fast Regression Suite (Pre-Push / CI) ───────────────
        worker_count = args.workers if args.workers and args.workers > 0 else get_optimal_workers()
        ok, dur, _ = run_command(
            f"Tier 4: Full Fast Regression Suite ({worker_count} workers)",
            [
                py_exe,
                "-m",
                "pytest",
                "-m",
                "not network and not slow",
                "-n",
                str(worker_count),
                "--dist",
                "loadscope",
                "--maxfail=15",
                "-q",
                "--tb=short",
            ],
            timeout=360.0,
            stream=True,
            env_overrides=ci_test_env,
        )
        results.append(("Tier 4: Full Fast Regression Suite", ok, dur))
        if not ok:
            return 1

    total_duration = time.perf_counter() - total_start
    print("\n" + "=" * 65)
    print(f"🏆 SHIFT-LEFT GATE PASSED ALL {len(results)} CHECKS IN {total_duration:.2f}s!")
    print("=" * 65)
    for name, success, dur in results:
        status_icon = "✅" if success else "❌"
        print(f"  {status_icon} {name:<55} {dur:>6.2f}s")
    print("=" * 65)

    # Record verified tree hash so pre-push can avoid redundant re-run of same commit
    try:
        git_dir_out = subprocess.check_output(
            ["git", "rev-parse", "--git-dir"],
            cwd=str(ROOT_DIR),
            text=True,
        ).strip()
        git_dir = Path(git_dir_out)
        if not git_dir.is_absolute():
            git_dir = (ROOT_DIR / git_dir).resolve()
        tree_hash = subprocess.check_output(
            ["git", "write-tree"],
            cwd=str(ROOT_DIR),
            text=True,
        ).strip()
        (git_dir / "shift_left_verified_tree").write_text(tree_hash, encoding="utf-8")
    except Exception as e_tree:
        logger.debug(f"[shift_left_check] Non-fatal exception recording verified tree: {e_tree}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
