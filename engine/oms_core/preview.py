"""
engine/oms_core/preview.py — Instrument resolution, preview hash, confirmation, and simulated submit.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Optional

from engine.oms_core._facade import ol_facade
from engine.oms_core.contracts import OrderIntent, OrderSide, OrderType, ProductType

logger = logging.getLogger("chanakya.order_lifecycle")


def _resolve_order_instrument(symbol: str, product: ProductType):
    """Resolve the only exchange and segment allowed for an order intent."""
    from market.instrument_master import get_verified_contract, is_derivative_query
    from market.instruments import resolve_canonical_instrument

    if is_derivative_query(symbol):
        contract = get_verified_contract(symbol)
        if not contract:
            raise ValueError(
                "Derivative orders require a current provider-verified instrument master record. "
                "Static lot/tick assumptions are not allowed."
            )
        segment = (
            "OPTIONS"
            if str(contract["provider_symbol"]).upper().endswith(("CE", "PE"))
            else "FUTURES"
        )
        return None, str(contract["exchange"]), segment

    inst = resolve_canonical_instrument(symbol)
    if inst.segment == "EQUITY":
        segment = "EQUITY_DELIVERY" if product == "CNC" else "EQUITY_INTRADAY"
    elif inst.segment == "COMMODITY":
        segment = "COMMODITY"
    elif inst.segment == "CURRENCY":
        segment = "CURRENCY"
    elif inst.segment == "FNO" or inst.instrument_type in ("OPTION", "FUTURE"):
        segment = "OPTIONS" if inst.instrument_type == "OPTION" else "FUTURES"
    else:
        segment = inst.segment
    return inst, inst.exchange, segment


def _validate_preview_inputs(
    symbol: str,
    side: str,
    quantity: int,
    price: float,
    order_type: str,
    product: str,
) -> None:
    """Defend the lifecycle boundary for callers that bypass the HTTP schema."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    if side not in ("BUY", "SELL"):
        raise ValueError(f"Unsupported side: {side!r}")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValueError("quantity must be a positive integer")
    if (
        isinstance(price, bool)
        or not isinstance(price, (int, float))
        or not math.isfinite(price)
        or price <= 0
    ):
        raise ValueError("price must be a finite positive number")
    if order_type not in ("MARKET", "LIMIT", "SL_LIMIT", "SL_MARKET"):
        raise ValueError(f"Unsupported order_type: {order_type!r}")
    if product not in ("CNC", "MIS", "NRML"):
        raise ValueError(f"Unsupported product: {product!r}")


def _compute_order_preview_hash(
    *,
    exchange: str,
    symbol: str,
    segment: str,
    side: str,
    quantity: int,
    price: float,
    order_type: str,
    product: str,
    mode: str,
    account_id: str,
    trigger_price: Optional[float] = None,
    stop_loss: Optional[float] = None,
    target: Optional[float] = None,
    no_chase_boundary: Optional[float] = None,
    episode_id: Optional[str] = None,
    decision_version: int = 1,
    auto_gtt_oco: bool = True,
) -> str:
    """Single canonical preview-hash builder shared across preview and execution."""
    canonical_str = (
        f"{exchange}:{symbol.upper()}:{segment}:{side}:"
        f"{quantity}:{float(price):.4f}:{order_type}:{product}:{mode}:{account_id}"
        + (f":trig_{float(trigger_price):.4f}" if trigger_price is not None else "")
        + (f":sl_{float(stop_loss):.4f}" if stop_loss is not None else "")
        + (f":tgt_{float(target):.4f}" if target is not None else "")
        + (
            f":nc_{float(no_chase_boundary):.4f}"
            if no_chase_boundary is not None and float(no_chase_boundary) > 0
            else ""
        )
        + (f":ep_{episode_id}" if episode_id else "")
        + (f":dv_{int(decision_version)}" if episode_id or int(decision_version or 1) != 1 else "")
        + f":gtt_{int(bool(auto_gtt_oco))}"
    )
    return hashlib.sha256(canonical_str.encode()).hexdigest()


