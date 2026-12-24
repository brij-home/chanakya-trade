"""
web/routers/orders_api.py
─────────────────────────
Modular router for order lifecycle (preview, confirm, execute, batch)
and honest ledger-broker reconciliation endpoints in ChanakyaTrade.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from web.fast_json import FastJSONResponse as JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger("web.routers.orders_api")
router = APIRouter(tags=["Orders & Reconciliation"])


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


class OrderModifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    new_price: Optional[float] = None
    new_trigger_price: Optional[float] = None
    new_quantity: Optional[int] = None


class RiskPreflightRequest(BaseModel):
    symbol: str
    action: str = "BUY"
    quantity: int = 1
    price: float = 0.0
    current_position: Optional[dict] = None
    allow_override: bool = False
    setup_tier: Optional[str] = None


class ReconciliationBaselineRequest(BaseModel):
    """User-declared opening cash for the immutable local execution ledger."""

    opening_cash: float = Field(..., ge=0)
    account_id: Optional[str] = None


class WingLockExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_id: str
    limit_price: Optional[float] = None
    quantity: Optional[int] = None


# ── Route Handlers ────────────────────────────────────────────────────────────


@router.post("/api/orders/preview")
async def api_order_preview(req: OrderPreviewRequest, request: Request):
    """Generate order preview with statutory Indian charges and idempotency key."""
    from engine.order_lifecycle import preview_order_intent
    from engine.security_audit import record_audit_event

    actor = "LOCAL"
    if hasattr(request.state, "user") and request.state.user:
        actor = request.state.user.get("username", request.state.user.get("user_id", "UNKNOWN"))

    try:
        order = await asyncio.to_thread(
            preview_order_intent,
            symbol=req.symbol,
            side=req.side,  # type: ignore
            quantity=req.quantity,
            price=req.price,
            order_type=req.order_type,  # type: ignore
            product=req.product,  # type: ignore
            trigger_price=req.trigger_price,
            idempotency_key=req.idempotency_key,
            no_chase_boundary=req.no_chase_boundary,
            stop_loss=req.stop_loss,
            target=req.target,
            auto_gtt_oco=req.auto_gtt_oco,
            allow_override=(req.allow_override or req.double_confirmed),
            double_confirmed=(req.allow_override or req.double_confirmed),
        )

        await asyncio.to_thread(
            record_audit_event,
            event_type="ORDER_PREVIEW_REQUESTED",
            mode=order.mode,
            actor=actor,
            details={
                "order_id": order.order_id,
                "symbol": order.symbol,
                "side": order.side,
                "qty": order.quantity,
            },
        )
        return JSONResponse(order.to_dict())
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        raise HTTPException(500, str(e))


@router.post("/api/orders/confirm")
async def api_order_confirm(req: OrderConfirmRequest, request: Request):
    """Record the user's final confirmation before an intent can execute."""
    from engine.order_lifecycle import confirm_order_intent
    from engine.security_audit import record_audit_event

    actor = "LOCAL"
    if hasattr(request.state, "user") and request.state.user:
        actor = request.state.user.get("username", request.state.user.get("user_id", "UNKNOWN"))

    try:
        order = await asyncio.to_thread(confirm_order_intent, req.order_id, req.preview_hash)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        status_code = 404 if "not found" in str(exc).lower() else 409
        raise HTTPException(status_code, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc

    await asyncio.to_thread(
        record_audit_event,
        event_type="ORDER_CONFIRMED_BY_USER",
        mode=order.mode,
        actor=actor,
        details={"order_id": order.order_id, "preview_hash": order.preview_hash},
    )
    return JSONResponse(order.to_dict())


@router.post("/api/orders/execute")
async def api_order_execute(req: OrderExecuteRequest, request: Request):
    """Execute order intent with mode gate and double-confirmation validation."""
    from engine.order_lifecycle import execute_order_intent
    from engine.security_audit import record_audit_event

    actor = "LOCAL"
    if hasattr(request.state, "user") and request.state.user:
        actor = request.state.user.get("username", request.state.user.get("user_id", "UNKNOWN"))

    try:
        order = await asyncio.to_thread(
            execute_order_intent,
            order_id=req.order_id,
            allow_override=(req.allow_override or req.double_confirmed),
        )
        await asyncio.to_thread(
            record_audit_event,
            event_type="ORDER_EXECUTE_REQUESTED",
            mode=order.mode,
            actor=actor,
            details={
                "order_id": order.order_id,
                "status": order.status,
                "broker_order_id": order.broker_order_id,
            },
        )
        from web.services.portfolio_service import invalidate_portfolio_cache

        invalidate_portfolio_cache()
        return JSONResponse(order.to_dict())
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        status_code = 404 if "not found" in str(exc).lower() else 409
        raise HTTPException(status_code, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/api/orders/cancel")
async def api_order_cancel(req: OrderCancelRequest, request: Request):
    """Request cancellation for an OMS-owned order and report only confirmed state."""
    from engine.order_lifecycle import cancel_order_intent
    from engine.security_audit import record_audit_event

    actor = "LOCAL"
    if getattr(request.state, "user", None):
        actor = request.state.user.get("username", request.state.user.get("user_id", "UNKNOWN"))
    try:
        result = await asyncio.to_thread(cancel_order_intent, req.order_id)
        await asyncio.to_thread(
            record_audit_event,
            event_type="ORDER_CANCEL_REQUESTED",
            mode=result["mode"],
            actor=actor,
            details=result,
        )
        from web.services.portfolio_service import invalidate_portfolio_cache

        invalidate_portfolio_cache()
        return JSONResponse(result)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            500, "Order cancellation could not be completed; reconcile with broker."
        ) from exc


@router.post("/api/orders/batch/execute")
async def api_order_batch_execute(req: OrderBatchExecuteRequest, request: Request):
    """Execute micro-batch of order intents atomically with mode gate and double-confirmation validation."""
    from engine.order_lifecycle import execute_order_batch
    from engine.security_audit import record_audit_event

    actor = "LOCAL"
    if hasattr(request.state, "user") and request.state.user:
        actor = request.state.user.get("username", request.state.user.get("user_id", "UNKNOWN"))

    try:
        orders = await asyncio.to_thread(execute_order_batch, order_ids=req.order_ids)
        for order in orders:
            await asyncio.to_thread(
                record_audit_event,
                event_type="ORDER_BATCH_EXECUTE_REQUESTED",
                mode=order.mode,
                actor=actor,
                details={
                    "order_id": order.order_id,
                    "status": order.status,
                    "broker_order_id": order.broker_order_id,
                },
            )
        return JSONResponse([o.to_dict() for o in orders])
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        status_code = 404 if "not found" in str(exc).lower() else 409
        raise HTTPException(status_code, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/api/orders/modify")
async def api_order_modify(req: OrderModifyRequest, request: Request):
    """Modify resting or in-flight order intent with broker sync and audit trail."""
    from engine.order_lifecycle import modify_order_intent
    from engine.security_audit import record_audit_event

    actor = "LOCAL"
    if hasattr(request.state, "user") and request.state.user:
        actor = request.state.user.get("username", request.state.user.get("user_id", "UNKNOWN"))

    try:
        order = await asyncio.to_thread(
            modify_order_intent,
            order_id=req.order_id,
            new_price=req.new_price,
            new_trigger_price=req.new_trigger_price,
            new_quantity=req.new_quantity,
            actor=actor,
        )
        await asyncio.to_thread(
            record_audit_event,
            event_type="ORDER_MODIFIED",
            mode=order.mode,
            actor=actor,
            details={
                "order_id": order.order_id,
                "status": order.status,
                "price": order.price,
                "charges": order.charges,
            },
        )
        return JSONResponse(order.to_dict())
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        status_code = 404 if "not found" in str(exc).lower() else 409
        raise HTTPException(status_code, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/api/risk/preflight")
async def api_risk_preflight(req: RiskPreflightRequest):
    """Evaluate order against risk limits, returning structured behavioral guidance & double confirmation requirements."""
    from engine.risk_limits import risk_limits

    res = await asyncio.to_thread(
        risk_limits.evaluate_preflight,
        symbol=req.symbol,
        action=req.action,
        quantity=max(1, req.quantity),
        price=max(0.0, req.price),
        current_position=req.current_position,
        allow_override=req.allow_override,
        setup_tier=req.setup_tier,
    )
    return JSONResponse(res.to_dict())


@router.get("/api/risk/behavioral_status")
async def api_risk_behavioral_status():
    """
    Returns current behavioral anti-tilt metrics, loss streak, drawdown %,
    and mindful co-pilot coaching directives for active trading session.
    """
    from engine.risk_limits import risk_limits

    status = await asyncio.to_thread(risk_limits.get_behavioral_anti_tilt_status)
    return JSONResponse(status)


@router.get("/api/reconciliation")
async def api_reconciliation(broker: Optional[str] = None):
    """
    Ledger vs broker reconciliation.

    Requires a live, authenticated broker snapshot. If no broker session is
    available the endpoint returns status='UNAVAILABLE' — it does NOT compare
    the internal ledger against itself, which would always report a clean
    reconciliation and mask real discrepancies.
    """
    from engine.reconciliation import reconcile_ledger
    from engine.observability import new_correlation_id

    correlation_id = new_correlation_id("reconciliation")

    try:
        from brokers.session import get_execution_broker, get_all_brokers

        if broker:
            all_brks = get_all_brokers()
            live_broker = all_brks.get(broker.lower())
            if live_broker is None:
                raise RuntimeError(f"Broker '{broker}' is not connected.")
        else:
            live_broker = get_execution_broker()

        if live_broker is None:
            raise RuntimeError("No authenticated broker session.")

        broker_positions_raw = await asyncio.to_thread(live_broker.get_positions)
        broker_funds_raw = await asyncio.to_thread(live_broker.get_funds)

        snapshot_at = datetime.now(timezone.utc).isoformat()
        broker_account_id = getattr(live_broker, "account_id", None) or getattr(
            live_broker, "client_id", None
        )
        if not broker_account_id and hasattr(live_broker, "get_profile"):
            try:
                prof = await asyncio.to_thread(live_broker.get_profile)
                broker_account_id = getattr(prof, "user_id", None) or getattr(
                    prof, "client_id", None
                )
            except Exception:
                broker_account_id = None
        broker_account_id = str(broker_account_id or "").strip()
        if not broker_account_id:
            return JSONResponse(
                {
                    "status": "UNAVAILABLE",
                    "reason": "Broker snapshot missing verified account identity.",
                    "broker_positions": None,
                    "broker_cash": None,
                    "internal_positions": None,
                    "internal_cash": None,
                    "broker_account_id": None,
                    "broker_snapshot_at": snapshot_at,
                    "correlation_id": correlation_id,
                }
            )

        def _pos_to_dict(p) -> dict:
            if isinstance(p, dict):
                return {
                    "symbol": p.get("symbol") or p.get("tradingsymbol", ""),
                    "exchange": p.get("exchange", ""),
                    "product": p.get("product") or p.get("productType", ""),
                    "qty": int(p.get("quantity", p.get("qty", 0))),
                    "avg_price": float(p.get("average_price", p.get("avg_price", 0.0))),
                }
            return {
                "symbol": getattr(p, "symbol", ""),
                "exchange": getattr(p, "exchange", ""),
                "product": getattr(p, "product", ""),
                "qty": int(getattr(p, "quantity", 0)),
                "avg_price": float(getattr(p, "avg_price", 0.0)),
            }

        def _funds_cash(f) -> Optional[float]:
            import math as _math

            if isinstance(f, dict):
                raw_val = f.get("available_cash")
                if raw_val is None:
                    raw_val = f.get("net")
            else:
                raw_val = getattr(f, "available_cash", None)
            if raw_val is None or isinstance(raw_val, bool):
                return None
            try:
                parsed = float(raw_val)
                return parsed if _math.isfinite(parsed) else None
            except (TypeError, ValueError):
                return None

        broker_positions = [_pos_to_dict(p) for p in (broker_positions_raw or [])]
        broker_cash = _funds_cash(broker_funds_raw)

    except Exception as broker_exc:
        return JSONResponse(
            {
                "status": "UNAVAILABLE",
                "reason": (
                    f"Reconciliation requires an authenticated broker snapshot. "
                    f"No broker session available: {broker_exc}"
                ),
                "broker_positions": None,
                "broker_cash": None,
                "internal_positions": None,
                "internal_cash": None,
                "broker_account_id": None,
                "broker_snapshot_at": None,
                "correlation_id": correlation_id,
            }
        )

    try:
        from engine.order_lifecycle import get_internal_ledger_snapshot, sync_execution_orders

        await asyncio.to_thread(sync_execution_orders)
        internal = await asyncio.to_thread(get_internal_ledger_snapshot, broker_account_id)
    except Exception as ledger_exc:
        internal = None
        ledger_reason = str(ledger_exc)
    else:
        ledger_reason = ""

    if internal is None or internal.get("status") == "UNAVAILABLE":
        _unavail_reason = (
            (internal.get("reason") or internal.get("rejection_reason") or "")
            if isinstance(internal, dict)
            else ledger_reason
        )
        return JSONResponse(
            {
                "status": "UNAVAILABLE",
                "reason": (
                    "Reconciliation requires an explicit local opening-cash baseline and persisted "
                    f"execution ledger for account {broker_account_id}. {_unavail_reason}"
                ).strip(),
                "broker_positions": broker_positions,
                "broker_cash": broker_cash,
                "internal_positions": None,
                "internal_cash": None,
                "broker_account_id": broker_account_id,
                "broker_snapshot_at": snapshot_at,
                "correlation_id": correlation_id,
            }
        )

    _internal_cash_raw = internal.get("cash")
    _internal_cash: Optional[float] = (
        float(_internal_cash_raw) if _internal_cash_raw is not None else None
    )
    report = await asyncio.to_thread(
        reconcile_ledger,
        internal_positions=internal["positions"],
        broker_positions=broker_positions,
        internal_cash=_internal_cash,
        broker_cash=broker_cash,
        broker_name=broker_account_id,
    )
    result = report.to_dict()
    if internal.get("data_quality_status") not in (None, "AVAILABLE"):
        result["data_quality_status"] = internal.get("data_quality_status")
        result["status"] = "DEGRADED"
        result["is_reconciled"] = False
        result["allow_trading"] = False
    result["broker_name"] = broker or getattr(live_broker, "name", "execution_broker")
    result["broker_account_id"] = broker_account_id
    result["broker_snapshot_at"] = snapshot_at
    result["correlation_id"] = correlation_id
    from web.response_contract import API_SCHEMA_VERSION, normalize_api_status, to_iso_ist

    result["as_of"] = to_iso_ist(result.get("timestamp")) or to_iso_ist(snapshot_at)
    result["canonical_status"] = normalize_api_status(result.get("status"))
    result["schema_version"] = API_SCHEMA_VERSION
    try:
        from engine.order_lifecycle import record_reconciliation_log

        await asyncio.to_thread(
            record_reconciliation_log,
            correlation_id=correlation_id,
            broker_name=str(result["broker_name"]),
            broker_account_id=str(broker_account_id),
            status=str(result.get("status", "UNKNOWN")),
            is_reconciled=bool(result.get("is_reconciled", False)),
            broker_cash=float(broker_cash) if broker_cash is not None else None,
            internal_cash=_internal_cash,
            cash_diff=float(result.get("cash_diff", 0.0) or 0.0),
            mismatches_count=len(result.get("discrepancies", []) or []),
            broker_snapshot_at=str(snapshot_at),
            payload=result,
        )
    except Exception as exc_rec_log:
        logger.debug(f"[orders_api] Non-fatal reconciliation log note: {exc_rec_log}")
    return JSONResponse(result)


@router.post("/api/reconciliation/baseline")
async def api_reconciliation_baseline(req: ReconciliationBaselineRequest):
    """Establish or deliberately reset the local reconciliation baseline."""
    from engine.order_lifecycle import establish_reconciliation_baseline

    try:
        res = await asyncio.to_thread(
            establish_reconciliation_baseline,
            req.opening_cash,
            account_id=req.account_id,
            actor="USER_API",
        )
        try:
            from engine.security_audit import record_audit_event

            await asyncio.to_thread(
                record_audit_event,
                event_type="RECONCILIATION_BASELINE_RESET",
                mode="ADMIN",
                details={
                    "account_id": req.account_id,
                    "opening_cash": float(req.opening_cash),
                    "actor": "USER_API",
                },
            )
        except Exception as exc_aud:
            logger.warning("[orders_api] Baseline audit log note: %s", exc_aud)
    except RuntimeError as exc_rt:
        raise HTTPException(status_code=503, detail=str(exc_rt)) from exc_rt
    return {
        "status": "ok",
        "account_id": res["account_id"],
        "opening_cash": req.opening_cash,
        "message": "Independent ledger baseline saved. Run reconciliation to compare it with the broker.",
    }


@router.get("/api/orders/gtt")
async def api_get_gtts():
    """Fetch active server-side GTT orders from the active broker or paper engine."""
    from engine.modes import get_trading_mode
    from engine.paper import PaperBroker
    from brokers.session import get_execution_broker

    mode = get_trading_mode()
    if mode.is_observe:
        return {"status": "ok", "mode": "DEMO", "gtts": []}
    if mode.is_execute:
        broker = get_execution_broker()
        if broker is None or not hasattr(broker, "get_gtts"):
            return JSONResponse(
                {
                    "status": "unavailable",
                    "mode": "LIVE",
                    "gtts": None,
                    "reason": "Live execution broker GTT feed unavailable",
                },
                status_code=503,
            )
        gtts = await asyncio.to_thread(broker.get_gtts)
        return {"status": "ok", "mode": "LIVE", "gtts": gtts}
    else:
        paper = PaperBroker()
        gtts = await asyncio.to_thread(paper.get_gtts)
        return {"status": "ok", "mode": "PAPER", "gtts": gtts}


@router.delete("/api/orders/gtt/{gtt_id}")
async def api_cancel_gtt(gtt_id: str):
    """Cancel an active server-side GTT order."""
    from engine.modes import get_trading_mode
    from engine.paper import PaperBroker

    mode = get_trading_mode()
    if mode.is_observe:
        raise HTTPException(
            403,
            "GTT cancellation is disabled in OBSERVE (DEMO) mode.",
        )
    if mode.is_execute:
        raise HTTPException(
            409,
            "Live GTT cancellation is disabled until GTT ownership, protection state, and broker outcome are tracked in the OMS. Use the broker app, then reconcile before retrying.",
        )
    else:
        paper = PaperBroker()
        success = await asyncio.to_thread(paper.cancel_gtt, gtt_id)
        return {"status": "ok" if success else "error", "gtt_id": gtt_id, "cancelled": success}


@router.post("/api/orders/wing-lock")
async def api_order_wing_lock(req: WingLockExecuteRequest, request: Request):
    """Execute 1-Click Free-Roll Wing Lock hedge order from alert."""
    from engine.order_lifecycle import execute_wing_lock_hedge

    actor = "LOCAL"
    if hasattr(request.state, "user") and request.state.user:
        actor = request.state.user.get("username", request.state.user.get("user_id", "UNKNOWN"))

    try:
        res = await asyncio.to_thread(
            execute_wing_lock_hedge,
            alert_id=req.alert_id,
            limit_price=req.limit_price,
            quantity=req.quantity,
            actor=actor,
        )
        return JSONResponse(res)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        status_code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc


@router.post("/api/alerts/auto/{alert_id}/wing-lock")
async def api_alert_wing_lock(alert_id: str, request: Request):
    """RESTful alias for 1-Click Free-Roll Wing Lock hedge order from alert ID."""
    from engine.order_lifecycle import execute_wing_lock_hedge

    actor = "LOCAL"
    if hasattr(request.state, "user") and request.state.user:
        actor = request.state.user.get("username", request.state.user.get("user_id", "UNKNOWN"))

    try:
        res = await asyncio.to_thread(
            execute_wing_lock_hedge,
            alert_id=alert_id,
            actor=actor,
        )
        return JSONResponse(res)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        status_code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc


@router.post("/api/orders/flatten-all")
async def api_orders_flatten_all(request: Request, req: Optional[FlattenAllRequest] = None):
    """1-Click Emergency Flatten All Positions & Annihilate Resting Orders."""
    from engine.order_lifecycle import emergency_flatten_all_positions

    actor = "LOCAL"
    if request and hasattr(request.state, "user") and request.state.user:
        actor = request.state.user.get("username", request.state.user.get("user_id", "UNKNOWN"))

    reason = req.reason if req else "MANUAL_EMERGENCY"
    segment = req.segment if req else None

    try:
        res = await asyncio.to_thread(
            emergency_flatten_all_positions,
            actor=actor,
            reason=reason,
            segment=segment,
        )
        return JSONResponse(res)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc


@router.get("/api/orders/spreads")
async def api_list_spread_orders(limit: int = 50):
    """List durable multi-leg spread executions and their child leg intents."""
    from engine.order_lifecycle import get_spread_orders

    spreads = await asyncio.to_thread(get_spread_orders, limit)
    return JSONResponse({"spreads": spreads, "count": len(spreads)})


@router.get("/api/orders/spreads/{spread_id}")
async def api_get_spread_order(spread_id: str):
    """Retrieve a single durable multi-leg spread envelope with child legs."""
    from engine.order_lifecycle import get_spread_order

    spread = await asyncio.to_thread(get_spread_order, spread_id)
    if not spread:
        raise HTTPException(status_code=404, detail=f"Spread {spread_id} not found.")
    return JSONResponse(spread)


@router.get("/api/orders/{order_id}")
async def api_get_order(order_id: str):
    """Retrieve an order intent by its order_id from the ledger."""
    from engine.order_lifecycle import get_order_intent

    intent = await asyncio.to_thread(get_order_intent, order_id)
    if not intent:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found.")
    return JSONResponse(intent.to_dict())


@router.get("/api/orders/{order_id}/children")
async def api_get_order_children(order_id: str):
    """Retrieve all child tranche order intents for a given parent_order_id."""
    from engine.order_lifecycle import get_child_orders

    children = await asyncio.to_thread(get_child_orders, order_id)
    return JSONResponse([c.to_dict() for c in children])
