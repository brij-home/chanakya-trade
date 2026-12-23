"""
engine/compute_telemetry.py
───────────────────────────
Lightweight atomic telemetry bridge from the standalone Compute worker process
(`CHANAKYA_PROCESS_ROLE=compute`) to the FastAPI Control plane
(`CHANAKYA_PROCESS_ROLE=control`).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("engine.compute_telemetry")

_TIER_SEVERITY = {
    "GREEN": 0,
    "YELLOW": 1,
    "ORANGE": 2,
    "RED": 3,
}


def compute_telemetry_path() -> Path:
    """Return canonical path for the compute worker telemetry snapshot."""
    from config.paths import app_data_path

    p = app_data_path("logs") / "compute_telemetry.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def compute_commands_path() -> Path:
    """Return canonical path for control -> compute TBT command queue."""
    from config.paths import app_data_path

    p = app_data_path("logs") / "compute_commands.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _collect_tbt_snapshot() -> tuple[Optional[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Capture Compute's active TBT slots status and 50-depth cached books (0 REST calls)."""
    try:
        from market.fyers_tbt_manager import fyers_tbt_manager

        tbt_status = fyers_tbt_manager.get_active_slots_status()
        tbt_books: dict[str, dict[str, Any]] = {}
        raw_items: list[tuple[str, dict[str, Any]]] = []
        if fyers_tbt_manager._depth_lock.acquire(timeout=0.15):
            try:
                for k, snap in list(fyers_tbt_manager._depth_cache.items()):
                    if isinstance(snap, dict):
                        raw_items.append((str(k), dict(snap)))
            finally:
                fyers_tbt_manager._depth_lock.release()
        else:
            logger.debug("[ComputeTelemetry] Skipped TBT depth snapshot: _depth_lock busy")

        for k_str, book_copy in raw_items:
            if book_copy.get("ltp") is None:
                try:
                    from market.quotes import get_quote as _gq_tbt

                    _qm_tbt = _gq_tbt([k_str], ws_only=True, auto_subscribe=False) or {}
                    _q_tbt = _qm_tbt.get(k_str) or _qm_tbt.get(k_str.split(":")[-1])
                    _lp_tbt = float(getattr(_q_tbt, "last_price", 0.0) or 0.0) if _q_tbt else 0.0
                    if _lp_tbt > 0:
                        book_copy["ltp"] = _lp_tbt
                except Exception as exc_lp:
                    logger.debug("[ComputeTelemetry] TBT book LTP lookup note: %s", exc_lp)
            if "bids" in book_copy and isinstance(book_copy["bids"], list):
                book_copy["bids"] = list(book_copy["bids"][:50])
            if "asks" in book_copy and isinstance(book_copy["asks"], list):
                book_copy["asks"] = list(book_copy["asks"][:50])
            tbt_books[k_str] = book_copy
        return tbt_status, tbt_books
    except Exception as exc:
        logger.debug("[ComputeTelemetry] TBT snapshot skipped: %s", exc)
        return None, {}


def _collect_depth_5_snapshot(*, max_age_sec: float = 30.0) -> dict[str, dict[str, Any]]:
    """Capture Compute's fresh Channel-12 5-level DepthUpdate books (BFO SENSEX/BANKEX + overflow)."""
    try:
        from market.websocket import ws_manager

        return dict(ws_manager.get_fresh_l2_depth_snapshots(max_age_seconds=max_age_sec) or {})
    except Exception as exc:
        logger.debug("[ComputeTelemetry] Ch-12 depth5 snapshot skipped: %s", exc)
        return {}


def normalize_flattrade_ws_state(connected: bool, state: Optional[str]) -> str:
    """Normalize EOD Flattrade WS stream state from DEGRADED to STANDBY_EOD when NSE/BSE are closed."""
    resolved = str(state or "UNAVAILABLE")
    if connected and resolved == "UNAVAILABLE":
        return "CONNECTED"
    if connected and resolved == "DEGRADED":
        try:
            from market.calendar import is_market_open as _is_mkt_open

            if not _is_mkt_open("NSE") and not _is_mkt_open("BSE"):
                return "STANDBY_EOD"
        except Exception as exc_eod:
            logger.debug("[ComputeTelemetry] Flattrade EOD check skipped: %s", exc_eod)
    return resolved


