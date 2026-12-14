"""
web/services/auth_oauth_service.py
──────────────────────────────────
Broker OAuth CSRF state management, cached auth probing, and HTML portal styling helpers.
Extracted from web/api.py to maintain strict <800L modular separation.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
import time as _time

from fastapi import Request

logger = logging.getLogger("web.auth_oauth")


def _resolve_api(name: str, fallback):
    """Resolve attribute via web.api module first so test monkeypatches on web.api.* take effect."""
    import sys

    api_mod = sys.modules.get("web.api")
    if api_mod is not None and name in api_mod.__dict__:
        return api_mod.__dict__[name]
    return fallback


_CSS = """
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
    background: #0d1117; color: #e6edf3;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    min-height: 100vh; display: flex; flex-direction: column;
    align-items: center; justify-content: center; padding: 1rem;
}
.container { max-width: 480px; width: 100%; }
.logo { text-align: center; margin-bottom: 2rem; }
.logo h1 { font-size: 2.4rem; font-weight: 800; color: #58a6ff; font-family: monospace; letter-spacing: 4px; }
.logo p  { color: #8b949e; margin-top: .4rem; font-size: .95rem; }
.card    { background: #161b22; border: 1px solid #30363d; border-radius: 14px; padding: 2rem; }
h2       { font-size: 1rem; color: #8b949e; margin-bottom: 1.5rem; text-align: center; }
.btn {
    display: flex; align-items: center; justify-content: center; gap: .6rem;
    width: 100%; padding: .85rem 1.5rem; border: none; border-radius: 8px;
    font-size: .95rem; font-weight: 600; cursor: pointer;
    text-decoration: none; transition: all .15s; margin-bottom: .7rem;
}
.btn:last-child { margin-bottom: 0; }
.btn-zerodha  { background: #387ed1; color: #fff; }
.btn-zerodha:hover  { background: #2d6dbf; transform: translateY(-1px); }
.btn-groww    { background: #00c48c; color: #002e21; }
.btn-groww:hover    { background: #00a87a; transform: translateY(-1px); }
.btn-angel    { background: #ff6b35; color: #fff; }
.btn-angel:hover    { background: #e5602e; transform: translateY(-1px); }
.btn-upstox   { background: #7c3aed; color: #fff; }
.btn-upstox:hover   { background: #6d28d9; transform: translateY(-1px); }
.btn-fyers    { background: #c2410c; color: #fff; }
.btn-fyers:hover    { background: #9a3412; transform: translateY(-1px); }
.btn-shoonya  { background: #16a34a; color: #fff; }
.btn-shoonya:hover  { background: #15803d; transform: translateY(-1px); }
.btn-stoxkart { background: #0891b2; color: #fff; }
.btn-stoxkart:hover { background: #0e7490; transform: translateY(-1px); }
.btn-mstock   { background: #1d4ed8; color: #fff; }
.btn-mstock:hover   { background: #1e40af; transform: translateY(-1px); }
.btn-kotak    { background: #dc2626; color: #fff; }
.btn-kotak:hover    { background: #b91c1c; transform: translateY(-1px); }
.btn-demo     { background: #21262d; color: #8b949e; border: 1px solid #30363d; }
.btn-demo:hover     { background: #30363d; color: #e6edf3; }
.btn-back     { background: #21262d; color: #8b949e; border: 1px solid #30363d; margin-top: 1.25rem; }
.btn-back:hover     { background: #30363d; color: #e6edf3; }
.btn[disabled]      { opacity: .4; cursor: not-allowed; transform: none !important; }
.divider      { text-align: center; color: #484f58; font-size: .8rem; margin: .3rem 0 .7rem; }
.badge {
    display: inline-block; padding: .2rem .6rem; border-radius: 20px;
    font-size: .75rem; font-weight: 600; margin-right: .4rem;
}
.badge-zerodha { background: #1a3a5c; color: #58a6ff; }
.badge-groww   { background: #00271a; color: #00c48c; }
.badge-angel   { background: #3d1a00; color: #ff6b35; }
.badge-upstox  { background: #2e1065; color: #c4b5fd; }
.badge-fyers   { background: #431407; color: #fed7aa; }
.badge-shoonya { background: #14532d; color: #86efac; }
.badge-mstock  { background: #1e3a8a; color: #93c5fd; }
.badge-kotak   { background: #450a0a; color: #fca5a5; }
.badge-mock    { background: #2d2016; color: #d29922; }
.success-icon  { font-size: 3rem; text-align: center; margin-bottom: 1rem; }
.account-box {
    background: #0d1117; border: 1px solid #30363d; border-radius: 8px;
    padding: 1rem 1.25rem; margin: 1.25rem 0;
}
.account-box .name   { font-size: 1.1rem; font-weight: 700; }
.account-box .uid    { color: #484f58; font-size: .85rem; font-family: monospace; }
.account-box .cash   { color: #3fb950; font-size: 1.1rem; font-weight: 600; margin-top: .5rem; }
.account-box .margin { color: #d29922; font-size: .9rem; }
.warn-box {
    background: #2d1b00; border: 1px solid #d29922; border-radius: 8px;
    padding: 1rem 1.25rem; margin-bottom: 1.25rem;
    font-size: .9rem; color: #d29922; line-height: 1.6;
}
.err-box {
    background: #2d0000; border: 1px solid #f85149; border-radius: 8px;
    padding: 1rem 1.25rem; margin-bottom: 1.25rem;
    font-size: .9rem; color: #f85149; line-height: 1.6;
}
.info-box {
    background: #0d2137; border: 1px solid #1f6feb; border-radius: 8px;
    padding: 1rem 1.25rem; margin-bottom: 1.25rem;
    font-size: .9rem; color: #8b949e; line-height: 1.6;
}
.list { list-style: none; margin: .75rem 0; }
.list li {
    display: flex; align-items: center; gap: .5rem;
    padding: .45rem 0; border-bottom: 1px solid #21262d; font-size: .9rem;
}
.list li:last-child { border-bottom: none; }
.section-header {
    font-size: .7rem; font-weight: 700; letter-spacing: .1em; text-transform: uppercase;
    color: #484f58; margin: 1rem 0 .5rem; padding-bottom: .35rem;
    border-bottom: 1px solid #21262d;
}
.footer { text-align: center; margin-top: 1.5rem; color: #484f58; font-size: .8rem; line-height: 1.6; }
.footer code { background: #21262d; padding: .15rem .4rem; border-radius: 4px; font-family: monospace; color: #8b949e; }
a { color: inherit; }
"""


def _page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title} — chanakya-trade</title>
  <style>{_CSS}</style>
</head>
<body>
<div class="container">
  <div class="logo"><h1>ChanakyaTrade</h1><p>Indian stock &amp; options platform</p></div>
  {body}
  <div class="footer">
    Credentials stored in OS keychain &nbsp;·&nbsp;
    Configure with <code>credentials setup</code> in the CLI
  </div>
</div>
</body>
</html>"""


def _env(key: str) -> str:
    return os.environ.get(key, "")


_auth_cache: dict[str, tuple[bool, float]] = {}
_AUTH_CACHE_TTL = 300


def _cached_auth(broker_key: str, check_fn) -> bool:
    """Return cached auth result if fresh, otherwise re-check."""
    now = _time.time()
    cached = _auth_cache.get(broker_key)
    if cached:
        cached_result, cached_ts = cached
        ttl = _AUTH_CACHE_TTL if cached_result else 10.0
        if (now - cached_ts) < ttl:
            return cached_result
    result = check_fn()
    _auth_cache[broker_key] = (result, now)
    return result


def _invalidate_auth_cache(broker_key: str) -> None:
    """Clear cached auth result so next status poll re-checks."""
    _auth_cache.pop(broker_key, None)


def _has_zerodha() -> bool:
    return bool(_env("KITE_API_KEY") and _env("KITE_API_SECRET"))


def _zerodha_auth() -> bool:
    def _check():
        try:
            if not _has_zerodha():
                return False
            from brokers.zerodha import ZerodhaAPI

            b = ZerodhaAPI(_env("KITE_API_KEY"), _env("KITE_API_SECRET"))
            if not b.is_authenticated():
                return False
            b.get_profile()
            return True
        except Exception:
            return False

    return _cached_auth("zerodha", _check)


def _has_groww() -> bool:
    return bool(_env("GROWW_CLIENT_ID") and _env("GROWW_CLIENT_SECRET"))


def _groww_auth() -> bool:
    def _check():
        try:
            if not _has_groww():
                return False
            from brokers.groww import GrowwAPI

            b = GrowwAPI(_env("GROWW_CLIENT_ID"), _env("GROWW_CLIENT_SECRET"))
            if not b.is_authenticated():
                return False
            b.get_profile()
            return True
        except Exception:
            return False

    return _cached_auth("groww", _check)


def _has_angelone() -> bool:
    return bool(_env("ANGEL_API_KEY") and _env("ANGEL_CLIENT_CODE") and _env("ANGEL_TOTP_SECRET"))


def _angelone_auth() -> bool:
    def _check():
        try:
            if not _has_angelone():
                return False
            from brokers.angelone import AngelOneAPI

            b = AngelOneAPI(
                api_key=_env("ANGEL_API_KEY"),
                client_code=_env("ANGEL_CLIENT_CODE"),
                password=_env("ANGEL_PASSWORD"),
                totp_secret=_env("ANGEL_TOTP_SECRET"),
            )
            if not b.is_authenticated():
                return False
            b.get_profile()
            return True
        except Exception:
            return False

    return _cached_auth("angelone", _check)


def _has_upstox() -> bool:
    return bool(_env("UPSTOX_API_KEY") and _env("UPSTOX_API_SECRET"))


def _upstox_auth() -> bool:
    def _check():
        try:
            if not _has_upstox():
                return False
            from brokers.upstox import UpstoxAPI

            b = UpstoxAPI(_env("UPSTOX_API_KEY"), _env("UPSTOX_API_SECRET"))
            if not b.is_authenticated():
                return False
            b.get_profile()
            return True
        except Exception:
            return False

    return _cached_auth("upstox", _check)


def _has_fyers() -> bool:
    return bool(_env("FYERS_APP_ID") and _env("FYERS_SECRET_KEY"))


def _fyers_auth() -> bool:
    def _check():
        try:
            if not _has_fyers():
                return False
            from brokers.session import get_registered_brokers

            registered = get_registered_brokers().get("fyers")
            if registered and registered.is_authenticated(headless_retry=False):
                return True

            from brokers.fyers import FyersAPI

            b = FyersAPI(_env("FYERS_APP_ID"), _env("FYERS_SECRET_KEY"))
            if not b.is_authenticated(headless_retry=False):
                return False
            from brokers.session import register_broker

            if "fyers" not in get_registered_brokers():
                register_broker("fyers", b, primary=True, role="both")
            return True
        except Exception:
            return False

    return _cached_auth("fyers", _check)


def _has_stoxkart() -> bool:
    return bool(_env("STOXKART_API_KEY") and _env("STOXKART_CLIENT_CODE"))


def _stoxkart_auth() -> bool:
    def _check():
        try:
            if not _has_stoxkart():
                return False
            from brokers.stoxkart import StoxkartAPI

            b = StoxkartAPI(
                api_key=_env("STOXKART_API_KEY"),
                api_secret=_env("STOXKART_API_SECRET"),
                client_code=_env("STOXKART_CLIENT_CODE"),
                password=_env("STOXKART_PASSWORD"),
                totp_secret=_env("STOXKART_TOTP_SECRET"),
            )
            return b.is_authenticated
        except Exception:
            return False

    return _cached_auth("stoxkart", _check)


def _has_shoonya() -> bool:
    return bool(
        _env("SHOONYA_USER_ID")
        and _env("SHOONYA_PASSWORD")
        and _env("SHOONYA_API_KEY")
        and _env("SHOONYA_VENDOR_CODE")
        and _env("SHOONYA_TOTP_SECRET")
    )


def _shoonya_auth() -> bool:
    def _check():
        try:
            if not _has_shoonya():
                return False
            from brokers.shoonya import ShoonyaAPI

            b = ShoonyaAPI()
            return b.is_authenticated()
        except Exception:
            return False

    return _cached_auth("shoonya", _check)


def _has_mstock() -> bool:
    if os.environ.get("ENABLE_MSTOCK", "0") != "1":
        return False
    k = _env("MSTOCK_API_KEY").strip()
    c = _env("MSTOCK_CLIENT_CODE").strip()
    return bool(k and c)


def _mstock_auth() -> bool:
    def _check():
        try:
            if not _has_mstock():
                return False
            from brokers.mstock import MStockAPI

            b = MStockAPI()
            if not b.is_authenticated():
                b.authenticate()
            return b.is_authenticated()
        except Exception:
            return False

    return _cached_auth("mstock", _check)


def _has_kotak() -> bool:
    return bool(_env("KOTAK_CONSUMER_KEY") or _env("KOTAK_UCC"))


def _kotak_auth() -> bool:
    def _check():
        try:
            if not _has_kotak():
                return False
            from brokers.kotak import KotakNeoAPI

            b = KotakNeoAPI()
            return b.is_authenticated()
        except Exception:
            return False

    return _cached_auth("kotak", _check)


def _has_flattrade() -> bool:
    return bool(_env("FLATTRADE_API_KEY") or _env("FLATTRADE_USER_ID"))


def _flattrade_auth() -> bool:
    def _check():
        try:
            if not _has_flattrade():
                return False
            from brokers.session import get_registered_brokers

            registered = get_registered_brokers().get("flattrade")
            if registered and registered.is_authenticated(headless_retry=False):
                return True

            from brokers.flattrade import FlattradeAPI

            b = FlattradeAPI()
            return b.is_authenticated(headless_retry=False)
        except Exception:
            return False

    return _cached_auth("flattrade", _check)


def _success_card(broker_name: str, btn_cls: str, profile, funds, note: str) -> str:
    return f"""<div class="card">
      <div class="success-icon">✅</div>
      <h2>{broker_name} connected!</h2>
      <div class="account-box">
        <div class="name">{profile.name}</div>
        <div class="uid">{profile.user_id} &nbsp;·&nbsp; {profile.email}</div>
        <div class="cash">₹{funds.available_cash:,.2f} available</div>
        <div class="margin">₹{funds.used_margin:,.2f} margin used</div>
      </div>
      <p style="color:#8b949e;font-size:.85rem;text-align:center;line-height:1.5">{note}</p>
      <a href="/status" class="{btn_cls} btn" style="margin-top:1.25rem;text-decoration:none;
         display:flex;align-items:center;justify-content:center;padding:.9rem;">
        View all connections →
      </a>
      <a href="/" class="btn btn-back">← Connect another broker</a>
    </div>"""


def _broker_btn(
    label: str, icon: str, cls: str, path: str, configured: bool, authenticated: bool
) -> str:
    tag = f"✓ Connected — {label}" if authenticated else label
    href = f'href="{path}"' if configured else ""
    dis = "" if configured else 'disabled title="API keys not configured — run credentials setup"'
    style = "pointer-events:none;opacity:.4" if not configured else ""
    return f'<a {href} class="btn {cls}" {dis} style="{style}">{icon}&nbsp; {tag}</a>'


_oauth_states: dict[str, dict] = {}
OAUTH_STATE_TTL_SECONDS = 600.0


def generate_oauth_state(broker: str) -> str:
    """Generate a secure cryptographic state token for OAuth CSRF prevention."""
    now = time.time()
    expired = [
        s
        for s, data in _oauth_states.items()
        if now - data.get("created_at", 0) > OAUTH_STATE_TTL_SECONDS
    ]
    for s in expired:
        _oauth_states.pop(s, None)

    state = secrets.token_urlsafe(32)
    _oauth_states[state] = {"broker": broker.lower().strip(), "created_at": now}
    return state


def validate_oauth_state(broker: str, state: str) -> bool:
    """Validate and consume an OAuth state token."""
    if not state:
        return False
    data = _oauth_states.pop(state, None)
    if not data:
        return False
    now = time.time()
    if now - data.get("created_at", 0) > OAUTH_STATE_TTL_SECONDS:
        return False
    return data.get("broker") == broker.lower().strip()


def validate_callback_state(broker: str, request: Request) -> bool:
    """Validate state on callback."""
    state = request.query_params.get("state", "")
    is_testing = os.environ.get("CHANAKYA_TESTING") == "1"
    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")

    if not state:
        if is_hosted or not is_testing:
            return False
        return True
    return validate_oauth_state(broker, state)


def _build_login_portal_sync() -> str:
    """Build the HTML login portal card checking configured and active broker sessions."""
    none_configured = not any(
        [
            _has_zerodha(),
            _has_groww(),
            _has_angelone(),
            _has_upstox(),
            _has_fyers(),
            _has_stoxkart(),
            _has_shoonya(),
            _has_mstock(),
            _has_kotak(),
            _has_flattrade(),
        ]
    )
    warn = (
        """<div class="warn-box">
        ⚠️ No broker API keys configured.<br>
        Run <code>credentials setup</code> in the terminal, or try Demo Mode below.
    </div>"""
        if none_configured
        else ""
    )
    free_brokers = """<div class="section-header">Free APIs — Recommended to start</div>"""
    return f"""<div class="card">
      <h2>Connect your broker</h2>
      {warn}
      {free_brokers}
      {_broker_btn("Login with Angel One (Free)", "🟠", "btn-angel", "/angelone/login", _has_angelone(), _angelone_auth())}
      {_broker_btn("Login with Upstox (Free)", "🟣", "btn-upstox", "/upstox/login", _has_upstox(), _upstox_auth())}
      {_broker_btn("Login with Fyers (Free)", "🔴", "btn-fyers", "/fyers/login", _has_fyers(), _fyers_auth())}
      {_broker_btn("Login with Shoonya (Free)", "🟢", "btn-shoonya", "/shoonya/login", _has_shoonya(), _shoonya_auth())}
      {_broker_btn("Login with Stoxkart (Free)", "🔷", "btn-stoxkart", "/stoxkart/login", _has_stoxkart(), _stoxkart_auth())}
      {_broker_btn("Login with m.Stock (Free)", "🔷", "btn-mstock", "/mstock/login", _has_mstock(), _mstock_auth())}
      {_broker_btn("Login with Kotak Neo", "🔴", "btn-kotak", "/kotak/login", _has_kotak(), _kotak_auth())}
      {_broker_btn("Login with Flattrade (Free)", "🟢", "btn-flattrade", "/flattrade/login", _has_flattrade(), _flattrade_auth())}
      <div class="section-header">Premium Brokers</div>
      {_broker_btn("Login with Zerodha", "🔵", "btn-zerodha", "/zerodha/login", _has_zerodha(), _zerodha_auth())}
      {_broker_btn("Login with Groww", "🟢", "btn-groww", "/groww/login", _has_groww(), _groww_auth())}
      <div class="divider">or</div>
      <a href="/demo" class="btn btn-demo">🎭&nbsp; Demo Mode (no credentials needed)</a>
    </div>
    <div class="footer" style="margin-top:1rem">
      <a href="/status" style="color:#58a6ff">View connection status →</a>
    </div>"""
