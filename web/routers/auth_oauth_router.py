"""
web/routers/auth_oauth_router.py
────────────────────────────────
Broker HTML Login Portal, OAuth2 Redirect/Callback Handlers, and Demo Endpoint.
All blocking broker token exchanges, profile/funds calls, and WS startups run inside
asyncio.to_thread() so the FastAPI event loop never stalls during authentication.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from web.services.auth_oauth_service import (
    _build_login_portal_sync,
    _env,
    _has_angelone,
    _has_flattrade,
    _has_fyers,
    _has_groww,
    _has_kotak,
    _has_mstock,
    _has_shoonya,
    _has_stoxkart,
    _has_upstox,
    _has_zerodha,
    _invalidate_auth_cache,
    _page,
    _resolve_api,
    _success_card,
    generate_oauth_state,
    validate_callback_state,
)

logger = logging.getLogger("web.auth_oauth_router")

_web_static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
_web_mode = os.path.isdir(_web_static_dir) and os.path.exists(
    os.path.join(_web_static_dir, "auth.html")
)
_broker_login_path = "/broker-login" if _web_mode else "/"

router = APIRouter()


@router.get(_broker_login_path, response_class=HTMLResponse)
async def index():
    body = await asyncio.to_thread(_build_login_portal_sync)
    return HTMLResponse(_page("Login", body))


if not _web_mode:

    @router.get("/broker-login", response_class=HTMLResponse)
    async def broker_login_alias():
        return await index()


@router.get("/zerodha/login")
async def zerodha_login():
    if not _has_zerodha():
        body = """<div class="card"><div class="err-box">
          ❌ KITE_API_KEY / KITE_API_SECRET not set.<br>
          Get a free developer app at <a href="https://developers.kite.trade"
          style="color:#58a6ff" target="_blank">developers.kite.trade</a>
          then run <code>credentials setup</code>.
        </div><a href="/" class="btn btn-back">← Back</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=400)
    state = generate_oauth_state("zerodha")
    url = f"https://kite.trade/connect/login?api_key={_env('KITE_API_KEY')}&v=3&state={state}"
    return RedirectResponse(url)


@router.get("/zerodha/callback", response_class=HTMLResponse)
async def zerodha_callback(request: Request, request_token: str = "", status: str = ""):
    if not validate_callback_state("zerodha", request):
        body = """<div class="card"><div class="err-box">❌ Zerodha login failed: Invalid or expired OAuth state parameter.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    if status != "success" or not request_token:
        body = """<div class="card"><div class="err-box">❌ Zerodha login cancelled.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    try:
        from brokers.session import register_broker
        from brokers.zerodha import ZerodhaAPI

        def _complete():
            b = ZerodhaAPI(api_key=_env("KITE_API_KEY"), api_secret=_env("KITE_API_SECRET"))
            prof = b.complete_login(request_token=request_token)
            fnd = b.get_funds()
            register_broker("zerodha", b)
            _invalidate_auth_cache("zerodha")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_complete)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {html.escape(str(e), quote=True)}</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "Zerodha",
                "btn-zerodha",
                profile,
                funds,
                "Redirect URL: http://localhost:8765/zerodha/callback",
            ),
        )
    )


