"""Phase 4 regression tests: Execution Alpha SOR, Feb 2027 CAS OMS carry-over, TCO & Spread Margin."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
import uuid

import pytest

from config.constants import IST_ZONE
import engine.order_lifecycle as ol
from engine.margin_engine import (
    OptionSpreadLeg,
    calculate_spread_margin,
    compute_capital_efficiency_metrics,
)
from engine.smart_order_router import (
    build_smart_execution_plan,
    check_cas_order_eligibility,
    execute_marketable_limit_chase,
    round_price_to_tick,
)
from storage.state_db import (
    mark_order_carried_to_cas,
    reconcile_cas_carryover_orders,
    record_execution_tco,
    summarize_execution_tco,
)


def test_round_price_to_tick_and_cas_routing_guards():
    assert round_price_to_tick(251.13, 0.05) == pytest.approx(251.15)
    assert round_price_to_tick(142.34, 0.01) == pytest.approx(142.34)

    with patch(
        "engine.smart_order_router.get_exchange_freeze_limit",
        return_value=1800,
    ):
        plan = build_smart_execution_plan(
            symbol="RELIANCE",
            side="BUY",
            total_quantity=10,
            ltp=2510.13,
            bid_price=2509.82,
            ask_price=2510.33,
            lot_size=1,
            segment="EQUITY_INTRADAY",
        )
    # Canonical tick size from symbol_master must snap peg_limit_price cleanly
    assert plan.peg_limit_price == pytest.approx(
        round_price_to_tick(plan.peg_limit_price, plan.tick_size)
    )
    assert plan.arrival_price == pytest.approx(2510.13)
    assert plan.tick_size > 0

    cas_limit_dt = datetime(2027, 2, 8, 15, 37, 0, tzinfo=IST_ZONE)
    ok_mkt, ph_mkt, reason_mkt = check_cas_order_eligibility(
        "INFY", order_type="MARKET", segment="EQUITY_INTRADAY", ref_dt=cas_limit_dt
    )
    assert ok_mkt is False
    assert ph_mkt == "CAS_ORDER_ENTRY_LIMIT_ONLY"
    assert "LIMIT" in reason_mkt

    ok_lim, ph_lim, _ = check_cas_order_eligibility(
        "INFY", order_type="LIMIT", segment="EQUITY_INTRADAY", ref_dt=cas_limit_dt
    )
    assert ok_lim is True
    assert ph_lim == "CAS_ORDER_ENTRY_LIMIT_ONLY"

    ok_opt, _, _ = check_cas_order_eligibility(
        "NFO:NIFTY27FEB24000CE",
        order_type="MARKET",
        segment="OPTIONS",
        ref_dt=cas_limit_dt,
    )
    assert ok_opt is True

    with patch(
        "engine.smart_order_router.get_exchange_freeze_limit",
        return_value=1800,
    ):
        blocked_plan = build_smart_execution_plan(
            symbol="INFY",
            side="BUY",
            total_quantity=10,
            ltp=1500.0,
            lot_size=1,
            segment="EQUITY_INTRADAY",
            order_type="MARKET",
            ref_dt=datetime(2027, 2, 8, 15, 30, 30, tzinfo=IST_ZONE),
        )
    assert blocked_plan.auto_submit_ready is False
    assert blocked_plan.cas_phase == "CAS_REF_PRICE_TRANSITION"


def test_limit_chase_implementation_shortfall_attribution():
    res = execute_marketable_limit_chase(
        symbol="NIFTY26DEC24500CE",
        side="BUY",
        quantity=65,
        ltp=120.0,
        bid_price=119.5,
        ask_price=120.5,
        tick_size=0.05,
        max_slippage_bps=50.0,
        place_fn=lambda px, qty: {
            "order_id": "ORD-1",
            "status": "COMPLETE",
            "filled_quantity": qty,
            "average_price": 120.30,
        },
        sleep_fn=lambda _: None,
    )
    assert res.status == "FILLED"
    assert res.arrival_price == pytest.approx(120.0)
    # +0.30 / 120.0 * 10000 = +25.0 bps
    assert res.implementation_shortfall_bps == pytest.approx(25.0)
    assert res.mpp_cap_price == pytest.approx(120.6)


def test_cas_order_carryover_lifecycle_and_tco_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "phase4_data"))
    ol.close_orders_db()
    try:
        ol._init_orders_db()
        assert ol.ORDER_SCHEMA_VERSION == 3

        assert ol.is_valid_order_transition("OPEN", "CARRIED_TO_CAS") is True
        assert ol.is_valid_order_transition("CARRIED_TO_CAS", "PARTIALLY_FILLED") is True
        assert ol.is_valid_order_transition("CARRIED_TO_CAS", "FILLED") is True
        assert ol.is_valid_order_transition("CARRIED_TO_CAS", "EXPIRED") is True
        assert ol.is_valid_order_transition("CARRIED_TO_CAS", "OPEN") is False

        oid_fill = f"LIVE-{uuid.uuid4().hex[:8].upper()}"
        oid_exp = f"LIVE-{uuid.uuid4().hex[:8].upper()}"
        now_iso = datetime(2027, 2, 8, 15, 29, 0, tzinfo=IST_ZONE).isoformat()
        with ol._get_orders_db() as conn:
            for idx, (oid, sym, b_oid) in enumerate(
                [(oid_fill, "RELIANCE", "FY-CAS-1"), (oid_exp, "TCS", "FY-CAS-2")]
            ):
                conn.execute(
                    """
                    INSERT INTO orders_ledger (
                        order_id, idempotency_key, symbol, exchange, segment, side,
                        quantity, price, order_type, product, mode, status,
                        broker_order_id, account_id, created_at, updated_at
                    ) VALUES (?, ?, ?, 'NSE', 'EQUITY', 'BUY', 10, 1500.0, 'LIMIT', 'CNC', 'LIVE', 'OPEN', ?, 'ACC-CAS', ?, ?)
                    """,
                    (oid, f"idem-{idx}-{oid}", sym, b_oid, now_iso, now_iso),
                )
            conn.execute(
                """
                INSERT INTO account_risk_reservations (
                    reservation_id, order_id, account_id, symbol, side,
                    reserved_quantity, reserved_cash, status, created_at, updated_at
                ) VALUES ('RES-CAS-2', ?, 'ACC-CAS', 'TCS', 'BUY', 10, 15000.0, 'ACTIVE', ?, ?)
                """,
                (oid_exp, now_iso, now_iso),
            )
            conn.commit()

        m1 = mark_order_carried_to_cas(oid_fill, cas_phase="CAS_ORDER_ENTRY_ALL")
        m2 = mark_order_carried_to_cas(oid_exp, cas_phase="CAS_ORDER_ENTRY_ALL")
        assert m1["updated"] is True
        assert m1["status"] == "CARRIED_TO_CAS"
        assert m2["updated"] is True

        # Stream partial fill update against CARRIED_TO_CAS must succeed cleanly
        upd = ol._apply_fyers_stream_order_update_core(
            {
                "id": "FY-CAS-1",
                "orderTag": oid_fill,
                "status": "COMPLETE",
                "filledQty": 10,
                "tradedPrice": 1498.5,
                "clientId": "ACC-CAS",
            }
        )
        assert upd["updated"] is True
        assert upd["status"] == "FILLED"

        # Remaining CARRIED_TO_CAS expires post-close cleanly and releases reservation
        rec = reconcile_cas_carryover_orders(account_id="ACC-CAS", expire_unfilled_after_close=True)
        assert rec["carried_to_cas_count"] == 1
        assert rec["expired_order_ids"] == [oid_exp]

        with ol._get_orders_db() as conn:
            st_exp = conn.execute(
                "SELECT status FROM orders_ledger WHERE order_id = ?", (oid_exp,)
            ).fetchone()[0]
            res_st = conn.execute(
                "SELECT status FROM account_risk_reservations WHERE order_id = ?", (oid_exp,)
            ).fetchone()[0]
        assert st_exp == "EXPIRED"
        assert res_st == "RELEASED"

        # Verify TCO attribution uses Fyers Prime ₹10 API tariff (eff. 2026-12-24) + charges.py
        tco_row = record_execution_tco(
            order_id=oid_fill,
            account_id="ACC-CAS",
            symbol="NIFTY26DEC24500CE",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=120.0,
            fill_price=120.20,
            broker="FYERS",
            broker_plan="PRIME",
            routing_mode="PASSIVE_PEG",
        )
        assert tco_row["brokerage_inr"] == pytest.approx(10.0)
        assert tco_row["slippage_inr"] == pytest.approx(13.0)
        assert tco_row["total_tco_inr"] >= tco_row["slippage_inr"] + 10.0

        summary = summarize_execution_tco(account_id="ACC-CAS")
        assert summary["trade_count"] == 1
        assert summary["total_brokerage_inr"] == pytest.approx(10.0)
    finally:
        ol.close_orders_db()


def test_spread_margin_relief_expiry_elm_and_calendar_trap():
    # Defined-risk Bull Call Spread on NIFTY (non-expiry)
    legs_bull_call = [
        OptionSpreadLeg(
            symbol="NIFTY26DEC24500CE",
            side="BUY",
            option_type="CE",
            strike=24500.0,
            quantity=65,
            price=180.0,
            expiry="2026-12-08",
        ),
        OptionSpreadLeg(
            symbol="NIFTY26DEC24700CE",
            side="SELL",
            option_type="CE",
            strike=24700.0,
            quantity=65,
            price=80.0,
            expiry="2026-12-08",
        ),
    ]
    non_exp = calculate_spread_margin(
        legs_bull_call,
        underlying_spot=24500.0,
        is_expiry_day=False,
    )
    assert non_exp.is_defined_risk is True
    assert non_exp.is_calendar_spread_trap is False
    assert non_exp.hedge_margin_benefit_inr > 0.0
    assert non_exp.capital_efficiency_ratio > 1.5
    assert non_exp.expiry_additional_elm_inr == 0.0

    # On expiry day: 2% ELM (0.02 * 24500 * 65 = 31,850) must be enforced without waiver
    on_exp = calculate_spread_margin(
        legs_bull_call,
        underlying_spot=24500.0,
        is_expiry_day=True,
    )
    expected_elm = 0.02 * 24500.0 * 65
    assert on_exp.expiry_additional_elm_inr == pytest.approx(expected_elm)
    assert on_exp.hedged_margin_inr >= expected_elm

    # Calendar Spread Trap on expiry day: cross-expiry revokes hedge relief completely
    cal_legs = [
        OptionSpreadLeg(
            symbol="NIFTY26DEC24500CE",
            side="SELL",
            option_type="CE",
            strike=24500.0,
            quantity=65,
            price=95.0,
            expiry="2026-12-08",
        ),
        OptionSpreadLeg(
            symbol="NIFTY26DEC24500CE_NEXT",
            side="BUY",
            option_type="CE",
            strike=24500.0,
            quantity=65,
            price=210.0,
            expiry="2026-12-15",
        ),
    ]
    cal_trap = calculate_spread_margin(
        cal_legs,
        underlying_spot=24500.0,
        is_expiry_day=True,
        is_calendar_spread=True,
    )
    assert cal_trap.is_calendar_spread_trap is True
    assert cal_trap.hedge_margin_benefit_inr == 0.0
    assert cal_trap.capital_efficiency_ratio == pytest.approx(1.0)

    eff = compute_capital_efficiency_metrics(
        non_exp,
        available_cash=200_000.0,
        expected_gross_pnl_inr=3_500.0,
        estimated_tco_inr=120.0,
        holding_days=3.0,
    )
    assert eff["net_expected_pnl_inr"] == pytest.approx(3_380.0)
    assert eff["return_on_margin_pct"] > 0.15
    assert eff["is_efficient"] is True
