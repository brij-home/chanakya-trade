"""
tests/test_fyers_prime_calibration.py
─────────────────────────────────────
Deterministic regression suite calibrating ChanakyaTrade against official FYERS API v3
Plans, Limits, Categories, WebSockets, and Error Code -429 / >3-strikes day-block rules.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock

from brokers.fyers import (
    FyersAPI,
    _is_fyers_rate_limit_error,
    _record_fyers_failure_if_applicable,
)
from market.fyers_circuit_breaker import CircuitPlane, FyersCircuitBreaker
from market.fyers_rate_gate import FyersCallCategory, UnifiedFyersRateGate


def test_official_api_category_bucket_separation_and_standard_caps(tmp_path, monkeypatch) -> None:
    """Screeners/MarketStatus share DATA limits; Margin/UserInfo share TX limits."""
    quota_file = tmp_path / "fyers_daily_quota.json"
    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", quota_file)

    std = UnifiedFyersRateGate(plan="STANDARD")
    assert std._tx_max_per_min == 160.0
    assert std._tx_max_per_day == 95_000.0
    assert std._max_per_min == 40.0
    assert std._max_per_day == 4500.0
    assert std._screener_daily_cap == 50

    assert std.acquire(FyersCallCategory.SCREENER, timeout=0.5) is True
    assert std.acquire(FyersCallCategory.DATA_AUX, timeout=0.5) is True
    assert std.acquire(FyersCallCategory.TX_AUX, timeout=0.5) is True

    diag = std.get_diagnostics()
    assert diag["daily_data_requests"] == 2
    assert diag["daily_tx_requests"] == 1
    assert diag["screener_daily_cap"] == 50

    # Enforce Standard 50/day Screener limit cleanly
    std._daily_by_category[FyersCallCategory.SCREENER] = 50
    assert std.acquire(FyersCallCategory.SCREENER, timeout=0.1) is False
    assert std.acquire(FyersCallCategory.ORDER, timeout=0.1) is True


def test_error_code_minus_429_detection_single_strike_and_minute_reset(
    tmp_path, monkeypatch
) -> None:
    """Verify -429 detection, full 62s unhinted minute cooldown, and zero double strike counting."""
    quota_file = tmp_path / "fyers_daily_quota.json"
    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", quota_file)

    assert _is_fyers_rate_limit_error({"code": -429, "message": "Request limit"}) is True
    assert (
        _is_fyers_rate_limit_error(
            {"code": 400, "message": "User is blocked for the rest of the day"}
        )
        is True
    )

    gate = UnifiedFyersRateGate(plan="PRIME")
    cb = FyersCircuitBreaker(cooldown_sec=60.0)
    monkeypatch.setattr("brokers.fyers.get_fyers_circuit_breaker", lambda: cb)
    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: gate)
    monkeypatch.setattr("brokers.fyers._fyers_rate_limiter", gate)

    recorded = _record_fyers_failure_if_applicable(
        {"s": "error", "code": -429, "message": "API limit exceeded"},
        plane=CircuitPlane.SCREENERS,
    )
    assert recorded is True
    assert cb.is_tripped(CircuitPlane.SCREENERS) is True
    assert cb.is_tripped(CircuitPlane.EXECUTION) is False

    diag = gate.get_diagnostics()
    # Must record exactly 1 strike (not 2) on DATA bucket, with >=60s minute reset cooldown
    assert diag["daily_429_strikes"] == 1
    assert diag["daily_429_strikes_data"] == 1
    assert diag["daily_429_strikes_tx"] == 0
    assert diag["rest_of_day_block_risk"] == "ELEVATED"
    assert (gate._cooldown_until - gate._last_429_ts) >= 60.0


def test_strike_3_rest_of_day_shield_persists_and_blocks_strike_4(tmp_path, monkeypatch) -> None:
    """Reaching Strike 3 activates persistent rest-of-day shield while keeping emergency ORDER alive."""
    quota_file = tmp_path / "fyers_daily_quota.json"
    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", quota_file)

    gate1 = UnifiedFyersRateGate(plan="PRIME")
    gate1.notify_rate_limited(cooldown_sec=0.05, count_strike=True, bucket="DATA")
    assert gate1.get_diagnostics()["rest_of_day_block_risk"] == "ELEVATED"

    gate1.notify_rate_limited(cooldown_sec=0.05, count_strike=True, bucket="DATA")
    assert gate1.get_diagnostics()["rest_of_day_block_risk"] == "CRITICAL_1_AWAY"
    # Strike 2 sheds background tiers immediately even with generous timeout
    assert gate1.acquire(FyersCallCategory.HISTORICAL, timeout=1.0) is False
    assert gate1.acquire(FyersCallCategory.SCREENER, timeout=1.0) is False
    assert gate1.acquire(FyersCallCategory.SCANNER_QUOTE, timeout=1.0) is False

    # Strike 3 activates persistent emergency minute shield for the rest of the day
    gate1.notify_rate_limited(cooldown_sec=0.05, count_strike=True, bucket="DATA")
    diag1 = gate1.get_diagnostics()
    assert diag1["minute_shield_active"] is True
    assert diag1["rest_of_day_block_risk"] == "SHIELDED"
    assert diag1["status"] == "SHIELDED_429"
    assert gate1.acquire(FyersCallCategory.DEPTH_CHAIN, timeout=0.5) is False
    assert gate1.acquire(FyersCallCategory.ORDER, timeout=0.5) is True

    # Emulate restart in the same IST session: Strike 3 shield stays armed
    gate2 = UnifiedFyersRateGate(plan="PRIME")
    assert gate2.get_diagnostics()["daily_429_strikes_data"] == 3
    assert gate2.get_diagnostics()["minute_shield_active"] is True
    assert gate2.acquire(FyersCallCategory.HISTORICAL, timeout=0.5) is False
    assert gate2.acquire(FyersCallCategory.ORDER, timeout=0.5) is True


def test_screener_stops_immediately_on_minus_429_without_retry(monkeypatch) -> None:
    """-360 retries once cleanly; -429 must STOP immediately and never burn strikes retrying."""
    cb = FyersCircuitBreaker(cooldown_sec=60.0)
    monkeypatch.setattr("brokers.fyers.get_fyers_circuit_breaker", lambda: cb)
    gate = UnifiedFyersRateGate(plan="PRIME")
    gate.reset_state()
    monkeypatch.setattr("brokers.fyers._fyers_rate_limiter", gate)
    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: gate)

    calls = 0

    class _FakeSDK:
        def screeners_standard(self, payload):
            nonlocal calls
            calls += 1
            return {"s": "error", "code": -429, "message": "Per-minute limit reached (-429)"}

    api = FyersAPI(app_id="TEST-100", secret_key="sec")
    api._access_token = "tok"
    monkeypatch.setattr(api, "_get_fyers", lambda: _FakeSDK())

    res = api.get_screener_standard("top_gainers", universe="cs004")
    assert res["code"] == -429
    assert calls == 1  # Zero retry storm on -429
    assert gate.get_diagnostics()["daily_429_strikes_data"] == 1
    assert cb.is_tripped(CircuitPlane.SCREENERS) is True


def test_margin_tx_bucket_and_seconds_history_bounds(monkeypatch) -> None:
    """check_order_margin uses TX_AUX; Seconds data rejects STANDARD & clamps PRIME >30d."""
    gate = UnifiedFyersRateGate(plan="STANDARD")
    monkeypatch.setattr("brokers.fyers._fyers_rate_limiter", gate)

    api = FyersAPI(app_id="TEST-100", secret_key="sec")
    api._access_token = "tok"
    mock_sdk = MagicMock()
    mock_sdk.history.return_value = {"s": "ok", "candles": []}
    monkeypatch.setattr(api, "_get_fyers", lambda: mock_sdk)

    # STANDARD must reject Seconds requests without spending API quota
    assert api.get_historical_data("NIFTY", interval="5s") == []
    assert mock_sdk.history.call_count == 0

    # PRIME clamps explicit >30d lookback on Seconds history cleanly to <=30d
    gate.recalibrate("PRIME")
    old_from = datetime.now() - timedelta(days=90)
    api.get_historical_data("RELIANCE", interval="15s", from_date=old_from, to_date=datetime.now())
    assert mock_sdk.history.call_count >= 1
    first_payload = mock_sdk.history.call_args_list[0][0][0]
    sent_from = datetime.strptime(first_payload["range_from"], "%Y-%m-%d")
    assert (datetime.now() - sent_from).days <= 31

    # check_order_margin charges TX bucket (TX_AUX) rather than DATA bucket
    mock_http_resp = MagicMock()
    mock_http_resp.status_code = 200
    mock_http_resp.json.return_value = {
        "s": "ok",
        "data": {"margin_total": 12000.0, "margin_avail": 150000.0},
    }
    mock_http_client = MagicMock()
    mock_http_client.post.return_value = mock_http_resp
    monkeypatch.setattr("market.http_pool.get_shared_client", lambda: mock_http_client)
    monkeypatch.setattr("brokers.fyers.get_fyers_circuit_breaker", lambda: FyersCircuitBreaker())

    before_tx = gate.get_diagnostics()["daily_tx_requests"]
    before_data = gate.get_diagnostics()["daily_data_requests"]
    margin_res = api.check_order_margin(
        [{"symbol": "NSE:NIFTY26DEC24500CE", "qty": 65, "side": "BUY", "price": 100.0}]
    )
    assert margin_res["status"] == "ok"
    after_diag = gate.get_diagnostics()
    assert after_diag["daily_tx_requests"] == before_tx + 1
    assert after_diag["daily_data_requests"] == before_data


def test_websocket_enforces_global_per_user_datasocket_cap(monkeypatch) -> None:
    """Per-user DataSocket cap counts L1 + Depth combined and respects STANDARD 100 vs PRIME 5000."""
    from market.websocket import WebSocketManager

    gate = UnifiedFyersRateGate(plan="STANDARD")
    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: gate)

    mgr = WebSocketManager()
    assert mgr._get_data_socket_cap() == 100

    mgr._subscribed = {f"NSE:SYM{i}-EQ" for i in range(95)}
    mgr._depth_subscribed = {"NSE:EXTRA1-EQ", "NSE:EXTRA2-EQ", "NSE:SYM0-EQ"}
    mgr._connected = True
    mgr._ws = MagicMock()

    added = mgr.subscribe_depth(
        ["NSE:EXTRA3-EQ", "NSE:EXTRA4-EQ", "NSE:EXTRA5-EQ", "NSE:EXTRA6-EQ"],
        max_depth_symbols=10,
    )
    # 95 L1 + 2 unique depth-only = 97 used -> only 3 remaining out of 100 global cap
    assert len(added) == 3

    gate.recalibrate("PRIME")
    assert mgr._get_data_socket_cap() == 4999


def test_auto_login_totp_aborts_immediately_on_step5_429(monkeypatch) -> None:
    """HTTP 429 on headless auto-login Step 5 must not trigger a 1.5s retry storm."""
    import pyotp
    import requests

    monkeypatch.setattr(pyotp, "TOTP", lambda *_a, **_kw: MagicMock(now=lambda: "123456"))

    post_calls: list[str] = []

    def _fake_post(url: str, **_kwargs):
        post_calls.append(url)
        resp = MagicMock()
        if url.endswith("/send_login_otp") or url.endswith("/verify_otp"):
            resp.status_code = 200
            resp.json.return_value = {"request_key": "rk"}
        elif url.endswith("/verify_pin"):
            resp.status_code = 200
            resp.json.return_value = {"data": {"access_token": "inter_tok"}}
        elif url.endswith("/token"):
            resp.status_code = 200
            resp.json.return_value = {"Url": "http://127.0.0.1:8765/?auth_code=AUTH123"}
        elif url.endswith("/validate-authcode"):
            resp.status_code = 429
            resp.text = "Too Many Requests"
        return resp

    monkeypatch.setattr(requests, "post", _fake_post)
    monkeypatch.setattr("brokers.fyers.time.sleep", lambda _s: None)

    api = FyersAPI(app_id="TEST-100", secret_key="sec")
    api._fy_id = "FY001"
    api._totp_secret = "JBSWY3DPEHPK3PXP"
    api._pin = "1234"

    try:
        api._auto_login_totp()
        raise AssertionError("Expected RuntimeError on Step 5 HTTP 429")
    except RuntimeError as exc:
        assert "429" in str(exc)

    # Exactly 1 Step-5 validate-authcode attempt (no retry on HTTP 429)
    assert sum(1 for u in post_calls if u.endswith("/validate-authcode")) == 1


def test_expiries_and_optionchain_seeding_and_capability_telemetry(tmp_path, monkeypatch) -> None:
    """Verify get_expiries propagates -429, chain seeds CE/PE L1 quotes, and capability shows strikes."""
    from collections import OrderedDict
    from market.quotes import normalize_instrument

    quota_file = tmp_path / "fyers_daily_quota.json"
    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", quota_file)

    gate = UnifiedFyersRateGate(plan="PRIME")
    cb = FyersCircuitBreaker(cooldown_sec=60.0)
    monkeypatch.setattr("brokers.fyers.get_fyers_circuit_breaker", lambda: cb)
    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: gate)
    monkeypatch.setattr("brokers.fyers._fyers_rate_limiter", gate)

    api = FyersAPI(app_id="TEST-100", secret_key="sec")
    api._access_token = "tok"
    api._expiry_ts_cache = {}
    api._expiries_dates_cache = {}

    class _ErrorChainSDK:
        def optionchain(self, _params):
            return {"s": "error", "code": -429, "message": "Rate limit exceeded (-429)"}

    monkeypatch.setattr(api, "_get_fyers", lambda: _ErrorChainSDK())
    monkeypatch.setattr(api, "_resolve_expiries_from_symbol_master", lambda _u: ([], {}))

    assert api.get_expiries("NIFTY") == []
    assert cb.is_tripped(CircuitPlane.DATA_CHAIN) is True
    assert gate.get_diagnostics()["daily_429_strikes_data"] == 1

    cap = api.get_fyers_capability_status()
    assert cap["rate_gate"]["daily_429_strikes_data"] == 1
    assert cap["rate_gate"]["rest_of_day_block_risk"] == "ELEVATED"
    assert cap["rate_gate"]["minute_shield_active"] is False

    # Reset both CB and RateGate cooldown and verify option contract seeding into L1 cache
    cb.reset()
    gate.reset_state()
    local_cache: OrderedDict = OrderedDict()
    monkeypatch.setattr("market.quotes._QUOTE_CACHE", local_cache)

    class _GoodChainSDK:
        def optionchain(self, _params):
            return {
                "s": "ok",
                "data": {
                    "callOi": 1000,
                    "putOi": 1200,
                    "expiryData": [{"date": "03-12-2026", "expiry": "1764757800"}],
                    "optionsChain": [
                        {"strike_price": -1, "ltp": 24500.0, "symbol": "NSE:NIFTY50-INDEX"},
                        {
                            "symbol": "NSE:NIFTY26D0324500CE",
                            "strike_price": 24500,
                            "option_type": "CE",
                            "ltp": 142.5,
                            "oi": 500000,
                            "volume": 95000,
                            "bid": 142.0,
                            "ask": 143.0,
                        },
                    ],
                },
            }

    monkeypatch.setattr(api, "_get_fyers", lambda: _GoodChainSDK())
    chain = api.get_options_chain("NIFTY")
    assert len(chain) == 1
    norm_key = normalize_instrument("NSE:NIFTY26D0324500CE")
    assert norm_key in local_cache
    assert local_cache[norm_key][1].last_price == 142.5
    assert local_cache[norm_key][1].ask == 143.0


def test_tbt_url_429_backoff_ws_recalibrate_and_strike_alert_copy(tmp_path, monkeypatch) -> None:
    """Verify TBT URL 429 trips CB, WS sub manager follows plan cap, and Telegram message isn't stale."""
    import requests
    import market.fyers_sdk_hardening as fsh
    from market.ws_subscription_manager import WsSubscriptionManager

    quota_file = tmp_path / "fyers_daily_quota.json"
    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", quota_file)

    gate = UnifiedFyersRateGate(plan="STANDARD")
    cb = FyersCircuitBreaker(cooldown_sec=60.0)
    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: gate)
    monkeypatch.setattr("market.fyers_circuit_breaker.get_fyers_circuit_breaker", lambda: cb)

    # Mock TBT URL lookup receiving HTTP 429
    fsh._TBT_URL_CACHE.clear()
    fake_tbt_ws = MagicMock()
    fake_tbt_ws.getUrl = lambda tok: "https://original.example"
    monkeypatch.setattr(
        requests,
        "get",
        lambda *_a, **_kw: MagicMock(status_code=429, headers={"Retry-After": "90"}),
    )
    monkeypatch.setattr(
        "market.http_pool.get_shared_client",
        lambda: MagicMock(
            get=lambda *_a, **_kw: MagicMock(status_code=429, headers={"Retry-After": "90"})
        ),
    )
    fsh._patch_tbt_url_lookup(fake_tbt_ws)
    url = fake_tbt_ws.getUrl("APP:TOK")
    assert url == fsh._TBT_FALLBACK_URL
    assert cb.is_tripped(CircuitPlane.DATA_QUOTES) is True

    # WsSubscriptionManager adapts between STANDARD (100) and PRIME (4999)
    ws_mgr = WsSubscriptionManager()
    assert ws_mgr._max_subscriptions == 100
    gate.recalibrate("PRIME")
    assert ws_mgr.recalibrate_capacity() == 4999

    # Circuit breaker daily exhaustion Telegram alert must reflect actual plan (not hardcoded 5,000)
    sent_msgs: list[str] = []
    monkeypatch.setattr(
        "bot.telegram_bot.dispatch_audited_system_push", lambda m, **_kw: sent_msgs.append(m)
    )
    monkeypatch.setattr("web.sse.event_bus.publish_sync", lambda *_a, **_kw: None)
    cb2 = FyersCircuitBreaker(cooldown_sec=60.0)
    cb2.record_failure(
        status_code=429, error_message="Prime plan limit of 500,000 requests/day reached"
    )
    assert sent_msgs
    assert "480,000 req/day PRIME Plan" in sent_msgs[0]
    assert "5,000 req/day" not in sent_msgs[0]


