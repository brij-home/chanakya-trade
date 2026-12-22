"""
web/api.py
──────────
FastAPI web server — browser-based login for all supported brokers.

Run with:
    uvicorn web.api:app --host 127.0.0.1 --port 8765
    # or from the REPL:
    trade ❯ web

Security note: bind to 127.0.0.1 (default) for local-only access.
Only expose on 0.0.0.0 behind a reverse proxy with authentication.

Supported brokers:
    Zerodha   — Kite Connect OAuth redirect
    Groww     — OAuth2 redirect
    Angel One — TOTP auto-login (free, no redirect needed)
    Upstox    — OAuth2 redirect (API v3, free)
    Fyers     — OAuth2 redirect (API v3, free, great options data)
    Shoonya   — Finvasia/Noren TOTP auto-login (optional)

Endpoints:
    GET  /                       → Login page (all brokers)
    GET  /zerodha/login          → Redirect to Kite OAuth
    GET  /zerodha/callback       → Handle request_token, complete login
    GET  /groww/login            → Redirect to Groww OAuth
    GET  /groww/callback         → Handle auth_code, complete login
    GET  /angelone/login         → Auto-login via TOTP (no redirect)
    GET  /upstox/login           → Redirect to Upstox OAuth
    GET  /upstox/callback        → Handle auth_code, complete login
    GET  /fyers/login            → Redirect to Fyers auth URL
    GET  /fyers/callback         → Handle auth_code, complete login
    GET  /shoonya/login          → Auto-login via TOTP (no redirect)
    GET  /demo                   → Demo / mock mode
    GET  /status                 → HTML: which brokers are authenticated
    GET  /api/status             → JSON: broker auth status
    GET  /api/portfolio          → JSON: combined portfolio from all brokers

Register these redirect URIs in your broker developer consoles:
    Zerodha   → http://localhost:8765/zerodha/callback
    Groww     → http://localhost:8765/groww/callback
    Upstox    → http://localhost:8765/upstox/callback
    Fyers     → http://localhost:8765/fyers/callback
    Angel One → (no redirect needed — TOTP-based)
"""

from __future__ import annotations

from typing import Any
import logging
import os
import socket
import sys
import time
from pathlib import Path

try:
    import market.fyers_socket_patch  # noqa: F401 - ensure FyersDataSocket KeyError & pkg_resources patches load at boot
except Exception as e_sock_patch:
    logging.getLogger("web.api").debug(
        f"[web.api] fyers_socket_patch import skipped: {e_sock_patch}"
    )

# ── Force IPv4 — SEBI requires registered static IP for API calls ──
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if host in ("::1",):
        return _orig_getaddrinfo(host, port, family, type, proto, flags)
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)


socket.getaddrinfo = _ipv4_getaddrinfo

logger = logging.getLogger("chanakya.web.api")


class _BenignWebSocketCloseFilter(logging.Filter):
    """Prevent normal code-1000 WebSocket closes from emitting misleading ERROR telemetry."""

    def filter(self, record: logging.LogRecord) -> bool:
        if "Connection closed normally (code 1000)" in record.getMessage():
            return False
        return True


logging.getLogger("websocket").addFilter(_BenignWebSocketCloseFilter())

from config.encoding import fix_windows_console

fix_windows_console()

if os.environ.get("CHANAKYA_TESTING") != "1" and "PYTEST_CURRENT_TEST" not in os.environ:
    _root_logger = logging.getLogger()
    if not any(
        isinstance(h, logging.StreamHandler) and type(h).__name__ != "TelemetryLogHandler"
        for h in _root_logger.handlers
    ):
        _stream_handler = logging.StreamHandler(sys.stdout)
        _stream_handler.setLevel(logging.INFO)
        _stream_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
        _root_logger.addHandler(_stream_handler)
    if _root_logger.level == logging.NOTSET or _root_logger.level > logging.INFO:
        _root_logger.setLevel(logging.INFO)

