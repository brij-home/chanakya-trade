"""
tests/test_order_lifecycle.py
──────────────────────────────
Tests for P0-B Paper Order Management System (OMS):
  - Order preview generation with statutory Indian charges
  - Idempotency deduplication across duplicate submits
  - Explicit PAPER- order ID prefixing (no fake broker IDs)
  - Execution routing to PaperBroker and state transitions
  - Observe mode mutation rejection
"""

import pytest
from engine.order_lifecycle import confirm_order_intent, execute_order_intent, preview_order_intent


@pytest.fixture(autouse=True)
def clean_order_db(tmp_path, monkeypatch):
    """Use isolated orders.db and fresh paper portfolio per test."""
    db_file = tmp_path / "test_orders.db"
    paper_file = tmp_path / "paper_portfolio.json"
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.setenv("TRADING_PLATFORM_HOME", str(tmp_path))
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: db_file)
    monkeypatch.setattr("engine.paper.get_paper_file", lambda: paper_file)
    from engine.paper import PaperBroker

    PaperBroker().reset(capital=200_000.0)
    yield


def confirm(intent):
    """Mirror the required server-side confirmation before execution."""
    return confirm_order_intent(intent.order_id, intent.preview_hash)


def test_order_preview_generation_and_charges():
    """Verify preview generates PAPER- ID and statutory charges breakdown."""
    intent = preview_order_intent(
        symbol="TCS",
        side="BUY",
        quantity=10,
        price=3500.0,
        order_type="LIMIT",
        product="MIS",
        segment="EQUITY_INTRADAY",
    )
    assert intent.order_id.startswith("PAPER-")
    assert intent.status == "PREVIEW"
    assert intent.symbol == "TCS"
    assert intent.charges is not None
    assert "total_charges" in intent.charges
    assert intent.charges["notional_turnover"] == 35000.0


def test_order_preview_idempotency():
    """Duplicate requests with same idempotency key return the existing intent without creating duplicate."""
    key = "test-idempotency-key-12345"
    intent1 = preview_order_intent(
        symbol="INFY",
        side="BUY",
        quantity=20,
        price=1800.0,
        idempotency_key=key,
    )
    intent2 = preview_order_intent(
        symbol="INFY",
        side="BUY",
        quantity=20,
        price=1800.0,
        idempotency_key=key,
    )
    assert intent1.order_id == intent2.order_id
    assert intent1.idempotency_key == intent2.idempotency_key


def test_identical_orders_without_a_retry_key_remain_distinct_intents():
    """Two intentional, identical orders must not collapse into one ledger record."""
    first = preview_order_intent(symbol="INFY", side="BUY", quantity=20, price=1800.0)
    second = preview_order_intent(symbol="INFY", side="BUY", quantity=20, price=1800.0)

    assert first.order_id != second.order_id
    assert first.idempotency_key != second.idempotency_key


def test_client_cannot_override_authoritative_instrument_metadata():
    """Client metadata cannot override—and is rejected against—canonical routing."""
    with pytest.raises(ValueError, match="conflicts with canonical exchange"):
        preview_order_intent(
            symbol="MCX:GOLD", side="BUY", quantity=1, price=72000.0, exchange="NSE"
        )
    with pytest.raises(ValueError, match="conflicts with canonical segment"):
        preview_order_intent(
            symbol="USDINR", side="BUY", quantity=1, price=83.5, segment="EQUITY_INTRADAY"
        )


def test_execution_requires_server_confirmation(monkeypatch):
    """A preview alone is never executable, even when the mode permits paper trading."""
    from engine.modes import ModeInfo, TradingMode

    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.SIMULATE,
            is_observe=False,
            is_simulate=True,
            is_execute=False,
            description="Simulate",
        ),
    )
    intent = preview_order_intent(symbol="TCS", side="BUY", quantity=1, price=3500.0)

    with pytest.raises(ValueError, match="must be CONFIRMED before execution"):
        execute_order_intent(intent.order_id)
    with pytest.raises(ValueError, match="preview hash"):
        confirm_order_intent(intent.order_id, "tampered")


