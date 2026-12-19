"""Shared filesystem paths for ChanakyaTrade runtime data."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

_BOOLEAN_ENV_SENTINELS = {"0", "1", "true", "false", "yes", "no", "on", "off"}
CANONICAL_DATA_ROOT_ENV_VARS = ("TRADING_PLATFORM_DATA", "TRADING_PLATFORM_HOME")
DEFAULT_APP_DATA_DIR = Path.home() / ".trading_platform"
SHADOW_OP_DB_NAMES = (
    "oms.db",
    "platform.db",
    "orders.db",
    "chanakya_ledger.db",
    "risk_limits.db",
    "telemetry.db",
    "market_data.db",
    "users.db",
    "audit.db",
    "alerts.db",
    "risk_state.db",
    "incubation_pipeline.db",
)


def app_data_dir() -> Path:
    """
    Return the writable app data directory (single canonical DATA_ROOT).

    Defaults to ~/.trading_platform for desktop/CLI compatibility. Tests,
    CI, and containers can override this with TRADING_PLATFORM_DATA or TRADING_PLATFORM_HOME.
    """
    for env_name in CANONICAL_DATA_ROOT_ENV_VARS:
        raw = os.environ.get(env_name)
        if raw is None:
            continue
        cleaned = raw.strip()
        if cleaned and cleaned.lower() not in _BOOLEAN_ENV_SENTINELS:
            return Path(cleaned).expanduser()
    return DEFAULT_APP_DATA_DIR


def app_data_path(*parts: str) -> Path:
    """Return a path inside the writable app data directory."""
    return app_data_dir().joinpath(*parts)


def detect_shadow_data_roots(repo_root: Optional[Path] = None) -> list[dict[str, str]]:
    """Detect shadow operational SQLite databases outside the single canonical DATA_ROOT."""
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parent.parent
    canonical_dir = app_data_dir().resolve()
    data_dir = root / "data"
    shadows: list[dict[str, str]] = []
    if not data_dir.exists():
        return shadows
    for db_name in SHADOW_OP_DB_NAMES:
        candidate = data_dir / db_name
        if candidate.exists() and candidate.resolve().parent != canonical_dir:
            shadows.append(
                {
                    "name": db_name,
                    "path": str(candidate),
                    "canonical_target": str(canonical_dir / db_name),
                    "size_bytes": str(candidate.stat().st_size),
                }
            )
    return shadows


def assert_single_data_root(
    repo_root: Optional[Path] = None,
    *,
    raise_on_shadow: bool = True,
) -> dict[str, Any]:
    """Verify operational DBs reside exclusively under DATA_ROOT rather than shadow repo/data paths."""
    shadows = detect_shadow_data_roots(repo_root=repo_root)
    result: dict[str, Any] = {
        "canonical_root": str(app_data_dir()),
        "shadows": shadows,
        "ok": len(shadows) == 0,
    }
    if shadows and raise_on_shadow:
        paths = ", ".join(s["path"] for s in shadows)
        raise RuntimeError(
            f"Shadow operational databases detected outside canonical DATA_ROOT ({app_data_dir()}): {paths}"
        )
    return result


def pdf_output_dir() -> Path:
    """Return the directory used for primary PDF downloads/exports."""
    override = os.environ.get("TRADING_PLATFORM_PDF_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Desktop"
