"""
agent/llm_policy.py
───────────────────
Single source of truth for model capability detection, Gemini 3/4/Helium
request normalization, effective-dated pricing (as of Dec 2026), service-tier
routing, and cache-write opt-out rules.

Keeps ``providers_gemini.py`` and ``providers_openai.py`` lean (< 800L).
"""

from __future__ import annotations

import logging
import os
from datetime import date
from typing import Any

logger = logging.getLogger("agent.llm_policy")

# Effective-dated provider milestones (primary vendor docs verified 29 Dec 2026).
GEMINI_38_FLASH_PROMO_END_DATE = date(2026, 12, 31)
GEMINI_4_CACHE_WRITE_SURCHARGE_DATE = date(2027, 1, 12)
OPENAI_GPT4O_SHUTDOWN_DATE = date(2027, 1, 14)
ANTHROPIC_CLAUDE_OPUS_45_RETIRE_DATE = date(2027, 1, 22)
GEMINI_31_FLASH_LITE_RETIRE_DATE = date(2027, 5, 7)

VALID_THINKING_LEVELS: frozenset[str] = frozenset({"minimal", "low", "medium", "high", "xhigh"})
VALID_GEMINI_SERVICE_TIERS: frozenset[str] = frozenset({"standard", "flex", "priority"})
VALID_OPENAI_SERVICE_TIERS: frozenset[str] = frozenset({"auto", "default", "flex", "priority"})
VALID_CACHE_MODES: frozenset[str] = frozenset({"auto", "on", "off"})

# Per-1M-token USD list pricing (Standard tier). Zero-assumption: unknown models
# resolve to None and yield 0.0 estimated cost rather than invented numbers.
# Tuple fields: (input, cached_read, output_incl_thinking)
_GEMINI_38_PROMO = (0.75, 0.075, 3.75)
_GEMINI_38_STD = (1.50, 0.15, 7.50)

_MODEL_PRICING_PER_1M: dict[str, tuple[float, float, float]] = {
    "gemini-helium": (1.50, 0.075, 7.50),
    "gemini-4-helium": (1.50, 0.075, 7.50),
    "gemini-4-hydrogen": (1.50, 0.075, 7.50),
    "gemini-4-neon": (3.00, 0.15, 15.00),
    "gemini-4-carbon": (4.00, 0.20, 20.00),
    "gemini-4-argon": (4.00, 0.20, 20.00),  # Auto-routes to gemini-4-carbon since 2026-12-15
    "gemini-3.5-flash-lite": (0.10, 0.01, 0.40),
    "gemini-3.1-flash-lite": (0.10, 0.01, 0.40),  # Scheduled retirement 2027-05-07
}

_GEMINI_4_TOKENS = ("gemini-4", "gemini-helium")
_GEMINI_3_TOKENS = ("gemini-3",)
_MIN_IMPLICIT_CACHE_TOKENS_GEMINI_4 = 4096
_DEFAULT_THINKING_OUTPUT_FLOOR = 2048


def _today_ist() -> date:
    from datetime import datetime

    from config.constants import IST

    return datetime.now(IST).date()


def is_gemini_4_model(model_name: str | None) -> bool:
    """True for Gemini 4 (Carbon/Argon/Neon/Hydrogen) and Gemini Helium models."""
    low = str(model_name or "").lower().strip()
    return any(tok in low for tok in _GEMINI_4_TOKENS)


def is_gemini_3_model(model_name: str | None) -> bool:
    """True for Gemini 3.x models (excludes Gemini 4 / Helium)."""
    low = str(model_name or "").lower().strip()
    return not is_gemini_4_model(low) and any(tok in low for tok in _GEMINI_3_TOKENS)


def normalize_service_tier(
    raw_tier: str | None,
    *,
    provider: str = "gemini",
) -> str | None:
    """Validate and normalize service tier; returns None when unset or invalid."""
    if not raw_tier:
        return None
    val = str(raw_tier).strip().lower()
    allowed = VALID_GEMINI_SERVICE_TIERS if provider == "gemini" else VALID_OPENAI_SERVICE_TIERS
    if val in allowed:
        return val
    logger.debug("[llm_policy] Ignoring unsupported %s service_tier=%r", provider, raw_tier)
    return None


