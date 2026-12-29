"""
tests/test_phase1a_pre_monday_safety.py
────────────────────────────────────────
Phase 1A Pre-Monday (Dec 7, 2026) Safety & SEBI Compliance Regression Tests:
  - B1: modify_order_intent live pretrade signature & is_eligible check
  - B2: multi_leg_executor short-first unwind & OPEN cancellation invariant
  - B3: SESSION_FOCUS_MODE="FNO_ONLY" default alignment
  - B4: SEBI -200 App ID, Static IP egress verification, 06:30 IST 2FA check, offlineOrder=False
  - B5: NSE sub-250 0.01 tick vs index 0.05, canonical 16-char broker_order_tag & exact auth-retry match
  - B10 & F&O Guards: rule_schedule timings, FYERS_PLAN="PRIME", F&O ban, ITM/ATM T-4 physical settlement, expiry +2% ELM
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import MagicMock

import pytest

from brokers.base import OrderRequest, OrderResponse
from brokers.fyers import FyersAPI, round_price_to_tick
from config.constants import IST, SESSION_FOCUS_MODE
from config.discovery_policy import get_discovery_policy
from engine.defined_risk_spreads import DefinedRiskSpread, SpreadLeg
from engine.multi_leg_executor import (
    ChildLegExecution,
    _unwind_filled_hedges,
    execute_defined_risk_spread,
)
from engine.order_lifecycle import (
    OrderIntent,
    modify_order_intent,
    preview_order_intent,
    _get_orders_db,
)
from engine.pretrade import PreTradeValidationResult, validate_pretrade
from engine.smart_order_router import get_intraday_volume_profile, resolve_tick_size
from market.compliance import (
    assert_sebi_live_arming_compliant,
    canonical_broker_order_tag,
    check_daily_2fa_session_readiness,
    enforce_offline_order_false,
    validate_algo_app_id,
    verify_egress_static_ip,
)


# ── B1: Live modify_order_intent ─────────────────────────────────────────────


def _seed_live_open_order(tmp_path, monkeypatch, order_id: str = "LIVE-MODTEST0001") -> str:
    db_path = tmp_path / "orders.db"
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: db_path)
    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "1")
    monkeypatch.setattr("engine.modes.assert_live_execution_allowed", lambda: None)

    from engine.order_lifecycle import _init_orders_db

    _init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO orders_ledger (
                order_id, idempotency_key, preview_hash, symbol, exchange, segment, side,
                quantity, price, order_type, product, status, mode,
                broker_order_id, account_id, charges_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                f"idemp-{order_id}",
                f"hash-{order_id}",
                "NIFTY26DEC24500CE",
                "NFO",
                "OPT",
                "BUY",
                75,
                120.0,
                "LIMIT",
                "NRML",
                "OPEN",
                "EXECUTE",
                "BRK-MOD-1",
                "TEST_ACC",
                "{}",
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
    return order_id


def test_b1_live_modify_order_intent_allowed(tmp_path, monkeypatch):
    oid = _seed_live_open_order(tmp_path, monkeypatch, "LIVE-MODOK1234567")
    mock_broker = MagicMock()
    mock_broker.account_id = "TEST_ACC"
    mock_broker.modify_order.return_value = OrderResponse(
        order_id="BRK-MOD-1", status="OPEN", message="Modified"
    )
    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: mock_broker)
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "fyers")
    monkeypatch.setattr(
        "engine.pretrade.validate_pretrade",
        lambda **kw: PreTradeValidationResult(
            correlation_id="cid-ok",
            symbol=kw["symbol"],
            side=kw["side"],
            quantity=kw["quantity"],
            price=kw["price"],
            order_type=kw["order_type"],
            segment=kw["segment"],
            broker=None,
            account=None,
            user=None,
            strategy=None,
            is_eligible=True,
            blocking_reasons=[],
            warnings=[],
        ),
    )

    updated = modify_order_intent(oid, new_price=125.5, skip_session_check=True)
    assert updated.price == 125.5
    mock_broker.modify_order.assert_called_once()


def test_b1_live_modify_order_intent_pretrade_blocked(tmp_path, monkeypatch):
    oid = _seed_live_open_order(tmp_path, monkeypatch, "LIVE-MODBLK12345")
    mock_broker = MagicMock()
    mock_broker.account_id = "TEST_ACC"
    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: mock_broker)
    monkeypatch.setattr(
        "engine.pretrade.validate_pretrade",
        lambda **kw: PreTradeValidationResult(
            correlation_id="cid-blk",
            symbol=kw["symbol"],
            side=kw["side"],
            quantity=kw["quantity"],
            price=kw["price"],
            order_type=kw["order_type"],
            segment=kw["segment"],
            broker=None,
            account=None,
            user=None,
            strategy=None,
            is_eligible=False,
            blocking_reasons=["Circuit band violated"],
            warnings=[],
        ),
    )

    with pytest.raises(ValueError, match="Circuit band violated"):
        modify_order_intent(oid, new_price=9999.0, skip_session_check=True)
    mock_broker.modify_order.assert_not_called()


def test_b1_live_modify_order_intent_broker_rejected(tmp_path, monkeypatch):
    oid = _seed_live_open_order(tmp_path, monkeypatch, "LIVE-MODREJ12345")
    mock_broker = MagicMock()
    mock_broker.account_id = "TEST_ACC"
    mock_broker.modify_order.return_value = OrderResponse(
        order_id="BRK-MOD-1", status="REJECTED", message="Tick size error"
    )
    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: mock_broker)
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "fyers")
    monkeypatch.setattr(
        "engine.pretrade.validate_pretrade",
        lambda **kw: PreTradeValidationResult(
            correlation_id="cid-ok",
            symbol=kw["symbol"],
            side=kw["side"],
            quantity=kw["quantity"],
            price=kw["price"],
            order_type=kw["order_type"],
            segment=kw["segment"],
            broker=None,
            account=None,
            user=None,
            strategy=None,
            is_eligible=True,
        ),
    )

    with pytest.raises(RuntimeError, match="Tick size error"):
        modify_order_intent(oid, new_price=124.0, skip_session_check=True)


# ── B2: Multi-leg Iron Condor Short-First Unwind Invariant ───────────────────


def _make_iron_condor() -> DefinedRiskSpread:
    return DefinedRiskSpread(
        strategy_name="IRON_CONDOR",
        underlying="NIFTY",
        spot_price=24500.0,
        lot_size=75,
        legs=[
            SpreadLeg("NIFTY26DEC24000PE", "PE", 24000.0, "BUY", 20.0, 75, 75),
            SpreadLeg("NIFTY26DEC25000CE", "CE", 25000.0, "BUY", 22.0, 75, 75),
            SpreadLeg("NIFTY26DEC24300PE", "PE", 24300.0, "SELL", 85.0, 75, 75),
            SpreadLeg("NIFTY26DEC24700CE", "CE", 24700.0, "SELL", 88.0, 75, 75),
        ],
        net_debit_or_credit=-9825.0,
        max_profit=9825.0,
        max_loss=12675.0,
        risk_reward_ratio=0.78,
        breakeven_points=[24169.0, 24831.0],
        capital_required=150000.0,
        sentiment="NEUTRAL",
        thesis="IC B2 test",
    )


def test_b2_iron_condor_closes_short1_before_unwinding_buy_wings(monkeypatch):
    ic = _make_iron_condor()
    seq = []

    def mock_preview(**kw):
        return MagicMock(order_id=f"ord-{kw['symbol']}-{kw['side']}", preview_hash="h")

    def mock_exec(oid: str) -> OrderIntent:
        if "24700CE" in oid:
            return OrderIntent(
                order_id=oid,
                idempotency_key=f"k-{oid}",
                symbol="NIFTY26DEC24700CE",
                side="SELL",
                quantity=75,
                price=88.0,
                status="REJECTED",
            )
        return OrderIntent(
            order_id=oid,
            idempotency_key=f"k-{oid}",
            symbol=oid.split("-")[1],
            side=oid.split("-")[2],
            quantity=75,
            price=50.0,
            status="FILLED",
            broker_order_id=f"BRK-{oid}",
        )

    def mock_unwind(sym: str, qty: int, side: str) -> bool:
        seq.append((sym, side, qty))
        return True

    monkeypatch.setattr("engine.multi_leg_executor.preview_order_intent", mock_preview)
    monkeypatch.setattr("engine.multi_leg_executor.confirm_order_intent", lambda o, h: None)
    monkeypatch.setattr("engine.multi_leg_executor.create_spread_order_record", lambda **kw: None)
    monkeypatch.setattr(
        "engine.multi_leg_executor.update_spread_order_status", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        "engine.multi_leg_executor.link_child_order_to_spread", lambda *a, **kw: None
    )

    res = execute_defined_risk_spread(ic, executor_fn=mock_exec, unwind_fn=mock_unwind)
    assert res.status == "LEGGING_FAILED_UNWOUND"
    assert res.unwind_performed is True
    # Short leg 24300PE MUST be closed (BUY) FIRST before either BUY wing is unwound (SELL)
    assert seq[0] == ("NIFTY26DEC24300PE", "BUY", 75)
    assert set(seq[1:]) == {("NIFTY26DEC24000PE", "SELL", 75), ("NIFTY26DEC25000CE", "SELL", 75)}


def test_b2_iron_condor_cancels_open_short2_and_preserves_hedges_on_short_close_timeout(
    monkeypatch,
):
    ic = _make_iron_condor()
    calls = {"cancel": [], "unwind": [], "alert": [], "disarm": []}

    def mock_exec(oid: str) -> OrderIntent:
        if "24700CE" in oid:
            return OrderIntent(
                order_id=oid,
                idempotency_key=f"k-{oid}",
                symbol="NIFTY26DEC24700CE",
                side="SELL",
                quantity=75,
                price=88.0,
                status="OPEN",
                broker_order_id="BRK-OPEN-SHORT2",
            )
        return OrderIntent(
            order_id=oid,
            idempotency_key=f"k-{oid}",
            symbol=oid.split("-")[1],
            side=oid.split("-")[2],
            quantity=75,
            price=50.0,
            status="FILLED",
            broker_order_id=f"BRK-{oid}",
        )

    def mock_cancel(leg: ChildLegExecution) -> str:
        calls["cancel"].append(leg.symbol)
        return "CANCELLED"

    def mock_unwind(sym: str, qty: int, side: str) -> bool:
        calls["unwind"].append((sym, side, qty))
        if side == "BUY":
            # Simulates timeout closing filled Short 1!
            return False
        raise AssertionError("MUST NOT unwind BUY wing while short leg remains open/unclosed!")

    monkeypatch.setattr(
        "engine.multi_leg_executor.preview_order_intent",
        lambda **kw: MagicMock(order_id=f"ord-{kw['symbol']}-{kw['side']}", preview_hash="h"),
    )
    monkeypatch.setattr("engine.multi_leg_executor.confirm_order_intent", lambda o, h: None)
    monkeypatch.setattr("engine.multi_leg_executor.create_spread_order_record", lambda **kw: None)
    monkeypatch.setattr(
        "engine.multi_leg_executor.update_spread_order_status", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        "engine.multi_leg_executor.link_child_order_to_spread", lambda *a, **kw: None
    )

    res = execute_defined_risk_spread(
        ic,
        executor_fn=mock_exec,
        unwind_fn=mock_unwind,
        cancel_fn=mock_cancel,
        alert_fn=lambda k, d: calls["alert"].append(k),
        disarm_fn=lambda s: calls["disarm"].append(s),
    )
    assert calls["cancel"] == ["NIFTY26DEC24700CE"]
    assert res.status == "UNKNOWN_FREEZE"
    assert res.unwind_performed is False
    assert calls["unwind"] == [("NIFTY26DEC24300PE", "BUY", 75)]
    assert calls["alert"] == ["MULTI_LEG_UNKNOWN_SHORT_EXPOSURE"]
    assert calls["disarm"] == ["IRON_CONDOR"]


def test_b2_unwind_filled_hedges_refuses_while_short_active():
    buy_leg = ChildLegExecution(
        0, "NIFTY26DEC24000PE", "PE", 24000.0, "BUY", 75, 20.0, order_id="O1", status="FILLED"
    )
    short_leg = ChildLegExecution(
        1, "NIFTY26DEC24300PE", "PE", 24300.0, "SELL", 75, 85.0, order_id="O2", status="FILLED"
    )
    ok = _unwind_filled_hedges([buy_leg], custom_unwind_fn=lambda *a: True, short_legs=[short_leg])
    assert ok is False


# ── B3: Discovery Focus Default ──────────────────────────────────────────────


def test_b3_default_discovery_focus_is_fno_only(monkeypatch):
    monkeypatch.delenv("SESSION_FOCUS_MODE", raising=False)
    assert SESSION_FOCUS_MODE == "FNO_ONLY"
    assert get_discovery_policy().profile == "FNO_ONLY"


# ── B4: SEBI Algo -200, Static IP, 2FA, offlineOrder=False ───────────────────


def test_b4_sebi_compliance_checks(monkeypatch):
    # App ID enforcement
    assert validate_algo_app_id("ABC123-100", trading_mode="EXECUTE").passed is False
    assert validate_algo_app_id("ABC123-100", trading_mode="SHADOW").passed is True
    assert validate_algo_app_id("ABC123-200", trading_mode="EXECUTE").passed is True

    # Static IP check
    ip_ok = verify_egress_static_ip(
        "13.232.10.20", fetcher=lambda: "13.232.10.20", trading_mode="EXECUTE"
    )
    assert ip_ok.passed is True
    ip_bad = verify_egress_static_ip(
        "13.232.10.20", fetcher=lambda: "103.50.1.99", trading_mode="EXECUTE"
    )
    assert ip_bad.passed is False
    assert "LOCAL_DEV_WORKSTATION" == ip_bad.details["environment"]

    # LIVE arming guard fails on bad IP or -100 ID
    with pytest.raises(PermissionError, match="-200"):
        assert_sebi_live_arming_compliant(
            app_id="ABC-100", configured_static_ip="13.232.10.20", ip_fetcher=lambda: "13.232.10.20"
        )
    with pytest.raises(PermissionError, match="Egress IP"):
        assert_sebi_live_arming_compliant(
            app_id="ABC-200", configured_static_ip="13.232.10.20", ip_fetcher=lambda: "1.2.3.4"
        )
    assert_sebi_live_arming_compliant(
        app_id="ABC-200", configured_static_ip="13.232.10.20", ip_fetcher=lambda: "13.232.10.20"
    )

    # 2FA 06:30 IST boundary
    mock_broker = MagicMock()
    mock_broker._access_token = "tok"
    mock_broker._token_ts = datetime(2026, 12, 7, 5, 45, tzinfo=IST).timestamp()
    chk_stale = check_daily_2fa_session_readiness(
        broker=mock_broker, now_ist=datetime(2026, 12, 7, 8, 45, tzinfo=IST)
    )
    assert chk_stale.passed is False
    mock_broker._token_ts = datetime(2026, 12, 7, 8, 30, tzinfo=IST).timestamp()
    chk_fresh = check_daily_2fa_session_readiness(
        broker=mock_broker, now_ist=datetime(2026, 12, 7, 8, 45, tzinfo=IST)
    )
    assert chk_fresh.passed is True

    # offlineOrder=False sanitizer
    with pytest.raises(ValueError, match="offlineOrder=True"):
        enforce_offline_order_false({"symbol": "NSE:SBIN-EQ", "qty": 1, "offlineOrder": True})
    san = enforce_offline_order_false({"symbol": "NSE:SBIN-EQ", "qty": 1})
    assert san["offlineOrder"] is False


# ── B5: Sub-250 0.01 Tick, Canonical Tag & Auth-Retry Exact Tag Match ────────


def test_b5_tick_rounding_tags_and_auth_retry_match():
    assert round_price_to_tick(123.456, symbol="NSE:IDEA-EQ") == 123.46
    assert round_price_to_tick(123.456, symbol="NSE:NIFTY26DEC24500CE") == 123.45
    assert resolve_tick_size(120.0, "IDEA") == 0.01
    assert resolve_tick_size(120.0, "NIFTY26DEC24500CE") == 0.05

    t_parent = canonical_broker_order_tag("LIVE-A1B2C3D4E5F60718")
    t_c1 = canonical_broker_order_tag("LIVE-A1B2C3D4E5F60718-C1")
    t_c2 = canonical_broker_order_tag("LIVE-A1B2C3D4E5F60718-C2")
    assert len(t_parent) == 16 and t_parent.isalnum() and t_parent == "LA1B2C3D4E5F6071"
    assert len(t_c1) <= 16 and len(t_c2) <= 16 and t_c1 != t_c2

    # Auth retry in FyersAPI must NOT false-match a different orderTag for same symbol/qty/side
    api = FyersAPI(app_id="TEST-200", secret_key="sec")
    api._access_token = "tok"
    api._token_ts = 9999999999.0
    sdk = MagicMock()
    sdk.place_order.side_effect = [
        {"s": "error", "code": -16, "message": "Could not authenticate"},
        {"s": "ok", "id": "BRK-NEW-TAG"},
    ]
    sdk.orderbook.return_value = {
        "s": "ok",
        "orderBook": [
            {
                "id": "BRK-EARLIER-OTHER",
                "symbol": "NFO:NIFTY26DEC24500CE",
                "qty": 75,
                "side": 1,
                "status": 6,
                "orderTag": "LOTHERORDER12345",
            }
        ],
    }
    api._fyers = sdk
    api._handle_auth_failure = MagicMock(return_value=True)
    resp = api.place_order(
        OrderRequest(
            symbol="NIFTY26DEC24500CE",
            exchange="NFO",
            transaction_type="BUY",
            quantity=75,
            price=120.0,
            order_type="LIMIT",
            product="NRML",
            tag="LIVE-A1B2C3D4E5F60718",
        )
    )
    assert resp.order_id == "BRK-NEW-TAG"
    assert sdk.place_order.call_count == 2


# ── B10 & F&O Pretrade Guards ────────────────────────────────────────────────


def test_b10_prime_plan_default_and_volume_profile(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.delenv("FYERS_PLAN", raising=False)
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: tmp_path / "orders.db")
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "fyers")
    monkeypatch.setattr(
        "engine.order_lifecycle._resolve_order_instrument",
        lambda sym, prod: (
            SimpleNamespace(lot_size=75, tick_size=0.05, symbol=sym, exchange="NFO"),
            "NFO",
            "OPTIONS",
        ),
    )

    intent = preview_order_intent(
        symbol="NIFTY26DEC24500CE",
        side="BUY",
        quantity=75,
        price=120.0,
        order_type="LIMIT",
        exchange="NFO",
    )
    # FYERS Prime API brokerage dropped from Rs 15 to Rs 10/order effective 2026-12-24
    assert intent.charges["brokerage"] == 10.0

    prof_non_exp = get_intraday_volume_profile(
        date(2026, 12, 7), is_derivative=True, expiring_index=False
    )
    assert any(b[0] == "15:30" and b[1] == "15:45" for b in prof_non_exp)
    prof_exp_idx = get_intraday_volume_profile(
        date(2026, 12, 8), is_derivative=True, expiring_index=True
    )
    assert not any(b[0] == "15:30" for b in prof_exp_idx)


def test_b10_fno_ban_physical_settlement_and_expiry_elm(monkeypatch):
    # 1. Stock option ITM / near-ATM blocked inside T-4 even with ample capital (unless unwinding)
    monkeypatch.setattr(
        "market.options.parse_option_symbol",
        lambda sym: {
            "underlying": "RELIANCE",
            "expiry": "2026-12-29",
            "strike": 2500.0,
            "option_type": "CE",
        },
    )
    monkeypatch.setattr("market.fno_ban.get_fno_ban_status", lambda *a, **kw: "ALLOWED")
    monkeypatch.setattr("market.fno_ban.is_in_fno_ban", lambda *a, **kw: False)

    res_itm_blk = validate_pretrade(
        symbol="RELIANCE26DEC2500CE",
        side="BUY",
        quantity=250,
        order_type="LIMIT",
        price=50.0,
        segment="OPT",
        exchange="NFO",
        underlying_spot=2520.0,
        available_cash=5_000_000.0,
        dte=2,
        lot_size=250,
        skip_session_check=True,
    )
    assert res_itm_blk.is_eligible is False
    assert any("Physical Settlement" in r for r in res_itm_blk.blocking_reasons)

    # Unwinding held position is permitted with warning
    res_itm_unwind = validate_pretrade(
        symbol="RELIANCE26DEC2500CE",
        side="SELL",
        quantity=250,
        order_type="LIMIT",
        price=50.0,
        segment="OPT",
        exchange="NFO",
        underlying_spot=2520.0,
        available_cash=5_000_000.0,
        held_quantity=250,
        dte=2,
        lot_size=250,
        skip_session_check=True,
    )
    assert res_itm_unwind.gate_results["sebi_physical_settlement"].passed is True

    # 2. Expiry-day 2% additional ELM enforced in buying_power gate
    monkeypatch.setattr(
        "market.options.parse_option_symbol",
        lambda sym: {
            "underlying": "NIFTY",
            "expiry": "2026-12-08",
            "strike": 24500.0,
            "option_type": "CE",
        },
    )
    # 75 * 24500 * 0.12 = 220,500 without ELM; 0.14 = 257,250 with 2% ELM -> cash 235,000 blocks!
    res_elm = validate_pretrade(
        symbol="NIFTY26DEC24500CE",
        side="SELL",
        quantity=75,
        order_type="LIMIT",
        price=100.0,
        segment="OPT",
        exchange="NFO",
        underlying_spot=24500.0,
        available_cash=235_000.0,
        is_expiry_day=True,
        lot_size=75,
        skip_session_check=True,
    )
    assert res_elm.is_eligible is False
    assert res_elm.gate_results["buying_power"].details["required_margin"] > 235_000.0