if (
    sys.platform == "win32"
    and os.environ.get("CHANAKYA_TESTING") != "1"
    and "PYTEST_CURRENT_TEST" not in os.environ
    and os.environ.get("CHANAKYA_DISABLE_WINLOOP") != "1"
):
    try:
        import winloop

        winloop.install()
    except Exception as e_wl:
        logger.debug(f"[web.api] winloop install skipped: {e_wl}")


from fastapi import FastAPI, Request as _Request
from fastapi.responses import RedirectResponse, JSONResponse

from web.auth import auth_router, init_db as init_auth_db, get_session, user_count

# Load .env + keychain at server startup (skipped under test isolation)
from dotenv import load_dotenv
from config.credentials import load_all as _load_keychain
from config.paths import app_data_path

if os.environ.get("CHANAKYA_TESTING") != "1" and "PYTEST_CURRENT_TEST" not in os.environ:
    load_dotenv(Path(__file__).parent.parent / ".env")
    load_dotenv(app_data_path(".env"), override=False)
    _load_keychain()

import asyncio
from web.background_tasks import (
    _auto_restore_brokers as _auto_restore_brokers,
    _auto_restore_brokers_sync as _auto_restore_brokers_sync,
    _background_broker_health_sentinel as _background_broker_health_sentinel,
    _background_cache_warmer as _background_cache_warmer,
    _background_code_staleness_sentinel as _background_code_staleness_sentinel,
    _background_maintenance_scheduler as _background_maintenance_scheduler,
    _restore_flattrade_sync as _restore_flattrade_sync,
    _restore_primary_brokers_sync as _restore_primary_brokers_sync,
    lifespan as lifespan,
)

_deploy_mode = os.environ.get("DEPLOY_MODE", "")
_is_hosted = _deploy_mode not in ("", "desktop", "local", "test")
try:
    import orjson as _orjson_mod
    from starlette.responses import Response as _StarletteResponse

    class _FastJSONResponse(_StarletteResponse):
        """High-throughput ORJSON response without FastAPI's deprecated ORJSONResponse warning."""

        media_type = "application/json"

        def render(self, content: Any) -> bytes:
            return _orjson_mod.dumps(content, default=str)
except ImportError:
    _FastJSONResponse = JSONResponse  # type: ignore[misc,assignment]

app = FastAPI(
    title="ChanakyaTrade",
    docs_url=None if _is_hosted else "/docs",
    redoc_url=None if _is_hosted else "/redoc",
    openapi_url=None if _is_hosted else "/openapi.json",
    lifespan=lifespan,
    default_response_class=_FastJSONResponse,
)

# ── CORS ──────────────────────────────────────────────────────────────────
from fastapi.middleware.cors import CORSMiddleware


def _cors_origins() -> list[str]:
    """Return explicit browser origins; packaged Electron uses IPC, not CORS."""
    configured = os.environ.get("CORS_ALLOWED_ORIGINS", "")
    if configured:
        return [origin.strip() for origin in configured.split(",") if origin.strip()]
    if os.environ.get("DEPLOY_MODE", "") not in ("", "desktop", "local", "test"):
        return []
    return ["http://localhost:5173", "http://127.0.0.1:5173"]


# ── GZip compression (50-80% bandwidth reduction on JSON payloads) ────────────
from fastapi.middleware.gzip import GZipMiddleware
from web.response_contract import ApiContractHeadersMiddleware

app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(ApiContractHeadersMiddleware)

# ── Auth router ──────────────────────────────────────────────────
app.include_router(auth_router)


# ── CSRF Secret Resolution & Enforcement ─────────────────────────
def get_csrf_secret() -> str:
    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")
    secret = os.environ.get("CSRF_SECRET", "")
    insecure_defaults = {
        "chanakya-csrf-secret-change-in-production",
        "chanakya-local-csrf-dev-secret-key-64bytes-minimum-length-for-hmac",
        "secret",
        "change-me",
        "12345678901234567890123456789012",
    }
    if is_hosted:
        if not secret or len(secret) < 32 or secret in insecure_defaults:
            raise RuntimeError(
                f"DEPLOY_MODE={deploy_mode} requires a cryptographically strong CSRF_SECRET "
                "environment variable (minimum 32 characters, high entropy). Refusing to operate with missing or insecure secret."
            )
    return secret or "chanakya-local-csrf-dev-secret-key-64bytes-minimum-length-for-hmac"