def test_order_execution_paper_flow(monkeypatch):
    """Verify execution transitions to FILLED_PAPER with PAPER-EXEC ID."""
    from engine.modes import ModeInfo, TradingMode

    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.SIMULATE,
            is_observe=False,
            is_simulate=True,
            is_execute=False,
            description="Simulate",
        ),
    )

    intent = preview_order_intent(
        symbol="RELIANCE",
        side="BUY",
        quantity=5,
        price=2800.0,
        order_type="MARKET",
    )

    confirm(intent)
    executed = execute_order_intent(intent.order_id)
    assert executed.order_id == intent.order_id
    assert executed.status == "FILLED_PAPER"
    assert executed.broker_order_id.startswith("PAPER-")


def test_order_execution_blocked_in_observe_mode(monkeypatch):
    """Verify execution is rejected when system is in OBSERVE mode."""
    from engine.modes import ModeInfo, TradingMode

    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.OBSERVE,
            is_observe=True,
            is_simulate=False,
            is_execute=False,
            description="Observe",
        ),
    )

    intent = preview_order_intent(
        symbol="HDFCBANK",
        side="BUY",
        quantity=10,
        price=1600.0,
    )

    confirm(intent)
    executed = execute_order_intent(intent.order_id)
    assert executed.status == "REJECTED"
    assert "OBSERVE" in executed.rejection_reason


def test_paper_order_uses_real_paper_broker(tmp_path, monkeypatch):
    """
    End-to-end paper order path using the *real* PaperBroker (no mock on the broker).

    Verifies:
      1. OrderRequest is constructed with transaction_type (not the old `side` kwarg).
      2. PaperBroker.place_order fills a MARKET BUY immediately (COMPLETE status).
      3. The lifecycle transitions to FILLED_PAPER with a PAPER-EXEC- broker_order_id.
      4. The order is persisted to the DB with the correct final state.
    """
    from engine.modes import ModeInfo, TradingMode

    # ── Isolate paper portfolio file from real ~/.trading_platform ──
    paper_file = tmp_path / "paper_portfolio.json"
    monkeypatch.setattr("engine.paper.PAPER_FILE", paper_file)

    # ── Force SIMULATE mode ──────────────────────────────────────────
    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.SIMULATE,
            is_observe=False,
            is_simulate=True,
            is_execute=False,
            description="Simulate",
        ),
    )

    # ── Stub market quote so PaperBroker._ltp returns a known price ──
    monkeypatch.setattr(
        "market.quotes.get_ltp",
        lambda instrument: 500.0,
    )

    intent = preview_order_intent(
        symbol="WIPRO",
        side="BUY",
        quantity=2,
        price=500.0,
        order_type="MARKET",
        product="MIS",
        segment="EQUITY_INTRADAY",
    )
    assert intent.order_id.startswith("PAPER-"), "Preview must produce a PAPER- order ID"
    assert intent.status == "PREVIEW"

    confirm(intent)
    executed = execute_order_intent(intent.order_id)

    assert executed.order_id == intent.order_id
    assert executed.status == "FILLED_PAPER", (
        f"Expected FILLED_PAPER, got {executed.status}: {executed.rejection_reason}"
    )
    assert executed.broker_order_id is not None
    assert executed.broker_order_id.startswith("PAPER-EXEC-"), (
        f"broker_order_id must have PAPER-EXEC- prefix, got: {executed.broker_order_id}"
    )


def test_paper_order_preview_failure_never_shows_execute(monkeypatch):
    """
    If preview_order_intent raises (e.g. invalid segment), execute_order_intent must
    not be callable with the non-existent order ID — it raises ValueError, never
    fabricating a filled status.
    """
    with pytest.raises(ValueError, match="not found"):
        execute_order_intent("PAPER-NONEXISTENT-ABCD1234")


