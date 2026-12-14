"""
market/event_bus.py
───────────────────
Phase 2 Unified Producer-Consumer Typed Market & Order Event Bus.

Enforces identical typed schemas between live Fyers WebSocket streams
(`market/websocket.py`, `market/fyers_order_stream.py`) and historical
replay (`engine/options_replay.py`), with strictly non-blocking bounded
queues (`publish_nowait` + drop-oldest overflow) so WebSocket ingestion
threads never stall on indicator calculation or persistence.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Union

logger = logging.getLogger("market.event_bus")


@dataclass(frozen=True, slots=True)
class TickEvent:
    symbol: str
    exchange: str
    ltp: float
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    close: float = 0.0
    volume: int = 0
    delta_volume: int = 0
    oi: int = 0
    bid: float = 0.0
    ask: float = 0.0
    bid_qty: int = 0
    ask_qty: int = 0
    atp: float = 0.0
    event_ts: float = 0.0
    ingest_ts: float = field(default_factory=time.time)
    provenance: str = "LIVE_WS"
    seq: int = 0


@dataclass(frozen=True, slots=True)
class DepthEvent:
    symbol: str
    exchange: str
    bids: tuple[dict[str, Any], ...] = ()
    asks: tuple[dict[str, Any], ...] = ()
    ltp: Optional[float] = None
    total_buy_qty: int = 0
    total_sell_qty: int = 0
    imbalance_ratio: float = 1.0
    event_ts: float = 0.0
    ingest_ts: float = field(default_factory=time.time)
    provenance: str = "LIVE_WS_DEPTH"
    seq: int = 0


@dataclass(frozen=True, slots=True)
class BarEvent:
    symbol: str
    exchange: str
    interval: str
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    oi: float = 0.0
    official_close: Optional[float] = None
    expiry_settlement_price: Optional[float] = None
    session_regime_tag: str = ""
    provenance: str = "LIVE_BAR"
    seq: int = 0


@dataclass(frozen=True, slots=True)
class OptionChainEvent:
    underlying: str
    expiry_date: str
    spot_price: float
    ts: datetime
    contracts: tuple[dict[str, Any], ...] = ()
    provenance: str = "LIVE_CHAIN"
    seq: int = 0


@dataclass(frozen=True, slots=True)
class OrderUpdateEvent:
    broker_order_id: str
    order_tag: str
    symbol: str
    status: str
    filled_quantity: int = 0
    remaining_quantity: int = 0
    average_price: float = 0.0
    account_id: Optional[str] = None
    event_ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    provenance: str = "FYERS_ORDER_SOCKET"
    seq: int = 0


MarketBusEvent = Union[TickEvent, DepthEvent, BarEvent, OptionChainEvent, OrderUpdateEvent]


class MarketEventBus:
    """
    Thread-safe, non-blocking bounded event bus decoupling producers from consumers.

    - Producers call `publish_nowait(event)` (O(1), drop-oldest on queue saturation).
    - Consumers subscribe via `subscribe(event_type_or_None, callback)` and are driven
      by a background worker thread or synchronous `drain_once()` in replay tests.
    """

    def __init__(self, maxsize: int = 16384) -> None:
        self._maxsize = max(64, int(maxsize))
        self._queue: queue.Queue[MarketBusEvent] = queue.Queue(maxsize=self._maxsize)
        self._lock = threading.Lock()
        self._seq = 0
        self._dropped_count = 0
        self._published_count = 0
        self._dispatched_count = 0
        self._subscribers: dict[Optional[type], list[Callable[[Any], None]]] = {}
        self._running = False
        self._worker: Optional[threading.Thread] = None
        self._head_enqueue_mono: Optional[float] = None
        self._last_telemetry_mono: float = 0.0

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def subscribe(
        self, event_type: Optional[type], callback: Callable[[Any], None]
    ) -> Callable[[], None]:
        """Register consumer callback for a specific Event class (or None for all)."""
        with self._lock:
            lst = self._subscribers.setdefault(event_type, [])
            if callback not in lst:
                lst.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                subs = self._subscribers.get(event_type, [])
                if callback in subs:
                    subs.remove(callback)

        return _unsubscribe

    def publish_nowait(self, event: MarketBusEvent) -> bool:
        """Non-blocking producer enqueue; drops oldest event when full rather than blocking WS."""
        now_m = time.monotonic()
        with self._lock:
            self._published_count += 1
            if self._head_enqueue_mono is None:
                self._head_enqueue_mono = now_m
        enqueued = False
        try:
            self._queue.put_nowait(event)
            enqueued = True
        except queue.Full:
            try:
                _ = self._queue.get_nowait()
                self._queue.put_nowait(event)
                with self._lock:
                    self._dropped_count += 1
                    self._head_enqueue_mono = now_m
                enqueued = True
            except Exception as exc:
                logger.debug(f"[MarketEventBus] Overflow drop failed: {exc}")
                enqueued = False
        self.emit_queue_telemetry(force=False)
        return enqueued

    def _deliver(self, event: MarketBusEvent) -> None:
        with self._lock:
            specific = list(self._subscribers.get(type(event), ()))
            wildcard = list(self._subscribers.get(None, ()))
            self._dispatched_count += 1
        for cb in specific + wildcard:
            try:
                cb(event)
            except Exception as exc:
                logger.debug(f"[MarketEventBus] Subscriber error on {type(event).__name__}: {exc}")

    def drain_once(self, max_events: int = 1000) -> int:
        """Deterministically drain queued events on caller thread (replay & testing)."""
        processed = 0
        while processed < max_events:
            try:
                ev = self._queue.get_nowait()
            except queue.Empty:
                with self._lock:
                    self._head_enqueue_mono = None
                break
            self._deliver(ev)
            processed += 1
        if self._queue.empty():
            with self._lock:
                self._head_enqueue_mono = None
        self.emit_queue_telemetry(force=False)
        return processed

    def emit_queue_telemetry(self, *, force: bool = False) -> Optional[dict[str, Any]]:
        """Throttled non-blocking queue depth and oldest-age telemetry emission."""
        now_m = time.monotonic()
        with self._lock:
            if not force and (now_m - self._last_telemetry_mono) < 2.0:
                return None
            self._last_telemetry_mono = now_m
            depth = self._queue.qsize()
            head_ts = self._head_enqueue_mono if depth > 0 else None
            oldest_age_ms = max(0.0, (now_m - head_ts) * 1000.0) if head_ts is not None else 0.0
        try:
            from engine.observability import get_registry

            return get_registry().record_queue_sample(
                "market_event_bus",
                depth=depth,
                oldest_age_ms=oldest_age_ms,
                capacity=self._maxsize,
                warn_age_ms=5000.0,
            )
        except Exception as exc:
            logger.debug(f"[MarketEventBus] Queue telemetry sample skipped: {exc}")
            return None

    def start(self) -> None:
        with self._lock:
            if self._running and self._worker is not None and self._worker.is_alive():
                return
            self._running = True
            self._worker = threading.Thread(
                target=self._run_loop, daemon=True, name="MarketEventBusWorker"
            )
            self._worker.start()

    def stop(self, timeout: float = 1.0) -> None:
        with self._lock:
            self._running = False
            worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)
        with self._lock:
            self._worker = None

    def _run_loop(self) -> None:
        while True:
            with self._lock:
                if not self._running:
                    break
            try:
                ev = self._queue.get(timeout=0.1)
            except queue.Empty:
                with self._lock:
                    self._head_enqueue_mono = None
                self.emit_queue_telemetry(force=False)
                continue
            self._deliver(ev)
            if self._queue.empty():
                with self._lock:
                    self._head_enqueue_mono = None
            self.emit_queue_telemetry(force=False)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "queue_size": self._queue.qsize(),
                "maxsize": self._maxsize,
                "published_count": self._published_count,
                "dispatched_count": self._dispatched_count,
                "dropped_count": self._dropped_count,
                "subscriber_groups": len(self._subscribers),
            }


_BUS: Optional[MarketEventBus] = None
_BUS_LOCK = threading.Lock()


def get_market_event_bus() -> MarketEventBus:
    global _BUS
    if _BUS is None:
        with _BUS_LOCK:
            if _BUS is None:
                _BUS = MarketEventBus()
    return _BUS
