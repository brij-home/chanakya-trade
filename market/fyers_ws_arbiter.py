"""
market/fyers_ws_arbiter.py
===========================

Global Fyers Prime 5-WebSocket connection slot arbiter and OrderSocket policy gate.

Fyers API v3 enforces a hard limit of 5 concurrent WebSocket connections per client ID
across all socket classes (`FyersDataSocket`, `FyersOrderSocket`, `FyersTbtSocket`).

Under the Data & Decision-Making policy (or PAPER / SIMULATE / OBSERVE / unqualified
live modes), `FyersOrderStreamManager` (`OrderSocket`) carries zero market/signal data
and is paused so Fyers WS connections stay at <= 4/5 (`L1_DATA` + up to 3 `TBT` workers),
reserving full 5/5 headroom if a dedicated `L2_DEPTH` socket fallback is ever needed.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger("market.fyers_ws_arbiter")

MAX_FYERS_WS_CONNECTIONS: int = 5
VALID_SLOTS: frozenset[str] = frozenset({"L1_DATA", "L2_DEPTH", "ORDER", "TBT_0", "TBT_1", "TBT_2"})


def _env_truthy(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip() in ("1", "true", "TRUE", "yes", "YES")


def should_run_fyers_order_socket() -> bool:
    """Return True only when Fyers live order execution is active/explicitly enabled.

    When using Fyers strictly for market data and trading signals (OBSERVE, SIMULATE,
    or live mode without `LIVE_EXECUTION_QUALIFIED=1`), `OrderSocket` emits zero market
    ticks and consumes 1/5 WebSocket connections, so it remains paused by policy.
    """
    if _env_truthy("DISABLE_ORDER_SOCKET", "0"):
        return False
    if _env_truthy("FYERS_ORDER_SOCKET_ENABLED", "0"):
        return True
    try:
        from engine.modes import is_execute_mode

        if not is_execute_mode():
            return False
    except Exception:
        return False
    return _env_truthy("ALLOW_LIVE_TRADING", "0") and (
        os.environ.get("LIVE_EXECUTION_QUALIFIED", "0").strip() == "1"
    )


class FyersWebSocketArbiter:
    """Thread-safe coordinator bounding concurrent Fyers WebSocket connections to 5."""

    def __init__(self, max_connections: int = MAX_FYERS_WS_CONNECTIONS) -> None:
        self._max_connections = max(1, int(max_connections))
        self._lock = threading.RLock()
        self._active_slots: dict[str, dict[str, Any]] = {}
        self._multiplex_depth_rejected: bool = False
        self._multiplex_reject_reason: str = ""

    def acquire_slot(
        self,
        slot_name: str,
        *,
        close_prev_fn: Optional[Callable[[], Any]] = None,
        close_timeout: float = 2.0,
        meta: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Reserve a named Fyers WebSocket slot after ensuring any previous handle closes."""
        slot = str(slot_name or "").strip().upper()
        if not slot:
            return False

        # Guarantee old socket teardown finishes before opening replacement handshake
        # so reconnects and 06:30 IST rollovers never transiently hit 6/5 connections.
        if callable(close_prev_fn):
            done = threading.Event()
            err_holder: list[Exception] = []

            def _run_close() -> None:
                try:
                    close_prev_fn()
                except Exception as exc:
                    err_holder.append(exc)
                finally:
                    done.set()

            t = threading.Thread(
                target=_run_close, daemon=True, name=f"fyers-ws-close-{slot.lower()}"
            )
            t.start()
            if not done.wait(timeout=max(0.1, float(close_timeout))):
                logger.warning(
                    "[FyersWsArbiter] Previous %s teardown timed out after %.1fs",
                    slot,
                    close_timeout,
                )
            elif err_holder:
                logger.debug(
                    "[FyersWsArbiter] Suppressed close error for %s: %s",
                    slot,
                    err_holder[0],
                )

        with self._lock:
            if slot in self._active_slots:
                self._active_slots[slot]["acquired_at"] = time.time()
                if meta:
                    self._active_slots[slot]["meta"] = dict(meta)
                return True

            if len(self._active_slots) >= self._max_connections:
                # Never sacrifice L1_DATA for lower-priority TBT workers
                if slot == "L1_DATA":
                    for candidate in ("TBT_2", "TBT_1", "L2_DEPTH"):
                        if candidate in self._active_slots:
                            self._active_slots.pop(candidate, None)
                            logger.warning(
                                "[FyersWsArbiter] Reclaimed %s slot to preserve primary L1_DATA",
                                candidate,
                            )
                            break
                if len(self._active_slots) >= self._max_connections:
                    logger.warning(
                        "[FyersWsArbiter] Refusing slot %s: %d/%d Fyers WS connections active (%s)",
                        slot,
                        len(self._active_slots),
                        self._max_connections,
                        sorted(self._active_slots.keys()),
                    )
                    return False

            self._active_slots[slot] = {
                "slot": slot,
                "acquired_at": time.time(),
                "meta": dict(meta or {}),
            }
            return True

    def release_slot(self, slot_name: str) -> None:
        slot = str(slot_name or "").strip().upper()
        with self._lock:
            self._active_slots.pop(slot, None)

    def has_slot(self, slot_name: str) -> bool:
        slot = str(slot_name or "").strip().upper()
        with self._lock:
            return slot in self._active_slots

    def mark_multiplex_depth_rejected(self, reason: str = "") -> None:
        with self._lock:
            self._multiplex_depth_rejected = True
            self._multiplex_reject_reason = str(reason or "server rejected Ch11+Ch12 mux")
        logger.warning(
            "[FyersWsArbiter] Channel 11+12 multiplexing disabled on L1_DATA (%s); dedicated L2_DEPTH fallback enabled",
            self._multiplex_reject_reason,
        )

    def reset_multiplex_depth_support(self) -> None:
        with self._lock:
            self._multiplex_depth_rejected = False
            self._multiplex_reject_reason = ""

    def is_multiplex_depth_supported(self) -> bool:
        with self._lock:
            return not self._multiplex_depth_rejected

    def allowed_tbt_workers(self) -> int:
        """Compute maximum concurrent TBT workers within the 5-WS ceiling."""
        with self._lock:
            reserved_non_tbt = sum(1 for k in self._active_slots if not k.startswith("TBT_"))
            if "L1_DATA" not in self._active_slots:
                reserved_non_tbt += 1
            if "ORDER" not in self._active_slots and should_run_fyers_order_socket():
                reserved_non_tbt += 1
            if self._multiplex_depth_rejected and "L2_DEPTH" not in self._active_slots:
                reserved_non_tbt += 1
            return max(0, min(3, self._max_connections - reserved_non_tbt))

    def get_status(self) -> dict[str, Any]:
        order_allowed = should_run_fyers_order_socket()
        with self._lock:
            slots = sorted(self._active_slots.keys())
            return {
                "max_connections": self._max_connections,
                "active_count": len(slots),
                "available_slots": max(0, self._max_connections - len(slots)),
                "active_slots": slots,
                "allowed_tbt_workers": self.allowed_tbt_workers(),
                "order_socket_allowed": order_allowed,
                "order_socket_paused": not order_allowed,
                "order_socket_policy": (
                    "ACTIVE_LIVE_EXECUTION" if order_allowed else "PAUSED_DATA_ONLY_MODE"
                ),
                "multiplex_depth_supported": not self._multiplex_depth_rejected,
                "multiplex_reject_reason": self._multiplex_reject_reason,
            }


_ws_arbiter = FyersWebSocketArbiter()


def get_fyers_ws_arbiter() -> FyersWebSocketArbiter:
    """Return global Fyers 5-WebSocket connection slot arbiter."""
    return _ws_arbiter