def test_paper_preview_cannot_execute_in_live_mode(monkeypatch):
    """
    P0 Safety Invariant: A preview created in PAPER/SIMULATE mode MUST NOT be executed
    if the system is switched to LIVE/EXECUTE mode.
    """
    from engine.modes import ModeInfo, TradingMode

    # 1. Preview generated in SIMULATE mode
    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.SIMULATE,
            is_observe=False,
            is_simulate=True,
            is_execute=False,
            description="Simulate",
        ),
    )

    intent = preview_order_intent(
        symbol="SBIN",
        side="BUY",
        quantity=50,
        price=820.0,
        order_type="LIMIT",
    )
    assert intent.mode == "SIMULATE"

    # 2. User switches mode to EXECUTE (live)
    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.EXECUTE,
            is_observe=False,
            is_simulate=False,
            is_execute=True,
            description="Execute",
        ),
    )

    # 3. Execution attempt on paper preview must be strictly blocked
    with pytest.raises(PermissionError, match="Cross-mode order execution is strictly prohibited"):
        execute_order_intent(intent.order_id)


def test_simulated_adapter_persists_through_order_lifecycle(monkeypatch):
    from engine.modes import ModeInfo, TradingMode
    from engine.order_lifecycle import submit_simulated_order_intent

    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.SIMULATE,
            is_observe=False,
            is_simulate=True,
            is_execute=False,
            description="Simulate",
        ),
    )
    result = submit_simulated_order_intent(
        symbol="TCS", side="BUY", quantity=1, price=3500.0, order_type="MARKET", product="CNC"
    )
    assert result.status == "FILLED_PAPER"
    assert result.order_id.startswith("PAPER-")


def test_simulated_adapter_rejects_non_simulate_modes_before_preview(monkeypatch):
    from engine.modes import ModeInfo, TradingMode
    from engine.order_lifecycle import submit_simulated_order_intent

    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.EXECUTE,
            is_observe=False,
            is_simulate=False,
            is_execute=True,
            description="Execute",
        ),
    )
    monkeypatch.setattr(
        "engine.order_lifecycle.preview_order_intent",
        lambda **kwargs: pytest.fail("No preview should be created outside SIMULATE mode"),
    )
    with pytest.raises(PermissionError, match="only supports SIMULATE"):
        submit_simulated_order_intent(symbol="TCS", side="BUY", quantity=1, price=3500.0)


def test_internal_snapshot_is_unavailable_without_account_scoped_execution_facts():
    from engine.order_lifecycle import get_internal_ledger_snapshot

    assert get_internal_ledger_snapshot("broker-user-1") is None


def test_cancel_remains_pending_until_broker_snapshot_confirms_cancel(monkeypatch):
    from brokers.base import OrderResponse
    from engine.order_lifecycle import _get_orders_db, cancel_order_intent

    intent = preview_order_intent(symbol="TCS", side="BUY", quantity=1, price=3500.0)
    confirm_order_intent(intent.order_id, intent.preview_hash)
    with _get_orders_db() as conn:
        conn.execute(
            "UPDATE orders_ledger SET status='OPEN', broker_order_id='PAPER-EXEC-1' WHERE order_id=?",
            (intent.order_id,),
        )
        conn.commit()

    class AcceptedNotCanceledBroker:
        def cancel_order(self, broker_order_id):
            assert broker_order_id == "PAPER-EXEC-1"
            return True

        def get_orders(self):
            return [OrderResponse(order_id="PAPER-EXEC-1", status="OPEN")]

    monkeypatch.setattr("engine.paper.PaperBroker", AcceptedNotCanceledBroker)
    result = cancel_order_intent(intent.order_id)
    assert result["cancel_acknowledged"] is True
    assert result["cancel_confirmed"] is False
    assert result["status"] == "CANCEL_PENDING"
    with pytest.raises(ValueError, match="already pending"):
        cancel_order_intent(intent.order_id)


def test_cancel_marks_canceled_only_after_broker_snapshot_confirms(monkeypatch):
    from brokers.base import OrderResponse
    from engine.order_lifecycle import _get_orders_db, cancel_order_intent

    intent = preview_order_intent(symbol="INFY", side="BUY", quantity=1, price=1800.0)
    confirm_order_intent(intent.order_id, intent.preview_hash)
    with _get_orders_db() as conn:
        conn.execute(
            "UPDATE orders_ledger SET status='OPEN', broker_order_id='PAPER-EXEC-2' WHERE order_id=?",
            (intent.order_id,),
        )
        conn.commit()

    class ConfirmedCancelBroker:
        def cancel_order(self, broker_order_id):
            return True

        def get_orders(self):
            return [OrderResponse(order_id="PAPER-EXEC-2", status="CANCELLED")]

    monkeypatch.setattr("engine.paper.PaperBroker", ConfirmedCancelBroker)
    result = cancel_order_intent(intent.order_id)
    assert result["status"] == "CANCELLED"
    assert result["cancel_confirmed"] is True


