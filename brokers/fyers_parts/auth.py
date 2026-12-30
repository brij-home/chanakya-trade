"""Fyers OAuth2, headless TOTP auto-login, and thread-safe token recovery mixin."""

from __future__ import annotations

import json
import logging
import time
from typing import Optional

from brokers.auth_backoff import compute_jittered_backoff, parse_retry_after_sec
from brokers.base import UserProfile
from brokers.fyers_parts import transport as _tr
from brokers.fyers_parts.session_client import _sdk, _token_file
from config.paths import app_data_path
from engine.file_lock import file_lock

logger = logging.getLogger("brokers.fyers")


class FyersAuthMixin:
    """Authentication, headless TOTP login, and self-healing token refresh."""

    def get_login_url(self, state: Optional[str] = None) -> str:
        """Returns the Fyers OAuth2 authorization URL using the official SDK."""
        fyersModel = _sdk()
        session = fyersModel.SessionModel(
            client_id=self._app_id,
            secret_key=self._secret_key,
            redirect_uri=self._redirect_uri,
            response_type="code",
            grant_type="authorization_code",
            state=state or "chanakya_trade",
        )
        return session.generate_authcode()

    def _auto_login_totp(self) -> str:
        """Headless Fyers login using TOTP + PIN via vagator v2 + API v3."""
        import hashlib
        from urllib import parse

        try:
            import pyotp
        except ImportError:
            raise RuntimeError("pyotp not installed. Run: pip install pyotp")
        try:
            import requests as _req
        except ImportError:
            raise RuntimeError("requests not installed. Run: pip install requests")

        bare_app_id = self._app_id.split("-")[0] if "-" in self._app_id else self._app_id
        app_type = self._app_id.split("-")[1] if "-" in self._app_id else "100"
        app_id_hash = hashlib.sha256(
            f"{bare_app_id}-{app_type}:{self._secret_key}".encode()
        ).hexdigest()

        BASE_VAGATOR = "https://api-t2.fyers.in/vagator/v2"
        BASE_API = "https://api-t1.fyers.in/api/v3"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        }

        MAX_ATTEMPTS = 2
        auth_timeout = (3.05, 10.0)
        self._last_auth_retry_after_sec: Optional[float] = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                r1 = _req.post(
                    f"{BASE_VAGATOR}/send_login_otp",
                    json={"fy_id": self._fy_id, "app_id": "2"},
                    headers=headers,
                    timeout=auth_timeout,
                )
                if r1.status_code != 200:
                    if r1.status_code == 429:
                        self._last_auth_retry_after_sec = parse_retry_after_sec(r1)
                    raise RuntimeError(
                        f"Fyers auto-login step 1 failed (HTTP {r1.status_code}): {r1.text}"
                    )
                data1 = r1.json()
                request_key = data1.get("request_key", "")
                if not request_key:
                    raise RuntimeError(
                        f"Fyers auto-login step 1: no request_key in response: {data1}"
                    )

                _totp_rem = 30 - (int(time.time()) % 30)
                if _totp_rem <= 3:
                    time.sleep(_totp_rem + 0.5)
                totp = pyotp.TOTP((self._totp_secret or "").strip().replace(" ", "")).now()
                r2 = _req.post(
                    f"{BASE_VAGATOR}/verify_otp",
                    json={"request_key": request_key, "otp": totp},
                    headers=headers,
                    timeout=auth_timeout,
                )
                if r2.status_code != 200:
                    if r2.status_code == 429:
                        self._last_auth_retry_after_sec = parse_retry_after_sec(r2)
                    raise RuntimeError(
                        f"Fyers auto-login step 2 (TOTP) failed (HTTP {r2.status_code}): {r2.text}"
                    )
                data2 = r2.json()
                request_key2 = data2.get("request_key", "")
                if not request_key2:
                    raise RuntimeError(
                        f"Fyers auto-login step 2: no request_key in response: {data2}"
                    )

                r3 = _req.post(
                    f"{BASE_VAGATOR}/verify_pin",
                    json={
                        "request_key": request_key2,
                        "identity_type": "pin",
                        "identifier": self._pin,
                    },
                    headers=headers,
                    timeout=auth_timeout,
                )
                if r3.status_code != 200:
                    if r3.status_code == 429:
                        self._last_auth_retry_after_sec = parse_retry_after_sec(r3)
                    raise RuntimeError(
                        f"Fyers auto-login step 3 (PIN) failed (HTTP {r3.status_code}): {r3.text}"
                    )
                data3 = r3.json()
                intermediate_token = data3.get("data", {}).get("access_token", "")
                if not intermediate_token:
                    raise RuntimeError(
                        f"Fyers auto-login step 3: no access_token in response: {data3}"
                    )

                r4 = _req.post(
                    f"{BASE_API}/token",
                    json={
                        "fyers_id": self._fy_id,
                        "app_id": bare_app_id,
                        "redirect_uri": self._redirect_uri,
                        "appType": app_type,
                        "code_challenge": "",
                        "state": "chanakya_trade",
                        "scope": "",
                        "nonce": "",
                        "response_type": "code",
                        "create_cookie": True,
                    },
                    headers={
                        "Authorization": f"Bearer {intermediate_token}",
                        "Content-Type": "application/json",
                    },
                    timeout=auth_timeout,
                )
                if r4.status_code not in (200, 308):
                    if r4.status_code == 429:
                        self._last_auth_retry_after_sec = parse_retry_after_sec(r4)
                    raise RuntimeError(
                        f"Fyers auto-login step 4 (token) failed (HTTP {r4.status_code}): {r4.text}"
                    )
                url = r4.json().get("Url", "")
                if not url:
                    raise RuntimeError(f"Fyers auto-login step 4: no Url in response: {r4.text}")

                parsed_query = parse.parse_qs(parse.urlparse(url).query)
                auth_code_list = parsed_query.get("auth_code")
                if not auth_code_list or not auth_code_list[0]:
                    raise RuntimeError(
                        f"Fyers auto-login step 4: auth_code not found in Url: {url}"
                    )
                auth_code = auth_code_list[0]

                time.sleep(0.2)

                r5 = _req.post(
                    f"{BASE_API}/validate-authcode",
                    json={
                        "grant_type": "authorization_code",
                        "appIdHash": app_id_hash,
                        "code": auth_code,
                    },
                    headers=headers,
                    timeout=auth_timeout,
                )
                if r5.status_code != 200:
                    err_text = r5.text
                    if r5.status_code == 429 or _tr._is_fyers_rate_limit_error(None, err_text):
                        self._last_auth_retry_after_sec = parse_retry_after_sec(r5)
                        raise RuntimeError(
                            f"Fyers auto-login step 5 rate limited (HTTP {r5.status_code}): {err_text}"
                        )
                    if attempt < MAX_ATTEMPTS:
                        logger.warning(
                            f"[FyersAPI] Headless auto-login Step 5 transient failure on attempt {attempt}/{MAX_ATTEMPTS} "
                            f"(HTTP {r5.status_code}): {err_text}. Retrying in 1.5s..."
                        )
                        time.sleep(1.5)
                        continue
                    raise RuntimeError(
                        f"Fyers auto-login step 5 (validate-authcode) failed (HTTP {r5.status_code}): {err_text}"
                    )
                data5 = r5.json()
                access_token = data5.get("access_token", "")
                if not access_token:
                    raise RuntimeError(
                        f"Fyers auto-login step 5: no access_token in response: {data5}"
                    )

                return access_token

            except Exception as e:
                err_low = str(e).lower()
                if _tr._is_fyers_rate_limit_error(None, err_low):
                    raise
                if attempt < MAX_ATTEMPTS and (
                    "step 5" in err_low or "invalid auth code" in err_low or "wrong totp" in err_low
                ):
                    if "wrong totp" in err_low:
                        _rem_win = 30 - (int(time.time()) % 30)
                        if _rem_win > 8:
                            logger.warning(
                                "[FyersAPI] Skipping immediate TOTP retry (same 30s window has %ds left) to prevent HTTP 429.",
                                _rem_win,
                            )
                            raise
                        wait_s = _rem_win + 0.5
                    else:
                        wait_s = 1.5
                    logger.warning(
                        f"[FyersAPI] Retrying headless auto-login flow (attempt {attempt}/{MAX_ATTEMPTS}) in {wait_s:.1f}s due to: {e}"
                    )
                    time.sleep(wait_s)
                    continue
                raise

    def complete_login(
        self, auth_code: str = "", *, force_refresh: bool = False, **kwargs
    ) -> UserProfile:
        """Exchange an OAuth auth code or perform headless TOTP+PIN login."""
        cb = _tr._facade_circuit_breaker()
        with _tr._GLOBAL_FYERS_AUTH_LOCK:
            if self._fy_id and self._totp_secret and self._pin and not auth_code:
                with file_lock(app_data_path("fyers_auth_login"), timeout_s=15.0):
                    backoff_rem = _tr._get_auth_backoff_remaining()
                    if backoff_rem > 0:
                        now = time.time()
                        if now - _tr._GLOBAL_AUTH_LAST_WARNING_TS >= 30.0:
                            _tr._GLOBAL_AUTH_LAST_WARNING_TS = now
                            logger.warning(
                                f"[FyersAPI] Headless auto-login suppressed by active backoff ({backoff_rem:.1f}s remaining). "
                                f"Last error: {_tr._GLOBAL_AUTH_LAST_ERROR or 'rate limit'}"
                            )
                        raise RuntimeError(
                            f"Fyers auto-login in cooldown ({backoff_rem:.1f}s remaining): {_tr._GLOBAL_AUTH_LAST_ERROR}"
                        )

                    skip_reuse = force_refresh or bool(
                        getattr(_tr._FYERS_AUTH_RECOVERY_TLS, "in_recovery", False)
                    )
                    if not skip_reuse:
                        if self._access_token and not self._is_token_expired(self._token_ts):
                            profile = self.get_profile()
                            _tr._reset_auth_backoff()
                            cb.record_auth_success()
                            return profile

                        self._load_token()
                        if self._access_token and not self._is_token_expired(self._token_ts):
                            profile = self.get_profile()
                            _tr._reset_auth_backoff()
                            cb.record_auth_success()
                            return profile
                    try:
                        _tr._GLOBAL_AUTH_LAST_ATTEMPT_TS = time.time()
                        _tr._FYERS_AUTH_BACKOFF.mark_attempt()
                        self._last_auth_retry_after_sec = None
                        token = self._auto_login_totp()
                        self._access_token = token
                        self._token_ts = time.time()
                        self._fyers = None
                        self._save_token(token)
                        try:
                            cb_tripped = cb.is_tripped(consume_probe=False)
                        except TypeError:
                            cb_tripped = cb.is_tripped()
                        if (
                            cb_tripped
                            and not cb._daily_quota_exhausted
                            and "token invalid or expired" in cb._trip_reason.lower()
                        ):
                            cb.record_auth_success()

                        profile = self.get_profile()
                        _tr._reset_auth_backoff()
                        try:
                            cb.record_auth_success()
                        except Exception as e_cb:
                            logger.debug(
                                f"[brokers.fyers] Error recording circuit breaker auth success: {e_cb}"
                            )
                        try:
                            from web.api import _invalidate_auth_cache

                            _invalidate_auth_cache("fyers")
                        except Exception as e_ac:
                            logger.debug(
                                f"[brokers.fyers] Error invalidating web auth cache: {e_ac}"
                            )
                        return profile
                    except Exception as e:
                        is_429 = _tr._is_fyers_rate_limit_error(None, str(e))
                        next_failures = _tr._GLOBAL_AUTH_FAILURE_COUNT + 1
                        hinted = getattr(self, "_last_auth_retry_after_sec", None)
                        if is_429:
                            exp_cd = compute_jittered_backoff(
                                300.0,
                                next_failures,
                                max_sec=1200.0,
                                max_exp=2,
                                jitter_frac=0.15,
                            )
                            backoff_duration = max(exp_cd, float(hinted)) if hinted else exp_cd
                            _tr._record_auth_failure(
                                str(e),
                                cooldown_sec=backoff_duration,
                                status_code=429 if "429" in str(e) else -360,
                            )
                            try:
                                cb.record_failure(
                                    status_code=429 if "429" in str(e) else -360,
                                    error_message=f"Fyers Headless Auth Throttled: {e}",
                                    is_429=True,
                                    retry_after_sec=backoff_duration,
                                    count_rate_gate_strike=False,
                                )
                            except Exception as e_cb:
                                logger.debug(
                                    f"[brokers.fyers] Error tripping circuit breaker: {e_cb}"
                                )
                        else:
                            backoff_duration = compute_jittered_backoff(
                                30.0,
                                next_failures,
                                max_sec=180.0,
                                max_exp=3,
                                jitter_frac=0.15,
                            )
                            _tr._record_auth_failure(str(e), cooldown_sec=backoff_duration)
                        raise

            fyersModel = _sdk()
            session = fyersModel.SessionModel(
                client_id=self._app_id,
                secret_key=self._secret_key,
                redirect_uri=self._redirect_uri,
                response_type="code",
                grant_type="authorization_code",
                state="chanakya_trade",
            )
            session.set_token(auth_code)
            response = session.generate_token()
            token = response.get("access_token", "")
            if not token:
                error_msg = response.get("message", "Unknown error")
                if "invalid app id" in error_msg.lower() or "app id hash" in error_msg.lower():
                    raise RuntimeError(
                        f"Fyers login failed: {error_msg}\n"
                        "Your App ID and Secret Key don't match. To fix:\n"
                        "  trade\n"
                        "  > credentials delete FYERS_APP_ID\n"
                        "  > credentials delete FYERS_SECRET_KEY\n"
                        "  > login\n"
                        "Then re-enter the correct values from myapi.fyers.in"
                    )
                raise RuntimeError(
                    f"Fyers login failed: {error_msg}\n"
                    "Possible causes: expired auth code, wrong redirect URL, or network issue.\n"
                    "Try logging in again. If it persists, verify your app config at myapi.fyers.in\n"
                    "and ensure Redirect URL is exactly: http://127.0.0.1:8765/fyers/callback"
                )

            self._access_token = token
            self._token_ts = time.time()
            self._fyers = None
            self._save_token(token)
            _tr._reset_auth_backoff()
            cb.record_auth_success()
            return self.get_profile()

    def _reload_headless_credentials_if_missing(self) -> None:
        if not (self._fy_id and self._totp_secret and self._pin):
            try:
                from config.credentials import get_credential

                self._fy_id = self._fy_id or get_credential(
                    "FYERS_FY_ID", secret=False, required=False
                )
                self._totp_secret = self._totp_secret or get_credential(
                    "FYERS_TOTP_SECRET", secret=True, required=False
                )
                self._pin = self._pin or get_credential("FYERS_PIN", secret=True, required=False)
                self._app_id = self._app_id or get_credential(
                    "FYERS_APP_ID", secret=False, required=False
                )
                self._secret_key = self._secret_key or get_credential(
                    "FYERS_SECRET_KEY", secret=True, required=False
                )
            except Exception as e_cred:
                logger.debug(f"[brokers.fyers] Credential lookup notice: {e_cred}")

    def _handle_auth_failure(self, failed_ts: float | None = None) -> bool:
        """Thread-safe self-healing recovery when Fyers API rejects the token."""
        if getattr(_tr._FYERS_AUTH_RECOVERY_TLS, "in_recovery", False):
            logger.warning("[FyersAPI] Re-entrant auth recovery suppressed to prevent recursion.")
            return False

        tok_file = _token_file()
        stop_streams_after_unlock = False
        with _tr._GLOBAL_FYERS_AUTH_LOCK:
            if failed_ts and self._token_ts > failed_ts and self._access_token:
                return True

            if failed_ts and tok_file.exists():
                try:
                    data = json.loads(tok_file.read_text())
                    disk_ts = data.get("timestamp", 0)
                    if disk_ts > failed_ts and not self._is_token_expired(disk_ts):
                        self._access_token = data.get("access_token", "")
                        self._token_ts = disk_ts
                        self._fyers = None
                        return True
                except Exception as e_suppressed:
                    logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")

            logger.warning(
                "[FyersAPI] Token rejected by Fyers. Invalidation & recovery pipeline triggered."
            )
            self._access_token = ""
            self._profile = None
            self._fyers = None

            try:
                tok_file.unlink(missing_ok=True)
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Error deleting invalid token file: {e_suppressed}")

            self._reload_headless_credentials_if_missing()

            if (
                self._fy_id
                and self._totp_secret
                and self._pin
                and self._app_id
                and self._secret_key
            ):
                _tr._FYERS_AUTH_RECOVERY_TLS.in_recovery = True
                try:
                    self.complete_login()
                    if self._access_token:
                        logger.info(
                            "[FyersAPI] Headless re-authentication succeeded. Fresh session active."
                        )
                        return True
                except Exception as exc:
                    logger.error(f"[FyersAPI] Headless re-authentication failed: {exc}")
                finally:
                    _tr._FYERS_AUTH_RECOVERY_TLS.in_recovery = False

            try:
                tok_file.unlink(missing_ok=True)
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Error deleting invalid token file: {e_suppressed}")
            stop_streams_after_unlock = True

        if stop_streams_after_unlock:
            for mod_name, attr_name in (
                ("market.fyers_order_stream", "fyers_order_stream"),
                ("market.websocket", "ws_manager"),
                ("market.fyers_tbt_manager", "fyers_tbt_manager"),
            ):
                try:
                    import importlib

                    mod = importlib.import_module(mod_name)
                    getattr(mod, attr_name).stop()
                except Exception as e_suppressed:
                    logger.debug(
                        f"[brokers.fyers] Error stopping {attr_name} on auth failure: {e_suppressed}"
                    )
            try:
                from web.api import _invalidate_auth_cache

                _invalidate_auth_cache("fyers")
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Error invalidating auth cache: {e_suppressed}")
            return False
        return False

    def is_authenticated(self, headless_retry: bool = True) -> bool:
        if not self._access_token:
            self._load_token()
        if self._access_token and not self._is_token_expired(self._token_ts):
            return True
        if not headless_retry:
            return False

        with _tr._GLOBAL_FYERS_AUTH_LOCK:
            if not self._access_token:
                self._load_token()
            if self._access_token and not self._is_token_expired(self._token_ts):
                return True
            if _tr._get_auth_backoff_remaining() > 0:
                return False

            self._reload_headless_credentials_if_missing()
            if (
                self._fy_id
                and self._totp_secret
                and self._pin
                and self._app_id
                and self._secret_key
            ):
                try:
                    logger.info(
                        "[FyersAPI] Auto-authenticating headlessly via TOTP + PIN credentials..."
                    )
                    self.complete_login()
                    return bool(self._access_token)
                except Exception as e:
                    logger.warning(f"[FyersAPI] Headless auto-login attempt failed: {e}")
                    return False

            self._access_token = ""
            self._profile = None
            self._fyers = None
            return False

    def logout(self) -> None:
        try:
            fyers = self._get_fyers()
            if fyers:
                fyers.logout()
        except Exception as e_suppressed:
            logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")
        self._access_token = ""
        self._profile = None
        self._fyers = None
        try:
            _token_file().unlink(missing_ok=True)
        except Exception as e_suppressed:
            logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")
