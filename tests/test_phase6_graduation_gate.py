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
    from engine.observability import ObservabilityRegistry

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p6_empty"))
    monkeypatch.delenv("LIVE_EXECUTION_QUALIFIED", raising=False)
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    ol.close_orders_db()
    clean_obs = ObservabilityRegistry()
    # Prevent lingering background WS threads in shared pytest-xdist workers from polluting clean_obs
    monkeypatch.setattr(clean_obs, "record_queue_sample", lambda *a, **kw: {})
    monkeypatch.setattr("engine.observability.get_registry", lambda: clean_obs)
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
        by_id = {c.check_id: c for c in card.checks}
        assert by_id["alpha_purged_oos_validation"].passed is False
        assert by_id["alpha_purged_oos_validation"].details["evaluated"] is False
        assert by_id["observability_queue_age_clean"].passed is False
        assert by_id["observability_queue_age_clean"].details["status"] == "NO_SAMPLES"
        assert len(card.blockers) >= 2
        assert os.environ.get("LIVE_EXECUTION_QUALIFIED") is None
    finally:
        ol.close_orders_db()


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
            sample_count=260,
            win_count=160,
            loss_count=100,
            avg_win_r=1.8,
            avg_loss_r=-0.9,
            oos_folds_evaluated=4,
            oos_brier_lgbm=0.18,
            oos_brier_baseline=0.24,
            brier_skill_score_causal=0.25,
            expected_calibration_error=0.025,
            profit_factor_after_tco=1.45,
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

        # At least one healthy queue-age telemetry sample must exist before passing
        obs.record_queue_sample("market_event_bus", depth=2, oldest_age_ms=12.0, capacity=16384)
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


