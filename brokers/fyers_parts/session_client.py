"""FyersAPI initialization, SDK client management, token persistence, and socket propagation."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import logging
import os
import threading
import time
from typing import Any, Optional

from brokers.base import Funds, Holding, Position, UserProfile
from brokers.fyers_parts._facade import get_fyers_facade
from brokers.fyers_parts.transport import (
    _GLOBAL_FYERS_AUTH_LOCK,
    _extract_fy_id_from_token,
    _facade_circuit_breaker,
    _get_sdk as _default_get_sdk,
    _patch_fyers_rest_service,
    _resolve_order_proxy_url,
)
from config.paths import app_data_path

logger = logging.getLogger("brokers.fyers")
TOKEN_FILE = app_data_path("fyers.json")
TOKEN_EXPIRY = 24 * 3600


def _token_file():
    facade = get_fyers_facade()
    return getattr(facade, "TOKEN_FILE", TOKEN_FILE) if facade is not None else TOKEN_FILE


def _sdk():
    facade = get_fyers_facade()
    fn = getattr(facade, "_get_sdk", None) if facade is not None else None
    return fn() if callable(fn) else _default_get_sdk()


class FyersSessionClientMixin:
    """Initialization, SDK handles, and session token persistence for FyersAPI."""

    def __init__(
        self,
        app_id: str = "",
        secret_key: str = "",
        redirect_uri: str = "http://127.0.0.1:8765/fyers/callback",
        fy_id: str = "",
        totp_secret: str = "",
        pin: str = "",
    ) -> None:
        from config.credentials import get_credential

        if not app_id:
            try:
                from config.credentials import load_all

                load_all()
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Credential load notice: {e_suppressed}")

        app_id = (
            app_id
            or get_credential("FYERS_APP_ID", secret=False, required=False)
            or os.environ.get("FYERS_APP_ID", "")
        ).strip()
        secret_key = (
            secret_key
            or get_credential("FYERS_SECRET_KEY", secret=True, required=False)
            or os.environ.get("FYERS_SECRET_KEY", "")
        ).strip()
        fy_id = (
            fy_id
            or get_credential("FYERS_FY_ID", secret=False, required=False)
            or os.environ.get("FYERS_FY_ID", "")
        ).strip()
        totp_secret = (
            totp_secret
            or get_credential("FYERS_TOTP_SECRET", secret=True, required=False)
            or os.environ.get("FYERS_TOTP_SECRET", "")
        ).strip()
        pin = (
            pin
            or get_credential("FYERS_PIN", secret=True, required=False)
            or os.environ.get("FYERS_PIN", "")
        ).strip()

        eff_mode = os.environ.get("TRADING_MODE", "PAPER").strip().upper()
        if app_id and "-" not in app_id:
            if eff_mode in ("EXECUTE", "LIVE"):
                logger.error(
                    "[FyersAPI] FYERS_APP_ID '%s' lacks SEBI '-200' retail algo suffix for LIVE execution.",
                    app_id,
                )
            else:
                app_id = f"{app_id}-100"
        self._app_id = app_id
        self.is_registered_algo_app = bool(app_id and app_id.endswith("-200"))
        self._secret_key = secret_key
        redirect_uri = (
            redirect_uri
            or get_credential("FYERS_REDIRECT_URL", secret=False, required=False)
            or get_credential("FYERS_REDIRECT_URI", secret=False, required=False)
            or os.environ.get("FYERS_REDIRECT_URL", "")
            or os.environ.get("FYERS_REDIRECT_URI", "")
        ).strip()
        if (
            fy_id
            and totp_secret
            and pin
            and (
                not redirect_uri
                or redirect_uri
                in ("http://127.0.0.1:8765/fyers/callback", "http://localhost:8765/fyers/callback")
                or redirect_uri.endswith("/fyers/callback")
            )
        ):
            redirect_uri = "https://trade.fyers.in/api-login/redirect-uri/index.html"
        self._redirect_uri = (
            redirect_uri or "https://trade.fyers.in/api-login/redirect-uri/index.html"
        ).strip()
        self._fy_id = fy_id
        self._totp_secret = totp_secret
        self._pin = pin
        self._access_token = ""
        self._profile: Optional[UserProfile] = None
        self._token_ts: float = 0.0
        self._reauth_lock = _GLOBAL_FYERS_AUTH_LOCK
        self._fyers = None
        self._order_fyers = None
        self._order_fyers_token = ""
        self._order_fyers_proxy = ""
        self._last_oc_metadata: dict[str, Any] = {}
        self._oc_meta_by_sym: dict[str, dict[str, Any]] = {}
        self._oc_meta_lock = threading.Lock()
        self._history_partial_tls = threading.local()
        self._last_history_partial: bool = False
        self._expiries_dates_cache: dict[str, tuple[float, list[str]]] = {}
        self._expiry_ts_cache: dict[str, tuple[float, str]] = {}
        self._screener_cache: dict[str, tuple[float, Any]] = {}
        self._screener_cache_lock = threading.Lock()
        self._depth_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._depth_cache_lock = threading.Lock()
        self._depth_cache_ttl: float = 25.0
        self._market_status_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._funds_cache: Optional[tuple[float, Funds]] = None
        self._holdings_cache: Optional[tuple[float, list[Holding]]] = None
        self._positions_cache: Optional[tuple[float, list[Position]]] = None
        self._portfolio_cache_lock = threading.Lock()
        self._quotes_v2_lock = threading.Lock()
        self._quotes_v2_blocked_until: float = 0.0
        self._quotes_v2_blocked: bool = False
        self.name: str = "fyers"
        self._load_token()
        if not self._fy_id and self._access_token:
            self._fy_id = _extract_fy_id_from_token(self._access_token)

    def get_last_history_partial(self) -> bool:
        """Thread-safe lookup for whether the current thread's last history fetch was partial."""
        tls = getattr(self, "_history_partial_tls", None)
        if tls is not None and hasattr(tls, "value"):
            return bool(tls.value)
        return bool(getattr(self, "_last_history_partial", False))

    @property
    def account_id(self) -> Optional[str]:
        """Authoritative broker client identifier (profile user_id, configured fy_id, or JWT claim)."""
        if self._profile and getattr(self._profile, "user_id", None):
            return str(self._profile.user_id).strip()
        if self._fy_id and str(self._fy_id).strip():
            return str(self._fy_id).strip()
        if self._access_token:
            return _extract_fy_id_from_token(self._access_token)
        return None

    @property
    def client_id(self) -> Optional[str]:
        """Alias for account_id required by OMS/reconciliation contracts."""
        return self.account_id

    def _get_fyers(self):
        """Get or create the FyersModel SDK instance."""
        if self._fyers is None and self._access_token:
            fyersModel = _sdk()
            from config.log_hygiene import sdk_log_dir as _sdk_log_dir

            self._fyers = fyersModel.FyersModel(
                token=self._access_token,
                client_id=self._app_id,
                log_path=_sdk_log_dir(),
            )
            _patch_fyers_rest_service(self._fyers)
            try:
                from config.log_hygiene import install as _install_bounded_sdk_logs

                _install_bounded_sdk_logs()
            except Exception as exc:
                logger.warning(f"[FyersAPI] SDK log rotation unavailable: {exc}")
        return self._fyers

    def _get_order_fyers(self):
        """Get dedicated synchronous TX FyersModel routed through FYERS_ORDER_PROXY_URL when set."""
        proxy_url = _resolve_order_proxy_url()
        if not proxy_url:
            return self._get_fyers()
        if not self._access_token:
            return None
        if (
            self._order_fyers is None
            or self._order_fyers_token != self._access_token
            or self._order_fyers_proxy != proxy_url
        ):
            fyersModel = _sdk()
            from config.log_hygiene import sdk_log_dir as _sdk_log_dir

            self._order_fyers = fyersModel.FyersModel(
                is_async=False,
                token=self._access_token,
                client_id=self._app_id,
                log_path=_sdk_log_dir(),
            )
            _patch_fyers_rest_service(self._order_fyers, proxy_url=proxy_url)
            self._order_fyers_token = self._access_token
            self._order_fyers_proxy = proxy_url
            try:
                from config.log_hygiene import install as _install_bounded_sdk_logs

                _install_bounded_sdk_logs()
            except Exception as exc:
                logger.warning(f"[FyersAPI] TX SDK log rotation unavailable: {exc}")
        return self._order_fyers

    def _is_token_expired(self, ts: float) -> bool:
        """Validate token freshness against 24h ceiling and documented daily 06:30 IST cutoff."""
        if not ts or ts <= 0:
            return True
        now = time.time()
        facade = get_fyers_facade()
        tok_exp = (
            getattr(facade, "TOKEN_EXPIRY", TOKEN_EXPIRY) if facade is not None else TOKEN_EXPIRY
        )
        if now - ts >= tok_exp:
            return True
        try:
            from config.constants import IST

            dt_token = datetime.fromtimestamp(ts, tz=IST)
            dt_now = datetime.fromtimestamp(now, tz=IST)
            today_reset = dt_now.replace(hour=6, minute=30, second=0, microsecond=0)
            latest_reset = today_reset if dt_now >= today_reset else today_reset - timedelta(days=1)
            if dt_token < latest_reset:
                return True
        except Exception as e_tok:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "brokers.fyers",
                e_tok,
                action_taken="Token expiry boundary check fallback",
                reason_prefix="is_token_expired",
            )
        return False

    def _notify_sockets_token_updated(self, token: str) -> None:
        """Instantly propagate renewed token to background streaming sockets."""
        if not token or not self._app_id:
            return
        from engine.telemetry import record_throttled_incident

        try:
            from market.fyers_sdk_hardening import (
                install_fyers_sdk_hardening,
                invalidate_tbt_url_cache,
            )

            install_fyers_sdk_hardening()
            invalidate_tbt_url_cache()
        except Exception as exc:
            record_throttled_incident(
                "brokers.fyers",
                exc,
                action_taken="TBT URL cache invalidation skipped on token refresh",
                reason_prefix="notify_tbt_cache",
            )
        try:
            _facade_circuit_breaker().record_auth_success()
        except Exception as exc:
            logger.debug(f"[brokers.fyers] Error recording auth success: {exc}")

        try:
            from config.runtime_profile import is_broker_ws_delegated_to_compute

            if is_broker_ws_delegated_to_compute():
                logger.debug(
                    "[brokers.fyers] Control-plane role active; delegating socket token propagation to compute worker."
                )
                return
        except Exception as exc_role:
            logger.debug(f"[brokers.fyers] Process role check note: {exc_role}")

        try:
            from market.fyers_tbt_manager import fyers_tbt_manager

            fyers_tbt_manager.update_token(access_token=token, app_id=self._app_id)
        except Exception as exc:
            record_throttled_incident(
                "brokers.fyers",
                exc,
                action_taken="TBT socket token refresh failed",
                reason_prefix="notify_tbt_manager",
            )

        try:
            from market.websocket import ws_manager

            ws_manager.update_token(access_token=token, app_id=self._app_id)
        except Exception as exc:
            record_throttled_incident(
                "brokers.fyers",
                exc,
                action_taken="Data WS token refresh failed",
                reason_prefix="notify_ws_manager",
            )

        try:
            from market.fyers_order_stream import fyers_order_stream
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter, should_run_fyers_order_socket

            if should_run_fyers_order_socket():
                fyers_order_stream.update_token(access_token=token, app_id=self._app_id)
            else:
                if getattr(fyers_order_stream, "is_connected", False) or getattr(
                    fyers_order_stream, "_running", False
                ):
                    fyers_order_stream.stop()
                get_fyers_ws_arbiter().release_slot("ORDER")
        except Exception as exc:
            record_throttled_incident(
                "brokers.fyers",
                exc,
                action_taken="OrderSocket token sync failed",
                reason_prefix="notify_order_stream",
            )

    def _load_token(self) -> None:
        tok_path = _token_file()
        try:
            if tok_path.exists():
                data = json.loads(tok_path.read_text())
                ts = data.get("timestamp", 0)
                if not self._is_token_expired(ts):
                    prev_tok = self._access_token
                    self._access_token = data.get("access_token", "")
                    self._token_ts = ts
                    if not self._fy_id and self._access_token:
                        self._fy_id = _extract_fy_id_from_token(self._access_token)
                    if not self._app_id and data.get("app_id"):
                        self._app_id = data.get("app_id")
                    if self._access_token and prev_tok and self._access_token != prev_tok:
                        self._notify_sockets_token_updated(self._access_token)
                else:
                    self._access_token = ""
                    self._token_ts = 0.0
                    self._profile = None
                    self._fyers = None
        except Exception as e_load:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "brokers.fyers",
                e_load,
                action_taken="Fyers saved token load failed",
                reason_prefix="load_token",
            )

    def _save_token(self, token: str) -> None:
        from brokers.base import save_secure_token

        save_secure_token(
            _token_file(),
            json.dumps(
                {
                    "access_token": token,
                    "app_id": self._app_id,
                    "timestamp": time.time(),
                }
            ),
        )
        self._notify_sockets_token_updated(token)
