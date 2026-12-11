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

from typing import Any, Optional
from datetime import datetime, timezone
import json
import logging
import os
import socket
import sys
import threading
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
    try:
        return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
    except socket.gaierror:
        return _orig_getaddrinfo(host, port, family, type, proto, flags)


socket.getaddrinfo = _ipv4_getaddrinfo

logger = logging.getLogger("chanakya.web.api")

from config.encoding import fix_windows_console

fix_windows_console()


from fastapi import FastAPI, HTTPException, Request as _Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse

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
from contextlib import asynccontextmanager


async def _background_cache_warmer():
    """Background task to pre-warm quotes, OHLCV, and RRG matrix in memory for lightning fast UI response."""

    def _warm_sync(force_boot: bool = False):
        try:
            from config.discovery_policy import get_discovery_policy
            from market.calendar import is_market_open
            from market.quotes import get_quote
            from market.history import get_ohlcv
            from analysis.sector_rotation import get_sector_rrg_matrix

            policy = get_discovery_policy()
            mkt_active = (
                is_market_open("NSE")
                or is_market_open("BSE")
                or is_market_open("NFO")
                or is_market_open("MCX")
            )
            if not force_boot and not mkt_active:
                try:
                    from engine.memory_guard import trim_memory_if_needed

                    trim_memory_if_needed()
                except Exception as e_mem:
                    logger.debug(f"[web.api] Off-market memory trim check error: {e_mem}")
                return

            # 1. Warm core index benchmarks & top liquid F&O index constituents only (scope-respecting)
            warm_syms = [
                "NSE:NIFTY 50",
                "NSE:NIFTY BANK",
                "NSE:INDIA VIX",
                "BSE:SENSEX",
                "NSE:RELIANCE",
                "NSE:HDFCBANK",
                "NSE:ICICIBANK",
                "NSE:INFY",
                "NSE:TCS",
            ]
            try:
                # Prefer WebSocket cache first; only fall back to REST if cache is cold
                ws_quotes = get_quote(warm_syms, ws_only=True) or {}
                if len(ws_quotes) < 3:
                    get_quote(warm_syms)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
            # 2. Warm OHLCV for benchmark indices & front-month Index Futures 5m bars in MarketMatrix
            try:
                get_ohlcv("NIFTY", days=500)
                get_ohlcv("BANKNIFTY", days=500)
                from engine.index_flow_proxy import resolve_front_month_index_future
                from engine.market_matrix import get_market_matrix

                _mm_warm = get_market_matrix()
                for _idx in (
                    "NIFTY",
                    "BANKNIFTY",
                    "SENSEX",
                    "MIDCPNIFTY",
                    "FINNIFTY",
                    "NIFTYNXT50",
                ):
                    _fut = resolve_front_month_index_future(_idx)
                    if _fut and len(_mm_warm.get_candles_df(_fut, timeframe="5m", limit=10)) < 5:
                        _fut_5m = get_ohlcv(_fut, interval="5m", days=2, include_live_candle=True)
                        if _fut_5m is not None and len(_fut_5m) >= 2:
                            _mm_warm.seed_candles(_fut, "5m", _fut_5m)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
            # 3. Warm sector rotation matrix & directional constituents
            try:
                from analysis.sector_rotation import get_directional_sector_constituents

                get_sector_rrg_matrix(use_cache=True)
                get_directional_sector_constituents()
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
            # 4. Pre-warm Universe Depth Radar snapshot (OptionsChainManager already manages chain loop)
            try:
                from market.universe_depth_radar import get_universe_depth_radar_snapshot

                seg_target = "FNO" if policy.fno_only else "ALL"
                get_universe_depth_radar_snapshot(segment=seg_target, limit=80, allow_rest=False)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
            # 5. Check memory headroom and trim in-memory caches if approaching limits
            try:
                from engine.memory_guard import trim_memory_if_needed

                trim_memory_if_needed()
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
            # 6. Pre-warm preflight report & Phase 6 graduation module imports so OpsDeck polls never pay cold latency
            if force_boot:
                try:
                    from engine.graduation_gate import evaluate_live_graduation_scorecard
                    from engine.preflight import run_preflight

                    run_preflight(verbose=False, stale_ok=False)
                    evaluate_live_graduation_scorecard(min_shadow_trades=30)
                except Exception as e_warm_ops:
                    logger.debug(f"[web.api] Ops pre-warm skipped: {e_warm_ops}")
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    try:
        # Stagger initial cache warmer past live streams and pre-market sync to prevent boot burst
        await asyncio.sleep(25)
        await asyncio.to_thread(_warm_sync, True)

        _tick = 0
        while True:
            await asyncio.sleep(60)
            _tick += 1
            # Lightweight 60s memory trim + large-WAL checkpoint check
            try:
                from engine.memory_guard import trim_memory_if_needed

                await asyncio.to_thread(trim_memory_if_needed, False)
            except Exception as e_mem:
                logger.debug(f"[web.api] Periodic memory trim check note: {e_mem}")
            if _tick % 5 == 0:
                await asyncio.to_thread(_warm_sync, False)
                # Checkpoint eod_bars.db WAL if idle log exceeds 64 MB
                try:
                    from engine.db_pool import open_sqlite_connection
                    from engine.eod_store import _get_db_path as _get_eod_db_path

                    _eod_db = _get_eod_db_path()
                    _wal = Path(f"{_eod_db}-wal")
                    if _wal.exists() and _wal.stat().st_size > 67_108_864:

                        def _ckpt():
                            _c = open_sqlite_connection(_eod_db, timeout_sec=5.0)
                            try:
                                _c.execute("PRAGMA wal_checkpoint(PASSIVE)")
                            finally:
                                _c.close()

                        await asyncio.to_thread(_ckpt)
                except Exception as e_wal:
                    logger.debug(f"[web.api] Periodic WAL checkpoint note: {e_wal}")
    except asyncio.CancelledError as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")


async def _background_maintenance_scheduler():
    """Runs storage maintenance shortly after boot, then every 6 hours.

    The first pass must not wait the full period: with frequent restarts a
    sleep-first loop would never execute retention or compaction at all.
    """
    delay_s = 60.0
    while True:
        try:
            await asyncio.sleep(delay_s)
            delay_s = 21600.0  # 6 hours between subsequent passes
            from engine.maintenance import run_maintenance_purge

            await asyncio.to_thread(run_maintenance_purge)
        except asyncio.CancelledError:
            break
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")


async def _background_code_staleness_sentinel():
    """
    Background sentinel monitoring in-memory code provenance against disk files.
    Runs every 30s. If code on disk changes after boot, logs prominent warning
    and publishes a 'code_stale' event to connected clients over SSE.
    """
    from engine.code_provenance import get_code_provenance
    from web.sse import event_bus
    import time as _time

    await asyncio.sleep(15)  # Initial grace window after boot
    last_reported_stale = False

    while True:
        try:
            await asyncio.sleep(300)  # Checked every 5 minutes (low-overhead background advisory)
            prov = await asyncio.to_thread(get_code_provenance, force_refresh=True)
            if prov.is_stale_in_memory:
                if not last_reported_stale:
                    sample_path = prov.stale_files[0]["path"] if prov.stale_files else "unknown"
                    logger.warning(
                        f"[CodeStalenessSentinel] 🚨 RUNTIME BYTECODE STALE: "
                        f"{prov.stale_files_count} file(s) modified on disk since boot! "
                        f"Earliest modification: {prov.staleness_latency_seconds}s ago. "
                        f"Latest file: {sample_path}. Server restart/reload recommended."
                    )
                    last_reported_stale = True
                event_bus.publish_sync(
                    "system",
                    {
                        "type": "code_stale",
                        "provenance": prov.to_dict(),
                        "ts": _time.time(),
                    },
                )
            else:
                last_reported_stale = False
        except asyncio.CancelledError:
            break
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Code staleness sentinel exception: {e_suppressed}")


async def _background_broker_health_sentinel():
    """
    Background sentinel monitoring configured headless broker connectivity and circuit breaker recovery.
    Runs every 60s.
    - If a headless broker (e.g. Fyers) is configured but unauthenticated, attempts automatic session restoration
      as soon as rate-limit / OTP backoff elapses.
    - If the Fyers circuit breaker has transitioned to HALF_OPEN, actively dispatches a lightweight live probe
      (funds check) to verify gateway connectivity and reset the circuit to CLOSED.
    """
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker, CircuitState
    from brokers.session import get_registered_brokers

    await asyncio.sleep(45)  # Grace window after boot
    while True:
        try:
            await asyncio.sleep(60)
            cb = get_fyers_circuit_breaker()
            fyers_brk = get_registered_brokers().get("fyers")
            is_fyers_auth = bool(fyers_brk and fyers_brk.is_authenticated())

            # 1. Headless auto-restore when unauthenticated and backoff elapsed
            if _has_fyers() and not is_fyers_auth:
                try:
                    from brokers.fyers import _get_auth_backoff_remaining

                    if _get_auth_backoff_remaining() == 0:
                        logger.info(
                            "[BrokerHealthSentinel] Fyers unauthenticated with backoff cleared; attempting auto-restore..."
                        )
                        await asyncio.to_thread(_auto_restore_brokers_sync)
                except Exception as e_restore:
                    logger.debug(f"[BrokerHealthSentinel] Auto-restore attempt note: {e_restore}")

            # 2. Active probe if circuit breaker is HALF_OPEN and broker authenticated
            if cb.state == CircuitState.HALF_OPEN and fyers_brk and fyers_brk.is_authenticated():
                try:
                    await asyncio.to_thread(fyers_brk.get_funds, bypass_cache=True)
                    logger.info(
                        "[BrokerHealthSentinel] Proactive probe succeeded; circuit breaker returned to CLOSED"
                    )
                except Exception as e_probe:
                    logger.warning(f"[BrokerHealthSentinel] Proactive probe failed: {e_probe}")
        except asyncio.CancelledError:
            break
        except Exception as e_suppressed:
            logger.debug(f"[BrokerHealthSentinel] Sentinel loop note: {e_suppressed}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup and shutdown events."""
    # Windows OS Priority: keep normal scheduling unless CHANAKYA_LOW_PRIORITY=1 is explicitly opted in,
    # and expand asyncio's default ThreadPoolExecutor so slow background syncs do not starve API routes.
    if sys.platform == "win32" and os.environ.get("CHANAKYA_LOW_PRIORITY") == "1":
        try:
            import ctypes

            ctypes.windll.kernel32.SetPriorityClass(
                ctypes.windll.kernel32.GetCurrentProcess(),
                0x00004000,  # BELOW_NORMAL_PRIORITY_CLASS
            )
            logger.info(
                "[web.api] Background process priority set to BELOW_NORMAL (CHANAKYA_LOW_PRIORITY=1)"
            )
        except Exception as e_pri:
            logger.debug(f"[web.api] Priority class configuration note: {e_pri}")
    try:
        from concurrent.futures import ThreadPoolExecutor

        loop = asyncio.get_running_loop()
        loop.set_default_executor(
            ThreadPoolExecutor(
                max_workers=min(32, max(16, (os.cpu_count() or 4) * 4)),
                thread_name_prefix="chanakya-bg",
            )
        )
        try:
            import anyio

            limiter = anyio.to_thread.current_default_thread_limiter()
            if getattr(limiter, "total_tokens", 0) < 64:
                limiter.total_tokens = 64
        except Exception as e_anyio:
            logger.debug(f"[web.api] AnyIO thread limiter tuning note: {e_anyio}")
        if sys.platform == "win32":
            _prev_loop_exc_handler = loop.get_exception_handler()

            def _win_proactor_exception_handler(
                target_loop: asyncio.AbstractEventLoop, context: dict[str, Any]
            ) -> None:
                exc = context.get("exception")
                msg_ctx = str(context.get("message") or "")
                handle_str = str(context.get("handle") or "")
                if (
                    isinstance(exc, (ConnectionResetError, ConnectionAbortedError))
                    or getattr(exc, "winerror", None) in (10053, 10054)
                ) and (
                    "_ProactorBasePipeTransport._call_connection_lost" in msg_ctx
                    or "_ProactorBasePipeTransport._call_connection_lost" in handle_str
                ):
                    logger.debug(
                        f"[web.api] Suppressed Windows Proactor client-disconnect socket reset: {exc}"
                    )
                    return
                if _prev_loop_exc_handler is not None:
                    _prev_loop_exc_handler(target_loop, context)
                else:
                    target_loop.default_exception_handler(context)

            loop.set_exception_handler(_win_proactor_exception_handler)
    except Exception as e_exec:
        logger.debug(f"[web.api] Custom executor setup note: {e_exec}")
    if os.environ.get("DEPLOY_MODE", "") not in ("", "desktop", "local", "test"):
        get_csrf_secret()

    try:
        from config.paths import assert_single_data_root

        _dr_report = assert_single_data_root(raise_on_shadow=False)
        if not _dr_report["ok"]:
            logger.critical(
                "[web.api] DATA_ROOT integrity warning: shadow operational DBs detected outside %s: %s",
                _dr_report["canonical_root"],
                [s["path"] for s in _dr_report["shadows"]],
            )
    except Exception as _dr_exc:
        logger.debug(f"[web.api] DATA_ROOT check note: {_dr_exc}")

    init_auth_db()
    broker_restore_task = asyncio.create_task(_auto_restore_brokers())

    # Record main event loop for threadsafe SSE publishing
    from web.sse import event_bus

    event_bus._main_loop = asyncio.get_running_loop()

    # Start the continuous real-time market ticker stream engine (3s loop)
    from market.ticker_stream import ticker_stream

    ticker_stream.start(poll_interval_seconds=3.0)

    # Start the 24x7 real-time crypto stream engine only when BALANCED policy or explicit opt-in is active
    try:
        from config.discovery_policy import get_discovery_policy
        from market.crypto_stream import crypto_stream

        _policy = get_discovery_policy()
        if (
            os.environ.get("ENABLE_CRYPTO_STREAM", "").strip() == "1"
            or _policy.profile == "BALANCED"
        ):
            crypto_stream.start()
        else:
            logger.info(
                "FILTERED_BY_FOCUS crypto stream skipped under discovery_profile=%s",
                _policy.profile,
            )
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    # Start the autonomous real-time auto alert engine (45s loop)
    try:
        from engine.auto_alert_engine import auto_alert_engine

        auto_alert_engine.start_polling(interval_seconds=45)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    # Synchronize Windows Modern Standby sleep guard & priority with active market hours
    if (
        os.environ.get("CHANAKYA_TESTING") != "1"
        and os.environ.get("DEPLOY_MODE", "") != "test"
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        try:
            from engine.host_sentinel import host_sentinel

            host_sentinel.sync_market_hours_sleep_guard()
        except Exception as e_sentinel:
            logger.debug(f"[web.api] Host sentinel startup sync note: {e_sentinel}")

    # Start the centralized Options Chain Manager (single authority background refresher)
    try:
        from market.oc_manager import get_oc_manager

        get_oc_manager().start()
    except Exception as e_oc:
        logger.warning(f"[lifespan] Failed starting OptionsChainManager: {e_oc}")

    warmer_task = asyncio.create_task(_background_cache_warmer())
    maintenance_task = asyncio.create_task(_background_maintenance_scheduler())
    staleness_task = asyncio.create_task(_background_code_staleness_sentinel())
    broker_health_task = asyncio.create_task(_background_broker_health_sentinel())

    # Start the autonomous periodic data synchronization engine
    try:
        from engine.data_sync_scheduler import data_sync_scheduler

        data_sync_scheduler.start()
    except Exception as e_sync:
        logger.warning(f"[lifespan] Failed starting data sync scheduler: {e_sync}")

    # Start the transactional outbox worker for reliable alert delivery
    try:
        from engine.outbox_worker import get_outbox_worker

        get_outbox_worker().start(poll_interval=2.0)
    except Exception as e_outbox:
        logger.warning(f"[lifespan] Failed starting OutboxWorker: {e_outbox}")

    # Start the execution recovery worker for stuck/ambiguous orders
    try:
        from engine.recovery_worker import start_recovery_worker

        start_recovery_worker(interval_seconds=30.0)
    except Exception as e_rec:
        logger.warning(f"[lifespan] Failed starting RecoveryWorker: {e_rec}")

    # Bootstrap MarketMatrix intraday indicators for key index symbols (non-blocking background threads)
    try:
        from engine.indicator_snapshot import bootstrap_all_index_symbols

        bootstrap_all_index_symbols()
    except Exception as e_bs:
        logger.warning(f"[lifespan] Failed starting indicator bootstrap: {e_bs}")

    # Start MarketEventBus drainer & seed initial queue-age telemetry samples so RED health reports live queue status at boot
    try:
        from config.runtime_profile import is_headless_desk_mode
        from market.event_bus import get_market_event_bus
        from market.websocket import ws_manager

        if is_headless_desk_mode():
            logger.info(
                "[lifespan] HEADLESS_DESK_MODE=1 active (low-memory FastAPI + browser desk)"
            )
        _mbus = get_market_event_bus()
        _mbus.start()
        _mbus.emit_queue_telemetry(force=True)
        ws_manager.emit_queue_telemetry(force=True)
    except Exception as e_qt:
        logger.debug(f"[lifespan] Initial queue telemetry emission skipped: {e_qt}")

    yield
    if not broker_restore_task.done():
        broker_restore_task.cancel()
    warmer_task.cancel()
    maintenance_task.cancel()
    staleness_task.cancel()
    broker_health_task.cancel()
    try:
        from market.event_bus import get_market_event_bus

        get_market_event_bus().stop()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] MarketEventBus stop skipped: {e_suppressed}")
    try:
        from engine.recovery_worker import stop_recovery_worker

        stop_recovery_worker()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from engine.outbox_worker import get_outbox_worker

        get_outbox_worker().stop()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    if _price_poll_task is not None and not _price_poll_task.done():
        _price_poll_task.cancel()
    try:
        from engine.data_sync_scheduler import data_sync_scheduler

        data_sync_scheduler.stop()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from engine.auto_alert_engine import auto_alert_engine

        auto_alert_engine.stop_polling()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from engine.host_sentinel import host_sentinel

        host_sentinel.allow_sleep()
    except Exception as e_sentinel:
        logger.debug(f"[web.api] Host sentinel shutdown note: {e_sentinel}")
    try:
        ticker_stream.stop(timeout=1.5)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from market.crypto_stream import crypto_stream

        crypto_stream.stop(timeout=1.5)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from market.tick_store import tick_archive

        tick_archive.stop(timeout=1.5)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from brokers.session import close_all_brokers

        close_all_brokers()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from engine.search import analysis_search

        analysis_search.close()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from market.http_pool import close_http_pools

        close_http_pools()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from engine.analysis_cache import analysis_cache

        analysis_cache.close()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from market.instrument_master import close_db

        close_db()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from market.oc_manager import get_oc_manager

        get_oc_manager().stop()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from market.fyers_rate_gate import get_fyers_rate_gate

        get_fyers_rate_gate().flush_quota()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from engine.order_lifecycle import close_orders_db

        close_orders_db()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] close_orders_db error suppressed: {e_suppressed}")


_deploy_mode = os.environ.get("DEPLOY_MODE", "")
_is_hosted = _deploy_mode not in ("", "desktop", "local", "test")

app = FastAPI(
    title="ChanakyaTrade",
    docs_url=None if _is_hosted else "/docs",
    redoc_url=None if _is_hosted else "/redoc",
    openapi_url=None if _is_hosted else "/openapi.json",
    lifespan=lifespan,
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


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-CSRF-Token"],
)

# ── GZip compression (50-80% bandwidth reduction on JSON payloads) ────────────
from fastapi.middleware.gzip import GZipMiddleware

