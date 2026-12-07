"""
tests/test_fyers_token_resilience.py
───────────────────────────────────
Deterministic unit tests for Fyers session boundary token expiration (06:30 AM IST),
self-healing auto-reauthentication upon auth rejection (-16 Token Invalid or Expired),
fail-closed profile and funds contracts, and WebSocket 403 Forbidden halt protection.
"""

from unittest.mock import MagicMock, patch
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest

from brokers.fyers import FyersAPI, _is_fyers_auth_error

IST = ZoneInfo("Asia/Kolkata")


def test_token_expired_on_earlier_calendar_day():
    """Verify tokens generated on a previous calendar day are marked expired."""
    api = FyersAPI(app_id="TEST-100", secret_key="secret")
    old_ts = time.time() - (2 * 86400)
    assert api._is_token_expired(old_ts) is True


def test_token_expired_across_0630_ist_boundary():
    """
    Token generated at 00:01:57 IST is expired after the documented 06:30 AM cutoff.
    """
    api = FyersAPI(app_id="TEST-100", secret_key="secret")

    token_dt = datetime(2026, 10, 27, 0, 1, 57, tzinfo=IST)
    now_dt = datetime(2026, 10, 27, 6, 32, 51, tzinfo=IST)

    with patch("brokers.fyers.time.time", return_value=now_dt.timestamp()):
        assert api._is_token_expired(token_dt.timestamp()) is True


def test_token_valid_before_0630_ist_boundary():
    """Verify midnight session token remains valid immediately before daily cutoff."""
    api = FyersAPI(app_id="TEST-100", secret_key="secret")

    token_dt = datetime(2026, 10, 27, 0, 1, 57, tzinfo=IST)
    now_dt = datetime(2026, 10, 27, 6, 29, 59, tzinfo=IST)

    with patch("brokers.fyers.time.time", return_value=now_dt.timestamp()):
        assert api._is_token_expired(token_dt.timestamp()) is False


def test_token_valid_same_day_after_0630_ist():
    """Verify token generated after 06:30 AM IST remains valid during the session."""
    api = FyersAPI(app_id="TEST-100", secret_key="secret")

    token_dt = datetime(2026, 10, 27, 8, 30, 0, tzinfo=IST)
    now_dt = datetime(2026, 10, 27, 11, 45, 0, tzinfo=IST)

    with patch("brokers.fyers.time.time", return_value=now_dt.timestamp()):
        assert api._is_token_expired(token_dt.timestamp()) is False


def test_token_expired_next_day_after_0630_ist():
    """Verify daytime token expires at the next 06:30 AM IST cutoff."""
    api = FyersAPI(app_id="TEST-100", secret_key="secret")

    token_dt = datetime(2026, 10, 27, 8, 30, 0, tzinfo=IST)
    now_dt = datetime(2026, 10, 28, 6, 35, 0, tzinfo=IST)

    with patch("brokers.fyers.time.time", return_value=now_dt.timestamp()):
        assert api._is_token_expired(token_dt.timestamp()) is True


def test_token_remains_valid_more_than_twelve_hours_before_daily_cutoff():
    """A valid same-day token must not be rejected by an obsolete 12-hour TTL."""
    api = FyersAPI(app_id="TEST-100", secret_key="secret")
    token_dt = datetime(2026, 10, 27, 8, 30, 0, tzinfo=IST)
    now_dt = datetime(2026, 10, 27, 22, 0, 0, tzinfo=IST)

    with patch("brokers.fyers.time.time", return_value=now_dt.timestamp()):
        assert api._is_token_expired(token_dt.timestamp()) is False


def test_is_fyers_auth_error_classifier():
    """Verify _is_fyers_auth_error correctly identifies all Fyers session error formats."""
    assert (
        _is_fyers_auth_error({"s": "error", "code": -16, "message": "Token is Invalid or Expired"})
        is True
    )
    assert (
        _is_fyers_auth_error(
            {"s": "error", "code": -15, "message": "Could not authenticate the user"}
        )
        is True
    )
    assert _is_fyers_auth_error({"s": "error", "code": -14, "message": "Token expired"}) is True
    assert _is_fyers_auth_error({"s": "error", "code": -17, "message": "Invalid token"}) is True
    assert (
        _is_fyers_auth_error({"s": "error", "code": -99, "message": "Authentication failed"})
        is True
    )
    assert _is_fyers_auth_error({"s": "error", "code": 401, "message": "Unauthorized"}) is True
    assert _is_fyers_auth_error({"s": "error", "code": 403, "message": "Forbidden"}) is True
    assert _is_fyers_auth_error({"s": "error", "code": -300, "message": "Invalid symbol"}) is False
    assert _is_fyers_auth_error({"s": "ok", "data": {}}) is False