def _collect_flattrade_ws_snapshot() -> Optional[dict[str, Any]]:
    """Capture Compute's Flattrade WebSocket L1 + task='d' 5-depth subscription state."""
    try:
        from brokers.session import get_registered_brokers
        from market.streaming import market_streams

        ft_brk = get_registered_brokers().get("flattrade")
        if ft_brk is None:
            return None
        ft_ws = getattr(ft_brk, "_ws", None)
        ft_sock = getattr(ft_ws, "sock", None) if ft_ws else None
        ft_conn = bool(ft_sock and getattr(ft_sock, "connected", False))
        subs = sorted(getattr(ft_brk, "_subscriptions", set()) or ())
        depth_subs = sorted(getattr(ft_brk, "_depth_subscriptions", set()) or ())
        stream_status = market_streams.status("flattrade")
        state = normalize_flattrade_ws_state(ft_conn, stream_status.state)
        return {
            "connected": ft_conn,
            "state": state,
            "subscriptions_count": len(subs),
            "depth_subscriptions_count": len(depth_subs),
            "subscriptions": subs[:60],
            "depth_subscriptions": depth_subs[:60],
            "last_event_at": stream_status.last_event_at,
            "dropped_events": int(stream_status.dropped_events or 0),
        }
    except Exception as exc:
        logger.debug("[ComputeTelemetry] Flattrade WS snapshot skipped: %s", exc)
        return None


def collect_process_telemetry() -> dict[str, Any]:
    """Capture FyersRateGate, circuit breaker, cache_registry, VWAP, WS arbiter, and TBT state."""
    from config.runtime_profile import get_process_role
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker
    from market.fyers_rate_gate import get_fyers_rate_gate
    from market.single_flight_cache import get_all_cache_stats
    from market.vwap_session_cache import get_vwap_session_cache

    tbt_status, tbt_books = _collect_tbt_snapshot()
    depth_5_books = _collect_depth_5_snapshot()
    flattrade_ws_diag = _collect_flattrade_ws_snapshot()
    ws_arbiter_diag: Optional[dict[str, Any]] = None
    try:
        from market.fyers_ws_arbiter import get_fyers_ws_arbiter

        ws_arbiter_diag = get_fyers_ws_arbiter().get_status()
    except Exception as exc_wa:
        logger.debug("[ComputeTelemetry] WS arbiter snapshot skipped: %s", exc_wa)

    def _safe(label: str, mod_fn: Any) -> Any:
        try:
            return mod_fn()
        except Exception as exc:
            logger.debug("[ComputeTelemetry] %s skipped: %s", label, exc)
            return None

    from config.discovery_policy import get_discovery_policy
    from engine.data_sync_scheduler import data_sync_scheduler
    from engine.gg4_trace import get_gg4_trace_summary
    from engine.market_dynamics_governor import get_market_dynamics_governor
    from engine.observability import get_registry
    from engine.paper_shadow_executor import paper_shadow_executor
    from market.ws_subscription_manager import get_ws_subscription_manager

    provider_health_diag = _safe(
        "Provider health snapshot", lambda: get_registry().get_provider_health()
    )
    market_dynamics_diag = _safe(
        "Market dynamics snapshot", lambda: get_market_dynamics_governor().get_diagnostics()
    )
    paper_shadow_diag = _safe("Paper shadow summary", paper_shadow_executor.get_status_summary)
    discovery_prof = _safe("Discovery policy", lambda: get_discovery_policy().profile)
    gg4_trace_diag = _safe("GG4 trace summary", get_gg4_trace_summary)
    ws_diagnostics = _safe(
        "WS subscription diagnostics", lambda: get_ws_subscription_manager().get_diagnostics()
    )
    sync_status_diag = _safe("DataSync status", data_sync_scheduler.get_sync_status)
    return {
        "ts": time.time(),
        "pid": os.getpid(),
        "process_role": get_process_role(),
        "rate_gate": get_fyers_rate_gate().get_diagnostics(),
        "circuit_breaker": get_fyers_circuit_breaker().get_diagnostics(),
        "cache_registry": get_all_cache_stats(),
        "vwap_cached_count": int(get_vwap_session_cache().get_cached_count() or 0),
        "tbt_status": tbt_status,
        "tbt_books": tbt_books,
        "depth_5_books": depth_5_books,
        "flattrade_ws": flattrade_ws_diag,
        "ws_arbiter": ws_arbiter_diag,
        "provider_health": provider_health_diag,
        "market_dynamics": market_dynamics_diag,
        "paper_shadow": paper_shadow_diag,
        "discovery_profile": discovery_prof,
        "gg4_trace_summary": gg4_trace_diag,
        "ws_diagnostics": ws_diagnostics,
        "sync_status": sync_status_diag,
    }