app.add_middleware(GZipMiddleware, minimum_size=1024)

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
    except Exception as exc:
        err_msg = str(exc)
        # Starlette BaseHTTPMiddleware limitation: when a client disconnects, times out,
        # or cancels a request before a response starts sending, the underlying anyio stream
        # closes, causing BaseHTTPMiddleware to raise RuntimeError("No response returned.").
        # This is a normal transport disconnect / client cancellation, NOT an unhandled application failure.
        is_disconnect = (
            isinstance(exc, RuntimeError) and "No response returned" in err_msg
        ) or isinstance(exc, asyncio.CancelledError)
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
    is_public = (
        path.startswith("/auth/")
        or path in ("/health", "/health/live", "/health/ready")
        or (path == "/api/mode" and method == "GET")
        or (path == "/api/csrf-token" and method == "GET")
        or (path == "/api/onboarding/status" and method == "GET")
        or (
            path.startswith("/api/onboarding/")
            and os.environ.get("DEPLOY_MODE", "") in ("", "desktop", "local", "test")
        )
        or path.startswith("/.well-known/")
        or path.startswith("/fyers/")  # OAuth callbacks
        or path.startswith("/zerodha/")  # OAuth callbacks
        or path.startswith("/groww/")
        or path.startswith("/upstox/")
        or path.startswith("/angelone/")
        or path.startswith("/shoonya/")
        or path.startswith("/mstock/")
        or not (
            path.startswith("/api/")
            or path.startswith("/skills/")
            or path.startswith("/stream/")
            or path.startswith("/ws/")
        )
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


# ── OpenClaw Skills ───────────────────────────────────────────

from web.skills import router as _skills_router
from web.openclaw import MANIFEST as _MANIFEST
from fastapi import Request
from fastapi.exceptions import HTTPException as _HTTPException
import copy


def _require_localhost(request: _Request) -> None:
    """Raise 403 if the request does not come from localhost."""
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise _HTTPException(
            status_code=403,
            detail="This endpoint is only accessible from localhost.",
        )


app.include_router(_skills_router)
from web.routers import alerts_router, market_router, orders_router, crypto_router
from web.mcp import mcp_router

app.include_router(alerts_router)
app.include_router(market_router)
app.include_router(orders_router)
app.include_router(crypto_router)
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


def _auto_restore_brokers_sync() -> None:
    """
    Synchronous worker executed in a background thread via asyncio.to_thread.
    Prevents blocking the main FastAPI/Uvicorn event loop during broker token
    validation, headless logins, and WebSocket initializations.
    """
    import logging
    from brokers.session import register_broker

    # Fyers
    if _has_fyers():
        try:
            from brokers.fyers import FyersAPI, TOKEN_FILE as _FT

            has_headless = bool(
                _env("FYERS_FY_ID") and _env("FYERS_TOTP_SECRET") and _env("FYERS_PIN")
            )
            if _FT.exists() or has_headless:
                b = FyersAPI(
                    _env("FYERS_APP_ID"),
                    _env("FYERS_SECRET_KEY"),
                    fy_id=_env("FYERS_FY_ID"),
                    totp_secret=_env("FYERS_TOTP_SECRET"),
                    pin=_env("FYERS_PIN"),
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
                    logging.info(
                        "[startup] Fyers session restored as primary (role: both) & WebSocket started"
                    )
        except Exception as exc:
            logging.warning("[startup] Could not restore Fyers: %s", exc)

    # Zerodha
    if _has_zerodha():
        try:
            from brokers.zerodha import ZerodhaAPI, TOKEN_FILE as _ZT

            if _ZT.exists():
                b = ZerodhaAPI(_env("KITE_API_KEY"), _env("KITE_API_SECRET"))
                if b.is_authenticated():
                    register_broker("zerodha", b)
                    logging.info("[startup] Zerodha session restored")
        except Exception as exc:
            logging.warning("[startup] Could not restore Zerodha: %s", exc)

    # Groww
    if _has_groww():
        try:
            from brokers.groww import GrowwAPI, TOKEN_FILE as _GT

            if _GT.exists():
                b = GrowwAPI(_env("GROWW_CLIENT_ID"), _env("GROWW_CLIENT_SECRET"))
                if b.is_authenticated():
                    register_broker("groww", b)
                    logging.info("[startup] Groww session restored")
        except Exception as exc:
            logging.warning("[startup] Could not restore Groww: %s", exc)

    # Angel One
    if _has_angelone():
        try:
            from brokers.angelone import AngelOneAPI, TOKEN_FILE as _AT

            if _AT.exists():
                b = AngelOneAPI(
                    api_key=_env("ANGEL_API_KEY"),
                    client_code=_env("ANGEL_CLIENT_CODE"),
                    password=_env("ANGEL_PASSWORD"),
                    totp_secret=_env("ANGEL_TOTP_SECRET"),
                )
                if b.is_authenticated():
                    register_broker("angelone", b)
                    logging.info("[startup] Angel One session restored")
        except Exception as exc:
            logging.warning("[startup] Could not restore Angel One: %s", exc)

    # Upstox
    if _has_upstox():
        try:
            from brokers.upstox import UpstoxAPI, TOKEN_FILE as _UT

            if _UT.exists():
                b = UpstoxAPI(_env("UPSTOX_API_KEY"), _env("UPSTOX_API_SECRET"))
                if b.is_authenticated():
                    register_broker("upstox", b)
                    logging.info("[startup] Upstox session restored")
        except Exception as exc:
            logging.warning("[startup] Could not restore Upstox: %s", exc)

    # Shoonya / Finvasia
    if _has_shoonya():
        try:
            from brokers.shoonya import ShoonyaAPI, TOKEN_FILE as _ST

            if _ST.exists():
                b = ShoonyaAPI()
                if b.is_authenticated():
                    register_broker("shoonya", b)
                    logging.info("[startup] Shoonya session restored")
        except Exception as exc:
            logging.warning("[startup] Could not restore Shoonya: %s", exc)

    # m.Stock (Mirae Asset) - Disabled unless ENABLE_MSTOCK=1
    if os.environ.get("ENABLE_MSTOCK", "0") == "1" and _has_mstock():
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
                logging.info("[startup] m.Stock session active & registered")
        except Exception as exc:
            logging.warning("[startup] Could not restore m.Stock: %s", exc)

    # Kotak Neo
    if _has_kotak():
        try:
            from brokers.kotak import KotakNeoAPI, TOKEN_FILE as _KT

            if _KT.exists():
                b = KotakNeoAPI()
                if b.is_authenticated():
                    register_broker("kotak", b)
                    try:
                        from brokers.session import _start_websocket

                        _start_websocket(b)
                    except Exception as e_suppressed:
                        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
                    logging.info("[startup] Kotak Neo session active & registered")
        except Exception as exc:
            logging.warning("[startup] Could not restore Kotak Neo: %s", exc)

    # Flattrade (Pi Connect)
    if _has_flattrade():
        try:
            from brokers.flattrade import FlattradeAPI

            b = FlattradeAPI()
            if (
                not b.is_authenticated()
                and b._password
                and b._totp_secret
                and b._api_key
                and b._api_secret
            ):
                try:
                    b.complete_login()
                except Exception as e_login:
                    logging.warning("[startup] Flattrade headless auto-login failed: %s", e_login)

            if b.is_authenticated():
                register_broker("flattrade", b)
                try:
                    from brokers.session import _start_websocket

                    _start_websocket(b)
                except Exception as e_suppressed:
                    logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
                logging.info("[startup] Flattrade session active & registered")
        except Exception as exc:
            logging.warning("[startup] Could not restore Flattrade: %s", exc)


async def _auto_restore_brokers() -> None:
    """Non-blocking async dispatcher offloading broker restore to a worker thread."""
    await asyncio.to_thread(_auto_restore_brokers_sync)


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

    cid = request.headers.get("X-Correlation-ID") or new_correlation_id("req")
    request.state.correlation_id = cid
    get_registry().register_correlation_id(cid)
    set_correlation_context(correlation_id=cid)

    try:
        response = await call_next(request)
        response.headers["X-Correlation-ID"] = cid
        return response
    finally:
        clear_correlation_context()


# ── P3-A: Health Probes ──────────────────────────────────────────────────────


@app.get("/health", tags=["System"])
async def health():
    """
    Health check for the Electron desktop app sidecar.

    Returns 200 if the process is alive. Use /health/live and /health/ready
    for more detailed Kubernetes-compatible liveness and readiness probes.
    """
    from engine.observability import get_registry

    return get_registry().get_liveness()


@app.get("/health/live", tags=["System"])
async def health_liveness():
    """
    P3-A Liveness probe: Is the process alive?
    Returns 200 if alive, 503 if not (for load-balancer/Kubernetes).
    """
    from engine.observability import get_registry

    result = get_registry().get_liveness()
    return JSONResponse(result, status_code=200)


@app.get("/health/ready", tags=["System"])
async def health_readiness():
    """
    P3-A Readiness probe: Is the service ready to serve traffic?
    Checks provider health. Returns 200 if ready, 503 if not.
    """
    from engine.observability import get_registry

    result = get_registry().get_readiness()
    status_code = 200 if result.get("status") == "ready" else 503
    return JSONResponse(result, status_code=status_code)


@app.get("/api/telemetry/health", tags=["System"])
async def telemetry_health():
    """
    Comprehensive institutional telemetry snapshot:
      - Memory Guard resource consumption and system RAM pressure
      - In-memory quote cache depth & TTL metrics
      - Streaming WebSocket connection statuses (NSE, BSE, Binance Crypto)
      - Active broker data and execution assignments
      - Trading mode and safety gate status
    """
    from engine.memory_guard import get_memory_status
    from market.quotes import _QUOTE_CACHE, _quote_cache_lock
    from brokers.session import get_data_broker_key, get_execution_broker_key
    from engine.modes import get_trading_mode

    mem_status = get_memory_status().to_dict()

    with _quote_cache_lock:
        cache_size = len(_QUOTE_CACHE)

    crypto_connected = False
    try:
        from market.crypto_stream import crypto_stream

        crypto_connected = bool(crypto_stream.is_connected)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    mstock_ws_connected = False
    if _has_mstock():
        try:
            from market.mstock_websocket import get_mstock_websocket

            ws = get_mstock_websocket()
            mstock_ws_connected = bool(ws and ws.is_connected)
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    fyers_ws_connected = False
    try:
        from market.websocket import ws_manager

        fyers_ws_connected = bool(ws_manager.connected)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    mode_info = get_trading_mode()
    llm_cache = {}
    try:
        from agent.token_efficiency import get_cache_telemetry_summary

        llm_cache = get_cache_telemetry_summary()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] LLM cache telemetry skipped: {e_suppressed}")

    return JSONResponse(
        {
            "status": "HEALTHY",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "memory": mem_status,
            "quotes": {
                "cache_entries": cache_size,
                "cache_ttl_seconds": 3.0,
            },
            "streams": {
                "binance_crypto_connected": crypto_connected,
                "mstock_ws_connected": mstock_ws_connected,
                "fyers_ws_connected": fyers_ws_connected,
            },
            "brokers": {
                "data": get_data_broker_key(),
                "execution": get_execution_broker_key(),
            },
            "trading_mode": {
                "mode": mode_info.mode.name,
                "is_live_allowed": mode_info.is_execute,
                "description": mode_info.description,
            },
            "llm_cache": llm_cache,
        }
    )


@app.get("/api/diagnostics/fyers-budget", tags=["System"])
async def api_fyers_budget():
    """
    Real-time Fyers API budget governor, rate gate telemetry, and circuit breaker status.
    Offloaded to thread pool to preserve async event loop responsiveness per AGENTS.md Rule 24.
    """

    def _collect():
        from market.fyers_rate_gate import get_fyers_rate_gate
        from market.fyers_circuit_breaker import get_fyers_circuit_breaker
        from market.ws_subscription_manager import get_ws_subscription_manager
        from market.vwap_session_cache import get_vwap_session_cache

        rate_diag = get_fyers_rate_gate().get_diagnostics()
        cb_diag = get_fyers_circuit_breaker().get_diagnostics()
        ws_mgr = get_ws_subscription_manager()
        all_subs = ws_mgr.get_all_desired_subscriptions()

        vwap_cache = get_vwap_session_cache()
        cached_vwap_count = vwap_cache.get_cached_count()

        ws_diag = ws_mgr.get_diagnostics()

        return {
            "status": "HEALTHY" if not cb_diag["is_tripped"] else "DEGRADED",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "rate_gate": rate_diag,
            "circuit_breaker": cb_diag,
            "websocket_subscriptions": {
                "total_count": len(all_subs),
                "max_limit": ws_mgr._max_subscriptions,
                "core_count": ws_diag.get("core_count", 0),
                "dynamic_count": ws_diag.get("dynamic_count", 0),
                "utilization_pct": ws_diag.get("utilization_pct", 0.0),
                "anchored_spots": ws_diag.get("anchored_spots", {}),
                "symbols": all_subs,
            },
            "vwap_session_cache": {
                "cached_symbols_count": cached_vwap_count,
            },
        }

    data = await asyncio.to_thread(_collect)
    return JSONResponse(data)


@app.post("/api/diagnostics/fyers-recalibrate", tags=["System"])
async def api_fyers_recalibrate(plan: str = "PRIME", reset_exhaustion: bool = True):
    """
    Recalibrate Fyers rate gate and circuit breaker to PRIME (500k req/day) or STANDARD (5k req/day).
    Optionally clears existing daily exhaustion to immediately resume full live market queries.
    """

    def _do():
        from market.fyers_rate_gate import get_fyers_rate_gate
        from market.fyers_circuit_breaker import get_fyers_circuit_breaker

        gate = get_fyers_rate_gate()
        gate.recalibrate(plan=plan)
        if reset_exhaustion:
            gate.reset_daily_quota(requests=0)
            get_fyers_circuit_breaker().reset()
        try:
            from market.ws_subscription_manager import get_ws_subscription_manager

            get_ws_subscription_manager().recalibrate_capacity()
        except Exception as exc_wsm:
            logger.debug(f"[FyersRecalibrate] WS capacity sync skipped: {exc_wsm}")

        return {
            "status": "SUCCESS",
            "plan": gate.plan,
            "max_per_sec": gate._max_per_sec,
            "max_per_min": gate._max_per_min,
            "max_per_day": gate._max_per_day,
            "quotes_chunk_size": gate.quotes_chunk_size,
            "data_socket_symbols": gate.data_socket_symbols,
            "tbt_socket_symbols": gate.tbt_socket_symbols,
            "circuit_breaker_state": get_fyers_circuit_breaker().state.value,
        }

    res = await asyncio.to_thread(_do)
    return JSONResponse(res)


@app.post("/api/market/subscriptions/cleanse", tags=["Market"])
async def api_market_subscriptions_cleanse():
    """
    Sanitize WebSocket subscription registry and RAM tick cache.
    Evicts expired F&O options and futures contracts, cleanses stale ticks (>24h),
    and synchronizes persistent subscription registry to disk.
    """

    def _do():
        from market.ws_subscription_manager import get_ws_subscription_manager
        from market.websocket import ws_manager

        sub_mgr = get_ws_subscription_manager()
        purged_contracts = sub_mgr.cleanse_expired_derivatives(ws_client=ws_manager)
        purged_stale_ticks = ws_manager.cleanse_stale_ticks()
        diag = sub_mgr.get_diagnostics()

        return {
            "status": "SUCCESS",
            "purged_contracts_count": len(purged_contracts),
            "purged_contracts": purged_contracts,
            "purged_stale_ticks_count": purged_stale_ticks,
            "current_total_subscribed": diag["total_subscribed"],
            "utilization_pct": diag["utilization_pct"],
        }

    res = await asyncio.to_thread(_do)
    return JSONResponse(res)


@app.post("/api/market/subscriptions/revolve", tags=["Market"])
async def api_market_subscriptions_revolve(drift_pct: float = 1.0):
    """
    Revolve active Index Options grid around current spot levels.
    Detects underlying spot movement (NIFTY, BANKNIFTY, SENSEX, FINNIFTY, MIDCPNIFTY),
    subscribes new ATM strikes on spot drift >= drift_pct, and purges expired contracts.
    """

    def _do():
        from market.ws_subscription_manager import get_ws_subscription_manager
        from market.websocket import ws_manager

        sub_mgr = get_ws_subscription_manager()
        result = sub_mgr.revolve_active_derivatives(
            ws_client=ws_manager, drift_pct_threshold=drift_pct
        )
        return {
            "status": "SUCCESS",
            **result,
        }

    res = await asyncio.to_thread(_do)
    return JSONResponse(res)


@app.get("/api/market/dynamics", tags=["Market"])
async def api_market_dynamics(symbol: Optional[str] = None):
    """
    Unified Market Dynamics & Context-Adaptive Calibration Telemetry API.
    Returns:
      - Current Intraday Session Phase (IST timeline)
      - Volatility Regime (India VIX tier)
      - Active Governor Telemetry & Cache status
      - Dynamic Calibration for a requested symbol (defaults to NIFTY)
    """

    def _do():
        from engine.market_dynamics_governor import get_market_dynamics_governor

        gov = get_market_dynamics_governor()
        diag = gov.get_diagnostics()
        target_sym = symbol or "NIFTY"
        calib = gov.get_calibration(target_sym)
        return {
            **diag,
            "target_symbol": target_sym,
            "calibration": calib.to_dict(),
        }

    res = await asyncio.to_thread(_do)
    return JSONResponse(res)


# ── P0-B: Canonical Mode Endpoint ────────────────────────────────────────────


@app.get("/api/mode", tags=["System"])
async def api_mode():
    """
    Server-authoritative operating mode.

    Returns the current TradingMode normalised to the canonical UI enum so that
    ModeBanner.jsx (which only understands PAPER | DEMO | LIVE) always receives
    a value it can display correctly.

    Mapping:
        OBSERVE   → DEMO   (read-only; no data mutations)
        SIMULATE  → PAPER  (paper trading sandbox; default)
        EXECUTE   → LIVE   (real broker execution; real risk)

    The raw backend_mode is also returned for diagnostics.
    """
    from engine.modes import get_trading_mode
    from config.discovery_policy import get_discovery_policy

    mode_info = get_trading_mode()
    _UI_MODE_MAP = {
        "OBSERVE": "DEMO",
        "SIMULATE": "PAPER",
        "EXECUTE": "LIVE",
    }
    try:
        ui_mode = _UI_MODE_MAP[mode_info.mode.value]
    except KeyError as exc:
        raise RuntimeError(
            f"Unsupported backend trading mode '{mode_info.mode.value}'. Refusing to mislabel it as PAPER."
        ) from exc
    return JSONResponse(
        {
            "mode": ui_mode,
            "backend_mode": mode_info.mode.value,
            "allowed_modes": list(_UI_MODE_MAP.values()),
            "description": mode_info.description,
            "discovery_policy": get_discovery_policy().to_dict(),
        }
    )


@app.post("/api/mode", tags=["System"])
async def set_mode(payload: dict[str, Any]):
    """
    Sets the server-authoritative trading mode dynamically.
    Normalises UI modes (DEMO -> OBSERVE, PAPER -> SIMULATE, LIVE -> EXECUTE).
    Enforces AGENTS.md Invariant 6 (LIVE mode gated by ALLOW_LIVE_TRADING=1).
    """
    from engine.modes import get_trading_mode
    from web.sse import event_bus

    raw_mode = str(payload.get("mode") or "").strip().upper()
    _PARSE_MAP = {
        "DEMO": "OBSERVE",
        "OBSERVE": "OBSERVE",
        "PAPER": "SIMULATE",
        "SIMULATE": "SIMULATE",
        "LIVE": "EXECUTE",
        "EXECUTE": "EXECUTE",
    }
    if raw_mode not in _PARSE_MAP:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid mode '{raw_mode}'. Allowed: DEMO, PAPER, LIVE",
        )

    target_backend_mode = _PARSE_MAP[raw_mode]
    old_mode_info = get_trading_mode()
    if target_backend_mode == "EXECUTE":
        from engine.modes import assert_live_execution_allowed

        try:
            assert_live_execution_allowed()
        except PermissionError as e_live:
            raise HTTPException(
                status_code=403,
                detail=f"Switching to LIVE mode blocked: {e_live}",
            )

    os.environ["TRADING_MODE"] = target_backend_mode
    mode_info = get_trading_mode()
    _UI_MODE_MAP = {
        "OBSERVE": "DEMO",
        "SIMULATE": "PAPER",
        "EXECUTE": "LIVE",
    }
    ui_mode = _UI_MODE_MAP[mode_info.mode.value]

    try:
        from engine.security_audit import record_audit_event

        await asyncio.to_thread(
            record_audit_event,
            event_type="MODE_CHANGED",
            mode=target_backend_mode,
            details={
                "from": old_mode_info.mode.value,
                "to": target_backend_mode,
                "ui_mode": ui_mode,
            },
        )
    except Exception as e_audit:
        logger.debug(f"[web.api] Mode audit record non-fatal error: {e_audit}")

    try:
        await event_bus.broadcast(
            {
                "type": "mode_changed",
                "mode": ui_mode,
                "backend_mode": mode_info.mode.value,
            }
        )
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    from config.discovery_policy import get_discovery_policy

    return JSONResponse(
        {
            "status": "SUCCESS",
            "mode": ui_mode,
            "backend_mode": mode_info.mode.value,
            "description": mode_info.description,
            "discovery_policy": get_discovery_policy().to_dict(),
        }
    )


@app.post("/api/discovery-policy", tags=["System"])
async def api_set_discovery_policy(payload: dict[str, Any]):
    """Set discovery policy profile (INDEX_GG4_DESK, INDEX_SCREENER_DESK, FNO_ONLY, FNO_PRIORITY, BALANCED)."""
    from config.discovery_policy import set_discovery_policy

    profile = str(payload.get("profile") or payload.get("focus_mode") or "").strip().upper()
    try:
        policy = set_discovery_policy(profile)
        return JSONResponse({"status": "SUCCESS", "discovery_policy": policy.to_dict()})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/slo", tags=["Observability"])
