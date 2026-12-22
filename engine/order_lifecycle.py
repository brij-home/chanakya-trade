"""
engine/order_lifecycle.py
─────────────────────────
Typed Order Lifecycle State Machine & Idempotency Protection (Facade).

Transitions:
  DRAFT -> PREVIEW -> CONFIRMED -> SUBMITTING -> OPEN / FILLED / PARTIAL / REJECTED / UNKNOWN_FREEZE

Guarantees:
  1. Idempotency Key Validation: Prevents duplicate order placement across network retries.
  2. Fail-Closed Unknown State: If a broker response is ambiguous (timeout, 504), freezes order
     state as UNKNOWN_FREEZE to block re-triggering until reconciliation confirms status.
  3. Pre-Trade Risk & Statutory Cost Verification: Computes STT, GST, and SEBI charges before confirmation.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator, Optional

from engine.charges import calculate_transaction_charges  # noqa: F401
from engine.db_pool import SQLiteConnectionPool
from engine.modes import get_trading_mode  # noqa: F401
from engine.observability import new_correlation_id  # noqa: F401
from engine.oms_core.contracts import (  # noqa: F401
    _BROKER_ORDER_STATUS_MAP,
    _ORDER_TRANSITION_RANK,
    ORDER_SCHEMA_VERSION,
    TERMINAL_ORDER_STATES,
    OrderIntent,
    OrderSide,
    OrderStatus,
    OrderType,
    ProductType,
    _emergency_lockout_until,
    _generate_order_id,
    _intent_from_ledger_row,
    _normalize_fyers_tag,
    _row_to_intent,
    clear_emergency_lockout,
    is_emergency_lockout_active,
    is_valid_order_transition,
    set_emergency_lockout,
)
from engine.oms_core.exec_guards import (  # noqa: F401
    _execute_observe_order,
    _execute_order_intent_body,
    _prepare_live_pretrade_context,
    _validate_pre_execution_invariants,
    execute_order_intent,
)
from engine.oms_core.exec_live import (  # noqa: F401
    _dispatch_live_single_order,
    _dispatch_live_sliced_order,
    _execute_live_order,
    _handle_live_broker_exception,
)
from engine.oms_core.exec_paper import (  # noqa: F401
    _dispatch_paper_order,
    _execute_simulate_order,
    _finalize_paper_execution,
    execute_order_batch,
    execute_wing_lock_hedge,
)
from engine.oms_core.fills import (
    establish_reconciliation_baseline,
    ingest_broker_executions,
    record_execution_fill,
    set_ledger_cash_baseline,
)
from engine.oms_core.ledger import (  # noqa: F401
    _UNSET,
    _reconcile_parent_order_in_conn,
    _record_order_event,
    _update_order_status_monotonic,
    cancel_order_intent,
    get_child_orders,
    get_order_intent,
)
from engine.oms_core.ledger_snapshot import get_internal_ledger_snapshot
from engine.oms_core.migrations import (  # noqa: F401
    _INITIALIZED_ORDER_DB_PATHS,
    _ORDERS_SCHEMA_LOCK,
    _ensure_tco_mode_column,
    _init_orders_db,
    _migrate_orders_v1,
    _migrate_orders_v2,
    _migrate_orders_v3,
    clear_schema_ready_cache,
)
from engine.oms_core.ops_metrics import (  # noqa: F401
    _infer_tco_sleeve_group,
    _record_tco_nonfatal,
    get_execution_tco_breakdown,
    query_recent_daily_mtm_snapshots,
    query_recent_reconciliation_logs,
    query_recent_risk_breaches,
    record_daily_mtm_snapshot,
    record_execution_tco,
    record_reconciliation_log,
    record_risk_breach,
    summarize_execution_tco,
)
from engine.oms_core.preview import (  # noqa: F401
    _compute_order_preview_hash,
    _resolve_order_instrument,
    _validate_preview_inputs,
    confirm_order_intent,
    preview_order_intent,
    submit_simulated_order_intent,
)
from engine.oms_core.recovery import (
    emergency_flatten_all_positions,
    escalate_unprotected_live_fill,
    mark_order_carried_to_cas,
    reconcile_cas_carryover_orders,
    recover_stale_inflight_orders,
    sync_execution_orders,
)
from engine.oms_core.reservations import (
    claim_order_submission_and_reserve,
    get_account_commitment_summary,
    release_order_reservation_in_conn,
    reserve_account_risk_allocation,
)
from engine.oms_core.router import (  # noqa: F401
    _execute_via_marketable_limit_chase,
    _smart_router_chase_enabled,
    modify_order_intent,
    ratchet_stop_loss_on_milestone,
)
from engine.oms_core.spreads import (  # noqa: F401
    _hydrate_spread_row,
    create_spread_order_record,
    get_spread_order,
    get_spread_orders,
    link_child_order_to_spread,
    reconcile_spread_orders,
    update_spread_order_status,
)
from engine.oms_core.stream_sync import (  # noqa: F401
    _EARLY_FYERS_TRADES,
    _EARLY_TRADES_LOCK,
    _FYERS_STREAM_BIND_LOCK,
    _FYERS_STREAM_BOUND,
    _MAX_EARLY_TRADE_ORDERS,
    _apply_fyers_stream_order_update_core,
    _buffer_early_fyers_trade,
    _replay_early_fyers_trades,
    apply_fyers_stream_order_update,
    apply_fyers_stream_trade_fill,
    bind_fyers_order_stream,
    reconcile_fill_driven_protection,
    replay_all_pending_early_broker_fills,
)
from engine.security_audit import record_audit_event  # noqa: F401
from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger("chanakya.order_lifecycle")

_ORDERS_POOL: Optional[SQLiteConnectionPool] = None
_ORDERS_POOL_LOCK = threading.Lock()

# Hot-path sub-millisecond funds cache
_FUNDS_CACHE_TTL = 5.0  # 5-second TTL window
_FUNDS_TTL_CACHE: BoundedTTLCache[str, Any] = BoundedTTLCache(
    ttl_seconds=_FUNDS_CACHE_TTL,
    max_size=32,
    name="broker_funds",
)


def _resolve_broker_account_id(broker: Any) -> Optional[str]:
    """Resolve authenticated account/client identifier from broker adapter or profile."""
    if broker is None:
        return None
    for attr in ("account_id", "client_id", "user_id"):
        val = getattr(broker, attr, None)
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val).strip()
    if hasattr(broker, "get_profile"):
        try:
            prof = broker.get_profile()
            for attr in ("client_id", "account_id"):
                val = getattr(prof, attr, None)
                if isinstance(val, (str, int)) and str(val).strip():
                    return str(val).strip()
        except Exception as exc_prof:
            logger.debug("[order_lifecycle] Broker profile account lookup failed: %s", exc_prof)
            return None
    return None


def get_cached_broker_funds(broker: Any, max_age: float = 5.0) -> Any:
    """
    Sub-millisecond in-memory cache for broker available funds.
    Eliminates the 150-350ms synchronous HTTP round-trip on the hot order execution path.
    """
    account_key = str(
        getattr(broker, "account_id", None)
        or getattr(broker, "client_id", None)
        or getattr(broker, "name", "default")
    )
    cached = _FUNDS_TTL_CACHE.get(account_key, ttl_override=max_age)
    if cached is not None:
        return cached

    funds = broker.get_funds()
    _FUNDS_TTL_CACHE.set(account_key, funds)
    return funds


def invalidate_funds_cache(account_key: Optional[str] = None) -> None:
    """Invalidate funds cache on order submission, fill, or cancellation."""
    if account_key:
        _FUNDS_TTL_CACHE.invalidate(account_key)
    else:
        _FUNDS_TTL_CACHE.clear()


def reset_all() -> int:
    """Uniform SSOT cache reset hook for tests and memory guard."""
    return _FUNDS_TTL_CACHE.clear()


def _get_db_path() -> Path:
    from storage.consolidated_topology import resolve_store_path

    p = resolve_store_path("oms", "orders.db")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _get_orders_pool() -> SQLiteConnectionPool:
    global _ORDERS_POOL
    from engine.db_pool import close_sqlite_pool, get_sqlite_pool

    current_path = str(_get_db_path().resolve())
    with _ORDERS_POOL_LOCK:
        if _ORDERS_POOL is not None and _ORDERS_POOL.db_path != current_path:
            close_sqlite_pool(_ORDERS_POOL.db_path)
        _ORDERS_POOL = get_sqlite_pool(current_path, max_conns=5)
        return _ORDERS_POOL


@contextmanager
def _get_orders_db() -> Generator[sqlite3.Connection, None, None]:
    with _get_orders_pool().acquire() as conn:
        yield conn


def close_orders_db() -> None:
    """Release pooled reference for orders without tearing down shared consolidated oms.db pool."""
    global _ORDERS_POOL
    from engine.db_pool import close_sqlite_pool

    with _ORDERS_POOL_LOCK:
        if _ORDERS_POOL is not None:
            if Path(_ORDERS_POOL.db_path).name != "oms.db":
                close_sqlite_pool(_ORDERS_POOL.db_path)
            _ORDERS_POOL = None
    clear_schema_ready_cache()


__all__ = [
    "ORDER_SCHEMA_VERSION",
    "OrderStatus",
    "TERMINAL_ORDER_STATES",
    "is_valid_order_transition",
    "OrderSide",
    "OrderType",
    "ProductType",
    "OrderIntent",
    "get_cached_broker_funds",
    "invalidate_funds_cache",
    "reset_all",
    "close_orders_db",
    "record_daily_mtm_snapshot",
    "record_risk_breach",
    "record_reconciliation_log",
    "query_recent_daily_mtm_snapshots",
    "query_recent_risk_breaches",
    "query_recent_reconciliation_logs",
    "record_execution_tco",
    "summarize_execution_tco",
    "get_execution_tco_breakdown",
    "get_account_commitment_summary",
    "reserve_account_risk_allocation",
    "claim_order_submission_and_reserve",
    "release_order_reservation_in_conn",
    "preview_order_intent",
    "confirm_order_intent",
    "submit_simulated_order_intent",
    "cancel_order_intent",
    "get_order_intent",
    "get_child_orders",
    "is_emergency_lockout_active",
    "set_emergency_lockout",
    "clear_emergency_lockout",
    "execute_order_intent",
    "execute_order_batch",
    "modify_order_intent",
    "ratchet_stop_loss_on_milestone",
    "set_ledger_cash_baseline",
    "establish_reconciliation_baseline",
    "record_execution_fill",
    "ingest_broker_executions",
    "get_internal_ledger_snapshot",
    "apply_fyers_stream_order_update",
    "apply_fyers_stream_trade_fill",
    "reconcile_fill_driven_protection",
    "replay_all_pending_early_broker_fills",
    "bind_fyers_order_stream",
    "mark_order_carried_to_cas",
    "reconcile_cas_carryover_orders",
    "recover_stale_inflight_orders",
    "sync_execution_orders",
    "execute_wing_lock_hedge",
    "emergency_flatten_all_positions",
    "escalate_unprotected_live_fill",
    "create_spread_order_record",
    "link_child_order_to_spread",
    "update_spread_order_status",
    "get_spread_order",
    "get_spread_orders",
    "reconcile_spread_orders",
]
