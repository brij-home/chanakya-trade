"""Regression tests for Wave 4: opt-in 4-DB runtime adapters & web/skills.py modular split."""

from __future__ import annotations

from pathlib import Path


def test_opt_in_4db_runtime_adapters_route_and_isolate_migrations(
    tmp_path: Path, monkeypatch
) -> None:
    import engine.order_lifecycle as ol
    from engine.sqlite_store import SQLiteAlertStore, get_default_db_path
    from engine.storage.learning_store import LearningSQLiteStore
    import web.auth as auth_mod

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.delenv("AUTH_DB_PATH", raising=False)
    monkeypatch.setenv("CHANAKYA_USE_CONSOLIDATED_DBS", "1")

    # Pre-create target consolidated DB files (mirrors scripts/consolidate_dbs.py --execute)
    for name in ("oms.db", "alerts.db", "platform.db"):
        (tmp_path / name).touch()

    assert ol._get_db_path().name == "oms.db"
    assert get_default_db_path().name == "alerts.db"
    assert auth_mod._db_path().name == "platform.db"

    ol.close_orders_db()
    ol._init_orders_db()
    alert_store = SQLiteAlertStore()
    learn_store = LearningSQLiteStore()
    assert learn_store.db_path.name == "alerts.db"
    assert alert_store.db_path.name == "alerts.db"

    # Both components share alerts.db without PRAGMA user_version collisions
    with learn_store._get_pool().acquire() as conn:
        rows = {
            r[0]: r[1]
            for r in conn.execute("SELECT component, version FROM _schema_migrations").fetchall()
        }
    assert rows["learning_memory"] == 1
    with ol._get_orders_db() as conn:
        oms_rows = {
            r[0]: r[1]
            for r in conn.execute("SELECT component, version FROM _schema_migrations").fetchall()
        }
    assert oms_rows["orders"] == 3
    ol.close_orders_db()
    alert_store.close()
    learn_store.reset_all()


def test_opt_in_4db_disabled_by_default(tmp_path: Path, monkeypatch) -> None:
    import engine.order_lifecycle as ol
    from engine.sqlite_store import get_default_db_path
    import web.auth as auth_mod

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.delenv("AUTH_DB_PATH", raising=False)
    monkeypatch.delenv("CHANAKYA_USE_CONSOLIDATED_DBS", raising=False)
    for name in ("oms.db", "alerts.db", "platform.db"):
        (tmp_path / name).touch()

    assert ol._get_db_path().name == "orders.db"
    assert get_default_db_path().name == "chanakya_ledger.db"
    assert auth_mod._db_path().name == "users.db"


def test_web_skills_reexports_extracted_modules_and_routes() -> None:
    import web.skills as sk
    from web.routers import skills_fyers_edge
    from web.services import chat_sessions

    assert sk._chat_sessions is chat_sessions._chat_sessions
    assert sk._active_streams is chat_sessions._active_streams
    assert sk.skill_fyers_focus_shortlist is skills_fyers_edge.skill_fyers_focus_shortlist
    assert sk.skill_feed_watchdog is skills_fyers_edge.skill_feed_watchdog

    import web.api as api_mod

    paths = set(api_mod.app.openapi()["paths"].keys())
    for ep in (
        "/skills/fyers_focus_shortlist",
        "/skills/fyers_telemetry",
        "/skills/fyers_killswitch_status",
        "/skills/fyers_smart_orders",
        "/skills/iv_surface",
        "/skills/fno_edge_brief",
        "/skills/deployment_qualification",
        "/skills/event_risk_shield",
        "/skills/feed_watchdog",
    ):
        assert ep in paths, f"Missing extracted route {ep}"