def test_auth_and_cloudflare_429_never_burn_data_strikes_and_real_429_records_audit(
    tmp_path, monkeypatch
) -> None:
    """Auth/login/Cloudflare-1015 429s must NOT burn Data API strikes; real -429 records strike_events."""
    quota_file = tmp_path / "fyers_daily_quota.json"
    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", quota_file)

    gate = UnifiedFyersRateGate(plan="PRIME")
    cb = FyersCircuitBreaker(cooldown_sec=60.0)
    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: gate)
    monkeypatch.setattr("market.fyers_circuit_breaker.get_fyers_circuit_breaker", lambda: cb)
    monkeypatch.setattr("web.sse.event_bus.publish_sync", lambda *_a, **_kw: None)

    # 1. Headless auth 429 and Cloudflare 1015 (/profile) must trip CB cooldown WITHOUT incrementing Data strikes
    cb.record_failure(
        status_code=429,
        error_message="Fyers auto-login step 1 failed (HTTP 429): Too many requests.",
        is_429=True,
    )
    cb.record_failure(
        status_code=429,
        error_message="Cloudflare Error 1015 on /profile rate limited",
        is_429=True,
    )
    diag_after_auth = gate.get_diagnostics()
    assert diag_after_auth["daily_429_strikes"] == 0
    assert diag_after_auth["daily_429_strikes_data"] == 0
    assert diag_after_auth["strike_events"] == []
    assert diag_after_auth["aimd_scale_data"] == 1.0
    assert diag_after_auth["lockout_shield_active"] is False
    assert diag_after_auth["congestion_tier"] == "GREEN"

    # 2. Genuine Data API -429 DOES record 1 strike with auditable strike_events metadata
    cb2 = FyersCircuitBreaker(cooldown_sec=60.0)
    cb2.record_failure(
        status_code=-429,
        error_message="Per-minute Data API limit reached (-429)",
        is_429=True,
        plane=CircuitPlane.DATA_CHAIN,
    )
    diag_after_real = gate.get_diagnostics()
    assert diag_after_real["daily_429_strikes_data"] == 1
    assert len(diag_after_real["strike_events"]) == 1
    assert diag_after_real["strike_events"][0]["bucket"] == "DATA"
    assert "-429" in diag_after_real["strike_events"][0]["reason"]