async def get_slo_report(journey_id: str = None):
    """
    P3-A SLO Report: Compliance status for critical user journeys.

    Returns availability, p95/p99 latency, error budget consumption,
    and SLO breach flags for each instrumented journey.
    """
    from engine.observability import get_registry

    return get_registry().get_slo_report(journey_id=journey_id)


# ── System Diagnostics & Storage Maintenance ─────────────────────────────────


_DIAG_CACHE_LOCK = threading.Lock()
_TELEMETRY_RED_CACHE: dict[int, tuple[float, dict[str, Any]]] = {}
_GRADUATION_CACHE: dict[tuple[Optional[str], int], tuple[float, dict[str, Any]]] = {}
_HEALTH_HUB_CACHE: dict[tuple[bool, int, str, str], tuple[float, bytes]] = {}


@app.get("/api/diagnostics", tags=["Observability"])
async def get_system_diagnostics():
    """
    Comprehensive System Diagnostics & Health Report for ChanakyaTrade.
    Includes hardware memory metrics (8 GB RAM profile), dedicated 100 GB SSD storage breakdown,
    SQLite database health checks, preflight findings, and telemetry event statistics.
    """
    from engine.preflight import run_preflight
    from engine.memory_guard import get_memory_status
    from engine.maintenance import get_storage_breakdown
    from engine.telemetry import get_telemetry_summary

    def _gather_diagnostics() -> dict[str, Any]:
        preflight_rep = run_preflight(verbose=False, stale_ok=True)
        mem_status = get_memory_status(stale_ok=True)
        storage_bd = get_storage_breakdown(stale_ok=True)
        telem_summary = get_telemetry_summary()
        return {
            "status": "HEALTHY" if preflight_rep.healthy else "DEGRADED",
            "mode": preflight_rep.mode,
            "memory": mem_status.to_dict(),
            "storage": storage_bd.to_dict(),
            "telemetry": telem_summary,
            "preflight": preflight_rep.to_dict(),
        }

    return JSONResponse(await asyncio.to_thread(_gather_diagnostics))


from concurrent.futures import ThreadPoolExecutor as _HealthHubPool

_HEALTH_HUB_EXECUTOR = _HealthHubPool(max_workers=12, thread_name_prefix="health-hub")


@app.get("/api/system/graduation", tags=["Observability", "Operations"])
async def get_system_graduation_scorecard(
    account_id: Optional[str] = None,
    min_shadow_trades: int = 30,
):
    """Read-only Phase 6 Paper-to-Live Graduation Readiness Scorecard."""
    from engine.graduation_gate import evaluate_live_graduation_scorecard

    eff_acct = account_id.strip() if account_id and account_id.strip() else None
    eff_min = int(min_shadow_trades)
    cache_key = (eff_acct, eff_min)
    is_test = "PYTEST_CURRENT_TEST" in os.environ
    if not is_test:
        now_m = time.monotonic()
        with _DIAG_CACHE_LOCK:
            hit = _GRADUATION_CACHE.get(cache_key)
            if hit is not None and (now_m - hit[0]) < 5.0:
                return hit[1]

    res = await asyncio.to_thread(
        evaluate_live_graduation_scorecard,
        account_id=eff_acct,
        min_shadow_trades=eff_min,
    )
    payload = res.to_dict()
    if not is_test:
        with _DIAG_CACHE_LOCK:
            _GRADUATION_CACHE[cache_key] = (time.monotonic(), payload)
            if len(_GRADUATION_CACHE) > 32:
                _GRADUATION_CACHE.clear()
    return payload


@app.get("/api/system/telemetry-red", tags=["Observability", "Operations"])
async def get_system_telemetry_red(window_seconds: float = 900.0):
    """Read-only RED metrics, queue-age alerts, host memory pressure, RuntimeProfile & SLOs."""
    from config.runtime_profile import RuntimeProfile, get_memory_pressure_snapshot
    from engine.cusum_watchdog import get_cusum_watchdog
    from engine.observability import get_registry

    win_sec = float(window_seconds)
    cache_key = int(round(win_sec))
    is_test = "PYTEST_CURRENT_TEST" in os.environ
    if not is_test:
        now_m = time.monotonic()
        with _DIAG_CACHE_LOCK:
            hit = _TELEMETRY_RED_CACHE.get(cache_key)
            if hit is not None and (now_m - hit[0]) < 2.0:
                return hit[1]

    def _collect_red() -> dict[str, Any]:
        obs = get_registry()
        mem_snap = get_memory_pressure_snapshot()
        rp_summary = mem_snap.get("runtime_profile")
        if not isinstance(rp_summary, dict):
            rp_summary = RuntimeProfile.detect(mode="LIVE").to_summary_dict(
                process_rss_mb=mem_snap.get("process_rss_mb")
            )
        cusum_wd = get_cusum_watchdog()
        cusum_wd.ingest_execution_tco_logs(limit=100, min_interval_sec=0.0 if is_test else 15.0)
        return {
            "red": obs.get_red_metrics_report(window_seconds=win_sec),
            "slos": obs.get_slo_report(window_seconds=win_sec),
            "readiness": obs.get_readiness(),
            "memory_pressure": mem_snap,
            "runtime_profile": rp_summary,
            "cusum_drift": cusum_wd.get_status_report(),
        }

    payload = await asyncio.to_thread(_collect_red)
    if not is_test:
        with _DIAG_CACHE_LOCK:
            _TELEMETRY_RED_CACHE[cache_key] = (time.monotonic(), payload)
            if len(_TELEMETRY_RED_CACHE) > 16:
                _TELEMETRY_RED_CACHE.clear()
    return payload


@app.get("/api/system/health-hub", tags=["Observability", "Operations"])
async def get_system_health_hub(
    priority: Optional[str] = None,
    component: Optional[str] = None,
    limit: int = 100,
    since_boot: bool = False,
):
    """
    Unified Operations & Maintenance Health Hub (OpsDeck) API.
    Consolidates:
      - Multi-tier prioritized incidents (P0 Critical, P1 High, P2 Medium, P3 Info)
      - Fyers Circuit Breaker live state, cooldown countdown, and trip reasons
      - WebSocket Subscription Manager capacity & metrics (5,000 symbol limit)
      - Broker connectivity & authentication status
      - Data Provider freshness & SLO latency metrics
      - System vitals (Memory guard, SSD storage allocations)
      - Actionable engineering recommendations
    """
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker
    from market.ws_subscription_manager import get_ws_subscription_manager
    from engine.telemetry import (
        get_health_incidents_snapshot,
        get_telemetry_summary,
    )
    from engine.observability import get_registry
    from engine.memory_guard import get_memory_status
    from engine.maintenance import get_storage_breakdown

    from market.fyers_rate_gate import get_fyers_rate_gate
    from market.fyers_tbt_manager import fyers_tbt_manager
    from engine.code_provenance import get_code_provenance
    from starlette.responses import Response

    import functools
    import time

    is_test = "PYTEST_CURRENT_TEST" in os.environ
    hh_cache_key = (
        bool(since_boot),
        int(limit),
        (priority or "").strip().upper(),
        (component or "").strip().lower(),
    )
    if not is_test:
        now_m = time.monotonic()
        with _DIAG_CACHE_LOCK:
            hit = _HEALTH_HUB_CACHE.get(hh_cache_key)
            if hit is not None and (now_m - hit[0]) < 2.0:
                cached_bytes = hit[1]
                return Response(
                    content=cached_bytes,
                    media_type="application/json",
                    status_code=200,
                    headers={"content-length": str(len(cached_bytes))},
                )

    _t_hh = time.time()
    logger.info("[HealthHub] Starting health-hub data aggregation")

    cb_diag = get_fyers_circuit_breaker().get_diagnostics()
    rate_gate_diag = get_fyers_rate_gate().get_diagnostics()

    from engine.market_dynamics_governor import get_market_dynamics_governor

    loop = asyncio.get_running_loop()
    _hh_timings: dict[str, float] = {}

    def _timed_run(label: str, fn, *args, **kwargs):
        _ts = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            _hh_timings[label] = time.perf_counter() - _ts

    (
        ws_diag,
        tbt_diag,
        market_dynamics_diag,
        broker_statuses,
        code_prov,
        storage_bd,
        mem_status_obj,
    ) = await asyncio.gather(
        loop.run_in_executor(
            _HEALTH_HUB_EXECUTOR,
            _timed_run,
            "ws_diag",
            get_ws_subscription_manager().get_diagnostics,
        ),
        loop.run_in_executor(
            _HEALTH_HUB_EXECUTOR,
            _timed_run,
            "tbt_diag",
            fyers_tbt_manager.get_active_slots_status,
        ),
        loop.run_in_executor(
            _HEALTH_HUB_EXECUTOR,
            _timed_run,
            "market_dynamics",
            get_market_dynamics_governor().get_diagnostics,
        ),
        loop.run_in_executor(
            _HEALTH_HUB_EXECUTOR,
            _timed_run,
            "broker_status",
            _compute_status,
        ),
        loop.run_in_executor(
            _HEALTH_HUB_EXECUTOR,
            _timed_run,
            "code_provenance",
            functools.partial(get_code_provenance, force_refresh=False, stale_ok=True),
        ),
        loop.run_in_executor(
            _HEALTH_HUB_EXECUTOR,
            _timed_run,
            "storage_breakdown",
            functools.partial(get_storage_breakdown, stale_ok=True),
        ),
        loop.run_in_executor(
            _HEALTH_HUB_EXECUTOR,
            _timed_run,
            "memory_status",
            functools.partial(get_memory_status, stale_ok=True),
        ),
    )
    obs_reg = get_registry()
    provider_health = obs_reg.get_provider_health()
    slo_report = obs_reg.get_slo_report()
    telem_summary = get_telemetry_summary()
    code_prov_dict = code_prov.to_dict()
    since_ts = code_prov.boot_timestamp if since_boot else None

    incident_counts, active_counts, incidents = await loop.run_in_executor(
        _HEALTH_HUB_EXECUTOR,
        _timed_run,
        "incidents_snapshot",
        functools.partial(
            get_health_incidents_snapshot,
            limit=limit,
            priority=priority,
            component=component,
            since_timestamp=since_ts,
            active_window_minutes=15,
        ),
    )
    _hh_elapsed = time.time() - _t_hh
    if _hh_elapsed >= 2.0:
        slow_parts = {k: round(v, 3) for k, v in _hh_timings.items() if v >= 0.5}
        logger.warning(
            f"[HealthHub] Slow diagnostics aggregation: {_hh_elapsed:.2f}s (subtasks={slow_parts})"
        )
    mem_status = mem_status_obj.to_dict()

    from market.streaming import market_streams
    from brokers.session import (
        get_registered_brokers,
        get_broker_role,
        get_data_broker,
        get_data_broker_key,
        get_execution_broker_key,
    )
    from market.flattrade_rate_gate import get_flattrade_rate_gate

    all_brks = get_registered_brokers()
    flat_brk = all_brks.get("flattrade")
    flat_ws = getattr(flat_brk, "_ws", None)
    flat_sock = getattr(flat_ws, "sock", None) if flat_ws else None
    flat_ws_conn = bool(flat_sock and getattr(flat_sock, "connected", False))
    flat_stream = market_streams.status("flattrade")
    flat_subs = list(getattr(flat_brk, "_subscriptions", set())) if flat_brk else []
    flat_rg_diag = get_flattrade_rate_gate().get_diagnostics()

    flat_ws_state = flat_stream.state
    if flat_ws_conn and flat_ws_state == "DEGRADED":
        try:
            from market.calendar import is_market_open as _is_mkt_open

            if not _is_mkt_open("NSE") and not _is_mkt_open("BSE"):
                flat_ws_state = "STANDBY_EOD"
        except Exception as _flt_state_err:
            logger.debug(f"[HealthHub] Flattrade market-open state check skipped: {_flt_state_err}")

    flattrade_diag = {
        "configured": _has_flattrade(),
        "authenticated": bool((broker_statuses.get("flattrade") or {}).get("authenticated", False)),
        "role": get_broker_role("flattrade"),
        "user_id": getattr(flat_brk, "user_id", "") if flat_brk else "",
        "account_id": getattr(flat_brk, "account_id", "") if flat_brk else "",
        "token_date": getattr(flat_brk, "_token_date", "") if flat_brk else "",
        "auto_refresh_configured": bool(
            os.environ.get("FLATTRADE_USER_ID") and os.environ.get("FLATTRADE_TOTP_SECRET")
        ),
        "rate_gate": flat_rg_diag,
        "websocket": {
            "connected": flat_ws_conn,
            "state": flat_ws_state,
            "subscriptions_count": len(flat_subs),
            "subscriptions": flat_subs[:60],
            "last_event_at": flat_stream.last_event_at,
            "dropped_events": flat_stream.dropped_events,
        },
    }

    # If runtime in-memory bytecode is stale compared to disk, inject P3 advisory note (maintenance, not operational impairment)
    if code_prov.is_stale_in_memory:
        sample_path = code_prov.stale_files[0]["path"] if code_prov.stale_files else "unknown"
        incidents.insert(
            0,
            {
                "incident_id": f"INC-CODE-STALE-{code_prov.git_commit}",
                "priority": "P3",
                "severity": "INFO",
                "component": "RuntimeCodeProvenance",
                "action_taken": "Reload recommended when convenient",
                "reason": (
                    f"Stale in-memory bytecode: {code_prov.stale_files_count} file(s) modified on disk since boot "
                    f"(latest: {sample_path})"
                ),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "details": {
                    "boot_timestamp": code_prov.boot_timestamp,
                    "uptime_seconds": code_prov.uptime_seconds,
                    "stale_count": code_prov.stale_files_count,
                    "stale_files": code_prov.stale_files[:5],
                    "staleness_latency_seconds": code_prov.staleness_latency_seconds,
                },
            },
        )
        active_counts["P3"] = active_counts.get("P3", 0) + 1
        incident_counts["P3"] = incident_counts.get("P3", 0) + 1

    # Compute single truth overall health status based on active state and recent 15m window
    status_diagnostics: list[dict[str, Any]] = []
    latest_p0 = next((i for i in incidents if i.get("priority") == "P0"), None)
    latest_p1 = next((i for i in incidents if i.get("priority") == "P1"), None)

    if active_counts.get("P0", 0) > 0:
        sample_p0 = (
            f"{latest_p0.get('component', 'SYSTEM')}: {str(latest_p0.get('reason', ''))[:100]}"
            if latest_p0
            else "Inspect Incidents Matrix"
        )
        status_diagnostics.append(
            {
                "code": "P0_ACTIVE",
                "severity": "CRITICAL",
                "title": f"Active P0 incidents ({active_counts['P0']}) in last 15m",
                "detail": sample_p0,
                "target_tab": "incidents",
                "action": "view_incidents",
            }
        )

    if cb_diag.get("state") == "OPEN":
        status_diagnostics.append(
            {
                "code": "BREAKER_OPEN",
                "severity": "CRITICAL",
                "title": f"Fyers circuit breaker OPEN ({cb_diag.get('last_trip_reason') or 'cooldown active'})",
                "detail": (
                    f"Cooldown {round(cb_diag.get('remaining_cooldown_seconds') or 0)}s remaining"
                    + (
                        f" • open planes: {', '.join(cb_diag.get('open_planes') or [])}"
                        if cb_diag.get("open_planes")
                        else ""
                    )
                ),
                "target_tab": "feeds",
                "action": "check_breaker",
            }
        )
    elif cb_diag.get("state") == "HALF_OPEN":
        status_diagnostics.append(
            {
                "code": "BREAKER_HALF_OPEN",
                "severity": "DEGRADED",
                "title": "Fyers circuit breaker in HALF_OPEN probe",
                "detail": cb_diag.get("last_trip_reason")
                or "Awaiting successful probe request to return CLOSED",
                "target_tab": "feeds",
                "action": "check_breaker",
            }
        )

    prov_overall = provider_health.get("overall_health")
    if prov_overall in ("DEGRADED", "UNHEALTHY"):
        bad_provs = []
        for p, info in (provider_health.get("providers") or {}).items():
            if info.get("health") in ("DEGRADED", "UNHEALTHY"):
                age_s = round(info.get("age_seconds") or 0)
                errs = info.get("consecutive_errors") or 0
                why = (
                    f"{errs} consecutive errors"
                    if errs > 0
                    else f"stale ({age_s}s since last update)"
                )
                bad_provs.append(f"{p}: {why}")
        status_diagnostics.append(
            {
                "code": "PROVIDER_UNHEALTHY"
                if prov_overall == "UNHEALTHY"
                else "PROVIDER_DEGRADED",
                "severity": "CRITICAL" if prov_overall == "UNHEALTHY" else "DEGRADED",
                "title": f"Provider health {prov_overall}"
                + (f" [{', '.join(bad_provs)}]" if bad_provs else ""),
                "detail": ", ".join(bad_provs)
                if bad_provs
                else "Primary data provider reported degraded freshness",
                "target_tab": "feeds",
                "action": "check_gateway",
            }
        )

    rg_status = rate_gate_diag.get("status")
    if rg_status in ("EXHAUSTED", "SATURATED"):
        status_diagnostics.append(
            {
                "code": "RATE_GATE_EXHAUSTED"
                if rg_status == "EXHAUSTED"
                else "RATE_GATE_SATURATED",
                "severity": "CRITICAL" if rg_status == "EXHAUSTED" else "DEGRADED",
                "title": f"Rate gate {rg_status}",
                "detail": f"{rate_gate_diag.get('requests_last_min', 0)}/{round(rate_gate_diag.get('max_per_min') or 500)} rpm",
                "target_tab": "capacity",
                "action": "check_capacity",
            }
        )

    if active_counts.get("P1", 0) > 0:
        sample_p1 = (
            f"{latest_p1.get('component', 'SYSTEM')}: {str(latest_p1.get('reason', ''))[:100]}"
            if latest_p1
            else "Inspect P1 incidents"
        )
        status_diagnostics.append(
            {
                "code": "P1_ACTIVE",
                "severity": "DEGRADED",
                "title": f"Active P1 incidents ({active_counts['P1']}) in last 15m",
                "detail": sample_p1,
                "target_tab": "incidents",
                "action": "view_incidents",
            }
        )

    if slo_report.get("overall_status") == "BREACHED":
        breached_details = []
        breached = []
        for jid, jinfo in (slo_report.get("journeys") or {}).items():
            if jinfo.get("slo_breach"):
                breached.append(jid)
                breached_details.append(
                    f"{jid} (avail={jinfo.get('availability_pct')}%, p95={jinfo.get('p95_latency_ms')}ms)"
                )
        status_diagnostics.append(
            {
                "code": "SLO_BREACHED",
                "severity": "DEGRADED",
                "title": "SLO breached" + (f" ({', '.join(breached)})" if breached else ""),
                "detail": ", ".join(breached_details)
                if breached_details
                else "Rolling 15m availability/latency target breached",
                "target_tab": "feeds",
                "action": "check_slo",
            }
        )

    status_reasons = [d["title"] for d in status_diagnostics]

    if (
        active_counts.get("P0", 0) > 0
        or cb_diag.get("state") == "OPEN"
        or prov_overall == "UNHEALTHY"
        or rg_status == "EXHAUSTED"
    ):
        overall_status = "CRITICAL"
    elif (
        active_counts.get("P1", 0) > 0
        or cb_diag.get("state") == "HALF_OPEN"
        or prov_overall == "DEGRADED"
        or slo_report.get("overall_status") == "BREACHED"
        or rg_status == "SATURATED"
    ):
        overall_status = "DEGRADED"
    else:
        overall_status = "HEALTHY"

    _primary_data_key = get_data_broker_key()
    _exec_brk_key = get_execution_broker_key()
    _fyers_cb_state = cb_diag.get("state", "CLOSED")
    _ft_ready = bool(flattrade_diag.get("authenticated"))
    _tbt_active_total = (
        int(tbt_diag.get("active_total", 0) or 0) if isinstance(tbt_diag, dict) else 0
    )
    _tbt_workers_active = (
        int(tbt_diag.get("workers_active", 0) or 0) if isinstance(tbt_diag, dict) else 0
    )
    broker_failover = {
        "primary_data_broker": _primary_data_key,
        "execution_broker": _exec_brk_key,
        "fyers_circuit_state": _fyers_cb_state,
        "flattrade_standby_ready": _ft_ready,
        "failover_active": bool(
            (_fyers_cb_state == "OPEN" and _ft_ready) or _primary_data_key == "flattrade"
        ),
        "active_depth_tier": (
            "50-DEPTH"
            if (_tbt_workers_active > 0 and _tbt_active_total > 0 and _fyers_cb_state != "OPEN")
            else "5-DEPTH"
        ),
    }

    fyers_cap_diag: dict[str, Any] = {}
    try:
        fyers_brk = all_brks.get("fyers") or get_data_broker()
        if fyers_brk and hasattr(fyers_brk, "get_fyers_capability_status"):
            fyers_cap_diag = fyers_brk.get_fyers_capability_status()
    except Exception as e_fcap:
        logger.debug(f"[HealthHub] fyers capability diag skipped: {e_fcap}")

    payload = {
        "overall_status": overall_status,
        "overall_status_reasons": status_reasons,
        "status_diagnostics": status_diagnostics,
        "incident_counts": incident_counts,
        "active_incident_counts": active_counts,
        "circuit_breaker": cb_diag,
        "rate_gate": rate_gate_diag,
        "fyers_capabilities": fyers_cap_diag,
        "tbt": tbt_diag,
        "broker_failover": broker_failover,
        "market_dynamics": market_dynamics_diag,
        "websocket": ws_diag,
        "brokers": broker_statuses,
        "flattrade": flattrade_diag,
        "provider_health": provider_health,
        "slo_report": slo_report,
        "telemetry_summary": telem_summary,
        "incidents": incidents,
        "memory": mem_status,
        "storage": storage_bd.to_dict() if hasattr(storage_bd, "to_dict") else storage_bd,
        "code_provenance": code_prov_dict,
        "as_of": datetime.now(timezone.utc).isoformat(),
    }
    _hh_elapsed = time.time() - _t_hh
    body_bytes = json.dumps(payload, default=str).encode("utf-8")
    if not is_test:
        with _DIAG_CACHE_LOCK:
            _HEALTH_HUB_CACHE[hh_cache_key] = (time.monotonic(), body_bytes)
            if len(_HEALTH_HUB_CACHE) > 24:
                _HEALTH_HUB_CACHE.clear()
    logger.info(
        f"[HealthHub] Completed and serialized {len(body_bytes)} bytes in {_hh_elapsed:.3f}s"
    )
    return Response(
        content=body_bytes,
        media_type="application/json",
        status_code=200,
        headers={"content-length": str(len(body_bytes))},
    )