# ── Global Exception Middleware (Captures unhandled errors with incident_id) ────
@app.middleware("http")
async def global_exception_middleware(request: _Request, call_next):
    try:
        return await call_next(request)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        err_msg = str(exc)
        # Starlette BaseHTTPMiddleware limitation: when a client disconnects, times out,
        # or cancels a request before a response starts sending, the underlying anyio stream
        # closes, causing BaseHTTPMiddleware to raise RuntimeError("No response returned.").
        # This is a normal transport disconnect / client cancellation, NOT an unhandled application failure.
        is_disconnect = isinstance(exc, RuntimeError) and "No response returned" in err_msg
        if is_disconnect:
            is_stream_req = (
                "stream" in request.url.path
                or "text/event-stream" in request.headers.get("accept", "").lower()
            )
            if is_stream_req:
                logger.debug(
                    f"[web.api] Stream client transport closed cleanly on {request.url.path}: {err_msg}"
                )
            else:
                logger.info(
                    f"[web.api] Client transport closed or cancelled on {request.method} {request.url.path}: {err_msg}"
                )
            from starlette.responses import Response

            return Response(status_code=204)

        try:
            import traceback
            from engine.telemetry import record_exception

            clean_headers = {
                k: v
                for k, v in request.headers.items()
                if k.lower() not in ("authorization", "cookie", "x-csrf-token")
            }
            context = {
                "method": request.method,
                "url": str(request.url),
                "path": request.url.path,
                "client": request.client.host if request.client else "unknown",
                "headers": clean_headers,
            }
            logger.error(
                f"[web.api] Unhandled exception on {request.method} {request.url.path}: {exc}\n"
                f"{traceback.format_exc()}"
            )
            incident = record_exception(
                component="web.api",
                error=exc,
                action_taken="Intercepted by global exception middleware",
                context=context,
                severity="ERROR",
            )
            incident_id = incident["incident_id"]
        except Exception:
            incident_id = "ERR-UNKNOWN"

        from datetime import datetime, timezone
        from starlette.responses import JSONResponse

        is_hosted = os.environ.get("DEPLOY_MODE", "") not in ("", "desktop", "local", "test")
        msg = "An internal server error occurred" if is_hosted else str(exc)
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal server error",
                "incident_id": incident_id,
                "message": msg,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )


MAX_REQUEST_BODY_SIZE = 2 * 1024 * 1024  # 2 MB


@app.middleware("http")
async def request_body_size_limit_middleware(request: _Request, call_next):
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_REQUEST_BODY_SIZE:
                from starlette.responses import JSONResponse

                return JSONResponse(
                    {
                        "detail": f"Payload too large. Maximum allowed size is {MAX_REQUEST_BODY_SIZE} bytes."
                    },
                    status_code=413,
                )
        except ValueError as e_len:
            logger.debug(f"[API] Invalid Content-Length header '{content_length}': {e_len}")
    return await call_next(request)


