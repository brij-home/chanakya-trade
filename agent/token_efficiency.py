"""
agent/token_efficiency.py
─────────────────────────
Shared token-efficiency primitives for LLM provider loops:
  1. Reversible insert-time observation compaction (``ObservationMemoStore`` +
     ``compact_tool_result_for_insert``) — keeps message prefixes byte-stable
     for KV / implicit prompt caching across every round.
  2. Legacy ``mask_stale_tool_observations`` retained for explicit callers only.
  3. Compact ``orjson`` serialization (with compact stdlib JSON fallback).
  4. Role/endpoint tool-schema scoping to avoid shipping unused tool schemas.
  5. Provider-agnostic prompt-cache, thinking-token & USD cost telemetry with
     test-isolated SQLite WAL persistence in ``platform.db``.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from agent.llm_policy import estimate_call_cost_usd

logger = logging.getLogger("agent.token_efficiency")

try:
    import orjson as _orjson
except ImportError:
    _orjson = None  # type: ignore[assignment]

# Read-only market/quant tool subset when LLM_SCOPE_CORE_TOOLS=1 is enabled.
ANALYSIS_CORE_TOOLS: set[str] = {
    "get_quote",
    "get_market_snapshot",
    "get_funds",
    "get_positions",
    "get_holdings",
    "get_orders",
    "get_vix",
    "get_gift_nifty",
    "get_options_chain",
    "get_pcr",
    "get_max_pain",
    "get_gex_analysis",
    "get_fii_dii_data",
    "get_daily_reference_levels",
    "analyze_market_structure",
    "analyze_mtf_three_candle",
    "analyze_multi_bar_cvd",
    "build_defined_risk_spread",
    "technical_analyse",
    "fundamental_analyse",
    "web_search",
    "get_market_news",
    "list_alerts",
}

OPTIONS_DESK_TOOLS: set[str] = {
    "get_quote",
    "get_options_chain",
    "get_pcr",
    "get_max_pain",
    "get_gex_analysis",
    "get_vix",
    "get_iv_surface_snapshot",
    "build_defined_risk_spread",
    "analyze_order_book",
    "get_fii_dii_data",
    "get_daily_reference_levels",
    "analyze_multi_bar_cvd",
    "get_fno_desk_edge_brief",
    "list_alerts",
}

SCANNER_FLOW_TOOLS: set[str] = {
    "get_quote",
    "get_market_snapshot",
    "get_fyers_focus_shortlist",
    "get_fii_dii_data",
    "get_daily_reference_levels",
    "analyze_market_structure",
    "analyze_mtf_three_candle",
    "technical_analyse",
    "get_market_news",
    "list_alerts",
    "get_event_risk_shield",
}

EXECUTION_OMS_TOOLS: set[str] = {
    "get_quote",
    "get_funds",
    "get_positions",
    "get_holdings",
    "get_orders",
    "get_fyers_smart_orders",
    "get_fyers_tx_audit",
    "get_deployment_qualification",
    "build_defined_risk_spread",
    "analyze_order_book",
    "get_event_risk_shield",
    "list_alerts",
}

RESEARCH_BACKTEST_TOOLS: set[str] = {
    "get_quote",
    "technical_analyse",
    "fundamental_analyse",
    "get_iv_surface_snapshot",
    "get_gex_analysis",
    "get_fii_dii_data",
    "web_search",
    "get_market_news",
    "get_event_risk_shield",
}

DISCOVERY_MINIMAL_TOOLS: set[str] = {
    "discover_tools",
    "get_quote",
    "read_tool_memo",
}

DOMAIN_TOOL_SCOPES: dict[str, set[str]] = {
    "analysis": ANALYSIS_CORE_TOOLS,
    "options": OPTIONS_DESK_TOOLS,
    "scanner": SCANNER_FLOW_TOOLS,
    "execution": EXECUTION_OMS_TOOLS,
    "research": RESEARCH_BACKTEST_TOOLS,
    "discovery": DISCOVERY_MINIMAL_TOOLS,
}

_TELEMETRY_LOCK = threading.Lock()
_CACHE_STATS: dict[str, dict[str, int]] = {}
_CACHE_COSTS_USD: dict[str, float] = {}
_PERSIST_CALL_COUNTER = 0
_AUTO_FLUSH_EVERY_N_CALLS = 10


def compact_json_dumps(obj: Any) -> str:
    """Serialize JSON compactly using ``orjson`` when installed, else tight stdlib separators."""
    if _orjson is not None:
        try:
            return _orjson.dumps(obj, default=str).decode("utf-8")
        except (TypeError, ValueError) as exc:
            logger.debug("[TokenEfficiency] orjson fallback to stdlib json: %s", exc)
    return json.dumps(obj, separators=(",", ":"), default=str, ensure_ascii=False)


class ObservationMemoStore:
    """Bounded thread-safe LRU store backing reversible tool-output memo handles."""

    def __init__(self, *, max_entries: int = 256, max_total_bytes: int = 4_000_000) -> None:
        self._max_entries = max(16, int(max_entries))
        self._max_total_bytes = max(16_384, int(max_total_bytes))
        self._lock = threading.Lock()
        self._seq = 0
        self._entries: OrderedDict[str, tuple[str, str, int]] = OrderedDict()
        self._total_bytes = 0

    def put(self, payload_text: str, *, tool_name: str = "") -> str:
        raw = str(payload_text or "")
        size = len(raw.encode("utf-8", errors="ignore"))
        if size > self._max_total_bytes:
            raw = raw[: self._max_total_bytes]
            size = len(raw.encode("utf-8", errors="ignore"))
        with self._lock:
            self._seq += 1
            memo_id = f"memo_{self._seq:04d}"
            while self._entries and (
                len(self._entries) >= self._max_entries
                or (self._total_bytes + size) > self._max_total_bytes
            ):
                _, (_, _, old_size) = self._entries.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - old_size)
            self._entries[memo_id] = (tool_name, raw, size)
            self._total_bytes += size
            return memo_id

    def get(self, memo_id: str, *, offset: int = 0, max_chars: int = 4000) -> dict[str, Any]:
        key = str(memo_id or "").strip()
        start = max(0, int(offset or 0))
        limit = max(200, min(16000, int(max_chars or 4000)))
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return {"found": False, "memo_id": key, "error": "memo_not_found_or_evicted"}
            self._entries.move_to_end(key)
            tool_name, raw, _ = entry
        chunk = raw[start : start + limit]
        return {
            "found": True,
            "memo_id": key,
            "tool_name": tool_name,
            "total_chars": len(raw),
            "offset": start,
            "returned_chars": len(chunk),
            "remaining_chars": max(0, len(raw) - (start + len(chunk))),
            "content": chunk,
        }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0
            self._seq = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_DEFAULT_MEMO_STORE = ObservationMemoStore()


def get_observation_memo_store() -> ObservationMemoStore:
    """Return the process-wide bounded memo store for compacted tool outputs."""
    return _DEFAULT_MEMO_STORE


def compact_tool_result_for_insert(
    payload: Any,
    *,
    tool_name: str = "",
    max_chars: int = 2400,
    preview_chars: int = 320,
    store: ObservationMemoStore | None = None,
) -> str:
    """
    Serialize and compact a tool output *once at insertion time* so prior turns
    are never rewritten mid-conversation (preserving KV / implicit prefix caches).
    """
    text = payload if isinstance(payload, str) else compact_json_dumps(payload)
    if len(text) <= max_chars:
        return text
    target_store = store if store is not None else _DEFAULT_MEMO_STORE
    memo_id = target_store.put(text, tool_name=tool_name)
    stub = {
        "_memo_id": memo_id,
        "_tool": tool_name,
        "_chars": len(text),
        "_preview": text[:preview_chars],
        "_hint": f"Output stored in memo store. Call read_tool_memo(memo_id='{memo_id}', offset=0) for full details.",
    }
    return compact_json_dumps(stub)


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """Fast heuristic token estimator (~4 chars/token) for budget & cache-mode gates."""
    if not messages:
        return 0
    total_chars = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            total_chars += len(content)
        elif content is not None:
            total_chars += len(compact_json_dumps(content))
        tcs = msg.get("tool_calls")
        if tcs:
            total_chars += len(compact_json_dumps(tcs))
    return total_chars // 4


def needs_prefix_preserving_compaction(
    messages: list[dict[str, Any]],
    *,
    token_threshold: int = 24000,
) -> bool:
    """True only when a session should trigger an explicit epoch-boundary compaction."""
    return estimate_messages_tokens(messages) >= max(4096, int(token_threshold))


def _safe_int(value: Any) -> int:
    """Coerce real ints cleanly while rejecting booleans and MagicMocks."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    return 0


