"""Phase D tests: Smart Order Router OMS/Fyers wiring, read-only MCP brief telemetry, burn-in runner, and chaos recovery."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from brokers.base import Funds, OrderRequest, OrderResponse, Quote
from brokers.fyers import FyersAPI
from engine.alert_postmortem_runner import format_eod_scorecard_telegram, generate_session_scorecard
from engine.defined_risk_spreads import DefinedRiskSpread, SpreadLeg
from engine.graduation_gate import evaluate_live_graduation_scorecard
from engine.multi_leg_executor import execute_defined_risk_spread
from engine.observability import get_registry
from engine.ops_telemetry_brief import (
    collect_readonly_fyers_ops_snapshot,
    format_eod_ops_appendix,
    format_premarket_ops_appendix,
)
import engine.order_lifecycle as ol
from scripts.local_supervisor import SupervisorWatchdog, run_post_crash_recovery
from scripts.shadow_burnin_runner import prepare_shadow_burnin_environment
from storage.state_db import (
    query_recent_daily_mtm_snapshots,
    record_daily_mtm_snapshot,
    summarize_execution_tco,
)


def test_smart_order_router_wired_default_on_paper_and_live_and_fyers(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_sor"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("SMART_ORDER_ROUTER_ENABLED", "1")
    monkeypatch.setenv("FYERS_PLAN", "PRIME")
    monkeypatch.setattr(
        "market.symbol_master.get_symbol_info",
        lambda sym: {"exchange": "NSE", "segment": "EQUITY_INTRADAY", "lot_size": 1},
        raising=False,
    )
    monkeypatch.setattr(
        "market.symbol_master.get_quantity_freeze_info",
        lambda sym, *, segment=None: {"quantity": 5000, "lot_size": 1, "source": "TEST"},
    )

    placed_requests: list[OrderRequest] = []
    ol.close_orders_db()
    try:
        from engine.paper import PaperBroker

        orig_place = PaperBroker.place_order

        def _spy_place(self_brk, req: OrderRequest) -> OrderResponse:
            placed_requests.append(req)
            return orig_place(self_brk, req)

        monkeypatch.setattr(PaperBroker, "place_order", _spy_place)

        prev = ol.preview_order_intent(
            symbol="INFY",
            side="BUY",
            quantity=10,
            price=1800.0,
            order_type="MARKET",
            product="MIS",
            idempotency_key="PHASE-D-SOR-PAPER-1",
        )
        ol.confirm_order_intent(prev.order_id, prev.preview_hash or "")
        ex = ol.execute_order_intent(prev.order_id)
        assert ex.status == "FILLED_PAPER"
        assert len(placed_requests) == 1
        # Naive MARKET must be rewritten to MPP-bounded LIMIT via execute_marketable_limit_chase
        assert placed_requests[0].order_type == "LIMIT"
        assert 1800.0 <= float(placed_requests[0].price or 0.0) <= 1806.35

        # FyersAPI.place_order direct safety clamp: converts MARKET -> type=1 marketable LIMIT
        fake_sdk = MagicMock()
        fake_sdk.place_order.return_value = {"s": "ok", "id": "FY-LIM-1", "message": "ok"}
        brk = FyersAPI()
        monkeypatch.setattr(brk, "is_authenticated", lambda: True)
        monkeypatch.setattr(brk, "_get_order_fyers", lambda: fake_sdk)
        resp = brk.place_order(
            OrderRequest(
                symbol="NIFTY26DEC25000CE",
                exchange="NFO",
                transaction_type="BUY",
                order_type="MARKET",
                product="MIS",
                quantity=75,
                price=120.0,
            )
        )
        assert resp.status == "OPEN"
        sent_payload = fake_sdk.place_order.call_args[0][0]
        assert sent_payload["type"] == 1  # LIMIT, never raw 2 (MARKET)
        assert 120.0 < sent_payload["limitPrice"] <= 120.45

        # Disable toggle -> restores type=2 MARKET pass-through
        monkeypatch.setenv("SMART_ORDER_ROUTER_ENABLED", "0")
        brk.place_order(
            OrderRequest(
                symbol="NIFTY26DEC25000CE",
                exchange="NFO",
                transaction_type="BUY",
                order_type="MARKET",
                product="MIS",
                quantity=75,
                price=120.0,
            )
        )
        assert fake_sdk.place_order.call_args[0][0]["type"] == 2
    finally:
        ol.close_orders_db()


def test_smart_order_router_preserves_live_unknown_freeze_on_timeout(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_sor_live"))
    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "1")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_EXECUTION", "1")
    monkeypatch.setenv("PILOT_ALLOWED_SEGMENTS", "EQUITY_INTRADAY")
    monkeypatch.setenv("PILOT_ALLOWED_PRODUCTS", "MIS")
    monkeypatch.setenv("PILOT_MAX_ORDER_NOTIONAL", "1000000")
    monkeypatch.setenv("SMART_ORDER_ROUTER_ENABLED", "1")
    monkeypatch.setattr(
        "market.symbol_master.get_symbol_info",
        lambda sym: {"exchange": "NSE", "segment": "EQUITY_INTRADAY", "lot_size": 1},
        raising=False,
    )
    monkeypatch.setattr(
        "market.symbol_master.get_quantity_freeze_info",
        lambda sym, *, segment=None: {"quantity": 5000, "lot_size": 1, "source": "TEST"},
    )
    monkeypatch.setattr(
        "market.quotes.get_quote",
        lambda syms: {
            syms[0]: Quote(
                symbol=syms[0],
                last_price=1500.0,
                open=1490.0,
                high=1510.0,
                low=1485.0,
                close=1495.0,
                volume=100000,
                provider="fyers",
                source="WS",
                data_state="LIVE",
            )
        },
    )

    class _TimeoutBroker:
        account_id = "LIVE-TIMEOUT"

        def get_funds(self):
            return Funds(available_cash=500_000.0, used_margin=0.0, total_balance=500_000.0)

        def place_order(self, req: OrderRequest):
            assert req.order_type == "LIMIT"
            raise TimeoutError("504 gateway timeout after marketable limit send")

    ol.close_orders_db()
    try:
        monkeypatch.setattr("brokers.session.get_execution_broker", lambda: _TimeoutBroker())
        monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "FYERS")
        monkeypatch.setattr(
            "engine.pretrade.validate_pretrade",
            lambda *a, **k: SimpleNamespace(
                is_eligible=True, blocking_reasons=[], warnings=[], checks=[]
            ),
        )
        prev = ol.preview_order_intent(
            symbol="INFY",
            side="BUY",
            quantity=10,
            price=1500.0,
            order_type="MARKET",
            product="MIS",
            idempotency_key="PHASE-D-SOR-LIVE-TO-1",
        )
        ol.confirm_order_intent(prev.order_id, prev.preview_hash or "")
        with pytest.raises(RuntimeError, match="UNKNOWN_FREEZE"):
            ol.execute_order_intent(prev.order_id)
        frozen_intent = ol.get_order_intent(prev.order_id)
        assert frozen_intent is not None
        assert frozen_intent.status == "UNKNOWN_FREEZE"
        assert frozen_intent.broker_order_id is None
    finally:
        ol.close_orders_db()


def test_readonly_fyers_mcp_ops_brief_and_burnin_preflight(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_brief"))
    monkeypatch.delenv("TRADING_MODE", raising=False)
    monkeypatch.delenv("LIVE_EXECUTION_QUALIFIED", raising=False)
    ol.close_orders_db()
    obs = get_registry()
    obs.clear_metrics()
    try:
        obs.record_queue_sample("market_event_bus", depth=1, oldest_age_ms=2.5, capacity=16384)
        prep = prepare_shadow_burnin_environment(opening_cash=500_000.0, headless=True)
        assert prep["trading_mode"] == "SIMULATE"
        assert prep["zero_futures_policy"] == "ON"
        assert prep["baseline_initialized"] is not None

        snap = collect_readonly_fyers_ops_snapshot()
        assert snap["read_only"] is True
        assert snap["queues_observed"] >= 1
        pre_txt = format_premarket_ops_appendix(snap)
        eod_txt = format_eod_ops_appendix(snap)
        assert "Read-Only FYERS MCP & Ops Telemetry" in pre_txt
        assert "Burn-In TCO" in pre_txt
        assert "Burn-In Forensics" in eod_txt

        sc = generate_session_scorecard([], session_date="2026-12-05")
        assert "ops_telemetry" in sc
        tg_msg = format_eod_scorecard_telegram(sc)
        assert "Burn-In Forensics" in tg_msg
    finally:
        ol.close_orders_db()
        obs.clear_metrics()


def test_chaos_network_drop_short_first_unwind_and_crash_recovery(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_chaos"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    ol.close_orders_db()
    try:
        # Drill 1: Mid-spread simulated network drop after BUY wings & 1st SELL fill -> 2nd SELL drops
        ic = DefinedRiskSpread(
            strategy_name="PHASE_D_IC",
            underlying="NIFTY",
            spot_price=25000.0,
            lot_size=75,
            legs=[
                SpreadLeg("NIFTY26DEC25300CE", "CE", 25300.0, "BUY", 35.0, 75, 75),
                SpreadLeg("NIFTY26DEC24700PE", "PE", 24700.0, "BUY", 32.0, 75, 75),
                SpreadLeg("NIFTY26DEC25100CE", "CE", 25100.0, "SELL", 110.0, 75, 75),
                SpreadLeg("NIFTY26DEC24900PE", "PE", 24900.0, "SELL", 105.0, 75, 75),
            ],
            net_debit_or_credit=-148.0,
            max_profit=11100.0,
            max_loss=3900.0,
            risk_reward_ratio=2.84,
            breakeven_points=[24800.0, 25200.0],
            capital_required=45000.0,
            sentiment="NEUTRAL",
            thesis="Phase D chaos drill",
        )

        # Track exact execution order: BUY wings -> SELL 1 filled -> SELL 2 raises ConnectionError (network drop) -> short-first unwind closes SELL 1!
        unwind_log: list[tuple[str, int, str]] = []
        call_seq: list[str] = []

        monkeypatch.setattr(
            "engine.multi_leg_executor.preview_order_intent",
            lambda **kw: SimpleNamespace(
                order_id=f"ord-{kw['symbol']}-{kw['side']}", preview_hash="h"
            ),
        )
        monkeypatch.setattr("engine.multi_leg_executor.confirm_order_intent", lambda o, h: None)
        monkeypatch.setattr(
            "engine.pretrade.validate_spread_pretrade",
            lambda *a, **k: SimpleNamespace(
                passed=True,
                details={
                    "total_margin_inr": 45000.0,
                    "expiry_additional_elm_inr": 0.0,
                    "hedge_margin_benefit_inr": 10000.0,
                },
                reason="OK",
            ),
        )

        def _chaos_exec(oid: str):
            call_seq.append(oid)
            if "24900PE-SELL" in oid:
                raise ConnectionError("Simulated 90s Wi-Fi disconnect mid-spread")
            return ol.OrderIntent(
                order_id=oid,
                idempotency_key=f"id-{oid}",
                symbol=oid.split("-")[1],
                side="BUY" if oid.endswith("BUY") else "SELL",
                quantity=75,
                price=50.0,
                status="FILLED_PAPER",
                broker_order_id=f"PAPER-{oid}",
            )

        res = execute_defined_risk_spread(
            spread=ic,
            executor_fn=_chaos_exec,
            unwind_fn=lambda sym, qty, side: unwind_log.append((sym, qty, side)) or True,
        )
        assert res.status == "LEGGING_FAILED_UNWOUND"
        assert res.unwind_performed is True
        # Short leg (NIFTY26DEC25100CE BUY-to-cover) MUST unwind FIRST before protective hedges!
        assert unwind_log[0] == ("NIFTY26DEC25100CE", 75, "BUY")
        assert any(
            sym in ("NIFTY26DEC25300CE", "NIFTY26DEC24700PE") and side == "SELL"
            for sym, _, side in unwind_log[1:]
        )

        # Drill 2: Record MTM peak + simulated crash stale SUBMITTING order -> supervisor recovery cleanly resolves it
        record_daily_mtm_snapshot(
            session_date="2026-12-05",
            account_id="SIMULATED_PAPER_ACCOUNT",
            realized_pnl=1200.0,
            unrealized_pnl=800.0,
            tier_triggered="TRAILING_LOCK_50PCT",
        )
        # Insert an in-flight SUBMITTING order prior to abrupt kill
        with ol._get_orders_db() as conn:
            now_old = "2026-12-05T09:00:00+00:00"
            conn.execute(
                """
                INSERT INTO orders_ledger (
                    order_id, idempotency_key, symbol, exchange, segment, side, quantity, price,
                    order_type, product, status, mode, created_at, updated_at, account_id
                ) VALUES (?, ?, 'NIFTY26DEC25000CE', 'NFO', 'OPTIONS', 'BUY', 75, 100.0,
                          'LIMIT', 'MIS', 'SUBMITTING', 'SIMULATE', ?, ?, 'SIMULATED_PAPER_ACCOUNT')
                """,
                ("CRASH-STALE-1", "k-crash-1", now_old, now_old),
            )
            conn.commit()

        rec_summary = run_post_crash_recovery()
        assert "recovery" in rec_summary
        rec_block = rec_summary["recovery"]
        assert isinstance(rec_block, dict)
        assert "CRASH-STALE-1" in rec_block["remaining_submitting"]
        mtm_rows = query_recent_daily_mtm_snapshots(limit=5)
        assert len(mtm_rows) == 1
        assert mtm_rows[0]["high_water_mtm"] == pytest.approx(2000.0)
        assert mtm_rows[0]["tier_triggered"] == "TRAILING_LOCK_50PCT"

        sup = SupervisorWatchdog(headless=True)
        assert sup.build_server_env().get("HEADLESS_DESK_MODE") == "1"
        _ = summarize_execution_tco()
        _ = evaluate_live_graduation_scorecard(verify_live_sebi_preflight=False)
    finally:
        ol.close_orders_db()