_LAST_PUBLISH_DISK_MONO: float = 0.0
_LATEST_PUBLISHED_SNAP: Optional[dict[str, Any]] = None
_PUBLISHED_SNAP_LOCK = threading.Lock()
_LAST_READ_LOCK = threading.Lock()


def get_latest_published_telemetry() -> dict[str, Any]:
    """Return latest in-RAM telemetry snapshot for zero-disk Named Pipe / UDS IPC."""
    with _PUBLISHED_SNAP_LOCK:
        if _LATEST_PUBLISHED_SNAP is not None:
            return dict(_LATEST_PUBLISHED_SNAP)
    return collect_process_telemetry()


def publish_compute_telemetry_snapshot(*, force_disk: bool = False) -> Optional[dict[str, Any]]:
    """Update RAM telemetry immediately for IPC; throttle diagnostic disk fsync writes to >= 10s."""
    global _LAST_PUBLISH_DISK_MONO, _LATEST_PUBLISHED_SNAP
    try:
        snap = collect_process_telemetry()
        with _PUBLISHED_SNAP_LOCK:
            _LATEST_PUBLISHED_SNAP = snap
        now_m = time.monotonic()
        target_p = compute_telemetry_path()
        if force_disk or not target_p.exists() or (now_m - _LAST_PUBLISH_DISK_MONO) >= 10.0:
            from engine.storage.atomic_json import atomic_write_json

            atomic_write_json(target_p, snap, compact=True)
            _LAST_PUBLISH_DISK_MONO = now_m
        return snap
    except Exception as exc:
        logger.debug("[ComputeTelemetry] Publish skipped: %s", exc)
        return None


_LAST_READ_CACHE: dict[str, Any] = {"key": None, "loaded_at": 0.0, "data": None}


def read_fresh_compute_telemetry(*, max_age_sec: float = 30.0) -> Optional[dict[str, Any]]:
    """Read latest compute telemetry via zero-disk Named Pipe / UDS IPC first, then diagnostic JSON."""
    try:
        from engine.telemetry_ipc import fetch_telemetry_via_ipc_cached

        ipc_snap = fetch_telemetry_via_ipc_cached(timeout_sec=0.15, ttl_sec=0.5, neg_ttl_sec=0.5)
        if isinstance(ipc_snap, dict):
            ts_ipc = float(ipc_snap.get("ts") or 0.0)
            age_ipc = time.time() - ts_ipc
            if ts_ipc > 0.0 and -5.0 <= age_ipc <= max(1.0, float(max_age_sec)):
                ipc_out = dict(ipc_snap)
                ipc_out["age_sec"] = round(max(0.0, age_ipc), 2)
                ipc_out["transport"] = "IPC"
                return ipc_out
    except Exception as exc_ipc:
        logger.debug("[ComputeTelemetry] IPC read fallback to disk: %s", exc_ipc)

    try:
        path = compute_telemetry_path()
        if not path.exists():
            return None
        st = path.stat()
        cache_k = (str(path), st.st_mtime_ns, st.st_size)
        now_m = time.monotonic()
        with _LAST_READ_LOCK:
            if (
                _LAST_READ_CACHE.get("key") == cache_k
                and _LAST_READ_CACHE.get("data") is not None
                and (now_m - float(_LAST_READ_CACHE.get("loaded_at") or 0.0)) < 1.0
            ):
                cached = _LAST_READ_CACHE["data"]
                if (time.time() - float(cached.get("ts") or 0.0)) <= max(1.0, float(max_age_sec)):
                    return cached
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        ts = float(raw.get("ts") or 0.0)
        age = time.time() - ts
        if ts <= 0.0 or age > max(1.0, float(max_age_sec)) or age < -5.0:
            return None
        raw_out = dict(raw)
        raw_out["age_sec"] = round(max(0.0, age), 2)
        with _LAST_READ_LOCK:
            _LAST_READ_CACHE["key"] = cache_k
            _LAST_READ_CACHE["loaded_at"] = now_m
            _LAST_READ_CACHE["data"] = raw_out
        return raw_out
    except Exception as exc:
        logger.debug("[ComputeTelemetry] Read skipped: %s", exc)
        return None


