"""
agent/gemini_interactions.py
────────────────────────────
Opt-in adapter for the Gemini Interactions API (``client.interactions.create``)
in ``google-genai >= 3.x`` for Gemini 4 (Carbon/Argon/Neon/Hydrogen) & Helium.

Key advantages over stateless ``generateContent`` for long agent loops:
  - Server-side prefix retention via ``previous_interaction_id`` (implicit caching
    only; avoids re-uploading full history every turn).
  - Clean ``generation_config`` with ``thinking_level`` and zero deprecated
    sampling overrides (``temperature``/``top_p`` omitted on Gemini 4/Helium).
  - Native ``service_tier="flex"`` (50% discount) for async/background work.
  - Opt-in ``extra_body={"cache_control": {"mode": "off"}}`` hook ahead of the
    12 Jan 2027 Gemini 4 1.25x cache-write surcharge.
"""

from __future__ import annotations

import logging
import os
from datetime import date
from typing import Any

from agent.llm_policy import (
    VALID_THINKING_LEVELS,
    is_gemini_3_model,
    is_gemini_4_model,
    map_thinking_budget_to_level,
    normalize_service_tier,
    should_opt_out_cache_write,
)
from agent.token_efficiency import record_prompt_cache_telemetry

logger = logging.getLogger("agent.gemini_interactions")

_DEFAULT_THINKING_OUTPUT_FLOOR = 2048


def build_interaction_request(
    model: str,
    user_input: Any,
    *,
    previous_interaction_id: str | None = None,
    system_instruction: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    max_output_tokens: int | None = None,
    thinking_level: str | None = None,
    thinking_budget: int | str | None = None,
    service_tier: str | None = None,
    cache_mode: str | None = None,
    response_mime_type: str | None = None,
    response_format: Any = None,
    store: bool | None = None,
    background: bool = False,
    est_prompt_tokens: int = 0,
    timeout: float = 18.0,
    send_cache_control: bool | None = None,
    as_of_date: date | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Build validated kwargs for ``client.interactions.create(**req_kwargs)``.

    Returns ``(req_kwargs, metadata)`` with zero deprecated sampling fields and
    no unsupported explicit ``cached_content`` references on Gemini 4/Helium.
    """
    low = str(model or "").lower()
    g4 = is_gemini_4_model(low)
    g3 = is_gemini_3_model(low)
    is_single_turn = previous_interaction_id is None and not tools

    req: dict[str, Any] = {
        "model": model,
        "input": user_input,
        "timeout": max(1.0, float(timeout or 18.0)),
    }
    if previous_interaction_id:
        req["previous_interaction_id"] = str(previous_interaction_id)
    if system_instruction and not previous_interaction_id:
        # Keep static system instruction pinned on turn 1 only; chained turns
        # inherit server-side context cleanly via previous_interaction_id.
        req["system_instruction"] = str(system_instruction)
    if tools:
        req["tools"] = list(tools)
    if response_mime_type:
        req["response_mime_type"] = str(response_mime_type)
    if response_format is not None:
        req["response_format"] = response_format
    if background:
        req["background"] = True

    eff_tier = normalize_service_tier(
        service_tier or os.environ.get("GEMINI_SERVICE_TIER"),
        provider="gemini",
    )
    if eff_tier:
        req["service_tier"] = eff_tier

    # Generation config: thinking_level + output-token headroom (no temperature/top_p).
    gen_cfg: dict[str, Any] = {}
    resolved_level: str | None = None
    if thinking_level:
        cand = str(thinking_level).strip().lower()
        if cand in VALID_THINKING_LEVELS:
            resolved_level = "high" if (cand == "xhigh" and not g4) else cand
    elif thinking_budget is not None and (g3 or g4):
        resolved_level = map_thinking_budget_to_level(thinking_budget, allow_xhigh=g4)

    if resolved_level and "lite" not in low:
        gen_cfg["thinking_level"] = resolved_level

    if max_output_tokens is not None:
        eff_max = int(max_output_tokens)
        if (
            g4
            and (resolved_level or "high") != "minimal"
            and eff_max < _DEFAULT_THINKING_OUTPUT_FLOOR
        ):
            eff_max = _DEFAULT_THINKING_OUTPUT_FLOOR
        gen_cfg["max_output_tokens"] = eff_max

    if gen_cfg:
        req["generation_config"] = gen_cfg

    if store is not None:
        req["store"] = bool(store)
    elif is_single_turn and not background:
        # Ephemeral single-turn lookups need no server-side interaction state.
        req["store"] = False

    opt_out = should_opt_out_cache_write(
        est_prompt_tokens,
        is_single_turn=is_single_turn,
        cache_mode=cache_mode,
        model_name=model,
        as_of_date=as_of_date,
    )
    should_emit_body = (
        bool(send_cache_control)
        if send_cache_control is not None
        else os.environ.get("GEMINI_SEND_CACHE_CONTROL", "").strip() == "1"
    )
    if opt_out and g4 and should_emit_body:
        req["extra_body"] = {"cache_control": {"mode": "off"}}

    meta = {
        "is_gemini_4": g4,
        "service_tier": eff_tier or "standard",
        "thinking_level": resolved_level,
        "cache_write_opt_out": opt_out,
        "cache_control_emitted": bool(opt_out and g4 and should_emit_body),
        "stateful_chain": bool(previous_interaction_id),
    }
    return req, meta


def extract_interaction_outputs(interaction: Any) -> tuple[str | None, str, list[dict[str, Any]]]:
    """Extract ``(interaction_id, text, tool_calls)`` defensively across SDK objects."""
    if interaction is None:
        return None, "", []
    iid = getattr(interaction, "id", None)
    text = str(getattr(interaction, "output_text", "") or "")
    tool_calls: list[dict[str, Any]] = []

    outputs = getattr(interaction, "outputs", None) or []
    for item in outputs:
        item_type = str(getattr(item, "type", "") or "").lower()
        if item_type == "function_call":
            args = getattr(item, "arguments", None) or getattr(item, "args", None) or {}
            tool_calls.append(
                {
                    "id": getattr(item, "id", "") or getattr(item, "call_id", ""),
                    "name": getattr(item, "name", ""),
                    "input": dict(args) if isinstance(args, dict) else {},
                }
            )
        elif not text and item_type == "text":
            chunk = getattr(item, "text", "")
            if chunk:
                text += str(chunk)
    return (str(iid) if iid else None), text, tool_calls


def run_interaction(
    client: Any,
    model: str,
    user_input: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute one Interactions API turn and record cost/cache telemetry."""
    req, meta = build_interaction_request(model, user_input, **kwargs)
    interaction = client.interactions.create(**req)
    record_prompt_cache_telemetry(
        "gemini",
        model,
        interaction,
        service_tier=meta["service_tier"],
    )
    iid, text, tool_calls = extract_interaction_outputs(interaction)
    return {
        "interaction_id": iid,
        "text": text,
        "tool_calls": tool_calls,
        "meta": meta,
        "raw": interaction,
    }