def test_get_profile_raises_on_code_minus_16_without_totp(tmp_path, monkeypatch):
    """
    RCA Verification: get_profile must raise PermissionError on -16 and NEVER cache an empty UserProfile.
    Isolate TOKEN_FILE to tmp_path to prevent deleting real developer credentials on disk.
    """
    fake_token = tmp_path / "fyers.json"
    fake_token.write_text('{"access_token": "stale_token", "timestamp": 12345}')
    monkeypatch.setattr("brokers.fyers.TOKEN_FILE", fake_token)

    api = FyersAPI(app_id="TEST-100", secret_key="secret")
    api._access_token = "stale_token"
    api._token_ts = time.time()
    mock_sdk = MagicMock()
    mock_sdk.get_profile.return_value = {
        "s": "error",
        "code": -16,
        "message": "Token is Invalid or Expired",
    }
    api._fyers = mock_sdk

    with pytest.raises(PermissionError) as exc_info:
        api.get_profile()

    assert "rejected" in str(exc_info.value).lower() or "expired" in str(exc_info.value).lower()
    assert api._profile is None
    assert api._access_token == ""
    assert not fake_token.exists()


def test_get_profile_auto_reauths_with_totp():
    """Verify get_profile catches code -16 and retries after auto-reauthentication when credentials present."""
    api = FyersAPI(
        app_id="TEST-100",
        secret_key="secret",
        fy_id="FAK999",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        pin="1234",
    )
    api._access_token = "stale_token"
    api._token_ts = time.time()

    mock_sdk_1 = MagicMock()
    mock_sdk_1.get_profile.return_value = {
        "s": "error",
        "code": -16,
        "message": "Token is Invalid or Expired",
    }
    api._fyers = mock_sdk_1

    mock_sdk_2 = MagicMock()
    mock_sdk_2.get_profile.return_value = {
        "s": "ok",
        "data": {
            "fy_id": "FAK999",
            "name": "Arjun Quant",
            "email_id": "arjun@chanakya.in",
        },
    }

    with patch.object(api, "_handle_auth_failure") as mock_reauth:

        def fake_reauth(failed_ts=None):
            api._access_token = "fresh_token"
            api._token_ts = time.time()
            api._fyers = mock_sdk_2
            return True

        mock_reauth.side_effect = fake_reauth

        profile = api.get_profile()
        assert mock_reauth.called
        assert profile.user_id == "FAK999"
        assert profile.name == "Arjun Quant"
        assert profile.broker == "Fyers"


def test_handle_auth_failure_halts_sockets_and_cleans_token_file(tmp_path, monkeypatch):
    """Verify _handle_auth_failure halts all WebSockets and unlinks token file when re-auth not possible."""
    token_file = tmp_path / "fyers.json"
    token_file.write_text('{"access_token": "expired_xyz", "timestamp": 12345}')
    monkeypatch.setattr("brokers.fyers.TOKEN_FILE", token_file)

    api = FyersAPI(app_id="TEST-100", secret_key="secret")
    api._access_token = "expired_xyz"
    api._token_ts = 12345.0

    with (
        patch("market.fyers_order_stream.fyers_order_stream.stop") as mock_order_stop,
        patch("market.websocket.ws_manager.stop") as mock_ws_stop,
        patch("market.fyers_tbt_manager.fyers_tbt_manager.stop") as mock_tbt_stop,
        patch("web.api._invalidate_auth_cache") as mock_cache_inv,
    ):
        res = api._handle_auth_failure()
        assert res is False
        assert api._access_token == ""
        assert not token_file.exists()
        assert mock_order_stop.called
        assert mock_ws_stop.called
        assert mock_tbt_stop.called
        assert mock_cache_inv.called


