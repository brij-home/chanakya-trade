"""Fyers core order execution, modification, cancellation, status polling, and order/trade books mixin."""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

from brokers.base import Order, OrderRequest, OrderResponse
from brokers.fyers_parts import transport as _tr
from brokers.fyers_parts.symbols import round_price_to_tick, to_fyers_symbol as _to_fyers_symbol
from market.fyers_circuit_breaker import CircuitPlane
from market.fyers_rate_gate import FyersCallCategory, OrderActionPriority

logger = logging.getLogger("brokers.fyers")

_FYERS_STATUS_LABELS: dict[int, str] = {
    1: "CANCELLED",
    2: "COMPLETE",
    4: "OPEN",
    5: "REJECTED",
    6: "OPEN",
}


class FyersOrdersMixin:
    """Core order lifecycle methods plus get_order_status() for FyersAPI."""

    @staticmethod
    def _to_fyers_order_type(order_type: str) -> int:
        """Map order type to Fyers API v3 numeric code: 1 LIMIT, 2 MARKET, 3 SL-M, 4 SL-L."""
        from brokers.order_types import normalize_order_type

        norm = normalize_order_type(order_type)
        return {
            "LIMIT": 1,
            "MARKET": 2,
            "SL_MARKET": 3,
            "SL_LIMIT": 4,
        }[norm]

    @staticmethod
    def _map_order_row(item: dict[str, Any]) -> Order:
        symbol = item.get("symbol", "")
        exch = symbol.split(":")[0] if ":" in symbol else "NSE"
        ticker = symbol.split(":")[-1].split("-")[0] if ":" in symbol else symbol
        raw_t = item.get("type", 1)
        mapped_type = (
            "LIMIT"
            if raw_t == 1
            else ("MARKET" if raw_t == 2 else ("SL_MARKET" if raw_t == 3 else "SL_LIMIT"))
        )
        return Order(
            order_id=str(item.get("id", "")),
            symbol=ticker,
            exchange=exch,
            transaction_type="BUY" if item.get("side", 0) == 1 else "SELL",
            quantity=int(item.get("qty", 0)),
            order_type=mapped_type,
            product=item.get("productType", "CNC"),
            status=str(item.get("status", "")),
            price=float(item.get("limitPrice", 0)) or None,
            average_price=float(item.get("tradedPrice", 0)) or None,
            filled_quantity=int(item.get("filledQty", 0)),
            tag=str(item.get("orderTag") or "").strip() or None,
        )

    def place_order(self, req: OrderRequest) -> OrderResponse:
        if not self.is_authenticated():
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers session is expired or unauthenticated. Order rejected.",
            )
        fyers = self._get_order_fyers()
        if not fyers:
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers SDK instance unavailable.",
            )
        product_map = {
            "CNC": "CNC",
            "MIS": "INTRADAY",
            "INTRADAY": "INTRADAY",
            "NRML": "MARGIN",
            "MARGIN": "MARGIN",
            "CO": "CO",
            "BO": "BO",
        }
        from market.compliance import canonical_broker_order_tag, enforce_offline_order_false

        fyers_sym = _to_fyers_symbol(f"{req.exchange}:{req.symbol}" if req.exchange else req.symbol)
        eff_type = self._to_fyers_order_type(req.order_type)
        limit_px = (
            round_price_to_tick(float(req.price), symbol=fyers_sym)
            if eff_type in (1, 4) and req.price
            else 0.0
        )
        stop_px = (
            round_price_to_tick(float(req.trigger_price), symbol=fyers_sym)
            if req.trigger_price
            else 0.0
        )
        tx_type = (req.transaction_type or "").upper()
        if tx_type == "BUY":
            side = 1
        elif tx_type == "SELL":
            side = -1
        else:
            raise ValueError(
                f"Invalid transaction type: '{req.transaction_type}'. Must be 'BUY' or 'SELL'."
            )

        sor_on = os.environ.get("SMART_ORDER_ROUTER_ENABLED", "1").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        )
        if sor_on and eff_type == 2 and float(req.price or 0.0) > 0:
            slip_frac = 0.0035
            ref_px = float(req.price)
            cap_px = (
                ref_px * (1.0 + slip_frac) if side == 1 else max(0.05, ref_px * (1.0 - slip_frac))
            )
            eff_type = 1
            limit_px = round_price_to_tick(cap_px, symbol=fyers_sym)
            logger.info(
                "[FyersAPI] SmartOrderRouter clamped MARKET -> marketable LIMIT @ %.2f (ref=%.2f) for %s",
                limit_px,
                ref_px,
                fyers_sym,
            )

        prod_key = (req.product or "").upper()
        if prod_key not in product_map:
            raise ValueError(
                f"Invalid product type: '{req.product}'. Supported products: {list(product_map.keys())}"
            )
        fyers_product = product_map[prod_key]

        raw_tag = str(getattr(req, "tag", "") or "").strip()
        fyers_tag = canonical_broker_order_tag(raw_tag)

        payload = {
            "symbol": fyers_sym,
            "qty": int(req.quantity),
            "type": eff_type,
            "side": side,
            "productType": fyers_product,
            "limitPrice": limit_px,
            "stopPrice": stop_px,
            "validity": req.validity or "DAY",
            "disclosedQty": 0,
            "offlineOrder": False,
        }
        if fyers_tag:
            payload["orderTag"] = fyers_tag
        payload = enforce_offline_order_false(payload)
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers circuit breaker is OPEN. Live order placement blocked to prevent uncoordinated submission.",
            )
        raw_tag_u = raw_tag.upper()
        order_prio = (
            OrderActionPriority.EXIT
            if any(k in raw_tag_u for k in ("EXIT", "FLATTEN", "UNWIND", "PEX", "SL"))
            or any(k in fyers_tag for k in ("EXIT", "FLATTEN", "UNWIND", "SL"))
            else OrderActionPriority.ENTRY
        )
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(
            category=FyersCallCategory.ORDER, action_priority=order_prio
        ):
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers rate gate rejected order: emergency order cap reached or rate limit exceeded.",
            )
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.place_order(payload)
        if _tr._is_fyers_auth_error(data):
            logger.warning(
                f"[FyersAPI] Place order auth rejection ({data.get('message')}). Checking orderbook before retry..."
            )
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_order_fyers()
                already_placed = False
                orderbook_verified = False
                _fyers_rate_limiter = _tr._facade_rate_limiter()
                if fyers and _fyers_rate_limiter.acquire(
                    category=FyersCallCategory.ORDER, action_priority=order_prio
                ):
                    try:
                        ob_check = fyers.orderbook()
                        if isinstance(ob_check, dict) and ob_check.get("s") == "ok":
                            orderbook_verified = True
                            for ob_item in ob_check.get("orderBook", []) or []:
                                ob_tag = canonical_broker_order_tag(ob_item.get("orderTag"))
                                if fyers_tag:
                                    if not ob_tag or ob_tag != fyers_tag:
                                        continue
                                elif ob_tag:
                                    continue
                                if (
                                    ob_item.get("symbol") == fyers_sym
                                    and int(ob_item.get("qty", 0) or 0) == int(req.quantity)
                                    and int(ob_item.get("side", 0) or 0) == side
                                    and ob_item.get("status") in (1, 2, 4, 6)
                                ):
                                    logger.warning(
                                        "[FyersAPI] Orderbook shows matching order %s (tag=%s) after auth error; skipping duplicate place_order retry.",
                                        ob_item.get("id"),
                                        fyers_tag or "<untagged>",
                                    )
                                    data = {
                                        "s": "ok",
                                        "id": ob_item.get("id", ""),
                                        "message": "Recovered existing order from orderbook after auth error",
                                    }
                                    already_placed = True
                                    break
                    except Exception as e_ob:
                        logger.warning(
                            f"[FyersAPI] Pre-retry orderbook lookup failed (aborting retry to avoid duplicates): {e_ob}"
                        )
                if (
                    not already_placed
                    and orderbook_verified
                    and fyers
                    and _fyers_rate_limiter.acquire(
                        category=FyersCallCategory.ORDER, action_priority=order_prio
                    )
                ):
                    data = fyers.place_order(payload)
                elif not already_placed and not orderbook_verified:
                    return OrderResponse(
                        order_id="",
                        status="UNKNOWN",
                        message="Auth retry aborted because orderbook reconciliation failed; manual verification required.",
                    )
            if _tr._is_fyers_auth_error(data):
                err_msg = (
                    data.get("message", "Auth failure") if isinstance(data, dict) else str(data)
                )
                _tr._record_fyers_failure_if_applicable(
                    data, err_msg=err_msg, default_status_code=-16, plane=CircuitPlane.EXECUTION
                )
        elif not isinstance(data, dict) or data.get("s") != "ok":
            _tr._record_fyers_failure_if_applicable(data, plane=CircuitPlane.EXECUTION)

        if not isinstance(data, dict):
            return OrderResponse(
                order_id="",
                status="UNKNOWN",
                message=f"Ambiguous non-dict broker response: {type(data).__name__}",
            )

        if data.get("s") == "ok":
            _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)
            self.invalidate_portfolio_caches()
            return OrderResponse(
                order_id=str(data.get("id", "")),
                status="OPEN",
                message=data.get("message", "Order placed"),
            )

        if data.get("code") == -99:
            return OrderResponse(
                order_id=str(data.get("id", "") or ""),
                status="UNKNOWN",
                message=str(data.get("message", "Ambiguous transport timeout (-99)")),
            )

        return OrderResponse(
            order_id=str(data.get("id", "")),
            status="REJECTED",
            message=data.get("message", "Order rejected"),
        )

    def place_basket_orders(self, orders: list[OrderRequest]) -> list[OrderResponse]:
        """Place multiple orders atomically in a single batch network call."""
        fyers = self._get_order_fyers()
        product_map = {
            "CNC": "CNC",
            "MIS": "INTRADAY",
            "INTRADAY": "INTRADAY",
            "NRML": "MARGIN",
            "MARGIN": "MARGIN",
            "CO": "CO",
            "BO": "BO",
        }
        from market.compliance import enforce_offline_order_false

        payload_orders = []
        for req in orders:
            fyers_sym = _to_fyers_symbol(
                f"{req.exchange}:{req.symbol}" if req.exchange else req.symbol
            )
            eff_type = self._to_fyers_order_type(req.order_type)
            limit_px = (
                round_price_to_tick(float(req.price), symbol=fyers_sym)
                if eff_type in (1, 4) and req.price
                else 0.0
            )
            stop_px = (
                round_price_to_tick(float(req.trigger_price), symbol=fyers_sym)
                if req.trigger_price
                else 0.0
            )
            payload_orders.append(
                enforce_offline_order_false(
                    {
                        "symbol": fyers_sym,
                        "qty": int(req.quantity),
                        "type": eff_type,
                        "side": 1 if req.transaction_type == "BUY" else -1,
                        "productType": product_map.get(req.product, "CNC"),
                        "limitPrice": limit_px,
                        "stopPrice": stop_px,
                        "validity": req.validity or "DAY",
                        "disclosedQty": 0,
                        "offlineOrder": False,
                    }
                )
            )
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(
            category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.EXIT
        ):
            return [
                OrderResponse(
                    order_id="",
                    status="REJECTED",
                    message="Fyers rate gate denied permit for basket order",
                )
                for _ in orders
            ]
        data = fyers.place_basket_orders(payload_orders)
        responses = []
        for item in data.get("data", []) if isinstance(data, dict) else []:
            responses.append(
                OrderResponse(
                    order_id=str(item.get("id", "")),
                    status=str(item.get("status", "SUBMITTED")),
                    message=item.get("message", "Basket order placed"),
                )
            )
        if not responses and orders:
            err_msg = (
                data.get("message") if isinstance(data, dict) else None
            ) or "Basket order rejected by broker"
            return [
                OrderResponse(
                    order_id="",
                    status="REJECTED",
                    message=err_msg,
                )
                for _ in orders
            ]
        return responses

    def modify_basket_orders(self, orders: list[dict]) -> list[dict]:
        """Modify multiple pending orders atomically in a single batch network call."""
        fyers = self._get_order_fyers()
        if not fyers or not orders:
            return []
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(
            category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.EXIT
        ):
            return [{"s": "error", "message": "Fyers rate gate denied permit"}]
        data = fyers.modify_basket_orders(orders)
        if isinstance(data, dict):
            return data.get("data", []) or [data]
        return []

    def cancel_basket_orders(self, order_ids: list[str] | list[dict]) -> list[dict]:
        """Cancel multiple pending orders atomically in a single batch network call."""
        fyers = self._get_order_fyers()
        if not fyers or not order_ids:
            return []
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(
            category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.EXIT
        ):
            return [{"s": "error", "message": "Fyers rate gate denied permit"}]
        payload = [{"id": str(x)} if isinstance(x, str) else x for x in order_ids]
        data = fyers.cancel_basket_orders(payload)
        if isinstance(data, dict):
            return data.get("data", []) or [data]
        return []

    def place_multileg_order(
        self,
        order_type_or_legs: Any = None,
        legs: Optional[list[dict]] = None,
        order_type: Optional[str] = None,
        product: Optional[str] = None,
        product_type: Optional[str] = None,
        **kwargs,
    ) -> OrderResponse:
        """Place multi-leg options strategy order (e.g. Bull Call Spread, Straddle, Iron Condor)."""
        fyers = self._get_order_fyers()
        actual_legs = legs
        actual_order_type = order_type
        if isinstance(order_type_or_legs, list):
            actual_legs = order_type_or_legs
        elif isinstance(order_type_or_legs, str):
            actual_order_type = order_type_or_legs

        actual_legs = actual_legs or []
        num_legs = len(actual_legs)
        eff_order_type = actual_order_type or f"{num_legs}L"
        eff_product = product or product_type or "MARGIN"

        from market.compliance import enforce_offline_order_false

        payload_legs = {}
        for idx, leg in enumerate(actual_legs, start=1):
            raw_side = str(leg.get("side", "BUY")).upper()
            side_code = 1 if raw_side in ("1", "BUY") else -1
            raw_type = str(leg.get("type", "LIMIT")).upper()
            type_code = 1 if raw_type in ("1", "LIMIT") else 2
            raw_px = float(leg.get("limitPrice", leg.get("limit_price", 0.0)) or 0.0)
            leg_sym = _to_fyers_symbol(leg["symbol"])
            limit_px = (
                round_price_to_tick(raw_px, symbol=leg_sym) if type_code == 1 and raw_px else 0.0
            )
            payload_legs[f"leg{idx}"] = {
                "symbol": leg_sym,
                "qty": int(leg["qty"]),
                "side": side_code,
                "type": type_code,
                "limitPrice": limit_px,
            }
        payload = enforce_offline_order_false(
            {
                "productType": eff_product,
                "offlineOrder": False,
                "orderType": eff_order_type,
                "validity": "IOC",
                "legs": payload_legs,
            }
        )
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(
            category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.EXIT
        ):
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers rate gate denied permit for multi-leg order",
            )
        data = fyers.place_multileg_order(payload)
        return OrderResponse(
            order_id=str(data.get("id", "")),
            status="SUBMITTED" if data.get("s") == "ok" else "REJECTED",
            message=data.get("message", "Multi-leg order placed"),
            raw=data if isinstance(data, dict) else None,
        )

    def exit_positions(self, position_id: Optional[str] = None) -> bool:
        """1-click square off specific position or panic square off all positions."""
        fyers = self._get_order_fyers()
        try:
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not _fyers_rate_limiter.acquire(
                category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.EXIT
            ):
                return False
            data = fyers.exit_positions(id=position_id) if position_id else fyers.exit_positions()
            return data.get("s") == "ok"
        except Exception:
            return False

    def exit_all_positions(self, segment: Optional[str] = None) -> dict[str, Any]:
        """1-Click Emergency Square-Off across all open positions or by segment."""
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(
            category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.EXIT
        ):
            return {
                "s": "error",
                "message": "Fyers rate gate denied permit for exit_all_positions.",
            }
        fyers = self._get_order_fyers()
        payload = {"segment": segment} if segment else {"exit_all": 1}
        return _tr._record_sdk_outcome(fyers.exit_positions(payload), plane=CircuitPlane.EXECUTION)

    def attach_position_legs(
        self,
        position_id: str,
        take_profit: Optional[float] = None,
        stop_loss: Optional[float] = None,
        leg_type: int = 1,
        qty: Optional[int] = None,
    ) -> dict[str, Any]:
        """Attach or update server-managed TP/SL legs on an existing open position."""
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        payload: dict[str, Any] = {
            "positionId": str(position_id),
            "legType": int(leg_type),
        }
        if take_profit is not None:
            payload["takeProfit"] = float(take_profit)
        if stop_loss is not None:
            payload["stopLoss"] = float(stop_loss)
        if qty is not None:
            payload["qty"] = int(qty)

        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _tr._record_sdk_outcome(
                fyers.attach_position_legs(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def convert_position(
        self,
        symbol: str,
        position_side: int,
        convert_qty: int,
        convert_from: str,
        convert_to: str,
    ) -> dict[str, Any]:
        """Converts positions between product types (PUT /positions)."""
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        fyers_sym = _to_fyers_symbol(symbol)
        payload = {
            "symbol": fyers_sym,
            "positionSide": int(position_side),
            "convertQty": int(convert_qty),
            "convertFrom": str(convert_from).upper(),
            "convertTo": str(convert_to).upper(),
        }
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _tr._record_sdk_outcome(
                fyers.convert_position(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def get_orders(self) -> list[Order]:
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        if not self.is_authenticated():
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            _tr._log_rate_gate_denied("orderbook query", default_level=logging.WARNING)
            return []
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.orderbook()
        if _tr._is_fyers_auth_error(data):
            logger.warning(
                f"[FyersAPI] Orderbook auth rejection ({data.get('message')}). Retrying after auto-reauth..."
            )
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                _fyers_rate_limiter = _tr._facade_rate_limiter()
                if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
                    data = fyers.orderbook()

        if not isinstance(data, dict) or data.get("s") != "ok":
            err_msg = data.get("message", "") if isinstance(data, dict) else str(data)
            _tr._record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            return []

        _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)
        return [self._map_order_row(item) for item in data.get("orderBook", [])]

    def get_order_status(self, order_id: str) -> Optional[Order]:
        """Fetch live canonical status for a single Fyers order ID (unblocks limit-chase polling)."""
        target = str(order_id or "").strip()
        if not target or _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return None
        if not self.is_authenticated():
            return None
        fyers = self._get_fyers()
        if not fyers:
            return None
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return None
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.orderbook({"id": target})
        if _tr._is_fyers_auth_error(data) and self._handle_auth_failure(failed_ts=req_token_ts):
            fyers = self._get_fyers()
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
                data = fyers.orderbook({"id": target})
        if not isinstance(data, dict) or data.get("s") != "ok":
            err_msg = data.get("message", "") if isinstance(data, dict) else str(data)
            _tr._record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            return None
        _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)
        for item in data.get("orderBook", []) or []:
            if str(item.get("id", "")).strip() == target:
                ord_obj = self._map_order_row(item)
                raw_code = item.get("status")
                if isinstance(raw_code, int) and raw_code in _FYERS_STATUS_LABELS:
                    ord_obj.status = _FYERS_STATUS_LABELS[raw_code]
                else:
                    s_upper = str(raw_code or "").upper()
                    if s_upper in ("1", "CANCELLED", "CANCELED"):
                        ord_obj.status = "CANCELLED"
                    elif s_upper in ("2", "TRADED", "FILLED", "COMPLETE"):
                        ord_obj.status = "COMPLETE"
                    elif s_upper in ("5", "REJECTED"):
                        ord_obj.status = "REJECTED"
                    elif s_upper in ("4", "6", "TRANSIT", "PENDING", "OPEN"):
                        ord_obj.status = "OPEN"
                return ord_obj
        return None

    def cancel_order(self, order_id: str) -> bool:
        fyers = self._get_order_fyers()
        try:
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not _fyers_rate_limiter.acquire(
                category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.CANCEL
            ):
                _tr._log_rate_gate_denied(
                    f"cancel_order({order_id})", default_level=logging.WARNING
                )
                return False
            data = _tr._record_sdk_outcome(
                fyers.cancel_order({"id": order_id}), plane=CircuitPlane.EXECUTION
            )
            ok = isinstance(data, dict) and data.get("s") == "ok"
            if ok:
                self.invalidate_portfolio_caches()
            return ok
        except Exception:
            return False

    def modify_order(
        self,
        order_id: str,
        price: Optional[float] = None,
        qty: Optional[int] = None,
        trigger_price: Optional[float] = None,
        order_type: Optional[str] = None,
    ) -> OrderResponse:
        """Modify an active pending order on Fyers."""
        fyers = self._get_order_fyers()
        payload: dict[str, Any] = {"id": str(order_id)}
        if price is not None:
            payload["limitPrice"] = round_price_to_tick(float(price))
        if trigger_price is not None:
            payload["stopPrice"] = round_price_to_tick(float(trigger_price))
        if qty is not None:
            payload["qty"] = int(qty)
        if order_type is not None:
            payload["type"] = self._to_fyers_order_type(order_type)
        try:
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not _fyers_rate_limiter.acquire(
                category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.MODIFY
            ):
                return OrderResponse(
                    order_id=str(order_id),
                    status="REJECTED",
                    message="Fyers rate gate denied permit for modify_order",
                )
            data = _tr._record_sdk_outcome(
                fyers.modify_order(payload), plane=CircuitPlane.EXECUTION
            )
            ok = isinstance(data, dict) and data.get("s") == "ok"
            if ok:
                self.invalidate_portfolio_caches()
            return OrderResponse(
                order_id=str(data.get("id", order_id) if isinstance(data, dict) else order_id),
                status="OPEN" if ok else "REJECTED",
                message=data.get("message", "Order modified")
                if isinstance(data, dict)
                else str(data),
            )
        except Exception as e:
            return OrderResponse(order_id=str(order_id), status="REJECTED", message=str(e))

    def get_order_history(
        self,
        symbol: str = "",
        from_date: str = "",
        to_date: str = "",
        page_no: int = 1,
        page_size: int = 100,
        segment_type: int = 0,
        exchange_type: int = 0,
        status: int = 0,
    ) -> dict[str, Any]:
        """Retrieve paginated historical order audit records from Fyers server."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "orderhistory"):
            return {"s": "error", "message": "Fyers orderhistory SDK method unavailable"}
        payload: dict[str, Any] = {
            "page_no": int(page_no),
            "page_size": int(page_size),
            "segment_type": str(segment_type),
            "exchange_type": str(exchange_type),
            "status": str(status),
        }
        if symbol:
            payload["symbol"] = _to_fyers_symbol(symbol)
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            res = _tr._record_sdk_outcome(fyers.orderhistory(payload), plane=CircuitPlane.EXECUTION)
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid orderhistory response"}
            )
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def get_historical_trade_history(
        self,
        symbol: str = "",
        from_date: str = "",
        to_date: str = "",
        page_no: int = 1,
        page_size: int = 100,
        segment_type: int = 0,
        exchange_type: int = 0,
    ) -> dict[str, Any]:
        """Retrieve paginated multi-day trade execution audit records from Fyers server."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "tradehistory"):
            return {"s": "error", "message": "Fyers tradehistory SDK method unavailable"}
        payload: dict[str, Any] = {
            "page_no": int(page_no),
            "page_size": int(page_size),
            "segment_type": str(segment_type),
            "exchange_type": str(exchange_type),
        }
        if symbol:
            payload["symbol"] = _to_fyers_symbol(symbol)
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            res = _tr._record_sdk_outcome(fyers.tradehistory(payload), plane=CircuitPlane.EXECUTION)
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid tradehistory response"}
            )
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def get_trade_history(self) -> list[dict]:
        """Retrieve execution trade history for institutional audit."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            _tr._log_rate_gate_denied("tradebook", default_level=logging.WARNING)
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        try:
            data = _tr._record_sdk_outcome(fyers.tradebook(), plane=CircuitPlane.EXECUTION)
            return data.get("tradeBook", []) if isinstance(data, dict) else []
        except Exception:
            return []
