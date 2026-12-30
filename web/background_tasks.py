"""
web/background_tasks.py
───────────────────────
Background cache warmers, maintenance scheduler, code staleness sentinel,
broker health sentinel, and broker session auto-restore helpers extracted from web/api.py.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time as _time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from web.services.auth_oauth_service import (
    _has_flattrade,
    _has_fyers,
)
from web.services.broker_restore_service import (
    _auto_restore_brokers,
    _auto_restore_brokers_sync,
    _restore_flattrade_sync,
    _restore_primary_brokers_sync,
)

logger = logging.getLogger("chanakya.web.api")


async def _background_cache_warmer() -> None:
    """Background task to pre-warm quotes, OHLCV, and RRG matrix in memory."""

    def _warm_sync(force_boot: bool = False):
        try:
            from analysis.sector_rotation import get_sector_rrg_matrix
            from config.discovery_policy import get_discovery_policy
            from market.calendar import is_market_open
            from market.history import get_ohlcv
            from market.quotes import get_quote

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
                ws_quotes = get_quote(warm_syms, ws_only=True) or {}
                if len(ws_quotes) < 3:
                    get_quote(warm_syms)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

            try:
                get_ohlcv("NIFTY", days=500)
                get_ohlcv("BANKNIFTY", days=500)
                from engine.index_flow_proxy import resolve_front_month_index_future
                from engine.market_data_bus import get_ohlcv_cached_first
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
                        get_ohlcv_cached_first(_fut, exchange="NSE", interval="5m", days=2)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

            try:
                from analysis.sector_rotation import get_directional_sector_constituents

                get_sector_rrg_matrix(use_cache=True)
                get_directional_sector_constituents()
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

            try:
                from market.universe_depth_radar import get_universe_depth_radar

                seg_target = (
                    "INDICES" if policy.index_gg4_desk else ("FNO" if policy.fno_only else "ALL")
                )
                get_universe_depth_radar(segment=seg_target, limit=100, allow_rest_fallback=False)
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

            try:
                from engine.code_provenance import get_code_provenance
                from engine.maintenance import get_storage_breakdown
                from engine.memory_guard import get_memory_status, trim_memory_if_needed

                get_memory_status(force=False, stale_ok=False)
                get_storage_breakdown(stale_ok=False)
                get_code_provenance(force_refresh=False, stale_ok=False)
                trim_memory_if_needed()
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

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
        await asyncio.sleep(25)
        await asyncio.to_thread(_warm_sync, True)

        _tick = 0
        while True:
            await asyncio.sleep(60)
            _tick += 1
            try:
                from engine.memory_guard import trim_memory_if_needed

                await asyncio.to_thread(trim_memory_if_needed, False)
            except Exception as e_mem:
                logger.debug(f"[web.api] Periodic memory trim check note: {e_mem}")
            if _tick % 5 == 0:
                await asyncio.to_thread(_warm_sync, False)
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


async def _background_maintenance_scheduler() -> None:
    """Run storage maintenance shortly after boot, then every 6 hours."""
    delay_s = 60.0
    while True:
        try:
            await asyncio.sleep(delay_s)
            delay_s = 21600.0
            from engine.maintenance import run_maintenance_purge

            await asyncio.to_thread(run_maintenance_purge)
        except asyncio.CancelledError:
            break
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")


async def _background_code_staleness_sentinel() -> None:
    """Monitor in-memory code provenance against disk files every 5 minutes."""
    from engine.code_provenance import get_code_provenance
    from web.sse import event_bus

    await asyncio.sleep(15)
    last_reported_stale = False

    while True:
        try:
            await asyncio.sleep(300)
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


async def _background_broker_health_sentinel() -> None:
    """Monitor configured headless broker connectivity and circuit breaker recovery."""
    from brokers.session import get_registered_brokers
    from market.fyers_circuit_breaker import CircuitState, get_fyers_circuit_breaker

    await asyncio.sleep(45)
    while True:
        try:
            await asyncio.sleep(60)
            cb = get_fyers_circuit_breaker()
            fyers_brk = get_registered_brokers().get("fyers")
            is_fyers_auth = bool(fyers_brk and fyers_brk.is_authenticated())

            if _has_fyers() and not is_fyers_auth:
                try:
                    from config.runtime_profile import should_run_compute_plane

                    # In split control/compute mode, reload disk token written by compute first
                    # so control and compute never race headless TOTP login.
                    await asyncio.to_thread(_restore_primary_brokers_sync)
                    fyers_brk = get_registered_brokers().get("fyers")
                    is_fyers_auth = bool(fyers_brk and fyers_brk.is_authenticated())
                    if not is_fyers_auth and should_run_compute_plane():
                        from brokers.fyers import _get_auth_backoff_remaining

                        if _get_auth_backoff_remaining() == 0:
                            logger.info(
                                "[BrokerHealthSentinel] Fyers unauthenticated with backoff cleared; attempting auto-restore..."
                            )
                            await asyncio.to_thread(_auto_restore_brokers_sync)
                    elif not is_fyers_auth:
                        logger.debug(
                            "[BrokerHealthSentinel] Control-plane waiting for compute worker to refresh Fyers token on disk."
                        )
                except Exception as e_restore:
                    logger.debug(f"[BrokerHealthSentinel] Auto-restore attempt note: {e_restore}")

            ft_brk = get_registered_brokers().get("flattrade")
            is_ft_auth = bool(ft_brk and ft_brk.is_authenticated(headless_retry=False))
            if _has_flattrade() and not is_ft_auth:
                try:
                    from brokers.flattrade import _get_ft_auth_backoff_remaining

                    if _get_ft_auth_backoff_remaining() == 0:
                        logger.info(
                            "[BrokerHealthSentinel] Flattrade standby unauthenticated with backoff cleared; attempting auto-restore..."
                        )
                        await asyncio.to_thread(_restore_flattrade_sync)
                except Exception as e_ft_restore:
                    logger.debug(
                        f"[BrokerHealthSentinel] Flattrade auto-restore note: {e_ft_restore}"
                    )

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


def _relay_wal_alert_events_once(last_rowid: int) -> int:
    """Poll SQLite WAL alert_events beyond last_rowid and forward new items onto SSEEventBus."""
    from engine.sqlite_store import alert_sqlite_store
    from web.sse import event_bus

    max_rowid, rows = alert_sqlite_store.get_alert_events_since_rowid(
        last_rowid=last_rowid,
        limit=200,
    )
    if max_rowid < last_rowid:
        # Table truncated/recreated — reset cursor immediately so relay never stalls permanently
        last_rowid = 0
        max_rowid, rows = alert_sqlite_store.get_alert_events_since_rowid(
            last_rowid=0,
            limit=200,
        )
    for row in rows:
        event_type = str(row.get("event_type") or "")
        payload = row.get("payload")
        if not isinstance(payload, dict):
            payload = {
                "alert_id": row.get("alert_id"),
                "event_type": event_type,
                "occurred_at": row.get("occurred_at"),
            }
        channel = (
            event_type[4:].strip().lower()
            if event_type.startswith("BUS:") and len(event_type) > 4
            else "alert"
        )
        event_bus.publish_sync(channel, payload)
    if rows:
        try:
            from engine.auto_alert_engine import auto_alert_engine

            auto_alert_engine.sync_from_wal_if_stale(min_interval_sec=0.0)
        except Exception as exc_sync:
            logger.debug(f"[WalSseRelay] Alert cache sync skipped: {exc_sync}")
    return max_rowid


async def _background_wal_sse_relay(poll_interval: float = 0.5) -> None:
    """Control-plane SQLite WAL -> SSE/WS bridge when compute pollers run in worker_runner."""
    from engine.sqlite_store import alert_sqlite_store

    try:
        last_rowid = await asyncio.to_thread(alert_sqlite_store.get_latest_alert_event_rowid)
    except Exception as e_init:
        logger.debug(f"[WalSseRelay] Baseline rowid probe note: {e_init}")
        last_rowid = 0

    while True:
        try:
            await asyncio.sleep(poll_interval)
            last_rowid = await asyncio.to_thread(_relay_wal_alert_events_once, last_rowid)
        except asyncio.CancelledError:
            break
        except Exception as e_relay:
            logger.debug(f"[WalSseRelay] Poll note: {e_relay}")


@asynccontextmanager
async def lifespan(app: Any):
    """Lifespan context manager for startup and shutdown events."""
    api_mod = sys.modules.get("web.api")

    if sys.platform == "win32" and os.environ.get("CHANAKYA_LOW_PRIORITY") == "1":
        try:
            import ctypes

            ctypes.windll.kernel32.SetPriorityClass(
                ctypes.windll.kernel32.GetCurrentProcess(),
                0x00004000,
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
        get_csrf = getattr(api_mod, "get_csrf_secret", None) if api_mod else None
        if get_csrf is not None:
            get_csrf()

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

    init_db_fn = getattr(api_mod, "init_auth_db", None) if api_mod else None
    if init_db_fn is None:
        from web.auth import init_db as init_db_fn
    init_db_fn()

    restore_primary_fn = (
        getattr(api_mod, "_restore_primary_brokers_sync", _restore_primary_brokers_sync)
        if api_mod
        else _restore_primary_brokers_sync
    )
    restore_auto_fn = (
        getattr(api_mod, "_auto_restore_brokers", _auto_restore_brokers)
        if api_mod
        else _auto_restore_brokers
    )

    from config.runtime_profile import get_process_role, should_run_compute_plane

    process_role = get_process_role()
    compute_enabled = should_run_compute_plane()

    try:
        await asyncio.wait_for(asyncio.to_thread(restore_primary_fn), timeout=5.0)
    except Exception as e_fast_brk:
        logger.debug(f"[lifespan] Fast primary broker restore note: {e_fast_brk}")
    if compute_enabled:
        broker_restore_task = asyncio.create_task(restore_auto_fn())
    else:
        # In split mode, compute worker owns headless TOTP auto-login & WS/TBT;
        # control only restores standby Flattrade locally (disk token for Fyers reloaded by sentinel).
        async def _control_restore_standby() -> None:
            try:
                await asyncio.to_thread(_restore_flattrade_sync)
            except Exception as e_sb:
                logger.debug(f"[lifespan] Control standby restore note: {e_sb}")

        broker_restore_task = asyncio.create_task(_control_restore_standby())

    from web.sse import event_bus

    event_bus._main_loop = asyncio.get_running_loop()

    logger.info(
        "[lifespan] Starting Chanakya service (process_role=%s, compute_enabled=%s)",
        process_role,
        compute_enabled,
    )

    from market.ticker_stream import ticker_stream

    ticker_stream.start(poll_interval_seconds=3.0)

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

    warmer_task = None
    maintenance_task = None
    wal_relay_task = None

    if compute_enabled:
        try:
            from market.oc_manager import get_oc_manager

            get_oc_manager().start()
        except Exception as e_oc:
            logger.warning(f"[lifespan] Failed starting OptionsChainManager: {e_oc}")

        try:
            from engine.data_sync_scheduler import data_sync_scheduler

            data_sync_scheduler.start()
        except Exception as e_sync:
            logger.warning(f"[lifespan] Failed starting data sync scheduler: {e_sync}")

        try:
            from engine.auto_alert_engine import auto_alert_engine

            auto_alert_engine.start_polling(interval_seconds=45)
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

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

        warmer_task = asyncio.create_task(_background_cache_warmer())
        maintenance_task = asyncio.create_task(_background_maintenance_scheduler())

        try:
            from engine.outbox_worker import get_outbox_worker

            get_outbox_worker().start(poll_interval=2.0)
        except Exception as e_outbox:
            logger.warning(f"[lifespan] Failed starting OutboxWorker: {e_outbox}")

        try:
            from engine.recovery_worker import start_recovery_worker

            start_recovery_worker(interval_seconds=30.0)
        except Exception as e_rec:
            logger.warning(f"[lifespan] Failed starting RecoveryWorker: {e_rec}")

        try:
            from engine.indicator_snapshot import bootstrap_all_index_symbols

            bootstrap_all_index_symbols()
        except Exception as e_bs:
            logger.warning(f"[lifespan] Failed starting indicator bootstrap: {e_bs}")
    else:
        logger.info(
            "[lifespan] Control-plane role active: compute pollers offloaded; starting WAL SSE relay"
        )
        wal_relay_task = asyncio.create_task(_background_wal_sse_relay())

    staleness_task = asyncio.create_task(_background_code_staleness_sentinel())
    broker_health_task = asyncio.create_task(_background_broker_health_sentinel())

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
    for _bg_task in (
        warmer_task,
        maintenance_task,
        wal_relay_task,
        staleness_task,
        broker_health_task,
    ):
        if _bg_task is not None and not _bg_task.done():
            _bg_task.cancel()

    try:
        from market.event_bus import get_market_event_bus

        get_market_event_bus().stop()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] MarketEventBus stop skipped: {e_suppressed}")

    if compute_enabled:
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
    try:
        from web.routers import stream_router as _sr

        poll_task = getattr(_sr, "_price_poll_task", None)
        if poll_task is not None and not poll_task.done():
            poll_task.cancel()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    if compute_enabled:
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
        from engine.shared_executors import shutdown_shared_executors

        shutdown_shared_executors(wait=False)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from market.http_pool import aclose_http_pools

        await aclose_http_pools()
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
    try:
        from engine.db_pool import close_all_sqlite_pools

        close_all_sqlite_pools()
    except Exception as e_pools:
        logger.debug(f"[web.api] close_all_sqlite_pools error suppressed: {e_pools}")
