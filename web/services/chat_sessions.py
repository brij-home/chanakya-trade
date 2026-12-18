"""
web/services/chat_sessions.py
─────────────────────────────
Thread-safe bounded LRU chat session store & active analysis stream hubs.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging
import threading as _threading
import time as _time_mod
from collections import OrderedDict as _OrderedDict

logger = logging.getLogger("chanakya.web.skills")

_CHAT_SESSION_MAX = 200
_CHAT_SESSION_TTL = 7200.0  # 2 hours


class _LRUSessionStore:
    """Thread-safe bounded LRU session store with TTL eviction."""

    def __init__(self, maxsize: int = 200, ttl: float = 7200.0):
        self._store: _OrderedDict[str, tuple[object, float]] = _OrderedDict()
        self._lock = _threading.Lock()
        self.maxsize = maxsize
        self.ttl = ttl
        self.name = "chat_sessions"
        self._hits = 0
        self._misses = 0

    def get(self, key: str) -> object | None:
        with self._lock:
            if key not in self._store:
                self._misses += 1
                return None
            session, ts = self._store[key]
            if _time_mod.time() - ts > self.ttl:
                del self._store[key]
                self._misses += 1
                return None
            self._hits += 1
            self._store.move_to_end(key)
            return session

    def set(self, key: str, session: object) -> None:
        with self._lock:
            self._evict_expired_unsafe()
            if key in self._store:
                self._store.move_to_end(key)
            elif len(self._store) >= self.maxsize:
                self._store.popitem(last=False)
            self._store[key] = (session, _time_mod.time())

    def delete(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)

    def pop(self, key: str, default: object = None) -> object:
        with self._lock:
            if key not in self._store:
                return default
            val, ts = self._store.pop(key)
            if _time_mod.time() - ts > self.ttl:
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
        with self._lock:
            if key not in self._store:
                raise KeyError(key)
            del self._store[key]

    def __contains__(self, key: str) -> bool:
        return self.get(key) is not None

    def __len__(self) -> int:
        with self._lock:
            self._evict_expired_unsafe()
            return len(self._store)

    def clear(self) -> int:
        with self._lock:
            cnt = len(self._store)
            self._store.clear()
            return cnt

    def purge_expired(self) -> int:
        """Evict all TTL-expired sessions under lock and return count removed."""
        with self._lock:
            before = len(self._store)
            self._evict_expired_unsafe()
            return before - len(self._store)

    def stats(self) -> dict[str, object]:
        """Return SSOT cache observability metrics compatible with get_all_cache_stats()."""
        with self._lock:
            return {
                "name": self.name,
                "kind": "LRUSessionStore",
                "size": len(self._store),
                "max_size": self.maxsize,
                "hits": self._hits,
                "swr_hits": 0,
                "misses": self._misses,
            }

    def _evict_expired_unsafe(self) -> None:
        """Evict all TTL-expired sessions. Must be called while holding self._lock."""
        now = _time_mod.time()
        expired = [k for k, (_, ts) in self._store.items() if now - ts > self.ttl]
        for k in expired:
            del self._store[k]


_chat_sessions: _LRUSessionStore = _LRUSessionStore(
    maxsize=_CHAT_SESSION_MAX, ttl=_CHAT_SESSION_TTL
)
try:
    from market.single_flight_cache import register_cache_instance

    register_cache_instance(_chat_sessions)
except Exception as _sc_err:
    logger.debug(f"[web.skills] Chat session cache registration suppressed: {_sc_err}")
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
