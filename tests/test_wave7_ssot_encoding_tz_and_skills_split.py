"""SSOT regression guards for Wave 7: IST_ZONE, fix_windows_console, and skills_research split."""

from __future__ import annotations

from pathlib import Path

_RUNTIME_DIRS = (
    "agent",
    "alpha",
    "analysis",
    "app",
    "bot",
    "brokers",
    "config",
    "engine",
    "market",
    "storage",
    "ui",
    "web",
)


def test_zero_duplicate_zoneinfo_ist_outside_ssot() -> None:
    root = Path(__file__).resolve().parent.parent
    allowed = {"config/constants.py", "brokers/shoonya.py"}
    hits: list[str] = []
    for d in _RUNTIME_DIRS:
        base = root / d
        if not base.exists():
            continue
        for f in base.rglob("*.py"):
            rel = f.relative_to(root).as_posix()
            if rel in allowed:
                continue
            for lineno, line in enumerate(
                f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1
            ):
                if "ZoneInfo" in line and "Asia/Kolkata" in line:
                    hits.append(f"{rel}:{lineno}")
    assert hits == [], f"Use config.constants.IST_ZONE instead of ZoneInfo('Asia/Kolkata'): {hits}"


def test_zero_duplicate_stdout_reconfigure_outside_ssot() -> None:
    root = Path(__file__).resolve().parent.parent
    # web/mcp.py intentionally configures strict UTF-8 on stdin+stdout for JSON-RPC stdio
    allowed = {"config/encoding.py", "web/mcp.py"}
    hits: list[str] = []
    for d in _RUNTIME_DIRS:
        base = root / d
        if not base.exists():
            continue
        for f in base.rglob("*.py"):
            rel = f.relative_to(root).as_posix()
            if rel in allowed:
                continue
            for lineno, line in enumerate(
                f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1
            ):
                if "sys.stdout.reconfigure" in line:
                    hits.append(f"{rel}:{lineno}")
    assert hits == [], f"Use config.encoding.fix_windows_console() instead: {hits}"


def test_extracted_skills_research_routes_mounted_and_reexported() -> None:
    import web.api as api_mod
    import web.skills as sk
    from web.routers import skills_research

    assert sk.skill_rrg is skills_research.skill_rrg
    assert sk.skill_forensic is skills_research.skill_forensic
    assert sk.skill_position_size is skills_research.skill_position_size
    assert sk.skill_funnel is skills_research.skill_funnel
    assert sk.skill_market_structure is skills_research.skill_market_structure
    assert sk.skill_volume_profile is skills_research.skill_volume_profile

    paths = set(api_mod.app.openapi()["paths"].keys())
    for ep in (
        "/skills/rrg",
        "/skills/forensic",
        "/skills/position_size",
        "/skills/funnel",
        "/skills/market_structure",
        "/skills/volume_profile",
    ):
        assert ep in paths, f"Missing extracted route {ep}"
