"""Regression tests for smart 429 throttling, cross-process auth backoff, and Flattrade BFO anchors."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from email.utils import formatdate
from pathlib import Path
from unittest.mock import MagicMock

import httpx


def test_parse_retry_after_numeric_and_http_date():
    from brokers.auth_backoff import parse_retry_after_sec

    assert parse_retry_after_sec({"Retry-After": "42"}) == 42.0
    assert parse_retry_after_sec({"retry-after": "5000"}, max_sec=1200.0) == 1200.0
    assert parse_retry_after_sec({"Retry-After": "0.1"}, min_sec=1.5) == 1.5
    assert parse_retry_after_sec({"Retry-After": "not-a-date"}) is None
    assert parse_retry_after_sec({}) is None

    future_http_date = formatdate(time.time() + 90.0, usegmt=True)
    parsed = parse_retry_after_sec({"Retry-After": future_http_date})
    assert parsed is not None
    assert 60.0 <= parsed <= 120.0


def test_auth_backoff_store_persists_and_syncs_across_instances(tmp_path: Path):
    from brokers.auth_backoff import AuthBackoffStore

    state_file = tmp_path / "fyers_auth_state.json"
    writer = AuthBackoffStore("fyers", state_path=state_file)
    reader = AuthBackoffStore("fyers", state_path=state_file)

    rem = writer.record_failure("HTTP 429", cooldown_sec=300.0, status_code=429)
    assert rem > 290.0
    assert state_file.exists()

    # Second process/instance observes persisted cooldown immediately
    assert reader.remaining(force_disk=True) > 290.0
    snap = reader.snapshot()
    assert snap["active"] is True
    assert snap["failure_count"] == 1
    assert snap["last_status_code"] == 429

    # Successful login in sibling clears backoff everywhere
    writer.reset()
    assert reader.remaining(force_disk=True) == 0.0
    assert reader.snapshot()["active"] is False


def test_compute_jittered_backoff_bounds():
    from brokers.auth_backoff import compute_jittered_backoff

    for _ in range(10):
        val = compute_jittered_backoff(300.0, 1, max_sec=1200.0, jitter_frac=0.15)
        assert 300.0 <= val <= 345.0
        capped = compute_jittered_backoff(300.0, 99, max_sec=1200.0, max_exp=2, jitter_frac=0.15)
        assert 1200.0 >= capped >= 1200.0 or capped <= 1200.0


def test_flattrade_encode_jdata_escapes_special_chars_and_token():
    from brokers.flattrade import _encode_jdata_form

    raw = _encode_jdata_form({"uid": "FZ1", "tsym": "M&M-EQ", "note": "a+b%c#d"}, "tok+1/2=")
    assert r"M\u0026M-EQ" in raw
    assert r"a\u002bb\u0025c\u0023d" in raw
    assert "&jKey=tok%2B1%2F2%3D" in raw


def test_flattrade_bfo_future_anchor_exact_root_and_rejects_wrong_underlying(monkeypatch):
    from brokers.flattrade import (
        FlattradeAPI,
        _CACHE_LOCK,
        _FLATTRADE_FUT_TSYM_CACHE,
        _FLATTRADE_OC_NEG_CACHE,
    )

    with _CACHE_LOCK:
        _FLATTRADE_FUT_TSYM_CACHE.clear()
        _FLATTRADE_OC_NEG_CACHE.clear()

    api = FlattradeAPI.__new__(FlattradeAPI)
    api._token = "tok"
    api._token_date = datetime.now(timezone.utc).date().isoformat()
    api.user_id = "FZ1"
    api._account_id = "FZ1"
    api._client = MagicMock()
    api._ocq_sem = None
    calls = []

    def _fake_post(endpoint, payload, *, authenticated=True):
        calls.append((endpoint, dict(payload)))
        if endpoint == "SearchScrip" and payload["stext"] == "SENSEX":
            return {
                "stat": "Ok",
                "values": [
                    {"tsym": "SENSEX5026DECFUT"},
                    {"tsym": "SENSEX26DECFUT"},
                ],
            }
        if endpoint == "SearchScrip" and payload["stext"] == "NIFTY":
            # Only wrong underlying NIFTYNXT50 present -> must NOT silently substitute!
            return {"stat": "Ok", "values": [{"tsym": "NIFTYNXT5029DEC26F"}]}
        if endpoint == "GetOptionChain":
            return {"stat": "Ok", "values": []}
        return {"stat": "Ok", "values": []}

    monkeypatch.setattr(api, "_post", _fake_post)
    monkeypatch.setattr(api, "_resolve_option_chain_spot", lambda *a, **kw: 84000.0)

    api.get_options_chain("SENSEX")
    oc_calls = [p for ep, p in calls if ep == "GetOptionChain"]
    assert len(oc_calls) == 1
    assert oc_calls[0]["tsym"] == "SENSEX26DECFUT"

    calls.clear()
    assert api.get_options_chain("NIFTY") == []
    assert [p for ep, p in calls if ep == "GetOptionChain"] == []


def test_flattrade_get_option_chain_negative_caches_http_400(monkeypatch):
    from brokers.flattrade import (
        FlattradeAPI,
        _CACHE_LOCK,
        _FLATTRADE_FUT_TSYM_CACHE,
        _FLATTRADE_OC_NEG_CACHE,
    )

    with _CACHE_LOCK:
        _FLATTRADE_FUT_TSYM_CACHE.clear()
        _FLATTRADE_OC_NEG_CACHE.clear()

    api = FlattradeAPI.__new__(FlattradeAPI)
    api._token = "tok"
    api.user_id = "FZ1"
    api._account_id = "FZ1"
    api._client = MagicMock()
    oc_attempts = 0

    def _fake_post(endpoint, payload, *, authenticated=True):
        nonlocal oc_attempts
        if endpoint == "SearchScrip":
            return {"stat": "Ok", "values": [{"tsym": "BANKEX26DECFUT"}]}
        if endpoint == "GetOptionChain":
            oc_attempts += 1
            req = httpx.Request(
                "POST", "https://piconnect.flattrade.in/PiConnectAPI/GetOptionChain"
            )
            resp = httpx.Response(
                400, json={"stat": "Not_Ok", "emsg": "Invalid Input"}, request=req
            )
            raise httpx.HTTPStatusError("400 Bad Request", request=req, response=resp)
        return {"stat": "Ok", "values": []}

    monkeypatch.setattr(api, "_post", _fake_post)
    monkeypatch.setattr(api, "_resolve_option_chain_spot", lambda *a, **kw: 60000.0)

    assert api.get_options_chain("BANKEX") == []
    assert api.get_options_chain("BANKEX") == []
    # Second call suppressed by negative cache
    assert oc_attempts == 1


def test_flattrade_rate_gate_aimd_scale_down_and_recover():
    from market.flattrade_rate_gate import UnifiedFlattradeRateGate

    gate = UnifiedFlattradeRateGate(max_per_sec=8.0, max_per_min=300.0)
    gate.notify_rate_limited(10.0)
    assert gate._aimd_scale == 0.6
    # Recovery waits until cooldown clears
    gate._cooldown_until = time.time() - 1.0
    gate._aimd_last_recover = time.time() - 20.0
    gate.record_success()
    assert gate._aimd_scale == 0.7


def test_fyers_rate_gate_syncs_cross_process_cooldown(tmp_path: Path):
    from market.fyers_rate_gate import UnifiedFyersRateGate, _mono_epoch

    quota_file = tmp_path / "fyers_daily_quota.json"
    gate = UnifiedFyersRateGate(plan="PRIME")
    gate._quota_file = quota_file
    future_wall = time.time() + 45.0
    payload = {
        "date": gate._today_str,
        "requests": 12,
        "data_requests": 12,
        "tx_requests": 0,
        "daily_429_strikes": 2,
        "daily_429_strikes_data": 2,
        "daily_429_strikes_tx": 0,
        "minute_shield_active_data": False,
        "minute_shield_active_tx": False,
        "cooldown_until_wall_data": future_wall,
        "cooldown_until_wall_tx": 0.0,
        "by_category": {},
    }
    quota_file.write_text(json.dumps(payload), encoding="utf-8")

    now_me = _mono_epoch()
    with gate._lock:
        gate._last_disk_sync_mono = 0.0
        gate._last_disk_mtime_ns = 0
        gate._sync_cross_process_cooldowns_locked(now_me)

    assert gate._daily_429_strikes_data == 2
    assert gate._cooldown_until > now_me + 30.0


def test_broker_status_helpers_exposes_auth_backoff_fields():
    from web.routers.broker_status_helpers import compute_fyers_token_expiry_meta

    meta = compute_fyers_token_expiry_meta(Path("C:/nonexistent/fyers.json"))
    assert "auth_backoff_active" in meta
    assert "auth_backoff_remaining_sec" in meta
    assert "auth_last_error" in meta


def test_noren_options_excluded_from_yfinance_and_websocket_eq_suffix():
    from brokers.fyers import _to_fyers_symbol
    from market.quotes import is_yf_eligible
    from market.websocket import _to_ws_symbol

    for raw in (
        "NIFTY29DEC26P25350",
        "BANKNIFTY29DEC26P62400",
        "NSE:NIFTY29DEC26P25350",
        "NIFTY29DEC26F",
    ):
        assert is_yf_eligible(raw) is False
        assert not _to_fyers_symbol(raw).endswith("-EQ")
        assert not _to_ws_symbol(raw).endswith("-EQ")

    assert is_yf_eligible("RELIANCE") is True