@app.get("/api/system/code-provenance", tags=["Observability", "Operations"])
async def get_system_code_provenance(force_refresh: bool = False):
    """
    Runtime Code Provenance & Bytecode Staleness Sentinel.
    Returns server boot timestamp, git commit, uptime, and whether any
    in-memory bytecode has lagged behind source files modified on disk.
    """
    from engine.code_provenance import get_code_provenance

    prov = await asyncio.to_thread(get_code_provenance, force_refresh=force_refresh)
    return JSONResponse(prov.to_dict())


@app.get("/api/system/deployment-qualification", tags=["Observability", "Operations"])
async def get_system_deployment_qualification():
    """Return loaded revision, policy version, and effective-dated broker/venue qualification matrix."""
    from market.deployment_qualification import get_deployment_qualification_snapshot

    snap = await asyncio.to_thread(get_deployment_qualification_snapshot)
    return JSONResponse(snap)


@app.get("/api/system/shadow-attribution", tags=["Observability", "Operations"])
async def get_system_shadow_attribution():
    """Return closed-loop shadow outcome attribution by veto gate and 6-state directional regime."""
    from datetime import datetime
    from config.constants import IST_ZONE
    from engine.shadow_evaluator import shadow_candidate_evaluator

    def _compute():
        report = shadow_candidate_evaluator.get_shadow_regime_attribution()
        ablation = shadow_candidate_evaluator.get_suppressor_ablation_summary()
        return {
            "status": "AVAILABLE",
            "as_of": datetime.now(IST_ZONE).isoformat(),
            **report,
            "suppressor_ablation": ablation,
        }

    return JSONResponse(await asyncio.to_thread(_compute))


@app.get("/api/system/regime", tags=["Observability", "Operations"])
async def get_system_regime():
    """Return live 3-state & 6-state directional market regime posteriors and adaptive sizing policy."""
    from datetime import datetime
    from config.constants import IST_ZONE
    from analysis.regime_governor import classify_market_regime

    def _compute():
        nifty_spot = None
        nifty_chg_pct = None
        try:
            from market.quotes import get_quote

            q_map = get_quote("NSE:NIFTY50-INDEX")
            q_obj = None
            if isinstance(q_map, dict):
                q_obj = q_map.get("NSE:NIFTY50-INDEX")
                if q_obj is None and "change_pct" not in q_map and q_map:
                    q_obj = next(iter(q_map.values()), None)
                elif q_obj is None:
                    q_obj = q_map
            if q_obj is not None:
                raw_chg = (
                    q_obj.get("change_pct")
                    if isinstance(q_obj, dict)
                    else getattr(q_obj, "change_pct", None)
                )
                raw_spot = (
                    q_obj.get("last_price")
                    if isinstance(q_obj, dict)
                    else getattr(q_obj, "last_price", None)
                )
                if raw_chg is not None:
                    nifty_chg_pct = float(raw_chg)
                if raw_spot is not None and float(raw_spot) > 0:
                    nifty_spot = float(raw_spot)
        except Exception:
            nifty_chg_pct = None

        adx_14 = chop_14 = ema_slope_atr = rsi_14 = obi_cvd_div = None
        try:
            from engine.market_matrix import get_market_matrix
            from engine.feature_bus import compute_shared_features

            df_5m = get_market_matrix().get_candles_df("NIFTY", timeframe="5m", limit=40)
            if df_5m is not None and len(df_5m) >= 20:
                feats = compute_shared_features("NIFTY", df_5m, timeframe="5m")
                if isinstance(feats, dict) and feats.get("status") == "AVAILABLE":
                    adx_14 = feats.get("adx_14")
                    chop_14 = feats.get("chop_14")
                    ema_slope_atr = feats.get("ema20_slope_atr")
                    rsi_14 = feats.get("rsi_14")
                    obi_cvd_div = feats.get("obi_cvd_divergence")
        except Exception as exc_fb:
            logger.debug("[API] NIFTY 5m regime feature hydration skipped: %s", exc_fb)

        cls_res = classify_market_regime(
            nifty_spot=nifty_spot,
            nifty_chg_pct=nifty_chg_pct,
            adx_14=adx_14,
            chop_14=chop_14,
            ema_slope_atr=ema_slope_atr,
            rsi_14=rsi_14,
            obi_cvd_divergence=obi_cvd_div,
        )
        payload = cls_res.to_dict()
        payload["status"] = getattr(cls_res, "data_status", "UNAVAILABLE")
        payload["as_of"] = datetime.now(IST_ZONE).isoformat()
        return payload

    return JSONResponse(await asyncio.to_thread(_compute))


@app.post("/api/system/reload", tags=["Observability", "Operations"])
async def reload_system_service():
    """
    Triggers a graceful reload / restart of the backend service to purge
    stale in-memory bytecode and recompile fresh source files from disk.
    """
    from engine.code_provenance import get_code_provenance

    prov = get_code_provenance(force_refresh=True)

    async def _graceful_exit():
        await asyncio.sleep(0.5)
        logger.warning(
            "[web.api] Graceful reload triggered via /api/system/reload. Exiting process..."
        )
        if sys.platform == "win32":
            os._exit(0)
        else:
            import signal

            os.kill(os.getpid(), signal.SIGTERM)

    asyncio.create_task(_graceful_exit())
    return JSONResponse(
        {
            "status": "RELOADING",
            "message": "Graceful server reload initiated. Process exiting to reload fresh bytecode from disk.",
            "provenance_before_reload": prov.to_dict(),
        }
    )


@app.post("/api/maintenance/circuit-breaker/reset", tags=["Maintenance", "Operations"])
async def reset_circuit_breaker_endpoint():
    """Manually reset the Fyers API circuit breaker to CLOSED state."""
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker

    cb = get_fyers_circuit_breaker()
    cb.reset()
    return JSONResponse(
        {
            "status": "SUCCESS",
            "message": "Circuit breaker manually reset to CLOSED",
            "diagnostics": cb.get_diagnostics(),
        }
    )


@app.post("/api/maintenance/circuit-breaker/probe", tags=["Maintenance", "Operations"])
async def probe_circuit_breaker_endpoint():
    """Manually transition the Fyers API circuit breaker to HALF_OPEN and immediately dispatch an active probe."""
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker, CircuitState
    from brokers.session import get_registered_brokers

    cb = get_fyers_circuit_breaker()
    cb.probe()

    msg = "Circuit breaker set to HALF_OPEN for probing"
    fyers_brk = get_registered_brokers().get("fyers")
    if fyers_brk and fyers_brk.is_authenticated():
        try:
            await asyncio.to_thread(fyers_brk.get_funds, bypass_cache=True)
            msg = "Live probe succeeded: funds verified and circuit breaker reset to CLOSED"
        except Exception as exc:
            msg = f"Live probe call failed: {exc}"
            logger.warning("[probe_circuit_breaker] Live probe failed: %s", exc)
    elif _has_fyers():
        try:
            await asyncio.to_thread(_auto_restore_brokers_sync)
            b2 = get_registered_brokers().get("fyers")
            if b2 and b2.is_authenticated():
                cb.record_auth_success()
                msg = "Fyers session auto-restored successfully and circuit breaker reset to CLOSED"
            else:
                msg = "Fyers unauthenticated: auto-restore attempted but session could not be established"
        except Exception as exc:
            msg = f"Auto-restore failed: {exc}"

    return JSONResponse(
        {
            "status": "SUCCESS" if cb.state == CircuitState.CLOSED else "HALF_OPEN",
            "message": msg,
            "diagnostics": cb.get_diagnostics(),
        }
    )


@app.post("/api/maintenance/incidents/clear", tags=["Maintenance", "Operations"])
async def clear_incidents_endpoint():
    """Clear in-memory and disk telemetry error logs."""
    from engine.telemetry import clear_telemetry
    from engine.observability import get_registry

    clear_telemetry()
    get_registry().clear_metrics()
    return JSONResponse(
        {"status": "SUCCESS", "message": "Telemetry incidents cleared successfully"}
    )


@app.get("/api/diagnostics/errors", tags=["Observability"])
async def get_error_logs(limit: int = 50):
    """
    Retrieve recent structured error and exception incidents with incident IDs,
    tracebacks, request context, and host memory vitals for troubleshooting.
    """
    from engine.telemetry import get_error_incidents

    incidents = get_error_incidents(limit=limit)
    return JSONResponse(
        {
            "total": len(incidents),
            "incidents": incidents,
        }
    )


@app.get("/api/diagnostics/metrics", tags=["Observability", "Operations"])
async def get_recent_metrics(
    journey_id: Optional[str] = None,
    failed_only: bool = False,
    limit: int = 50,
):
    """
    Retrieve recent structured SLO metric measurements for deep diagnostic inspection.
    Enables instant RCA of journey availability, latency spikes, and failure provenance.
    """
    from engine.observability import get_registry

    obs = get_registry()
    events = obs.get_metrics_snapshot()
    if journey_id:
        events = [e for e in events if e.journey_id == journey_id]
    if failed_only:
        events = [e for e in events if not e.success]
    sliced = events[-limit:]
    return JSONResponse([e.to_dict() for e in sliced])


@app.get("/api/diagnostics/errors/history", tags=["Observability", "Operations"])
async def get_historical_error_logs(
    limit: int = 100,
    priority: Optional[str] = None,
    component: Optional[str] = None,
    event_type: Optional[str] = None,
):
    """
    Retrieve historical incidents and errors persisted to disk across rotated events.jsonl files.
    Enables institutional retrospective audit beyond the rolling in-memory buffer.
    """
    from engine.telemetry import query_historical_events

    incidents = await asyncio.to_thread(
        query_historical_events,
        limit=limit,
        priority=priority,
        component=component,
        event_type=event_type,
    )
    return JSONResponse(
        {
            "total": len(incidents),
            "incidents": incidents,
            "as_of": datetime.now(timezone.utc).isoformat(),
        }
    )


@app.post("/api/maintenance/purge", tags=["Maintenance"])
async def trigger_maintenance_purge(
    request: _Request,
    raw_tick_retention_days: int = 7,
    disk_cache_retention_days: int = 7,
    export_retention_days: int = 14,
    vacuum_databases: bool = False,
):
    """
    Execute storage maintenance purge across ephemeral and diagnostic tiers,
    preserving all business-critical order/audit data. Checkpoints SQLite WAL logs.
    Supports both JSON request body and URL query parameters.
    """
    body = {}
    try:
        body = await request.json()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    if isinstance(body, dict):
        if "raw_tick_retention_days" in body:
            raw_tick_retention_days = int(body["raw_tick_retention_days"])
        if "disk_cache_retention_days" in body:
            disk_cache_retention_days = int(body["disk_cache_retention_days"])
        if "export_retention_days" in body:
            export_retention_days = int(body["export_retention_days"])
        if "vacuum_databases" in body:
            vacuum_databases = bool(body["vacuum_databases"])

    from engine.maintenance import run_maintenance_purge

    report = run_maintenance_purge(
        raw_tick_retention_days=raw_tick_retention_days,
        disk_cache_retention_days=disk_cache_retention_days,
        export_retention_days=export_retention_days,
        vacuum_databases=vacuum_databases,
    )
    return JSONResponse(report.to_dict())


@app.get("/api/maintenance/storage-breakdown", tags=["Maintenance"])
async def get_storage_allocation():
    """
    Retrieve real-time storage footprint across Business, Market Data,
    Analytical Cache, Disk Cache, and Telemetry tiers, along with SSD free space.
    """
    from engine.maintenance import get_storage_breakdown

    return JSONResponse(get_storage_breakdown().to_dict())


@app.post("/api/maintenance/reconcile-subscriptions", tags=["Maintenance"])
async def reconcile_ws_subscriptions(request: _Request):
    """Reconcile WS subscription purposes against active exposures and prune unexposed out-of-scope legacy items."""
    body: dict = {}
    try:
        body = await request.json()
    except Exception:
        body = {}

    allow_local_only = (
        bool(body.get("allow_local_only", False)) if isinstance(body, dict) else False
    )
    from market.ws_subscription_manager import get_ws_subscription_manager

    result = get_ws_subscription_manager().reconcile_and_prune_out_of_scope(
        allow_local_only=allow_local_only,
    )
    return JSONResponse(result)


@app.post("/api/maintenance/purge-poisoned-compounders", tags=["Maintenance"])
async def purge_poisoned_century_compounders_endpoint():
    """
    Audit and purge century_compounder_cache records that were persisted with the
    hardcoded sentinel fair_value_anchor=100.0 (Invariant 11 violation).

    Safe to call at any time. After purging, trigger
    POST /skills/century_sync_market to recompute with real EOD prices.
    """
    import asyncio
    from engine.eod_store import purge_poisoned_century_compounders

    result = await asyncio.to_thread(purge_poisoned_century_compounders)
    return JSONResponse(result)


@app.get("/api/maintenance/sync-status", tags=["Maintenance"])
async def get_data_sync_status():
    """Retrieve operational state and last run timestamps of periodic data synchronization."""
    from engine.data_sync_scheduler import data_sync_scheduler

    return JSONResponse(data_sync_scheduler.get_sync_status())


@app.post("/api/maintenance/sync-premarket", tags=["Maintenance"])
async def trigger_premarket_sync(force: bool = False, session_date: Optional[str] = None):
    """
    On-demand or scheduled Pre-Market Level Priming (CPR, Camarilla, Classic Pivots, ATR-14, Straddle Bounds).
    Pre-computes and caches levels across benchmark indices and F&O universe into L1 RAM and disk.
    """
    import asyncio
    from engine.data_sync_scheduler import data_sync_scheduler

    result = await asyncio.to_thread(
        data_sync_scheduler.sync_premarket_levels, force=force, session_date=session_date
    )
    return JSONResponse(result)


@app.get("/api/levels/benchmarks", tags=["Daily Levels"])
async def get_benchmark_daily_levels(session_date: Optional[str] = None):
    """
    Returns pre-computed Daily Levels for all 5 core benchmark indices (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX).
    Sub-millisecond retrieval from L1 RAM. Computes missing benchmark levels on-demand.
    """
    import asyncio
    from engine.daily_levels import get_daily_levels_store

    store = get_daily_levels_store()
    indices = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"]

    def _fetch_all():
        out = {}
        for idx in indices:
            dl = store.get_levels(idx, session_date=session_date, compute_if_missing=True)
            if dl:
                out[idx] = dl.to_dict()
        return out

    res = await asyncio.to_thread(_fetch_all)
    return JSONResponse(
        {"session_date": session_date or store._get_today_session_date(), "indices": res}
    )


@app.get("/api/levels/{symbol}", tags=["Daily Levels"])
async def get_symbol_daily_levels(symbol: str, session_date: Optional[str] = None):
    """
    Returns pre-computed or on-demand institutional Daily Levels for an underlying instrument:
    CPR (width %, regime), Camarilla (H1-H5, L1-L5), Classical Floor Pivots,
    ATR-14, Weekly/Monthly levels, Pre-open gap status, and Actionable Blueprint.
    """
    import asyncio
    from engine.daily_levels import get_daily_levels_store

    store = get_daily_levels_store()
    dl = await asyncio.to_thread(
        store.get_levels, symbol, session_date=session_date, compute_if_missing=True
    )
    if not dl:
        raise HTTPException(
            status_code=404,
            detail=f"Daily levels not found or could not be computed for {symbol}",
        )
    return JSONResponse(dl.to_dict())


@app.post("/api/maintenance/sync-eod", tags=["Maintenance"])
async def trigger_eod_sync(universe: str = "NIFTY500", force: bool = False):
    """
    On-demand or scheduled post-market EOD bar synchronization.
    Delta-syncs missing daily bars into data/eod_bars.db, verifies envelopes, and checkpoints WAL.
    """
    import asyncio
    from engine.data_sync_scheduler import data_sync_scheduler

    result = await asyncio.to_thread(
        data_sync_scheduler.sync_daily_eod, force=force, universe=universe
    )
    return JSONResponse(result)


@app.post("/api/maintenance/sync-fundamentals", tags=["Maintenance"])
async def trigger_fundamentals_sync(limit: int = 50, force: bool = False):
    """
    Weekly or on-demand balance sheet fundamentals and forensic accounting audit synchronization.
    """
    import asyncio
    from engine.data_sync_scheduler import data_sync_scheduler

    result = await asyncio.to_thread(
        data_sync_scheduler.sync_weekly_fundamentals, limit=limit, force=force
    )
    return JSONResponse(result)


@app.post("/api/maintenance/sync-full", tags=["Maintenance"])
async def trigger_full_system_resync(universe: str = "NIFTY500"):
    """
    Deep system recalibration: wipes split/bonus drifts, force re-downloads multi-year bars,
    re-scores compounders & inflection archetypes, and executes SQLite VACUUM.
    """
    import asyncio
    from engine.data_sync_scheduler import data_sync_scheduler

    result = await asyncio.to_thread(data_sync_scheduler.run_full_system_resync, universe=universe)
    return JSONResponse(result)


@app.get("/api/provider_health", tags=["Observability"])
async def get_provider_health():
    """
    P3-A Provider Health: Data source freshness and stale-rate monitoring.

    Reports per-provider stale count, error rate, consecutive errors,
    and HEALTHY/DEGRADED/UNHEALTHY status.
    """
    from engine.observability import get_registry

    return get_registry().get_provider_health()


@app.get("/api/correlation_ids", tags=["Observability"])
async def get_correlation_ids(limit: int = 20):
    """
    P3-A Correlation IDs: Recent request correlation IDs for tracing.
    """
    from engine.observability import get_registry

    return {"correlation_ids": get_registry().recent_correlation_ids(limit=limit)}


@app.get("/.well-known/openclaw.json", tags=["OpenClaw"])
async def openclaw_manifest(request: Request):
    """OpenClaw skill discovery manifest — lists all available skills and their input schemas."""
    manifest = copy.deepcopy(_MANIFEST)
    manifest["base_url"] = str(request.base_url).rstrip("/")
    return manifest


# ── Shared CSS ────────────────────────────────────────────────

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


# ── Credential / auth helpers ──────────────────────────────────


def _env(key: str) -> str:
    return os.environ.get(key, "")


# ── Auth validation with cached profile check ──────────────
import time as _time

_auth_cache: dict[str, tuple[bool, float]] = {}
_AUTH_CACHE_TTL = 300  # 5 minutes


def _cached_auth(broker_key: str, check_fn) -> bool:
    """Return cached auth result if fresh, otherwise re-check.
    Caches positive results for _AUTH_CACHE_TTL (5 min); negative results for 10s.
    """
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


# Zerodha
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
            b.get_profile()  # Test call — will throw if token expired
            return True
        except Exception:
            return False

    return _cached_auth("zerodha", _check)


# Groww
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


# Angel One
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


# Upstox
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


# Fyers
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


# Stoxkart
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


# Shoonya / Finvasia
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


# m.Stock (Mirae Asset)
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


# Kotak Neo (Kotak Securities)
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


# Flattrade (Pi Connect)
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