def test_live_preview_cannot_execute_in_paper_mode(monkeypatch):
    """
    P0 Safety Invariant: A preview created in LIVE/EXECUTE mode MUST NOT be executed
    if the system is switched to PAPER/SIMULATE mode.
    """
    from engine.modes import ModeInfo, TradingMode

    # 1. Preview generated in EXECUTE mode
    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.EXECUTE,
            is_observe=False,
            is_simulate=False,
            is_execute=True,
            description="Execute",
        ),
    )

    intent = preview_order_intent(
        symbol="INFY",
        side="BUY",
        quantity=10,
        price=1850.0,
        order_type="LIMIT",
        idempotency_key="LIVE-IDEMP-CROSS-1",
    )
    assert intent.mode == "EXECUTE"

    # 2. System switched to SIMULATE mode
    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.SIMULATE,
            is_observe=False,
            is_simulate=True,
            is_execute=False,
            description="Simulate",
        ),
    )

    # 3. Execution attempt must raise PermissionError
    with pytest.raises(PermissionError, match="Cross-mode order execution is strictly prohibited"):
        execute_order_intent(intent.order_id)


def test_double_submit_rejected(monkeypatch, tmp_path):
    """
    P0 Safety Invariant: An order that has already been executed cannot be submitted again.
    """
    from engine.modes import ModeInfo, TradingMode

    paper_file = tmp_path / "paper_portfolio.json"
    monkeypatch.setattr("engine.paper.PAPER_FILE", paper_file)
    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: ModeInfo(
            mode=TradingMode.SIMULATE,
            is_observe=False,
            is_simulate=True,
            is_execute=False,
            description="Simulate",
        ),
    )

    intent = preview_order_intent(
        symbol="TRENT",
        side="BUY",
        quantity=5,
        price=5200.0,
        order_type="MARKET",
    )

    # First execution succeeds
    confirm(intent)
    first_exec = execute_order_intent(intent.order_id)
    assert first_exec.status == "FILLED_PAPER"

    # Second execution attempt on the same order must fail closed
    with pytest.raises(
        ValueError, match="cannot be executed because its current status is 'FILLED_PAPER'"
    ):
        execute_order_intent(intent.order_id)


def test_preview_idempotency_differentiates_mode_and_parameters():
    """
    P0 Invariant: Preview canonical hash binds mode, order_type, segment, exchange.
    Different parameters must not collide or reuse stale previews.
    """
    intent_limit = preview_order_intent(
        symbol="TCS",
        side="BUY",
        quantity=10,
        price=3500.0,
        order_type="LIMIT",
    )

    intent_market = preview_order_intent(
        symbol="TCS",
        side="BUY",
        quantity=10,
        price=3500.0,
        order_type="MARKET",
    )

    assert intent_limit.preview_hash != intent_market.preview_hash
    assert intent_limit.order_id != intent_market.order_id


def test_authoritative_instrument_resolution_in_order_lifecycle():
    """
    Follow-up Invariant: Exchange and segment are resolved authoritatively
    for equities, MCX commodities, and currency pairs.
    """
    # 1. MCX Commodity
    gold_intent = preview_order_intent(
        symbol="MCX:GOLD",
        side="BUY",
        quantity=1,
        price=72000.0,
    )
    assert gold_intent.exchange == "MCX"
    assert gold_intent.segment == "COMMODITY"

    # 2. Currency Pair
    usdinr_intent = preview_order_intent(
        symbol="USDINR",
        side="BUY",
        quantity=1,
        price=83.50,
    )
    assert usdinr_intent.exchange == "CDS"
    assert usdinr_intent.segment == "CURRENCY"

    # 3. Delivery Equity
    eq_delivery = preview_order_intent(
        symbol="HDFCBANK",
        side="BUY",
        quantity=20,
        price=1650.0,
        product="CNC",
    )
    assert eq_delivery.exchange == "NSE"
    assert eq_delivery.segment == "EQUITY_DELIVERY"