def mask_stale_tool_observations(
    messages: list[dict[str, Any]],
    *,
    keep_recent_turns: int = 2,
    max_chars: int = 400,
) -> list[dict[str, Any]]:
    """
    Mask verbose tool outputs older than the most recent `keep_recent_turns` rounds.

    Supports both OpenAI (`role == "tool"`) and Anthropic (`role == "user"` with
    `tool_result` blocks) without mutating the caller's message list or dicts.
    """
    if not messages or keep_recent_turns < 0:
        return list(messages)

    tool_indices: list[int] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "tool":
            tool_indices.append(idx)
        elif role == "user" and isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                tool_indices.append(idx)

    if len(tool_indices) <= keep_recent_turns:
        return list(messages)

    mask_set = set(tool_indices[:-keep_recent_turns] if keep_recent_turns > 0 else tool_indices)
    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if idx not in mask_set:
            out.append(msg)
            continue

        copied = dict(msg)
        content = msg.get("content")
        if msg.get("role") == "tool" and isinstance(content, str) and len(content) > max_chars:
            copied["content"] = (
                f"[masked prior tool output: {len(content)} chars omitted to save context]"
            )
        elif msg.get("role") == "user" and isinstance(content, list):
            new_blocks = []
            for blk in content:
                if (
                    isinstance(blk, dict)
                    and blk.get("type") == "tool_result"
                    and isinstance(blk.get("content"), str)
                    and len(blk["content"]) > max_chars
                ):
                    blk_copy = dict(blk)
                    blk_copy["content"] = (
                        f"[masked prior tool output: {len(blk['content'])} chars omitted]"
                    )
                    new_blocks.append(blk_copy)
                else:
                    new_blocks.append(blk)
            copied["content"] = new_blocks
        out.append(copied)

    return out