# ── Shared success card ───────────────────────────────────────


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


# ── Home / Broker Login page ──────────────────────────────────
# In web mode (static/auth.html exists), the root GET / serves auth.html
# from the static block at the bottom. The broker login page is at /broker-login.
# In non-web mode, GET / serves the broker login page directly.

_web_static_dir = os.path.join(os.path.dirname(__file__), "static")
_web_mode = os.path.isdir(_web_static_dir) and os.path.exists(
    os.path.join(_web_static_dir, "auth.html")
)

_broker_login_path = "/broker-login" if _web_mode else "/"


@app.get(_broker_login_path, response_class=HTMLResponse)
async def index():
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

    body = f"""<div class="card">
      <h2>Connect your broker</h2>
      {warn}
      {free_brokers}
      {
        _broker_btn(
            "Login with Angel One (Free)",
            "🟠",
            "btn-angel",
            "/angelone/login",
            _has_angelone(),
            _angelone_auth(),
        )
    }
      {
        _broker_btn(
            "Login with Upstox (Free)",
            "🟣",
            "btn-upstox",
            "/upstox/login",
            _has_upstox(),
            _upstox_auth(),
        )
    }
      {
        _broker_btn(
            "Login with Fyers (Free)",
            "🔴",
            "btn-fyers",
            "/fyers/login",
            _has_fyers(),
            _fyers_auth(),
        )
    }
      {
        _broker_btn(
            "Login with Shoonya (Free)",
            "🟢",
            "btn-shoonya",
            "/shoonya/login",
            _has_shoonya(),
            _shoonya_auth(),
        )
    }
      {
        _broker_btn(
            "Login with Stoxkart (Free)",
            "🔷",
            "btn-stoxkart",
            "/stoxkart/login",
            _has_stoxkart(),
            _stoxkart_auth(),
        )
    }
      {
        _broker_btn(
            "Login with m.Stock (Free)",
            "🔷",
            "btn-mstock",
            "/mstock/login",
            _has_mstock(),
            _mstock_auth(),
        )
    }
      {
        _broker_btn(
            "Login with Kotak Neo",
            "🔴",
            "btn-kotak",
            "/kotak/login",
            _has_kotak(),
            _kotak_auth(),
        )
    }
      {
        _broker_btn(
            "Login with Flattrade (Free)",
            "🟢",
            "btn-flattrade",
            "/flattrade/login",
            _has_flattrade(),
            _flattrade_auth(),
        )
    }
      <div class="section-header">Premium Brokers</div>
      {
        _broker_btn(
            "Login with Zerodha",
            "🔵",
            "btn-zerodha",
            "/zerodha/login",
            _has_zerodha(),
            _zerodha_auth(),
        )
    }
      {
        _broker_btn(
            "Login with Groww", "🟢", "btn-groww", "/groww/login", _has_groww(), _groww_auth()
        )
    }
      <div class="divider">or</div>
      <a href="/demo" class="btn btn-demo">🎭&nbsp; Demo Mode (no credentials needed)</a>
    </div>
    <div class="footer" style="margin-top:1rem">
      <a href="/status" style="color:#58a6ff">View connection status →</a>
    </div>"""
    return HTMLResponse(_page("Login", body))


# In non-web mode, also register /broker-login as an alias
if not _web_mode:

    @app.get("/broker-login", response_class=HTMLResponse)
    async def broker_login_alias():
        return await index()


# ── OAuth State Generation & Validation ──────────────────────────
_oauth_states: dict[str, dict] = {}
OAUTH_STATE_TTL_SECONDS = 600.0  # 10 minutes


def generate_oauth_state(broker: str) -> str:
    """Generate a secure cryptographic state token for OAuth CSRF prevention."""
    import secrets
    import time

    now = time.time()
    # Prune expired states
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
    import time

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


# ── Zerodha ───────────────────────────────────────────────────


@app.get("/zerodha/login")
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


@app.get("/zerodha/callback", response_class=HTMLResponse)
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
        from brokers.zerodha import ZerodhaAPI
        from brokers.session import register_broker

        b = ZerodhaAPI(api_key=_env("KITE_API_KEY"), api_secret=_env("KITE_API_SECRET"))
        profile = b.complete_login(request_token=request_token)
        funds = b.get_funds()
        register_broker("zerodha", b)
        _invalidate_auth_cache("zerodha")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {e}</div>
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


# ── Groww ─────────────────────────────────────────────────────


@app.get("/groww/login")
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


@app.get("/groww/callback", response_class=HTMLResponse)
async def groww_callback(request: Request, code: str = "", error: str = ""):
    if not validate_callback_state("groww", request):
        body = """<div class="card"><div class="err-box">❌ Groww login failed: Invalid or expired OAuth state parameter.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    if error or not code:
        body = f"""<div class="card"><div class="err-box">❌ Groww login failed: {error or "no code"}.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    try:
        from brokers.groww import GrowwAPI
        from brokers.session import register_broker

        redirect = _env("GROWW_REDIRECT_URL") or "http://localhost:8765/groww/callback"
        b = GrowwAPI(
            client_id=_env("GROWW_CLIENT_ID"),
            client_secret=_env("GROWW_CLIENT_SECRET"),
            redirect_uri=redirect,
        )
        profile = b.complete_login(auth_code=code)
        funds = b.get_funds()
        register_broker("groww", b)
        _invalidate_auth_cache("groww")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {e}</div>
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


# ── Angel One (TOTP — no redirect) ───────────────────────────


@app.get("/angelone/login", response_class=HTMLResponse)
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

        b = AngelOneAPI(
            api_key=_env("ANGEL_API_KEY"),
            client_code=_env("ANGEL_CLIENT_CODE"),
            password=_env("ANGEL_PASSWORD"),
            totp_secret=_env("ANGEL_TOTP_SECRET"),
        )
        profile = b.complete_login()
        funds = b.get_funds()
        register_broker("angelone", b)
        _invalidate_auth_cache("angel_one")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Angel One login failed: {e}<br><br>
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


# ── Upstox ────────────────────────────────────────────────────


@app.get("/upstox/login")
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


@app.get("/upstox/callback", response_class=HTMLResponse)
async def upstox_callback(request: Request, code: str = "", error: str = ""):
    if not validate_callback_state("upstox", request):
        body = """<div class="card"><div class="err-box">❌ Upstox login failed: Invalid or expired OAuth state parameter.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    if error or not code:
        body = f"""<div class="card"><div class="err-box">❌ Upstox login failed: {error or "no code"}.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    try:
        from brokers.upstox import UpstoxAPI
        from brokers.session import register_broker

        redirect = _env("UPSTOX_REDIRECT_URL") or "http://localhost:8765/upstox/callback"
        b = UpstoxAPI(
            api_key=_env("UPSTOX_API_KEY"),
            api_secret=_env("UPSTOX_API_SECRET"),
            redirect_uri=redirect,
        )
        profile = b.complete_login(auth_code=code)
        funds = b.get_funds()
        register_broker("upstox", b)
        _invalidate_auth_cache("upstox")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {e}</div>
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


# ── Fyers ─────────────────────────────────────────────────────


@app.get("/fyers/login")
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
        url = b.get_login_url(state=state)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ Could not generate login URL: {e}</div>
        <a href="/" class="btn btn-back">← Back</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return RedirectResponse(url)


@app.get("/fyers/callback", response_class=HTMLResponse)
async def fyers_callback(request: Request, auth_code: str = "", state: str = "", s: str = ""):
    if not validate_callback_state("fyers", request):
        body = """<div class="card"><div class="err-box">❌ Fyers login failed: Invalid or expired OAuth state parameter.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    # Fyers sends ?auth_code= or sometimes ?code=
    code = auth_code
    error = "" if code else "no auth_code received"
    if error:
        body = f"""<div class="card"><div class="err-box">❌ Fyers login failed: {error}.</div>
        <a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    try:
        from brokers.fyers import FyersAPI
        from brokers.session import register_broker

        redirect = _env("FYERS_REDIRECT_URL") or "http://localhost:8765/fyers/callback"
        b = FyersAPI(
            app_id=_env("FYERS_APP_ID"), secret_key=_env("FYERS_SECRET_KEY"), redirect_uri=redirect
        )
        profile = b.complete_login(auth_code=code)
        funds = b.get_funds()
        register_broker("fyers", b, primary=True, role="both")
        try:
            from brokers.session import _start_websocket

            _start_websocket(b)
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
        _invalidate_auth_cache("fyers")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {e}</div>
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


# ── Stoxkart (SMC Global — Free API) ──────────────────────────


@app.get("/stoxkart/login", response_class=HTMLResponse)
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
        from brokers.stoxkart import StoxkartAPI
        from brokers.session import register_broker

        b = StoxkartAPI(
            api_key=_env("STOXKART_API_KEY"),
            api_secret=_env("STOXKART_API_SECRET"),
            client_code=_env("STOXKART_CLIENT_CODE"),
            password=_env("STOXKART_PASSWORD"),
            totp_secret=_env("STOXKART_TOTP_SECRET"),
        )
        b.authenticate()
        profile = b.get_profile()
        funds = b.get_funds()
        register_broker("stoxkart", b)
        _invalidate_auth_cache("stoxkart")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Stoxkart login failed: {e}<br><br>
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


# ── Shoonya / Finvasia (Noren — TOTP) ────────────────────────


@app.get("/shoonya/login", response_class=HTMLResponse)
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
        from brokers.shoonya import ShoonyaAPI
        from brokers.session import register_broker

        b = ShoonyaAPI()
        profile = b.complete_login()
        funds = b.get_funds()
        register_broker("shoonya", b)
        _invalidate_auth_cache("shoonya")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Shoonya login failed: {e}<br><br>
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


# ── m.Stock (Mirae Asset Capital Markets — Free API) ─────────────


@app.get("/mstock/login", response_class=HTMLResponse)
async def mstock_login():
    if not _has_mstock():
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

        redirect = get_broker_callback_url("mstock")
        b = MStockAPI(
            api_key=_env("MSTOCK_API_KEY"),
            api_secret=_env("MSTOCK_API_SECRET"),
            client_code=_env("MSTOCK_CLIENT_CODE"),
            redirect_uri=redirect,
        )
        state = generate_oauth_state("mstock")
        url = b.get_login_url(state=state)
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ Could not generate m.Stock login URL: {e}</div>
        <a href="/" class="btn btn-back">← Back</a></div>"""
        return HTMLResponse(_page("Error", body), status_code=500)
    return RedirectResponse(url)


@app.get("/mstock/callback", response_class=HTMLResponse, operation_id="mstock_callback_get")
@app.post("/mstock/callback", response_class=HTMLResponse, operation_id="mstock_callback_post")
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
        body = f"""<div class="card"><div class="err-box">❌ m.Stock login failed: {error}.<br><br>
        Check MSTOCK_API_KEY, MSTOCK_API_SECRET, and whitelisted IP.
        </div><a href="/" class="btn btn-back">← Try again</a></div>"""
        return HTMLResponse(_page("Failed", body), status_code=400)
    try:
        from brokers.mstock import MStockAPI
        from brokers.session import register_broker
        from config.constants import get_broker_callback_url

        redirect = get_broker_callback_url("mstock")
        b = MStockAPI(
            api_key=_env("MSTOCK_API_KEY"),
            api_secret=_env("MSTOCK_API_SECRET"),
            client_code=_env("MSTOCK_CLIENT_CODE"),
            redirect_uri=redirect,
        )

        cb_params = dict(params)
        cb_params.pop("token", None)
        profile = b.complete_login(token=token, **cb_params)
        funds = b.get_funds()
        register_broker("mstock", b)
        try:
            from brokers.session import _start_websocket

            _start_websocket(b)
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
        _invalidate_auth_cache("mstock")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">❌ {e}</div>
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


# ── Kotak Neo (Kotak Securities Trade API — TOTP) ────────────


@app.get("/kotak/login", response_class=HTMLResponse)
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

        b = KotakNeoAPI()
        profile = b.complete_login()
        funds = b.get_funds()
        register_broker("kotak", b)
        _invalidate_auth_cache("kotak")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Kotak Neo login failed: {e}<br><br>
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


# ── Flattrade (Pi Connect API — TOTP) ────────────────────────


@app.get("/flattrade/login", response_class=HTMLResponse)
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
        from brokers.session import register_broker

        b = FlattradeAPI()
        profile = b.complete_login()
        funds = b.get_funds()
        register_broker("flattrade", b)
        _invalidate_auth_cache("flattrade")
    except Exception as e:
        body = f"""<div class="card"><div class="err-box">
          ❌ Flattrade login failed: {e}<br><br>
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


# ── Demo mode ─────────────────────────────────────────────────


@app.get("/demo", response_class=HTMLResponse)
async def demo():
    from brokers.mock import MockBrokerAPI

    b = MockBrokerAPI()
    b.complete_login()
    p = b.get_profile()
    f = b.get_funds()
    h = b.get_holdings()
    pos = b.get_positions()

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


# ── Status page ───────────────────────────────────────────────


@app.get("/status", response_class=HTMLResponse)
async def status_page():
    _BROKERS = [
        (
            "zerodha",
            "Zerodha",
            "badge-zerodha",
            "/zerodha/login",
            "#58a6ff",
            _has_zerodha,
            _zerodha_auth,
        ),
        ("groww", "Groww", "badge-groww", "/groww/login", "#00c48c", _has_groww, _groww_auth),
        (
            "angelone",
            "Angel One",
            "badge-angel",
            "/angelone/login",
            "#ff6b35",
            _has_angelone,
            _angelone_auth,
        ),
        ("upstox", "Upstox", "badge-upstox", "/upstox/login", "#c4b5fd", _has_upstox, _upstox_auth),
        ("fyers", "Fyers", "badge-fyers", "/fyers/login", "#fed7aa", _has_fyers, _fyers_auth),
        (
            "stoxkart",
            "Stoxkart",
            "badge-stoxkart",
            "/stoxkart/login",
            "#06b6d4",
            _has_stoxkart,
            _stoxkart_auth,
        ),
        (
            "shoonya",
            "Shoonya",
            "badge-shoonya",
            "/shoonya/login",
            "#86efac",
            _has_shoonya,
            _shoonya_auth,
        ),
        (
            "mstock",
            "m.Stock",
            "badge-mstock",
            "/mstock/login",
            "#2563eb",
            _has_mstock,
            _mstock_auth,
        ),
        (
            "kotak",
            "Kotak Neo",
            "badge-kotak",
            "/kotak/login",
            "#dc2626",
            _has_kotak,
            _kotak_auth,
        ),
        (
            "flattrade",
            "Flattrade",
            "badge-flattrade",
            "/flattrade/login",
            "#10b981",
            _has_flattrade,
            _flattrade_auth,
        ),
    ]
    rows = []
    for bkey, bname, badge_cls, login_path, color, has_fn, auth_fn in _BROKERS:
        badge = f'<span class="badge {badge_cls}">{bname}</span>'
        if has_fn():
            if auth_fn():
                rows.append(f"<li>{badge} ✅ Connected</li>")
            else:
                rows.append(
                    f'<li>{badge} Configured — <a href="{login_path}" style="color:{color}">Login →</a></li>'
                )
        else:
            rows.append(
                f'<li><span class="badge {badge_cls}" style="opacity:.5">{bname}</span> '
                f'<span style="color:#484f58">Not configured — '
                f'<a href="{login_path}" style="color:{color}">Setup →</a></span></li>'
            )

    body = f"""<div class="card">
      <h2>Broker status</h2>
      <ul class="list">{"".join(rows)}</ul>
      <a href="/api/portfolio" class="btn btn-demo" style="margin-top:1rem">Portfolio JSON →</a>
      <a href="/" class="btn btn-back">← Back</a>
    </div>"""
    return HTMLResponse(_page("Status", body))


# ── JSON API ──────────────────────────────────────────────────


def _compute_status() -> dict:
    from brokers.session import get_broker_role

    return {
        "zerodha": {
            "configured": _has_zerodha(),
            "authenticated": _zerodha_auth(),
            "role": get_broker_role("zerodha"),
        },
        "groww": {
            "configured": _has_groww(),
            "authenticated": _groww_auth(),
            "role": get_broker_role("groww"),
        },
        "angel_one": {
            "configured": _has_angelone(),
            "authenticated": _angelone_auth(),
            "role": get_broker_role("angelone"),
        },
        "upstox": {
            "configured": _has_upstox(),
            "authenticated": _upstox_auth(),
            "role": get_broker_role("upstox"),
        },
        "fyers": {
            "configured": _has_fyers(),
            "authenticated": _fyers_auth(),
            "role": get_broker_role("fyers"),
        },
        "stoxkart": {
            "configured": _has_stoxkart(),
            "authenticated": _stoxkart_auth(),
            "role": get_broker_role("stoxkart"),
        },
        "shoonya": {
            "configured": _has_shoonya(),
            "authenticated": _shoonya_auth(),
            "role": get_broker_role("shoonya"),
        },
        "mstock": {
            "configured": _has_mstock(),
            "authenticated": _mstock_auth(),
            "role": get_broker_role("mstock"),
        },
        "kotak": {
            "configured": _has_kotak(),
            "authenticated": _kotak_auth(),
            "role": get_broker_role("kotak"),
        },
        "flattrade": {
            "configured": _has_flattrade(),
            "authenticated": _flattrade_auth(),
            "role": get_broker_role("flattrade"),
        },
    }


@app.get("/api/status")
async def api_status(request: Request):
    _require_localhost(request)
    return _compute_status()


# ── EOD Post-Market Reports ──────────────────────────────────────────────────