# ── Auth middleware for /api/*, /skills/*, /stream/*, and /ws/* ──
@app.middleware("http")
async def auth_middleware(request: _Request, call_next):
    path = request.url.path
    method = request.method.upper()

    # Public paths — no auth required (health, read-only mode, CSRF token, OAuth callbacks)
    deploy_mode_raw = os.environ.get("DEPLOY_MODE", "").strip().lower()
    is_local_mode = deploy_mode_raw in ("", "desktop", "local", "test")
    _OAUTH_CALLBACK_SUFFIXES = ("/callback", "/postback")
    _BROKER_PREFIXES = (
        "/fyers/",
        "/zerodha/",
        "/groww/",
        "/upstox/",
        "/angelone/",
        "/shoonya/",
        "/mstock/",
        "/flattrade/",
        "/kotak/",
        "/stoxkart/",
    )
    is_broker_callback = path.startswith(_BROKER_PREFIXES) and (
        is_local_mode or path.endswith(_OAUTH_CALLBACK_SUFFIXES)
    )
    is_public = (
        path.startswith("/auth/")
        or path in ("/health", "/health/live", "/health/ready")
        or (path == "/api/mode" and method == "GET")
        or (path == "/api/csrf-token" and method == "GET")
        or (path == "/api/onboarding/status" and method == "GET")
        or (path.startswith("/api/onboarding/") and is_local_mode)
        or path.startswith("/.well-known/")
        or is_broker_callback
        or (
            is_local_mode
            and not (
                path.startswith("/api/")
                or path.startswith("/skills/")
                or path.startswith("/stream/")
                or path.startswith("/ws/")
            )
        )
        or (not is_local_mode and path in ("/", "/favicon.ico", "/robots.txt"))
        or (not is_local_mode and path.startswith("/assets/"))
    )
    if is_public:
        return await call_next(request)

    # Hosted mode (any non-local deployment): authentication & CSRF enforcement
    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")

    if is_hosted:
        if user_count() == 0:
            return JSONResponse(
                {
                    "detail": "Initial account setup is required before protected endpoints can be used."
                },
                status_code=503,
            )

        session_id = request.cookies.get("__Host-session_id") or request.cookies.get("session_id")
        session = get_session(session_id) if session_id else None
        if not session:
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        request.state.user = session

        # CSRF protection for authenticated mutating methods
        if method in ("POST", "PUT", "DELETE", "PATCH"):
            csrf_token = request.headers.get("X-CSRF-Token", "")
            import hashlib
            import hmac

            _csrf_secret = get_csrf_secret()
            expected = hmac.new(
                _csrf_secret.encode(), session_id.encode(), hashlib.sha256
            ).hexdigest()
            if not csrf_token or not hmac.compare_digest(csrf_token, expected):
                return JSONResponse({"detail": "CSRF token invalid or missing"}, status_code=403)

        return await call_next(request)
    else:
        # Local desktop mode:
        # 1. Socket peer validation
        client_host = request.client.host if request.client else ""
        if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            return JSONResponse(
                {"detail": "Forbidden: Non-local access rejected in local mode"}, status_code=403
            )

        # 2. Host header validation (prevent DNS rebinding attacks)
        host_header = (request.headers.get("host") or "").split(":")[0].lower()
        if host_header and host_header not in (
            "127.0.0.1",
            "localhost",
            "testclient",
            "testserver",
            "test",
        ):
            return JSONResponse({"detail": "Forbidden: Invalid Host header"}, status_code=403)

        # 3. Origin check on mutating methods if Origin header is present
        if method in ("POST", "PUT", "DELETE", "PATCH"):
            origin = request.headers.get("origin")
            if origin:
                from urllib.parse import urlparse

                parsed_origin = urlparse(origin).hostname or ""
                if parsed_origin not in ("127.0.0.1", "localhost", "null"):
                    return JSONResponse({"detail": "Forbidden: Untrusted Origin"}, status_code=403)

        # 4. Sidecar token verification outside testing mode
        import secrets
        from web.auth import get_sidecar_token

        is_testing = os.environ.get("CHANAKYA_TESTING") == "1"
        sidecar_token = get_sidecar_token()
        if not is_testing and method in ("POST", "PUT", "DELETE", "PATCH") and sidecar_token:
            req_token = request.headers.get("X-Sidecar-Token", "")
            if not req_token or not secrets.compare_digest(req_token, sidecar_token):
                return JSONResponse(
                    {"detail": "Forbidden: Invalid or missing sidecar token"}, status_code=401
                )

        return await call_next(request)


# Register CORSMiddleware AFTER auth/body-limit/global-exception so LIFO order runs:
# CorrID -> CORS -> Auth -> BodyLimit -> GlobalException -> GZip -> Route.
# Ensures 401/403/413/500 responses always include proper CORS headers.
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=[
        "Content-Type",
        "X-CSRF-Token",
        "If-None-Match",
        "X-Sidecar-Token",
        "X-Correlation-ID",
    ],
    expose_headers=["ETag", "X-Correlation-ID"],
)


