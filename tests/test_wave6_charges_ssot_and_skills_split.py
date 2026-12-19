"""Regression tests for Wave 6: NSECharges SSOT cleanup, zero hot-path DDL & alert router splits."""

from __future__ import annotations

from pathlib import Path


def test_nse_charges_delegates_strictly_without_stale_fy2025_constants() -> None:
    from engine.batch_backtest import NSECharges
    from engine.charges import calculate_transaction_charges

    for dead_attr in (
        "BROKERAGE_PER_ORDER",
        "STT_DELIVERY_SELL_PCT",
        "STT_INTRADAY_PCT",
        "EXCHANGE_TXN_PCT",
        "SEBI_PCT",
        "STAMP_DELIVERY_BUY_PCT",
        "STAMP_INTRADAY_BUY_PCT",
        "GST_RATE",
    ):
        assert not hasattr(NSECharges, dead_attr), f"Stale constant {dead_attr} must be removed"

    buy = calculate_transaction_charges(
        price=500.0, quantity=100, segment="EQUITY_DELIVERY", side="BUY"
    )
    sell = calculate_transaction_charges(
        price=550.0, quantity=100, segment="EQUITY_DELIVERY", side="SELL"
    )
    assert NSECharges.delivery_charges(500.0, 100, 550.0) == round(
        float(buy.total_charges + sell.total_charges), 2
    )


def test_incubation_radar_initializes_schema_once_per_path(tmp_path: Path) -> None:
    import engine.incubation_radar as ir

    db_file = str(tmp_path / "incubation_test.db")
    ir._INITIALIZED_DB_PATHS.discard(str(Path(db_file).resolve()))

    c1 = ir._get_connection(db_file)
    c1.close()
    assert str(Path(db_file).resolve()) in ir._INITIALIZED_DB_PATHS

    # Second open hits cache cleanly with zero errors
    c2 = ir._get_connection(db_file)
    try:
        cnt = c2.execute("SELECT COUNT(*) FROM incubation_pipeline").fetchone()[0]
        assert cnt == 0
    finally:
        c2.close()


def test_extracted_alert_manual_auto_and_holdings_routes_mounted() -> None:
    import web.api as api_mod
    import web.skills as sk
    from web.routers import skills_alerts_auto, skills_alerts_manual, skills_broker_market

    assert sk.skill_alerts_add is skills_alerts_manual.skill_alerts_add
    assert sk.skill_auto_alerts_list is skills_alerts_auto.skill_auto_alerts_list
    assert sk.skill_holdings is skills_broker_market.skill_holdings
    assert sk.skill_positions is skills_broker_market.skill_positions

    paths = set(api_mod.app.openapi()["paths"].keys())
    for ep in (
        "/skills/alerts/add",
        "/skills/alerts/list",
        "/skills/alerts/remove",
        "/skills/alerts/invalidate",
        "/skills/alerts/clear_test",
        "/skills/alerts/cleanup",
        "/skills/alerts/test",
        "/skills/alerts/auto/list",
        "/skills/alerts/preferences",
        "/skills/alerts/auto/preferences",
        "/skills/alerts/auto/scan_now",
        "/skills/alerts/auto/scan_swing",
        "/skills/alerts/auto/scan_fno_swing",
        "/skills/alerts/auto/cleanup",
        "/skills/alerts/auto/cleanup_expired",
        "/skills/alerts/auto/purge_expired",
        "/skills/alerts/auto/clear",
        "/skills/alerts/auto/clear_test",
        "/skills/alerts/auto/test",
        "/skills/alerts/auto/test_target",
        "/skills/alerts/auto/check_invalidations",
        "/skills/alerts/auto/check_targets",
        "/skills/alerts/auto/invalidate",
        "/skills/alerts/auto/archive",
        "/skills/alerts/auto/archive_all_invalidated",
        "/skills/alerts/auto/post_mortems",
        "/skills/alerts/auto/lockouts/clear",
        "/skills/alerts/auto/circuit-breakers/reset",
        "/skills/alerts/auto/circuit-breakers/status",
        "/skills/holdings",
        "/skills/positions",
    ):
        assert ep in paths, f"Missing extracted route {ep}"