@app.get("/api/reports/eod")
async def api_get_eod_report(date: Optional[str] = None, refresh: bool = False):
    """Fetch structured EOD report for specified date (default today). Checks disk cache first for sub-10ms response."""
    try:
        from engine.eod_report_generator import EODReportGenerator

        gen = EODReportGenerator()
        if not refresh:
            cached = gen.load_from_disk(target_date=date)
            if cached:
                return cached

        rep = gen.generate(target_date=date, use_ai=False)
        _, md_p = gen.save_to_disk(rep)
        return {
            "status": "ok",
            "data": rep.to_dict(),
            "markdown_path": str(md_p),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/reports/eod/generate")
async def api_generate_eod_report(
    date: Optional[str] = None,
    dispatch_telegram: bool = False,
    chat_id: Optional[str] = None,
):
    """Force generate and optionally dispatch daily EOD report to Telegram."""
    try:
        from engine.eod_report_generator import EODReportGenerator

        gen = EODReportGenerator()
        rep = gen.generate(target_date=date, use_ai=dispatch_telegram)
        _, md_p = gen.save_to_disk(rep)
        dispatched = False
        if dispatch_telegram:
            dispatched = gen.dispatch_to_telegram(rep, chat_id=chat_id)
        return {
            "status": "ok",
            "data": rep.to_dict(),
            "markdown_path": str(md_p),
            "telegram_dispatched": dispatched,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Cache & Data Persistence Stats API ───────────────────────


@app.get("/api/cache/stats")
async def api_cache_stats(request: Request):
    _require_localhost(request)
    from engine.analysis_cache import analysis_cache

    return analysis_cache.get_stats()


@app.post("/api/cache/clear")
async def api_cache_clear(request: Request):
    _require_localhost(request)
    from engine.analysis_cache import analysis_cache

    cleared = analysis_cache.invalidate()
    return {"status": "ok", "cleared_records": cleared}


# ── Onboarding API ───────────────────────────────────────────

from pydantic import BaseModel, ConfigDict, Field


def _validate_safe_provider_url(url_str: str) -> str:
    """Validate AI provider URL against SSRF attacks (SEC-08)."""
    import urllib.parse
    import ipaddress

    parsed = urllib.parse.urlparse(url_str)
    if parsed.scheme != "https":
        deploy_mode = os.environ.get("DEPLOY_MODE", "")
        is_hosted = deploy_mode not in ("", "desktop", "local", "test")
        if is_hosted or parsed.hostname not in ("localhost", "127.0.0.1"):
            raise ValueError(f"Insecure scheme '{parsed.scheme}'. Only HTTPS is permitted.")
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError("Invalid URL: missing hostname.")
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            deploy_mode = os.environ.get("DEPLOY_MODE", "")
            is_hosted = deploy_mode not in ("", "desktop", "local", "test")
            if is_hosted or not ip.is_loopback:
                raise ValueError(f"Access to private/internal IP {hostname} is blocked.")
    except ValueError as val_err:
        if "is blocked" in str(val_err):
            raise
        if hostname in ("instance-data", "metadata.google.internal") or hostname.endswith(
            ".internal"
        ):
            raise ValueError(f"Access to cloud metadata endpoint {hostname} is blocked.")
    return url_str


@app.get("/api/onboarding/status")
async def onboarding_status(request: _Request):
    import os
    from config.credentials import _kr_get

    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")
    session_id = request.cookies.get("__Host-session_id") or request.cookies.get("session_id")
    session = get_session(session_id) if session_id else None
    is_authenticated = bool(session)

    ai_provider = os.environ.get("AI_PROVIDER") or _kr_get("AI_PROVIDER") or ""
    newsapi = bool(os.environ.get("NEWSAPI_KEY") or _kr_get("NEWSAPI_KEY"))
    onboarding_done = bool(os.environ.get("ONBOARDING_COMPLETE") or _kr_get("ONBOARDING_COMPLETE"))

    broker_connected = False
    try:
        from brokers.session import get_broker

        get_broker()
        broker_connected = True
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    res = {
        "onboarding_complete": onboarding_done or bool(ai_provider),
        "ai_provider": ai_provider
        if (not is_hosted or is_authenticated or user_count() == 0)
        else ("configured" if ai_provider else ""),
        "newsapi_key_set": newsapi,
        "broker_connected": broker_connected,
    }
    if not is_hosted or is_authenticated or user_count() == 0:
        res["capital"] = os.environ.get("TOTAL_CAPITAL") or _kr_get("TOTAL_CAPITAL") or "200000"
        res["risk_pct"] = os.environ.get("DEFAULT_RISK_PCT") or _kr_get("DEFAULT_RISK_PCT") or "2"
        res["trading_mode"] = os.environ.get("TRADING_MODE") or _kr_get("TRADING_MODE") or "PAPER"
    return res


class CredentialRequest(BaseModel):
    key: str
    value: str


@app.post("/api/onboarding/credential")
async def onboarding_set_credential(req: CredentialRequest):
    from config.credentials import set_credential

    set_credential(req.key, req.value)
    return {"ok": True, "key": req.key}


class TestProviderRequest(BaseModel):
    provider: str
    api_key: str = ""
    model: str = ""


@app.post("/api/onboarding/test-provider")
async def onboarding_test_provider(req: TestProviderRequest):
    import httpx

    try:
        if req.provider == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models?key={req.api_key}"
            async with httpx.AsyncClient() as client:
                r = await client.get(url, timeout=10)
                if r.status_code == 200:
                    return {"ok": True, "message": "Gemini API key is valid"}
                return {"ok": False, "error": f"Invalid key (HTTP {r.status_code})"}

        elif req.provider == "anthropic":
            async with httpx.AsyncClient() as client:
                r = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": req.api_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json={
                        "model": "claude-haiku-4-5-20251001",
                        "max_tokens": 10,
                        "messages": [{"role": "user", "content": "Hi"}],
                    },
                    timeout=15,
                )
                if r.status_code == 200:
                    return {"ok": True, "message": "Anthropic API key is valid"}
                return {"ok": False, "error": f"Invalid key (HTTP {r.status_code})"}

        elif req.provider == "openai":
            if req.model and req.model.startswith("http"):
                try:
                    base = _validate_safe_provider_url(req.model)
                except ValueError as ssrf_err:
                    return {"ok": False, "error": f"Invalid model URL: {ssrf_err}"}
            else:
                base = "https://api.openai.com/v1"
            async with httpx.AsyncClient() as client:
                r = await client.get(
                    f"{base}/models",
                    headers={"Authorization": f"Bearer {req.api_key}"},
                    timeout=10,
                )
                if r.status_code == 200:
                    return {"ok": True, "message": "OpenAI API key is valid"}
                return {"ok": False, "error": f"Invalid key (HTTP {r.status_code})"}

        elif req.provider == "ollama":
            async with httpx.AsyncClient() as client:
                r = await client.get("http://localhost:11434/api/tags", timeout=5)
                if r.status_code == 200:
                    models = r.json().get("models", [])
                    return {
                        "ok": True,
                        "message": f"Ollama running with {len(models)} models",
                    }
                return {"ok": False, "error": "Ollama not running. Run: ollama serve"}

        else:
            return {"ok": False, "error": f"Unknown provider: {req.provider}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class SetupProviderRequest(BaseModel):
    provider: str
    step: str = "check"  # check | install | pull_model


@app.post("/api/onboarding/setup-provider")
async def onboarding_setup_provider(req: SetupProviderRequest):
    """Run setup commands for Ollama or Claude subscription (desktop only)."""
    import shutil
    import subprocess
    import asyncio

    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")
    if is_hosted and user_count() > 0:
        raise _HTTPException(
            status_code=403,
            detail="Software installation/setup is strictly prohibited in hosted environments.",
        )

    try:
        if req.provider == "ollama":
            if req.step == "check":
                # Check if ollama is installed
                ollama_path = shutil.which("ollama")
                if ollama_path:
                    # Check if running
                    try:
                        import httpx

                        async with httpx.AsyncClient() as client:
                            r = await client.get("http://localhost:11434/api/tags", timeout=3)
                            models = r.json().get("models", [])
                            return {
                                "ok": True,
                                "installed": True,
                                "running": True,
                                "models": [m["name"] for m in models],
                                "message": f"Ollama running with {len(models)} model(s)",
                            }
                    except Exception:
                        return {
                            "ok": True,
                            "installed": True,
                            "running": False,
                            "models": [],
                            "message": "Ollama installed but not running. Starting...",
                            "next_step": "start",
                        }
                return {
                    "ok": True,
                    "installed": False,
                    "running": False,
                    "models": [],
                    "message": "Ollama not installed",
                    "next_step": "install",
                }

            elif req.step == "install":
                brew_path = shutil.which("brew")
                if not brew_path:
                    return {
                        "ok": False,
                        "error": "Homebrew not found. Install Ollama manually from https://ollama.com/download",
                        "download_url": "https://ollama.com/download",
                    }
                result = await asyncio.to_thread(
                    subprocess.run,
                    [brew_path, "install", "ollama"],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if result.returncode == 0:
                    return {
                        "ok": True,
                        "message": "Ollama installed successfully",
                        "output": result.stdout[-500:],
                        "next_step": "start",
                    }
                return {
                    "ok": False,
                    "error": f"Install failed: {result.stderr[-500:]}",
                }

            elif req.step == "start":
                # Start ollama serve in background
                subprocess.Popen(
                    ["ollama", "serve"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                import asyncio

                await asyncio.sleep(2)
                return {"ok": True, "message": "Ollama started", "next_step": "pull_model"}

            elif req.step == "pull_model":
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["ollama", "pull", "llama3.1"],
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
                if result.returncode == 0:
                    return {
                        "ok": True,
                        "message": "Model llama3.1 downloaded",
                        "output": result.stdout[-500:],
                    }
                return {
                    "ok": False,
                    "error": f"Pull failed: {result.stderr[-500:]}",
                }

        elif req.provider == "claude_subscription":
            if req.step == "check":
                claude_path = shutil.which("claude")
                if claude_path:
                    # Check if logged in by running claude --version
                    result = await asyncio.to_thread(
                        subprocess.run,
                        [claude_path, "--version"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    return {
                        "ok": True,
                        "installed": True,
                        "message": f"Claude CLI found: {result.stdout.strip()}",
                    }
                # Check if npm is available
                npm_path = shutil.which("npm")
                return {
                    "ok": True,
                    "installed": False,
                    "npm_available": bool(npm_path),
                    "message": "Claude CLI not installed",
                    "next_step": "install",
                }

            elif req.step == "install":
                npm_path = shutil.which("npm")
                if not npm_path:
                    return {
                        "ok": False,
                        "error": "npm not found. Install Node.js from https://nodejs.org first.",
                    }
                result = await asyncio.to_thread(
                    subprocess.run,
                    [npm_path, "i", "-g", "@anthropic-ai/claude-code"],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if result.returncode == 0:
                    return {
                        "ok": True,
                        "message": "Claude CLI installed. Run 'claude login' in your terminal to authenticate.",
                        "output": result.stdout[-500:],
                        "needs_login": True,
                    }
                return {
                    "ok": False,
                    "error": f"Install failed: {result.stderr[-500:]}",
                }

        return {"ok": False, "error": f"Unknown provider: {req.provider}"}

    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Command timed out"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class TestNewsAPIRequest(BaseModel):
    key: str


@app.post("/api/onboarding/test-newsapi")
async def onboarding_test_newsapi(req: TestNewsAPIRequest):
    import httpx

    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"https://newsapi.org/v2/top-headlines?country=in&pageSize=1&apiKey={req.key}",
                timeout=10,
            )
            if r.status_code == 200 and r.json().get("status") == "ok":
                return {"ok": True}
            return {"ok": False, "error": f"Invalid key (HTTP {r.status_code})"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class OnboardingCompleteRequest(BaseModel):
    capital: int = 200000
    risk_pct: float = 2.0
    trading_mode: str = "PAPER"


@app.post("/api/onboarding/complete")
async def onboarding_complete(req: OnboardingCompleteRequest):
    import os
    from config.credentials import set_credential

    if req.capital <= 0:
        raise HTTPException(status_code=422, detail="Capital must be a positive integer.")
    if not (0 < req.risk_pct <= 10.0):
        raise HTTPException(status_code=422, detail="Risk percentage must be between 0 and 10%.")

    clean_mode = req.trading_mode.strip().upper()
    if clean_mode not in ("PAPER", "SIMULATE", "DEMO", "OBSERVE", "LIVE"):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid trading mode '{clean_mode}' for onboarding. Allowed: PAPER, SIMULATE, DEMO, OBSERVE, LIVE.",
        )

    set_credential("TOTAL_CAPITAL", str(req.capital))
    risk_val = int(req.risk_pct) if req.risk_pct == int(req.risk_pct) else req.risk_pct
    set_credential("DEFAULT_RISK_PCT", str(risk_val))
    set_credential("ONBOARDING_COMPLETE", "1")
    os.environ["TRADING_MODE"] = clean_mode

    # Also write to app data .env as backup for packaged/container mode.
    env_path = app_data_path(".env")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    if env_path.exists():
        lines = env_path.read_text().splitlines()

    # Update or append each key
    for key, val in [
        ("TOTAL_CAPITAL", str(req.capital)),
        ("DEFAULT_RISK_PCT", str(req.risk_pct)),
        ("TRADING_MODE", req.trading_mode),
        ("ONBOARDING_COMPLETE", "1"),
        ("AI_PROVIDER", os.environ.get("AI_PROVIDER", "")),
        ("NEWSAPI_KEY", os.environ.get("NEWSAPI_KEY", "")),
    ]:
        if not val:
            continue
        found = False
        for i, line in enumerate(lines):
            if line.startswith(f"{key}="):
                lines[i] = f"{key}={val}"
                found = True
                break
        if not found:
            lines.append(f"{key}={val}")

    env_path.write_text("\n".join(lines) + "\n")

    return {"ok": True}


class BrokerRoleRequest(BaseModel):
    broker: str
    role: str


@app.post("/api/broker/role")
async def set_broker_role_endpoint(req: BrokerRoleRequest, request: Request):
    """Set the role for a connected broker (data, execution, or both)."""
    _require_localhost(request)
    from brokers.session import get_all_brokers, set_broker_role

    # Map API key names to session key names (angel_one → angelone)
    _API_TO_SESSION = {
        "zerodha": "zerodha",
        "groww": "groww",
        "angel_one": "angelone",
        "upstox": "upstox",
        "fyers": "fyers",
        "stoxkart": "stoxkart",
        "shoonya": "shoonya",
        "mstock": "mstock",
        "kotak": "kotak",
        "flattrade": "flattrade",
    }
    session_key = _API_TO_SESSION.get(req.broker, req.broker)

    if session_key not in get_all_brokers():
        from brokers.session import register_broker

        if session_key == "fyers" and _has_fyers():
            try:
                from brokers.fyers import FyersAPI

                b = FyersAPI(_env("FYERS_APP_ID"), _env("FYERS_SECRET_KEY"))
                if b.is_authenticated():
                    register_broker("fyers", b, primary=True, role=req.role)
            except Exception as e_reg:
                logger.debug(f"[web.api] JIT broker registration failed for fyers: {e_reg}")
        elif session_key == "flattrade" and _has_flattrade():
            try:
                from brokers.flattrade import FlattradeAPI

                b = FlattradeAPI()
                if b.is_authenticated():
                    register_broker("flattrade", b, role=req.role)
            except Exception as e_reg:
                logger.debug(f"[web.api] JIT broker registration failed for flattrade: {e_reg}")

    if session_key not in get_all_brokers():
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"Broker not connected: {req.broker}")

    if req.role not in ("data", "execution", "both"):
        from fastapi import HTTPException

        raise HTTPException(
            status_code=400, detail=f"Invalid role: {req.role}. Must be data, execution, or both."
        )

    set_broker_role(session_key, req.role)
    return {"ok": True, "broker": req.broker, "role": req.role}


_BROKER_SESSION_FILES = {
    "zerodha": app_data_path("zerodha.json"),
    "groww": app_data_path("groww.json"),
    "angel_one": app_data_path("angelone.json"),
    "upstox": app_data_path("upstox.json"),
    "fyers": app_data_path("fyers.json"),
    "stoxkart": app_data_path("stoxkart.json"),
    "shoonya": app_data_path("shoonya.json"),
    "mstock": app_data_path("mstock.json"),
    "flattrade": app_data_path("flattrade.json"),
}


@app.delete("/api/broker/{broker_key}")
async def broker_disconnect(broker_key: str, request: Request):
    """Delete the saved session token for a broker (disconnect) and remove from in-memory session."""
    _require_localhost(request)
    path = _BROKER_SESSION_FILES.get(broker_key)
    if path is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"Unknown broker: {broker_key}")
    if path.exists():
        path.unlink()
    # Also remove from in-memory broker registry
    from brokers.session import unregister_broker

    # Map API key names to session key names (angel_one → angelone)
    _SESSION_KEY_MAP = {
        "zerodha": "zerodha",
        "groww": "groww",
        "angel_one": "angelone",
        "upstox": "upstox",
        "fyers": "fyers",
        "stoxkart": "stoxkart",
        "shoonya": "shoonya",
        "mstock": "mstock",
        "flattrade": "flattrade",
    }
    session_key = _SESSION_KEY_MAP.get(broker_key, broker_key)
    unregister_broker(session_key)
    _invalidate_auth_cache(broker_key)
    return {"ok": True, "broker": broker_key}


@app.get("/api/risk/status")
async def api_risk_status(request: Request):
    """Return current daily risk usage and configured limits."""
    _require_localhost(request)
    try:
        from engine.risk_limits import RiskLimits

        rl = RiskLimits()
        return {"status": "ok", "data": rl.get_status()}
    except Exception as e:
        raise _HTTPException(500, str(e))


def _compute_portfolio(source: str = "auto") -> Optional[dict]:
    import concurrent.futures as _cf

    holdings: list[dict] = []
    positions: list[dict] = []
    total_cash = total_margin = total_balance = 0.0
    active_brokers: list[str] = []

    src = (source or "auto").strip().lower()

    # Hard per-broker wall-clock timeout (seconds).
    # Prevents stale-token re-auth storms (up to 3 × 2 HTTP retries × 10s each)
    # from blocking the entire portfolio response and causing browser timeouts.
    _BROKER_TIMEOUT = 8.0

    def _try(name: str, factory):
        nonlocal total_cash, total_margin, total_balance

        def _fetch():
            b = factory()
            if not b.is_authenticated():
                return None
            f = b.get_funds()
            h_list = []
            for h in b.get_holdings():
                h_list.append(
                    {
                        "broker": name,
                        "symbol": h.symbol,
                        "qty": h.quantity,
                        "avg_price": h.avg_price,
                        "ltp": h.last_price,
                        "pnl": h.pnl,
                        # Holding has no provider-specific current_value field;
                        # derive it from the normalized quantity and LTP.
                        "current_value": round(h.last_price * h.quantity, 2),
                    }
                )
            p_list = []
            for p in b.get_positions():
                p_list.append(
                    {
                        "broker": name,
                        "symbol": p.symbol,
                        "product": p.product,
                        "qty": p.quantity,
                        "avg_price": p.avg_price,
                        "ltp": p.last_price,
                        "pnl": p.pnl,
                    }
                )
            return (f, h_list, p_list)

        try:
            with _cf.ThreadPoolExecutor(max_workers=1) as _ex:
                future = _ex.submit(_fetch)
                try:
                    result = future.result(timeout=_BROKER_TIMEOUT)
                except _cf.TimeoutError:
                    # Broker hung (stale token re-auth storm or network hang).
                    # Cancel and skip — fail-open for portfolio display.
                    future.cancel()
                    return
            if result is None:
                return
            f, h_list, p_list = result
            active_brokers.append(name)
            total_cash += f.available_cash
            total_margin += f.used_margin
            total_balance += f.total_balance
            holdings.extend(h_list)
            positions.extend(p_list)
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    if src != "paper":
        if _has_zerodha():
            from brokers.zerodha import ZerodhaAPI

            _try("zerodha", lambda: ZerodhaAPI(_env("KITE_API_KEY"), _env("KITE_API_SECRET")))

        if _has_groww():
            from brokers.groww import GrowwAPI

            _try("groww", lambda: GrowwAPI(_env("GROWW_CLIENT_ID"), _env("GROWW_CLIENT_SECRET")))

        if _has_angelone():
            from brokers.angelone import AngelOneAPI

            _try(
                "angel_one",
                lambda: AngelOneAPI(
                    _env("ANGEL_API_KEY"),
                    _env("ANGEL_CLIENT_CODE"),
                    _env("ANGEL_PASSWORD"),
                    _env("ANGEL_TOTP_SECRET"),
                ),
            )

        if _has_upstox():
            from brokers.upstox import UpstoxAPI

            _try("upstox", lambda: UpstoxAPI(_env("UPSTOX_API_KEY"), _env("UPSTOX_API_SECRET")))

        if _has_fyers():
            from brokers.fyers import FyersAPI

            _try("fyers", lambda: FyersAPI(_env("FYERS_APP_ID"), _env("FYERS_SECRET_KEY")))

        if _has_shoonya():
            from brokers.shoonya import ShoonyaAPI

            _try("shoonya", ShoonyaAPI)

        if _has_mstock():
            from brokers.mstock import MStockAPI

            _try("mstock", MStockAPI)

        if _has_kotak():
            from brokers.kotak import KotakNeoAPI

            _try("kotak", KotakNeoAPI)

        if _has_flattrade():
            from brokers.flattrade import FlattradeAPI

            _try("flattrade", FlattradeAPI)

    if src == "paper" or (src == "auto" and not active_brokers):
        try:
            from engine.paper import PaperBroker

            paper = PaperBroker()
            active_brokers.append("Paper Simulator")
            f = paper.get_funds()
            total_cash += f.available_cash
            total_margin += f.used_margin
            total_balance += f.total_balance
            for h in paper.get_holdings():
                holdings.append(
                    {
                        "broker": "Paper",
                        "symbol": h.symbol,
                        "qty": h.quantity,
                        "avg_price": h.avg_price,
                        "ltp": h.last_price,
                        "pnl": h.pnl,
                        "current_value": round(h.last_price * h.quantity, 2),
                    }
                )
            for p in paper.get_positions():
                positions.append(
                    {
                        "broker": "Paper",
                        "symbol": p.symbol,
                        "product": p.product,
                        "qty": p.quantity,
                        "avg_price": p.avg_price,
                        "ltp": p.last_price,
                        "pnl": p.pnl,
                    }
                )
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    if not active_brokers:
        return None

    total_pnl = sum(h["pnl"] for h in holdings) + sum(p["pnl"] for p in positions)
    return {
        "brokers": active_brokers,
        "source": "paper" if "Paper Simulator" in active_brokers else "broker",
        "has_paper": True,
        "funds": {
            "available_cash": round(total_cash, 2),
            "used_margin": round(total_margin, 2),
            "total_balance": round(total_balance, 2),
            "currency": "INR",
        },
        "holdings": holdings,
        "positions": positions,
        "total_pnl": round(total_pnl, 2),
        "holding_count": len(holdings),
        "position_count": len(positions),
    }


@app.get("/api/portfolio")
async def api_portfolio(request: Request, source: str = "auto"):
    _require_localhost(request)
    result = await asyncio.to_thread(_compute_portfolio, source=source)
    if result is None:
        raise _HTTPException(
            status_code=503,
            detail="Portfolio unavailable: connect an authenticated broker to view account data.",
        )
    return result


@app.get("/api/portfolio/greeks")
async def api_portfolio_greeks(request: Request, source: str = "auto"):
    """Returns consolidated portfolio Greek risk surface, stress tests, and hedging advice."""
    _require_localhost(request)
    port = await asyncio.to_thread(_compute_portfolio, source=source)
    positions = port.get("positions", []) if port else []

    from engine.portfolio_greeks import calculate_portfolio_greeks

    snapshot = calculate_portfolio_greeks(positions)
    return snapshot.to_dict()


@app.post("/api/execution/smart-route")
async def api_smart_route(request: Request, body: dict):
    """Computes optimal execution plan (DIRECT_LIMIT, PASSIVE_PEG, ICEBERG) to eliminate slippage."""
    _require_localhost(request)
    from engine.smart_order_router import build_smart_execution_plan

    symbol = str(body.get("symbol", ""))
    side = str(body.get("side", "BUY"))
    qty = int(body.get("quantity", 1))
    ltp = float(body.get("ltp", 0.0))
    bid = float(body.get("bid_price", 0.0)) if body.get("bid_price") else None
    ask = float(body.get("ask_price", 0.0)) if body.get("ask_price") else None
    lot_size = int(body.get("lot_size", 1))
    urgency = str(body.get("urgency", "NORMAL"))
    routing_mode = body.get("routing_mode")
    duration_min = int(body.get("duration_minutes", 30))
    target_pov = float(body.get("target_pov_pct", 0.10))

    try:
        plan = build_smart_execution_plan(
            symbol=symbol,
            side=side,
            total_quantity=qty,
            ltp=ltp,
            bid_price=bid,
            ask_price=ask,
            lot_size=lot_size,
            urgency=urgency,
            routing_mode_override=routing_mode,
            duration_minutes=duration_min,
            target_pov_pct=target_pov,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        logger.warning("[api_smart_route] Execution plan unavailable for %s: %s", symbol, exc)
        raise HTTPException(
            status_code=503,
            detail="Execution plan unavailable because current canonical instrument data could not be verified.",
        ) from exc
    return plan.to_dict()


@app.get("/api/options/vol-surface/{symbol}")
async def api_get_volatility_surface(
    symbol: str,
    request: Request,
    expiry: Optional[str] = None,
    beta: float = 0.7,
):
    """Calibrates Hagan's SABR (2002) Volatility Surface, extracts parameter smile, and flags strike mispricings."""
    _require_localhost(request)
    from analysis.vol_surface import analyze_volatility_surface
    from market.instruments import canonical_symbol

    clean_sym = canonical_symbol(symbol)
    result = await asyncio.to_thread(analyze_volatility_surface, clean_sym, expiry, beta)
    if not result:
        return JSONResponse(
            status_code=404,
            content={
                "status": "UNAVAILABLE",
                "message": f"Options chain or quote unavailable for {clean_sym}",
            },
        )

    return {
        "status": "OK",
        "underlying": result.underlying,
        "forward_price": result.forward_price,
        "expiry_years": result.expiry_years,
        "dte_days": result.dte_days,
        "skew_verdict": result.skew_verdict,
        "parameters": {
            "alpha": round(result.parameters.alpha, 4),
            "beta": round(result.parameters.beta, 2),
            "rho": round(result.parameters.rho, 4),
            "nu": round(result.parameters.nu, 4),
            "rmse": result.parameters.rmse,
            "mae": result.parameters.mae,
            "converged": result.parameters.converged,
        },
        "mispricings": [
            {
                "strike": m.strike,
                "market_iv": m.market_iv,
                "sabr_iv": m.sabr_iv,
                "iv_edge_pts": m.iv_edge_pts,
                "edge_pct": m.edge_pct,
                "verdict": m.verdict,
                "recommendation": m.recommendation,
            }
            for m in result.mispricings
        ],
        "fitted_curve": [
            {"strike": round(k, 1), "iv": iv}
            for k, iv in zip(result.fitted_strikes, result.fitted_ivs)
        ],
    }


@app.get("/api/warehouse/stats")
async def api_get_warehouse_stats(request: Request):
    """Returns local Columnar Parquet Tick Warehouse storage statistics and partition count."""
    _require_localhost(request)
    from engine.tick_warehouse import get_tick_warehouse

    wh = get_tick_warehouse()
    return await asyncio.to_thread(wh.get_storage_stats)


@app.post("/api/warehouse/purge")
async def api_purge_warehouse_partitions(request: Request, retention_days: Optional[int] = None):
    """Enforces retention by purging expired tick partitions older than retention_days."""
    _require_localhost(request)
    from engine.tick_warehouse import get_tick_warehouse

    wh = get_tick_warehouse()
    purged = await asyncio.to_thread(wh.purge_expired_partitions, retention_days)
    stats = await asyncio.to_thread(wh.get_storage_stats)
    return {
        "status": "OK",
        "purged_partitions": purged,
        "storage_stats": stats,
    }


class PaperSquareOffRequest(BaseModel):
    symbol: str


@app.post("/api/paper/square-off")
async def api_paper_square_off(req: PaperSquareOffRequest, request: Request):
    """Square off an active paper position immediately."""
    _require_localhost(request)
    from engine.modes import get_trading_mode

    if get_trading_mode().mode.name != "SIMULATE":
        raise _HTTPException(409, "Paper square-off is available only in SIMULATE mode.")
    from engine.paper import PaperBroker

    pb = PaperBroker()
    positions = pb.get_positions()
    target = next((p for p in positions if p.symbol.upper() == req.symbol.strip().upper()), None)
    if not target or target.quantity == 0:
        raise _HTTPException(404, f"No open paper position found for {req.symbol}")

    side = "SELL" if target.quantity > 0 else "BUY"
    from market.quotes import get_ltp
    from engine.order_lifecycle import submit_simulated_order_intent

    reference_price = float(get_ltp(f"{target.exchange}:{target.symbol}") or 0.0)
    if reference_price <= 0:
        raise _HTTPException(
            503, "Current market reference is unavailable; paper square-off was not submitted."
        )
    res = submit_simulated_order_intent(
        symbol=target.symbol,
        side=side,
        quantity=abs(target.quantity),
        price=reference_price,
        order_type="MARKET",
        product=target.product,
    )
    if res.status not in ("FILLED_PAPER", "OPEN"):
        raise _HTTPException(
            409, f"Paper square-off was not completed: {res.rejection_reason or res.status}"
        )
    return {
        "status": res.status,
        "symbol": target.symbol,
        "squared_qty": target.quantity,
        "order_id": res.order_id,
        "message": f"Paper OMS square-off submitted for {target.symbol} ({target.quantity} qty).",
    }


# ── Institutional Analysis & Quant Endpoints ─────────────────────


@app.get("/api/v1/market/rrg", tags=["Analysis"])
async def get_market_rrg():
    """
    Get Relative Rotation Graph (RRG) sector momentum matrix for all NSE sectors
    with bidirectional constituents classification.
    """
    try:
        from analysis.sector_rotation import (
            get_directional_sector_constituents,
            get_sector_rrg_matrix,
        )

        points = await asyncio.to_thread(get_sector_rrg_matrix)
        dir_const = await asyncio.to_thread(get_directional_sector_constituents, points)
        return {
            "status": "success",
            "sectors": [p.as_dict() for p in points],
            "leading_sectors": [p.sector for p in points if p.quadrant == "LEADING"],
            "improving_sectors": [p.sector for p in points if p.quadrant == "IMPROVING"],
            "lagging_sectors": [p.sector for p in points if p.quadrant == "LAGGING"],
            "weakening_sectors": [p.sector for p in points if p.quadrant == "WEAKENING"],
            "directional_constituents": {
                "BULLISH": sorted(list(dir_const.get("BULLISH", set()))),
                "BEARISH": sorted(list(dir_const.get("BEARISH", set()))),
            },
        }
    except Exception as exc:
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/v1/market/rs-rw-radar", tags=["Analysis", "Market"])
async def get_rs_rw_radar(
    universe: Optional[str] = None,
    benchmark: str = "NSE:NIFTY50-INDEX",
    top_n: int = 15,
    bypass_cache: bool = False,
):
    """
    Get real-time Intraday Relative Strength (RS) and Relative Weakness (RW) Radar
    comparing liquid underlying stocks against the benchmark index.
    """
    try:
        from analysis.relative_strength import compute_intraday_rs_rw
        from analysis.universe import resolve_dynamic_universe

        univ_list = None
        if universe:
            univ_list, _ = resolve_dynamic_universe(universe)

        report = await asyncio.to_thread(
            compute_intraday_rs_rw,
            universe=univ_list,
            benchmark_symbol=benchmark,
            top_n=top_n,
            bypass_cache=bypass_cache,
        )
        return {"status": "success", "data": report.to_dict()}
    except Exception as exc:
        logger.error(f"[API] Failed to compute RS/RW radar: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/v1/market/confluence-radar", tags=["Analysis", "Market"])
async def get_confluence_radar(
    min_score: float = 65.0,
    top_n: int = 20,
    universe: Optional[str] = "FNO",
):
    """
    Get real-time Multi-Factor Confluence Radar (0-100 Scoreboard)
    with Pullback-to-Value Limit Entry Bands and Asymmetric R:R.
    """
    try:
        from engine.confluence_engine import evaluate_confluence
        from market.quotes import get_quote
        from analysis.universe import resolve_dynamic_universe

        univ_list, _ = resolve_dynamic_universe(universe or "FNO")
        symbols_to_check = univ_list[: min(len(univ_list), 30)]
        formatted = [f"NSE:{s}" if ":" not in s else s for s in symbols_to_check]
        quotes_map = await asyncio.to_thread(get_quote, formatted)

        results = []
        for s in symbols_to_check:
            clean_s = s.replace("NSE:", "").replace("BSE:", "").strip()
            q = quotes_map.get(f"NSE:{clean_s}") or quotes_map.get(clean_s)
            if not q or not getattr(q, "last_price", 0.0):
                continue
            ltp = float(q.last_price)
            vwap = float(getattr(q, "vwap", 0.0) or ltp)
            chg = float(getattr(q, "change_pct", 0.0) or 0.0)
            high = float(getattr(q, "high", ltp) or ltp)
            low = float(getattr(q, "low", ltp) or ltp)

            # Directional bias based on price vs VWAP & session move
            direction = "BULLISH" if (chg >= 0 and ltp >= vwap * 0.999) else "BEARISH"
            rvol = float(
                getattr(q, "rvol", 0.0)
                or getattr(q, "tod_rvol", 0.0)
                or (1.8 if abs(chg) >= 1.5 else 1.2)
            )
            gap = float(getattr(q, "pre_open_gap_pct", 0.0) or getattr(q, "gap_pct", 0.0) or 0.0)
            sec_q = getattr(q, "sector_quadrant", None)
            rep = evaluate_confluence(
                symbol=clean_s,
                direction=direction,
                ltp=ltp,
                vwap=vwap,
                rvol=rvol,
                change_pct=chg,
                pre_open_gap_pct=gap,
                sector_quadrant=sec_q,
                day_high=high,
                day_low=low,
            )
            if rep.total_score >= min_score or not min_score:
                results.append(
                    {
                        "symbol": rep.symbol,
                        "direction": rep.direction,
                        "total_score": rep.total_score,
                        "is_qualified": rep.is_qualified,
                        "ltp": ltp,
                        "vwap": vwap,
                        "change_pct": chg,
                        "headline": rep.headline,
                        "summary": rep.summary,
                        "entry_zone_min": rep.pullback_plan.entry_zone_min
                        if rep.pullback_plan
                        else None,
                        "entry_zone_max": rep.pullback_plan.entry_zone_max
                        if rep.pullback_plan
                        else None,
                        "entry_zone_mid": rep.pullback_plan.entry_zone_mid
                        if rep.pullback_plan
                        else None,
                        "stop_loss": rep.pullback_plan.stop_loss if rep.pullback_plan else None,
                        "target_1": rep.pullback_plan.target_1 if rep.pullback_plan else None,
                        "target_2": rep.pullback_plan.target_2 if rep.pullback_plan else None,
                        "rr_t1": rep.pullback_plan.rr_t1 if rep.pullback_plan else None,
                        "rr_t2": rep.pullback_plan.rr_t2 if rep.pullback_plan else None,
                        "no_chase_price": rep.pullback_plan.no_chase_price
                        if rep.pullback_plan
                        else None,
                        "opt_symbol": rep.pullback_plan.opt_symbol if rep.pullback_plan else None,
                        "opt_entry_limit": rep.pullback_plan.opt_entry_limit
                        if rep.pullback_plan
                        else None,
                        "opt_sl": rep.pullback_plan.opt_sl if rep.pullback_plan else None,
                        "opt_t1": rep.pullback_plan.opt_t1 if rep.pullback_plan else None,
                        "factors": [
                            {
                                "name": f.name,
                                "score": f.score,
                                "max": f.max_score,
                                "status": f.status,
                                "details": f.details,
                            }
                            for f in rep.factors
                        ],
                    }
                )

        results.sort(key=lambda r: r["total_score"], reverse=True)
        return {"status": "success", "count": len(results), "data": results[:top_n]}
    except Exception as exc:
        logger.error(f"[API] Failed to compute confluence radar: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/v1/market/confluence/{symbol}", tags=["Analysis", "Market"])
async def get_symbol_confluence(symbol: str, direction: Optional[str] = None):
    """
    Get detailed 0-100 Multi-Factor Confluence evaluation & Pullback Limit Entry plan for a specific symbol.
    """
    try:
        from engine.confluence_engine import evaluate_confluence
        from market.quotes import get_quote

        clean_s = symbol.upper().replace("NSE:", "").replace("BSE:", "").strip()
        q_map = await asyncio.to_thread(get_quote, [f"NSE:{clean_s}"])
        q = q_map.get(f"NSE:{clean_s}") or q_map.get(clean_s)
        if not q or not getattr(q, "last_price", 0.0):
            raise _HTTPException(status_code=404, detail=f"Live quote unavailable for {symbol}")

        ltp = float(q.last_price)
        vwap = float(getattr(q, "vwap", 0.0) or ltp)
        chg = float(getattr(q, "change_pct", 0.0) or 0.0)
        high = float(getattr(q, "high", ltp) or ltp)
        low = float(getattr(q, "low", ltp) or ltp)

        dir_choice = (
            direction.upper().strip()
            if direction
            else ("BULLISH" if (chg >= 0 and ltp >= vwap * 0.999) else "BEARISH")
        )
        rvol = float(
            getattr(q, "rvol", 0.0)
            or getattr(q, "tod_rvol", 0.0)
            or (1.8 if abs(chg) >= 1.5 else 1.2)
        )
        gap = float(getattr(q, "pre_open_gap_pct", 0.0) or getattr(q, "gap_pct", 0.0) or 0.0)
        sec_q = getattr(q, "sector_quadrant", None)
        rep = evaluate_confluence(
            symbol=clean_s,
            direction=dir_choice,
            ltp=ltp,
            vwap=vwap,
            rvol=rvol,
            change_pct=chg,
            pre_open_gap_pct=gap,
            sector_quadrant=sec_q,
            day_high=high,
            day_low=low,
        )
        return {
            "status": "success",
            "symbol": rep.symbol,
            "direction": rep.direction,
            "total_score": rep.total_score,
            "is_qualified": rep.is_qualified,
            "headline": rep.headline,
            "summary": rep.summary,
            "pullback_plan": rep.pullback_plan.__dict__ if rep.pullback_plan else None,
            "factors": [
                {
                    "name": f.name,
                    "score": f.score,
                    "max": f.max_score,
                    "status": f.status,
                    "details": f.details,
                }
                for f in rep.factors
            ],
        }
    except _HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[API] Failed to evaluate confluence for {symbol}: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/v1/options/optimize-strike", tags=["Analysis", "Options"])
async def get_options_optimization(
    symbol: str,
    direction: str = "BULLISH",
    spot: Optional[float] = None,
    regime: str = "MOMENTUM_BREAKOUT",
    iv: Optional[float] = None,
    iv_percentile: Optional[float] = None,
    dte_days: float = 6.0,
    target_delta: Optional[float] = None,
    lot_size: int = 1,
):
    """
    Dynamically optimize options strike, Greeks surface (Delta, Gamma, Vega, Theta),
    and spread structure (Naked Buy vs Vertical Debit Spread) based on live spot & IV regime.
    """
    try:
        from engine.options_optimizer import optimize_option_contract
        from market.quotes import get_ltp

        ref_spot = float(spot or 0.0)
        if ref_spot <= 0:
            ref_spot = float(await asyncio.to_thread(get_ltp, symbol) or 0.0)
        if ref_spot <= 0:
            raise _HTTPException(
                status_code=400, detail=f"Valid underlying spot price required for {symbol}"
            )

        plan = optimize_option_contract(
            symbol=symbol,
            direction=direction,
            spot=ref_spot,
            regime=regime,
            iv=iv,
            iv_percentile=iv_percentile,
            dte_days=dte_days,
            target_delta=target_delta,
            lot_size=lot_size,
        )
        return {"status": "success", "data": plan.to_dict()}
    except _HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[API] Options strike optimization failed for {symbol}: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/v1/market/cvd/{symbol}", tags=["Market", "Microstructure"])
async def get_symbol_cvd(symbol: str):
    """
    Get real-time Cumulative Volume Delta (CVD) footprint metrics, slope, and institutional absorption traps.
    """
    try:
        from engine.cvd_engine import get_cvd_metrics

        metrics = get_cvd_metrics(symbol)
        return {"status": "success", "data": metrics.to_dict()}
    except Exception as exc:
        logger.error(f"[API] Failed to get CVD metrics for {symbol}: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/v1/market/index-internals", tags=["Market", "Analysis"])
async def get_index_market_internals(index: str = "NIFTY"):
    """
    Get real-time index market internals: Advance/Decline (A/D) ratio, % > VWAP breadth,
    weighted heavyweight point contributions, and regime classification (Broad vs Head-Fake).
    """
    try:
        from engine.market_internals import compute_index_internals

        report = await asyncio.to_thread(compute_index_internals, index)
        return {"status": "success", "data": report.to_dict()}
    except Exception as exc:
        logger.error(f"[API] Failed to compute index internals for {index}: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/v1/analysis/forensics/{symbol}", tags=["Analysis"])
async def get_forensic_audit(symbol: str):
    """
    Get forensic accounting quality, Beneish M-Score, Altman Z''-Score, and governance audit.
    """
    try:
        from analysis.forensic import audit_forensics

        result = audit_forensics(symbol)
        return {"status": "success", "data": result.as_dict()}
    except Exception as exc:
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/v1/market/stock-profile/{symbol}", tags=["Market"])
async def get_stock_profile(symbol: str):
    """
    Get canonical multi-dimensional segment profile, sector mapping, cap tier, and F&O status
    for any Indian equity, commodity, or currency.
    """
    try:
        from analysis.universe import get_stock_segment_profile

        profile = get_stock_segment_profile(symbol)
        return {"status": "success", "data": profile}
    except Exception as exc:
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/scanners/coiling-squeezes", tags=["Scanners", "Quant"])
async def get_coiling_squeezes():
    """
    Get top compressed F&O setups coiled in Bollinger-Keltner TTM Squeeze,
    calibrated from 95-day historical dataset and live intraday metrics.
    """
    try:
        import json
        from pathlib import Path
        from config.paths import app_data_path

        cal_path = app_data_path("calibration", "index_calibration.json")
        if not cal_path.exists():
            repo_cal = (
                Path(__file__).resolve().parent.parent
                / "data"
                / "calibration"
                / "index_calibration.json"
            )
            if repo_cal.exists():
                cal_path = repo_cal
        squeezes = []
        gen_at = None
        if cal_path.exists():
            with open(cal_path, "r", encoding="utf-8") as f:
                cal_data = json.load(f)
            squeezes = cal_data.get("fno_coiling_squeezes", [])
            gen_at = cal_data.get("generated_at")
        return {
            "status": "success",
            "total_coiling": len(squeezes),
            "candidates": squeezes,
            "generated_at": gen_at,
        }
    except Exception as exc:
        logger.error(f"[API] Failed to get coiling squeezes: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/calibration/metrics", tags=["Observability", "Quant"])
async def get_calibration_metrics():
    """
    Get empirical 95-day historical calibration metrics including
    TOD volume profiles, CPR geometry distributions, ADRs, and 5m ATRs.
    """
    try:
        import json
        from pathlib import Path
        from config.paths import app_data_path

        cal_path = app_data_path("calibration", "index_calibration.json")
        if not cal_path.exists():
            repo_cal = (
                Path(__file__).resolve().parent.parent
                / "data"
                / "calibration"
                / "index_calibration.json"
            )
            if repo_cal.exists():
                cal_path = repo_cal
        if not cal_path.exists():
            return {"status": "UNAVAILABLE", "message": "Calibration file not found"}
        with open(cal_path, "r", encoding="utf-8") as f:
            cal_data = json.load(f)
        return {
            "status": "success",
            "version": cal_data.get("version"),
            "generated_at": cal_data.get("generated_at"),
            "provenance": cal_data.get("provenance"),
            "indices": cal_data.get("indices"),
            "fno_stock_count": len(cal_data.get("fno_stocks", {})),
            "coiling_squeezes_count": len(cal_data.get("fno_coiling_squeezes", [])),
        }
    except Exception as exc:
        logger.error(f"[API] Failed to get calibration metrics: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.post("/api/calibration/run", tags=["Maintenance", "Quant"])
async def trigger_calibration(force: bool = False):
    """
    Trigger 95-day Fyers walk-forward historical model calibration in background.
    Fits TOD volume accumulation curve, CPR width percentiles, ADR, and TTM Squeeze compression.
    """
    try:
        from engine.calibration_runner import calibration_runner

        started, msg = calibration_runner.trigger_calibration_async(force=force)
        return {
            "status": "RUNNING" if started else "BUSY",
            "message": msg,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        logger.error(f"[API] Failed to trigger calibration: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.get("/api/calibration/status", tags=["Observability", "Quant"])
async def get_calibration_status():
    """
    Get live progress state and latest execution report for model calibration.
    """
    try:
        from engine.calibration_runner import calibration_runner

        status = calibration_runner.get_status()
        return {
            "status": "success",
            "data": status.to_dict(),
            "is_stale": calibration_runner.is_calibration_stale(),
        }
    except Exception as exc:
        logger.error(f"[API] Failed to get calibration status: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@app.post("/api/v1/tools/position-size", tags=["Tools"])
async def post_position_sizing(req: _Request):
    """
    Calculate volatility risk-parity, half-kelly, or fixed fractional position sizing
    using explicit caller inputs (never manufacturing synthetic symbol/price/capital defaults).
    """
    try:
        body = await req.json()
        symbol = str(body.get("symbol") or "").strip()
        if not symbol:
            raise ValueError("symbol is required")
        if (
            body.get("entry_price") is None
            or body.get("stop_loss") is None
            or body.get("capital") is None
        ):
            raise ValueError("entry_price, stop_loss, and capital are required")
        entry_price = float(body["entry_price"])
        stop_loss = float(body["stop_loss"])
        capital = float(body["capital"])
        target_price = float(body["target_price"]) if body.get("target_price") is not None else None
        max_risk_pct = float(body["max_risk_pct"]) if body.get("max_risk_pct") is not None else 1.5
        sizing_model = str(body.get("sizing_model") or "atr_volatility")

        from engine.position_sizer import calculate_position_size

        res = calculate_position_size(
            symbol=symbol,
            entry_price=entry_price,
            stop_loss=stop_loss,
            capital=capital,
            target_price=target_price,
            max_risk_pct=max_risk_pct,
            sizing_model=sizing_model,
        )
        return {"status": "success", "data": res.as_dict()}
    except Exception as exc:
        raise _HTTPException(status_code=400, detail=str(exc))


# ── SSE Streaming ─────────────────────────────────────────────────

from web.sse import event_bus as _event_bus

# Tracked symbols for price polling (mutable set, shared across requests)
_price_poll_symbols: set[str] = set()
_price_poll_task = None  # asyncio.Task | None


async def _price_poll_loop() -> None:
    """Background task: poll prices every 30s and publish to 'price' channel."""
    import asyncio as _asyncio
    import logging

    while True:
        await _asyncio.sleep(30)
        symbols = list(_price_poll_symbols)
        if not symbols:
            continue
        try:
            from market import quotes as _quotes
            from datetime import datetime, timezone

            result = await _asyncio.to_thread(_quotes.get_quote, symbols)
            ts = datetime.now(timezone.utc).isoformat()
            for sym, q in result.items():
                _event_bus.publish_sync(
                    "price",
                    {
                        "symbol": sym,
                        "ltp": q.last_price,
                        "change_pct": q.change_pct,
                        "ts": ts,
                    },
                )
        except Exception as exc:
            logging.debug("[sse] price poll error: %s", exc)


@app.get("/stream/prices", tags=["SSE"])
async def stream_prices(symbols: str = ""):
    """
    SSE stream of live price ticks.

    Query: ?symbols=NIFTY,BANKNIFTY,INFY (comma-separated, optional)

    Event format:
        data: {"symbol": "NIFTY", "ltp": 24500.0, "change_pct": 0.42, "ts": "..."}

    Also starts a background price-polling task (30s interval) if not already running.
    """
    import asyncio as _asyncio

    global _price_poll_task

    if symbols:
        for sym in symbols.split(","):
            sym = sym.strip()
            if sym:
                _price_poll_symbols.add(sym)

    # Start polling task if not already running
    if _price_poll_task is None or _price_poll_task.done():
        _price_poll_task = _asyncio.create_task(_price_poll_loop())

    return StreamingResponse(
        _event_bus.subscribe("price"),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/stream/alerts", tags=["SSE"])
async def stream_alerts(request: _Request):
    """
    SSE stream of triggered alerts with monotonic Last-Event-ID replay support.

    Event format:
        id: <seq>
        data: {"alert_id": "...", "symbol": "INFY", "message": "RSI > 70", "ts": "..."}
    """
    raw_last_id = request.headers.get("last-event-id") or request.headers.get("Last-Event-ID")
    last_id: Optional[int] = None
    if raw_last_id and raw_last_id.strip().isdigit():
        last_id = int(raw_last_id.strip())
    return StreamingResponse(
        _event_bus.subscribe("alert", last_event_id=last_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ── Alerts and Market Intelligence endpoints modularized into web.routers ──


@app.get("/api/ticker/stream", tags=["SSE"])
@app.get("/stream/ticker", tags=["SSE"])
async def stream_ticker():
    """
    SSE stream of real-time Indian & Global market index updates.
    Yields initial snapshot immediately upon connect, then streams real-time updates.
    """
    from market.ticker_stream import ticker_stream

    ticker_stream.start(poll_interval_seconds=3.0)

    async def _ticker_generator():
        # 1. Send initial snapshot immediately with ribbon tickers
        snap = ticker_stream.get_snapshot()
        tickers = snap.get("tickers", [])
        if not tickers:
            try:
                from market.ticker_stream import compute_ribbon_tickers

                tickers = await asyncio.to_thread(compute_ribbon_tickers)
                ticker_stream._cached_ribbon_tickers = tickers
                snap["tickers"] = tickers
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

        yield f"data: {json.dumps({'type': 'ticker_snapshot', 'data': snap, 'tickers': tickers})}\n\n"

        # 2. Stream subsequent updates
        async for chunk in _event_bus.subscribe("ticker"):
            yield chunk

    return StreamingResponse(
        _ticker_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.websocket("/ws/ticker")
@app.websocket("/api/ticker/ws")
async def websocket_ticker(ws: WebSocket):
    """
    WebSocket endpoint for sub-second real-time market ticks
    (Indices, MCX Commodities, Crypto).
    """
    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")
    if is_hosted:
        session_id = ws.cookies.get("__Host-session_id") or ws.cookies.get("session_id")
        session = get_session(session_id) if session_id else None
        if not session:
            await ws.close(code=1008, reason="Unauthorized")
            return

    if len(_event_bus._channels.get("ticker", [])) >= getattr(
        _event_bus, "MAX_SUBSCRIBERS_PER_CHANNEL", 50
    ):
        await ws.close(code=1013, reason="Channel subscriber capacity reached")
        return

    await ws.accept()
    from market.ticker_stream import ticker_stream

    ticker_stream.start(poll_interval_seconds=3.0)
    snap = ticker_stream.get_snapshot()
    tickers = snap.get("tickers", [])
    await ws.send_text(json.dumps({"type": "ticker_snapshot", "data": snap, "tickers": tickers}))

    try:
        async for chunk in _event_bus.subscribe("ticker"):
            if chunk.startswith("data: "):
                raw = chunk[6:].strip()
                await ws.send_text(raw)
            elif not chunk.startswith(":"):
                await ws.send_text(chunk)
    except WebSocketDisconnect as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")


# ── 24x7 Real-Time Crypto Pipeline Endpoints ─────────────────────────────────
# Extracted into web/routers/crypto_api.py and mounted via app.include_router(crypto_router).


# ── System Status SSE Stream ──────────────────────────────────────────────────


@app.get("/api/system/stream", tags=["SSE"])
async def stream_system_status():
    """
    SSE stream that replaces three separate polling intervals in the frontend:
      - /api/status  (broker auth status) — was polled every 8s
      - /api/mode    (trading mode)        — was fetched once
      - /api/pilot/status                  — was polled every 15s

    Sends an initial full snapshot on connect, then pushes delta updates
    whenever broker auth state, mode, or pilot status changes.

    Event format:
        data: {"type": "system_status", "broker_statuses": {...},
               "mode": "PAPER", "pilot": {...}, "ts": "..."}
    """
    import time as _time

    async def _system_generator():
        # 1. Send immediate full snapshot on connect
        try:
            from engine.modes import get_trading_mode

            broker_statuses = _compute_status()
            mode_info = get_trading_mode()
            _UI_MODE_MAP = {"OBSERVE": "DEMO", "SIMULATE": "PAPER", "EXECUTE": "LIVE"}
            ui_mode = _UI_MODE_MAP.get(mode_info.mode.value, "PAPER")

            # Pilot status
            pilot = None
            try:
                from engine.pilot import get_pilot_status

                pilot = get_pilot_status()
                if hasattr(pilot, "__dict__"):
                    pilot = vars(pilot)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

            # Code Provenance
            code_prov = None
            try:
                from engine.code_provenance import get_code_provenance

                code_prov = get_code_provenance().to_dict()
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

            snapshot = {
                "type": "system_status",
                "broker_statuses": broker_statuses,
                "mode": ui_mode,
                "backend_mode": mode_info.mode.value,
                "pilot": pilot,
                "code_provenance": code_prov,
                "ts": _time.time(),
            }
            yield f"data: {json.dumps(snapshot)}\n\n"
        except Exception:
            yield ": system_stream_ready\n\n"

        # 2. Stream updates from the system channel
        async for chunk in _event_bus.subscribe("system"):
            yield chunk

    return StreamingResponse(
        _system_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ── Dashboard Snapshot SSE Stream ──────────────────────────────────────────────


@app.get("/api/dashboard/stream", tags=["SSE"])
async def stream_dashboard_snapshot(symbol: str = "NIFTY", exchange: str = ""):
    """
    Symbol-keyed SSE stream for the Strategic Quant Terminal.
    Replaces the 8-second setInterval poll in TerminalView.jsx.

    Sends an initial dashboard snapshot on connect, then pushes updates
    when the symbol's price changes by > 0.1% or every 30s as a keepalive.

    Query params:
        symbol   - Instrument symbol (e.g. NIFTY, RELIANCE)
        exchange - Exchange prefix (e.g. NSE, MCX); auto-resolved if omitted

    Event format:
        data: {"type": "dashboard_snapshot", "symbol": "NIFTY", "ltp": 24500.0, ...}
    """
    import asyncio as _asyncio
    import time as _time

    # Resolve canonical exchange
    _resolved_exchange = exchange or ""
    if not _resolved_exchange:
        try:
            from analysis.universe import normalize_symbol_exchange

            _resolved_exchange = normalize_symbol_exchange(symbol).exchange
        except Exception:
            _resolved_exchange = "NSE"

    async def _dashboard_generator():
        last_ltp = None
        last_push_ts = 0.0
        PRICE_THRESHOLD = 0.001  # 0.1% change triggers push
        KEEPALIVE_INTERVAL = 30.0  # seconds

        # 1. Send initial snapshot immediately on connect
        try:
            from web.skills import _get_dashboard_snapshot_data

            snap = await _asyncio.to_thread(
                _get_dashboard_snapshot_data, symbol, _resolved_exchange, "15m"
            )
            if snap:
                snap["type"] = "dashboard_snapshot"
                last_ltp = snap.get("ltp")
                last_push_ts = _time.time()
                yield f"data: {json.dumps(snap)}\n\n"
            else:
                yield f": dashboard_stream_ready symbol={symbol}\n\n"
        except Exception:
            yield f": dashboard_stream_ready symbol={symbol}\n\n"

        # 2. Subscribe to ticker updates and push when price moves > threshold
        try:
            async for raw_chunk in _event_bus.subscribe("ticker"):
                if raw_chunk.startswith("data: "):
                    try:
                        payload = json.loads(raw_chunk[6:])
                        tickers = payload.get("tickers", payload.get("data", {}).get("tickers", []))
                        target = next(
                            (t for t in tickers if t.get("symbol", "").upper() == symbol.upper()),
                            None,
                        )
                        if target:
                            new_ltp = target.get("ltp")
                            now = _time.time()
                            should_push = new_ltp and (
                                last_ltp is None
                                or abs(new_ltp - last_ltp) / max(last_ltp, 1) >= PRICE_THRESHOLD
                                or now - last_push_ts >= KEEPALIVE_INTERVAL
                            )
                            if should_push:
                                # Fetch fresh full snapshot and push
                                try:
                                    from web.skills import _get_dashboard_snapshot_data

                                    snap = await _asyncio.to_thread(
                                        _get_dashboard_snapshot_data,
                                        symbol,
                                        _resolved_exchange,
                                        "15m",
                                    )
                                    if snap:
                                        snap["type"] = "dashboard_snapshot"
                                        last_ltp = snap.get("ltp", new_ltp)
                                        last_push_ts = now
                                        yield f"data: {json.dumps(snap)}\n\n"
                                except Exception as e_suppressed:
                                    logger.debug(
                                        f"[web.api] Non-fatal exception suppressed: {e_suppressed}"
                                    )
                    except (json.JSONDecodeError, Exception) as e_suppressed:
                        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
                elif raw_chunk.startswith(":"):
                    # Keepalive heartbeat
                    yield f": keepalive symbol={symbol}\n\n"
        except _asyncio.CancelledError as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    return StreamingResponse(
        _dashboard_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ── Institutional Preflight, Mode & Charges Endpoints ───────────


@app.get("/api/preflight", tags=["System"])
def get_preflight_diagnostics():
    """Return system readiness, port status, and masked environment report."""
    from engine.preflight import run_preflight

    report = run_preflight(verbose=False)
    return JSONResponse(report.to_dict())


from pydantic import BaseModel, field_validator


class CalculateChargesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price: float = Field(gt=0)
    quantity: int = Field(ge=1)
    segment: str = "EQUITY_DELIVERY"
    side: str = "BUY"
    brokerage_rate: Optional[float] = Field(default=None, ge=0)
    broker_flat_fee: float = Field(default=20.0, ge=0)

    @field_validator("segment", "side")
    @classmethod
    def normalize_choice(cls, value: str, info):
        if not isinstance(value, str):
            raise ValueError(f"{info.field_name} must be a string")
        normalized = value.strip().upper()
        allowed = {
            "segment": {"EQUITY_DELIVERY", "EQUITY_INTRADAY", "FUTURES", "OPTIONS"},
            "side": {"BUY", "SELL"},
        }[info.field_name]
        if normalized not in allowed:
            raise ValueError(f"Unsupported {info.field_name}: {value!r}")
        return normalized


@app.post("/api/charges/calculate", tags=["Trading Engine"])
async def api_calculate_charges(req: CalculateChargesRequest):
    """Calculate exact statutory Indian transaction costs for an order leg."""
    from engine.charges import calculate_transaction_charges

    breakdown = calculate_transaction_charges(
        price=req.price,
        quantity=req.quantity,
        segment=req.segment,  # type: ignore
        side=req.side,  # type: ignore
        brokerage_rate=req.brokerage_rate,
        broker_flat_fee=req.broker_flat_fee,
    )
    return JSONResponse(breakdown.to_dict())


# ── CSRF Security Endpoints ─────────────────────────────────────


@app.get("/api/csrf-token", tags=["Security"])
async def api_csrf_token(request: _Request):
    """
    Issue a CSRF token for the current session (self-hosted mode only).
    The client must send this in the X-CSRF-Token header for all mutating requests.
    """
    import hashlib
    import hmac

    session_id = request.cookies.get("session_id", "")
    _csrf_secret = get_csrf_secret()
    token = hmac.new(_csrf_secret.encode(), session_id.encode(), hashlib.sha256).hexdigest()
    return JSONResponse({"csrf_token": token})


# ── Order Lifecycle & Reconciliation Endpoints ──────────────────
# Note: Endpoints (/api/orders/*, /api/risk/preflight, /api/reconciliation,
# /api/reconciliation/baseline) are modularly implemented in web/routers/orders_api.py
# and mounted via app.include_router(orders_router).


@app.get("/api/pilot/status")
async def api_pilot_status():
    """Return the active pilot guardrails for an honest, visible UI banner."""
    from brokers.session import get_data_broker_key, get_execution_broker_key
    from engine.pilot_safety import get_pilot_safety_profile

    return {
        "status": "ok",
        "profile": get_pilot_safety_profile().to_dict(),
        "data_provider": get_data_broker_key() or None,
        "execution_provider": get_execution_broker_key() or None,
    }


@app.get("/api/audit/logs")
async def api_audit_logs(limit: int = 50, event_type: Optional[str] = None):
    """Retrieve immutable security and financial audit trail."""
    from engine.security_audit import get_audit_logs

    logs = get_audit_logs(limit=min(200, max(1, limit)), event_type=event_type)
    return JSONResponse({"status": "ok", "count": len(logs), "logs": logs})


@app.get("/api/audit/verify")
async def api_audit_verify():
    """Verify SHA-256 cryptographic chain integrity across audit records."""
    from engine.security_audit import verify_audit_integrity

    res = verify_audit_integrity()
    return JSONResponse(res)


# ── Multi-Horizon Compounder & Multibagger Endpoints ───────────


@app.get("/api/compounder/roster", tags=["Compounder & Multibagger"])
def get_compounder_roster(horizon: str = "ALL"):
    """
    Returns decoupled rosters for:
      - SHORT_TERM: High-Velocity VCP Breakouts & Alpha (1–4 Weeks)
      - MID_TERM: Stan Weinstein Stage 2 & Minervini Superperformers (1–6 Months)
      - LONG_TERM: Generational Wealth & High-ROCE Compounders (1–3+ Years)
    """
    from engine.compounder_scanner import compounder_scanner

    return JSONResponse(compounder_scanner.get_roster(horizon))


@app.post("/api/compounder/scan", tags=["Compounder & Multibagger"])
def trigger_compounder_scan(background: bool = True):
    """
    Triggers an autonomous batch screening sweep across the broad
    750-stock Nifty Total Market, Smallcap 250, and Microcap 250 universe.
    """
    from engine.compounder_scanner import compounder_scanner

    if background:
        t = threading.Thread(
            target=compounder_scanner.scan_universe_batch,
            daemon=True,
            name="compounder-batch-scanner",
        )
        t.start()
        return JSONResponse(
            {
                "status": "SCAN_INITIATED",
                "message": "Batch scan started in background across 750 equities.",
            }
        )
    else:
        roster = compounder_scanner.scan_universe_batch()
        return JSONResponse({"status": "SUCCESS", "data": roster.to_dict()})


@app.get("/api/compounder/lifecycle/{symbol}", tags=["Compounder & Multibagger"])
def get_compounder_lifecycle(
    symbol: str,
    entry: float = 0.0,
    sl: float = 0.0,
    mode: str = "STAGE_2_COMPOUNDER",
    ltp: Optional[float] = None,
    is_0dte: bool = False,
):
    """
    Audits a position's health with multi-mode lifecycle rules:
      - mode='SWING': 2R 50% scale-out, Chandelier ATR stop
      - mode='STAGE_2_COMPOUNDER': ZERO 2R profit booking, base pivot breakeven, 50-SMA trail, +30% pyramiding signal
      - mode='GENERATIONAL': 200-SMA / 40-week trail
    """
    from zoneinfo import ZoneInfo
    from engine.alert_identity import canonical_alert_symbol
    from engine.trade_lifecycle import audit_position_lifecycle

    clean_sym = canonical_alert_symbol(symbol)
    entry_p = float(entry) if entry > 0 else 100.0
    sl_p = float(sl) if sl > 0 else (entry_p * 0.93)
    curr_hour = datetime.now(ZoneInfo("Asia/Kolkata")).hour

    report = audit_position_lifecycle(
        symbol=clean_sym,
        entry_price=entry_p,
        initial_stop_loss=sl_p,
        current_ltp=ltp,
        mode=mode,
        is_0dte=is_0dte,
        current_hour=curr_hour,
    )
    return JSONResponse(report.to_dict())


@app.get("/api/compounder/multibagger/{symbol}", tags=["Compounder & Multibagger"])
def get_multibagger_analysis(symbol: str):
    """
    Runs full institutional analysis and returns decoupled Short-Term,
    Mid-Term Stage 2 Compounder, and Long-Term Generational tickets.
    """
    from analysis.multibagger import scan_multibagger_opportunity
    from market.instruments import canonical_symbol

    clean_sym = canonical_symbol(symbol)
    report = scan_multibagger_opportunity(clean_sym)
    return JSONResponse(report.to_dict())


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
        now = _time.monotonic()
        if now - _vite_probe_at < _VITE_PROBE_TTL:
            return _vite_probe_up
        up = False
        try:
            import httpx

            async def _probe() -> bool:
                async with httpx.AsyncClient(timeout=0.35) as client:
                    for target in ("http://127.0.0.1:5173/", "http://localhost:5173/"):
                        try:
                            res = await client.get(target)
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