def map_thinking_budget_to_level(
    thinking_budget: int | str,
    *,
    allow_xhigh: bool = False,
) -> str:
    """Translate legacy numeric thinking_budget into a Gemini 3/4 thinking_level enum."""
    try:
        budget = int(thinking_budget)
    except (TypeError, ValueError):
        return "medium"
    if budget <= 0:
        return "minimal"
    if budget <= 1024:
        return "low"
    if budget <= 8192:
        return "medium"
    if allow_xhigh and budget >= 32768:
        return "xhigh"
    return "high"


def should_opt_out_cache_write(
    est_prompt_tokens: int,
    *,
    is_single_turn: bool = False,
    cache_mode: str | None = None,
    model_name: str | None = None,
    as_of_date: date | None = None,
) -> bool:
    """
    Decide whether a request should opt out of implicit cache writes (mode="off").

    On/after 12 Jan 2027, Gemini 4 implicit cache writes carry a 1.25x input surcharge
    (for a guaranteed 5-minute TTL). Unique single-turn calls >= 4,096 tokens with no
    expected prefix reuse should opt out to avoid paying +25% for zero read benefit.
    """
    mode = str(cache_mode or "auto").strip().lower()
    if mode == "off":
        return True
    if mode == "on":
        return False
    if not is_single_turn:
        return False
    if model_name is not None and not is_gemini_4_model(model_name):
        return False
    if est_prompt_tokens < _MIN_IMPLICIT_CACHE_TOKENS_GEMINI_4:
        return False
    eff_date = as_of_date or _today_ist()
    return eff_date >= GEMINI_4_CACHE_WRITE_SURCHARGE_DATE