def preview_order_intent(
    symbol: str,
    side: OrderSide,
    quantity: int,
    price: float,
    order_type: OrderType = "LIMIT",
    product: ProductType = "MIS",
    idempotency_key: Optional[str] = None,
    *,
    exchange: Optional[str] = None,
    segment: Optional[str] = None,
    no_chase_boundary: Optional[float] = None,
    stop_loss: Optional[float] = None,
    target: Optional[float] = None,
    trigger_price: Optional[float] = None,
    auto_gtt_oco: bool = True,
    allow_override: bool = False,
    double_confirmed: bool = False,
    episode_id: Optional[str] = None,
    decision_version: int = 1,
    account_id: Optional[str] = None,
) -> OrderIntent:
    """
    Generate an order preview with statutory Indian charges, concurrency-safe idempotency check,
    authoritative multi-asset instrument resolution, and explicit PAPER-/LIVE- order ID prefix.

    Exchange and segment are resolved authoritatively from symbol metadata.
    Explicit direct-call values must match that resolution; conflicting values
    are rejected rather than silently rewritten.
    """
    ol_facade()._init_orders_db()
    _validate_preview_inputs(symbol, side, quantity, price, order_type, product)
    from engine.risk_limits import risk_limits, RiskLimitError

    try:
        risk_limits.check(
            symbol=symbol,
            action=side,
            quantity=quantity,
            price=price,
            allow_override=(allow_override or double_confirmed),
        )
    except RiskLimitError as rle:
        raise ValueError(f"Order intent violates risk limits: {rle}") from rle
    if trigger_price is not None:
        if (
            isinstance(trigger_price, bool)
            or not isinstance(trigger_price, (int, float))
            or not math.isfinite(trigger_price)
            or trigger_price <= 0
        ):
            raise ValueError("trigger_price must be a finite positive number")
        trigger_price = float(trigger_price)
    elif order_type in ("SL_LIMIT", "SL_MARKET"):
        trigger_price = float(price)

    if stop_loss is not None:
        if (
            isinstance(stop_loss, bool)
            or not isinstance(stop_loss, (int, float))
            or not math.isfinite(stop_loss)
            or stop_loss <= 0
        ):
            raise ValueError("stop_loss must be a finite positive number")
        stop_loss = float(stop_loss)
        if side == "BUY" and stop_loss >= price:
            raise ValueError(
                f"Stop loss (₹{stop_loss:.2f}) must be strictly below order price (₹{price:.2f}) for BUY orders."
            )
        elif side == "SELL" and stop_loss <= price:
            raise ValueError(
                f"Stop loss (₹{stop_loss:.2f}) must be strictly above order price (₹{price:.2f}) for SELL orders."
            )

    if target is not None:
        if (
            isinstance(target, bool)
            or not isinstance(target, (int, float))
            or not math.isfinite(target)
            or target <= 0
        ):
            raise ValueError("target must be a finite positive number")
        target = float(target)
        if side == "BUY" and target <= price:
            raise ValueError(
                f"Target (₹{target:.2f}) must be strictly above order price (₹{price:.2f}) for BUY orders."
            )
        elif side == "SELL" and target >= price:
            raise ValueError(
                f"Target (₹{target:.2f}) must be strictly below order price (₹{price:.2f}) for SELL orders."
            )
    _, resolved_exchange, resolved_segment = ol_facade()._resolve_order_instrument(symbol, product)

    if exchange is not None and exchange.upper() != resolved_exchange:
        raise ValueError(
            f"exchange override {exchange!r} conflicts with canonical exchange {resolved_exchange!r}"
        )
    if segment is not None and segment.upper() != resolved_segment:
        raise ValueError(
            f"segment override {segment!r} conflicts with canonical segment {resolved_segment!r}"
        )

    mode_info = ol_facade().get_trading_mode()
    mode_name = mode_info.mode.name
    is_paper = not mode_info.is_execute

    if mode_info.is_execute and not idempotency_key:
        raise ValueError("idempotency_key is required for live order preview")

    # For non-live orders without client key, generate random UUID to allow distinct intentional orders
    idemp = idempotency_key or f"IDEMP-{uuid.uuid4().hex}"

    _resolved_acc = account_id
    if not _resolved_acc:
        if is_paper:
            _resolved_acc = "SIMULATED_PAPER_ACCOUNT"
        else:
            _resolved_acc = os.environ.get("BROKER_ACCOUNT_ID") or ""
            if not _resolved_acc:
                try:
                    from brokers.session import get_execution_broker

                    _resolved_acc = (
                        ol_facade()._resolve_broker_account_id(get_execution_broker()) or ""
                    )
                except Exception as exc_acc:
                    logger.debug("[order_lifecycle] Preview account lookup note: %s", exc_acc)
            if not _resolved_acc:
                _resolved_acc = "LIVE_ACCOUNT"

    # Canonical request string that cryptographically binds ALL structural parameters, active mode,
    # signal episode boundaries, account, and protections (EXEC-17)
    computed_preview_hash = _compute_order_preview_hash(
        exchange=resolved_exchange,
        symbol=symbol.upper(),
        segment=resolved_segment,
        side=side,
        quantity=quantity,
        price=price,
        order_type=order_type,
        product=product,
        mode=mode_name,
        account_id=_resolved_acc,
        trigger_price=trigger_price,
        stop_loss=stop_loss,
        target=target,
        no_chase_boundary=no_chase_boundary,
        episode_id=episode_id,
        decision_version=decision_version,
        auto_gtt_oco=auto_gtt_oco,
    )

    from brokers.session import get_execution_broker_key

    exec_key = get_execution_broker_key() or "fyers"
    is_zero_brokerage = exec_key.lower() == "flattrade"
    active_plan = (
        os.environ.get("FYERS_PLAN", "PRIME").upper() if exec_key.lower() == "fyers" else None
    )

    charges = ol_facade().calculate_transaction_charges(
        price=price,
        quantity=quantity,
        segment=resolved_segment,  # type: ignore
        side=side,  # type: ignore
        broker_flat_fee=0.0 if is_zero_brokerage else None,
        brokerage_rate=0.0 if is_zero_brokerage else None,
        exchange=resolved_exchange,
        broker=exec_key,
        broker_plan=active_plan,
    )
    charges_dict = charges.to_dict()
    charges_dict["execution_broker"] = exec_key
    charges_dict["is_zero_brokerage"] = is_zero_brokerage
    if is_zero_brokerage:
        charges_dict["brokerage_savings"] = 20.0
    if trigger_price is not None:
        charges_dict["trigger_price"] = float(trigger_price)
    if no_chase_boundary is not None and no_chase_boundary > 0:
        charges_dict["no_chase_boundary"] = float(no_chase_boundary)

    try:
        from market.order_book import get_depth_book

        clean_sym = (
            symbol.replace("NSE:", "")
            .replace("BSE:", "")
            .replace("NFO:", "")
            .replace("MCX:", "")
            .strip()
            .upper()
        )
        book = get_depth_book(clean_sym)
        if (side.upper() == "BUY" and book.best_ask > 0) or (
            side.upper() == "SELL" and book.best_bid > 0
        ):
            sweep_res = book.simulate_sweep(side=side, quantity=quantity)
            charges_dict["slippage_model"] = sweep_res
            slip_bps = float(sweep_res.get("slippage_bps", 0.0) or 0.0)
            if slip_bps >= 50.0:
                charges_dict["slippage_warning"] = (
                    f"High Slippage Hazard: Sweeping order book incurs {slip_bps:.0f} bps "
                    f"({slip_bps / 100:.2f}%) adverse price impact. Recommend LIMIT order."
                )
            if not sweep_res.get("is_fully_fillable", True):
                charges_dict["liquidity_warning"] = (
                    f"Thin Book Liquidity Warning: Requested {quantity} units exceeds visible depth "
                    f"(shortfall: {sweep_res.get('unfilled_qty')} units). High partial fill risk."
                )
            imbalance = book.get_imbalance()
            if side.upper() == "BUY" and imbalance < -0.65:
                charges_dict["orderbook_imbalance_warning"] = (
                    f"Institutional Ask Wall Warning: Order book is heavily supply-skewed "
                    f"(imbalance: {imbalance:.2f}). Aggressive buyers risk getting trapped into absorption."
                )
            elif side.upper() == "SELL" and imbalance > 0.65:
                charges_dict["orderbook_imbalance_warning"] = (
                    f"Institutional Bid Wall Warning: Order book is heavily demand-skewed "
                    f"(imbalance: {imbalance:.2f}). Aggressive sellers risk getting trapped into absorption."
                )

        if no_chase_boundary is not None and no_chase_boundary > 0:
            charges_dict["no_chase_boundary"] = float(no_chase_boundary)
            sweep_vwap = sweep_res.get("sweep_vwap") if sweep_res else None
            if sweep_vwap:
                charges_dict["depth_sweep_vwap"] = float(sweep_vwap)

            if side.upper() == "BUY":
                if sweep_vwap and sweep_vwap > no_chase_boundary:
                    charges_dict["no_chase_violation"] = (
                        f"FOMO Depth Sweep Violation: Simulated fill VWAP ₹{sweep_vwap:,.2f} sweeps past "
                        f"no-chase boundary ₹{no_chase_boundary:,.2f} (best ask was ₹{book.best_ask:,.2f}, "
                        f"slippage: {charges_dict.get('orderbook_slippage_pct', 0.0):.2f}%)."
                    )
                elif book.best_ask > 0 and book.best_ask > no_chase_boundary:
                    charges_dict["no_chase_violation"] = (
                        f"FOMO Violation: Best ask ₹{book.best_ask:,.2f} already exceeds "
                        f"no-chase boundary ₹{no_chase_boundary:,.2f}."
                    )
            elif side.upper() == "SELL":
                if sweep_vwap and sweep_vwap < no_chase_boundary:
                    charges_dict["no_chase_violation"] = (
                        f"FOMO Depth Sweep Violation: Simulated fill VWAP ₹{sweep_vwap:,.2f} sweeps below "
                        f"no-chase boundary ₹{no_chase_boundary:,.2f} (best bid was ₹{book.best_bid:,.2f}, "
                        f"slippage: {charges_dict.get('orderbook_slippage_pct', 0.0):.2f}%)."
                    )
                elif book.best_bid > 0 and book.best_bid < no_chase_boundary:
                    charges_dict["no_chase_violation"] = (
                        f"FOMO Violation: Best bid ₹{book.best_bid:,.2f} already below "
                        f"no-chase boundary ₹{no_chase_boundary:,.2f}."
                    )
    except Exception as e_sweep:
        logger.debug(f"[order_lifecycle] Depth sweep modeling skipped for {symbol}: {e_sweep}")

    # Exchange Order Quantity Freeze Limit Check
    try:
        from engine.smart_order_router import get_exchange_freeze_limit

        qualified_symbol = symbol if ":" in str(symbol) else f"{resolved_exchange}:{symbol}"
        freeze_limit = get_exchange_freeze_limit(qualified_symbol, segment=resolved_segment)
        if quantity > freeze_limit:
            num_tranches = math.ceil(quantity / freeze_limit)
            charges_dict["freeze_limit"] = freeze_limit
            charges_dict["freeze_warning"] = (
                f"Exchange Freeze Slicer: Quantity {quantity} exceeds single-order limit ({freeze_limit}). "
                f"Will be automatically executed across {num_tranches} child tranches."
            )
            charges_dict["sliced_execution_required"] = True
            charges_dict["suggested_tranches"] = num_tranches
    except Exception as e_fz:
        logger.debug(f"[order_lifecycle] Freeze limit check skipped for {symbol}: {e_fz}")

    intent = ol_facade().OrderIntent(
        order_id=ol_facade()._generate_order_id(is_paper=is_paper),
        symbol=symbol.upper(),
        exchange=resolved_exchange,
        segment=resolved_segment,
        side=side,
        quantity=quantity,
        price=price,
        order_type=order_type,
        product=product,
        idempotency_key=idemp,
        status="PREVIEW",
        mode=mode_name,
        preview_hash=computed_preview_hash,
        charges=charges_dict,
        stop_loss=stop_loss,
        target=target,
        auto_gtt_oco=auto_gtt_oco,
        episode_id=episode_id,
        decision_version=int(decision_version or 1),
    )

    # Concurrency-safe atomic insert: INSERT ... ON CONFLICT(idempotency_key) DO NOTHING
    from market.clock_sync import exchange_now_utc

    now_iso = exchange_now_utc().isoformat()
    with ol_facade()._get_orders_pool().transaction() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            INSERT INTO orders_ledger (
                order_id, idempotency_key, symbol, exchange, segment, side, quantity, price,
                order_type, product, status, mode, broker_order_id, charges_json,
                rejection_reason, preview_hash, stop_loss, target, auto_gtt_oco, gtt_order_id,
                created_at, updated_at, account_id, episode_id, decision_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(idempotency_key) DO NOTHING
            """,
            (
                intent.order_id,
                intent.idempotency_key,
                intent.symbol,
                intent.exchange,
                intent.segment,
                intent.side,
                intent.quantity,
                intent.price,
                intent.order_type,
                intent.product,
                intent.status,
                intent.mode,
                intent.broker_order_id,
                json.dumps(intent.charges),
                intent.rejection_reason,
                intent.preview_hash,
                intent.stop_loss,
                intent.target,
                1 if intent.auto_gtt_oco else 0,
                intent.gtt_order_id,
                now_iso,
                now_iso,
                _resolved_acc,
                episode_id,
                int(decision_version or 1),
            ),
        )
        if cursor.rowcount == 0:
            conn.row_factory = sqlite3.Row
            existing = conn.execute(
                "SELECT * FROM orders_ledger WHERE idempotency_key = ?", (idemp,)
            ).fetchone()
            if not existing:
                raise RuntimeError("Idempotency conflict could not be resolved; retry the preview.")
            existing_data = dict(existing)
            if existing_data["mode"] != mode_name:
                raise PermissionError(
                    f"Idempotency key '{idemp}' was created under mode {existing_data['mode']}, "
                    f"but active mode is {mode_name}. Cross-mode order intent reuse is prohibited."
                )
            return ol_facade()._intent_from_ledger_row(existing_data, computed_preview_hash)

        # Authoritatively re-read the row (either just inserted or previously existing)
        row = conn.execute(
            "SELECT * FROM orders_ledger WHERE idempotency_key = ?", (idemp,)
        ).fetchone()
        if not row:
            raise RuntimeError(
                f"Failed to persist or fetch order intent for idempotency key '{idemp}'."
            )
        d = dict(row)

    if d["mode"] != mode_name:
        raise PermissionError(
            f"Idempotency key '{idemp}' was created under mode {d['mode']}, but active mode is {mode_name}. "
            "Cross-mode order intent reuse is strictly prohibited."
        )
    saved_intent = ol_facade()._intent_from_ledger_row(d, computed_preview_hash)

    ol_facade().record_audit_event(
        event_type="ORDER_PREVIEW_GENERATED",
        mode=saved_intent.mode,
        actor="SYSTEM",
        details={
            "order_id": saved_intent.order_id,
            "symbol": saved_intent.symbol,
            "exchange": saved_intent.exchange,
            "segment": saved_intent.segment,
            "side": saved_intent.side,
            "qty": saved_intent.quantity,
            "preview_hash": saved_intent.preview_hash,
        },
    )
    ol_facade()._record_order_event(
        saved_intent.order_id,
        "PREVIEW_GENERATED",
        payload={
            "status": saved_intent.status,
            "mode": saved_intent.mode,
            "preview_hash": saved_intent.preview_hash,
        },
    )

    return saved_intent


def confirm_order_intent(order_id: str, preview_hash: str) -> OrderIntent:
    """
    Transition a PREVIEW order to CONFIRMED state with mode and preview hash validation.
    """
    ol_facade()._init_orders_db()
    mode_info = ol_facade().get_trading_mode()
    now_iso = datetime.now(timezone.utc).isoformat()

    with ol_facade()._get_orders_pool().transaction() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM orders_ledger WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            raise ValueError(f"Order {order_id} not found.")
        d = dict(row)

        if not preview_hash or d.get("preview_hash") != preview_hash:
            raise ValueError("Order preview hash does not match the server-generated intent.")

        if d["mode"] != mode_info.mode.name:
            raise PermissionError(
                f"Order {order_id} was generated in {d['mode']} mode but confirmation was attempted in "
                f"{mode_info.mode.name} mode. Cross-mode confirmation is strictly prohibited."
            )

        if d["status"] == "CONFIRMED":
            return ol_facade()._row_to_intent(d)

        if d["status"] != "PREVIEW":
            raise ValueError(
                f"Order {order_id} cannot be confirmed because current status is '{d['status']}'."
            )

        # 60-Second Preview TTL Staleness Guard (EXEC-18: Fail-closed on missing/unparseable created_at)
        created_at_val = d.get("created_at")
        if not created_at_val or not isinstance(created_at_val, str):
            raise ValueError(
                f"Order preview {order_id} has missing or invalid created_at timestamp. Failing closed."
            )
        try:
            from market.clock_sync import exchange_now_utc

            if created_at_val.endswith("Z"):
                created_dt = datetime.fromisoformat(created_at_val.replace("Z", "+00:00"))
            elif "+" in created_at_val or ("-" in created_at_val[10:]):
                created_dt = datetime.fromisoformat(created_at_val)
            else:
                created_dt = datetime.fromisoformat(created_at_val).replace(tzinfo=timezone.utc)
            age_sec = (exchange_now_utc() - created_dt).total_seconds()
            if age_sec > 60.0:
                raise TimeoutError(
                    f"Order preview {order_id} has expired (age: {age_sec:.1f}s > 60.0s TTL). "
                    "Re-generate order preview to prevent stale price slippage."
                )
        except TimeoutError:
            raise
        except Exception as exc:
            raise ValueError(
                f"Order preview {order_id} has unparseable created_at timestamp '{created_at_val}': {exc}. Failing closed."
            )

        cursor = conn.execute(
            """
            UPDATE orders_ledger
            SET status = 'CONFIRMED', updated_at = ?
            WHERE order_id = ? AND status = 'PREVIEW' AND mode = ?
            """,
            (now_iso, order_id, mode_info.mode.name),
        )
        if cursor.rowcount == 0:
            raise ValueError(f"Concurrent state conflict confirming order {order_id}.")

        updated_row = conn.execute(
            "SELECT * FROM orders_ledger WHERE order_id = ?", (order_id,)
        ).fetchone()
        confirmed = ol_facade()._row_to_intent(dict(updated_row))
    ol_facade()._record_order_event(order_id, "CONFIRMED", payload={"status": confirmed.status})
    return confirmed


def submit_simulated_order_intent(
    *,
    symbol: str,
    side: OrderSide,
    quantity: int,
    price: float,
    order_type: OrderType = "LIMIT",
    product: ProductType = "MIS",
    trigger_price: Optional[float] = None,
    stop_loss: Optional[float] = None,
    target: Optional[float] = None,
    auto_gtt_oco: bool = False,
) -> OrderIntent:
    """Create, confirm, and execute one order only through the simulated OMS.

    Legacy CLI surfaces use this adapter instead of calling a configured broker
    directly. It deliberately has no live mode path and requires an explicit
    positive reference price even for MARKET orders so the ledger never records
    an unpriced intention as an execution decision.
    """
    mode_info = ol_facade().get_trading_mode()
    if mode_info.mode.name != "SIMULATE":
        raise PermissionError(
            "This entry point only supports SIMULATE mode. Use the authenticated order ticket "
            "for any live order; direct CLI broker placement is disabled."
        )
    if (
        not isinstance(price, (int, float))
        or isinstance(price, bool)
        or not math.isfinite(price)
        or price <= 0
    ):
        raise ValueError("A finite positive reference price is required for a simulated order.")

    preview = ol_facade().preview_order_intent(
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=float(price),
        order_type=order_type,
        product=product,
        trigger_price=trigger_price,
        stop_loss=stop_loss,
        target=target,
        auto_gtt_oco=auto_gtt_oco,
    )
    confirmed = ol_facade().confirm_order_intent(preview.order_id, preview.preview_hash or "")
    return ol_facade().execute_order_intent(confirmed.order_id)