# ── OpenClaw Skills ───────────────────────────────────────────

from web.skills import router as _skills_router
from fastapi import Request
from fastapi.exceptions import HTTPException as _HTTPException


def _require_localhost(request: _Request) -> None:
    """Raise 403 if the request does not come from localhost."""
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise _HTTPException(
            status_code=403,
            detail="This endpoint is only accessible from localhost.",
        )


app.include_router(_skills_router)
from web.routers import (
    alerts_router,
    market_router,
    orders_router,
    crypto_router,
    onboarding_router,
)
from web.mcp import mcp_router
from web.routers.v1_analytics_router import (
    get_calibration_metrics as get_calibration_metrics,
    get_calibration_status as get_calibration_status,
    get_coiling_squeezes as get_coiling_squeezes,
    get_confluence_radar as get_confluence_radar,
    get_forensic_audit as get_forensic_audit,
    get_index_market_internals as get_index_market_internals,
    get_market_rrg as get_market_rrg,
    get_options_optimization as get_options_optimization,
    get_rs_rw_radar as get_rs_rw_radar,
    get_stock_profile as get_stock_profile,
    get_symbol_confluence as get_symbol_confluence,
    get_symbol_cvd as get_symbol_cvd,
    post_position_sizing as post_position_sizing,
    router as v1_analytics_router,
    trigger_calibration as trigger_calibration,
)
from web.routers.auth_oauth_router import (
    angelone_login as angelone_login,
    demo as demo,
    flattrade_login as flattrade_login,
    fyers_callback as fyers_callback,
    fyers_login as fyers_login,
    groww_callback as groww_callback,
    groww_login as groww_login,
    index as index,
    kotak_login as kotak_login,
    mstock_callback as mstock_callback,
    mstock_login as mstock_login,
    router as auth_oauth_router,
    shoonya_login as shoonya_login,
    stoxkart_login as stoxkart_login,
    upstox_callback as upstox_callback,
    upstox_login as upstox_login,
    zerodha_callback as zerodha_callback,
    zerodha_login as zerodha_login,
)
from web.services.auth_oauth_service import (
    _AUTH_CACHE_TTL as _AUTH_CACHE_TTL,
    _CSS as _CSS,
    _angelone_auth as _angelone_auth,
    _auth_cache as _auth_cache,
    _broker_btn as _broker_btn,
    _cached_auth as _cached_auth,
    _env as _env,
    _flattrade_auth as _flattrade_auth,
    _fyers_auth as _fyers_auth,
    _groww_auth as _groww_auth,
    _has_angelone as _has_angelone,
    _has_flattrade as _has_flattrade,
    _has_fyers as _has_fyers,
    _has_groww as _has_groww,
    _has_kotak as _has_kotak,
    _has_mstock as _has_mstock,
    _has_shoonya as _has_shoonya,
    _has_stoxkart as _has_stoxkart,
    _has_upstox as _has_upstox,
    _has_zerodha as _has_zerodha,
    _invalidate_auth_cache as _invalidate_auth_cache,
    _kotak_auth as _kotak_auth,
    _mstock_auth as _mstock_auth,
    _oauth_states as _oauth_states,
    _page as _page,
    _shoonya_auth as _shoonya_auth,
    _stoxkart_auth as _stoxkart_auth,
    _success_card as _success_card,
    _upstox_auth as _upstox_auth,
    _zerodha_auth as _zerodha_auth,
    generate_oauth_state as generate_oauth_state,
    validate_callback_state as validate_callback_state,
    validate_oauth_state as validate_oauth_state,
)
from web.routers.system_health_router import (
    api_mode as api_mode,
    get_system_graduation_scorecard as get_system_graduation_scorecard,
    get_system_health_hub as get_system_health_hub,
    get_system_telemetry_red as get_system_telemetry_red,
    router as system_health_router,
)
from web.routers.maintenance_sync_router import (
    CalculateChargesRequest as CalculateChargesRequest,
    router as maintenance_sync_router,
)
from web.routers.portfolio_router import (
    BrokerRoleRequest as BrokerRoleRequest,
    PaperSquareOffRequest as PaperSquareOffRequest,
    router as portfolio_router,
)
from web.routers.stream_router import (
    router as stream_router,
    stream_ticker as stream_ticker,
)
from web.services.health_hub_service import (
    _DIAG_CACHE_LOCK as _DIAG_CACHE_LOCK,
    _GRADUATION_CACHE as _GRADUATION_CACHE,
    _GRADUATION_TTL_CACHE as _GRADUATION_TTL_CACHE,
    _HEALTH_HUB_CACHE as _HEALTH_HUB_CACHE,
    _HEALTH_HUB_TTL_CACHE as _HEALTH_HUB_TTL_CACHE,
    _TELEMETRY_RED_CACHE as _TELEMETRY_RED_CACHE,
    _TELEMETRY_RED_TTL_CACHE as _TELEMETRY_RED_TTL_CACHE,
)
from web.services.portfolio_service import (
    _BROKER_SESSION_FILES as _BROKER_SESSION_FILES,
)

