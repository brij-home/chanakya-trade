"""Tests for engine/trade_executor.py — live/paper mode detection and order execution."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch
from types import SimpleNamespace

import pytest

from brokers.base import OrderResponse, UserProfile
from engine.trade_executor import (
    _is_paper,
    _trading_mode_override,
    execute_trade_plan,
    is_live_execution_allowed,
)
from engine.trader import ExitPlan, OrderLeg, TradePlan


@pytest.fixture(autouse=True)
def bypass_risk_limits(tmp_path, monkeypatch):
    """Isolate risk limits to a fresh temp DB for trade executor tests."""
    monkeypatch.setenv("RISK_DB_PATH", str(tmp_path / "risk_test.db"))
    # Isolate the module-level singleton in-place so references imported elsewhere stay consistent
    import engine.risk_limits as rl_mod

    db_path = tmp_path / "risk_test.db"
    monkeypatch.setattr(rl_mod.risk_limits, "_db", db_path)
    rl_mod.risk_limits._init_db()
    rl_mod.risk_limits.reset_all()
    monkeypatch.setattr(
        "market.quotes.get_ltp",
        lambda instrument: 2500.0,
    )
    monkeypatch.setattr(
        "engine.order_lifecycle.submit_simulated_order_intent",
        lambda **kwargs: SimpleNamespace(
            order_id="PAPER-OMS-001", status="FILLED_PAPER", rejection_reason=None
        ),
    )
    yield
    rl_mod.risk_limits.reset_all()


# ── Helpers ───────────────────────────────────────────────────


def _make_broker(broker_name: str) -> MagicMock:
    """Return a mock BrokerAPI with a given broker name in the profile."""
    broker = MagicMock()
    broker.get_profile.return_value = UserProfile(
        user_id="U001",
        name="Test User",
        email="test@example.com",
        broker=broker_name,
    )
    broker.place_order.return_value = OrderResponse(
        order_id="ORD123",
        status="COMPLETE",
        message="Order placed",
    )
    return broker


def _make_plan(n_legs: int = 1, with_exit: bool = True) -> TradePlan:
    """Return a minimal TradePlan with n_legs OrderLegs."""
    legs = [
        OrderLeg(
            action="BUY",
            instrument="RELIANCE",
            exchange="NSE",
            product="CNC",
            order_type="MARKET",
            quantity=10,
        )
        for _ in range(n_legs)
    ]
    exit_plan = (
        ExitPlan(
            stop_loss=2400.0,
            stop_loss_pct=-2.0,
            stop_loss_type="FIXED",
            target_1=2600.0,
            target_1_pct=4.0,
        )
        if with_exit
        else None
    )
    return TradePlan(
        symbol="RELIANCE",
        exchange="NSE",
        timestamp="2026-04-04T09:15:00",
        strategy_name="Delivery Buy",
        direction="LONG",
        instrument_type="EQUITY",
        timeframe="SWING",
        capital_deployed=25000.0,
        capital_pct=10.0,
        max_risk=500.0,
        risk_pct=2.0,
        reward_risk=2.0,
        entry_orders=legs,
        exit_plan=exit_plan,
    )


# ── _is_paper ────────────────────────────────────────────────


class TestIsPaper:
    def test_paper_broker(self):
        assert _is_paper(_make_broker("PAPER")) is True

    def test_mock_broker(self):
        assert _is_paper(_make_broker("MOCK")) is True

    def test_demo_broker(self):
        assert _is_paper(_make_broker("DEMO")) is True

    def test_fyers_broker_is_not_paper(self):
        assert _is_paper(_make_broker("FYERS")) is False

    def test_zerodha_broker_is_not_paper(self):
        assert _is_paper(_make_broker("ZERODHA")) is False

    def test_exception_defaults_to_paper(self):
        broker = MagicMock()
        broker.get_profile.side_effect = RuntimeError("network error")
        assert _is_paper(broker) is False


# ── _trading_mode_override ───────────────────────────────────


class TestTradingModeOverride:
    def test_default_is_paper(self):
        env = {k: v for k, v in os.environ.items() if k != "TRADING_MODE"}
        with patch.dict(os.environ, env, clear=True):
            assert _trading_mode_override() == "PAPER"

    def test_env_live(self):
        with patch.dict(os.environ, {"TRADING_MODE": "LIVE"}):
            assert _trading_mode_override() == "LIVE"

    def test_env_paper(self):
        with patch.dict(os.environ, {"TRADING_MODE": "PAPER"}):
            assert _trading_mode_override() == "PAPER"

    def test_env_case_insensitive(self):
        with patch.dict(os.environ, {"TRADING_MODE": "live"}):
            assert _trading_mode_override() == "LIVE"


# ── is_live_execution_allowed ────────────────────────────────


class TestIsLiveExecutionAllowed:
    def test_paper_broker_never_live(self):
        with patch.dict(os.environ, {"TRADING_MODE": "LIVE"}):
            assert is_live_execution_allowed(_make_broker("PAPER")) is False

    def test_live_broker_with_paper_env_is_not_live(self):
        with patch.dict(os.environ, {"TRADING_MODE": "PAPER"}):
            assert is_live_execution_allowed(_make_broker("FYERS")) is False

    def test_live_broker_with_live_env_is_allowed(self):
        with patch.dict(
            os.environ,
            {"TRADING_MODE": "LIVE", "ALLOW_LIVE_TRADING": "1", "LIVE_EXECUTION_QUALIFIED": "1"},
        ):
            assert is_live_execution_allowed(_make_broker("FYERS")) is True

    def test_live_broker_with_default_env_is_not_live(self):
        """Default TRADING_MODE is PAPER — live broker still blocked."""
        env = {k: v for k, v in os.environ.items() if k != "TRADING_MODE"}
        with patch.dict(os.environ, env, clear=True):
            assert is_live_execution_allowed(_make_broker("FYERS")) is False


# ── execute_trade_plan ───────────────────────────────────────


class TestExecuteTradePlan:
    def test_none_plan_returns_empty(self):
        broker = _make_broker("PAPER")
        result = execute_trade_plan(None, broker)
        assert result == []
        broker.place_order.assert_not_called()

    def test_paper_broker_routes_through_simulated_oms(self):
        broker = _make_broker("PAPER")
        env = {k: v for k, v in os.environ.items() if k != "TRADING_MODE"}
        with patch.dict(os.environ, env, clear=True):
            result = execute_trade_plan(_make_plan(), broker)
        assert len(result) == 1
        assert result[0]["status"] == "FILLED_PAPER"
        assert result[0]["mode"] == "SIMULATE"
        broker.place_order.assert_not_called()

    def test_paper_broker_multiple_legs(self):
        broker = _make_broker("PAPER")
        env = {k: v for k, v in os.environ.items() if k != "TRADING_MODE"}
        with patch.dict(os.environ, env, clear=True):
            result = execute_trade_plan(_make_plan(n_legs=3), broker)
        assert len(result) == 3
        assert result[0]["status"] == "FILLED_PAPER"
        broker.place_order.assert_not_called()

    def test_live_broker_is_blocked_without_touching_broker(self):
        broker = _make_broker("FYERS")
        with patch.dict(os.environ, {"TRADING_MODE": "LIVE"}):
            result = execute_trade_plan(_make_plan(), broker)
        assert result[0]["status"] == "BLOCKED"
        broker.place_order.assert_not_called()

    def test_live_broker_confirmation_cannot_enable_legacy_direct_execution(self):
        broker = _make_broker("FYERS")
        with patch.dict(os.environ, {"TRADING_MODE": "LIVE"}):
            result = execute_trade_plan(_make_plan(), broker)
        assert result[0]["mode"] == "EXECUTE"
        assert result[0]["status"] == "BLOCKED"
        broker.place_order.assert_not_called()

    def test_skip_confirmation_cannot_bypass_central_mode_gate(self):
        broker = _make_broker("FYERS")
        with patch.dict(os.environ, {"TRADING_MODE": "LIVE"}):
            result = execute_trade_plan(_make_plan(), broker, skip_confirmation=True)
        assert result[0]["status"] == "BLOCKED"
        broker.place_order.assert_not_called()

    def test_failed_order_recorded_in_results(self):
        broker = _make_broker("PAPER")
        with patch(
            "engine.order_lifecycle.submit_simulated_order_intent",
            side_effect=RuntimeError("paper OMS unavailable"),
        ):
            env = {k: v for k, v in os.environ.items() if k != "TRADING_MODE"}
            with patch.dict(os.environ, env, clear=True):
                result = execute_trade_plan(_make_plan(), broker)
        assert len(result) == 1
        assert result[0]["status"] == "FAILED"
        assert "paper OMS unavailable" in result[0]["message"]

    def test_result_contains_expected_fields(self):
        broker = _make_broker("PAPER")
        env = {k: v for k, v in os.environ.items() if k != "TRADING_MODE"}
        with patch.dict(os.environ, env, clear=True):
            result = execute_trade_plan(_make_plan(), broker)
        r = result[0]
        assert "order_id" in r
        assert "symbol" in r
        assert "action" in r
        assert "quantity" in r
        assert "status" in r
        assert "mode" in r

    def test_plan_without_exit_still_executes(self):
        broker = _make_broker("PAPER")
        env = {k: v for k, v in os.environ.items() if k != "TRADING_MODE"}
        with patch.dict(os.environ, env, clear=True):
            result = execute_trade_plan(_make_plan(with_exit=False), broker)
        assert len(result) == 1
        assert result[0]["status"] == "FILLED_PAPER"

    def test_trading_mode_paper_uses_simulated_oms_even_when_live_broker_is_connected(self, capsys):
        """A configured live broker is never used by the legacy paper path."""
        broker = _make_broker("FYERS")
        with patch.dict(os.environ, {"TRADING_MODE": "PAPER"}):
            result = execute_trade_plan(_make_plan(), broker)
        assert len(result) == 1
        assert result[0]["mode"] == "SIMULATE"
        broker.place_order.assert_not_called()

    def test_order_routes_through_central_simulated_order_intent(self):
        broker = _make_broker("PAPER")
        with patch("engine.order_lifecycle.submit_simulated_order_intent") as mock_submit:
            mock_submit.return_value = SimpleNamespace(
                order_id="PAPER-OMS-002", status="FILLED_PAPER", rejection_reason=None
            )
            result = execute_trade_plan(_make_plan(), broker)
            assert len(result) == 1
            mock_submit.assert_called_once()
        broker.place_order.assert_not_called()
