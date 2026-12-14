"""
agent/token_efficiency.py
─────────────────────────
Shared token-efficiency primitives for LLM provider loops:
  1. Observation masking for stale multi-turn tool outputs ("Complexity Trap").
  2. Role/endpoint tool-schema scoping to prevent sending ~9k tokens of unused schemas.
  3. Provider-agnostic prompt-cache telemetry (Anthropic, OpenAI, Gemini).
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

logger = logging.getLogger("agent.token_efficiency")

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

DOMAIN_TOOL_SCOPES: dict[str, set[str]] = {
    "analysis": ANALYSIS_CORE_TOOLS,
    "options": OPTIONS_DESK_TOOLS,
    "scanner": SCANNER_FLOW_TOOLS,
    "execution": EXECUTION_OMS_TOOLS,
    "research": RESEARCH_BACKTEST_TOOLS,
}

_TELEMETRY_LOCK = threading.Lock()
_CACHE_STATS: dict[str, dict[str, int]] = {}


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


def record_prompt_cache_telemetry(provider: str, model: str, response: Any) -> dict[str, int]:
    """Record prompt/cache token telemetry in-process and log notable cache hits."""
    stats = extract_cache_usage(provider, response)
    if not any(stats.values()):
        return stats

    bucket_key = f"{provider}:{model}"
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

    total_in = stats["input_tokens"] + stats["cached_tokens"]
    if stats["cached_tokens"] > 0 and total_in > 0:
        hit_pct = (stats["cached_tokens"] / total_in) * 100.0
        logger.debug(
            "[TokenCache] %s/%s hit=%.1f%% cached=%d uncached=%d out=%d thought=%d",
            provider,
            model,
            hit_pct,
            stats["cached_tokens"],
            stats["input_tokens"],
            stats["output_tokens"],
            stats["thought_tokens"],
        )
    return stats


def get_cache_telemetry_summary() -> dict[str, dict[str, int]]:
    """Return a snapshot of accumulated per-provider token & cache telemetry."""
    with _TELEMETRY_LOCK:
        return {k: dict(v) for k, v in _CACHE_STATS.items()}


def reset_all() -> None:
    """Clear accumulated token-cache telemetry (for hermetic tests)."""
    with _TELEMETRY_LOCK:
        _CACHE_STATS.clear()