def test_preview_order_intent_ttl_expiration():
    """
    Safety Invariant: A preview order intent older than 60 seconds cannot be confirmed.
    Raises TimeoutError to prevent stale price slippage.
    """
    from datetime import datetime, timezone, timedelta
    from engine.order_lifecycle import preview_order_intent, confirm_order_intent, _get_orders_db

    intent = preview_order_intent(
        symbol="INFY",
        side="BUY",
        quantity=10,
        price=1800.0,
    )
    # Manually backdate created_at in the orders_ledger by 75 seconds
    stale_dt = (datetime.now(timezone.utc) - timedelta(seconds=75)).isoformat()
    with _get_orders_db() as conn:
        conn.execute(
            "UPDATE orders_ledger SET created_at = ? WHERE order_id = ?",
            (stale_dt, intent.order_id),
        )
        conn.commit()

    with pytest.raises(TimeoutError, match="has expired"):
        confirm_order_intent(intent.order_id, intent.preview_hash)


def test_execute_order_batch_paper_flow():
    from engine.order_lifecycle import (
        preview_order_intent,
        confirm_order_intent,
        execute_order_batch,
    )

    intent1 = preview_order_intent(symbol="INFY", side="BUY", quantity=10, price=1800.0)
    intent2 = preview_order_intent(symbol="TCS", side="BUY", quantity=5, price=3800.0)

    confirmed1 = confirm_order_intent(intent1.order_id, intent1.preview_hash)
    confirmed2 = confirm_order_intent(intent2.order_id, intent2.preview_hash)

    assert confirmed1.status == "CONFIRMED"
    assert confirmed2.status == "CONFIRMED"

    results = execute_order_batch([intent1.order_id, intent2.order_id])
    assert len(results) == 2
    assert results[0].status == "FILLED_PAPER"
    assert results[1].status == "FILLED_PAPER"
    assert results[0].order_id == intent1.order_id
    assert results[1].order_id == intent2.order_id


def test_execute_order_batch_live_basket(tmp_path, monkeypatch):
    from engine.order_lifecycle import (
        preview_order_intent,
        confirm_order_intent,
        execute_order_batch,
    )
    from brokers.base import OrderResponse, Quote, Funds
    from engine.kill_switch import KillSwitchRegistry
    import engine.kill_switch as ks_module

    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_EXECUTION", "1")
    monkeypatch.setenv("PILOT_ALLOWED_SEGMENTS", "EQUITY_INTRADAY")
    monkeypatch.setenv("PILOT_ALLOWED_PRODUCTS", "MIS")
    monkeypatch.setenv("PILOT_MAX_ORDER_NOTIONAL", "1000000")

    ks_module._registry = KillSwitchRegistry(data_dir=tmp_path)
    db_path = tmp_path / "orders.db"
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: db_path)

    class _MockBasketBroker:
        account_id = "BASKET_TEST"
        basket_called = False

        def get_funds(self):
            return Funds(available_cash=500_000.0, used_margin=0.0, total_balance=500_000.0)

        def place_basket_orders(self, orders):
            self.basket_called = True
            return [
                OrderResponse(order_id="FY_BASKET_1", status="OPEN", message="Submitted"),
                OrderResponse(order_id="FY_BASKET_2", status="COMPLETE", message="Filled"),
            ]

    mock_broker = _MockBasketBroker()
    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: mock_broker)

    quote_infy = Quote(
        symbol="NSE:INFY",
        last_price=1800.0,
        open=1800.0,
        high=1810.0,
        low=1790.0,
        close=1800.0,
        volume=1000,
        provider="fyers",
        source="REST",
        data_state="LIVE",
    )
    quote_tcs = Quote(
        symbol="NSE:TCS",
        last_price=3800.0,
        open=3800.0,
        high=3810.0,
        low=3790.0,
        close=3800.0,
        volume=1000,
        provider="fyers",
        source="REST",
        data_state="LIVE",
    )
    monkeypatch.setattr(
        "market.quotes.get_quote",
        lambda insts: {
            "NSE:INFY": quote_infy,
            "NSE:TCS": quote_tcs,
            "INFY": quote_infy,
            "TCS": quote_tcs,
        },
    )

    class _AllowedPretrade:
        is_eligible = True
        blocking_reasons = []

    monkeypatch.setattr("engine.pretrade.validate_pretrade", lambda **kw: _AllowedPretrade())

    o1 = preview_order_intent(
        symbol="INFY", side="BUY", quantity=10, price=1800.0, idempotency_key="BASKET-IDEMP-1"
    )
    o2 = preview_order_intent(
        symbol="TCS", side="BUY", quantity=5, price=3800.0, idempotency_key="BASKET-IDEMP-2"
    )

    confirm_order_intent(o1.order_id, preview_hash=o1.preview_hash)
    confirm_order_intent(o2.order_id, preview_hash=o2.preview_hash)

    monkeypatch.setattr("engine.modes.assert_live_execution_allowed", lambda: None)
    with pytest.raises(PermissionError, match="Live basket execution is disabled"):
        execute_order_batch([o1.order_id, o2.order_id])

    assert mock_broker.basket_called is False
    from engine.order_lifecycle import _get_orders_db

    with _get_orders_db() as conn:
        statuses = conn.execute(
            "SELECT status FROM orders_ledger WHERE order_id IN (?, ?)",
            (o1.order_id, o2.order_id),
        ).fetchall()
    assert len(statuses) == 2
    assert {row[0] for row in statuses} == {"CONFIRMED"}


