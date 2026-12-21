"""
tests/test_preflight_endpoint.py
────────────────────────────────
Integration tests for /api/preflight, /api/mode, and /api/charges/calculate.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from web.api import app


@pytest.fixture
def client():
    return TestClient(app)


def test_api_preflight_endpoint(client):
    res = client.get("/api/preflight")
    assert res.status_code == 200
    data = res.json()
    assert "healthy" in data
    assert "mode" in data
    assert "checks" in data
    assert "masked_env" in data
    assert len(data["checks"]) >= 5


def test_api_mode_endpoint(client):
    """P0-A: /api/mode returns server-authoritative mode with allowed_modes and description."""
    res = client.get("/api/mode")
    assert res.status_code == 200
    data = res.json()
    # P0-A schema: mode, allowed_modes, description
    assert "mode" in data
    assert data["mode"] in ("PAPER", "DEMO", "LIVE")
    assert "allowed_modes" in data
    assert isinstance(data["allowed_modes"], list)
    assert set(data["allowed_modes"]) == {"PAPER", "DEMO", "LIVE"}
    assert "description" in data
    # Default (no CHANAKYA_TRADE_MODE env) must be PAPER for safety
    assert data["mode"] == "PAPER"


def test_api_calculate_charges_delivery(client):
    res = client.post(
        "/api/charges/calculate",
        json={
            "price": 2500.0,
            "quantity": 100,
            "segment": "EQUITY_DELIVERY",
            "side": "BUY",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["notional_turnover"] == 250000.0
    assert data["stt"] == 250.0  # 0.1%
    assert data["stamp_duty"] == 37.5  # 0.015%
    assert data["total_charges"] > 280.0


def test_api_calculate_charges_options(client):
    res = client.post(
        "/api/charges/calculate",
        json={
            "price": 100.0,
            "quantity": 1500,
            "segment": "OPTIONS",
            "side": "SELL",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["notional_turnover"] == 150000.0
    assert data["stt"] == 225.0  # 0.15% on sell premium from 2026-04-01
    assert data["brokerage"] == 20.0  # Capped at ₹20


def test_mask_email_and_flattrade_status_privacy(monkeypatch):
    """Verify broker status endpoints mask emails and overlay split-compute WS state."""
    from types import SimpleNamespace
    from web.routers.market_fyers_router import _mask_email

    assert _mask_email("pallaviag2020@gmail.com") == "pxxxxxxxxxx20@gxxxl.com"
    assert _mask_email("") == ""

    fake_ft = SimpleNamespace(
        account_id="FZ12345",
        is_authenticated=lambda: True,
        get_profile=lambda: {
            "name": "Test User",
            "user_id": "FZ12345",
            "email": "alice.smith@example.com",
        },
        get_funds=lambda: {"available_cash": 100.0, "used_margin": 0.0, "total_balance": 100.0},
        _ws=None,
        _subscriptions=set(),
    )
    monkeypatch.setattr("brokers.session.get_all_brokers", lambda: {"flattrade": fake_ft})
    monkeypatch.setattr("config.runtime_profile.is_broker_ws_delegated_to_compute", lambda: True)
    monkeypatch.setattr(
        "engine.compute_telemetry.read_fresh_compute_telemetry",
        lambda: {
            "flattrade_ws": {"connected": True, "state": "CONNECTED", "subscriptions_count": 4}
        },
    )
    client = TestClient(app)
    res = client.get("/api/flattrade/status")
    assert res.status_code == 200
    body = res.json()
    assert body["telemetry_source"] == "SPLIT_COMPUTE"
    assert body["websocket"]["connected"] is True
    assert "alice.smith@example.com" not in body["profile"]["email"]
    assert body["profile"]["email"].endswith("@exxxxxe.com")


def test_api_preflight_passes_stale_ok_by_default(monkeypatch):
    """Normal /api/preflight uses stale_ok=True to avoid blocking HTTP on full >20MB quick_check."""
    captured = {}

    class _FakeReport:
        def to_dict(self):
            return {"healthy": True, "mode": "SIMULATE", "checks": [], "masked_env": {}}

    def _fake_run_preflight(*, verbose=False, force_db_check=False, stale_ok=False):
        captured["force_db_check"] = force_db_check
        captured["stale_ok"] = stale_ok
        return _FakeReport()

    monkeypatch.setattr("engine.preflight.run_preflight", _fake_run_preflight)
    client = TestClient(app)
    assert client.get("/api/preflight").status_code == 200
    assert captured == {"force_db_check": False, "stale_ok": True}
    assert client.get("/api/preflight?force_db_check=true").status_code == 200
    assert captured == {"force_db_check": True, "stale_ok": False}