def get_bridged_tbt_status(*, max_age_sec: float = 30.0) -> Optional[dict[str, Any]]:
    """Return Compute's live TBT status snapshot when available and fresh."""
    comp = read_fresh_compute_telemetry(max_age_sec=max_age_sec)
    if not isinstance(comp, dict):
        return None
    tbt_st = comp.get("tbt_status")
    return dict(tbt_st) if isinstance(tbt_st, dict) else None


def get_bridged_tbt_depth(symbol: str, *, max_age_sec: float = 30.0) -> Optional[dict[str, Any]]:
    """Return Compute's cached 50-depth book for symbol when running in control role."""
    comp = read_fresh_compute_telemetry(max_age_sec=max_age_sec)
    if not isinstance(comp, dict):
        return None
    books = comp.get("tbt_books")
    if not isinstance(books, dict) or not books:
        return None
    clean = str(symbol or "").split(":")[-1].strip()
    candidates = [symbol, str(symbol or "").upper(), clean, clean.upper()]
    try:
        from brokers.fyers import _to_fyers_symbol

        fyers_sym = _to_fyers_symbol(symbol)
        if fyers_sym:
            candidates.insert(1, fyers_sym)
    except Exception as exc_sym:
        logger.debug("[ComputeTelemetry] Fyers symbol normalization note: %s", exc_sym)
    # 1. O(1) direct lookup before any symbol-master future resolution
    for k in candidates:
        if k in books and isinstance(books[k], dict):
            out = dict(books[k])
            out.setdefault("resolved_symbol", k)
            return out
    # 2. Resolve active near-month future ONLY for non-derivative underlying symbols
    clean_u = clean.upper()
    is_already_deriv = clean_u.endswith(("FUT", "CE", "PE")) and any(ch.isdigit() for ch in clean_u)
    if not is_already_deriv:
        try:
            from market.symbol_master import resolve_active_future

            fut_sym = resolve_active_future(clean)
            if fut_sym:
                for k in (fut_sym, fut_sym.split(":")[-1]):
                    if k in books and isinstance(books[k], dict):
                        out = dict(books[k])
                        out.setdefault("resolved_symbol", k)
                        return out
        except Exception as exc_fut:
            logger.debug("[ComputeTelemetry] Active future lookup note: %s", exc_fut)
    return None


def get_bridged_depth_5(symbol: str, *, max_age_sec: float = 30.0) -> Optional[dict[str, Any]]:
    """Lookup fresh Channel-12 5-level depth book published by Compute worker."""
    comp = read_fresh_compute_telemetry(max_age_sec=max_age_sec)
    if not comp:
        return None
    books = comp.get("depth_5_books")
    if not isinstance(books, dict) or not books:
        return None
    clean = str(symbol or "").split(":")[-1].strip()
    candidates = [symbol, str(symbol or "").upper(), clean, clean.upper()]
    for k in candidates:
        if k in books and isinstance(books[k], dict):
            snap = books[k]
            recv = float(snap.get("received_at", 0.0) or 0.0)
            if recv > 0.0 and (time.time() - recv) <= max_age_sec:
                return dict(snap)
    return None


