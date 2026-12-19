"""
tests/test_wave8b_skills_barrel_and_snapshot.py
───────────────────────────────────────────────
Wave 8b verification:
1. web/skills.py is a thin barrel (< 550L) and every extracted router/snapshot module is < 800L.
2. All extracted routes are mounted in OpenAPI and backward-compatibly re-exported on web.skills.
3. Zero timezone-naive current-time calls in skills_market_quotes and dashboard_snapshot/context.
4. Zero __import__ in skills_market_data and zero traceback.print_exc in dashboard_snapshot.
5. Dashboard snapshot context derives live/off-market session label from market.calendar.
"""

from __future__ import annotations

import pathlib
import re


def test_wave8b_module_size_caps():
    assert len(pathlib.Path("web/skills.py").read_text(encoding="utf-8").splitlines()) < 550
    for rel in (
        "web/routers/skills_market_quotes.py",
        "web/routers/skills_market_data.py",
        "web/routers/skills_analysis_chat.py",
        "web/routers/skills_settings_export.py",
        "web/services/dashboard_snapshot/__init__.py",
        "web/services/dashboard_snapshot/service.py",
        "web/services/dashboard_snapshot/personas.py",
        "web/services/dashboard_snapshot/context.py",
    ):
        n = len(pathlib.Path(rel).read_text(encoding="utf-8").splitlines())
        assert n < 800, f"{rel} exceeded 800 lines: {n}"


def test_wave8b_routes_mounted_and_reexported():
    import web.api as web_api
    import web.skills as sk
    from web.routers import (
        skills_analysis_chat,
        skills_market_data,
        skills_market_quotes,
        skills_settings_export,
    )
    from web.services import dashboard_snapshot

    assert sk.skill_quote is skills_market_quotes.skill_quote
    assert sk.skill_quotes_batch is skills_market_quotes.skill_quotes_batch
    assert sk.skill_fyers_market_status is skills_market_quotes.skill_fyers_market_status
    assert sk.skill_deals is skills_market_data.skill_deals
    assert sk.skill_pairs is skills_market_data.skill_pairs
    assert sk.skill_analyze_stream is skills_analysis_chat.skill_analyze_stream
    assert sk.skill_chat is skills_analysis_chat.skill_chat
    assert sk.analyze_followup is skills_settings_export.analyze_followup
    assert sk._SETTINGS_ALLOWED_WRITE is skills_settings_export._SETTINGS_ALLOWED_WRITE
    assert sk._get_dashboard_snapshot_data is dashboard_snapshot._get_dashboard_snapshot_data
    assert (
        sk._compute_dashboard_snapshot_sync is dashboard_snapshot._compute_dashboard_snapshot_sync
    )

    paths = set(web_api.app.openapi()["paths"].keys())
    for expected in (
        "/skills/quote",
        "/skills/quotes/batch",
        "/skills/history",
        "/skills/payoff",
        "/skills/fyers_market_status",
        "/skills/deals",
        "/skills/pairs",
        "/skills/analyze",
        "/skills/analyze/stream",
        "/skills/morning_brief",
        "/skills/chat",
        "/skills/settings",
        "/skills/export-pdf",
        "/skills/backtest_report",
    ):
        assert expected in paths, f"Missing OpenAPI route: {expected}"


def test_wave8b_hygiene_tz_and_no_dynamic_imports():
    naive_rx = re.compile(r"datetime\.now\(\s*\)")
    for rel in (
        "web/routers/skills_market_quotes.py",
        "web/services/dashboard_snapshot/context.py",
    ):
        src = pathlib.Path(rel).read_text(encoding="utf-8")
        assert not naive_rx.search(src), f"Naive datetime.now() found in {rel}"

    md_src = pathlib.Path("web/routers/skills_market_data.py").read_text(encoding="utf-8")
    assert "__import__(" not in md_src

    ds_ctx = pathlib.Path("web/services/dashboard_snapshot/context.py").read_text(encoding="utf-8")
    assert "Live Market Context" not in ds_ctx
    assert "is_market_open" in ds_ctx

    ds_svc = pathlib.Path("web/services/dashboard_snapshot/service.py").read_text(encoding="utf-8")
    assert "traceback.print_exc" not in ds_svc
