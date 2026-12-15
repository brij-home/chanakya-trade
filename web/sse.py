"""
web/sse.py
──────────
Server-Sent Events bus for real-time price and alert streaming.

Usage:
    from web.sse import event_bus

    event_bus.publish("price", {"symbol": "NIFTY", "ltp": 24500.0})
    event_bus.publish("alert", {"symbol": "INFY", "message": "RSI > 70"})

    # In FastAPI endpoint:
    async for chunk in event_bus.subscribe("price"):
        yield chunk
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections import defaultdict, deque
from typing import Any, AsyncGenerator, Optional

try:
    import orjson as _orjson
except ImportError:
    _orjson = None


def _dumps_compact(data: dict) -> str:
    """Serialize SSE payload once using orjson when available, else compact stdlib JSON."""
    if _orjson is not None:
        return _orjson.dumps(data, default=str).decode("utf-8")
    return json.dumps(data, default=str, separators=(",", ":"))


logger = logging.getLogger("web.sse")


class SSEEventBus:
    """
    Production pub/sub bus for SSE streams with bounded monotonic Last-Event-ID replay.

    Each channel (e.g. "price", "alert", "ticker") delivers sequence-tagged envelopes
    so reconnecting clients can pass `last_event_id` to recover missed transitions.
    Max queue size: 100 events per subscriber (oldest dropped if full).
    Heartbeat: sends ": heartbeat\\n\\n" every 15s to keep connections alive.
    """

    HEARTBEAT_INTERVAL = 15  # seconds
    MAX_QUEUE_SIZE = 100
    MAX_SUBSCRIBERS_PER_CHANNEL = 50
    MAX_TOTAL_SUBSCRIBERS = 200
    REPLAY_BUFFER_SIZE = 500

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._channels: dict[str, list[asyncio.Queue]] = defaultdict(list)
        self._seq: int = 0
        self._replay: dict[str, deque[tuple[int, dict]]] = defaultdict(
            lambda: deque(maxlen=self.REPLAY_BUFFER_SIZE)
        )
        self._wal_bridge_sink: Optional[Any] = None

    def set_wal_bridge_sink(self, sink: Optional[Any]) -> None:
        """Register or clear optional cross-process WAL bridge sink(channel, data)."""
        self._wal_bridge_sink = sink

    def _emit_wal_bridge(self, channel: str, data: dict) -> None:
        sink = self._wal_bridge_sink
        if sink is None or channel not in ("alert", "system"):
            return
        try:
            sink(channel, data)
        except Exception as e_wal:
            logger.debug(f"[web.sse] WAL bridge sink skipped for {channel}: {e_wal}")

    @staticmethod
    def _push_to_queue(q: asyncio.Queue, envelope: dict[str, Any]) -> bool:
        try:
            q.put_nowait(envelope)
            return True
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(envelope)
                return True
            except Exception as e_suppressed:
                logger.debug(f"[web.sse] Non-fatal exception suppressed: {e_suppressed}")
        except Exception as e_suppressed:
            logger.debug(f"[web.sse] Non-fatal exception suppressed: {e_suppressed}")
        return False

    def _record_and_snapshot(
        self, channel: str, data: dict
    ) -> tuple[int, dict[str, Any], list[asyncio.Queue]]:
        frame = f"data: {_dumps_compact(data)}\n\n"
        with self._lock:
            self._seq += 1
            seq = self._seq
            wire_frame = f"id: {seq}\n{frame}"
            envelope = {"_sse_seq": seq, "payload": data, "_sse_frame": wire_frame}
            self._replay[channel].append((seq, data))
            queues = list(self._channels.get(channel, []))
        return seq, envelope, queues

    def _dispatch_to_queues(self, channel: str, data: dict) -> int:
        """Assign monotonic seq ID, append to replay buffer, and push to active queues on loop thread."""
        seq, envelope, queues = self._record_and_snapshot(channel, data)
        count = 0
        for q in queues:
            if self._push_to_queue(q, envelope):
                count += 1
        if count > 0 or queues:
            logger.debug(
                f"[SSEEventBus] Dispatched {channel}#{seq} event to {count}/{len(queues)} queues"
            )
        return count

    async def publish(self, channel: str, data: dict) -> int:
        """Publish to all subscribers on channel. Returns subscriber count."""
        self._emit_wal_bridge(channel, data)
        return self._dispatch_to_queues(channel, data)

    async def subscribe(
        self, channel: str, last_event_id: Optional[int] = None
    ) -> AsyncGenerator[str, None]:
        """Yield SSE-formatted strings with monotonic id: 'id: <seq>\\ndata: {...}\\n\\n'"""
        with self._lock:
            total_subs = sum(len(qs) for qs in self._channels.values())
            channel_count = len(self._channels[channel])
            if (
                channel_count >= self.MAX_SUBSCRIBERS_PER_CHANNEL
                or total_subs >= self.MAX_TOTAL_SUBSCRIBERS
            ):
                rejected = True
                replay_snapshot: list[tuple[int, dict]] = []
                q: Optional[asyncio.Queue] = None
            else:
                rejected = False
                q = asyncio.Queue(maxsize=self.MAX_QUEUE_SIZE)
                self._channels[channel].append(q)
                replay_snapshot = (
                    list(self._replay.get(channel, ())) if last_event_id is not None else []
                )
                channel_count_after = len(self._channels[channel])

        if rejected or q is None:
            logger.warning(
                f"[SSEEventBus] Subscriber rejected: channel '{channel}' cap reached "
                f"(channel={channel_count}/{self.MAX_SUBSCRIBERS_PER_CHANNEL}, "
                f"total={total_subs}/{self.MAX_TOTAL_SUBSCRIBERS})"
            )
            yield f"event: error\ndata: {json.dumps({'error': 'Channel subscriber capacity reached'})}\n\n"
            return

        logger.info(
            f"[SSEEventBus] Subscriber connected to '{channel}' (total={channel_count_after})"
        )

        try:
            # Replay missed sequence-indexed events on reconnect when Last-Event-ID is provided
            if last_event_id is not None:
                for seq, missed_data in replay_snapshot:
                    if seq > last_event_id:
                        yield f"id: {seq}\ndata: {json.dumps(missed_data, default=str)}\n\n"

            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=self.HEARTBEAT_INTERVAL)
                    if isinstance(item, dict) and "_sse_frame" in item:
                        yield item["_sse_frame"]
                    elif isinstance(item, dict) and "_sse_seq" in item and "payload" in item:
                        yield f"id: {item['_sse_seq']}\ndata: {json.dumps(item['payload'], default=str)}\n\n"
                    else:
                        yield f"data: {json.dumps(item, default=str)}\n\n"
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            with self._lock:
                try:
                    self._channels[channel].remove(q)
                    rem = len(self._channels[channel])
                except ValueError as e_suppressed:
                    rem = len(self._channels[channel])
                    logger.debug(f"[web.sse] Non-fatal exception suppressed: {e_suppressed}")
            logger.info(f"[SSEEventBus] Subscriber disconnected from '{channel}' (remaining={rem})")

    def publish_sync(self, channel: str, data: dict) -> None:
        """Thread-safe publish from sync code (e.g. background polling threads)."""
        self._emit_wal_bridge(channel, data)
        target_loop = getattr(self, "_main_loop", None)
        if target_loop and target_loop.is_running():
            try:
                target_loop.call_soon_threadsafe(self._dispatch_to_queues, channel, data)
                return
            except Exception as e:
                logger.warning(f"[SSEEventBus] call_soon_threadsafe error: {e}")

        try:
            loop = asyncio.get_running_loop()
            loop.call_soon_threadsafe(self._dispatch_to_queues, channel, data)
            return
        except RuntimeError as e_no_loop:
            logger.debug(f"[web.sse] No active running event loop in publish_sync: {e_no_loop}")

        # Fallback outside any active main loop: record replay deterministically under lock,
        # and only wake queues whose own bound loop is alive (never mutate asyncio.Queue from foreign threads).
        _, envelope, queues = self._record_and_snapshot(channel, data)
        for q in queues:
            q_loop = getattr(q, "_loop", None)
            if q_loop is not None and q_loop.is_running():
                try:
                    q_loop.call_soon_threadsafe(self._push_to_queue, q, envelope)
                except Exception as e_suppressed:
                    logger.debug(f"[web.sse] Loop queue wakeup skipped: {e_suppressed}")

    def publish_domain_event(self, event: Any) -> None:
        """
        Thread-safe publish for strongly-typed domain events (e.g. AlertDomainEvent).
        Enforces contract serialization and dispatches to 'alert' channel.
        """
        if hasattr(event, "to_sse_dict"):
            data = event.to_sse_dict()
        elif isinstance(event, dict):
            data = event
        else:
            raise TypeError(f"Expected AlertDomainEvent or dict, got {type(event).__name__}")
        self.publish_sync("alert", data)

    async def broadcast(self, data: dict, channel: str = "alert") -> None:
        """Async compatibility alias forwarding cleanly to the canonical SSE bus."""
        await self.publish(channel, data)


event_bus = SSEEventBus()  # module-level singleton
