"""Order lifecycle, ledger, risk, and reconciliation response schemas."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from web.schemas.common import ExtensibleResponse


class OrderPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, max_length=64)
    side: str
    quantity: int = Field(ge=1)
    price: float = Field(gt=0)
    order_type: str = "LIMIT"
    product: str = "MIS"
    trigger_price: Optional[float] = None
    idempotency_key: Optional[str] = None
    no_chase_boundary: Optional[float] = None
    stop_loss: Optional[float] = None
    target: Optional[float] = None
    auto_gtt_oco: bool = True
    allow_override: bool = False
    double_confirmed: bool = False

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("symbol must not be blank")
        return normalized

    @field_validator("side", "order_type", "product")
    @classmethod
    def normalize_order_choices(cls, value: str, info):
        if not isinstance(value, str):
            raise ValueError(f"{info.field_name} must be a string")
        normalized = value.strip().upper()
        allowed = {
            "side": {"BUY", "SELL"},
            "order_type": {"MARKET", "LIMIT", "SL_LIMIT", "SL_MARKET"},
            "product": {"CNC", "MIS", "NRML"},
        }[info.field_name]
        if normalized not in allowed:
            raise ValueError(f"Unsupported {info.field_name}: {value!r}")
        return normalized


class FlattenAllRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reason: str = "MANUAL_EMERGENCY"
    segment: Optional[str] = None


class OrderExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    allow_override: bool = False
    double_confirmed: bool = False


class OrderCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(min_length=1, max_length=128)


class OrderConfirmRequest(OrderExecuteRequest):
    preview_hash: str


class OrderBatchExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_ids: list[str] = Field(min_length=1)


class ReconciliationResponse(ExtensibleResponse):
    status: str
    canonical_status: Optional[str] = None
    schema_version: Optional[str] = None
    as_of: Optional[str] = None
    timestamp: Optional[str] = None
    broker_name: Optional[str] = None
    broker_account_id: Optional[str] = None
    broker_snapshot_at: Optional[str] = None
    correlation_id: Optional[str] = None
    total_positions_checked: Optional[int] = None
    matched_positions_count: Optional[int] = None
    discrepancies_count: Optional[int] = None
    is_reconciled: Optional[bool] = None
    allow_trading: Optional[bool] = None
    discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    cash_internal: Optional[float] = None
    cash_broker: Optional[float] = None
    cash_diff: Optional[float] = None
    summary_verdict: Optional[str] = None
    audit_hash: Optional[str] = None


class ReconciliationBaselineResponse(ExtensibleResponse):
    status: str
    account_id: str
    opening_cash: float
    message: str


class OrderIntentResponse(ExtensibleResponse):
    order_id: Optional[str] = None
    status: Optional[str] = None
    mode: Optional[str] = None
    symbol: Optional[str] = None
    side: Optional[str] = None
    quantity: Optional[int] = None
    price: Optional[float] = None
    preview_hash: Optional[str] = None
    broker_order_id: Optional[str] = None
    rejection_reason: Optional[str] = None


class OrdersLedgerResponse(ExtensibleResponse):
    status: str
    db_exists: bool
    orders: list[dict[str, Any]] = Field(default_factory=list)
    total: int = 0
    limit: int = 100
    offset: int = 0
    truncated: bool = False
    reason: Optional[str] = None


class OrdersLedgerSummaryResponse(ExtensibleResponse):
    status: str
    db_exists: bool
    total: int = 0
    open: int = 0
    pending: int = 0
    filled: int = 0
    rejected: int = 0
    cancelled: int = 0
    unknown_freeze: int = 0
    partial_unwind: int = 0
    active_spreads: int = 0
    reason: Optional[str] = None


class GttListResponse(ExtensibleResponse):
    status: str
    mode: str
    gtts: Optional[Any] = None
    reason: Optional[str] = None


class GttCancelResponse(ExtensibleResponse):
    status: str
    gtt_id: str
    cancelled: bool


class SpreadOrdersListResponse(ExtensibleResponse):
    spreads: list[dict[str, Any]] = Field(default_factory=list)
    count: int


class SpreadOrderResponse(ExtensibleResponse):
    spread_id: Optional[str] = None
    status: Optional[str] = None
    legs: Optional[list[dict[str, Any]]] = None


class BehavioralStatusResponse(ExtensibleResponse):
    status: Optional[str] = None
    loss_streak: Optional[int] = None
    daily_loss_cap_reached: Optional[bool] = None


__all__ = [
    "BehavioralStatusResponse",
    "GttCancelResponse",
    "GttListResponse",
    "OrderIntentResponse",
    "OrdersLedgerResponse",
    "OrdersLedgerSummaryResponse",
    "ReconciliationBaselineResponse",
    "ReconciliationResponse",
    "SpreadOrderResponse",
    "SpreadOrdersListResponse",
]