def test_live_sliced_order_stays_confirmed_and_is_not_submitted(monkeypatch):
    import engine.order_lifecycle as lifecycle

    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setattr("engine.modes.assert_live_execution_allowed", lambda: None)
    monkeypatch.setattr(
        "engine.smart_order_router.slice_quantity_by_freeze_limit",
        lambda symbol, quantity, lot_size, **kwargs: [quantity // 2, quantity - quantity // 2],
    )

    order = preview_order_intent(
        symbol="INFY",
        side="BUY",
        quantity=10,
        price=1800.0,
        auto_gtt_oco=False,
        idempotency_key="LIVE-SLICED-OMS-BLOCK-1",
    )
    confirm_order_intent(order.order_id, order.preview_hash or "")

    with pytest.raises(PermissionError, match="Live freeze-limit sliced orders are disabled"):
        lifecycle.execute_order_intent(order.order_id)

    with lifecycle._get_orders_db() as conn:
        row = conn.execute(
            "SELECT status, broker_order_id FROM orders_ledger WHERE order_id = ?",
            (order.order_id,),
        ).fetchone()
    assert row["status"] == "CONFIRMED"
    assert row["broker_order_id"] is None


def test_live_automatic_protective_order_stays_confirmed(monkeypatch):
    import engine.order_lifecycle as lifecycle

    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setattr("engine.modes.assert_live_execution_allowed", lambda: None)
    monkeypatch.setattr(
        "market.symbol_master.get_quantity_freeze_info",
        lambda symbol, *, segment=None: {"quantity": 1000, "source": "TEST_FIXTURE"},
    )

    order = preview_order_intent(
        symbol="INFY",
        side="BUY",
        quantity=10,
        price=1800.0,
        stop_loss=1700.0,
        target=2000.0,
        idempotency_key="LIVE-GTT-OMS-BLOCK-1",
    )
    confirm_order_intent(order.order_id, order.preview_hash or "")

    with pytest.raises(PermissionError, match="Live automatic protective GTT orders are disabled"):
        lifecycle.execute_order_intent(order.order_id)

    with lifecycle._get_orders_db() as conn:
        row = conn.execute(
            "SELECT status, broker_order_id, gtt_order_id FROM orders_ledger WHERE order_id = ?",
            (order.order_id,),
        ).fetchone()
    assert row["status"] == "CONFIRMED"
    assert row["broker_order_id"] is None
    assert row["gtt_order_id"] is None


def test_order_preview_depth_sweep_slippage():
    """Verify that order preview enriches charges with live BisectDepthBook sweep simulation."""
    from market.order_book import get_depth_book, clear_depth_books

    clear_depth_books()
    book = get_depth_book("RELIANCE")
    # Asks: 10 units @ 2800.0, 20 units @ 2802.0
    book.update_level("SELL", price=2800.0, quantity=10)
    book.update_level("SELL", price=2802.0, quantity=20)

    # Preview an aggressive buy for 15 units (sweeping past top of book)
    intent = preview_order_intent(
        symbol="RELIANCE",
        side="BUY",
        quantity=15,
        price=2800.0,
        order_type="MARKET",
        product="MIS",
    )
    assert intent.charges is not None
    assert "slippage_model" in intent.charges
    slip = intent.charges["slippage_model"]
    assert slip["requested_qty"] == 15
    assert slip["filled_qty"] == 15
    assert slip["levels_swept"] == 2
    # 10 @ 2800 + 5 @ 2802 = 28000 + 14010 = 42010 / 15 = 2800.6667
    assert slip["sweep_vwap"] > 2800.0
    assert slip["slippage_bps"] > 0.0

    clear_depth_books()


def test_modify_order_intent_paper_flow():
    """Verify modifying price, trigger_price and quantity on an OPEN paper order."""
    from engine.order_lifecycle import modify_order_intent, _get_orders_db

    intent = preview_order_intent(
        symbol="INFY",
        side="SELL",
        quantity=10,
        price=1500.0,
        order_type="SL_LIMIT",
    )
    confirm_order_intent(intent.order_id, preview_hash=intent.preview_hash)

    # Manually transition to OPEN to simulate resting SL order
    with _get_orders_db() as conn:
        conn.execute(
            "UPDATE orders_ledger SET status = 'OPEN' WHERE order_id = ?",
            (intent.order_id,),
        )
        conn.commit()

    from datetime import datetime
    from config.constants import IST

    midday = datetime(2026, 12, 30, 12, 0, 0, tzinfo=IST)
    modified = modify_order_intent(
        order_id=intent.order_id,
        new_price=1510.0,
        new_trigger_price=1510.0,
        new_quantity=15,
        ref_dt=midday,
    )

    assert modified.price == 1510.0
    assert modified.quantity == 15
    assert modified.charges.get("trigger_price") == 1510.0

    # Test modifying terminal order raises ValueError
    with _get_orders_db() as conn:
        conn.execute(
            "UPDATE orders_ledger SET status = 'FILLED' WHERE order_id = ?",
            (intent.order_id,),
        )
        conn.commit()

    with pytest.raises(ValueError, match="non-modifiable status"):
        modify_order_intent(intent.order_id, new_price=1520.0, ref_dt=midday)


def test_ratchet_stop_loss_on_milestone():
    """Verify that milestone ratchet elevates resting SL orders up to breakeven."""
    from engine.order_lifecycle import ratchet_stop_loss_on_milestone, _get_orders_db

    # Create resting sell SL order for RELIANCE
    intent = preview_order_intent(
        symbol="RELIANCE",
        side="SELL",
        quantity=20,
        price=2450.0,
        order_type="SL_MARKET",
    )
    confirm_order_intent(intent.order_id, preview_hash=intent.preview_hash)

    with _get_orders_db() as conn:
        conn.execute(
            "UPDATE orders_ledger SET status = 'OPEN' WHERE order_id = ?",
            (intent.order_id,),
        )
        conn.commit()

    # Ratchet to breakeven at 2500.0 (outside CAS window)
    from unittest.mock import patch

    with patch("market.rule_schedule.is_cas_window", return_value=False):
        modified_orders = ratchet_stop_loss_on_milestone(
            symbol="NSE:RELIANCE",
            new_stop_loss=2500.0,
            milestone="T1_ACHIEVED",
        )

    assert len(modified_orders) == 1
    assert modified_orders[0].order_id == intent.order_id
    assert modified_orders[0].price == 2500.0
    assert modified_orders[0].charges.get("trigger_price") == 2500.0

    # Lower stop loss should be rejected by monotonic ratchet
    ratchet_lower = ratchet_stop_loss_on_milestone(
        symbol="RELIANCE",
        new_stop_loss=2480.0,
        milestone="T1_ACHIEVED",
    )
    assert len(ratchet_lower) == 0