def test_fyers_order_stream_403_halts_reconnect_loop():
    """Verify that receiving 403 Forbidden in _handle_error immediately halts the reconnect loop."""
    from market.fyers_order_stream import fyers_order_stream

    with (
        patch.object(fyers_order_stream, "stop") as mock_stop,
        patch("brokers.session.get_data_broker") as mock_get_broker,
    ):
        mock_broker = MagicMock()
        mock_get_broker.return_value = mock_broker

        fyers_order_stream._handle_error(
            "Handshake status 403 Forbidden -+-+- {'date': 'Tue, 27 Oct 2026'}"
        )

        assert mock_stop.called
        assert mock_broker._handle_auth_failure.called


def test_fyers_socket_patch_sets_restart_flag_false_on_403():
    """Verify that patched On_error sets restart_flag=False on 403 Forbidden handshake rejections."""
    pytest.importorskip("fyers_apiv3", reason="fyers_apiv3 is an optional broker SDK")
    from fyers_apiv3.FyersWebsocket import order_ws, data_ws

    dummy_order_sock = MagicMock()
    dummy_order_sock.restart_flag = True
    dummy_order_sock.onerror = MagicMock()
    dummy_order_sock.order_logger = MagicMock()

    order_ws.FyersOrderSocket.On_error(dummy_order_sock, "Handshake status 403 Forbidden")
    assert dummy_order_sock.restart_flag is False

    dummy_data_sock = MagicMock()
    dummy_data_sock.restart_flag = True
    dummy_data_sock.onerror = MagicMock()
    dummy_data_sock.data_logger = MagicMock()

    data_ws.FyersDataSocket.On_error(dummy_data_sock, "Handshake status 403 Forbidden")
    assert dummy_data_sock.restart_flag is False


def test_fyers_headless_auto_login_429_triggers_cooldown_and_suppresses_repeat_calls():
    """Verify that HTTP 429 during headless auto-login trips circuit breaker, sets cooldown, and blocks repeated attempts."""
    from brokers.fyers import _reset_auth_backoff, _get_auth_backoff_remaining
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker

    _reset_auth_backoff()
    api = FyersAPI(
        app_id="TEST-100",
        secret_key="secret",
        fy_id="FAK999",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        pin="1234",
    )
    api._access_token = ""
    api._token_ts = 0.0

    cb = get_fyers_circuit_breaker()
    cb.record_success()

    with (
        patch.object(api, "_load_token"),
        patch.object(api, "_auto_login_totp") as mock_totp,
    ):
        mock_totp.side_effect = RuntimeError(
            'Fyers auto-login step 1 failed (HTTP 429): {"s": "error", "code": 429, "message": "Too many requests. Please try again later."}'
        )

        assert api.is_authenticated() is False
        assert mock_totp.call_count == 1
        assert _get_auth_backoff_remaining() > 0

        # Subsequent 10 calls during cooldown window MUST NOT call _auto_login_totp
        for _ in range(10):
            assert api.is_authenticated() is False

        assert mock_totp.call_count == 1

    _reset_auth_backoff()


def test_fyers_headless_auto_login_success_clears_backoff():
    """Verify that successful headless login resets backoff and records auth success."""
    from brokers.fyers import _reset_auth_backoff, _get_auth_backoff_remaining

    _reset_auth_backoff()
    api = FyersAPI(
        app_id="TEST-100",
        secret_key="secret",
        fy_id="FAK999",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        pin="1234",
    )
    api._access_token = ""
    api._token_ts = 0.0

    mock_profile = MagicMock()
    mock_profile.user_id = "FAK999"

    with (
        patch.object(api, "_load_token"),
        patch.object(api, "_auto_login_totp", return_value="fresh_token_123"),
        patch.object(api, "_save_token"),
        patch.object(api, "get_profile", return_value=mock_profile),
        patch("web.api._invalidate_auth_cache") as mock_inv,
    ):
        res = api.complete_login()
        assert res.user_id == "FAK999"
        assert api._access_token == "fresh_token_123"
        assert _get_auth_backoff_remaining() == 0.0
        assert mock_inv.called

    _reset_auth_backoff()


