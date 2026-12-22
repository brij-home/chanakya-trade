"""
agent/providers_anthropic.py
────────────────────────────
Anthropic Claude SDK provider with ephemeral prompt caching and parallel tool execution.
Extracted from agent/core.py.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from agent.providers_base import (
    ANTHROPIC_DEFAULT_MODEL,
    MAX_TOOL_ROUNDS,
    LLMProvider,
    _print_tool_call,
    _retry_api_call,
    console,
)
from agent.token_efficiency import (
    compact_tool_result_for_insert,
    mask_stale_tool_observations,
    record_prompt_cache_telemetry,
    resolve_scoped_tools,
)
from agent.tools import ToolRegistry
from config.credentials import get_credential

logger = logging.getLogger(__name__)


class AnthropicProvider(LLMProvider):
    """Anthropic Claude via official `anthropic` SDK."""

    def __init__(self, model: str, registry: ToolRegistry, system_prompt: str) -> None:
        resolved = (
            model
            or os.environ.get("ANTHROPIC_MODEL")
            or os.environ.get("AI_MODEL")
            or ANTHROPIC_DEFAULT_MODEL
        )
        super().__init__(resolved, registry, system_prompt)
        try:
            import anthropic as _sdk

            self._sdk = _sdk
            api_key = get_credential(
                "ANTHROPIC_API_KEY", "Anthropic API Key", secret=True, required=False
            )
            if not api_key:
                raise RuntimeError(
                    "Anthropic API key not set.\n"
                    "To fix, run one of:\n"
                    "  credentials setup          (interactive wizard)\n"
                    "  provider claude_subscription  (use Claude Pro/Max subscription instead)\n"
                    "  provider gemini             (switch to free Gemini)"
                )
            self._client = _sdk.Anthropic(api_key=api_key)
        except ImportError:
            raise RuntimeError(
                "anthropic package not installed. Run: pip install anthropic\n"
                "Or switch provider: provider gemini  (free, no install needed)"
            )

    @property
    def provider_name(self) -> str:
        return f"Anthropic / {self.model}"

    def chat(
        self,
        messages: list[dict],
        stream: bool = True,
        tool_names: list[str] | set[str] | None = None,
        enable_tools: bool = True,
        max_tokens: int | None = None,
        **kwargs,
    ) -> str:
        local = list(messages)
        scoped_tools = resolve_scoped_tools(enable_tools, tool_names)
        tools = self.registry.anthropic_schema(include=scoped_tools) if enable_tools else None
        final = ""
        effective_max_tokens = max_tokens or kwargs.get("max_tokens")

        for _ in range(MAX_TOOL_ROUNDS):
            text, tool_calls = (
                self._stream_round(local, tools, max_tokens=effective_max_tokens)
                if stream
                else self._call_round(local, tools, max_tokens=effective_max_tokens)
            )

            if tool_calls:
                content: list[dict] = []
                if text:
                    content.append({"type": "text", "text": text})
                for tc in tool_calls:
                    content.append(
                        {
                            "type": "tool_use",
                            "id": tc["id"],
                            "name": tc["name"],
                            "input": tc["input"],
                        }
                    )
                local.append({"role": "assistant", "content": content})

                for tc in tool_calls:
                    _print_tool_call(tc["name"], tc["input"])
                results = self.registry.execute_parallel(tool_calls)
                compacted_results = []
                for tc, item in zip(tool_calls, results):
                    if isinstance(item, dict) and "content" in item:
                        copied_item = dict(item)
                        copied_item["content"] = compact_tool_result_for_insert(
                            item["content"], tool_name=tc["name"]
                        )
                        compacted_results.append(copied_item)
                    else:
                        compacted_results.append(item)
                local.append({"role": "user", "content": compacted_results})
            else:
                final = text
                break
        else:
            try:
                final, _ = self._call_round(local, tools=None, max_tokens=effective_max_tokens)
            except Exception:
                final = "[Agent concluded analysis based on gathered tool data]"

        return final

    @staticmethod
    def _build_anthropic_cached_payload(
        system_prompt: str, tools: list[dict] | None, cache_mode: str = "auto"
    ) -> tuple[str | list[dict], list[dict] | None]:
        """Attach Anthropic ephemeral cache_control breakpoints unless cache_mode == 'off'."""
        if str(cache_mode or "auto").strip().lower() == "off":
            return system_prompt, tools
        cached_system: str | list[dict] = (
            [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}]
            if system_prompt
            else system_prompt
        )
        if not tools:
            return cached_system, tools
        cached_tools = [dict(t) for t in tools]
        cached_tools[-1]["cache_control"] = {"type": "ephemeral"}
        return cached_system, cached_tools

    def _call_round(
        self,
        messages,
        tools,
        max_tokens: int | None = None,
        response_schema: Any = None,
        cache_mode: str | None = None,
    ):
        eff_cache_mode = (
            cache_mode
            or getattr(self, "cache_mode", None)
            or os.environ.get("ANTHROPIC_CACHE_MODE", "auto")
        )
        cached_system, cached_tools = self._build_anthropic_cached_payload(
            self.system_prompt, tools, cache_mode=eff_cache_mode
        )
        # Preserve byte-stable KV/prompt-cache prefixes by default; legacy mid-loop
        # rewriting requires explicit opt-in via LLM_LEGACY_MIDLOOP_MASK=1.
        use_legacy_mask = os.environ.get("LLM_LEGACY_MIDLOOP_MASK", "").strip() == "1"
        trimmed_messages = mask_stale_tool_observations(messages) if use_legacy_mask else messages
        r = _retry_api_call(
            self._client.messages.create,
            model=self.model,
            max_tokens=max_tokens or 4096,
            timeout=18.0,
            system=cached_system,
            tools=cached_tools,
            messages=trimmed_messages,
        )
        record_prompt_cache_telemetry("anthropic", self.model, r)
        text_parts: list[str] = []
        tcs: list[dict] = []
        for blk in r.content:
            if blk.type == "text":
                text_parts.append(blk.text)
            elif blk.type == "tool_use":
                tcs.append({"id": blk.id, "name": blk.name, "input": blk.input})
        return "".join(text_parts), tcs

    def _stream_round(
        self, messages, tools, max_tokens: int | None = None, cache_mode: str | None = None
    ):
        text = ""
        tcs: list[dict] = []
        cur_tool: dict = {}
        cur_json = ""
        in_tool = False
        eff_cache_mode = (
            cache_mode
            or getattr(self, "cache_mode", None)
            or os.environ.get("ANTHROPIC_CACHE_MODE", "auto")
        )
        cached_system, cached_tools = self._build_anthropic_cached_payload(
            self.system_prompt, tools, cache_mode=eff_cache_mode
        )
        # Preserve byte-stable KV/prompt-cache prefixes by default; legacy mid-loop
        # rewriting requires explicit opt-in via LLM_LEGACY_MIDLOOP_MASK=1.
        use_legacy_mask = os.environ.get("LLM_LEGACY_MIDLOOP_MASK", "").strip() == "1"
        trimmed_messages = mask_stale_tool_observations(messages) if use_legacy_mask else messages

        with self._client.messages.stream(
            model=self.model,
            max_tokens=max_tokens or 4096,
            timeout=18.0,
            system=cached_system,
            tools=cached_tools,
            messages=trimmed_messages,
        ) as s:
            for ev in s:
                et = ev.type
                if et == "content_block_start":
                    blk = ev.content_block
                    if blk.type == "tool_use":
                        in_tool = True
                        cur_tool = {"id": blk.id, "name": blk.name}
                        cur_json = ""
                    else:
                        in_tool = False
                elif et == "content_block_delta":
                    d = ev.delta
                    if hasattr(d, "text") and not in_tool:
                        text += d.text
                        console.print(d.text, end="", markup=False, highlight=False)
                    elif hasattr(d, "partial_json"):
                        cur_json += d.partial_json
                elif et == "content_block_stop" and in_tool and cur_tool:
                    try:
                        cur_tool["input"] = json.loads(cur_json) if cur_json else {}
                    except json.JSONDecodeError:
                        cur_tool["input"] = {}
                    tcs.append(cur_tool)
                    cur_tool = {}
                    cur_json = ""
                    in_tool = False

            get_final = getattr(s, "get_final_message", None)
            if callable(get_final):
                try:
                    record_prompt_cache_telemetry("anthropic", self.model, get_final())
                except Exception as e_tel:
                    logger.debug(f"[AgentCore] Anthropic stream telemetry skipped: {e_tel}")

        if text:
            console.print()
        return text, tcs
