"""Phase 6 regression tests: Shadow-to-Live Graduation Scorecard, Read-Only API & MCP."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from agent.tools import build_registry
from alpha.meta_model import LGBMPurgedMetaArtifact
import engine.order_lifecycle as ol
from engine.graduation_gate import evaluate_live_graduation_scorecard
from engine.observability import get_registry
from market.compliance import ComplianceCheckResult
from storage.state_db import record_execution_tco, record_reconciliation_log
from web.api import app
from web.mcp import MCPServer


def test_graduation_scorecard_fails_closed_without_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p6_empty"))
    monkeypatch.delenv("LIVE_EXECUTION_QUALIFIED", raising=False)
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    ol.close_orders_db()
    obs = get_registry()
    obs.clear_metrics()
    try:
        card = evaluate_live_graduation_scorecard(
            account_id="ACC-EMPTY",
            verify_live_sebi_preflight=True,
        )
        assert card.can_unlock_live_options is False
        assert card.can_unlock_futures is False
        assert card.overall_qualified is False
        assert card.zero_futures_policy_active is True
        assert card.owner_live_flag_set is False
        assert len(card.blockers) >= 2
        assert os.environ.get("LIVE_EXECUTION_QUALIFIED") is None
    finally:
        ol.close_orders_db()
        obs.clear_metrics()


def test_graduation_scorecard_passes_options_and_futures_with_verified_evidence(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p6_valid"))
    monkeypatch.delenv("LIVE_EXECUTION_QUALIFIED", raising=False)
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    ol.close_orders_db()
    obs = get_registry()
    obs.clear_metrics()
    try:
        ol._init_orders_db()
        record_reconciliation_log(
            correlation_id="corr-p6-1",
            broker_name="FYERS",
            broker_account_id="ACC-P6",
            status="RECONCILED",
            is_reconciled=True,
            broker_cash=500_000.0,
            internal_cash=500_000.0,
            cash_diff=0.0,
            mismatches_count=0,
            broker_snapshot_at=datetime.now(timezone.utc).isoformat(),
            payload={"ok": True},
        )
        for idx in range(5):
            record_execution_tco(
                order_id=f"PAPER-P6-{idx}",
                account_id="ACC-P6",
                symbol="NIFTY26DEC24500CE",
                segment="OPTIONS",
                side="BUY",
                quantity=65,
                arrival_price=200.0,
                fill_price=200.05,
                broker="FYERS",
                broker_plan="PRIME",
            )

        meta_art = LGBMPurgedMetaArtifact(
            status="CALIBRATED",
            sample_count=45,
            win_count=27,
            loss_count=18,
            avg_win_r=1.8,
            avg_loss_r=-0.9,
            oos_folds_evaluated=3,
            oos_brier_lgbm=0.18,
            oos_brier_baseline=0.24,
            beats_baseline=True,
            trained_at=datetime.now(timezone.utc).isoformat(),
            provenance="test_p6",
        )
        ok_sebi = [
            ComplianceCheckResult(
                name="FYERS Algo App ID",
                passed=True,
                status="PASS",
                message="Verified -200 App ID",
            ),
            ComplianceCheckResult(
                name="Static IP Egress",
                passed=True,
                status="PASS",
                message="Static IP matches FYERS_STATIC_IP",
            ),
        ]

        with patch("market.compliance.run_sebi_live_preflight", return_value=ok_sebi):
            card = evaluate_live_graduation_scorecard(
                account_id="ACC-P6",
                min_shadow_trades=5,
                max_avg_slippage_bps=25.0,
                max_avg_tco_bps=45.0,
                meta_artifact=meta_art,
                verify_live_sebi_preflight=True,
            )

        assert card.can_unlock_live_options is True
        assert card.can_unlock_futures is True
        # Must remain False until owner explicitly arms LIVE_EXECUTION_QUALIFIED=1 & ALLOW_LIVE_TRADING=1
        assert card.overall_qualified is False
        assert card.blockers == []
        assert os.environ.get("LIVE_EXECUTION_QUALIFIED") is None

        # Queue-age breach must block readiness immediately
        obs.record_queue_sample("orders_stream", depth=10, oldest_age_ms=9000.0, warn_age_ms=5000.0)
        with patch("market.compliance.run_sebi_live_preflight", return_value=ok_sebi):
            blocked = evaluate_live_graduation_scorecard(
                account_id="ACC-P6",
                min_shadow_trades=5,
                meta_artifact=meta_art,
                verify_live_sebi_preflight=True,
            )
        assert blocked.can_unlock_live_options is False
        assert blocked.can_unlock_futures is False
        assert any("queue-age" in b.lower() for b in blocked.blockers)
    finally:
        ol.close_orders_db()
        obs.clear_metrics()


def test_graduation_scorecard_api_and_mcp_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p6_api"))
    ol.close_orders_db()
    obs = get_registry()
    obs.clear_metrics()
    try:
        client = TestClient(app, raise_server_exceptions=False)
        res_grad = client.get("/api/system/graduation?min_shadow_trades=30")
        assert res_grad.status_code == 200
        g_json = res_grad.json()
        assert "can_unlock_live_options" in g_json
        assert "can_unlock_futures" in g_json
        assert "zero_futures_policy_active" in g_json
        assert "checks" in g_json

        res_red = client.get("/api/system/telemetry-red?window_seconds=600")
        assert res_red.status_code == 200
        r_json = res_red.json()
        assert "red" in r_json
        assert "slos" in r_json
        assert "readiness" in r_json

        server = MCPServer(registry=build_registry())
        tools_by_name = {t["name"]: t for t in server.get_tools_list()}
        assert tools_by_name["get_live_graduation_scorecard"]["annotations"]["readOnlyHint"] is True
        uris = {r["uri"] for r in server.get_resources_list()}
        assert "chanakya://system/graduation" in uris
        mcp_grad = server.read_resource("chanakya://system/graduation")
        assert "overall_qualified" in mcp_grad
        assert "checks" in mcp_grad
    finally:
        ol.close_orders_db()
        obs.clear_metrics()