def test_patch_a_hot_path_tco_queue_spread_margin_and_baseline(tmp_path, monkeypatch):
    """Verify automatic paper/live TCO logging, queue-age samples, spread pretrade ELM, and baseline helper."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from engine.defined_risk_spreads import DefinedRiskSpread, SpreadLeg
    from engine.multi_leg_executor import execute_defined_risk_spread
    from engine.pretrade import validate_spread_pretrade
    from market.event_bus import BarEvent, MarketEventBus
    from market.websocket import WebSocketManager
    from storage.state_db import establish_reconciliation_baseline, summarize_execution_tco

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p6_hooks"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("FYERS_PLAN", "PRIME")
    ol.close_orders_db()
    obs = get_registry()
    obs.clear_metrics()
    try:
        # 1. Establish PAPER/SHADOW reconciliation baseline without requiring live broker
        base_res = establish_reconciliation_baseline(500_000.0, actor="TEST_PATCH_A")
        assert base_res["status"] == "ok"
        assert base_res["account_id"] == "SIMULATED_PAPER_ACCOUNT"
        assert base_res["opening_cash"] == 500_000.0

        # 2. Automatic TCO logging on PAPER execution completion + idempotent broker ingestion safety
        monkeypatch.setattr(
            "market.symbol_master.get_symbol_info",
            lambda sym: {"exchange": "NSE", "segment": "EQUITY_INTRADAY", "lot_size": 1},
            raising=False,
        )
        monkeypatch.setattr(
            "market.symbol_master.get_quantity_freeze_info",
            lambda sym, *, segment=None: {"quantity": 1000, "lot_size": 1, "source": "TEST"},
        )
        preview = ol.preview_order_intent(
            symbol="INFY",
            side="BUY",
            quantity=10,
            price=1500.0,
            order_type="LIMIT",
            product="MIS",
            idempotency_key="PATCH-A-PAPER-TCO-1",
        )
        ol.confirm_order_intent(preview.order_id, preview.preview_hash or "")
        filled = ol.execute_order_intent(preview.order_id)
        assert filled.status == "FILLED_PAPER"
        tco_after_paper = summarize_execution_tco()
        assert tco_after_paper["trade_count"] >= 1
        # EQUITY_INTRADAY brokerage = min(0.03% * 15,000, ₹15 Prime cap) = ₹4.50
        assert tco_after_paper["total_brokerage_inr"] == 4.5

        # Live ingestion records TCO once and skips idempotent retry
        broker_res = SimpleNamespace(
            trades=[
                {
                    "trade_id": "EXCH-TRD-9001",
                    "price": 1500.5,
                    "quantity": 10,
                    "fill_time": datetime.now(timezone.utc).isoformat(),
                }
            ]
        )
        ol.ingest_broker_executions(
            order_id=preview.order_id,
            broker_order_id="FY-LIVE-9001",
            live_broker=SimpleNamespace(account_id="ACC-P6", client_id="ACC-P6"),
            broker_res=broker_res,
            order_details={
                "account_id": "ACC-P6",
                "broker": "FYERS",
                "symbol": "INFY",
                "exchange": "NSE",
                "segment": "EQUITY_INTRADAY",
                "product": "MIS",
                "side": "BUY",
                "price": 1500.0,
            },
        )
        cnt_first = summarize_execution_tco(account_id="ACC-P6")["trade_count"]
        ol.ingest_broker_executions(
            order_id=preview.order_id,
            broker_order_id="FY-LIVE-9001",
            live_broker=SimpleNamespace(account_id="ACC-P6", client_id="ACC-P6"),
            broker_res=broker_res,
            order_details={
                "account_id": "ACC-P6",
                "broker": "FYERS",
                "symbol": "INFY",
                "exchange": "NSE",
                "segment": "EQUITY_INTRADAY",
                "product": "MIS",
                "side": "BUY",
                "price": 1500.0,
            },
        )
        assert summarize_execution_tco(account_id="ACC-P6")["trade_count"] == cnt_first == 1

        # 3. Queue-age telemetry emitted from MarketEventBus and WebSocketManager
        bus = MarketEventBus(maxsize=256)
        bus.publish_nowait(
            BarEvent(
                symbol="NIFTY",
                exchange="NSE",
                interval="1m",
                ts=datetime.now(timezone.utc),
                open=24500.0,
                high=24520.0,
                low=24490.0,
                close=24510.0,
                volume=1000.0,
            )
        )
        ws = WebSocketManager()
        ws.emit_queue_telemetry(force=True)
        queues = obs.get_red_metrics_report()["queues"]
        assert "market_event_bus" in queues
        assert "ws_dispatch_queue" in queues
        assert "ws_depth_queue" in queues

        # 4. Multi-leg spread pretrade & executor compute hedged margin + 2% expiry ELM
        spread = DefinedRiskSpread(
            strategy_name="BULL_CALL_SPREAD",
            underlying="NIFTY",
            spot_price=24500.0,
            lot_size=65,
            legs=[
                SpreadLeg("NIFTY26DEC24500CE", "CE", 24500.0, "BUY", 180.0, 65, 65),
                SpreadLeg("NIFTY26DEC24700CE", "CE", 24700.0, "SELL", 80.0, 65, 65),
            ],
            net_debit_or_credit=6500.0,
            max_profit=6500.0,
            max_loss=6500.0,
            risk_reward_ratio=1.0,
            breakeven_points=[24600.0],
            capital_required=6500.0,
            sentiment="BULLISH",
            thesis="Patch A spread margin test",
        )
        low_cash = validate_spread_pretrade(
            spread.legs, underlying_spot=24500.0, available_cash=5000.0, is_expiry_day=True
        )
        assert low_cash.passed is False
        assert low_cash.details["expiry_additional_elm_inr"] == 0.02 * 24500.0 * 65

        monkeypatch.setattr(
            "engine.multi_leg_executor.preview_order_intent",
            lambda **kw: MagicMock(order_id=f"ord-{kw['side']}", preview_hash="hash"),
        )
        monkeypatch.setattr("engine.multi_leg_executor.confirm_order_intent", lambda o, h: None)
        res_spread = execute_defined_risk_spread(
            spread=spread,
            executor_fn=lambda oid: ol.OrderIntent(
                order_id=oid,
                idempotency_key=f"id-{oid}",
                symbol="NIFTY26DEC24500CE",
                side="BUY",
                quantity=65,
                price=120.0,
                status="FILLED",
                broker_order_id=f"BRK-{oid}",
            ),
        )
        assert res_spread.status == "FILLED"
        assert res_spread.spread_margin is not None
        assert res_spread.spread_margin["hedge_margin_benefit_inr"] > 0.0
        assert any(ev["action"] == "MARGIN_EVALUATED" for ev in res_spread.audit_events)
    finally:
        ol.close_orders_db()
        obs.clear_metrics()


def test_storage_state_db_imports_without_duckdb_and_scorecard_picks_loaded_fyers_broker(
    tmp_path, monkeypatch
):
    """
    Regression test:
    1. Importing storage.state_db must NOT eagerly import duckdb via storage/__init__.py.
    2. evaluate_live_graduation_scorecard() forwards loaded Fyers broker to run_sebi_live_preflight
       so Daily 2FA Session Readiness reports PASS when Fyers has a fresh session.
    """
    import importlib
    import sys
    import time
    from types import SimpleNamespace

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p6_lazy_duck"))
    ol.close_orders_db()

    # Block duckdb and re-import storage + storage.state_db
    for mod in list(sys.modules):
        if mod == "storage" or mod.startswith("storage."):
            sys.modules.pop(mod, None)
    monkeypatch.setitem(sys.modules, "duckdb", None)
    state_db = importlib.import_module("storage.state_db")
    assert hasattr(state_db, "query_recent_reconciliation_logs")
    assert hasattr(state_db, "summarize_execution_tco")

    fake_fyers = SimpleNamespace(_access_token="tok_valid", _token_ts=time.time())
    from brokers import session as broker_session

    orig_brokers = dict(getattr(broker_session, "_brokers", {}))
    try:
        broker_session._brokers["fyers"] = fake_fyers
        card = evaluate_live_graduation_scorecard(
            account_id="ACC-2FA",
            verify_live_sebi_preflight=True,
        )
        by_id = {c.check_id: c for c in card.checks}
        sebi_checks = {
            item["name"]: item
            for item in by_id["sebi_algo_static_ip_2fa_preflight"].details["checks"]
        }
        assert sebi_checks["Daily 2FA Session Readiness"]["passed"] is True
        assert sebi_checks["Daily 2FA Session Readiness"]["status"] == "PASS"
    finally:
        broker_session._brokers.clear()
        broker_session._brokers.update(orig_brokers)
        ol.close_orders_db()


def test_alpha_purged_oos_validation_tightened_thresholds(tmp_path, monkeypatch):
    """Verify tightened OOS meta-model gate rejects weak Brier/PF/sample metrics."""
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p6_oos_strict"))
    ol.close_orders_db()
    obs = get_registry()
    obs.clear_metrics()
    try:
        ol._init_orders_db()
        record_reconciliation_log(
            correlation_id="corr-p6-strict",
            broker_name="FYERS",
            broker_account_id="ACC-STRICT",
            status="RECONCILED",
            is_reconciled=True,
            broker_cash=0.0,
            internal_cash=0.0,
            cash_diff=0.0,
            mismatches_count=0,
            broker_snapshot_at=datetime.now(timezone.utc).isoformat(),
            payload={"ok": True},
        )
        for idx in range(5):
            record_execution_tco(
                order_id=f"PAPER-STRICT-{idx}",
                account_id="ACC-STRICT",
                symbol="NIFTY26DEC24500CE",
                segment="OPTIONS",
                side="BUY",
                quantity=65,
                arrival_price=200.0,
                fill_price=200.05,
                broker="FYERS",
                broker_plan="PRIME",
            )
        obs.record_queue_sample("market_event_bus", depth=1, oldest_age_ms=5.0, capacity=16384)
        ok_sebi = [
            ComplianceCheckResult(
                name="FYERS Algo App ID",
                passed=True,
                status="PASS",
                message="Verified -200 App ID",
            ),
        ]

        # Replicate Day-1 weak artifact (110 samples, Brier 0.2608 >= 0.24, PF 1.28 < 1.35) -> must FAIL
        day1_weak = LGBMPurgedMetaArtifact(
            status="CALIBRATED",
            sample_count=110,
            win_count=60,
            loss_count=50,
            avg_win_r=1.5,
            avg_loss_r=-1.0,
            oos_folds_evaluated=4,
            oos_brier_lgbm=0.2608,
            oos_brier_baseline=0.264,
            profit_factor_after_tco=1.28,
            beats_baseline=True,
            trained_at=datetime.now(timezone.utc).isoformat(),
            provenance="test_strict",
        )
        with patch("market.compliance.run_sebi_live_preflight", return_value=ok_sebi):
            c_weak = evaluate_live_graduation_scorecard(
                account_id="ACC-STRICT",
                min_shadow_trades=5,
                meta_artifact=day1_weak,
                verify_live_sebi_preflight=True,
            )
        assert c_weak.can_unlock_futures is False
        assert {c.check_id: c for c in c_weak.checks}["alpha_purged_oos_validation"].passed is False

        # Individual threshold breaches must each fail
        cases = [
            {"sample_count": 249},
            {"oos_folds_evaluated": 3},
            {
                "oos_brier_lgbm": 0.25,
                "oos_brier_baseline": 0.24,
                "brier_skill_score_causal": -0.02,
            },
            {"brier_skill_score_causal": -0.005},
            {"expected_calibration_error": 0.055},
            {"expected_calibration_error": None},
            {"profit_factor_after_tco": 1.34},
            {"beats_baseline": False},
        ]
        for overrides in cases:
            kw = {
                "status": "CALIBRATED",
                "sample_count": 260,
                "win_count": 152,
                "loss_count": 108,
                "avg_win_r": 1.8,
                "avg_loss_r": -0.9,
                "oos_folds_evaluated": 4,
                "oos_brier_lgbm": 0.241,
                "oos_brier_baseline": 0.244,
                "brier_skill_score_causal": 0.012,
                "expected_calibration_error": 0.025,
                "profit_factor_after_tco": 1.40,
                "beats_baseline": True,
                "trained_at": datetime.now(timezone.utc).isoformat(),
                "provenance": "test_strict",
            }
            kw.update(overrides)
            with patch("market.compliance.run_sebi_live_preflight", return_value=ok_sebi):
                c_fail = evaluate_live_graduation_scorecard(
                    account_id="ACC-STRICT",
                    min_shadow_trades=5,
                    meta_artifact=LGBMPurgedMetaArtifact(**kw),
                    verify_live_sebi_preflight=True,
                )
            assert {c.check_id: c for c in c_fail.checks}[
                "alpha_purged_oos_validation"
            ].passed is False, f"Expected failure for {overrides}"

        # Passing artifact with asymmetric payoff (58% WR -> ~0.244 constant floor)
        strong = LGBMPurgedMetaArtifact(
            status="CALIBRATED",
            sample_count=250,
            win_count=145,
            loss_count=105,
            avg_win_r=1.8,
            avg_loss_r=-0.9,
            oos_folds_evaluated=4,
            oos_brier_lgbm=0.241,
            oos_brier_baseline=0.244,
            brier_skill_score_causal=0.012,
            expected_calibration_error=0.025,
            profit_factor_after_tco=1.35,
            beats_baseline=True,
            trained_at=datetime.now(timezone.utc).isoformat(),
            provenance="test_strict",
        )
        with patch("market.compliance.run_sebi_live_preflight", return_value=ok_sebi):
            c_pass = evaluate_live_graduation_scorecard(
                account_id="ACC-STRICT",
                min_shadow_trades=5,
                meta_artifact=strong,
                verify_live_sebi_preflight=True,
            )
        assert c_pass.can_unlock_futures is True
        assert {c.check_id: c for c in c_pass.checks}["alpha_purged_oos_validation"].passed is True

        # Cold fallback (when alpha.meta_model is absent from sys.modules) must still load bss_causal & ece
        import sys
        from alpha.meta_model import save_calibration_artifact

        save_calibration_artifact(strong)
        saved_mod = sys.modules.pop("alpha.meta_model", None)
        try:
            with patch("market.compliance.run_sebi_live_preflight", return_value=ok_sebi):
                c_cold = evaluate_live_graduation_scorecard(
                    account_id="ACC-STRICT",
                    min_shadow_trades=5,
                    verify_live_sebi_preflight=True,
                )
            chk = {c.check_id: c for c in c_cold.checks}["alpha_purged_oos_validation"]
            assert chk.passed is True
            assert abs(float(chk.details["brier_skill_score_causal"]) - 0.012) < 1e-6
            assert abs(float(chk.details["expected_calibration_error"]) - 0.025) < 1e-6
        finally:
            if saved_mod is not None:
                sys.modules["alpha.meta_model"] = saved_mod
    finally:
        ol.close_orders_db()
        obs.clear_metrics()


def test_shadow_tco_compute_bridge_and_gg4_lockout_isolation(tmp_path, monkeypatch):
    """
    Verify:
    1. Control-plane graduation_gate reads compute_telemetry.json shadow/discovery/gg4_trace state
       and flags `compute_env_mismatch` when control and compute diverge.
    2. ComputeWorkerRunner._load_worker_env loads credentials outside test mode.
    3. NEUTRAL direction and GG4_INDEX sleeves are isolated from directional naked-scalp lockouts.
    """
    import time as _time
    from config.constants import IST
    from engine.alert_model import AutoAlert
    from engine.compute_telemetry import compute_telemetry_path
    from engine.gg4_trace import record_gg4_decision_trace, reset_gg4_trace_cache
    from engine.learning_engine import (
        is_alert_exempt_from_symbol_lockout,
        pattern_learning_engine,
    )
    from engine.alert_scrutiny import alert_scrutiny_auditor  # noqa: F401
    from engine.signal_policy import evaluate_candidate_policy
    from engine.storage.atomic_json import atomic_write_json
    from engine.worker_runner import ComputeWorkerRunner

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p6_bridge"))
    monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "control")
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_GG4_DESK")
    ol.close_orders_db()
    reset_gg4_trace_cache()
    try:
        record_gg4_decision_trace(
            sleeve="S2_PM_PB_CR",
            underlying="NIFTY",
            skip_reason="VRP_NON_POSITIVE:-2.5",
        )
        atomic_write_json(
            compute_telemetry_path(),
            {
                "ts": _time.time(),
                "pid": 99999,
                "process_role": "compute",
                "paper_shadow": {
                    "enabled": False,
                    "allow_non_gg4": False,
                    "open_positions_count": 0,
                },
                "discovery_profile": "INDEX_SCREENER_DESK",
                "gg4_trace_summary": {
                    "total_skips": 4,
                    "by_sleeve": {"S2_PM_PB_CR": 4},
                    "top_reasons": [
                        {
                            "sleeve": "S2_PM_PB_CR",
                            "underlying": "NIFTY",
                            "reason": "VRP_NON_POSITIVE",
                            "count": 4,
                        }
                    ],
                },
            },
            compact=True,
        )

        card = evaluate_live_graduation_scorecard(
            account_id="ACC-BRIDGE",
            verify_live_sebi_preflight=False,
        )
        tco_chk = {c.check_id: c for c in card.checks}["execution_tco_slippage_parity"]
        assert tco_chk.details["compute_shadow_telemetry_available"] is True
        assert tco_chk.details["auto_paper_shadow_enabled"] is False
        assert tco_chk.details["focus_profile"] == "INDEX_SCREENER_DESK"
        assert tco_chk.details["compute_env_mismatch"] is True
        assert tco_chk.details["gg4_trace_summary"]["total_skips"] == 4
        assert any("mismatch" in b.lower() for b in card.blockers)

        # ComputeWorkerRunner._load_worker_env invokes config.credentials.load_all outside test mode
        monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
        monkeypatch.delenv("DEPLOY_MODE", raising=False)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        called = []
        with patch("config.credentials.load_all", side_effect=lambda: called.append(True)):
            ComputeWorkerRunner._load_worker_env()
        assert called == [True]

        # Directional Two-Strike Lockout on SENSEX:BULLISH must NOT lock out NEUTRAL or GG4 sleeves
        pattern_learning_engine.clear_symbol_lockout("SENSEX")
        pattern_learning_engine.set_symbol_lockout("SENSEX", direction="BULLISH", reason="strike1")
        pattern_learning_engine.set_symbol_lockout("SENSEX", direction="BULLISH", reason="strike2")

        locked_bull, _ = pattern_learning_engine.is_symbol_locked_out("SENSEX", direction="BULLISH")
        locked_neut, _ = pattern_learning_engine.is_symbol_locked_out("SENSEX", direction="NEUTRAL")
        assert locked_bull is True
        assert locked_neut is False

        now_iso = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        spread_payload = {
            "strategy_name": "BULL_PUT_SPREAD",
            "flow_type": "NET_CREDIT",
            "risk_reward_ratio": 0.45,
            "net_cashflow": -900.0,
            "pricing_provenance": "LIVE_CHAIN",
            "golden_goose_sleeve": "S2_PM_PB_CR",
            "legs": [
                {
                    "symbol": "BSE:SENSEX26D1783500PE",
                    "option_type": "PE",
                    "strike": 83500.0,
                    "side": "SELL",
                    "premium": 30.0,
                    "quantity": 60,
                },
                {
                    "symbol": "BSE:SENSEX26D1783300PE",
                    "option_type": "PE",
                    "strike": 83300.0,
                    "side": "BUY",
                    "premium": 15.0,
                    "quantity": 60,
                },
            ],
        }
        s2_alert = AutoAlert(
            alert_id="test-s2-lockout-exempt",
            alert_type="INITIAL_BALANCE_BREAKOUT",
            stage="IGNITED",
            symbol="SENSEX",
            exchange="BFO",
            segment="FNO_INDEX",
            direction="BULLISH",
            derivative_type="SPREAD",
            preferred_vehicle="DEFINED_RISK_SPREAD",
            headline="S2 lockout exempt test",
            summary="S2 test",
            ltp=83550.0,
            trigger_level=83550.0,
            target_level=83850.0,
            stop_loss=83300.0,
            strike=83500.0,
            option_type="PE",
            contract_symbol="BSE:SENSEX26D1783500PE",
            expiry_date="2026-12-17",
            lot_size=60,
            underlying_spot=83550.0,
            option_premium=15.0,
            confidence=85,
            created_at=now_iso,
            is_live=True,
            environment="LIVE",
            actionable_plan={
                "action": "EXECUTE_BULL_PUT_SPREAD",
                "preferred_vehicle": "DEFINED_RISK_SPREAD",
                "golden_goose_sleeve": "S2_PM_PB_CR",
                "hedged_spread": spread_payload,
                "entry_price": 15.0,
                "stop_loss": 28.5,
                "target_1": 6.0,
            },
            metrics={
                "strategy": "BULL_PUT_SPREAD",
                "golden_goose_sleeve": "S2_PM_PB_CR",
                "calibration_tier": "GOLDEN_GOOSE_VERIFIED",
                "conviction_tier": "APEX_CONFLUENCE",
                "net_credit": 900.0,
                "hedged_spread": spread_payload,
            },
        )
        assert is_alert_exempt_from_symbol_lockout(s2_alert) is True
        pol = evaluate_candidate_policy(alert=s2_alert)
        assert pol.blocking_gate is None or pol.blocking_gate.gate_name != "LEARNING_LOCKOUT_GATE"

        # scan_initial_balance_setups(indices_only=True) must exclude equity targets
        from engine.auto_alert_engine import AutoAlertEngine

        ae = AutoAlertEngine.__new__(AutoAlertEngine)
        seen_evals: list[str] = []
        ae._watched_indices = ["NIFTY", "BANKNIFTY", "SENSEX"]
        ae.watched_equities = ["RELIANCE", "TCS"]
        ae._pool_tls = None
        ae.resolve_symbol_exchange = lambda s: "BSE" if "SENSEX" in s else "NSE"
        ae.resolve_quote_ltp = lambda s, quotes_map=None: 0.0
        ae._get_cycle_ohlcv = lambda *a, **kw: None
        ae._map_nonblocking = lambda items, fn, **kw: [seen_evals.extend(items) or []]
        monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_SCREENER_DESK")
        ae.scan_initial_balance_setups(indices_only=True)
        assert seen_evals
        assert set(seen_evals) <= {"NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"}
        assert "RELIANCE" not in seen_evals and "TCS" not in seen_evals
    finally:
        pattern_learning_engine.clear_symbol_lockout("SENSEX")
        reset_gg4_trace_cache()
        ol.close_orders_db()


def test_graduation_reads_consolidated_oms_component_migration_version(tmp_path, monkeypatch):
    """Consolidated oms.db keeps PRAGMA user_version=0 and tracks orders v3 in _schema_migrations."""
    from storage.consolidated_topology import get_component_schema_version

    data_dir = tmp_path / "p6_cons"
    data_dir.mkdir(parents=True, exist_ok=True)
    oms_path = data_dir / "oms.db"
    oms_path.touch()

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(data_dir))
    monkeypatch.setenv("CHANAKYA_USE_CONSOLIDATED_DBS", "1")
    ol.close_orders_db()
    try:
        ol._init_orders_db()
        with ol._get_orders_db() as conn:
            assert int(conn.execute("PRAGMA user_version").fetchone()[0] or 0) == 0
            assert (
                get_component_schema_version(conn, component="orders", fallback_user_version=False)
                == 3
            )

        card = evaluate_live_graduation_scorecard(
            account_id="ACC-CONS",
            verify_live_sebi_preflight=False,
        )
        by_id = {c.check_id: c for c in card.checks}
        oms_chk = by_id["oms_schema_and_clean_inflight"]
        assert oms_chk.passed is True
        assert oms_chk.details["db_schema_version"] == 3
        assert oms_chk.details["schema_source"] == "component_migrations"
        assert oms_chk.details["db_file"] == "oms.db"

        # Fail closed if the consolidated DB is missing its 'orders' migration row even if user_version >= 3
        with ol._get_orders_db() as conn:
            conn.execute("DELETE FROM _schema_migrations WHERE component = 'orders'")
            conn.execute("PRAGMA user_version = 3")
            conn.commit()
            assert (
                get_component_schema_version(conn, component="orders", fallback_user_version=False)
                == 0
            )
    finally:
        ol.close_orders_db()