def enqueue_compute_command(action: str, payload: Optional[dict[str, Any]] = None) -> bool:
    """Persist a control->compute command durably in SQLite WAL (with JSON fallback only if DB unavailable)."""
    try:
        from engine.storage.commands_queue import enqueue_command

        enqueue_command(str(action), dict(payload or {}))
        return True
    except Exception as exc_sql:
        logger.warning(
            "[ComputeTelemetry] Durable SQLite command enqueue failed (%s): %s", action, exc_sql
        )
    try:
        from engine.file_lock import file_lock
        from engine.storage.atomic_json import atomic_write_json

        cmd_path = compute_commands_path()
        with file_lock(cmd_path, timeout_s=2.0):
            queue: list[dict[str, Any]] = []
            if cmd_path.exists():
                try:
                    raw = json.loads(cmd_path.read_text(encoding="utf-8"))
                    if isinstance(raw, list):
                        queue = raw
                except Exception as exc_rd:
                    logger.debug("[ComputeTelemetry] Command queue read reset: %s", exc_rd)
            queue.append(
                {
                    "action": str(action),
                    "payload": dict(payload or {}),
                    "ts": time.time(),
                }
            )
            atomic_write_json(cmd_path, queue[-32:], compact=True)
        return True
    except Exception as exc:
        logger.debug("[ComputeTelemetry] Enqueue command failed (%s): %s", action, exc)
        return False


def execute_ws_cleanse() -> dict[str, Any]:
    """Shared WS subscription cleanse + stale-tick purge handler."""
    from market.websocket import ws_manager
    from market.ws_subscription_manager import get_ws_subscription_manager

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


def execute_ws_revolve(drift_pct: float = 1.0) -> dict[str, Any]:
    """Shared WS index-option strike-grid revolution handler."""
    from market.websocket import ws_manager
    from market.ws_subscription_manager import get_ws_subscription_manager

    result = get_ws_subscription_manager().revolve_active_derivatives(
        ws_client=ws_manager,
        drift_pct_threshold=float(drift_pct),
    )
    return {"status": "SUCCESS", **result}


def execute_fyers_recalibrate(plan: str = "PRIME", reset_exhaustion: bool = True) -> dict[str, Any]:
    """Shared Fyers rate-gate + circuit-breaker + WS-capacity recalibration handler."""
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker
    from market.fyers_rate_gate import get_fyers_rate_gate

    gate = get_fyers_rate_gate()
    gate.recalibrate(plan=plan)
    if reset_exhaustion:
        gate.reset_daily_quota(requests=0)
        get_fyers_circuit_breaker().reset()
    try:
        from market.ws_subscription_manager import get_ws_subscription_manager

        get_ws_subscription_manager().recalibrate_capacity()
    except Exception as exc_wsm:
        logger.debug("[ComputeTelemetry] WS capacity sync skipped: %s", exc_wsm)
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


def enqueue_compute_command_if_delegated(
    action: str, payload: Optional[dict[str, Any]] = None
) -> bool:
    """Enqueue a Compute command strictly when running in the delegated Control role."""
    try:
        from config.runtime_profile import is_broker_ws_delegated_to_compute

        if not is_broker_ws_delegated_to_compute():
            return False
    except Exception as exc_role:
        logger.debug("[ComputeTelemetry] Role check failed (%s): %s", action, exc_role)
        return False
    return enqueue_compute_command(action, payload)


