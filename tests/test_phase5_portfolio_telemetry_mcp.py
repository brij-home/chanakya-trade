"""Phase 5 regression tests: Portfolio Allocator, MTM Profit Lock, RED Telemetry & Read-Only MCP."""

from __future__ import annotations

from datetime import datetime

import pytest

from agent.tools import build_registry
from alpha.portfolio_allocator import (
    SleeveBudgetInput,
    allocate_portfolio_sleeves,
    evaluate_mtm_circuit_state,
)
from config.constants import IST_ZONE
import engine.order_lifecycle as ol
from engine.observability import (
    get_current_correlation_id,
    get_registry,
    trace_span,
)
from storage.state_db import record_execution_tco
from web.mcp import MCPServer


def test_portfolio_allocator_zero_futures_cost_gate_and_corr_haircut():
    sleeves = [
        SleeveBudgetInput(
            sleeve_id="VRP_OPTIONS",
            realized_vol_pct=12.0,
            half_kelly_fraction=0.08,
            cost_gate_passed=True,
            recommended_lots=2,
            instrument_class="OPTIONS",
            correlation_group="INDEX_VOL",
        ),
        SleeveBudgetInput(
            sleeve_id="DISPERSION",
            realized_vol_pct=15.0,
            half_kelly_fraction=0.05,
            cost_gate_passed=True,
            recommended_lots=1,
            instrument_class="OPTIONS",
            correlation_group="INDEX_VOL",
        ),
        SleeveBudgetInput(
            sleeve_id="TREND_FUTURES",
            realized_vol_pct=16.0,
            half_kelly_fraction=0.06,
            cost_gate_passed=True,
            recommended_lots=1,
            instrument_class="FUTURES",
            correlation_group="INDEX_DIRECTIONAL",
        ),
        SleeveBudgetInput(
            sleeve_id="UNCALIBRATED_SLEEVE",
            realized_vol_pct=14.0,
            half_kelly_fraction=0.04,
            cost_gate_passed=False,
            recommended_lots=0,
            instrument_class="OPTIONS",
            correlation_group="PAIRS",
        ),
    ]

    non_exp = allocate_portfolio_sleeves(
        sleeves,
        total_capital_inr=1_000_000.0,
        regime_label="RANGE_LOW_VOL",
        is_expiry_day=False,
        zero_futures_policy=True,
        max_portfolio_heat_pct=0.70,
        max_single_sleeve_pct=0.40,
        as_of=datetime(2026, 12, 8, 10, 30, tzinfo=IST_ZONE),
    )
    by_id = {s.sleeve_id: s for s in non_exp.sleeves}

    assert by_id["TREND_FUTURES"].status == "BLOCKED_ZERO_FUTURES"
    assert by_id["TREND_FUTURES"].allocated_capital_inr == 0.0
    assert by_id["UNCALIBRATED_SLEEVE"].status == "BLOCKED_COST_GATE"
    assert by_id["UNCALIBRATED_SLEEVE"].allocated_capital_inr == 0.0
    assert by_id["VRP_OPTIONS"].status == "ACTIVE"
    assert by_id["VRP_OPTIONS"].weight_pct <= 0.40
    assert by_id["DISPERSION"].correlation_haircut_applied is True
    assert non_exp.allocated_heat_pct <= non_exp.effective_max_heat_pct + 1e-4

    on_exp = allocate_portfolio_sleeves(
        sleeves,
        total_capital_inr=1_000_000.0,
        regime_label="RANGE_LOW_VOL",
        is_expiry_day=True,
        zero_futures_policy=True,
        max_portfolio_heat_pct=0.70,
        expiry_elm_reserve_pct=0.15,
    )
    assert on_exp.effective_max_heat_pct < non_exp.effective_max_heat_pct


