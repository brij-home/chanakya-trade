"""
agent/providers_openai.py
─────────────────────────
OpenAI & OpenAI-compatible (Groq, NVIDIA NIM, OpenRouter, DeepSeek, Cerebras,
SambaNova, Ollama, etc.) provider with round-robin key pooling and cooldowns.
Extracted from agent/core.py.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any

from agent.llm_policy import (
    apply_openai_host_opts,
    normalize_service_tier,
    trim_messages_for_round,
)
from agent.providers_base import (
    GROQ_CORE_TOOLS,
    MAX_TOOL_ROUNDS,
    OPENAI_DEFAULT_MODEL,
    CascadingLLMProvider,
    LLMProvider,
    _print_tool_call,
    _retry_api_call,
    console,
)
from agent.token_efficiency import (
    compact_json_dumps,
    compact_tool_result_for_insert,
    record_prompt_cache_telemetry,
    resolve_scoped_tools,
)
from agent.tools import ToolRegistry
from config.credentials import get_credential

logger = logging.getLogger(__name__)


class OpenAIProvider(LLMProvider):
    """OpenAI-compatible LLM provider via official `openai` SDK."""

    def __init__(
        self,
        model: str,
        registry: ToolRegistry,
        system_prompt: str,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> None:
        resolved_model = model or os.environ.get("OPENAI_MODEL") or OPENAI_DEFAULT_MODEL
        super().__init__(resolved_model, registry, system_prompt)
        try:
            import openai as _sdk

            self._sdk = _sdk
            resolved_base = base_url or os.environ.get("OPENAI_BASE_URL")
            resolved_key = api_key or os.environ.get("OPENAI_API_KEY")
            if not resolved_key:
                if resolved_base:
                    resolved_key = "not-needed"
                else:
                    resolved_key = get_credential("OPENAI_API_KEY", "OpenAI API Key", secret=True)

            raw_keys = resolved_key or ""
            self._api_keys = [k.strip() for k in re.split(r"[,;\n\r]+", raw_keys) if k.strip()]
            if not self._api_keys:
                self._api_keys = ["not-needed"] if resolved_base else [""]

            self._clients = [
                _sdk.OpenAI(api_key=k, base_url=resolved_base, timeout=10.0) for k in self._api_keys
            ]
            self._client_idx = 0
            self._client_cooldowns: dict[int, float] = {}
            self._pool_lock = threading.Lock()
            self._client = self._clients[0]
            self._base_url = resolved_base
            self._last_call_time: float = 0.0
            self._min_interval: float = 0.25
        except ImportError:
            raise RuntimeError(
                "openai package not installed. Run: pip install openai\n"
                "Or switch provider: provider gemini  (free, no install needed)"
            )

    @property
    def provider_name(self) -> str:
        key_count = len(self._api_keys) if hasattr(self, "_api_keys") else 1
        pool_str = f" ({key_count} keys pooled)" if key_count > 1 else ""
        if self._base_url:
            host = self._base_url.replace("https://", "").replace("http://", "").split("/")[0]
            return f"{host} / {self.model}{pool_str}"
        return f"OpenAI / {self.model}{pool_str}"

    def is_pool_available(self) -> bool:
        """Return True if at least one API client in the pool is not currently in cooldown."""
        now = time.time()
        with self._pool_lock:
            if not self._clients:
                return False
            return any(now >= self._client_cooldowns.get(i, 0.0) for i in range(len(self._clients)))

    def _earliest_resume(self) -> float:
        with self._pool_lock:
            return min(self._client_cooldowns.values()) if self._client_cooldowns else time.time()

    def _get_active_client(self) -> tuple[int, Any]:
        now = time.time()
        with self._pool_lock:
            n = len(self._clients)
            for i in range(n):
                idx = (self._client_idx + i) % n
                if now >= self._client_cooldowns.get(idx, 0.0):
                    self._client_idx = (idx + 1) % n
                    return idx, self._clients[idx]
            earliest_idx = (
                min(self._client_cooldowns, key=self._client_cooldowns.get)
                if self._client_cooldowns
                else 0
            )
            return earliest_idx, self._clients[earliest_idx]

    def _pace_request(self) -> None:
        with self._pool_lock:
            now = time.time()
            next_slot = max(now, self._last_call_time + self._min_interval)
            sleep_sec = max(0.0, next_slot - now)
            self._last_call_time = next_slot
        if sleep_sec > 0.0:
            time.sleep(sleep_sec)

    def _parse_retry_after(self, err_str: str, default: float = 6.0) -> float:
        ms_m = re.search(
            r"(?:try again in|retry in|reset in|retrydelay['\":\s]+)\s*([0-9\.]+)\s*ms",
            err_str,
            re.IGNORECASE,
        )
        if ms_m:
            try:
                return max(0.4, float(ms_m.group(1)) / 1000.0 + 0.2)
            except ValueError as e_suppressed:
                logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

        s_m = re.search(
            r"(?:try again in|retry in|retry after|reset in)\s*([0-9\.]+)\s*(?:s|sec|seconds)?",
            err_str,
            re.IGNORECASE,
        )
        if s_m:
            try:
                val = float(s_m.group(1))
                if val > 0:
                    return max(0.5, min(val + 0.3, 30.0))
            except ValueError as e_suppressed:
                logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

        if any(term in err_str for term in ("daily", "per day", "rpd", "quota exceeded")):
            return 60.0
        return default

    def _mark_key_cooldown(self, key_idx: int, cooldown_seconds: float = 6.0) -> None:
        with self._pool_lock:
            self._client_cooldowns[key_idx] = time.time() + cooldown_seconds

    def chat(
        self,
        messages: list[dict],
        stream: bool = True,
        enable_tools: bool = True,
        tool_names: list[str] | set[str] | None = None,
        max_tokens: int | None = None,
        **kwargs,
    ) -> str:
        custom_system = kwargs.get("system_prompt")
        has_system = any(m.get("role") == "system" for m in messages)
        if custom_system:
            oai = [{"role": "system", "content": custom_system}] + [
                m for m in messages if m.get("role") != "system"
            ]
        elif has_system:
            oai = list(messages)
        else:
            oai = [{"role": "system", "content": self.system_prompt}] + list(messages)

        active_tools = resolve_scoped_tools(
            enable_tools,
            tool_names,
            base_url=self._base_url or "",
            domain=kwargs.get("domain"),
            core_tools=GROQ_CORE_TOOLS,
        )
        tools = self.registry.openai_schema(include=active_tools) if enable_tools else None
        final = ""
        effective_max_tokens = max_tokens or kwargs.get("max_tokens")
        response_schema = kwargs.get("response_schema")
        req_service_tier = normalize_service_tier(kwargs.get("service_tier"), provider="openai")
        prompt_cache_key = kwargs.get("prompt_cache_key")
        round_kw = {"service_tier": req_service_tier, "prompt_cache_key": prompt_cache_key}

        for _ in range(MAX_TOOL_ROUNDS):
            if stream:
                try:
                    text, tcs = self._stream_round(
                        oai, tools, max_tokens=effective_max_tokens, **round_kw
                    )
                except Exception:
                    text, tcs = self._call_round(
                        oai,
                        tools,
                        max_tokens=effective_max_tokens,
                        response_schema=response_schema,
                        **round_kw,
                    )
            else:
                text, tcs = self._call_round(
                    oai,
                    tools,
                    max_tokens=effective_max_tokens,
                    response_schema=response_schema,
                    **round_kw,
                )

            if tcs:
                oai.append(
                    {
                        "role": "assistant",
                        "content": text or None,
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": json.dumps(tc["input"]),
                                },
                            }
                            for tc in tcs
                        ],
                    }
                )
                if len(tcs) > 1 and hasattr(self.registry, "execute_parallel"):
                    for tc in tcs:
                        _print_tool_call(tc["name"], tc["input"])
                    parallel_calls = [
                        {"id": tc["id"], "name": tc["name"], "input": tc["input"]} for tc in tcs
                    ]
                    results = self.registry.execute_parallel(parallel_calls)
                    for tc, res_item in zip(tcs, results):
                        raw_str = (
                            res_item["content"]
                            if isinstance(res_item, dict) and "content" in res_item
                            else compact_json_dumps(res_item)
                        )
                        oai.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "content": compact_tool_result_for_insert(
                                    raw_str, tool_name=tc["name"]
                                ),
                            }
                        )
                else:
                    for tc in tcs:
                        _print_tool_call(tc["name"], tc["input"])
                        result = self.registry.execute(tc["name"], tc["input"])
                        oai.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "content": compact_tool_result_for_insert(
                                    result
                                    if isinstance(result, str)
                                    else compact_json_dumps(result),
                                    tool_name=tc["name"],
                                ),
                            }
                        )
            else:
                final = text
                break
        else:
            try:
                final, _ = self._call_round(oai, tools=None, max_tokens=effective_max_tokens)
            except Exception:
                final = "[Agent concluded analysis based on gathered tool data]"

        return final

    def _flatten_messages(self, messages: list[dict]) -> list[dict]:
        flat = []
        for m in messages:
            if m.get("role") == "tool":
                flat.append({"role": "user", "content": f"[Tool Result]: {m.get('content', '')}"})
            elif m.get("role") == "assistant" and m.get("tool_calls"):
                tc_names = [tc["function"]["name"] for tc in m["tool_calls"]]
                flat.append(
                    {
                        "role": "assistant",
                        "content": m.get("content")
                        or f"I analyzed tool outputs for: {', '.join(tc_names)}",
                    }
                )
            else:
                flat.append(m)
        return flat

    def _get_model_candidates(self) -> list[str]:
        return [m.strip() for m in self.model.split(",") if m.strip()] or [self.model]

    @staticmethod
    def _is_auth_error(err_str: str) -> bool:
        return any(
            term in err_str
            for term in (
                "401",
                "invalid api key",
                "invalid_api_key",
                "incorrect api key",
                "unauthorized",
                "authentication",
            )
        )

    def _quarantine_auth_failed_key(
        self, client_idx: int, current_model: str, err_str: str, *, cooldown_seconds: float = 3600.0
    ) -> None:
        self._mark_key_cooldown(client_idx, cooldown_seconds=cooldown_seconds)
        try:
            from engine.telemetry import EVENT_LLM_COOLDOWN, record_event

            record_event(
                event_type=EVENT_LLM_COOLDOWN,
                component="openai_provider",
                action_taken=(
                    f"Quarantined auth-failed API key #{client_idx + 1} for {cooldown_seconds:.0f}s"
                ),
                reason=err_str[:120],
                details={
                    "model": current_model,
                    "base_url": self._base_url,
                    "key_index": client_idx,
                    "cooldown_seconds": cooldown_seconds,
                },
                severity="INFO" if self.is_pool_available() else "WARNING",
                priority="P3",
            )
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

    @staticmethod
    def _effective_max_tokens(model_name: str, max_tokens: int | None) -> int | None:
        if max_tokens is None:
            return None
        low = (model_name or "").lower()
        if any(tag in low for tag in ("gpt-oss", "o1", "o3", "o4-mini", "deepseek-r1")):
            # Reasoning models consume internal CoT tokens before emitting JSON; cap floor at <= 1.5k budget
            return max(int(max_tokens), 1500)
        return max_tokens

    def _classify_round_error(
        self, err: Exception, client_idx: int, current_model: str, *, streaming: bool = False
    ) -> str:
        """Record cooldown/failover telemetry and return disposition: 'retry_key', 'next_model', or 'flatten'."""
        err_str = str(err).lower()
        failover_severity = "WARNING" if streaming else "INFO"

        if any(
            s in err_str
            for s in (
                "413",
                "request too large",
                "payload too large",
                "context length",
                "maximum context length",
                "input tokens per minute",
                "itpm",
                "on tokens per minute (tpm): limit",
            )
        ):
            try:
                from engine.telemetry import EVENT_LLM_FAILOVER, record_event

                kw = {"severity": failover_severity}
                if not streaming:
                    kw["priority"] = "P3"
                record_event(
                    event_type=EVENT_LLM_FAILOVER,
                    component="openai_provider",
                    action_taken=f"Context ceiling/TPM exceeded for {current_model}; failing over to next candidate model",
                    reason=err_str[:120],
                    details={"failed_model": current_model, "base_url": self._base_url},
                    **kw,
                )
            except Exception as e_suppressed:
                logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")
            return "next_model"

        if self._is_auth_error(err_str):
            self._quarantine_auth_failed_key(
                client_idx, current_model, err_str, cooldown_seconds=3600.0
            )
            return "retry_key" if self.is_pool_available() else "next_model"

        if any(
            r in err_str
            for r in (
                "rate_limit",
                "resource_exhausted",
                "429",
                "503",
                "tokens per minute",
                "tpm",
                "quota",
            )
        ):
            cooldown_sec = self._parse_retry_after(err_str, default=6.0)
            self._mark_key_cooldown(client_idx, cooldown_seconds=cooldown_sec)
            try:
                from engine.telemetry import EVENT_LLM_COOLDOWN, record_event

                record_event(
                    event_type=EVENT_LLM_COOLDOWN,
                    component="openai_provider",
                    action_taken=f"Marked API key #{client_idx + 1} on {cooldown_sec:.1f}s cooldown",
                    reason=err_str[:120],
                    details={
                        "model": current_model,
                        "key_index": client_idx,
                        "cooldown_seconds": cooldown_sec,
                    },
                    severity="INFO" if self.is_pool_available() else "WARNING",
                )
            except Exception as e_suppressed:
                logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")
            return "retry_key" if self.is_pool_available() else "next_model"

        if any(
            m_err in err_str
            for m_err in (
                "model_not_found",
                "does not exist",
                "do not have access",
                "not found",
                "404",
            )
        ):
            try:
                from engine.telemetry import EVENT_LLM_FAILOVER, record_event

                kw = {"severity": failover_severity}
                if not streaming:
                    kw["priority"] = "P3"
                record_event(
                    event_type=EVENT_LLM_FAILOVER,
                    component="openai_provider",
                    action_taken=f"Failing over from {current_model} to next candidate model",
                    reason=err_str[:120],
                    details={"failed_model": current_model, "base_url": self._base_url},
                    **kw,
                )
            except Exception as e_suppressed:
                logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")
            return "next_model"

        if any(
            c in err_str
            for c in (
                "single tool-call",
                "tool_call",
                "parallel tool",
                "tools at once",
                "not supported",
            )
        ):
            return "flatten"

        return "next_model"

    def _call_round(
        self,
        messages,
        tools,
        max_tokens: int | None = None,
        response_schema: Any = None,
        service_tier: str | None = None,
        prompt_cache_key: str | None = None,
    ):
        candidates = self._get_model_candidates()
        is_openrouter = "openrouter.ai" in (self._base_url or "").lower()
        last_exc = None

        if not self.is_pool_available():
            wait_sec = max(1.0, self._earliest_resume() - time.time())
            raise RuntimeError(
                f"Rate limit cooldown active across all pooled API keys. Resumes in {wait_sec:.1f}s"
            )

        chunk_size = 3 if is_openrouter else 1
        for i in range(0, len(candidates), chunk_size):
            if not self.is_pool_available():
                break
            chunk = candidates[i : i + chunk_size]
            current_model = chunk[0]
            extra_body = {"models": chunk} if (is_openrouter and len(chunk) > 1) else None

            key_attempts = max(1, len(self._clients))
            for _ in range(key_attempts):
                rem_budget = CascadingLLMProvider._remaining_llm_budget()
                if rem_budget is not None and rem_budget <= 0.4:
                    raise TimeoutError("LLM deadline budget exhausted before OpenAI request")
                req_timeout = (
                    min(25.0, max(1.5, rem_budget - 0.4)) if rem_budget is not None else 25.0
                )
                client_idx, client = self._get_active_client()
                try:
                    eff_tokens = self._effective_max_tokens(current_model, max_tokens)
                    kwargs = {
                        "model": current_model,
                        "messages": trim_messages_for_round(messages),
                        "tools": tools if tools else None,
                        "timeout": req_timeout,
                    }
                    is_openai_host = apply_openai_host_opts(
                        kwargs, self._base_url, service_tier, prompt_cache_key
                    )
                    if eff_tokens is not None:
                        kwargs["max_tokens"] = eff_tokens
                    if (
                        response_schema is not None
                        and not tools
                        and hasattr(response_schema, "model_json_schema")
                        and is_openai_host
                    ):
                        kwargs["response_format"] = {
                            "type": "json_schema",
                            "json_schema": {
                                "name": getattr(response_schema, "__name__", "ResponseSchema"),
                                "schema": response_schema.model_json_schema(),
                            },
                        }
                    if extra_body:
                        kwargs["extra_body"] = extra_body
                    self._pace_request()
                    r = client.chat.completions.create(**kwargs)
                    record_prompt_cache_telemetry(
                        "openai",
                        current_model,
                        r,
                        service_tier=service_tier or "standard",
                    )
                    choice = r.choices[0]
                    if getattr(choice, "finish_reason", None) == "length":
                        logger.warning(
                            "[LLM Truncation Guard] Model %s reached max_tokens=%s ceiling; response was cut off",
                            current_model,
                            max_tokens,
                        )
                    msg = choice.message
                    tcs = []
                    if msg.tool_calls:
                        for tc in msg.tool_calls:
                            try:
                                args = json.loads(tc.function.arguments)
                            except json.JSONDecodeError:
                                args = {}
                            tcs.append({"id": tc.id, "name": tc.function.name, "input": args})
                    if (
                        getattr(choice, "finish_reason", None) == "length"
                        and not (msg.content or "").strip()
                        and not tcs
                    ):
                        last_exc = RuntimeError(
                            f"Reasoning/output token exhaustion on {current_model} (empty content at finish_reason=length)"
                        )
                        break
                    return msg.content or "", tcs
                except Exception as e:
                    disp = self._classify_round_error(e, client_idx, current_model, streaming=False)
                    if disp == "retry_key":
                        continue
                    if disp == "flatten":
                        try:
                            flat = self._flatten_messages(messages)
                            eff_tokens = self._effective_max_tokens(current_model, max_tokens)
                            kwargs = {"model": current_model, "messages": flat}
                            if eff_tokens is not None:
                                kwargs["max_tokens"] = eff_tokens
                            if extra_body:
                                kwargs["extra_body"] = extra_body
                            r = _retry_api_call(client.chat.completions.create, **kwargs)
                            msg = r.choices[0].message
                            tcs = []
                            if msg.tool_calls:
                                for tc in msg.tool_calls:
                                    try:
                                        args = json.loads(tc.function.arguments)
                                    except json.JSONDecodeError:
                                        args = {}
                                    tcs.append(
                                        {"id": tc.id, "name": tc.function.name, "input": args}
                                    )
                            return msg.content or "", tcs
                        except Exception as e2:
                            last_exc = e2
                            continue
                    last_exc = e
                    break

        if last_exc:
            raise last_exc
        return "", []

    def _stream_round(
        self,
        messages,
        tools,
        max_tokens: int | None = None,
        service_tier: str | None = None,
        prompt_cache_key: str | None = None,
    ):
        candidates = self._get_model_candidates()
        is_openrouter = "openrouter.ai" in (self._base_url or "").lower()
        last_exc = None

        if not self.is_pool_available():
            wait_sec = max(1.0, self._earliest_resume() - time.time())
            raise RuntimeError(
                f"Rate limit cooldown active across all pooled API keys. Resumes in {wait_sec:.1f}s"
            )

        chunk_size = 3 if is_openrouter else 1
        for i in range(0, len(candidates), chunk_size):
            if not self.is_pool_available():
                break
            chunk = candidates[i : i + chunk_size]
            current_model = chunk[0]
            extra_body = {"models": chunk} if (is_openrouter and len(chunk) > 1) else None

            key_attempts = max(1, len(self._clients))
            for _ in range(key_attempts):
                rem_budget = CascadingLLMProvider._remaining_llm_budget()
                if rem_budget is not None and rem_budget <= 0.4:
                    raise TimeoutError("LLM deadline budget exhausted before OpenAI stream request")
                req_timeout = (
                    min(25.0, max(1.5, rem_budget - 0.4)) if rem_budget is not None else 25.0
                )
                client_idx, client = self._get_active_client()
                try:
                    eff_tokens = self._effective_max_tokens(current_model, max_tokens)
                    kwargs = {
                        "model": current_model,
                        "messages": trim_messages_for_round(messages),
                        "tools": tools if tools else None,
                        "stream": True,
                        "timeout": req_timeout,
                    }
                    base_lower = (self._base_url or "").lower()
                    apply_openai_host_opts(kwargs, self._base_url, service_tier, prompt_cache_key)
                    if not base_lower or any(
                        host in base_lower
                        for host in (
                            "api.openai.com",
                            "api.groq.com",
                            "openrouter.ai",
                            "api.deepseek.com",
                            "integrate.api.nvidia.com",
                        )
                    ):
                        kwargs["stream_options"] = {"include_usage": True}
                    if eff_tokens is not None:
                        kwargs["max_tokens"] = eff_tokens
                    if extra_body:
                        kwargs["extra_body"] = extra_body
                    self._pace_request()
                    stream = client.chat.completions.create(**kwargs)
                    text = ""
                    tc_acc: dict[int, dict] = {}
                    finish_reason = None
                    usage_holder = None
                    for chunk_item in stream:
                        if getattr(chunk_item, "usage", None) is not None:
                            usage_holder = chunk_item
                        if not chunk_item.choices:
                            continue
                        fr = getattr(chunk_item.choices[0], "finish_reason", None)
                        if fr:
                            finish_reason = fr
                        delta = chunk_item.choices[0].delta
                        if delta.content:
                            text += delta.content
                            console.print(delta.content, end="", markup=False, highlight=False)
                        if delta.tool_calls:
                            for d in delta.tool_calls:
                                idx = d.index
                                if idx not in tc_acc:
                                    tc_acc[idx] = {"id": "", "name": "", "args": ""}
                                if d.id:
                                    tc_acc[idx]["id"] += d.id
                                if d.function:
                                    if d.function.name:
                                        tc_acc[idx]["name"] += d.function.name
                                    if d.function.arguments:
                                        tc_acc[idx]["args"] += d.function.arguments
                    if finish_reason == "length":
                        logger.warning(
                            "[LLM Truncation Guard] Streaming model %s reached max_tokens=%s ceiling; response was cut off",
                            current_model,
                            max_tokens,
                        )
                    if text:
                        console.print()

                    tcs = []
                    for idx in sorted(tc_acc):
                        tc = tc_acc[idx]
                        try:
                            args = json.loads(tc["args"]) if tc["args"] else {}
                        except json.JSONDecodeError:
                            args = {}
                        tcs.append({"id": tc["id"], "name": tc["name"], "input": args})
                    if finish_reason == "length" and not (text or "").strip() and not tcs:
                        last_exc = RuntimeError(
                            f"Reasoning/output token exhaustion on streaming {current_model} (empty content at finish_reason=length)"
                        )
                        break
                    if usage_holder is not None:
                        record_prompt_cache_telemetry(
                            "openai",
                            current_model,
                            usage_holder,
                            service_tier=service_tier or "standard",
                        )
                    return text, tcs
                except Exception as e:
                    disp = self._classify_round_error(e, client_idx, current_model, streaming=True)
                    if disp == "retry_key":
                        continue
                    if disp == "flatten":
                        try:
                            flat = self._flatten_messages(messages)
                            kwargs = {"model": current_model, "messages": flat, "stream": True}
                            if extra_body:
                                kwargs["extra_body"] = extra_body
                            stream = _retry_api_call(client.chat.completions.create, **kwargs)
                            text = ""
                            tc_acc = {}
                            for chunk_item in stream:
                                if not chunk_item.choices:
                                    continue
                                delta = chunk_item.choices[0].delta
                                if delta.content:
                                    text += delta.content
                                    console.print(
                                        delta.content, end="", markup=False, highlight=False
                                    )
                                if delta.tool_calls:
                                    for d in delta.tool_calls:
                                        idx = d.index
                                        if idx not in tc_acc:
                                            tc_acc[idx] = {"id": "", "name": "", "args": ""}
                                        if d.id:
                                            tc_acc[idx]["id"] += d.id
                                        if d.function:
                                            if d.function.name:
                                                tc_acc[idx]["name"] += d.function.name
                                            if d.function.arguments:
                                                tc_acc[idx]["args"] += d.function.arguments
                            if text:
                                console.print()
                            tcs = []
                            for idx in sorted(tc_acc):
                                tc = tc_acc[idx]
                                try:
                                    args = json.loads(tc["args"]) if tc["args"] else {}
                                except json.JSONDecodeError:
                                    args = {}
                                tcs.append({"id": tc["id"], "name": tc["name"], "input": args})
                            return text, tcs
                        except Exception as e2:
                            last_exc = e2
                            continue
                    last_exc = e
                    break

        if last_exc:
            raise last_exc
        return "", []