def drain_and_execute_compute_commands() -> int:
    """Execute pending commands from durable SQLite WAL queue (plus any legacy JSON entries)."""
    executed = 0

    def _exec_one(action: str, payload: dict[str, Any]) -> None:
        from market.fyers_tbt_manager import fyers_tbt_manager

        if action == "tbt_subscribe":
            syms = list(payload.get("symbols") or [])
            if syms:
                fyers_tbt_manager.subscribe(syms, async_sync=True)
        elif action == "tbt_evict":
            sym = str(payload.get("symbol") or "")
            if sym:
                fyers_tbt_manager.evict_symbol(
                    sym, cooldown_sec=float(payload.get("cooldown_seconds", 60.0))
                )
        elif action == "tbt_clear_cooldowns":
            fyers_tbt_manager.clear_eviction_cooldowns(symbol=payload.get("symbol"))
        elif action == "tbt_rebalance":
            fyers_tbt_manager.rebalance_grid_now(session=payload.get("session"))
        elif action == "tbt_focus":
            fyers_tbt_manager.set_primary_focus(index_name=payload.get("focus"))
        elif action == "ws_cleanse":
            execute_ws_cleanse()
        elif action == "ws_revolve":
            execute_ws_revolve(drift_pct=float(payload.get("drift_pct", 1.0)))
        elif action == "fyers_recalibrate":
            execute_fyers_recalibrate(
                plan=str(payload.get("plan") or "PRIME"),
                reset_exhaustion=bool(payload.get("reset_exhaustion", True)),
            )
        elif action == "alert_invalidate":
            aid = str(payload.get("alert_id") or "")
            if aid:
                from engine.auto_alert_engine import auto_alert_engine

                auto_alert_engine.invalidate_alert_by_id(
                    aid,
                    reason=str(payload.get("reason") or "Manually invalidated by user"),
                    dispatch=False,
                )
        elif action == "alert_disqualify":
            aid = str(payload.get("alert_id") or "")
            if aid:
                from engine.auto_alert_engine import auto_alert_engine

                auto_alert_engine.disqualify_alert_by_id(
                    aid,
                    reason=str(payload.get("reason") or "Pre-trade AI Scrutiny Veto"),
                    expected_episode_id=payload.get("expected_episode_id"),
                    expected_decision_version=payload.get("expected_decision_version"),
                    dispatch=False,
                )
        elif action == "alert_archive":
            aid = str(payload.get("alert_id") or "")
            if aid:
                from engine.auto_alert_engine import auto_alert_engine

                auto_alert_engine.archive_alert_by_id(
                    aid,
                    archive=bool(payload.get("archive", True)),
                    reason=payload.get("reason"),
                )
        elif action == "alert_rescrutiny":
            aid = str(payload.get("alert_id") or "")
            if aid:
                from engine.auto_alert_engine import auto_alert_engine

                auto_alert_engine.apply_rescrutiny_result(
                    aid,
                    scrutiny=payload.get("scrutiny")
                    if isinstance(payload.get("scrutiny"), dict)
                    else None,
                    confidence=payload.get("confidence"),
                )
                # Persist updated scrutiny/confidence to SQLite so worker restart cannot drop it
                if hasattr(auto_alert_engine, "_save"):
                    auto_alert_engine._save()
        elif action == "alert_telegram_sent":
            aid = str(payload.get("alert_id") or "")
            if aid:
                from engine.auto_alert_engine import auto_alert_engine

                auto_alert_engine.record_manual_telegram_dispatch(
                    aid, chat_id=payload.get("chat_id")
                )

    try:
        from engine.storage.commands_queue import drain_commands

        stats = drain_commands(_exec_one, limit=32)
        executed += int(stats.get("done", 0))
    except Exception as exc_sql_drain:
        logger.debug("[ComputeTelemetry] SQLite command drain skipped: %s", exc_sql_drain)

    # Backwards-compat drain for any legacy JSON queue entries
    cmd_path = compute_commands_path()
    if cmd_path.exists():
        try:
            raw = json.loads(cmd_path.read_text(encoding="utf-8"))
            if isinstance(raw, list) and raw:
                cmd_path.write_text("[]", encoding="utf-8")
                for cmd in raw:
                    if isinstance(cmd, dict):
                        _exec_one(str(cmd.get("action") or ""), dict(cmd.get("payload") or {}))
                        executed += 1
        except Exception as exc_q:
            logger.debug("[ComputeTelemetry] Legacy command drain skipped: %s", exc_q)
    return executed


