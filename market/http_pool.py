"""
market/http_pool.py
───────────────────
Centralized HTTP Connection Pool & Session Management.

Provides high-performance persistent HTTP connection pooling with keep-alive limits,
cookie-persisting session management for NSE endpoints, and deterministic teardown.
"""

from __future__ import annotations

import logging
import ssl
import threading
import time
from typing import Optional

import certifi
import httpx

logger = logging.getLogger("chanakya.http_pool")

_SSL_CONTEXT: Optional[ssl.SSLContext] = None
_SSL_CONTEXT_LOCK = threading.Lock()
_SHARED_CLIENT: Optional[httpx.Client] = None
_NSE_CLIENT: Optional[httpx.Client] = None
_BINANCE_CLIENT: Optional[httpx.Client] = None
_ASYNC_CLIENT: Optional[httpx.AsyncClient] = None
_ASYNC_CLIENT_LOOP: Optional[object] = None
_CLIENT_LOCK = threading.Lock()
_NSE_LAST_INIT: float = 0.0
_NSE_COOKIE_TTL = 300.0  # 5 minutes cookie freshness


def get_cached_ssl_context() -> ssl.SSLContext:
    """Return a shared TLS SSLContext so httpx clients avoid reloading OS/CA stores per instance."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        with _SSL_CONTEXT_LOCK:
            if _SSL_CONTEXT is None:
                _SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
    return _SSL_CONTEXT


_DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

_NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com",
}


def get_shared_client() -> httpx.Client:
    """
    Get or create the singleton shared HTTP connection pool.

    Reuses TCP/TLS connections with keep-alive, avoiding 150-300ms handshake overhead
    per request and preventing socket exhaustion.
    """
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
        with _CLIENT_LOCK:
            if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
                _SHARED_CLIENT = httpx.Client(
                    headers=_DEFAULT_HEADERS,
                    follow_redirects=True,
                    timeout=httpx.Timeout(10.0, connect=5.0),
                    verify=get_cached_ssl_context(),
                    limits=httpx.Limits(
                        max_keepalive_connections=20,
                        max_connections=50,
                        keepalive_expiry=30.0,
                    ),
                )
    return _SHARED_CLIENT


def get_nse_client() -> httpx.Client:
    """
    Get or create the singleton NSE client with cookie warming.

    Ensures that session cookies from nseindia.com are retained across requests,
    eliminating redundant homepage visits on every API call.
    """
    global _NSE_CLIENT, _NSE_LAST_INIT
    now = time.time()

    if _NSE_CLIENT is None or _NSE_CLIENT.is_closed:
        with _CLIENT_LOCK:
            if _NSE_CLIENT is None or _NSE_CLIENT.is_closed:
                _NSE_CLIENT = httpx.Client(
                    headers=_NSE_HEADERS,
                    follow_redirects=True,
                    timeout=httpx.Timeout(10.0, connect=5.0),
                    verify=get_cached_ssl_context(),
                    limits=httpx.Limits(
                        max_keepalive_connections=10,
                        max_connections=25,
                        keepalive_expiry=60.0,
                    ),
                )
                _NSE_LAST_INIT = 0.0

    # Refresh homepage cookies if older than TTL (with 60s backoff on 403/failure)
    if now - _NSE_LAST_INIT > _NSE_COOKIE_TTL:
        with _CLIENT_LOCK:
            if now - _NSE_LAST_INIT > _NSE_COOKIE_TTL and _NSE_CLIENT and not _NSE_CLIENT.is_closed:
                try:
                    resp_warm = _NSE_CLIENT.get("https://www.nseindia.com", timeout=5.0)
                    if resp_warm.status_code == 200 and len(_NSE_CLIENT.cookies) > 0:
                        _NSE_LAST_INIT = now
                    else:
                        _NSE_LAST_INIT = now - (_NSE_COOKIE_TTL - 60.0)
                        logger.debug(
                            "NSE cookie warm-up deferred (status=%s, cookies=%d)",
                            resp_warm.status_code,
                            len(_NSE_CLIENT.cookies),
                        )
                except Exception as exc:
                    _NSE_LAST_INIT = now - (_NSE_COOKIE_TTL - 60.0)
                    logger.debug("NSE cookie warm-up note: %s", exc)

    return _NSE_CLIENT


def get_binance_client() -> httpx.Client:
    """
    Get or create the singleton Binance REST API client.

    Uses HTTP/1.1 keep-alive with persistent connections to api.binance.com and
    fapi.binance.com. Eliminates per-call TLS handshake overhead (50-150ms)
    on every REST fallback call in crypto_stream and crypto_options.

    Note: httpx HTTP/2 requires the h2 package. We use HTTP/1.1 keep-alive here
    which is fully sufficient for Binance REST — their servers keep connections
    alive for 60s which amortises the TLS cost across many requests.
    """
    global _BINANCE_CLIENT
    if _BINANCE_CLIENT is None or _BINANCE_CLIENT.is_closed:
        with _CLIENT_LOCK:
            if _BINANCE_CLIENT is None or _BINANCE_CLIENT.is_closed:
                _BINANCE_CLIENT = httpx.Client(
                    follow_redirects=True,
                    timeout=httpx.Timeout(8.0, connect=4.0),
                    verify=get_cached_ssl_context(),
                    limits=httpx.Limits(
                        max_keepalive_connections=8,
                        max_connections=16,
                        keepalive_expiry=60.0,
                    ),
                )
    return _BINANCE_CLIENT


def get_async_client() -> httpx.AsyncClient:
    """
    Get or create a pooled httpx.AsyncClient bound safely to the active event loop.
    Automatically recreates if the running loop changes (e.g., pytest event loops).
    """
    import asyncio

    global _ASYNC_CLIENT, _ASYNC_CLIENT_LOOP
    try:
        curr_loop = asyncio.get_running_loop()
    except RuntimeError:
        curr_loop = None

    with _CLIENT_LOCK:
        loop_changed = curr_loop is not None and _ASYNC_CLIENT_LOOP is not curr_loop
        if _ASYNC_CLIENT is None or _ASYNC_CLIENT.is_closed or loop_changed:
            _ASYNC_CLIENT = httpx.AsyncClient(
                headers=_DEFAULT_HEADERS,
                follow_redirects=True,
                timeout=httpx.Timeout(15.0, connect=5.0),
                verify=get_cached_ssl_context(),
                limits=httpx.Limits(
                    max_keepalive_connections=20,
                    max_connections=50,
                    keepalive_expiry=30.0,
                ),
            )
            _ASYNC_CLIENT_LOOP = curr_loop
        return _ASYNC_CLIENT


async def aclose_http_pools() -> None:
    """Async shutdown helper closing pooled async + sync HTTP clients cleanly."""
    global _ASYNC_CLIENT, _ASYNC_CLIENT_LOOP
    async_client = None
    with _CLIENT_LOCK:
        async_client = _ASYNC_CLIENT
        _ASYNC_CLIENT = None
        _ASYNC_CLIENT_LOOP = None
    if async_client is not None:
        try:
            await async_client.aclose()
        except Exception as e_suppressed:
            logger.debug(f"[market.http_pool] Async client close note: {e_suppressed}")
    close_http_pools()


def close_http_pools() -> None:
    """Deterministically close all pooled HTTP clients and release socket connections."""
    global \
        _SHARED_CLIENT, \
        _NSE_CLIENT, \
        _BINANCE_CLIENT, \
        _ASYNC_CLIENT, \
        _ASYNC_CLIENT_LOOP, \
        _NSE_LAST_INIT
    with _CLIENT_LOCK:
        if _SHARED_CLIENT is not None:
            try:
                _SHARED_CLIENT.close()
            except Exception as e_suppressed:
                logger.debug(f"[market.http_pool] Non-fatal exception suppressed: {e_suppressed}")
            _SHARED_CLIENT = None

        if _NSE_CLIENT is not None:
            try:
                _NSE_CLIENT.close()
            except Exception as e_suppressed:
                logger.debug(f"[market.http_pool] Non-fatal exception suppressed: {e_suppressed}")
            _NSE_CLIENT = None
            _NSE_LAST_INIT = 0.0

        if _BINANCE_CLIENT is not None:
            try:
                _BINANCE_CLIENT.close()
            except Exception as e_suppressed:
                logger.debug(f"[market.http_pool] Non-fatal exception suppressed: {e_suppressed}")
            _BINANCE_CLIENT = None

        if _ASYNC_CLIENT is not None:
            _ASYNC_CLIENT = None
            _ASYNC_CLIENT_LOOP = None
