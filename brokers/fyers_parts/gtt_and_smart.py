"""Fyers server-side GTT/OCO orders and Smart Orderbook/Trigger methods mixin."""

from __future__ import annotations

from datetime import datetime
import logging
import time
from typing import Any, Optional

from brokers.fyers_parts import transport as _tr
from brokers.fyers_parts.symbols import round_price_to_tick, to_fyers_symbol as _to_fyers_symbol
from market.fyers_circuit_breaker import CircuitPlane
from market.fyers_rate_gate import FyersCallCategory

logger = logging.getLogger("brokers.fyers")


class FyersGttAndSmartMixin:
    """Server-side GTT/OCO and Fyers Smart Orders mixin."""

    def create_smart_order_limit(
        self,
        symbol: str,
        qty: int,
        side: int,
        limit_price: float,
        product: str = "INTRADAY",
        end_time: Optional[int] = None,
        order_type: int = 1,
        on_exp: int = 1,
        stop_price: float = 0.0,
        hpr: float = 0.0,
        lpr: float = 0.0,
        mpp: int = 0,
    ) -> dict[str, Any]:
        """Place a timed Smart Limit Order managed on Fyers servers."""
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        fyers_sym = _to_fyers_symbol(symbol)
        if not end_time:
            from config.constants import IST
            from market.rule_schedule import intraday_squareoff_cutoff

            now = datetime.now(IST)
            sq_t = intraday_squareoff_cutoff(
                now.date(), is_derivative=fyers_sym.startswith(("NFO:", "BFO:"))
            )
            close_time = now.replace(hour=sq_t.hour, minute=sq_t.minute, second=0, microsecond=0)
            end_time = int(close_time.timestamp())
        payload = {
            "symbol": fyers_sym,
            "qty": int(qty),
            "side": int(side),
            "productType": str(product).upper(),
            "limitPrice": round_price_to_tick(float(limit_price), symbol=fyers_sym),
            "endTime": int(end_time),
            "orderType": int(order_type),
            "onExp": int(on_exp),
        }
        if stop_price > 0:
            payload["stopPrice"] = float(stop_price)
        if hpr > 0:
            payload["hpr"] = float(hpr)
        if lpr > 0:
            payload["lpr"] = float(lpr)
        if mpp != 0:
            payload["mpp"] = int(mpp)
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _tr._record_sdk_outcome(
                fyers.create_smart_order_limit(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def create_smart_order_step(
        self,
        symbol: str,
        qty: int,
        side: int,
        avg_qty: int,
        avg_diff: float,
        direction: int = 1,
        order_type: int = 1,
        product: str = "INTRADAY",
        limit_price: Optional[float] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
    ) -> dict[str, Any]:
        """Place a Step Smart Order (iceberg/TWAP style ladder accumulation) on Fyers infrastructure."""
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        fyers_sym = _to_fyers_symbol(symbol)
        now_ts = int(time.time())
        if not start_time:
            start_time = now_ts
        if not end_time:
            from config.constants import IST
            from market.rule_schedule import intraday_squareoff_cutoff

            now = datetime.now(IST)
            sq_t = intraday_squareoff_cutoff(
                now.date(), is_derivative=fyers_sym.startswith(("NFO:", "BFO:"))
            )
            close_time = now.replace(hour=sq_t.hour, minute=sq_t.minute, second=0, microsecond=0)
            end_time = int(close_time.timestamp())
        payload = {
            "symbol": fyers_sym,
            "qty": int(qty),
            "side": int(side),
            "productType": str(product).upper(),
            "avgqty": int(avg_qty),
            "avgdiff": int(avg_diff) if float(avg_diff).is_integer() else float(avg_diff),
            "direction": int(direction),
            "orderType": int(order_type),
            "startTime": int(start_time),
            "endTime": int(end_time),
        }
        if limit_price is not None and limit_price > 0:
            payload["limitPrice"] = round_price_to_tick(float(limit_price), symbol=fyers_sym)
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _tr._record_sdk_outcome(
                fyers.create_smart_order_step(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def create_smartexit_trigger(
        self,
        name: str,
        strategy_type: int = 2,
        profit_rate: Optional[float] = None,
        loss_rate: Optional[float] = None,
        wait_time: int = 0,
    ) -> dict[str, Any]:
        """Create a server-side Smart Exit Trigger managed on Fyers servers."""
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        payload: dict[str, Any] = {
            "name": str(name),
            "type": int(strategy_type),
        }
        if profit_rate is not None:
            payload["profitRate"] = float(profit_rate)
        if loss_rate is not None:
            payload["lossRate"] = float(loss_rate)
        if wait_time > 0 or strategy_type == 3:
            payload["waitTime"] = int(wait_time)
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _tr._record_sdk_outcome(
                fyers.create_smartexit_trigger(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def get_smartexit_triggers(self, filters: Optional[dict] = None) -> list[dict]:
        """Fetch active server-side Smart Exit Triggers."""
        fyers = self._get_fyers()
        if not fyers:
            return []
        try:
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
                return []
            res = _tr._record_sdk_outcome(
                (
                    fyers.get_smartexit_triggers(filters or {})
                    if filters
                    else fyers.get_smartexit_triggers()
                ),
                plane=CircuitPlane.EXECUTION,
            )
            if isinstance(res, dict):
                return res.get("data", res.get("triggers", []))
            elif isinstance(res, list):
                return res
            return []
        except Exception:
            return []

    def get_smart_orders(self, filters: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Read-only fetch of Fyers Smart Orderbook via smart_orderbook_with_filter."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers execution circuit breaker OPEN",
                "orders": [],
            }
        if not self.is_authenticated():
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers session not authenticated",
                "orders": [],
            }
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "smart_orderbook_with_filter"):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers SDK smart_orderbook_with_filter unavailable",
                "orders": [],
            }
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            _tr._log_rate_gate_denied("smart orderbook query", default_level=logging.WARNING)
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers rate gate denied permit",
                "orders": [],
            }
        try:
            payload = dict(filters) if isinstance(filters, dict) and filters else None
            req_token_ts = getattr(self, "_token_ts", 0.0)
            res = (
                fyers.smart_orderbook_with_filter(payload)
                if payload is not None
                else fyers.smart_orderbook_with_filter()
            )
            if _tr._is_fyers_auth_error(res):
                if self._handle_auth_failure(failed_ts=req_token_ts):
                    fyers = self._get_fyers()
                    _fyers_rate_limiter = _tr._facade_rate_limiter()
                    if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
                        res = (
                            fyers.smart_orderbook_with_filter(payload)
                            if payload is not None
                            else fyers.smart_orderbook_with_filter()
                        )
            if not isinstance(res, dict) or res.get("s") not in ("ok", None):
                err_msg = (
                    res.get("message", "Smart orderbook query failed")
                    if isinstance(res, dict)
                    else str(res)
                )
                _tr._record_fyers_failure_if_applicable(
                    res, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
                )
                return {"status": "error", "message": err_msg, "orders": []}
            _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)
            orders = res.get("data") or res.get("orderBook") or res.get("smartOrderBook") or []
            if not isinstance(orders, list):
                orders = []
            return {
                "status": "ok",
                "count": len(orders),
                "orders": orders,
                "raw": res,
            }
        except Exception as exc:
            logger.debug("[FyersAPI] get_smart_orders failed: %s", exc)
            return {"status": "error", "message": str(exc), "orders": []}

    @staticmethod
    def _is_bfo_contract(raw_symbol: str, fyers_symbol: str, exchange: str = "") -> bool:
        """Return True if instrument belongs to BSE F&O (BFO) derivatives."""
        raw_upper = str(raw_symbol or "").strip().upper()
        fyers_upper = str(fyers_symbol or "").strip().upper()
        exch_upper = str(exchange or "").strip().upper()
        if exch_upper == "BFO" or raw_upper.startswith("BFO:") or fyers_upper.startswith("BFO:"):
            return True
        if fyers_upper.startswith("BSE:"):
            sym_part = fyers_upper.split(":", 1)[1]
            if any(sym_part.endswith(sfx) for sfx in ("CE", "PE", "FUT")) and any(
                ch.isdigit() for ch in sym_part
            ):
                return True
        try:
            from market.instruments import resolve_canonical_instrument

            inst = resolve_canonical_instrument(raw_upper, exchange=exch_upper or None)
            if inst is not None and str(getattr(inst, "segment", "")).upper() == "BFO":
                return True
        except Exception as exc:
            logger.debug(
                "[FyersAPI] Instrument lookup skipped in _is_bfo_contract for %s: %s",
                raw_upper,
                exc,
            )
        return False

    def place_gtt_order(
        self,
        symbol: str,
        qty: int,
        side: int,
        trigger_price: float,
        limit_price: Optional[float] = None,
        product: str = "CNC",
        order_type: str = "LIMIT",
    ) -> dict[str, Any]:
        """Place a Good-Till-Triggered (GTT) order held server-side by Fyers for up to 1 year."""
        fyers_sym = _to_fyers_symbol(symbol)
        norm_type = str(order_type or "LIMIT").strip().upper()
        if norm_type in ("MARKET", "MKT", "2") and self._is_bfo_contract(symbol, fyers_sym):
            return {
                "s": "error",
                "message": "Fyers GTT Market orders are restricted on BFO contracts",
            }
        fyers = self._get_order_fyers()
        leg1_payload: dict[str, Any] = {
            "price": float(limit_price or trigger_price),
            "triggerPrice": float(trigger_price),
            "qty": int(qty),
            "type": 2 if norm_type in ("MARKET", "MKT", "2") else 1,
        }
        payload = {
            "side": side,
            "symbol": fyers_sym,
            "productType": product,
            "orderInfo": {"leg1": leg1_payload},
        }
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit for create_gtt_order."}
        return _tr._record_sdk_outcome(fyers.place_gtt_order(payload), plane=CircuitPlane.EXECUTION)

    def get_gtt_orders(self) -> list[dict]:
        """Fetch active server-side GTT orders."""
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            _tr._log_rate_gate_denied("gtt_orderbook", default_level=logging.WARNING)
            return []
        fyers = self._get_fyers()
        try:
            data = _tr._record_sdk_outcome(fyers.gtt_orderbook(), plane=CircuitPlane.EXECUTION)
            rows = data.get("orderBook", []) if isinstance(data, dict) else []
            type_labels = {1: "LIMIT", 2: "MARKET"}
            enriched: list[dict] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                item = dict(row)
                if "ord_type" in item and "leg1_order_type" not in item:
                    item["leg1_order_type"] = type_labels.get(
                        item.get("ord_type"), str(item.get("ord_type"))
                    )
                if "ord_type2" in item and "leg2_order_type" not in item:
                    item["leg2_order_type"] = type_labels.get(
                        item.get("ord_type2"), str(item.get("ord_type2"))
                    )
                enriched.append(item)
            return enriched
        except Exception:
            return []

    def cancel_gtt_order(self, order_id: str) -> bool:
        """Cancel an active GTT order."""
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            _tr._log_rate_gate_denied(
                f"cancel_gtt_order({order_id})", default_level=logging.WARNING
            )
            return False
        fyers = self._get_order_fyers()
        try:
            data = _tr._record_sdk_outcome(
                fyers.cancel_gtt_order({"id": str(order_id)}), plane=CircuitPlane.EXECUTION
            )
            return isinstance(data, dict) and data.get("s") == "ok"
        except Exception:
            return False

    def place_gtt(self, req: Any) -> Any:
        """Standardized BrokerAPI implementation for Fyers server-side GTT/OCO."""
        from brokers.base import GTTResponse

        fyers_sym = _to_fyers_symbol(req.symbol)
        side = 1 if str(req.transaction_type).upper() == "BUY" else -1

        def _build_leg(leg: Any) -> tuple[Optional[dict[str, Any]], Optional[str]]:
            leg_dict: dict[str, Any] = {
                "price": float(leg.price),
                "triggerPrice": float(leg.trigger_price),
                "qty": int(leg.quantity),
            }
            raw_leg_type = getattr(leg, "order_type", None)
            if raw_leg_type is not None:
                norm_t = str(raw_leg_type).strip().upper()
                if norm_t in ("MARKET", "MKT", "2"):
                    if self._is_bfo_contract(
                        str(getattr(req, "symbol", "")),
                        fyers_sym,
                        str(getattr(req, "exchange", "")),
                    ):
                        return None, "Fyers GTT Market orders are restricted on BFO contracts"
                    leg_dict["type"] = 2
                elif norm_t in ("LIMIT", "LMT", "1"):
                    leg_dict["type"] = 1
                else:
                    return None, f"Unsupported GTT leg order_type: {raw_leg_type}"
            return leg_dict, None

        leg1_dict, leg1_err = _build_leg(req.leg1)
        if leg1_err or leg1_dict is None:
            return GTTResponse(gtt_id="", status="REJECTED", message=leg1_err or "Invalid leg1")
        order_info: dict[str, Any] = {"leg1": leg1_dict}
        if str(req.trigger_type).upper() == "OCO" and req.leg2:
            leg2_dict, leg2_err = _build_leg(req.leg2)
            if leg2_err or leg2_dict is None:
                return GTTResponse(gtt_id="", status="REJECTED", message=leg2_err or "Invalid leg2")
            order_info["leg2"] = leg2_dict

        product = (
            "CNC"
            if str(req.product).upper() == "CNC"
            else ("INTRADAY" if str(req.product).upper() == "MIS" else "MARGIN")
        )
        payload = {
            "side": side,
            "symbol": fyers_sym,
            "productType": product,
            "orderInfo": order_info,
        }
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return GTTResponse(
                gtt_id="",
                status="REJECTED",
                message="Fyers rate gate denied permit for GTT placement",
            )
        fyers = self._get_order_fyers()
        try:
            res = _tr._record_sdk_outcome(
                fyers.place_gtt_order(payload), plane=CircuitPlane.EXECUTION
            )
            if isinstance(res, dict) and res.get("s") == "ok":
                raw_id = str(res.get("id") or res.get("order_id") or "").strip()
                if raw_id:
                    return GTTResponse(gtt_id=raw_id, status="ACTIVE", raw=res)
                return GTTResponse(
                    gtt_id="",
                    status="UNKNOWN",
                    message="Broker returned s=ok without a GTT ID",
                    raw=res,
                )
            msg = res.get("message", "GTT placement failed") if isinstance(res, dict) else str(res)
            return GTTResponse(
                gtt_id="",
                status="REJECTED",
                message=msg,
                raw=res if isinstance(res, dict) else None,
            )
        except Exception as e:
            return GTTResponse(gtt_id="", status="REJECTED", message=str(e))

    def get_gtts(self) -> list[dict[str, Any]]:
        return self.get_gtt_orders()

    def cancel_gtt(self, gtt_id: str) -> bool:
        return self.cancel_gtt_order(gtt_id)

    def create_smart_trailing_order(
        self,
        symbol: str,
        qty: int,
        side: int,
        stop_price: float,
        trail_amount: float,
        limit_price: Optional[float] = None,
        product: str = "INTRADAY",
    ) -> dict[str, Any]:
        """Place an exchange-managed Smart Trailing Stop Loss order."""
        fyers = self._get_order_fyers()
        fyers_sym = _to_fyers_symbol(symbol)
        payload = {
            "symbol": fyers_sym,
            "side": side,
            "qty": int(qty),
            "productType": product,
            "orderType": 1 if limit_price else 2,
            "stopPrice": float(stop_price),
            "jump_diff": float(trail_amount),
            "limitPrice": float(limit_price) if limit_price else 0,
        }
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {
                "s": "error",
                "message": "Fyers rate gate denied permit for create_smart_trailing_order.",
            }
        return _tr._record_sdk_outcome(
            fyers.create_smart_order_trail(payload), plane=CircuitPlane.EXECUTION
        )