def merge_cache_registry_stats(
    control_stats: dict[str, Any], compute_stats: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """Merge control and compute ObservableCache metrics cleanly by cache name."""
    if not isinstance(compute_stats, dict) or not compute_stats.get("caches"):
        return control_stats

    merged_by_name: dict[str, dict[str, Any]] = {}
    for entry in list(control_stats.get("caches") or []):
        if isinstance(entry, dict) and entry.get("name"):
            merged_by_name[str(entry["name"])] = dict(entry)

    for c_entry in list(compute_stats.get("caches") or []):
        if not isinstance(c_entry, dict) or not c_entry.get("name"):
            continue
        name = str(c_entry["name"])
        existing = merged_by_name.get(name)
        if existing is None:
            merged_by_name[name] = dict(c_entry)
            continue
        ctrl_act = (
            int(existing.get("hits", 0) or 0)
            + int(existing.get("swr_hits", 0) or 0)
            + int(existing.get("misses", 0) or 0)
            + int(existing.get("size", 0) or 0)
        )
        comp_act = (
            int(c_entry.get("hits", 0) or 0)
            + int(c_entry.get("swr_hits", 0) or 0)
            + int(c_entry.get("misses", 0) or 0)
            + int(c_entry.get("size", 0) or 0)
        )
        if ctrl_act == 0:
            merged_by_name[name] = dict(c_entry)
        elif comp_act > 0:
            hits = int(existing.get("hits", 0) or 0) + int(c_entry.get("hits", 0) or 0)
            swr_hits = int(existing.get("swr_hits", 0) or 0) + int(c_entry.get("swr_hits", 0) or 0)
            misses = int(existing.get("misses", 0) or 0) + int(c_entry.get("misses", 0) or 0)
            merged_by_name[name] = {
                **existing,
                "size": max(int(existing.get("size", 0) or 0), int(c_entry.get("size", 0) or 0)),
                "hits": hits,
                "swr_hits": swr_hits,
                "misses": misses,
            }

    caches = sorted(merged_by_name.values(), key=lambda c: str(c.get("name", "")))
    total_entries = sum(int(c.get("size", 0) or 0) for c in caches)
    total_hits = sum(int(c.get("hits", 0) or 0) for c in caches)
    total_swr_hits = sum(int(c.get("swr_hits", 0) or 0) for c in caches)
    total_misses = sum(int(c.get("misses", 0) or 0) for c in caches)
    total_lookups = total_hits + total_swr_hits + total_misses
    hit_ratio = (
        round(((total_hits + total_swr_hits) / total_lookups) * 100.0, 2) if total_lookups else 0.0
    )

    return {
        "cache_count": len(caches),
        "total_entries": total_entries,
        "total_hits": total_hits,
        "total_swr_hits": total_swr_hits,
        "total_misses": total_misses,
        "hit_ratio_pct": hit_ratio,
        "caches": caches,
        "telemetry_source": "SPLIT_CONTROL_PLUS_COMPUTE",
    }


def merge_rate_gate_diagnostics(
    control_diag: dict[str, Any], compute_diag: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """Combine Control and Compute FyersRateGate views in split deployments."""
    if not isinstance(compute_diag, dict) or not compute_diag:
        return control_diag

    merged = dict(control_diag)
    # Prefer compute worker's active chain/data metrics when present
    if float(compute_diag.get("chain_rtt_ewma_ms") or 0.0) > 0.0:
        merged["chain_rtt_ewma_ms"] = compute_diag["chain_rtt_ewma_ms"]
        merged["chain_rtt_baseline_ms"] = compute_diag.get("chain_rtt_baseline_ms", 0.0)
    if float(compute_diag.get("rtt_ewma_ms") or 0.0) > 0.0 and float(
        merged.get("requests_last_min") or 0
    ) <= float(compute_diag.get("requests_last_min") or 0):
        merged["rtt_ewma_ms"] = compute_diag["rtt_ewma_ms"]
        merged["rtt_baseline_ms"] = compute_diag.get(
            "rtt_baseline_ms", merged.get("rtt_baseline_ms", 0.0)
        )

    c_tier = str(merged.get("congestion_tier", "GREEN")).upper()
    w_tier = str(compute_diag.get("congestion_tier", "GREEN")).upper()
    merged["congestion_tier"] = (
        w_tier if _TIER_SEVERITY.get(w_tier, 0) > _TIER_SEVERITY.get(c_tier, 0) else c_tier
    )
    merged["max_in_flight_data"] = min(
        int(merged.get("max_in_flight_data") or 6),
        int(compute_diag.get("max_in_flight_data") or 6),
    )
    merged["in_flight_data"] = max(
        int(merged.get("in_flight_data") or 0),
        int(compute_diag.get("in_flight_data") or 0),
    )
    merged["daily_requests"] = max(
        int(merged.get("daily_requests") or 0),
        int(compute_diag.get("daily_requests") or 0),
    )
    merged["daily_data_requests"] = max(
        int(merged.get("daily_data_requests") or 0),
        int(compute_diag.get("daily_data_requests") or 0),
    )
    merged["daily_tx_requests"] = max(
        int(merged.get("daily_tx_requests") or 0),
        int(compute_diag.get("daily_tx_requests") or 0),
    )
    merged["requests_last_min"] = max(
        int(merged.get("requests_last_min") or 0),
        int(compute_diag.get("requests_last_min") or 0),
    )
    merged["rtt_congestion_ratio"] = max(
        float(merged.get("rtt_congestion_ratio") or 1.0),
        float(compute_diag.get("rtt_congestion_ratio") or 1.0),
    )
    merged["recommended_cadence_multiplier"] = max(
        float(merged.get("recommended_cadence_multiplier") or 1.0),
        float(compute_diag.get("recommended_cadence_multiplier") or 1.0),
    )
    merged["daily_429_strikes_data"] = max(
        int(merged.get("daily_429_strikes_data") or 0),
        int(compute_diag.get("daily_429_strikes_data") or 0),
    )
    merged["telemetry_source"] = "SPLIT_CONTROL_PLUS_COMPUTE"
    return merged


def merge_circuit_breaker_diagnostics(
    control_cb: dict[str, Any], compute_cb: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """Reflect tripped circuit planes from either control or compute worker."""
    if not isinstance(compute_cb, dict) or not compute_cb:
        return control_cb
    if bool(compute_cb.get("is_tripped")) and not bool(control_cb.get("is_tripped")):
        return {**compute_cb, "telemetry_source": "SPLIT_COMPUTE"}
    return control_cb


def merge_provider_health(
    control_ph: dict[str, Any], compute_ph: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """Merge provider health across Control and Compute so live Compute polling prevents false stale."""
    if not isinstance(compute_ph, dict) or not isinstance(compute_ph.get("providers"), dict):
        return control_ph

    ctrl_providers = dict(control_ph.get("providers") or {})
    comp_providers = dict(compute_ph.get("providers") or {})
    merged_providers: dict[str, dict[str, Any]] = {}

    for pname in set(ctrl_providers.keys()) | set(comp_providers.keys()):
        cp = ctrl_providers.get(pname)
        wp = comp_providers.get(pname)
        if cp is None:
            merged_providers[pname] = dict(wp)
        elif wp is None:
            merged_providers[pname] = dict(cp)
        else:
            c_age = float(cp.get("age_seconds") if cp.get("age_seconds") is not None else 9e9)
            w_age = float(wp.get("age_seconds") if wp.get("age_seconds") is not None else 9e9)
            # Use fresher provider telemetry (Compute actively polls brokers in split mode)
            fresher = wp if w_age <= c_age else cp
            stale_ref = cp if w_age <= c_age else wp
            merged_providers[pname] = {
                **fresher,
                "total_requests": max(
                    int(cp.get("total_requests") or 0), int(wp.get("total_requests") or 0)
                ),
                "error_count": int(fresher.get("error_count") or 0)
                + int(stale_ref.get("error_count") or 0),
            }

    health_vals = {
        str(info.get("health") or "HEALTHY").upper()
        for info in merged_providers.values()
        if isinstance(info, dict)
    }
    if "UNHEALTHY" in health_vals or "TRIPPED" in health_vals:
        overall_health = "DEGRADED"
    elif "DEGRADED" in health_vals or "STALE" in health_vals:
        overall_health = "DEGRADED"
    else:
        overall_health = (
            "HEALTHY" if merged_providers else control_ph.get("overall_health", "HEALTHY")
        )

    return {
        **control_ph,
        "as_of": compute_ph.get("as_of") or control_ph.get("as_of"),
        "providers": merged_providers,
        "overall_health": overall_health,
        "telemetry_source": "SPLIT_CONTROL_PLUS_COMPUTE",
    }