from web.routers.orders_ledger_router import router as orders_ledger_router

app.include_router(alerts_router)
app.include_router(market_router)
app.include_router(orders_ledger_router)
app.include_router(orders_router)
app.include_router(crypto_router)
app.include_router(onboarding_router)
app.include_router(v1_analytics_router)
app.include_router(auth_oauth_router)
app.include_router(system_health_router)
app.include_router(maintenance_sync_router)
app.include_router(portfolio_router)
app.include_router(stream_router)
app.include_router(mcp_router)


@app.get("/api/analytics/expectancy")
async def api_signal_expectancy(include_test: bool = False):
    """Read-only post-cost walk-forward signal expectancy report by detector/session/RVOL."""
    from engine.signal_expectancy import compute_signal_expectancy_report

    report = await asyncio.to_thread(
        compute_signal_expectancy_report,
        include_test=include_test,
    )
    return {"status": "ok", "data": report}


# Re-exports for backward compatibility
from web.routers.orders_api import (
    OrderPreviewRequest as OrderPreviewRequest,
    OrderExecuteRequest as OrderExecuteRequest,
    OrderConfirmRequest as OrderConfirmRequest,
    OrderBatchExecuteRequest as OrderBatchExecuteRequest,
    RiskPreflightRequest as RiskPreflightRequest,
    ReconciliationBaselineRequest as ReconciliationBaselineRequest,
    api_order_preview as api_order_preview,
    api_order_confirm as api_order_confirm,
    api_order_execute as api_order_execute,
    api_order_batch_execute as api_order_batch_execute,
    api_risk_preflight as api_risk_preflight,
    api_reconciliation as api_reconciliation,
    api_reconciliation_baseline as api_reconciliation_baseline,
)

# Re-exports for backward compatibility
from web.routers.alerts_api import (
    send_alert_to_telegram as send_alert_to_telegram,
    get_auto_alerts as get_auto_alerts,
    get_telegram_destinations_api as get_telegram_destinations_api,
    get_alert_preferences_api as get_alert_preferences_api,
    update_alert_preferences_api as update_alert_preferences_api,
    archive_auto_alert as archive_auto_alert,
    cleanup_auto_alerts as cleanup_auto_alerts,
    invalidate_auto_alert_endpoint as invalidate_auto_alert_endpoint,
    invalidate_manual_alert_endpoint as invalidate_manual_alert_endpoint,
    rescrutinize_auto_alert as rescrutinize_auto_alert,
    trigger_multibagger_scan_api as trigger_multibagger_scan_api,
    get_alerts_audit_trail_api as get_alerts_audit_trail_api,
    get_alert_audit_detail_api as get_alert_audit_detail_api,
    scan_swing_trades as scan_swing_trades,
    trigger_eod_session_review as trigger_eod_session_review,
    get_eod_session_scorecard as get_eod_session_scorecard,
)


