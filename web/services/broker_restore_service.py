"""
web/services/broker_restore_service.py
──────────────────────────────────────
Startup & sentinel broker session restoration helpers extracted from web/background_tasks.py.
"""

from __future__ import annotations

import asyncio
import logging
import os

from web.services.auth_oauth_service import (
    _env,
    _has_angelone,
    _has_flattrade,
    _has_fyers,
    _has_groww,
    _has_kotak,
    _has_mstock,
    _has_shoonya,
    _has_upstox,
    _has_zerodha,
    _invalidate_auth_cache,
    _resolve_api,
)
from web.services.health_hub_service import _DIAG_CACHE_LOCK, _HEALTH_HUB_CACHE

logger = logging.getLogger("chanakya.web.api")


def _restore_flattrade_sync() -> bool:
    """Restore or headless-login Flattrade hot standby and invalidate status caches."""
    from brokers.session import register_broker

    if not _resolve_api("_has_flattrade", _has_flattrade)():
        return False
    try:
        from brokers.flattrade import FlattradeAPI, _record_ft_auth_failure

        b = FlattradeAPI()
        if (
            not b.is_authenticated(headless_retry=False)
            and b._password
            and b._totp_secret
            and b._api_key
            and b._api_secret
        ):
            try:
                b.complete_login()
            except Exception as e_login:
                _record_ft_auth_failure(str(e_login))
                logger.warning("[startup] Flattrade headless auto-login failed: %s", e_login)

        if b.is_authenticated(headless_retry=False):
            register_broker("flattrade", b)
            _resolve_api("_invalidate_auth_cache", _invalidate_auth_cache)("flattrade")
            with _DIAG_CACHE_LOCK:
                _HEALTH_HUB_CACHE.clear()
            try:
                from brokers.session import _start_websocket

                _start_websocket(b)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
            logger.info("[startup] Flattrade session active & registered")
            return True
    except Exception as exc:
        logger.warning("[startup] Could not restore Flattrade: %s", exc)
    return False


def _restore_primary_brokers_sync() -> None:
    """Restore cached primary Fyers session synchronously if a fresh token file exists on disk."""
    from brokers.session import get_registered_brokers, register_broker

    env_fn = _resolve_api("_env", _env)
    if _resolve_api("_has_fyers", _has_fyers)() and "fyers" not in get_registered_brokers():
        try:
            from brokers.fyers import TOKEN_FILE as _FT
            from brokers.fyers import FyersAPI

            if _FT.exists():
                b = FyersAPI(
                    env_fn("FYERS_APP_ID"),
                    env_fn("FYERS_SECRET_KEY"),
                    fy_id=env_fn("FYERS_FY_ID"),
                    totp_secret=env_fn("FYERS_TOTP_SECRET"),
                    pin=env_fn("FYERS_PIN"),
                )
                if b.is_authenticated(headless_retry=False):
                    register_broker("fyers", b, primary=True, role="both")
                    try:
                        from market.fyers_circuit_breaker import get_fyers_circuit_breaker

                        get_fyers_circuit_breaker().record_auth_success()
                    except Exception as e_suppressed:
                        logger.debug(f"[web.api] Circuit breaker reset notice: {e_suppressed}")
                    try:
                        from brokers.session import _start_websocket

                        _start_websocket(b)
                    except Exception as e_suppressed:
                        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
                    logger.info(
                        "[startup] Fyers session restored fast from disk token (role: both)"
                    )
        except Exception as exc:
            logger.debug("[startup] Fast Fyers restore skipped: %s", exc)