def resolve_scoped_tools(
    enable_tools: bool,
    requested_tools: list[str] | set[str] | None,
    *,
    base_url: str = "",
    domain: str | None = None,
    core_tools: set[str] | None = None,
) -> list[str] | set[str] | None:
    """Resolve effective tool whitelist (<= 25 domain-scoped tools) for rate-limited or scoped runs."""
    if not enable_tools:
        return None
    if requested_tools is not None:
        return requested_tools
    if domain:
        scope = DOMAIN_TOOL_SCOPES.get(str(domain).lower().strip())
        if scope:
            return set(scope)
    core = core_tools or ANALYSIS_CORE_TOOLS
    if "groq.com" in (base_url or "").lower():
        return core
    if os.environ.get("LLM_SCOPE_CORE_TOOLS", "").strip().lower() in ("1", "true", "yes"):
        return core
    return None


def extract_cache_usage(provider: str, response: Any) -> dict[str, int]:
    """Extract input, cached_input, cache_write, output, and thought token counts."""
    stats = {
        "input_tokens": 0,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "thought_tokens": 0,
    }
    if response is None:
        return stats

    prov = (provider or "").lower()
    if prov == "gemini":
        meta = getattr(response, "usage_metadata", None) or getattr(response, "usage", None)
        if meta is None:
            return stats
        stats["input_tokens"] = _safe_int(
            getattr(meta, "prompt_token_count", None) or getattr(meta, "total_input_tokens", None)
        )
        stats["cached_tokens"] = _safe_int(
            getattr(meta, "cached_content_token_count", None)
            or getattr(meta, "total_cached_tokens", None)
        )
        stats["output_tokens"] = _safe_int(
            getattr(meta, "candidates_token_count", None)
            or getattr(meta, "total_output_tokens", None)
        )
        stats["thought_tokens"] = _safe_int(
            getattr(meta, "thoughts_token_count", None)
            or getattr(meta, "total_thought_tokens", None)
        )
        return stats

    usage = getattr(response, "usage", None)
    if usage is None:
        return stats

    if prov == "anthropic":
        stats["input_tokens"] = _safe_int(getattr(usage, "input_tokens", 0))
        stats["cached_tokens"] = _safe_int(getattr(usage, "cache_read_input_tokens", 0))
        stats["cache_write_tokens"] = _safe_int(getattr(usage, "cache_creation_input_tokens", 0))
        stats["output_tokens"] = _safe_int(getattr(usage, "output_tokens", 0))
        return stats

    # OpenAI-compatible usage payload
    stats["input_tokens"] = _safe_int(getattr(usage, "prompt_tokens", 0))
    stats["output_tokens"] = _safe_int(getattr(usage, "completion_tokens", 0))
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        stats["cached_tokens"] = _safe_int(getattr(details, "cached_tokens", 0))
    return stats


