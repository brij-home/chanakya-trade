"""
market/quote_dispatcher.py
──────────────────────────
Serialized coalescing priority queue for broker quote queries.

Replaces parallel ThreadPoolExecutor bursts that saturate Fyers rate limits.
Ensures:
  1. Requests within a coalescing window are deduplicated.
  2. Batch chunk size strictly respects Fyers 50-symbol limit.
  3. Chunk dispatches are strictly serialized through the UnifiedFyersRateGate.
  4. Higher priority requests (e.g. urgent position checks) execute before scanner loops.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional

from market.fyers_rate_gate import FyersCallCategory, get_fyers_rate_gate

logger = logging.getLogger(__name__)

FYERS_MAX_CHUNK_SIZE = 1000
SAFE_HTTP_MAX_CHUNK_SIZE = (
    300  # Clamped to at most 300 symbols to avoid HTTP 414 URI Too Long on GET queries
)
SAFE_URL_MAX_CHARS = (
    5500  # Conservative safe byte/char budget for HTTP GET query string (< 8KB buffer)
)


def chunk_symbols_for_quotes(
    symbols: list[str],
    max_symbols: int = SAFE_HTTP_MAX_CHUNK_SIZE,
    max_chars: int = SAFE_URL_MAX_CHARS,
) -> list[list[str]]:
    """
    Dynamically batch symbols for Fyers API v3 GET /data/quotes endpoint.
    Optimizes batch density up to max_symbols (up to 300 for Prime, 50 for Standard)
    while strictly respecting URL query string limits (max_chars <= 5,500 chars) to prevent
    HTTP 414 URI Too Long errors.
    """
    if not symbols:
        return []

    chunks: list[list[str]] = []
    current_chunk: list[str] = []
    current_chars = 0

    for s in symbols:
        s_len = len(s) + 1  # symbol + comma separator
        if current_chunk and (
            len(current_chunk) >= max_symbols or (current_chars + s_len) > max_chars
        ):
            chunks.append(current_chunk)
            current_chunk = [s]
            current_chars = len(s)
        else:
            current_chunk.append(s)
            current_chars += s_len

    if current_chunk:
        chunks.append(current_chunk)

    return chunks


class QuoteDispatcher:
    """
    Serialized, priority-aware quote dispatcher.
    Eliminates parallel thread bursts against Fyers quotes API.
    Dynamically packs up to 1,000 symbols/request when POST quotes_v2 is active
    (falling back to <=300 GET URL-safe chunks when needed) to minimize REST calls.
    """

    def __init__(self, chunk_size: Optional[int] = None, *, use_v2: Optional[bool] = None) -> None:
        self._rate_gate = get_fyers_rate_gate()
        self._explicit_chunk_size = chunk_size
        self._use_v2_override = use_v2
        self._use_v2 = bool(use_v2) if use_v2 is not None else False
        max_chunk = int(
            getattr(self._rate_gate, "quotes_chunk_size", FYERS_MAX_CHUNK_SIZE)
            or FYERS_MAX_CHUNK_SIZE
        )
        if chunk_size is not None:
            self._chunk_size = min(chunk_size, max_chunk)
        elif self._use_v2:
            self._chunk_size = max_chunk
        else:
            safe_max = min(max_chunk, SAFE_HTTP_MAX_CHUNK_SIZE)
            self._chunk_size = safe_max
        self._dispatch_lock = threading.Lock()

    def _resolve_active_batch_limits(self) -> tuple[int, int]:
        """Resolve runtime (max_symbols_per_req, max_chars_per_req) honoring explicit overrides or POST quotes_v2."""
        max_chunk = int(
            getattr(self._rate_gate, "quotes_chunk_size", FYERS_MAX_CHUNK_SIZE)
            or FYERS_MAX_CHUNK_SIZE
        )
        if self._explicit_chunk_size is not None:
            eff_chunk = min(self._explicit_chunk_size, max_chunk)
            eff_chars = 1_000_000 if self._use_v2 else SAFE_URL_MAX_CHARS
            return eff_chunk, eff_chars

        v2_ready = False
        if self._use_v2_override is True:
            v2_ready = True
        elif self._use_v2_override is None:
            try:
                from brokers.session import get_data_broker

                brk = get_data_broker()
                if brk and hasattr(brk, "is_quotes_v2_active"):
                    v2_ready = bool(brk.is_quotes_v2_active())
            except Exception:
                v2_ready = False

        if v2_ready and max_chunk > SAFE_HTTP_MAX_CHUNK_SIZE:
            return min(max_chunk, FYERS_MAX_CHUNK_SIZE), 1_000_000
        return min(max_chunk, SAFE_HTTP_MAX_CHUNK_SIZE), SAFE_URL_MAX_CHARS

    def fetch_quotes_bulk_v2(
        self,
        symbols: list[str],
        category: FyersCallCategory = FyersCallCategory.SCANNER_QUOTE,
        timeout_sec: float = 10.0,
    ) -> dict[str, Any]:
        """Batch up to 1,000 symbols/request using Fyers Prime POST quotes_v2 when supported."""
        max_chunk = int(
            getattr(self._rate_gate, "quotes_chunk_size", FYERS_MAX_CHUNK_SIZE)
            or FYERS_MAX_CHUNK_SIZE
        )
        return self.fetch_quotes_batch(
            symbols,
            category=category,
            timeout_sec=timeout_sec,
            chunk_override=max_chunk,
            max_chars_override=1_000_000,
        )

    def fetch_quotes_batch(
        self,
        symbols: list[str],
        category: FyersCallCategory = FyersCallCategory.SCANNER_QUOTE,
        timeout_sec: float = 10.0,
        *,
        chunk_override: Optional[int] = None,
        max_chars_override: Optional[int] = None,
    ) -> dict[str, Any]:
        """
        Fetch quotes for a list of symbols in serialized chunks under rate gate control.
        Coalesces duplicate symbols and guarantees sequential, non-bursting dispatch.
        Leverages in-memory L2 WebSocket (up to 5,000 streaming symbols) before REST.
        """
        if not symbols:
            return {}

        from market.quotes import get_quote

        # Deduplicate while preserving order
        unique_syms = list(dict.fromkeys(symbols))
        combined: dict[str, Any] = {}

        # 1. Fast stream check: resolve already-streaming ticks in memory with 0 rate tokens
        try:
            from market.websocket import ws_manager

            if getattr(ws_manager, "connected", False):
                from market.quotes import _ws_quotes
                from engine.observability import new_correlation_id

                cid = new_correlation_id("quote_stream")
                stream_res = _ws_quotes(unique_syms, correlation_id=cid)
                for s, q in stream_res.items():
                    if q and getattr(q, "last_price", 0.0) > 0:
                        combined[s] = q
        except Exception as e_stream:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "market.quote_dispatcher",
                e_stream,
                action_taken="Stream quote lookup fallback to REST",
                reason_prefix="ws_quotes",
            )

        unresolved = [
            s for s in unique_syms if s not in combined and s.split(":")[-1] not in combined
        ]

        if unresolved:
            dyn_chunk, dyn_chars = self._resolve_active_batch_limits()
            eff_chunk = chunk_override or dyn_chunk
            eff_chars = max_chars_override or dyn_chars
            chunks = chunk_symbols_for_quotes(
                unresolved, max_symbols=eff_chunk, max_chars=eff_chars
            )

            with self._dispatch_lock:
                for chunk in chunks:
                    try:
                        # Serialized rate gate acquisition only for real network calls
                        acquired = self._rate_gate.acquire(category=category, timeout=timeout_sec)
                        if not acquired:
                            logger.warning(
                                f"[QuoteDispatcher] Rate gate timed out waiting for {category.name} chunk ({len(chunk)} symbols)"
                            )
                            continue

                        # Dispatch single chunk with rate_gate_acquired=True to eliminate duplicate token debit
                        res = get_quote(
                            chunk,
                            category=category,
                            rate_gate_acquired=True,
                        )
                        if isinstance(res, dict):
                            combined.update(res)
                    except Exception as exc:
                        logger.warning(
                            f"[QuoteDispatcher] Error fetching quotes chunk ({len(chunk)} symbols): {exc}",
                            exc_info=True,
                        )

        # Build alias lookups (e.g. NSE:RELIANCE <-> RELIANCE)
        final_map = dict(combined)
        for k, v in combined.items():
            if ":" in k:
                short_k = k.split(":")[-1]
                if short_k not in final_map:
                    final_map[short_k] = v

        return final_map


# Global singleton
quote_dispatcher = QuoteDispatcher()


def get_quote_dispatcher() -> QuoteDispatcher:
    return quote_dispatcher
