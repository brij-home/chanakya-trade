"""Tests for non-breaking API standardization contract (web/response_contract.py)."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.response_contract import (
    API_SCHEMA_VERSION,
    ApiContractHeadersMiddleware,
    iso_ist_now,
    normalize_api_status,
    standard_response,
    to_iso_ist,
)


def test_normalize_api_status_canonical_mapping():
    assert normalize_api_status("ok") == "OK"
    assert normalize_api_status("OK") == "OK"
    assert normalize_api_status("success") == "OK"
    assert normalize_api_status("healthy") == "HEALTHY"
    assert normalize_api_status("degraded") == "DEGRADED"
    assert normalize_api_status("unsupported_exchange") == "UNSUPPORTED_EXCHANGE"
    assert normalize_api_status("complete") == "COMPLETE"
    assert normalize_api_status("") == "UNAVAILABLE"
    assert normalize_api_status(None) == "UNAVAILABLE"


def test_to_iso_ist_normalizes_all_formats_honestly():
    now_str = iso_ist_now()
    assert now_str.endswith("+05:30")

    # UTC ISO -> +05:30
    assert to_iso_ist("2026-12-21T08:00:00Z") == "2026-12-21T13:30:00+05:30"
    assert to_iso_ist("2026-12-21T08:00:00+00:00") == "2026-12-21T13:30:00+05:30"
    # Display prose IST -> ISO-8601 IST
    assert to_iso_ist("21 Dec 2026, 13:44:04 IST") == "2026-12-21T13:44:04+05:30"
    # Epoch seconds and ms
    dt_utc = datetime(2026, 12, 21, 8, 0, 0, tzinfo=timezone.utc)
    assert to_iso_ist(dt_utc.timestamp()) == "2026-12-21T13:30:00+05:30"
    assert to_iso_ist(dt_utc.timestamp() * 1000.0) == "2026-12-21T13:30:00+05:30"
    # Invalid/empty -> None (no fabrication)
    assert to_iso_ist(None) is None
    assert to_iso_ist("") is None
    assert to_iso_ist("not-a-timestamp") is None
    assert to_iso_ist(0) is None


def test_standard_response_preserves_legacy_status_and_adds_canonical():
    out = standard_response({"x": 1}, status="ok", provenance="LIVE_CHAIN")
    assert out["status"] == "ok"
    assert out["canonical_status"] == "OK"
    assert out["schema_version"] == API_SCHEMA_VERSION
    assert out["as_of"].endswith("+05:30")
    assert out["provenance"] == "LIVE_CHAIN"
    assert out["data"] == {"x": 1}


def test_middleware_adds_contract_headers_without_mutating_body(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    app = FastAPI()
    app.add_middleware(ApiContractHeadersMiddleware)

    @app.get("/api/sample")
    async def _sample():
        return {"status": "ok", "value": 42}

    @app.get("/static/asset")
    async def _static():
        return {"raw": True}

    client = TestClient(app)
    r = client.get("/api/sample")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "value": 42}
    assert r.headers["X-Chanakya-Schema-Version"] == API_SCHEMA_VERSION
    assert r.headers["X-Chanakya-As-Of"].endswith("+05:30")
    assert r.headers["X-Chanakya-Mode"] == "PAPER"

    r_static = client.get("/static/asset")
    assert "X-Chanakya-Schema-Version" not in r_static.headers