def _auto_restore_brokers_sync() -> None:
    """Synchronous worker validating broker tokens, headless logins, and WebSockets."""
    from brokers.session import get_registered_brokers, register_broker

    env_fn = _resolve_api("_env", _env)

    existing_fyers = get_registered_brokers().get("fyers")
    if (
        existing_fyers is not None
        and getattr(existing_fyers, "is_authenticated", None)
        and existing_fyers.is_authenticated(headless_retry=False)
    ):
        logger.debug("[startup] Fyers already restored & active; skipping redundant re-init")
    elif _resolve_api("_has_fyers", _has_fyers)():
        try:
            from brokers.fyers import TOKEN_FILE as _FT
            from brokers.fyers import FyersAPI

            has_headless = bool(
                env_fn("FYERS_FY_ID") and env_fn("FYERS_TOTP_SECRET") and env_fn("FYERS_PIN")
            )
            if _FT.exists() or has_headless:
                b = FyersAPI(
                    env_fn("FYERS_APP_ID"),
                    env_fn("FYERS_SECRET_KEY"),
                    fy_id=env_fn("FYERS_FY_ID"),
                    totp_secret=env_fn("FYERS_TOTP_SECRET"),
                    pin=env_fn("FYERS_PIN"),
                )
                if b.is_authenticated():
                    register_broker("fyers", b, primary=True, role="both")
                    try:
                        from market.fyers_circuit_breaker import get_fyers_circuit_breaker

                        get_fyers_circuit_breaker().record_auth_success()
                    except Exception as e_suppressed:
                        logger.debug(f"[web.api] Circuit breaker reset notice: {e_suppressed}")
                    try:
                        from brokers.session import _start_websocket

                        _start_websocket(b)
                    except Exception as e_suppressed:
                        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
                    logger.info(
                        "[startup] Fyers session restored as primary (role: both) & WebSocket started"
                    )
        except Exception as exc:
            logger.warning("[startup] Could not restore Fyers: %s", exc)

    if _resolve_api("_has_zerodha", _has_zerodha)():
        try:
            from brokers.zerodha import TOKEN_FILE as _ZT
            from brokers.zerodha import ZerodhaAPI

            if _ZT.exists():
                b = ZerodhaAPI(env_fn("KITE_API_KEY"), env_fn("KITE_API_SECRET"))
                if b.is_authenticated():
                    register_broker("zerodha", b)
                    logger.info("[startup] Zerodha session restored")
        except Exception as exc:
            logger.warning("[startup] Could not restore Zerodha: %s", exc)

    if _resolve_api("_has_groww", _has_groww)():
        try:
            from brokers.groww import TOKEN_FILE as _GT
            from brokers.groww import GrowwAPI

            if _GT.exists():
                b = GrowwAPI(env_fn("GROWW_CLIENT_ID"), env_fn("GROWW_CLIENT_SECRET"))
                if b.is_authenticated():
                    register_broker("groww", b)
                    logger.info("[startup] Groww session restored")
        except Exception as exc:
            logger.warning("[startup] Could not restore Groww: %s", exc)

    if _resolve_api("_has_angelone", _has_angelone)():
        try:
            from brokers.angelone import TOKEN_FILE as _AT
            from brokers.angelone import AngelOneAPI

            if _AT.exists():
                b = AngelOneAPI(
                    api_key=env_fn("ANGEL_API_KEY"),
                    client_code=env_fn("ANGEL_CLIENT_CODE"),
                    password=env_fn("ANGEL_PASSWORD"),
                    totp_secret=env_fn("ANGEL_TOTP_SECRET"),
                )
                if b.is_authenticated():
                    register_broker("angelone", b)
                    logger.info("[startup] Angel One session restored")
        except Exception as exc:
            logger.warning("[startup] Could not restore Angel One: %s", exc)

    if _resolve_api("_has_upstox", _has_upstox)():
        try:
            from brokers.upstox import TOKEN_FILE as _UT
            from brokers.upstox import UpstoxAPI

            if _UT.exists():
                b = UpstoxAPI(env_fn("UPSTOX_API_KEY"), env_fn("UPSTOX_API_SECRET"))
                if b.is_authenticated():
                    register_broker("upstox", b)
                    logger.info("[startup] Upstox session restored")
        except Exception as exc:
            logger.warning("[startup] Could not restore Upstox: %s", exc)

    if _resolve_api("_has_shoonya", _has_shoonya)():
        try:
            from brokers.shoonya import TOKEN_FILE as _ST
            from brokers.shoonya import ShoonyaAPI

            if _ST.exists():
                b = ShoonyaAPI()
                if b.is_authenticated():
                    register_broker("shoonya", b)
                    logger.info("[startup] Shoonya session restored")
        except Exception as exc:
            logger.warning("[startup] Could not restore Shoonya: %s", exc)

    if os.environ.get("ENABLE_MSTOCK", "0") == "1" and _resolve_api("_has_mstock", _has_mstock)():
        try:
            from brokers.mstock import MStockAPI

            b = MStockAPI()
            if not b.is_authenticated():
                b.authenticate()
            if b.is_authenticated():
                register_broker("mstock", b)
                try:
                    from brokers.session import _start_websocket

                    _start_websocket(b)
                except Exception as e_suppressed:
                    logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
                logger.info("[startup] m.Stock session active & registered")
        except Exception as exc:
            logger.warning("[startup] Could not restore m.Stock: %s", exc)

    if _resolve_api("_has_kotak", _has_kotak)():
        try:
            from brokers.kotak import TOKEN_FILE as _KT
            from brokers.kotak import KotakNeoAPI

            if _KT.exists():
                b = KotakNeoAPI()
                if b.is_authenticated():
                    register_broker("kotak", b)
                    try:
                        from brokers.session import _start_websocket

                        _start_websocket(b)
                    except Exception as e_suppressed:
                        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
                    logger.info("[startup] Kotak Neo session active & registered")
        except Exception as exc:
            logger.warning("[startup] Could not restore Kotak Neo: %s", exc)

    _restore_flattrade_sync()


async def _auto_restore_brokers() -> None:
    """Non-blocking async dispatcher offloading broker restore to a worker thread."""
    await asyncio.to_thread(_auto_restore_brokers_sync)