@router.get("/groww/login")
async def groww_login():
    if not _has_groww():
        body = """<div class="card"><div class="err-box">
          ❌ GROWW_CLIENT_ID / GROWW_CLIENT_SECRET not set.<br>
          Get credentials at <a href="https://developer.groww.in" style="color:#00c48c"
          target="_blank">developer.groww.in</a> then run <code>credentials setup</code>.
        </div><a href="/" class="btn btn-back">← Back</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=400)
    from config.constants import get_broker_callback_url

    redirect = get_broker_callback_url("groww")
    state = generate_oauth_state("groww")
    url = (
        "https://groww.in/v1/api/login/oauth/authorize"
        f"?client_id={_env('GROWW_CLIENT_ID')}"
        f"&redirect_uri={redirect}&response_type=code"
        "&scope=holdings+positions+orders+funds"
        f"&state={state}"
    )
    return RedirectResponse(url)


@router.get("/groww/callback", response_class=HTMLResponse)
async def groww_callback(request: Request, code: str = "", error: str = ""):
    if not validate_callback_state("groww", request):
        body = """<div class="card"><div class="err-box">❌ Groww login failed: Invalid or expired OAuth state parameter.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    if error or not code:
        safe_err = html.escape(error) if error else "no code"
        body = f"""<div class="card"><div class="err-box">❌ Groww login failed: {safe_err}.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    try:
        from brokers.groww import GrowwAPI
        from brokers.session import register_broker

        redirect = _env("GROWW_REDIRECT_URL") or "http://localhost:8765/groww/callback"

        def _complete():
            b = GrowwAPI(
                client_id=_env("GROWW_CLIENT_ID"),
                client_secret=_env("GROWW_CLIENT_SECRET"),
                redirect_uri=redirect,
            )
            prof = b.complete_login(auth_code=code)
            fnd = b.get_funds()
            register_broker("groww", b)
            _invalidate_auth_cache("groww")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_complete)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {html.escape(str(e), quote=True)}</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "Groww",
                "btn-groww",
                profile,
                funds,
                "Redirect URL: http://localhost:8765/groww/callback",
            ),
        )
    )


@router.get("/angelone/login", response_class=HTMLResponse)
async def angelone_login():
    if not _has_angelone():
        body = """<div class="card">
          <div class="info-box">
            <strong>Angel One SmartAPI</strong> — free, official, no monthly fee.<br><br>
            You need 3 things:<br>
            1. API key from <a href="https://smartapi.angelbroking.com"
               style="color:#ff6b35" target="_blank">smartapi.angelbroking.com</a>
               → <code>ANGEL_API_KEY</code><br>
            2. Your login ID + password → <code>ANGEL_CLIENT_CODE</code> &amp; <code>ANGEL_PASSWORD</code><br>
            3. Enable TOTP in the Angel One app (Settings → Security) →
               copy the base32 seed → <code>ANGEL_TOTP_SECRET</code><br><br>
            Then run: <code>credentials setup</code> in the terminal.
          </div>
          <a href="/" class="btn btn-back">← Back</a>
        </div>"""
        return HTMLResponse(_page("Angel One Setup", body), status_code=400)
    try:
        from brokers.angelone import AngelOneAPI
        from brokers.session import register_broker

        def _complete():
            b = AngelOneAPI(
                api_key=_env("ANGEL_API_KEY"),
                client_code=_env("ANGEL_CLIENT_CODE"),
                password=_env("ANGEL_PASSWORD"),
                totp_secret=_env("ANGEL_TOTP_SECRET"),
            )
            prof = b.complete_login()
            fnd = b.get_funds()
            register_broker("angelone", b)
            _invalidate_auth_cache("angel_one")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_complete)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Angel One login failed: {html.escape(str(e), quote=True)}<br><br>
          Check ANGEL_CLIENT_CODE, ANGEL_PASSWORD, and ANGEL_TOTP_SECRET.
        </div><a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "Angel One",
                "btn-angel",
                profile,
                funds,
                "SmartAPI — free, TOTP auto-login, no redirect URI needed.",
            ),
        )
    )


@router.get("/upstox/login")
async def upstox_login():
    if not _has_upstox():
        body = """<div class="card"><div class="err-box">
          ❌ UPSTOX_API_KEY / UPSTOX_API_SECRET not set.<br>
          Register at <a href="https://developer.upstox.com"
          style="color:#c4b5fd" target="_blank">developer.upstox.com</a>
          then run <code>credentials setup</code>.
        </div><a href="/" class="btn btn-back">← Back</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=400)
    from config.constants import get_broker_callback_url

    redirect = get_broker_callback_url("upstox")
    state = generate_oauth_state("upstox")
    url = (
        "https://api.upstox.com/index/dialog/login"
        f"?client_id={_env('UPSTOX_API_KEY')}"
        f"&redirect_uri={redirect}&response_type=code"
        f"&state={state}"
    )
    return RedirectResponse(url)


