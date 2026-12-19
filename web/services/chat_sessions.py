"""
web/services/chat_sessions.py
─────────────────────────────
Thread-safe bounded LRU chat session store & active analysis stream hubs.
Delegates storage, TTL eviction, LRU ordering, and cache telemetry to
``market.single_flight_cache.BoundedTTLCache`` (SSOT).
"""

from __future__ import annotations

import asyncio
import logging
import time as _time_mod

from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger("chanakya.web.skills")

_CHAT_SESSION_MAX = 200
_CHAT_SESSION_TTL = 7200.0  # 2 hours


class _LRUSessionStore:
    """Dict-like session adapter backed by SSOT ``BoundedTTLCache``."""

    def __init__(self, maxsize: int = 200, ttl: float = 7200.0):
        self.maxsize = maxsize
        self.ttl = ttl
        self.name = "chat_sessions"
        self._cache: BoundedTTLCache[str, object] = BoundedTTLCache(
            ttl_seconds=ttl,
            max_size=maxsize,
            name="chat_sessions",
        )

    def get(self, key: str) -> object | None:
        return self._cache.get(key)

    def set(self, key: str, session: object) -> None:
        self._cache.purge_expired()
        self._cache.set(key, session)

    def delete(self, key: str) -> None:
        self._cache.invalidate(key)

    def pop(self, key: str, default: object = None) -> object:
        now = _time_mod.time()
        with self._cache.lock:
            item = self._cache.store.pop(key, None)
        if item is None:
            return default
        ts, val = item
        if (now - ts) >= self.ttl:
            return default
        return val

    def __getitem__(self, key: str) -> object:
        val = self.get(key)
        if val is None:
            raise KeyError(key)
        return val

    def __setitem__(self, key: str, session: object) -> None:
        self.set(key, session)

    def __delitem__(self, key: str) -> None:
        with self._cache.lock:
            if key not in self._cache.store:
                raise KeyError(key)
            del self._cache.store[key]

    def __contains__(self, key: str) -> bool:
        return self.get(key) is not None

    def __len__(self) -> int:
        self._cache.purge_expired()
        with self._cache.lock:
            return len(self._cache.store)

    def clear(self) -> int:
        return self._cache.clear()

    def purge_expired(self) -> int:
        return self._cache.purge_expired()

    def stats(self) -> dict[str, object]:
        return self._cache.stats()


_chat_sessions: _LRUSessionStore = _LRUSessionStore(
    maxsize=_CHAT_SESSION_MAX, ttl=_CHAT_SESSION_TTL
)
try:
    from engine.memory_guard import register_trim_callback

    register_trim_callback(_chat_sessions.clear)
except Exception as _mg_err:
    logger.debug(f"[web.skills] memory_guard registration suppressed: {_mg_err}")

_active_streams: dict[str, object] = {}


class _ActiveAnalysisHub:
    def __init__(self, sym: str, exch: str, stream_id: str):
        self.sym = sym
        self.exch = exch
        self.stream_id = stream_id
        self.subscribers: set[asyncio.Queue] = set()
        self.history: list[dict] = []
        self.analyzer: object = None


_in_flight_hubs: dict[str, _ActiveAnalysisHub] = {}
_in_flight_hubs_lock = asyncio.Lock()