def test_fyers_sdk_minus_99_bad_request_does_not_invalidate_token(tmp_path, monkeypatch):
    """Verify SDK catch-all -99 'Bad request' (DNS/ConnectionError) preserves token and records transport failure."""
    from brokers.fyers import _is_fyers_transport_error
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker

    assert _is_fyers_auth_error({"s": "error", "code": -99, "message": "Bad request"}) is False
    assert _is_fyers_transport_error({"s": "error", "code": -99, "message": "Bad request"}) is True
    assert (
        _is_fyers_transport_error({"s": "error", "code": -99, "message": "Token is expired"})
        is False
    )
    assert (
        _is_fyers_transport_error(
            {"s": "error", "code": -99, "message": "Please provide less than 5000 symbols"}
        )
        is False
    )

    fake_token = tmp_path / "fyers.json"
    fake_token.write_text('{"access_token": "valid_token_abc", "timestamp": 9999999999}')
    monkeypatch.setattr("brokers.fyers.TOKEN_FILE", fake_token)

    api = FyersAPI(app_id="TEST-100", secret_key="secret")
    api._access_token = "valid_token_abc"
    api._token_ts = time.time()

    mock_sdk = MagicMock()
    mock_sdk.get_profile.return_value = {"s": "error", "code": -99, "message": "Bad request"}
    api._fyers = mock_sdk

    cb = get_fyers_circuit_breaker()
    cb.record_success()

    with patch.object(api, "_handle_auth_failure") as mock_reauth:
        with pytest.raises(PermissionError, match="Bad request"):
            api.get_profile()
        mock_reauth.assert_not_called()

    assert api._access_token == "valid_token_abc"
    assert fake_token.exists()
    assert len(cb._failure_timestamps) == 1


def test_fyers_complete_login_profile_minus_360_triggers_backoff_and_preserves_trip(
    tmp_path, monkeypatch
):
    """Verify -360 rate limit on get_profile during complete_login enforces cooldown and suppresses repeat attempts."""
    from brokers.fyers import _get_auth_backoff_remaining, _reset_auth_backoff
    from market.fyers_circuit_breaker import CircuitState, get_fyers_circuit_breaker

    _reset_auth_backoff()
    fake_token = tmp_path / "fyers.json"
    monkeypatch.setattr("brokers.fyers.TOKEN_FILE", fake_token)

    api = FyersAPI(
        app_id="TEST-100",
        secret_key="secret",
        fy_id="FAK999",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        pin="1234",
    )
    api._access_token = ""
    api._token_ts = 0.0

    mock_sdk = MagicMock()
    mock_sdk.get_profile.return_value = {
        "s": "error",
        "code": -360,
        "message": "You've reached your API request limit. Please retry after the applicable rate-limit window resets.",
    }

    cb = get_fyers_circuit_breaker()
    cb.record_success()

    try:
        with (
            patch.object(api, "_auto_login_totp", return_value="fresh_token_456") as mock_totp,
            patch.object(api, "_get_fyers", return_value=mock_sdk),
        ):
            with pytest.raises(PermissionError, match="API request limit"):
                api.complete_login()

            assert mock_totp.call_count == 1
            assert cb.state == CircuitState.OPEN
            assert _get_auth_backoff_remaining() >= 59.0

            # Subsequent complete_login call MUST fail immediately on active backoff without hitting TOTP or get_profile again
            with pytest.raises(RuntimeError, match="cooldown"):
                api.complete_login()
            assert mock_totp.call_count == 1
            assert mock_sdk.get_profile.call_count == 1
    finally:
        cb.record_auth_success()
        _reset_auth_backoff()