@router.get("/upstox/callback", response_class=HTMLResponse)
async def upstox_callback(request: Request, code: str = "", error: str = ""):
    if not validate_callback_state("upstox", request):
        body = """<div class="card"><div class="err-box">❌ Upstox login failed: Invalid or expired OAuth state parameter.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    if error or not code:
        safe_err = html.escape(error) if error else "no code"
        body = f"""<div class="card"><div class="err-box">❌ Upstox login failed: {safe_err}.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    try:
        from brokers.session import register_broker
        from brokers.upstox import UpstoxAPI

        redirect = _env("UPSTOX_REDIRECT_URL") or "http://localhost:8765/upstox/callback"

        def _complete():
            b = UpstoxAPI(
                api_key=_env("UPSTOX_API_KEY"),
                api_secret=_env("UPSTOX_API_SECRET"),
                redirect_uri=redirect,
            )
            prof = b.complete_login(auth_code=code)
            fnd = b.get_funds()
            register_broker("upstox", b)
            _invalidate_auth_cache("upstox")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_complete)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {html.escape(str(e), quote=True)}</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "Upstox",
                "btn-upstox",
                profile,
                funds,
                "Redirect URL: http://localhost:8765/upstox/callback",
            ),
        )
    )


@router.get("/fyers/login")
async def fyers_login():
    if not _has_fyers():
        body = """<div class="card"><div class="err-box">
          ❌ FYERS_APP_ID / FYERS_SECRET_KEY not set.<br>
          Register at <a href="https://myapi.fyers.in"
          style="color:#fed7aa" target="_blank">myapi.fyers.in</a>
          then run <code>credentials setup</code>.
        </div><a href="/" class="btn btn-back">← Back</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=400)
    try:
        from brokers.fyers import FyersAPI
        from config.constants import get_broker_callback_url

        redirect = get_broker_callback_url("fyers")
        b = FyersAPI(
            app_id=_env("FYERS_APP_ID"), secret_key=_env("FYERS_SECRET_KEY"), redirect_uri=redirect
        )
        state = generate_oauth_state("fyers")
        url = await asyncio.to_thread(b.get_login_url, state=state)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ Could not generate login URL: {html.escape(str(e), quote=True)}</div>
        <a href="/" class="btn btn-back">← Back</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return RedirectResponse(url)


@router.get("/fyers/callback", response_class=HTMLResponse)
async def fyers_callback(request: Request, auth_code: str = "", state: str = "", s: str = ""):
    if not validate_callback_state("fyers", request):
        body = """<div class="card"><div class="err-box">❌ Fyers login failed: Invalid or expired OAuth state parameter.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    code = auth_code
    error = "" if code else "no auth_code received"
    if error:
        body = f"""<div class="card"><div class="err-box">❌ Fyers login failed: {html.escape(str(error), quote=True)}.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    try:
        from brokers.fyers import FyersAPI
        from brokers.session import _start_websocket, register_broker

        redirect = _env("FYERS_REDIRECT_URL") or "http://localhost:8765/fyers/callback"

        def _complete():
            b = FyersAPI(
                app_id=_env("FYERS_APP_ID"),
                secret_key=_env("FYERS_SECRET_KEY"),
                redirect_uri=redirect,
            )
            prof = b.complete_login(auth_code=code)
            fnd = b.get_funds()
            register_broker("fyers", b, primary=True, role="both")
            try:
                _start_websocket(b)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
            _invalidate_auth_cache("fyers")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_complete)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {html.escape(str(e), quote=True)}</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "Fyers",
                "btn-fyers",
                profile,
                funds,
                "Redirect URL: http://localhost:8765/fyers/callback",
            ),
        )
    )


@router.get("/stoxkart/login", response_class=HTMLResponse)
async def stoxkart_login():
    if not _has_stoxkart():
        body = """<div class="card">
          <div class="info-box">
            <strong>Stoxkart API (SMC Global)</strong> — free, official, zero monthly fee.<br><br>
            Set credentials in <code>.env</code> or run <code>credentials setup</code>:<br>
            1. <code>STOXKART_API_KEY</code> &amp; <code>STOXKART_API_SECRET</code><br>
            2. <code>STOXKART_CLIENT_CODE</code> &amp; <code>STOXKART_PASSWORD</code><br>
            3. (Optional) <code>STOXKART_TOTP_SECRET</code> for 2FA auto-login.<br>
          </div>
          <a href="/" class="btn btn-back">← Back</a>
        </div>"""
        return HTMLResponse(_page("Stoxkart Setup", body), status_code=400)
    try:
        from brokers.session import register_broker
        from brokers.stoxkart import StoxkartAPI

        def _complete():
            b = StoxkartAPI(
                api_key=_env("STOXKART_API_KEY"),
                api_secret=_env("STOXKART_API_SECRET"),
                client_code=_env("STOXKART_CLIENT_CODE"),
                password=_env("STOXKART_PASSWORD"),
                totp_secret=_env("STOXKART_TOTP_SECRET"),
            )
            b.authenticate()
            prof = b.get_profile()
            fnd = b.get_funds()
            register_broker("stoxkart", b)
            _invalidate_auth_cache("stoxkart")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_complete)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Stoxkart login failed: {html.escape(str(e), quote=True)}<br><br>
          Check STOXKART_API_KEY, STOXKART_CLIENT_CODE, and STOXKART_PASSWORD.
        </div><a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "Stoxkart",
                "btn-stoxkart",
                profile,
                funds,
                "Stoxkart / SMC — free API, live quotes, and automated execution.",
            ),
        )
    )


@router.get("/shoonya/login", response_class=HTMLResponse)
async def shoonya_login():
    if not _has_shoonya():
        body = """<div class="card">
          <div class="info-box">
            <strong>Shoonya (Finvasia) API</strong> — Noren REST/WebSocket integration.<br><br>
            Set these values in <code>.env</code> or run <code>credentials setup</code>:<br>
            <code>SHOONYA_USER_ID</code>, <code>SHOONYA_PASSWORD</code>,
            <code>SHOONYA_API_KEY</code>, <code>SHOONYA_VENDOR_CODE</code>, and
            <code>SHOONYA_TOTP_SECRET</code>.<br><br>
            The TOTP secret must be the base32 seed, not a one-time code.
          </div>
          <a href="/" class="btn btn-back">← Back</a>
        </div>"""
        return HTMLResponse(_page("Shoonya Setup", body), status_code=400)
    try:
        from brokers.session import register_broker
        from brokers.shoonya import ShoonyaAPI

        def _complete():
            b = ShoonyaAPI()
            prof = b.complete_login()
            fnd = b.get_funds()
            register_broker("shoonya", b)
            _invalidate_auth_cache("shoonya")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_complete)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Shoonya login failed: {html.escape(str(e), quote=True)}<br><br>
          Check SHOONYA_USER_ID, SHOONYA_PASSWORD, SHOONYA_API_KEY,
          SHOONYA_VENDOR_CODE, and SHOONYA_TOTP_SECRET.
        </div><a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "Shoonya",
                "btn-shoonya",
                profile,
                funds,
                "Finvasia Noren — TOTP login, live data, history, options, and execution.",
            ),
        )
    )


@router.get("/mstock/login", response_class=HTMLResponse)
async def mstock_login():
    if not _resolve_api("_has_mstock", _has_mstock)():
        body = """<div class="card">
          <div class="info-box">
            <strong>m.Stock API (Mirae Asset)</strong> — free trading API.<br><br>
            Set credentials in <code>.env</code> or run <code>credentials setup</code>:<br>
            1. <code>MSTOCK_API_KEY</code> &amp; <code>MSTOCK_API_SECRET</code><br>
            2. <code>MSTOCK_CLIENT_CODE</code> &amp; <code>MSTOCK_PASSWORD</code><br>
            3. (Optional) <code>MSTOCK_TOTP_SECRET</code> for 2FA auto-login.<br>
            4. <code>MSTOCK_REDIRECT_URL</code> (default: http://127.0.0.1:8765/mstock/callback)<br>
          </div>
          <a href="/" class="btn btn-back">← Back</a>
        </div>"""
        return HTMLResponse(_page("m.Stock Setup", body), status_code=400)
    try:
        from brokers.mstock import MStockAPI
        from config.constants import get_broker_callback_url

        env_fn = _resolve_api("_env", _env)
        redirect = get_broker_callback_url("mstock")
        b = MStockAPI(
            api_key=env_fn("MSTOCK_API_KEY"),
            api_secret=env_fn("MSTOCK_API_SECRET"),
            client_code=env_fn("MSTOCK_CLIENT_CODE"),
            redirect_uri=redirect,
        )
        state = generate_oauth_state("mstock")
        url = await asyncio.to_thread(b.get_login_url, state=state)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ Could not generate m.Stock login URL: {html.escape(str(e), quote=True)}</div>
        <a href="/" class="btn btn-back">← Back</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return RedirectResponse(url)


@router.get("/mstock/callback", response_class=HTMLResponse, operation_id="mstock_callback_get")
@router.post("/mstock/callback", response_class=HTMLResponse, operation_id="mstock_callback_post")
async def mstock_callback(request: Request):
    if not validate_callback_state("mstock", request):
        body = """<div class="card"><div class="err-box">❌ m.Stock login failed: Invalid or expired OAuth state parameter.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)

    params = dict(request.query_params)
    token = (
        params.get("token")
        or params.get("auth_token")
        or params.get("jwt")
        or params.get("request_token")
        or params.get("code")
        or ""
    )
    error = params.get("error") or (
        "" if token else "No authentication token received from m.Stock callback"
    )
    if error:
        body = f"""<div class="card"><div class="err-box">❌ m.Stock login failed: {html.escape(str(error), quote=True)}.<br><br>
        Check MSTOCK_API_KEY, MSTOCK_API_SECRET, and whitelisted IP.
        </div><a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    try:
        from brokers.mstock import MStockAPI
        from brokers.session import _start_websocket, register_broker
        from config.constants import get_broker_callback_url

        redirect = get_broker_callback_url("mstock")
        cb_params = dict(params)
        cb_params.pop("token", None)

        def _complete():
            env_fn = _resolve_api("_env", _env)
            b = MStockAPI(
                api_key=env_fn("MSTOCK_API_KEY"),
                api_secret=env_fn("MSTOCK_API_SECRET"),
                client_code=env_fn("MSTOCK_CLIENT_CODE"),
                redirect_uri=redirect,
            )
            prof = b.complete_login(token=token, **cb_params)
            fnd = b.get_funds()
            register_broker("mstock", b)
            try:
                _start_websocket(b)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
            _resolve_api("_invalidate_auth_cache", _invalidate_auth_cache)("mstock")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_complete)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {html.escape(str(e), quote=True)}</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "m.Stock",
                "btn-mstock",
                profile,
                funds,
                f"Redirect URL: {redirect}",
            ),
        )
    )


@router.get("/kotak/login", response_class=HTMLResponse)
async def kotak_login():
    if not _has_kotak():
        body = """<div class="card">
          <div class="info-box">
            <strong>Kotak Neo API</strong> — Kotak Securities Trade REST/WebSocket integration.<br><br>
            Set these values in <code>.env</code> or run <code>credentials setup</code>:<br>
            <code>KOTAK_CONSUMER_KEY</code>, <code>KOTAK_CONSUMER_SECRET</code>,
            <code>KOTAK_MOBILE_NUMBER</code>, <code>KOTAK_UCC</code>,
            <code>KOTAK_PASSWORD</code>, <code>KOTAK_TOTP_SECRET</code>, and
            <code>KOTAK_MPIN</code>.<br><br>
            The TOTP secret must be the Base32 seed from your Kotak Neo Authenticator setup.
          </div>
          <a href="/" class="btn btn-back">← Back</a>
        </div>"""
        return HTMLResponse(_page("Kotak Neo Setup", body), status_code=400)
    try:
        from brokers.kotak import KotakNeoAPI
        from brokers.session import register_broker

        def _complete():
            b = KotakNeoAPI()
            prof = b.complete_login()
            fnd = b.get_funds()
            register_broker("kotak", b)
            _invalidate_auth_cache("kotak")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_complete)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Kotak Neo login failed: {html.escape(str(e), quote=True)}<br><br>
          Check KOTAK_CONSUMER_KEY, KOTAK_CONSUMER_SECRET, KOTAK_MOBILE_NUMBER,
          KOTAK_UCC, KOTAK_PASSWORD, KOTAK_TOTP_SECRET, and KOTAK_MPIN.
        </div><a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "Kotak Neo",
                "btn-kotak",
                profile,
                funds,
                "Kotak Securities Neo API — TOTP login, live market quotes, historical data, and execution.",
            ),
        )
    )


@router.get("/flattrade/login", response_class=HTMLResponse)
async def flattrade_login():
    if not _has_flattrade():
        body = """<div class="card">
          <div class="info-box">
            <strong>Flattrade Pi API</strong> — Zero Brokerage Trading API.<br><br>
            Set these values in <code>.env</code>:<br>
            <code>FLATTRADE_USER_ID</code>, <code>FLATTRADE_PASSWORD</code>,<br>
            <code>FLATTRADE_TOTP_SECRET</code>, <code>FLATTRADE_API_KEY</code>, and
            <code>FLATTRADE_API_SECRET</code>.<br><br>
            The TOTP secret must be the Base32 seed from your Flattrade 2FA / Authenticator setup.
          </div>
          <a href="/" class="btn btn-back">← Back</a>
        </div>"""
        return HTMLResponse(_page("Flattrade Setup", body), status_code=400)
    try:
        from brokers.flattrade import FlattradeAPI
        from brokers.session import _start_websocket, register_broker

        def _do_ft_login():
            b = FlattradeAPI()
            prof = b.complete_login()
            fnd = b.get_funds()
            register_broker("flattrade", b)
            _invalidate_auth_cache("flattrade")
            try:
                import sys

                api_mod = sys.modules.get("web.api")
                hh_cache = getattr(api_mod, "_HEALTH_HUB_TTL_CACHE", None)
                if hh_cache is not None and hasattr(hh_cache, "clear"):
                    hh_cache.clear()
            except Exception as e_hh:
                logger.debug(f"[web.auth_oauth_router] HealthHub cache clear skipped: {e_hh}")
            try:
                _start_websocket(b)
            except Exception as e_ws:
                logger.debug(f"[web.api] Flattrade WS start note: {e_ws}")
            return prof, fnd

        profile, funds = await asyncio.to_thread(_do_ft_login)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Flattrade login failed: {html.escape(str(e), quote=True)}<br><br>
          Check FLATTRADE_USER_ID, FLATTRADE_PASSWORD, FLATTRADE_TOTP_SECRET,
          FLATTRADE_API_KEY, and FLATTRADE_API_SECRET.
        </div><a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return HTMLResponse(
        _page(
            "Connected",
            _success_card(
                "Flattrade",
                "btn-flattrade",
                profile,
                funds,
                "Flattrade Pi Connect API — Headless TOTP login, live market quotes, option chains, and zero brokerage execution.",
            ),
        )
    )


@router.get("/demo", response_class=HTMLResponse)
async def demo():
    from brokers.mock import MockBrokerAPI

    def _run_demo():
        b = MockBrokerAPI()
        b.complete_login()
        return b.get_profile(), b.get_funds(), b.get_holdings(), b.get_positions()

    p, f, h, pos = await asyncio.to_thread(_run_demo)
    body = f"""<div class="card">
      <div class="success-icon">🎭</div>
      <h2>Demo mode — simulated data</h2>
      <div class="account-box">
        <div class="name">{p.name}</div>
        <div class="uid">mock · no real money at risk</div>
        <div class="cash">₹{f.available_cash:,.0f} (simulated)</div>
      </div>
      <ul class="list">
        <li>📊 {len(h)} simulated holdings</li>
        <li>📈 {len(pos)} open positions</li>
        <li>🔒 No real orders will be placed</li>
      </ul>
      <a href="/api/portfolio" class="btn btn-demo" style="margin-top:.75rem">
        View portfolio JSON →
      </a>
      <a href="/" class="btn btn-back">← Back</a>
    </div>"""
    return HTMLResponse(_page("Demo Mode", body))
