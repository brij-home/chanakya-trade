"""Regression tests for Wave 5: full 4-DB SSOT wiring, SDK log_path, IST/forensic truth & skills splits."""

from __future__ import annotations

from pathlib import Path


def test_all_remaining_9_db_adapters_route_via_ssot(tmp_path: Path, monkeypatch) -> None:
    import agent.persona_tracker as pt
    import engine.analysis_cache as ac
    import engine.batch_backtest as bb
    import engine.episodic_memory as em
    import engine.incubation_radar as ir
    import engine.risk_limits as rl
    import engine.search as sr
    import engine.security_audit as sa
    import engine.stage1_live_guard as s1

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.delenv("RISK_DB_PATH", raising=False)
    for name in ("oms.db", "alerts.db", "platform.db"):
        (tmp_path / name).touch()

    monkeypatch.setenv("CHANAKYA_USE_CONSOLIDATED_DBS", "1")
    assert rl._db_path().name == "oms.db"
    assert sa._get_db_path().name == "oms.db"
    assert pt.PersonaTrackerEngine().db_path.name == "alerts.db"
    assert s1._stage1_db_path().name == "alerts.db"
    assert em.EpisodicTradeMemoryStore()._db_path.name == "alerts.db"
    assert ac._default_db_path().name == "platform.db"
    assert sr.get_search_db().name == "platform.db"
    assert sr.AnalysisSearch()._db_path.name == "platform.db"
    assert bb.get_default_results_db().name == "platform.db"
    conn = ir._get_connection()
    try:
        db_list = conn.execute("PRAGMA database_list").fetchone()
        assert Path(db_list[2]).name == "alerts.db"
    finally:
        conn.close()

    monkeypatch.delenv("CHANAKYA_USE_CONSOLIDATED_DBS", raising=False)
    assert rl._db_path().name == "risk_limits.db"
    assert sa._get_db_path().name == "audit.db"
    assert sr.get_search_db().name == "analysis_search.db"
    assert bb.get_default_results_db().name == "backtest_results.db"
    assert ac._default_db_path().name == "analysis_cache.db"


def test_sdk_log_dir_and_logger_names_cover_tbt_camel_case(tmp_path: Path, monkeypatch) -> None:
    from config.log_hygiene import SDK_LOGGER_NAMES, sdk_log_dir

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    out = Path(sdk_log_dir())
    assert out == tmp_path / "logs"
    assert out.exists()
    assert "FyersTbtSocket" in SDK_LOGGER_NAMES
    assert "fyersDataSocket" in SDK_LOGGER_NAMES


def test_ist_ssot_and_no_fabricated_forensic_defaults() -> None:
    from config.constants import IST
    from engine.provenance import IST_OFFSET

    assert IST_OFFSET is IST
    src = Path("analysis/high_conviction.py").read_text(encoding="utf-8")
    assert 'getattr(forensic, "piotroski_f_score", 7)' not in src
    assert 'getattr(forensic, "altman_z_score", 3.2)' not in src
    assert "traceback.print_exc()" not in src


def test_extracted_broker_market_and_quant_risk_routes_mounted() -> None:
    import web.api as api_mod
    import web.skills as sk
    from web.routers import skills_broker_market, skills_quant_risk

    assert sk.skill_profile is skills_broker_market.skill_profile
    assert sk.skill_greeks is skills_broker_market.skill_greeks
    assert sk.skill_iv_smile is skills_quant_risk.skill_iv_smile
    assert sk.skill_reconcile is skills_quant_risk.skill_reconcile
    assert sk.skill_audit is skills_quant_risk.skill_audit

    paths = set(api_mod.app.openapi()["paths"].keys())
    for ep in (
        "/skills/profile",
        "/skills/funds",
        "/skills/orders",
        "/skills/oi_profile",
        "/skills/patterns",
        "/skills/greeks",
        "/skills/scan",
        "/skills/alerts/check",
        "/skills/iv_smile",
        "/skills/gex",
        "/skills/delta_hedge",
        "/skills/risk_report",
        "/skills/reconcile",
        "/skills/walkforward",
        "/skills/whatif",
        "/skills/strategy",
        "/skills/drift",
        "/skills/memory",
        "/skills/memory/query",
        "/skills/audit",
    ):
        assert ep in paths, f"Missing extracted route {ep}"
