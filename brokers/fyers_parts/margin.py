"""Fyers pre-flight multiorder margin, SPAN/exposure margin, and SEBI statutory charge calculations."""

from __future__ import annotations

from decimal import Decimal
import logging
import os
from typing import Any

from brokers.fyers_parts import transport as _tr
from brokers.fyers_parts.symbols import to_fyers_symbol as _to_fyers_symbol
from market.fyers_circuit_breaker import CircuitPlane
from market.fyers_rate_gate import FyersCallCategory

logger = logging.getLogger("brokers.fyers")


class FyersMarginMixin:
    """Multi-order and SPAN margin preflight helpers for FyersAPI."""

    def check_order_margin(
        self,
        orders: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Pre-flight margin calculation using Fyers Multi-Order Margin API + SEBI statutory charges."""
        from engine.charges import calculate_transaction_charges
        from market.http_pool import get_shared_client

        if not self._access_token:
            return {"status": "UNAVAILABLE", "message": "Fyers broker session not authenticated"}

        fyers_orders = []
        parsed_orders = []

        for o in orders:
            raw_sym = str(o.get("symbol", "")).strip()
            fyers_sym = _to_fyers_symbol(raw_sym)
            qty = int(o.get("qty", o.get("quantity", 1)))
            raw_side = str(o.get("side", "BUY")).upper()
            side_code = 1 if raw_side in ("BUY", "1") else -1
            pt = str(o.get("product_type", o.get("productType", "INTRADAY"))).upper()
            if pt in ("MIS", "DAY", "INTRA"):
                pt = "INTRADAY"
            elif pt in ("NRML", "NORMAL", "CARRY"):
                pt = "MARGIN"
            elif pt in ("DELIVERY", "CASH"):
                pt = "CNC"

            limit_p = float(o.get("limit_price", o.get("price", 0.0)) or 0.0)
            stop_p = float(o.get("stop_price", 0.0) or 0.0)
            order_type = 1 if limit_p > 0 else 2

            fyers_payload: dict[str, Any] = {
                "symbol": fyers_sym,
                "qty": qty,
                "side": side_code,
                "type": order_type,
                "productType": pt,
            }
            if limit_p > 0:
                fyers_payload["limitPrice"] = limit_p
            if stop_p > 0:
                fyers_payload["stopPrice"] = stop_p

            fyers_orders.append(fyers_payload)
            parsed_orders.append(
                {
                    "raw_symbol": raw_sym,
                    "fyers_symbol": fyers_sym,
                    "qty": qty,
                    "side": "BUY" if side_code == 1 else "SELL",
                    "product_type": pt,
                    "price": limit_p,
                }
            )

        margin_url = "https://api-t1.fyers.in/api/v3/multiorder/margin"
        headers = {
            "Authorization": f"{self._app_id}:{self._access_token}",
            "Content-Type": "application/json",
        }

        margin_total = 0.0
        margin_avail = 0.0
        fyers_err = None
        cb = _tr._facade_circuit_breaker()
        _fyers_rate_limiter = _tr._facade_rate_limiter()

        if cb.is_tripped(CircuitPlane.EXECUTION):
            _tr._warn_circuit_breaker_open("multiorder/margin")
            fyers_err = "Fyers circuit breaker is OPEN — margin API call skipped"
        elif not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            fyers_err = "Fyers rate gate denied permit for multiorder/margin"
        else:
            try:
                client = get_shared_client()
                resp = client.post(
                    margin_url, headers=headers, json={"data": fyers_orders}, timeout=5.0
                )
                if resp.status_code == 200:
                    res_data = resp.json()
                    if res_data.get("s") == "ok" and "data" in res_data:
                        d = res_data["data"]
                        margin_total = float(d.get("margin_total", 0.0) or 0.0)
                        margin_avail = float(d.get("margin_avail", 0.0) or 0.0)
                        cb.record_success(CircuitPlane.EXECUTION)
                    else:
                        fyers_err = res_data.get("message", "Fyers margin calculation failed")
                        _tr._record_fyers_failure_if_applicable(
                            res_data,
                            err_msg=str(fyers_err),
                            default_status_code=0,
                            plane=CircuitPlane.EXECUTION,
                        )
                else:
                    fyers_err = f"HTTP {resp.status_code}: {resp.text}"
                    if resp.status_code in (401, 403, 429):
                        retry_sec = _tr._extract_retry_after_seconds(resp.headers)
                        cb.record_failure(
                            status_code=resp.status_code,
                            error_message=str(fyers_err),
                            is_429=(resp.status_code == 429),
                            retry_after_sec=retry_sec,
                            plane=CircuitPlane.EXECUTION,
                        )
            except Exception as e:
                fyers_err = str(e)

        if margin_avail <= 0:
            try:
                funds = self.get_funds()
                margin_avail = float(
                    funds.available_margin or funds.equity_margin or funds.total_balance or 0.0
                )
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")

        total_brokerage = Decimal("0.00")
        total_stt = Decimal("0.00")
        total_exc = Decimal("0.00")
        total_gst = Decimal("0.00")
        total_stamp = Decimal("0.00")
        total_sebi = Decimal("0.00")
        total_charges = Decimal("0.00")

        order_details = []
        for p in parsed_orders:
            sym = p["raw_symbol"]
            sym_upper = sym.upper()
            import re as _re_seg

            is_opt = bool(_re_seg.search(r"\d(?:CE|PE)$", sym_upper))
            is_fut = sym_upper.endswith("FUT") and (
                sym_upper.startswith(("NFO:", "BFO:", "MCX:", "CDS:"))
                or bool(_re_seg.search(r"\d[A-Z]*FUT$", sym_upper))
            )
            is_delivery = p["product_type"] == "CNC"

            if is_opt:
                seg = "OPTIONS"
            elif is_fut:
                seg = "FUTURES"
            elif is_delivery:
                seg = "EQUITY_DELIVERY"
            else:
                seg = "EQUITY_INTRADAY"

            exec_price = p["price"]
            if exec_price <= 0:
                exec_price = float(self.get_ltp(sym) or 0.0)
            if exec_price <= 0:
                return {
                    "status": "error",
                    "message": f"Price unavailable for margin/charge preflight of {sym}",
                    "preflight_verdict": "UNAVAILABLE",
                    "is_sufficient": False,
                }

            _exch = "BSE" if sym_upper.startswith(("BSE:", "BFO:")) else "NSE"
            _fyers_plan = os.environ.get("FYERS_PLAN", "PRIME").strip().upper() or "PRIME"
            costs = calculate_transaction_charges(
                price=Decimal(str(round(exec_price, 2))),
                quantity=p["qty"],
                segment=seg,
                side=p["side"],
                exchange=_exch,
                broker="fyers",
                broker_plan=_fyers_plan,
            )
            total_brokerage += costs.brokerage
            total_stt += costs.stt
            total_exc += costs.exchange_charges
            total_gst += costs.gst
            total_stamp += costs.stamp_duty
            total_sebi += costs.sebi_charges
            total_charges += costs.total_charges

            order_details.append(
                {
                    "symbol": sym,
                    "fyers_symbol": p["fyers_symbol"],
                    "side": p["side"],
                    "qty": p["qty"],
                    "estimated_price": round(exec_price, 2),
                    "segment": seg,
                    "notional_turnover": float(costs.notional_turnover),
                    "charges": costs.to_dict(),
                }
            )

        net_charges_float = float(total_charges)
        total_cash_required = round(
            margin_total
            + (net_charges_float if any(p["side"] == "BUY" for p in parsed_orders) else 0.0),
            2,
        )
        if margin_avail <= 0 or fyers_err:
            is_sufficient = False
            shortfall = (
                round(total_cash_required, 2)
                if margin_avail <= 0
                else max(0.0, round(total_cash_required - margin_avail, 2))
            )
            preflight_verdict = "UNAVAILABLE" if margin_avail <= 0 else "DEGRADED"
        else:
            is_sufficient = margin_avail >= total_cash_required
            shortfall = (
                max(0.0, round(total_cash_required - margin_avail, 2)) if not is_sufficient else 0.0
            )
            preflight_verdict = "CLEARED" if is_sufficient else "INSUFFICIENT_MARGIN"

        return {
            "status": "ok" if not fyers_err else "DEGRADED",
            "fyers_error": fyers_err,
            "preflight_verdict": preflight_verdict,
            "required_margin": round(margin_total, 2),
            "available_margin": round(margin_avail, 2),
            "is_sufficient": is_sufficient,
            "shortfall": shortfall,
            "net_cash_required": total_cash_required,
            "total_transaction_charges": round(net_charges_float, 2),
            "charges_breakdown": {
                "brokerage": float(total_brokerage),
                "stt": float(total_stt),
                "exchange_charges": float(total_exc),
                "gst": float(total_gst),
                "stamp_duty": float(total_stamp),
                "sebi_charges": float(total_sebi),
                "total_charges": net_charges_float,
            },
            "orders": order_details,
        }

    def calculate_span_margin(self, orders: list[dict[str, Any]]) -> dict[str, Any]:
        """Calculate combined SPAN, exposure margin, and hedge benefit via POST /api/v2/span_margin (max 20 F&O legs)."""
        if not orders or not isinstance(orders, list):
            return {"status": "error", "message": "orders list is required (max 20 F&O legs)"}
        if len(orders) > 20:
            return {
                "status": "error",
                "message": "Fyers span_margin supports at most 20 F&O contracts per call",
            }

        fyers_legs: list[dict[str, Any]] = []
        for o in orders:
            raw_sym = str(o.get("symbol", "")).strip()
            if not raw_sym:
                continue
            fyers_sym = _to_fyers_symbol(raw_sym)
            if fyers_sym.upper().endswith("-EQ"):
                return {
                    "status": "error",
                    "message": f"Fyers span_margin supports F&O contracts only; unsupported cash equity {fyers_sym}",
                }
            raw_side = str(o.get("side", "BUY")).upper()
            side_code = 1 if raw_side in ("BUY", "1") else -1
            pt = str(o.get("product_type", o.get("productType", "INTRADAY"))).upper()
            if pt in ("MIS", "DAY", "INTRA"):
                pt = "INTRADAY"
            elif pt in ("NRML", "NORMAL", "CARRY"):
                pt = "MARGIN"
            limit_p = float(o.get("limit_price", o.get("limitPrice", o.get("price", 0.0))) or 0.0)
            stop_p = float(o.get("stop_price", o.get("stopLoss", 0.0)) or 0.0)
            ord_t = int(o.get("type", 1 if limit_p > 0 else 2))
            fyers_legs.append(
                {
                    "symbol": fyers_sym,
                    "qty": int(o.get("qty", o.get("quantity", 1))),
                    "side": side_code,
                    "type": ord_t,
                    "productType": pt,
                    "limitPrice": limit_p,
                    "stopLoss": stop_p,
                }
            )

        if not fyers_legs:
            return {"status": "error", "message": "No valid derivative legs supplied"}

        if not self.is_authenticated():
            return {"status": "UNAVAILABLE", "message": "Fyers session not authenticated"}

        cb = _tr._facade_circuit_breaker()
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if cb.is_tripped(CircuitPlane.EXECUTION):
            return {"status": "UNAVAILABLE", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers rate gate denied permit for span_margin",
            }

        url = "https://api.fyers.in/api/v2/span_margin"
        headers = {
            "Authorization": f"{self._app_id}:{self._access_token}",
            "Content-Type": "application/json",
        }
        try:
            from market.http_pool import get_shared_client

            client = get_shared_client()
            resp = client.post(url, headers=headers, json={"data": fyers_legs}, timeout=5.0)
            if resp.status_code != 200:
                err_msg = f"HTTP {resp.status_code}: {resp.text}"
                if resp.status_code in (401, 403, 429):
                    cb.record_failure(
                        status_code=resp.status_code,
                        error_message=err_msg,
                        is_429=(resp.status_code == 429),
                        retry_after_sec=_tr._extract_retry_after_seconds(resp.headers),
                        plane=CircuitPlane.EXECUTION,
                    )
                return {"status": "error", "message": err_msg}
            body = resp.json()
            if not isinstance(body, dict) or body.get("s") != "ok":
                err_msg = (
                    body.get("message", "SPAN margin error")
                    if isinstance(body, dict)
                    else "Invalid response"
                )
                _tr._record_fyers_failure_if_applicable(
                    body, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
                )
                return {"status": "error", "message": err_msg, "raw": body}
            cb.record_success(CircuitPlane.EXECUTION)
            d = body.get("data", {}) if isinstance(body.get("data"), dict) else {}
            return {
                "status": "ok",
                "span": float(d.get("span", 0.0) or 0.0),
                "exposure": float(d.get("expo", 0.0) or 0.0),
                "total": float(d.get("total", 0.0) or 0.0),
                "hedge_benefit": float(d.get("benefit", 0.0) or 0.0),
                "individual_info": body.get("individual_info", {}),
                "legs": fyers_legs,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}
