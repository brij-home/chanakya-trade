"""Phase 0 regression tests covering verified P0 safety, OMS, pretrade, pool, broker, AI, and MCP fixes."""

from __future__ import annotations

import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


def test_live_freeze_limit_slicing_blocked_even_when_qualified(tmp_path, monkeypatch):
    """SAFETY_CONTRACTS: Live freeze-limit slicing stays blocked even when LIVE_EXECUTION_QUALIFIED=1."""
    from engine.order_lifecycle import (
        confirm_order_intent,
        execute_order_intent,
        preview_order_intent,
    )

    db_path = tmp_path / "orders.db"
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: db_path)
    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "1")
    monkeypatch.setenv("BROKER_ACCOUNT_ID", "ACC-SLICE-1")
    monkeypatch.setattr("engine.modes.assert_live_execution_allowed", lambda: None)
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "fyers")
    monkeypatch.setattr(
        "market.deployment_qualification.is_broker_route_qualified",
        lambda **kw: {"qualified": True},
    )
    monkeypatch.setattr(
        "market.instrument_master.get_verified_contract",
        lambda *a, **kw: {
            "symbol": "NIFTY26DEC25000CE",
            "provider_symbol": "NFO:NIFTY26DEC25000CE",
            "exchange": "NFO",
            "segment": "FNO_INDEX",
            "lot_size": 65,
            "tick_size": 0.05,
        },
    )
    monkeypatch.setattr(
        "engine.smart_order_router.slice_quantity_by_freeze_limit",
        lambda *a, **kw: [1800, 1800],
    )

    intent = preview_order_intent(
        symbol="NIFTY26DEC25000CE",
        exchange="NFO",
        side="BUY",
        quantity=3600,
        price=100.0,
        product="NRML",
        idempotency_key="IDEMP-SLICE-BLK-1",
        account_id="ACC-SLICE-1",
    )
    confirm_order_intent(intent.order_id, preview_hash=intent.preview_hash)

    with pytest.raises(PermissionError, match="Live freeze-limit sliced orders are disabled"):
        execute_order_intent(intent.order_id)

    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT status FROM orders_ledger WHERE order_id = ?", (intent.order_id,)
        ).fetchone()
    assert row is not None and row[0] == "CONFIRMED"


def test_validate_spread_pretrade_detects_expiry_day_elm(monkeypatch):
    """Spread pretrade with is_expiry_day=None must use rule_schedule and charge Expiry ELM on expiry."""
    from engine.pretrade import validate_spread_pretrade

    legs = [
        SimpleNamespace(
            symbol="NIFTY26D1525000CE",
            side="SELL",
            option_type="CE",
            strike=25000.0,
            quantity=65,
            price=120.0,
            expiry="2026-12-15",
        ),
        SimpleNamespace(
            symbol="NIFTY26D1525300CE",
            side="BUY",
            option_type="CE",
            strike=25300.0,
            quantity=65,
            price=40.0,
            expiry="2026-12-15",
        ),
    ]

    class _FixedDateTime:
        @classmethod
        def now(cls, tz=None):
            from datetime import datetime

            return datetime(2026, 12, 15, 11, 0, tzinfo=tz)

        @classmethod
        def fromisoformat(cls, s):
            from datetime import datetime

            return datetime.fromisoformat(s)

    monkeypatch.setattr("engine.pretrade.datetime", _FixedDateTime)
    res = validate_spread_pretrade(legs, underlying_spot=25000.0, is_expiry_day=None)
    assert res.details["is_expiry_day"] is True
    assert res.details["expiry_additional_elm_inr"] > 0


def test_parse_derivative_contract_respects_sensex_lot_transition():
    """BSE:SENSEX27JAN85000CE must resolve lot_size=25 while Dec 2026 resolves 20."""
    from market.instruments import parse_derivative_contract

    dec_c = parse_derivative_contract("BSE:SENSEX26DEC85000CE")
    jan_c = parse_derivative_contract("BSE:SENSEX27JAN85000CE")
    assert dec_c is not None and dec_c.lot_size == 20
    assert jan_c is not None and jan_c.lot_size == 25


def test_flattrade_modify_order_accepts_qty_alias():
    """FlattradeAPI.modify_order must accept both quantity= and BrokerAPI-standard qty=."""
    from brokers.flattrade import FlattradeAPI

    api = FlattradeAPI(user_id="U1", password="p", totp_secret="s", api_key="k", api_secret="sec")
    captured = {}

    def _fake_post(endpoint, payload):
        captured["endpoint"] = endpoint
        captured["payload"] = dict(payload)
        return {"norenordno": "FT-123"}

    api._post = _fake_post  # type: ignore[method-assign]
    resp = api.modify_order("FT-123", qty=65, price=105.5)
    assert resp.order_id == "FT-123"
    assert captured["endpoint"] == "ModifyOrder"
    assert captured["payload"]["qty"] == "65"
    assert captured["payload"]["prc"] == "105.5"


