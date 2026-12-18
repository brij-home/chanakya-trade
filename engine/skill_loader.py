"""
engine/skill_loader.py
──────────────────────
Auto-discovery of external skill plugins (#187).

Drop a Python file in the `skills/` directory at the project root (or in
~/.trading_platform/skills/ for user-level skills) and it will be auto-loaded
and registered in the ToolRegistry at startup.

Convention: each skill file must export a top-level `SKILL` dict:

    SKILL = {
        "name":        "my_custom_tool",         # tool name (snake_case)
        "description": "One-line what this does",
        "parameters":  {                          # JSON Schema
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "NSE ticker"}
            },
            "required": ["symbol"],
        },
        "fn": my_function,                        # callable
        # Optional flags
        "is_read_only": True,
        "is_destructive": False,
    }

All other module-level code is executed when the file is imported (use sparingly).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Optional

# ── Search paths ────────────────────────────────���─────────────

from config.paths import app_data_path

_PROJECT_SKILLS_DIR = Path(__file__).parent.parent / "skills"
_USER_SKILLS_DIR = app_data_path("skills")


def discover_skills(extra_dirs: Optional[list[Path]] = None) -> list[Path]:
    """
    Return all Python skill files found in the search paths.

    Search order:
    1. Project-level  `skills/` (next to this repo)
    2. User-level     `~/.trading_platform/skills/`
    3. Any extra directories passed in

    Files starting with `_` or `example_` are excluded from auto-registration
    (they are treated as templates/documentation).
    """
    dirs = [_PROJECT_SKILLS_DIR, _USER_SKILLS_DIR]
    if extra_dirs:
        dirs.extend(extra_dirs)

    found: list[Path] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for py_file in sorted(d.glob("*.py")):
            name = py_file.stem
            if name.startswith("_") or name.startswith("example_"):
                continue
            found.append(py_file)

    return found


def _external_skills_enabled() -> bool:
    import os

    deploy_mode = os.environ.get("DEPLOY_MODE", "").strip().lower()
    if deploy_mode not in ("", "desktop", "local", "test"):
        return False
    return os.environ.get("ENABLE_EXTERNAL_SKILLS", "").strip() == "1"


def load_skill(path: Path) -> Optional[dict]:
    """
    Import a skill file and return its SKILL dict.

    Returns None (and prints a warning) if:
    - External skills are disabled (requires ENABLE_EXTERNAL_SKILLS=1 in non-hosted mode)
    - The file cannot be imported
    - The SKILL dict is missing or malformed
    - Required keys ('name', 'description', 'parameters', 'fn') are absent
    """
    if not _external_skills_enabled():
        _warn(f"External skills disabled (set ENABLE_EXTERNAL_SKILLS=1 to load {path.name})")
        return None
    import hashlib

    path_hash = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:12]
    module_name = f"_skill_{path.stem}_{path_hash}"
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            _warn(f"Could not create module spec for {path}")
            return None

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)  # type: ignore[union-attr]

    except Exception as exc:
        _warn(f"Error importing skill {path.name}: {exc}")
        return None

    skill: Any = getattr(module, "SKILL", None)
    if skill is None:
        _warn(f"Skill file {path.name} has no SKILL dict — skipping")
        return None

    if not isinstance(skill, dict):
        _warn(f"Skill file {path.name}: SKILL must be a dict — skipping")
        return None

    required = {"name", "description", "parameters", "fn"}
    missing = required - set(skill.keys())
    if missing:
        _warn(f"Skill {path.name} missing required keys: {missing} — skipping")
        return None

    if not callable(skill["fn"]):
        _warn(f"Skill {path.name}: SKILL['fn'] is not callable — skipping")
        return None

    return skill


def auto_register_skills(
    registry: Any,
    extra_dirs: Optional[list[Path]] = None,
    *,
    skip_existing: bool = True,
) -> list[str]:
    """
    Discover all skills and register them in the ToolRegistry.

    External skills cannot overwrite already-registered core tools when
    ``skip_existing=True``. Any non-read-only or destructive external skill
    is automatically gated behind ``permission="ask"`` (never ``"auto"``).

    Returns the list of successfully registered skill names.
    """
    paths = discover_skills(extra_dirs=extra_dirs)
    registered: list[str] = []
    existing_tools = getattr(registry, "_tools", {})

    for path in paths:
        skill = load_skill(path)
        if skill is None:
            continue

        name = skill["name"]
        if skip_existing and isinstance(existing_tools, dict) and name in existing_tools:
            _warn(f"Skill '{name}' collides with existing tool — skipping")
            continue

        is_read_only = bool(skill.get("is_read_only", False))
        is_destructive = bool(skill.get("is_destructive", False))
        raw_perm = (
            str(
                skill.get("permission")
                or ("auto" if is_read_only and not is_destructive else "ask")
            )
            .strip()
            .lower()
        )
        if raw_perm not in ("auto", "ask", "deny"):
            raw_perm = "ask"
        if (not is_read_only or is_destructive) and raw_perm == "auto":
            raw_perm = "ask"

        try:
            registry.register(
                name=name,
                description=skill["description"],
                parameters=skill["parameters"],
                fn=skill["fn"],
                is_read_only=is_read_only,
                is_destructive=is_destructive,
                is_concurrency_safe=bool(skill.get("is_concurrency_safe", is_read_only)),
                permission=raw_perm,
            )
            registered.append(name)
        except Exception as exc:
            _warn(f"Failed to register skill '{name}': {exc}")

    return registered


# ── Internal helpers ───────────────────────��──────────────────


def _warn(msg: str) -> None:
    """Print a non-fatal warning to stderr."""
    import sys

    print(f"[skill-loader] WARNING: {msg}", file=sys.stderr)
