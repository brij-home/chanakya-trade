"""Tests for alpha.post_close_bundle, anti-lookahead delivery churn lookup, API & MCP."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from alpha.post_close_bundle import (
    get_low_delivery_churn_veto_info,
    load_post_close_alpha_snapshots,
    reset_post_close_cache,
)
from web.api import app
from web.mcp import MCPServer


def _write_sample_snapshot(target: Path, session_date: str = "2027-01-01") -> None:
    payload = {
        "schema_version": 1,
        "generated_at_ist": "2027-01-02T09:00:00+05:30",
        "provenance": "RESEARCH_ONLY_READ_ONLY",
        "vol_core": {
            "GLOBAL_4": {"status": "OK", "weights": {"NIFTYBEES": 0.4}},
            "DOMESTIC_3": {"status": "OK", "weights": {"NIFTYBEES": 0.5}},
        },
        "delivery_panic": {
            "status": "OK",
            "latest_session_date": session_date,
            "low_delivery_vetoes": [],
            "low_delivery_veto_map": {"PETRONET": -4.77, "EICHERMOT": -2.62},
        },
        "uptrend_panic": {
            "status": "OK",
            "latest_session_date": session_date,
            "triggers": [],
        },
    }
    target.write_text(json.dumps(payload), encoding="utf-8")


def test_low_delivery_churn_lookup_strict_causality_and_staleness(tmp_path):
    reset_post_close_cache()
    snap = tmp_path / "latest_post_close_alpha.json"
    _write_sample_snapshot(snap, session_date="2027-01-01")

    # Causal next session -> hits full veto map
    hit = get_low_delivery_churn_veto_info("NSE:PETRONET-EQ", as_of_date="2027-01-02", path=snap)
    assert hit["available"] is True
    assert hit["would_veto"] is True
    assert hit["shadow_only"] is True
    assert hit["delivery_z"] == -4.77

    # Non-vetoed symbol returns available=True, would_veto=False
    miss = get_low_delivery_churn_veto_info("TCS", as_of_date="2027-01-02", path=snap)
    assert miss["available"] is True
    assert miss["would_veto"] is False

    # Same-day snapshot must fail closed (anti-lookahead)
    same = get_low_delivery_churn_veto_info("PETRONET", as_of_date="2027-01-01", path=snap)
    assert same["available"] is False
    assert same["would_veto"] is False
    assert same["reason"] == "SAME_DAY_OR_FUTURE_SNAPSHOT"

    # Stale snapshot (>10d) must fail closed
    stale = get_low_delivery_churn_veto_info("PETRONET", as_of_date="2027-01-20", path=snap)
    assert stale["available"] is False
    assert stale["reason"] == "STALE_DELIVERY_SNAPSHOT"

    # Missing file fails closed
    absent = load_post_close_alpha_snapshots(path=tmp_path / "missing.json")
    assert absent["status"] == "UNAVAILABLE"


def test_alpha_api_and_mcp_resources_read_only(tmp_path, monkeypatch):
    reset_post_close_cache()
    snap = tmp_path / "latest_post_close_alpha.json"
    _write_sample_snapshot(snap)
    monkeypatch.setattr("alpha.post_close_bundle.snapshot_path", lambda: snap)

    client = TestClient(app)
    r_vol = client.get("/api/v1/alpha/vol-core?preset=GLOBAL_4")
    assert r_vol.status_code == 200
    assert r_vol.json()["data"]["status"] == "OK"

    r_bad = client.get("/api/v1/alpha/vol-core?preset=INVALID")
    assert r_bad.status_code == 400

    r_del = client.get("/api/v1/alpha/delivery-panic")
    assert r_del.status_code == 200
    assert r_del.json()["data"]["low_delivery_veto_map"]["PETRONET"] == -4.77

    r_up = client.get("/api/v1/alpha/uptrend-panic")
    assert r_up.status_code == 200
    assert r_up.json()["data"]["status"] == "OK"

    server = MCPServer()
    uris = {r["uri"] for r in server.get_resources_list()}
    assert {
        "chanakya://alpha/vol-core",
        "chanakya://alpha/delivery-panic",
        "chanakya://alpha/uptrend-panic",
    }.issubset(uris)
    assert "GLOBAL_4" in server.read_resource("chanakya://alpha/vol-core")
    assert server.read_resource("chanakya://alpha/delivery-panic")["status"] == "OK"
    assert server.read_resource("chanakya://alpha/uptrend-panic")["status"] == "OK"