def _is_test_telemetry_isolated() -> bool:
    """Return True during pytest unless data dir is explicitly redirected away from home."""
    is_test = bool(
        "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
    )
    if not is_test:
        return False
    try:
        from config.paths import DEFAULT_APP_DATA_DIR, app_data_dir

        return app_data_dir().resolve() == DEFAULT_APP_DATA_DIR.resolve()
    except Exception:
        return True


def _resolve_telemetry_db_path() -> Path:
    from storage.consolidated_topology import resolve_store_path

    return resolve_store_path("platform", "platform.db")


def _ensure_telemetry_table(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=3000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_token_telemetry (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_epoch REAL NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            service_tier TEXT NOT NULL DEFAULT 'standard',
            input_tokens INTEGER NOT NULL DEFAULT 0,
            cached_tokens INTEGER NOT NULL DEFAULT 0,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            thought_tokens INTEGER NOT NULL DEFAULT 0,
            est_cost_usd REAL NOT NULL DEFAULT 0.0
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_llm_token_telemetry_ts ON llm_token_telemetry(ts_epoch)"
    )


def _persist_single_call_sqlite(
    provider: str,
    model: str,
    service_tier: str,
    stats: dict[str, int],
    est_cost_usd: float,
    *,
    db_path: Path | None = None,
) -> bool:
    if db_path is None and _is_test_telemetry_isolated():
        return False
    target = db_path or _resolve_telemetry_db_path()
    try:
        from engine.db_pool import managed_sqlite_connection

        target.parent.mkdir(parents=True, exist_ok=True)
        with managed_sqlite_connection(target, timeout_sec=3.0) as conn:
            _ensure_telemetry_table(conn)
            conn.execute(
                """
                INSERT INTO llm_token_telemetry (
                    ts_epoch, provider, model, service_tier,
                    input_tokens, cached_tokens, cache_write_tokens,
                    output_tokens, thought_tokens, est_cost_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    str(provider or ""),
                    str(model or ""),
                    str(service_tier or "standard"),
                    stats["input_tokens"],
                    stats["cached_tokens"],
                    stats["cache_write_tokens"],
                    stats["output_tokens"],
                    stats["thought_tokens"],
                    float(est_cost_usd),
                ),
            )
            conn.commit()
        return True
    except sqlite3.Error as exc:
        logger.debug("[TokenCache] SQLite telemetry write skipped: %s", exc)
        return False


def load_cache_telemetry_history(
    *,
    limit: int = 50,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Load recent persisted LLM token & cost telemetry rows from ``platform.db``."""
    if db_path is None and _is_test_telemetry_isolated():
        return []
    target = db_path or _resolve_telemetry_db_path()
    if not target.exists():
        return []
    try:
        from engine.db_pool import managed_sqlite_connection

        with managed_sqlite_connection(target, timeout_sec=3.0, read_only=True) as conn:
            tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_token_telemetry'"
            ).fetchone()
            if not tbl:
                return []
            rows = conn.execute(
                "SELECT ts_epoch, provider, model, service_tier, input_tokens, cached_tokens, "
                "cache_write_tokens, output_tokens, thought_tokens, est_cost_usd "
                "FROM llm_token_telemetry ORDER BY id DESC LIMIT ?",
                (max(1, min(500, int(limit or 50))),),
            ).fetchall()
            return [dict(r) for r in rows]
    except sqlite3.Error as exc:
        logger.debug("[TokenCache] SQLite telemetry read skipped: %s", exc)
        return []


def record_prompt_cache_telemetry(
    provider: str,
    model: str,
    response: Any,
    *,
    service_tier: str = "standard",
    persist: bool = True,
) -> dict[str, int]:
    """Record prompt/cache/thought token telemetry, USD estimate, and optional WAL persistence."""
    global _PERSIST_CALL_COUNTER
    stats = extract_cache_usage(provider, response)
    if not any(stats.values()):
        return stats

    est_cost = estimate_call_cost_usd(
        provider,
        model,
        stats,
        service_tier=service_tier,
    )
    bucket_key = f"{provider}:{model}"
    should_warn_miss = False
    hit_pct = 0.0
    total_in = stats["input_tokens"] + stats["cached_tokens"]
    if total_in > 0:
        hit_pct = (stats["cached_tokens"] / total_in) * 100.0

    with _TELEMETRY_LOCK:
        bucket = _CACHE_STATS.setdefault(
            bucket_key,
            {
                "calls": 0,
                "input_tokens": 0,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "thought_tokens": 0,
            },
        )
        bucket["calls"] += 1
        for k, v in stats.items():
            bucket[k] += v
        _CACHE_COSTS_USD[bucket_key] = round(_CACHE_COSTS_USD.get(bucket_key, 0.0) + est_cost, 8)
        _PERSIST_CALL_COUNTER += 1
        should_persist = persist and (
            _PERSIST_CALL_COUNTER % _AUTO_FLUSH_EVERY_N_CALLS == 1
            or stats["cached_tokens"] > 0
            or total_in >= 4096
        )
        if bucket["calls"] >= 5:
            agg_in = bucket["input_tokens"] + bucket["cached_tokens"]
            if agg_in >= 20_000 and (bucket["cached_tokens"] / agg_in) < 0.60:
                should_warn_miss = True

    if stats["cached_tokens"] > 0 and total_in > 0:
        logger.debug(
            "[TokenCache] %s/%s tier=%s hit=%.1f%% cached=%d uncached=%d out=%d thought=%d cost=$%.5f",
            provider,
            model,
            service_tier,
            hit_pct,
            stats["cached_tokens"],
            stats["input_tokens"],
            stats["output_tokens"],
            stats["thought_tokens"],
            est_cost,
        )
    if should_warn_miss:
        logger.info(
            "[TokenCache] Low aggregate cache hit rate on %s (<60%%); verify stable prefix order.",
            bucket_key,
        )
    if should_persist:
        _persist_single_call_sqlite(provider, model, service_tier, stats, est_cost)
    return stats


def get_cache_telemetry_summary() -> dict[str, dict[str, int]]:
    """Return a snapshot of accumulated per-provider integer token & cache telemetry."""
    with _TELEMETRY_LOCK:
        return {k: dict(v) for k, v in _CACHE_STATS.items()}


def get_cache_cost_summary() -> dict[str, dict[str, Any]]:
    """Return per-provider cache hit rate, thought share, and estimated USD spend."""
    out: dict[str, dict[str, Any]] = {}
    with _TELEMETRY_LOCK:
        for key, b in _CACHE_STATS.items():
            tot_in = b["input_tokens"] + b["cached_tokens"]
            tot_out = b["output_tokens"] + b["thought_tokens"]
            out[key] = {
                "calls": b["calls"],
                "cache_hit_pct": round((b["cached_tokens"] / tot_in) * 100.0, 1) if tot_in else 0.0,
                "thought_share_pct": (
                    round((b["thought_tokens"] / tot_out) * 100.0, 1) if tot_out else 0.0
                ),
                "est_cost_usd": round(_CACHE_COSTS_USD.get(key, 0.0), 6),
                "memo_entries_live": len(_DEFAULT_MEMO_STORE),
            }
    return out


def reset_all() -> None:
    """Clear accumulated token-cache telemetry, costs, and memo store (for hermetic tests)."""
    global _PERSIST_CALL_COUNTER
    with _TELEMETRY_LOCK:
        _CACHE_STATS.clear()
        _CACHE_COSTS_USD.clear()
        _PERSIST_CALL_COUNTER = 0
    _DEFAULT_MEMO_STORE.clear()
