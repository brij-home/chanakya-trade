"""
tests/test_wave8_skills_split_and_truthfulness.py
─────────────────────────────────────────────────
Wave 8 verification:
1. All extracted routers (multibagger, inflection, incubation/compounders,
   discovery/lifecycle, debate) are mounted in OpenAPI and re-exported by web.skills.
2. Zero fabricated entry/SL defaults in compounder lifecycle & position_size.
3. Institutional catalysts fails closed (400) when symbol is omitted.
4. Debate snapshot uses real market calendar status, IST_ZONE, and honest missing-feed text.
5. Zero traceback.print_exc calls in extracted Wave 8 routers.
"""

from __future__ import annotations

import pathlib
from unittest.mock import patch

from fastapi.testclient import TestClient


def test_wave8_routers_mounted_and_reexported():
    import web.api as web_api
    import web.skills as sk
    from web.routers import (
        skills_debate,
        skills_discovery_lifecycle,
        skills_incubation_compounders,
        skills_inflection,
        skills_multibagger,
    )

    assert sk.skill_multibagger is skills_multibagger.skill_multibagger
    assert sk.skill_inflection_scan is skills_inflection.skill_inflection_scan
    assert sk.skill_incubation_pipeline is skills_incubation_compounders.skill_incubation_pipeline
    assert (
        sk.skill_institutional_catalysts
        is skills_incubation_compounders.skill_institutional_catalysts
    )
    assert sk.skill_sector_drilldown is skills_discovery_lifecycle.skill_sector_drilldown
    assert sk.skill_trending is skills_discovery_lifecycle.skill_trending
    assert sk.skill_debate_snapshot is skills_debate.skill_debate_snapshot
    assert sk._debate_snapshot_sync is skills_debate._debate_snapshot_sync

    paths = set(web_api.app.openapi()["paths"].keys())
    for expected in (
        "/skills/multibagger",
        "/skills/multibagger/institutional_edge_radar",
        "/skills/inflection_scan",
        "/skills/inflection_decision",
        "/skills/incubation_pipeline",
        "/skills/institutional_catalysts",
        "/skills/century_compounders",
        "/skills/scanner/smt_divergences",
        "/skills/pre_inflection_early_warning",
        "/skills/magic_trend",
        "/skills/portfolio/doctor",
        "/skills/lifecycle",
        "/skills/sector_drilldown",
        "/skills/trending",
        "/skills/debate_snapshot",
    ):
        assert expected in paths, f"Missing OpenAPI route: {expected}"


def test_wave8_compounder_lifecycle_fails_closed_on_missing_levels():
    import web.api as web_api

    client = TestClient(web_api.app)
    r_bad_entry = client.get("/api/compounder/lifecycle/RELIANCE?entry=0&sl=2700")
    assert r_bad_entry.status_code == 422

    r_bad_sl = client.get("/api/compounder/lifecycle/RELIANCE?entry=2800&sl=0")
    assert r_bad_sl.status_code == 422


def test_wave8_position_size_requires_explicit_stop_loss():
    import web.api as web_api

    client = TestClient(web_api.app)
    r = client.post(
        "/skills/position_size",
        json={"symbol": "INFY", "entry_price": 1500.0, "capital": 100000.0},
    )
    assert r.status_code == 200
    payload = r.json()["data"]
    assert payload["status"] == "UNAVAILABLE"
    assert "stop_loss" in payload["error"]


def test_wave8_institutional_catalysts_requires_symbol():
    import web.api as web_api

    client = TestClient(web_api.app)
    r = client.post("/skills/institutional_catalysts", json={"symbol": "   "})
    assert r.status_code == 400


def test_wave8_debate_snapshot_truthfulness_and_calendar():
    from web.routers import skills_debate

    with (
        patch("market.quotes.get_quote", return_value={"NSE:RELIANCE": {"ltp": 2900.0}}),
        patch("market.calendar.is_market_open", return_value=False),
        patch("analysis.market_structure.analyze_market_structure", return_value=None),
        patch("analysis.volume_profile.analyze_volume_profile", return_value=None),
        patch("analysis.forensic.audit_forensics", return_value=None),
        patch("analysis.multibagger.scan_multibagger_opportunity", return_value=None),
        patch("market.sentiment.get_fii_dii_data", return_value=[]),
        patch("market.history.get_ohlcv", return_value=None),
        patch("engine.analysis_cache.analysis_cache.get_macro", return_value=None),
        patch("engine.analysis_cache.analysis_cache.save_macro", return_value=None),
    ):
        res = skills_debate._debate_snapshot_sync(
            skills_debate.DebateSnapshotRequest(symbol="RELIANCE", exchange="NSE")
        )

    assert res["status"] == "ok"
    data = res["data"]
    assert data["market_status"] == "CLOSED"
    assert data["conviction_score"] == 50
    assert data["facilitator_consensus"]["verdict"] == "STAND DOWN"
    assert data["facilitator_consensus"]["verdict_bias"] == "NEUTRAL"
    bull_text = " ".join(item["desc"] for item in data["bull_case"]).lower()
    assert "unavailable" in bull_text
    assert "solid balance sheet resilience" not in bull_text


def test_wave8_routers_have_no_traceback_print_exc():
    for rel in (
        "web/routers/skills_multibagger.py",
        "web/routers/skills_inflection.py",
        "web/routers/skills_incubation_compounders.py",
        "web/routers/skills_discovery_lifecycle.py",
        "web/routers/skills_debate.py",
    ):
        src = pathlib.Path(rel).read_text(encoding="utf-8")
        assert "traceback.print_exc" not in src, f"traceback.print_exc found in {rel}"
        assert "__import__(" not in src, f"__import__ found in {rel}"