def test_cancel_and_retire_pending_futures_detaches_owner_pool():
    """cancel_and_retire_pending_futures must inspect owner._persistent_scan_pools, not _cf."""
    from engine.scan_scheduler import cancel_and_retire_pending_futures

    fake_pool = MagicMock()
    fake_pool._work_queue = MagicMock()
    fake_pool._work_queue.qsize.return_value = 3
    fake_pool._threads = [object(), object()]

    owner = SimpleNamespace(
        _persistent_scan_pools={"scan_pool": (fake_pool, object())},
        _persistent_scan_pools_lock=threading.Lock(),
    )

    f1 = MagicMock()
    f1.done.return_value = False
    f1.cancel.return_value = False
    f2 = MagicMock()
    f2.done.return_value = False
    f2.cancel.return_value = False

    still_running = cancel_and_retire_pending_futures([f1, f2], owner=owner, retire_if_running=2)
    assert still_running == 2
    assert "scan_pool" not in owner._persistent_scan_pools
    fake_pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)


def test_openai_and_gemini_parallel_tool_execution_and_confirm_permission(monkeypatch):
    """Multi-tool rounds must pass dict entries to execute_parallel and confirm/ask must fail closed."""
    from agent.core import GeminiProvider, OpenAIProvider
    from agent.tools import ToolRegistry

    reg = ToolRegistry()
    reg.register(
        name="t_a",
        description="A",
        parameters={"type": "object", "properties": {}},
        fn=lambda: {"val": "a"},
        permission="auto",
    )
    reg.register(
        name="t_b",
        description="B",
        parameters={"type": "object", "properties": {}},
        fn=lambda: {"val": "b"},
        permission="auto",
    )
    reg.register(
        name="mut_confirm",
        description="Mutate",
        parameters={"type": "object", "properties": {}},
        fn=lambda: {"ok": True},
        permission="confirm",
    )

    # permission="confirm" must fail closed without callback
    denied = reg.execute("mut_confirm", {})
    assert denied.get("permission_denied") is True

    # OpenAI multi-tool round
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    mock_oai_sdk = MagicMock()
    with patch.dict("sys.modules", {"openai": mock_oai_sdk}):
        oai = OpenAIProvider("gpt-4o", reg, "sys")

    rounds = iter(
        [
            (
                "",
                [
                    {"id": "call_1", "name": "t_a", "input": {}},
                    {"id": "call_2", "name": "t_b", "input": {}},
                ],
            ),
            ("Final answer", []),
        ]
    )
    oai._call_round = lambda *a, **kw: next(rounds)  # type: ignore[method-assign]
    assert oai.chat([{"role": "user", "content": "hi"}], stream=False) == "Final answer"

    # Gemini multi-tool round
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-test")
    mock_genai = MagicMock()
    mock_types = MagicMock()
    mock_types.Part = lambda **kw: SimpleNamespace(**kw)
    mock_types.FunctionResponse = lambda **kw: SimpleNamespace(**kw)
    mock_types.Content = lambda **kw: SimpleNamespace(**kw)

    resp_1 = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[
                        SimpleNamespace(
                            function_call=SimpleNamespace(name="t_a", args={}), text=None
                        ),
                        SimpleNamespace(
                            function_call=SimpleNamespace(name="t_b", args={}), text=None
                        ),
                    ]
                )
            )
        ],
        usage_metadata=None,
    )
    resp_2 = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=[SimpleNamespace(function_call=None, text="Done")])
            )
        ],
        usage_metadata=None,
    )
    mock_client = MagicMock()
    mock_chat_session = MagicMock()
    mock_chat_session.send_message.side_effect = [resp_1, resp_2]
    mock_client.chats.create.return_value = mock_chat_session
    mock_genai.Client.return_value = mock_client

    with patch.dict("sys.modules", {"google.genai": mock_genai, "google.genai.types": mock_types}):
        gem = GeminiProvider("gemini-3.8-flash", reg, "sys")
        gem._client = mock_client
        gem._clients = [mock_client]
        gem._types = mock_types
        out = gem.chat([{"role": "user", "content": "hi"}], stream=False)
    assert out == "Done"


def test_mcp_tools_list_excludes_mutating_tools():
    """MCPServer.get_tools_list must match handle_jsonrpc read-only enforcement."""
    from web.mcp import MCPServer

    srv = MCPServer()
    listed = {t["name"] for t in srv.get_tools_list()}
    assert "get_quote" in listed
    assert "set_price_alert" not in listed
    assert "remove_alert" not in listed
    assert "evaluate_execution_gate" not in listed
