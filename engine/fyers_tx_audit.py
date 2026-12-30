"""Read-only Fyers Prime TX_AUX historical order & trade audit helper.

Reuses `FyersAPI.get_order_history()` and `FyersAPI.get_historical_trade_history()`
(both TX_AUX rate-gated) for post-mortem/reconciliation audit parity without any
order mutation or live-execution side effects.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("engine.fyers_tx_audit")


def fetch_fyers_tx_audit_snapshot(
    *,
    from_date: str = "",
    to_date: str = "",
    symbol: str = "",
    page_no: int = 1,
    page_size: int = 100,
    broker: Any = None,
) -> dict[str, Any]:
    """Return read-only Fyers historical order & trade audit records (fail-closed UNAVAILABLE)."""
    try:
        if broker is None:
            from brokers.fyers import FyersAPI

            broker = FyersAPI()
        if broker is None or (
            not getattr(broker, "_is_mock", False) and not broker.is_authenticated()
        ):
            return {
                "status": "UNAVAILABLE",
                "reason": "Fyers broker unauthenticated or unavailable",
                "orders": [],
                "trades": [],
                "order_count": 0,
                "trade_count": 0,
            }
    except Exception as exc:
        logger.debug("[FyersTxAudit] Broker init failed: %s", exc)
        return {
            "status": "UNAVAILABLE",
            "reason": str(exc)[:180],
            "orders": [],
            "trades": [],
            "order_count": 0,
            "trade_count": 0,
        }

    orders_res: dict[str, Any] = {}
    trades_res: dict[str, Any] = {}
    errors: dict[str, str] = {}

    if callable(getattr(broker, "get_order_history", None)):
        try:
            raw_o = broker.get_order_history(
                symbol=symbol,
                from_date=from_date,
                to_date=to_date,
                page_no=page_no,
                page_size=page_size,
            )
            if isinstance(raw_o, dict) and raw_o.get("s") == "ok":
                orders_res = raw_o
            else:
                errors["orders"] = str(
                    (raw_o or {}).get("message", "orderhistory unavailable")
                    if isinstance(raw_o, dict)
                    else raw_o
                )[:180]
        except Exception as exc:
            errors["orders"] = str(exc)[:180]
    else:
        errors["orders"] = "get_order_history unavailable"

    if callable(getattr(broker, "get_historical_trade_history", None)):
        try:
            raw_t = broker.get_historical_trade_history(
                symbol=symbol,
                from_date=from_date,
                to_date=to_date,
                page_no=page_no,
                page_size=page_size,
            )
            if isinstance(raw_t, dict) and raw_t.get("s") == "ok":
                trades_res = raw_t
            else:
                errors["trades"] = str(
                    (raw_t or {}).get("message", "tradehistory unavailable")
                    if isinstance(raw_t, dict)
                    else raw_t
                )[:180]
        except Exception as exc:
            errors["trades"] = str(exc)[:180]
    else:
        errors["trades"] = "get_historical_trade_history unavailable"

    orders_list = _extract_records(orders_res, ("orderBook", "orders", "data"))
    trades_list = _extract_records(trades_res, ("tradeBook", "trades", "data"))

    status = "OK" if not errors else ("PARTIAL" if (orders_res or trades_res) else "UNAVAILABLE")
    return {
        "status": status,
        "provider": "fyers_tx_aux",
        "from_date": from_date or None,
        "to_date": to_date or None,
        "symbol": symbol or None,
        "order_count": len(orders_list),
        "trade_count": len(trades_list),
        "orders": orders_list,
        "trades": trades_list,
        "errors": errors,
    }


def _extract_records(payload: dict[str, Any], keys: tuple[str, ...]) -> list[dict[str, Any]]:
    for k in keys:
        val = payload.get(k)
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            for inner_k in ("items", "records", "list", *keys):
                inner_v = val.get(inner_k)
                if isinstance(inner_v, list):
                    return inner_v
    return []