def test_handle_auth_failure_deletes_rejected_token_before_reauth_and_prevents_recursion(
    tmp_path, monkeypatch
):
    """
    RCA Verification: _handle_auth_failure must purge the rejected on-disk TOKEN_FILE
    and skip stale-token reuse in complete_login(), calling _auto_login_totp() directly
    instead of reloading the dead token and recursing on get_profile().
    """
    from brokers.fyers import _reset_auth_backoff
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker

    _reset_auth_backoff()
    cb = get_fyers_circuit_breaker()
    cb.record_auth_success()

    now_ts = time.time()
    fake_token = tmp_path / "fyers.json"
    fake_token.write_text(f'{{"access_token": "revoked_same_day_tok", "timestamp": {now_ts}}}')
    monkeypatch.setattr("brokers.fyers.TOKEN_FILE", fake_token)

    api = FyersAPI(
        app_id="TEST-100",
        secret_key="secret",
        fy_id="FAK999",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        pin="1234",
    )
    api._access_token = "revoked_same_day_tok"
    api._token_ts = now_ts

    # 1. Recovery succeeds in one shot without reloading the revoked token from disk
    mock_sdk = MagicMock()
    mock_sdk.get_profile.side_effect = [
        {"s": "error", "code": -16, "message": "Token is Invalid or Expired"},
        {"s": "ok", "data": {"fy_id": "FAK999", "name": "Test User", "email_id": "t@x.in"}},
        {"s": "ok", "data": {"fy_id": "FAK999", "name": "Test User", "email_id": "t@x.in"}},
    ]

    try:
        with (
            patch.object(api, "_get_fyers", return_value=mock_sdk),
            patch.object(api, "_auto_login_totp", return_value="fresh_tok_999") as mock_totp,
            patch("market.fyers_order_stream.fyers_order_stream.update_token"),
            patch("market.websocket.ws_manager.update_token"),
            patch("market.fyers_tbt_manager.fyers_tbt_manager.update_token"),
            patch("web.api._invalidate_auth_cache"),
        ):
            profile = api.get_profile()
            assert profile.user_id == "FAK999"
            assert mock_totp.call_count == 1
            assert api._access_token == "fresh_tok_999"

        # 2. If the freshly minted token is also rejected, recovery must NOT recurse endlessly
        _reset_auth_backoff()
        cb.record_auth_success()
        api._profile = None
        api._access_token = "revoked_again"
        api._token_ts = time.time()
        fake_token.write_text(f'{{"access_token": "revoked_again", "timestamp": {api._token_ts}}}')

        mock_sdk_fail = MagicMock()
        mock_sdk_fail.get_profile.return_value = {
            "s": "error",
            "code": -16,
            "message": "Token is Invalid or Expired",
        }
        with (
            patch.object(api, "_get_fyers", return_value=mock_sdk_fail),
            patch.object(api, "_auto_login_totp", return_value="still_bad_tok") as mock_totp_2,
            patch("market.fyers_order_stream.fyers_order_stream.stop"),
            patch("market.websocket.ws_manager.stop"),
            patch("market.fyers_tbt_manager.fyers_tbt_manager.stop"),
            patch("market.fyers_order_stream.fyers_order_stream.update_token"),
            patch("market.websocket.ws_manager.update_token"),
            patch("market.fyers_tbt_manager.fyers_tbt_manager.update_token"),
            patch("web.api._invalidate_auth_cache"),
        ):
            recovered = api._handle_auth_failure(failed_ts=api._token_ts)
            assert recovered is False
            assert mock_totp_2.call_count == 1
            assert mock_sdk_fail.get_profile.call_count == 1
            assert not fake_token.exists()
    finally:
        cb.record_auth_success()
        _reset_auth_backoff()


def test_cloudflare_1015_rate_limit_classified_and_extracts_retry_after():
    """Cloudflare Error 1015 JSON (status=429, title/detail, retry_after) must never degrade to 'Unknown error'."""
    from brokers.fyers import (
        _extract_fyers_error_message,
        _extract_retry_after_seconds,
        _is_fyers_rate_limit_error,
    )
    from market.fyers_circuit_breaker import CircuitPlane, CircuitState, get_fyers_circuit_breaker

    cf_payload = {
        "title": "Error 1015: You are being rate limited",
        "status": 429,
        "detail": "You are being rate-limited by the website owner's configuration.",
        "error_code": 1015,
        "error_name": "rate_limited",
        "retry_after": 30,
    }
    assert _is_fyers_rate_limit_error(cf_payload) is True
    assert _extract_retry_after_seconds(cf_payload) == 30.0
    assert "Error 1015" in _extract_fyers_error_message(cf_payload)

    api = FyersAPI(app_id="TEST-100", secret_key="secret")
    api._access_token = "valid_tok"
    api._token_ts = time.time()
    mock_sdk = MagicMock()
    mock_sdk.get_profile.return_value = cf_payload
    api._fyers = mock_sdk

    cb = get_fyers_circuit_breaker()
    cb.record_auth_success()
    try:
        with pytest.raises(PermissionError, match="Error 1015"):
            api.get_profile()
        assert cb.is_tripped(CircuitPlane.EXECUTION) is True
        assert cb._planes[CircuitPlane.EXECUTION]["state"] == CircuitState.OPEN
    finally:
        cb.record_auth_success()
