"""
engine/oms_core/contracts.py — Order status FSM, OrderIntent contract, and emergency lockout state.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Optional


logger = logging.getLogger("chanakya.order_lifecycle")


ORDER_SCHEMA_VERSION = 3


OrderStatus = Literal[
    "DRAFT",
    "PREVIEW",
    "PREVIEWED",
    "CONFIRMED",
    "USER_CONFIRMED",
    "SUBMITTING",
    "SUBMITTED_PAPER",
    "OPEN",
    "PARTIALLY_FILLED",
    "PARTIAL_UNWIND_REQUIRED",
    "CARRIED_TO_CAS",
    "CANCEL_PENDING",
    "FILLED",
    "FILLED_PAPER",
    "CANCELLED",
    "REJECTED",
    "EXPIRED",
    "UNKNOWN_FREEZE",
]


TERMINAL_ORDER_STATES: frozenset[str] = frozenset(
    {"FILLED", "FILLED_PAPER", "CANCELLED", "REJECTED", "EXPIRED"}
)


_ORDER_TRANSITION_RANK: dict[str, int] = {
    "DRAFT": 0,
    "PREVIEW": 1,
    "PREVIEWED": 1,
    "CONFIRMED": 2,
    "USER_CONFIRMED": 2,
    "SUBMITTING": 3,
    "SUBMITTED_PAPER": 3,
    "UNKNOWN_FREEZE": 4,
    "OPEN": 5,
    "PARTIALLY_FILLED": 6,
    "PARTIAL_UNWIND_REQUIRED": 6,
    "CARRIED_TO_CAS": 7,
    "CANCEL_PENDING": 8,
    "FILLED": 10,
    "FILLED_PAPER": 10,
    "CANCELLED": 10,
    "REJECTED": 10,
    "EXPIRED": 10,
}


def is_valid_order_transition(current_status: Any, target_status: Any) -> bool:
    """Enforce monotonic OMS state transitions; terminal states can never regress."""
    curr = str(current_status or "").upper().strip()
    tgt = str(target_status or "").upper().strip()
    if not tgt:
        return False
    if not curr:
        return True
    if curr in TERMINAL_ORDER_STATES:
        # Terminal states cannot transition to any non-identical state (no regression)
        return curr == tgt
    if curr == "CARRIED_TO_CAS" and tgt == "PARTIALLY_FILLED":
        # Feb 2027 Phase 2 CAS carried-over order may receive partial auction fill
        return True
    curr_rank = _ORDER_TRANSITION_RANK.get(curr, -1)
    tgt_rank = _ORDER_TRANSITION_RANK.get(tgt, -1)
    if curr_rank < 0 or tgt_rank < 0:
        return False
    return tgt_rank >= curr_rank


OrderSide = Literal["BUY", "SELL"]


OrderType = Literal["MARKET", "LIMIT", "SL_LIMIT", "SL_MARKET"]


ProductType = Literal["CNC", "MIS", "NRML"]


def _generate_order_id(is_paper: bool = True) -> str:
    """Generate explicit mode-prefixed order ID. Never use fake broker names."""
    prefix = "PAPER" if is_paper else "LIVE"
    return f"{prefix}-{uuid.uuid4().hex[:16].upper()}"


@dataclass
class OrderIntent:
    order_id: str
    idempotency_key: str
    symbol: str
    side: OrderSide
    quantity: int
    price: float
    order_type: OrderType = "LIMIT"
    product: ProductType = "MIS"
    exchange: str = "NSE"
    segment: str = "EQUITY_INTRADAY"
    status: OrderStatus = "DRAFT"
    mode: str = "SIMULATE"
    preview_hash: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    broker_order_id: Optional[str] = None
    charges: dict[str, Any] = field(default_factory=dict)
    rejection_reason: Optional[str] = None
    stop_loss: Optional[float] = None
    target: Optional[float] = None
    auto_gtt_oco: bool = True
    gtt_order_id: Optional[str] = None
    filled_quantity: int = 0
    average_fill_price: Optional[float] = None
    last_sync_at: Optional[str] = None
    parent_order_id: Optional[str] = None
    slice_index: Optional[int] = None
    total_slices: Optional[int] = None
    episode_id: Optional[str] = None
    decision_version: int = 1
    rejection_code: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _row_to_intent(d: dict) -> OrderIntent:
    return OrderIntent(
        order_id=d["order_id"],
        idempotency_key=d["idempotency_key"],
        symbol=d["symbol"],
        exchange=d.get("exchange", "NSE"),
        segment=d.get("segment", "EQUITY_INTRADAY"),
        side=d["side"],  # type: ignore
        quantity=d["quantity"],
        price=d["price"],
        order_type=d["order_type"],  # type: ignore
        product=d["product"],  # type: ignore
        status=d["status"],  # type: ignore
        mode=d["mode"],
        broker_order_id=d.get("broker_order_id"),
        charges=json.loads(d.get("charges_json") or "{}"),
        rejection_reason=d.get("rejection_reason"),
        preview_hash=d.get("preview_hash"),
        stop_loss=d.get("stop_loss"),
        target=d.get("target"),
        auto_gtt_oco=bool(d.get("auto_gtt_oco", 1)),
        gtt_order_id=d.get("gtt_order_id"),
        created_at=d.get("created_at"),
        updated_at=d.get("updated_at"),
        filled_quantity=int(d.get("filled_quantity", 0) or 0),
        average_fill_price=(
            float(d["average_fill_price"]) if d.get("average_fill_price") is not None else None
        ),
        last_sync_at=d.get("last_sync_at"),
        parent_order_id=d.get("parent_order_id"),
        slice_index=d.get("slice_index"),
        total_slices=d.get("total_slices"),
        rejection_code=d.get("rejection_code"),
        episode_id=d.get("episode_id"),
        decision_version=int(d.get("decision_version", 1) or 1),
    )


def _intent_from_ledger_row(row: sqlite3.Row | dict[str, Any], expected_hash: str) -> OrderIntent:
    """Return a typed intent while refusing legacy or mismatched idempotency records."""
    d = dict(row)
    if not d.get("preview_hash"):
        raise ValueError(
            f"Order {d['order_id']} has no immutable preview hash and cannot be reused."
        )
    if d["preview_hash"] != expected_hash:
        raise ValueError(
            f"Idempotency key '{d['idempotency_key']}' matches an existing order with mismatched parameters."
        )
    return OrderIntent(
        order_id=d["order_id"],
        idempotency_key=d["idempotency_key"],
        symbol=d["symbol"],
        exchange=d["exchange"],
        segment=d["segment"],
        side=d["side"],  # type: ignore[arg-type]
        quantity=d["quantity"],
        price=d["price"],
        order_type=d["order_type"],  # type: ignore[arg-type]
        product=d["product"],  # type: ignore[arg-type]
        status=d["status"],  # type: ignore[arg-type]
        mode=d["mode"],
        broker_order_id=d["broker_order_id"],
        charges=json.loads(d["charges_json"] or "{}"),
        rejection_reason=d["rejection_reason"],
        preview_hash=d["preview_hash"],
        stop_loss=d.get("stop_loss"),
        target=d.get("target"),
        auto_gtt_oco=bool(d.get("auto_gtt_oco", 1)),
        gtt_order_id=d.get("gtt_order_id"),
        created_at=d["created_at"],
        updated_at=d["updated_at"],
        filled_quantity=int(d.get("filled_quantity", 0) or 0),
        average_fill_price=(
            float(d["average_fill_price"]) if d.get("average_fill_price") is not None else None
        ),
        last_sync_at=d.get("last_sync_at"),
        parent_order_id=d.get("parent_order_id"),
        slice_index=d.get("slice_index"),
        total_slices=d.get("total_slices"),
        episode_id=d.get("episode_id"),
        decision_version=int(d.get("decision_version") or 1),
        rejection_code=d.get("rejection_code"),
    )


_BROKER_ORDER_STATUS_MAP: dict[str, str] = {
    "COMPLETE": "FILLED",
    "FILLED": "FILLED",
    "TRADED": "FILLED",
    "OPEN": "OPEN",
    "PENDING": "OPEN",
    "TRANSIT": "OPEN",
    "PARTIAL": "PARTIALLY_FILLED",
    "PARTIALLY_FILLED": "PARTIALLY_FILLED",
    "CARRIED_TO_CAS": "CARRIED_TO_CAS",
    "CAS_PENDING": "CARRIED_TO_CAS",
    "CARRIED_FORWARD_CAS": "CARRIED_TO_CAS",
    "AUC_PENDING": "CARRIED_TO_CAS",
    "CANCELLED": "CANCELLED",
    "CANCELED": "CANCELLED",
    "REJECTED": "REJECTED",
    "EXPIRED": "EXPIRED",
    "1": "CANCELLED",
    "2": "FILLED",
    "4": "OPEN",
    "5": "REJECTED",
    "6": "OPEN",
    "7": "EXPIRED",
}


def _normalize_fyers_tag(tag: Any) -> str:
    from market.compliance import canonical_broker_order_tag

    return canonical_broker_order_tag(str(tag or ""))


_emergency_lockout_until: Optional[float] = None


def is_emergency_lockout_active() -> tuple[bool, float]:
    """Check if emergency circuit breaker lockout is currently active."""
    global _emergency_lockout_until
    if _emergency_lockout_until is None:
        return False, 0.0
    now = time.time()
    if now < _emergency_lockout_until:
        return True, _emergency_lockout_until - now
    _emergency_lockout_until = None
    return False, 0.0


def set_emergency_lockout(duration_seconds: float = 3600.0) -> float:
    """Set emergency cooling-off lockout period (default 60 minutes)."""
    global _emergency_lockout_until
    _emergency_lockout_until = time.time() + duration_seconds
    return _emergency_lockout_until


def clear_emergency_lockout() -> None:
    """Clear emergency cooling-off lockout."""
    global _emergency_lockout_until
    _emergency_lockout_until = None