def test_mtm_daily_loss_cap_and_high_water_profit_lock():
    breach = evaluate_mtm_circuit_state(
        current_mtm_inr=-20_500.0,
        high_water_mtm_inr=5_000.0,
        max_daily_loss_inr=20_000.0,
    )
    assert breach.allocation_halted is True
    assert breach.should_trigger_kill_switch is True
    assert breach.reason == "MAX_DAILY_LOSS_BREACHED"

    armed_ok = evaluate_mtm_circuit_state(
        current_mtm_inr=18_000.0,
        high_water_mtm_inr=25_000.0,
        lock_activation_inr=15_000.0,
        lock_retention_pct=0.60,
    )
    assert armed_ok.profit_lock_armed is True
    assert armed_ok.lock_floor_inr == pytest.approx(15_000.0)
    assert armed_ok.allocation_halted is False

    tripped = evaluate_mtm_circuit_state(
        current_mtm_inr=14_500.0,
        high_water_mtm_inr=25_000.0,
        lock_activation_inr=15_000.0,
        lock_retention_pct=0.60,
    )
    assert tripped.allocation_halted is True
    assert tripped.should_trigger_kill_switch is True
    assert tripped.reason == "HIGH_WATER_PROFIT_LOCK_TRIGGERED"

    halted_plan = allocate_portfolio_sleeves(
        [
            SleeveBudgetInput(
                sleeve_id="VRP_OPTIONS",
                cost_gate_passed=True,
                recommended_lots=1,
            )
        ],
        total_capital_inr=500_000.0,
        current_mtm_inr=14_500.0,
        high_water_mtm_inr=25_000.0,
    )
    assert halted_plan.effective_max_heat_pct == 0.0
    assert halted_plan.sleeves[0].status == "HALTED_MTM"
    assert halted_plan.sleeves[0].allocated_capital_inr == 0.0


def test_observability_trace_span_red_and_queue_age():
    obs = get_registry()
    obs.clear_metrics()
    try:
        assert get_current_correlation_id() is None
        with trace_span("quote_fetch", provider="fyers", symbol="NIFTY") as cid:
            assert cid.startswith("quote_")
            assert get_current_correlation_id() == cid
        assert get_current_correlation_id() is None

        with pytest.raises(ValueError, match="boom"):
            with trace_span("quote_fetch", provider="fyers", symbol="BANKNIFTY"):
                raise ValueError("boom")
        assert get_current_correlation_id() is None

        sample = obs.record_queue_sample(
            "orders_stream",
            depth=450,
            oldest_age_ms=6200.0,
            capacity=500,
            warn_age_ms=5000.0,
        )
        assert sample["queue_age_breach"] is True
        assert sample["utilization_pct"] == pytest.approx(90.0)

        red = obs.get_red_metrics_report(window_seconds=60.0)
        assert red["total_events"] == 2
        assert red["by_journey"]["quote_fetch"]["error_count"] == 1
        assert red["by_journey"]["quote_fetch"]["error_rate_pct"] == pytest.approx(50.0)
        assert red["by_provider"]["fyers"]["count"] == 2
        assert red["by_provider"]["fyers"]["p95_ms"] is not None
        assert len(red["queue_age_alerts"]) == 1
        assert red["overall_status"] == "DEGRADED"
    finally:
        obs.clear_metrics()


def test_mcp_and_tool_registry_read_only_phase5_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p5_mcp_data"))
    ol.close_orders_db()
    obs = get_registry()
    obs.clear_metrics()
    try:
        record_execution_tco(
            order_id="LIVE-MCP-1",
            account_id="ACC-P5",
            symbol="NIFTY26DEC24500CE",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=100.0,
            fill_price=100.10,
            broker="FYERS",
            broker_plan="PRIME",
        )
        with trace_span("paper_order_submit", provider="fyers"):
            pass

        server = MCPServer(registry=build_registry())
        tools_by_name = {t["name"]: t for t in server.get_tools_list()}
        for tname in (
            "get_execution_tco_summary",
            "get_telemetry_red_report",
            "get_portfolio_sleeve_allocation",
        ):
            assert tname in tools_by_name
            assert tools_by_name[tname]["annotations"]["readOnlyHint"] is True
            assert tools_by_name[tname]["annotations"]["destructiveHint"] is False

        uris = {r["uri"] for r in server.get_resources_list()}
        assert {
            "chanakya://execution/tco",
            "chanakya://telemetry/red-slos",
            "chanakya://portfolio/allocation",
        }.issubset(uris)

        tco_res = server.read_resource("chanakya://execution/tco")
        assert tco_res["trade_count"] == 1
        assert tco_res["total_brokerage_inr"] == pytest.approx(15.0)

        red_res = server.read_resource("chanakya://telemetry/red-slos")
        assert red_res["red"]["total_events"] >= 1
        assert "readiness" in red_res

        alloc_res = server.read_resource("chanakya://portfolio/allocation")
        assert alloc_res["zero_futures_policy"] is True
        assert alloc_res["total_capital_inr"] == pytest.approx(500_000.0)
    finally:
        ol.close_orders_db()
        obs.clear_metrics()