# ── Startup: auto-restore broker sessions from disk ───────────


async def _init_auth() -> None:
    """Initialize the auth database on startup."""
    init_auth_db()


# ── P3-A: Correlation ID Middleware ─────────────────────────────────────────


@app.middleware("http")
async def correlation_id_middleware(request: _Request, call_next):
    """
    P3-A: Inject X-Correlation-ID header for every request.

    - Accepts client-supplied X-Correlation-ID (trusted for internal callers).
    - Falls back to a new server-generated ID.
    - Reflects ID in response header for client-side tracing.
    """
    from engine.observability import (
        new_correlation_id,
        get_registry,
        set_correlation_context,
        clear_correlation_context,
    )

    import re as _re_cid

    raw_cid = (request.headers.get("X-Correlation-ID") or "").strip()
    cid = (
        raw_cid
        if _re_cid.fullmatch(r"[A-Za-z0-9_.-]{1,64}", raw_cid)
        else new_correlation_id("req")
    )
    request.state.correlation_id = cid
    get_registry().register_correlation_id(cid)
    set_correlation_context(correlation_id=cid)

    try:
        response = await call_next(request)
        response.headers["X-Correlation-ID"] = cid
        return response
    finally:
        clear_correlation_context()


# ── Static file serving (web mode) ──────────────────────────────

_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import FileResponse, RedirectResponse
    from fastapi import Request

    _NO_CACHE_HEADERS = {
        "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    }

    _vite_probe_at = 0.0
    _vite_probe_up = False
    _VITE_PROBE_TTL = 2.0

    async def _check_vite_running() -> bool:
        """Probe whether Vite is running on 5173, IPv4-first, cached and bounded.

        Vite binds IPv4 only in this project. Probing localhost first can stall on
        ::1 before falling back, and a per-request probe adds that latency to every
        request. Cache the answer briefly and bound the whole probe so it can never
        hang a request.
        """
        global _vite_probe_at, _vite_probe_up
        now = time.monotonic()
        if now - _vite_probe_at < _VITE_PROBE_TTL:
            return _vite_probe_up
        up = False
        try:
            from market.http_pool import get_async_client

            async def _probe() -> bool:
                client = get_async_client()
                for target in ("http://127.0.0.1:5173/", "http://localhost:5173/"):
                    try:
                        res = await client.get(target, timeout=0.35)
                        if res.status_code == 200:
                            return True
                    except Exception:
                        continue
                return False

            up = await asyncio.wait_for(_probe(), timeout=0.8)
        except Exception:
            up = False
        _vite_probe_at = now
        _vite_probe_up = up
        return up

    @app.get("/app")
    @app.get("/app/{rest_of_path:path}")
    async def serve_spa(request: Request, rest_of_path: str = ""):
        """Serve React SPA for all /app/* routes. In dev mode with Vite active, routes to 5173 for live HMR."""
        if request.query_params.get("static") != "true" and await _check_vite_running():
            return RedirectResponse("http://127.0.0.1:5173/")
        index = os.path.join(_static_dir, "index.html")
        if os.path.exists(index):
            return FileResponse(index, headers=_NO_CACHE_HEADERS)
        raise _HTTPException(404, "Web UI not built")

    @app.get("/")
    async def root(request: Request):
        """Serve React SPA terminal at root URL /.
        If Vite dev server is active on 5173, seamlessly redirects there for instant Hot Module Replacement."""
        if request.query_params.get("static") != "true" and await _check_vite_running():
            return RedirectResponse("http://127.0.0.1:5173/")
        index = os.path.join(_static_dir, "index.html")
        if os.path.exists(index):
            return FileResponse(index, headers=_NO_CACHE_HEADERS)
        return FileResponse(os.path.join(_static_dir, "auth.html"), headers=_NO_CACHE_HEADERS)

    app.mount("/static", StaticFiles(directory=_static_dir), name="static")