def normalize_gemini_config_kwargs(
    model_name: str,
    base_kwargs: dict[str, Any],
    types_mod: Any,
    *,
    thinking_level: str | None = None,
    thinking_budget: int | str | None = None,
    service_tier: str | None = None,
    cache_mode: str | None = None,
    est_prompt_tokens: int = 0,
    is_single_turn: bool = False,
    as_of_date: date | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Normalize a ``GenerateContentConfig`` kwargs dict for Gemini 2.5 / 3.x / 4 / Helium.

    Returns ``(normalized_kwargs, metadata)`` where ``metadata`` reports effective
    ``service_tier``, ``thinking_level``, and ``cache_write_opt_out`` without injecting
    unsupported parameters onto ``GenerateContentConfig``.
    """
    out = dict(base_kwargs)
    low = str(model_name or "").lower()
    g4 = is_gemini_4_model(low)
    g3 = is_gemini_3_model(low)
    is_lite = "lite" in low

    meta: dict[str, Any] = {
        "is_gemini_4": g4,
        "service_tier": None,
        "thinking_level": None,
        "cache_write_opt_out": False,
        "stripped_params": [],
    }

    # Gemini 4 / Helium ignore sampling overrides and disallow explicit cached_content.
    if g4:
        for deprecated_param in ("temperature", "top_p", "top_k", "cached_content"):
            if deprecated_param in out:
                out.pop(deprecated_param, None)
                meta["stripped_params"].append(deprecated_param)

    eff_tier = normalize_service_tier(
        service_tier or os.environ.get("GEMINI_SERVICE_TIER"),
        provider="gemini",
    )
    if eff_tier:
        tier_enum = getattr(types_mod, "ServiceTier", None)
        if tier_enum is not None:
            member = getattr(tier_enum, eff_tier.upper(), None)
            out["service_tier"] = member if member is not None else eff_tier
        else:
            out["service_tier"] = eff_tier
        meta["service_tier"] = eff_tier

    # Thinking configuration (preserve primary model reasoning on lite fallbacks).
    if hasattr(types_mod, "ThinkingConfig") and not is_lite:
        resolved_level: str | None = None
        if thinking_level:
            cand = str(thinking_level).strip().lower()
            if cand in VALID_THINKING_LEVELS:
                resolved_level = "high" if (cand == "xhigh" and not g4) else cand
        elif thinking_budget is not None:
            if g3 or g4:
                resolved_level = map_thinking_budget_to_level(thinking_budget, allow_xhigh=g4)
            else:
                try:
                    out["thinking_config"] = types_mod.ThinkingConfig(
                        thinking_budget=int(thinking_budget)
                    )
                except Exception as e_tb:
                    logger.debug("[llm_policy] thinking_budget rejected: %s", e_tb)

        if resolved_level:
            try:
                out["thinking_config"] = types_mod.ThinkingConfig(thinking_level=resolved_level)
                meta["thinking_level"] = resolved_level
            except Exception as e_tl:
                logger.debug(
                    "[llm_policy] thinking_level=%s rejected on %s: %s",
                    resolved_level,
                    model_name,
                    e_tl,
                )

    # Guard output headroom when non-minimal thinking shares max_output_tokens.
    if g4 and out.get("max_output_tokens") is not None:
        eff_level = meta["thinking_level"] or "high"
        if eff_level != "minimal":
            try:
                cur_max = int(out["max_output_tokens"])
                if cur_max < _DEFAULT_THINKING_OUTPUT_FLOOR:
                    out["max_output_tokens"] = _DEFAULT_THINKING_OUTPUT_FLOOR
            except (TypeError, ValueError) as exc_max:
                logger.debug(
                    "[llm_policy] Ignoring non-integer max_output_tokens=%r: %s",
                    out["max_output_tokens"],
                    exc_max,
                )

    if should_opt_out_cache_write(
        est_prompt_tokens,
        is_single_turn=is_single_turn,
        cache_mode=cache_mode,
        model_name=model_name,
        as_of_date=as_of_date,
    ):
        meta["cache_write_opt_out"] = True
        if g4:
            # GenerateContentConfig does not expose cache_control mode="off"; note for
            # telemetry and future Interactions API routing.
            logger.debug(
                "[llm_policy] cache_mode=off flagged for %s (est_tokens=%d, single_turn=%s)",
                model_name,
                est_prompt_tokens,
                is_single_turn,
            )

    return out, meta


def _resolve_model_rates(model: str, as_of_date: date) -> tuple[float, float, float] | None:
    low = str(model or "").lower().strip()
    if not low:
        return None
    if "gemini-3.8-flash" in low:
        return _GEMINI_38_PROMO if as_of_date <= GEMINI_38_FLASH_PROMO_END_DATE else _GEMINI_38_STD
    for key, rates in _MODEL_PRICING_PER_1M.items():
        if key in low:
            return rates
    return None


def estimate_call_cost_usd(
    provider: str,
    model: str,
    stats: dict[str, int],
    *,
    service_tier: str = "standard",
    as_of_date: date | None = None,
) -> float:
    """
    Estimate USD cost for a single LLM call or aggregated usage bucket.

    Applies verified Dec 2026 rates including Flex/Batch 50% discount, Priority
    1.8x multiplier, 1 Jan 2027 Gemini 3.8 Flash standard-rate step-up, and
    12 Jan 2027 Gemini 4 1.25x cache-write surcharge (Batch exempt).
    Returns 0.0 when model pricing is not in the verified table.
    """
    eff_date = as_of_date or _today_ist()
    rates = _resolve_model_rates(model, eff_date)
    if rates is None:
        return 0.0

    in_rate, cached_rate, out_rate = rates
    tier = str(service_tier or "standard").strip().lower()
    if tier in ("flex", "batch"):
        mult = 0.5
    elif tier == "priority":
        mult = 1.8
    else:
        mult = 1.0

    uncached_in = max(0, int(stats.get("input_tokens", 0) or 0))
    cached_in = max(0, int(stats.get("cached_tokens", 0) or 0))
    cache_write = max(0, int(stats.get("cache_write_tokens", 0) or 0))
    out_tok = max(0, int(stats.get("output_tokens", 0) or 0))
    thought_tok = max(0, int(stats.get("thought_tokens", 0) or 0))

    write_mult = (
        1.25
        if (
            is_gemini_4_model(model)
            and eff_date >= GEMINI_4_CACHE_WRITE_SURCHARGE_DATE
            and tier != "batch"
        )
        else (1.25 if (provider or "").lower() == "anthropic" else 1.0)
    )

    total = (
        (uncached_in / 1_000_000.0) * in_rate
        + (cached_in / 1_000_000.0) * cached_rate
        + (cache_write / 1_000_000.0) * (in_rate * write_mult)
        + ((out_tok + thought_tok) / 1_000_000.0) * out_rate
    ) * mult
    return round(total, 8)


def get_model_deadline_warnings(as_of_date: date | None = None) -> list[dict[str, Any]]:
    """Return active upcoming pricing/deprecation cliff advisories."""
    eff_date = as_of_date or _today_ist()
    milestones = [
        (
            "GEMINI_38_FLASH_PROMO_END",
            GEMINI_38_FLASH_PROMO_END_DATE,
            "gemini-3.8-flash doubles from $0.75/$3.75 to $1.50/$7.50 per 1M tokens on 1 Jan 2027.",
            "Re-benchmark defaults against gemini-4-hydrogen / gemini-helium.",
        ),
        (
            "GEMINI_4_CACHE_WRITE_SURCHARGE",
            GEMINI_4_CACHE_WRITE_SURCHARGE_DATE,
            "Gemini 4 implicit cache writes become 1.25x input (5-min guaranteed TTL) on 12 Jan 2027.",
            "Set cache_mode='off' on unique single-turn calls >= 4,096 tokens; Batch remains exempt.",
        ),
        (
            "OPENAI_GPT4O_SHUTDOWN",
            OPENAI_GPT4O_SHUTDOWN_DATE,
            "OpenAI gpt-4o / gpt-4.1 shut down on 14 Jan 2027 (tts-1/gpt-4o-mini-tts on 6 Jan 2027).",
            "Ensure all env overrides and docs point to gpt-6-luna or newer.",
        ),
        (
            "ANTHROPIC_CLAUDE_OPUS_45_RETIREMENT",
            ANTHROPIC_CLAUDE_OPUS_45_RETIRE_DATE,
            "Anthropic claude-opus-4-5-20251101 retires on 22 Jan 2027.",
            "Ensure all Anthropic configs route to claude-opus-5-5 / claude-sonnet-5-5.",
        ),
        (
            "GEMINI_31_FLASH_LITE_RETIREMENT",
            GEMINI_31_FLASH_LITE_RETIRE_DATE,
            "gemini-3.1-flash-lite retires on 7 May 2027 (gemini-4-argon already routes to gemini-4-carbon since 15 Dec 2026).",
            "Remove gemini-3.1-flash-lite from fallback lists ahead of May 2027 in favor of gemini-3.5-flash-lite.",
        ),
    ]
    out: list[dict[str, Any]] = []
    for code, target_dt, summary, action in milestones:
        days_left = (target_dt - eff_date).days
        if days_left >= -30:
            out.append(
                {
                    "code": code,
                    "effective_date": target_dt.isoformat(),
                    "days_remaining": days_left,
                    "status": "ACTIVE"
                    if days_left < 0
                    else ("URGENT" if days_left <= 30 else "UPCOMING"),
                    "summary": summary,
                    "recommended_action": action,
                }
            )
    return out


def trim_messages_for_round(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Preserve byte-stable prefixes by default; opt into legacy masking via env."""
    if os.environ.get("LLM_LEGACY_MIDLOOP_MASK", "").strip() == "1":
        from agent.token_efficiency import mask_stale_tool_observations

        return mask_stale_tool_observations(messages)
    return messages


def apply_openai_host_opts(
    kwargs: dict[str, Any],
    base_url: str | None,
    service_tier: str | None,
    prompt_cache_key: str | None,
) -> bool:
    """Attach OpenAI-only caching/tier options without breaking compatible hosts."""
    base_lower = (base_url or "").lower()
    is_oai = (not base_lower) or ("api.openai.com" in base_lower)
    if is_oai and service_tier:
        kwargs["service_tier"] = service_tier
    if is_oai and prompt_cache_key:
        kwargs["prompt_cache_key"] = str(prompt_cache_key)
    return is_oai
