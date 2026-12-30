"""
agent/providers_gemini.py
─────────────────────────
Google Gemini (AI Studio API key pool) and Vertex AI providers via `google-genai` SDK.
Extracted from agent/core.py.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from agent.llm_policy import normalize_gemini_config_kwargs
from agent.providers_base import (
    GEMINI_DEFAULT_MODEL,
    MAX_TOOL_ROUNDS,
    LLMProvider,
    _print_tool_call,
    _retry_api_call,
    console,
)
from agent.token_efficiency import (
    compact_json_dumps,
    compact_tool_result_for_insert,
    estimate_messages_tokens,
    record_prompt_cache_telemetry,
    resolve_scoped_tools,
)
from agent.tools import ToolRegistry
from config.credentials import _is_placeholder, get_credential

logger = logging.getLogger(__name__)


_cached_gemini_models: list[str] = []
_cached_gemini_models_time: float = 0.0
_GEMINI_MODELS_CACHE_TTL = 3600.0 * 6  # 6-hour in-memory cache


def discover_available_gemini_models(api_key: str | None = None) -> list[str]:
    """
    Dynamically discover active Gemini models from Google's live Generative Language API.
    Caches results for 6 hours so overhead is negligible.
    Prioritizes active modern flash / fast models:
      1. gemini-3.5-flash-lite, gemini-flash-lite-latest, gemini-3.8-flash
      2. Other discovered active flash models (gemini-3.1-flash-lite retires 7 May 2027)
    Falls back gracefully to modern defaults if offline or isolated.
    """
    global _cached_gemini_models, _cached_gemini_models_time
    now = time.time()
    if _cached_gemini_models and (now - _cached_gemini_models_time) < _GEMINI_MODELS_CACHE_TTL:
        return list(_cached_gemini_models)

    raw_key = (
        api_key or os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")
    )
    key = raw_key.split(",")[0].strip() if raw_key else ""
    if not key or _is_placeholder(key):
        return ["gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.8-flash"]

    try:
        from google import genai

        client = genai.Client(api_key=key)
        discovered = []
        for m in client.models.list():
            actions = getattr(m, "supported_actions", []) or []
            if "generateContent" in actions:
                name = m.name.replace("models/", "").strip()
                discovered.append(name)

        if discovered:
            preferred_order = [
                "gemini-3.5-flash-lite",
                "gemini-flash-lite-latest",
                "gemini-3.8-flash",
                "gemini-3.1-flash-lite",
            ]
            ranked = [p for p in preferred_order if p in discovered]
            for d in discovered:
                if "flash" in d and d not in ranked and "tts" not in d and "image" not in d:
                    ranked.append(d)
            if ranked:
                _cached_gemini_models = ranked
                _cached_gemini_models_time = now
                logger.info(
                    f"[GeminiProvider] Dynamically discovered {len(ranked)} active Gemini models: {ranked[:4]}"
                )
                return list(ranked)
    except Exception as e:
        logger.debug(f"[GeminiProvider] Dynamic model discovery failed: {e}; using modern defaults")

    fallback = [
        "gemini-3.5-flash-lite",
        "gemini-flash-lite-latest",
        "gemini-3.8-flash",
        "gemini-3.1-flash-lite",
    ]
    _cached_gemini_models = fallback
    _cached_gemini_models_time = now
    return list(fallback)


class GeminiProvider(LLMProvider):
    """
    Google Gemini via `google-genai` SDK (unified GenAI SDK).

    Access modes:
      - Free / paid API key from Google AI Studio (aistudio.google.com)
      - GEMINI_API_KEY in .env (supports multiple comma-separated keys for pool rotation)

    Models: gemini-3.8-flash, gemini-3.5-flash-lite, dynamically evaluated from live API.

    Tool calling: uses Gemini's native function calling protocol.

    Set AI_PROVIDER=gemini in .env
    """

    def __init__(self, model: str, registry: ToolRegistry, system_prompt: str) -> None:
        resolved = (
            model
            or os.environ.get("GEMINI_MODEL")
            or os.environ.get("AI_MODEL")
            or GEMINI_DEFAULT_MODEL
        )
        super().__init__(resolved, registry, system_prompt)
        try:
            from google import genai
            from google.genai import types as genai_types
            import re

            self._genai = genai
            self._genai_types = genai_types
            raw_keys = (
                os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GEMINI_API_KEYS")
                or os.environ.get("GOOGLE_API_KEY")
                or get_credential(
                    "GEMINI_API_KEY", "Google Gemini API Key", secret=True, required=False
                )
                or ""
            )
            # Parse comma-, semicolon-, or newline-separated key pool
            self._api_keys = [k.strip() for k in re.split(r"[,;\n\r]+", raw_keys) if k.strip()]
            if not self._api_keys:
                raise RuntimeError(
                    "GEMINI_API_KEY not set.\n"
                    "Get a free key at: https://aistudio.google.com/apikey\n"
                    "Then run: credentials set GEMINI_API_KEY"
                )

            # Bound client HTTP timeout to 10s (10000ms) to ensure stalled network calls
            # don't exhaust deadline worker slots indefinitely
            http_opts = {"timeout": 10000}
            self._clients = [
                genai.Client(api_key=k, http_options=http_opts) for k in self._api_keys
            ]
            self._client_idx = 0
            self._client_cooldowns: dict[int, float] = {}
            self._pool_lock = threading.Lock()
            self._tools_schema = self._build_gemini_tools()
            self._last_call_time: float = 0.0
            self._min_interval: float = 0.5  # 500ms spacing between outbound calls
        except ImportError:
            raise RuntimeError(
                "google-genai package not installed.\n"
                "Run: pip install google-genai\n"
                "Or switch provider: provider anthropic"
            )

    @property
    def provider_name(self) -> str:
        key_count = len(self._api_keys) if hasattr(self, "_api_keys") else 1
        pool_str = f" ({key_count} keys pooled)" if key_count > 1 else ""
        return f"Google Gemini / {self.model or GEMINI_DEFAULT_MODEL}{pool_str}"

    def is_pool_available(self) -> bool:
        """Return True if at least one API client in the pool is not currently in cooldown."""
        now = time.time()
        with self._pool_lock:
            if not self._clients:
                return False
            return any(now >= self._client_cooldowns.get(i, 0.0) for i in range(len(self._clients)))

    def _earliest_resume(self) -> float:
        """Return the earliest cooldown expiration timestamp across all pooled clients."""
        with self._pool_lock:
            return min(self._client_cooldowns.values()) if self._client_cooldowns else time.time()

    def _get_active_client(self) -> tuple[int, Any]:
        """Return (key_index, Client) using round-robin rotation and skipping rate-limited keys."""
        now = time.time()
        with self._pool_lock:
            n = len(self._clients)
            for i in range(n):
                idx = (self._client_idx + i) % n
                cooldown_until = self._client_cooldowns.get(idx, 0.0)
                if now >= cooldown_until:
                    self._client_idx = (idx + 1) % n
                    return idx, self._clients[idx]

            # If all keys are in cooldown, select the one with earliest expiration
            earliest_idx = (
                min(self._client_cooldowns, key=self._client_cooldowns.get)
                if self._client_cooldowns
                else 0
            )
            return earliest_idx, self._clients[earliest_idx]

    def _pace_request(self) -> None:
        """Reserve next Gemini pacing slot under lock and sleep OUTSIDE lock."""
        sleep_sec = 0.0
        with self._pool_lock:
            now = time.time()
            next_slot = max(now, self._last_call_time + self._min_interval)
            sleep_sec = max(0.0, next_slot - now)
            self._last_call_time = next_slot
        if sleep_sec > 0.0:
            time.sleep(sleep_sec)

    def _parse_retry_after(self, err_str: str, default: float = 8.0) -> float:
        """Extract exact reset duration from Gemini rate-limit response."""
        import re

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
                    return max(1.0, min(val + 0.5, 30.0))
            except ValueError as e_suppressed:
                logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

        if any(term in err_str for term in ("daily", "per day", "rpd", "quota exceeded")):
            return 60.0

        return default

    def _mark_key_cooldown(self, key_idx: int, cooldown_seconds: float = 8.0) -> None:
        """Mark a specific key index as temporarily in cooldown."""
        with self._pool_lock:
            self._client_cooldowns[key_idx] = time.time() + cooldown_seconds

    def _build_gemini_tools(self, include: list[str] | set[str] | None = None) -> list:
        """Convert ToolRegistry to Gemini FunctionDeclaration format."""
        try:
            types = self._genai_types
            declarations = []
            for t in self.registry.anthropic_schema(include=include):
                params = t.get("input_schema", {})
                declarations.append(
                    types.FunctionDeclaration(
                        name=t["name"],
                        description=t["description"],
                        parameters=params,
                    )
                )
            return [types.Tool(function_declarations=declarations)] if declarations else []
        except Exception:
            return []

    def chat(
        self,
        messages: list[dict],
        stream: bool = True,
        enable_tools: bool = True,
        tool_names: list[str] | set[str] | None = None,
        max_tokens: int | None = None,
        **kwargs,
    ) -> str:
        """Agentic loop using Gemini's function calling with dynamic key rotation and fallback."""
        types = self._genai_types
        effective_max_tokens = max_tokens or kwargs.get("max_tokens")

        # Build chat config with tools (optionally filtered) and system instruction
        scoped_gemini_tools = resolve_scoped_tools(enable_tools, tool_names)
        active_tools = self._build_gemini_tools(include=scoped_gemini_tools) if enable_tools else []
        custom_system = kwargs.get("system_prompt")
        if not custom_system and messages:
            sys_msgs = [m.get("content") for m in messages if m.get("role") == "system"]
            if sys_msgs:
                custom_system = sys_msgs[0]
        sys_inst = custom_system or self.system_prompt

        config_kwargs = {
            "system_instruction": sys_inst,
            "tools": active_tools or None,
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
        }
        if effective_max_tokens is not None:
            config_kwargs["max_output_tokens"] = effective_max_tokens
        thinking_budget = (
            kwargs["thinking_budget"]
            if kwargs.get("thinking_budget") is not None
            else os.environ.get("GEMINI_THINKING_BUDGET")
        )
        thinking_level = (
            kwargs["thinking_level"]
            if kwargs.get("thinking_level") is not None
            else os.environ.get("GEMINI_THINKING_LEVEL")
        )
        req_service_tier = kwargs.get("service_tier")
        req_cache_mode = kwargs.get("cache_mode")
        est_prompt_tokens = (len(sys_inst or "") // 4) + estimate_messages_tokens(messages)
        if kwargs.get("response_mime_type"):
            config_kwargs["response_mime_type"] = kwargs.get("response_mime_type")
        if kwargs.get("response_schema"):
            config_kwargs["response_schema"] = kwargs.get("response_schema")
        if kwargs.get("temperature") is not None:
            config_kwargs["temperature"] = kwargs.get("temperature")

        # Convert history to Gemini format (filtering out system messages handled via system_instruction)
        non_system_msgs = [m for m in messages if m.get("role") != "system"]
        gemini_history = (
            self._to_gemini_history(non_system_msgs[:-1]) if len(non_system_msgs) > 1 else []
        )
        last_msg = non_system_msgs[-1]["content"] if non_system_msgs else ""

        active_model_str = self.model or GEMINI_DEFAULT_MODEL
        client_idx, active_client = self._get_active_client()
        chat_session = None

        configured_models = [m.strip() for m in active_model_str.split(",") if m.strip()]
        if configured_models:
            candidate_models = list(configured_models)
        else:
            discovered_live_models = discover_available_gemini_models(
                api_key=self._api_keys[0] if getattr(self, "_api_keys", None) else None
            )
            candidate_models = list(discovered_live_models)
        if not candidate_models:
            candidate_models = [
                "gemini-3.5-flash-lite",
                "gemini-flash-lite-latest",
                "gemini-3.8-flash",
                "gemini-3.1-flash-lite",
            ]
        active_model = candidate_models[0]

        active_service_tier = "standard"

        def _build_model_config(model_name: str):
            nonlocal active_service_tier
            norm_kwargs, meta = normalize_gemini_config_kwargs(
                model_name,
                config_kwargs,
                types,
                thinking_level=thinking_level,
                thinking_budget=thinking_budget,
                service_tier=req_service_tier,
                cache_mode=req_cache_mode,
                est_prompt_tokens=est_prompt_tokens,
                is_single_turn=(not enable_tools and len(non_system_msgs) <= 1),
            )
            if meta.get("service_tier"):
                active_service_tier = str(meta["service_tier"])
            return types.GenerateContentConfig(**norm_kwargs)

        def _create_session(client_obj, model_name):
            return client_obj.chats.create(
                model=model_name,
                config=_build_model_config(model_name),
                history=gemini_history or None,
            )

        for cand in candidate_models:
            try:
                chat_session = _create_session(active_client, cand)
                active_model = cand
                break
            except Exception:
                continue

        if chat_session is None:
            chat_session = _create_session(active_client, active_model)

        final_text = ""

        # Send the last user message
        current_input = last_msg

        for _ in range(MAX_TOOL_ROUNDS):
            try:
                self._pace_request()
                response = _retry_api_call(chat_session.send_message, current_input)
                record_prompt_cache_telemetry(
                    "gemini",
                    active_model,
                    response,
                    service_tier=active_service_tier,
                )
            except Exception as e:
                err_str = str(e).lower()
                is_auth_error = any(
                    term in err_str
                    for term in (
                        "api key not valid",
                        "api_key_invalid",
                        "unauthorized",
                        "invalid api key",
                        "401",
                    )
                )
                is_fallback_candidate = False
                if is_auth_error:
                    if hasattr(self, "_mark_key_cooldown"):
                        self._mark_key_cooldown(client_idx, cooldown_seconds=3600.0)
                    auth_recovered = False
                    if len(self._clients) > 1:
                        for next_idx in range(len(self._clients)):
                            if next_idx == client_idx:
                                continue
                            try:
                                fb_session = _create_session(self._clients[next_idx], active_model)
                                response = fb_session.send_message(current_input)
                                chat_session = fb_session
                                client_idx = next_idx
                                auth_recovered = True
                                break
                            except Exception:
                                if hasattr(self, "_mark_key_cooldown"):
                                    self._mark_key_cooldown(next_idx, cooldown_seconds=3600.0)
                                continue
                    if not auth_recovered:
                        return f"[Gemini error: {e}]"
                else:
                    is_fallback_candidate = any(
                        term in err_str
                        for term in (
                            "resource_exhausted",
                            "quota exceeded",
                            "not found",
                            "404",
                            "not supported",
                            "is not valid",
                            "rate limit",
                            "429",
                            "503",
                            "unavailable",
                            "high demand",
                            "overloaded",
                            "service unavailable",
                            "500",
                            "502",
                            "bad gateway",
                            "temporarily unavailable",
                            "deadline_exceeded",
                            "timed out",
                            "timeout",
                        )
                    )
                if is_fallback_candidate:
                    is_model_not_found = any(
                        term in err_str
                        for term in ("not found", "404", "not supported", "is not valid")
                    ) and not any(
                        term in err_str
                        for term in ("429", "rate limit", "quota", "resource_exhausted")
                    )
                    key_recovered = False
                    if not is_model_not_found:
                        cooldown_sec = self._parse_retry_after(err_str, default=8.0)
                        self._mark_key_cooldown(client_idx, cooldown_seconds=cooldown_sec)

                        try:
                            from engine.telemetry import (
                                record_event,
                                EVENT_LLM_COOLDOWN,
                                EVENT_LLM_FAILOVER,
                            )

                            record_event(
                                event_type=EVENT_LLM_COOLDOWN,
                                component="gemini_provider",
                                action_taken=f"Marked API key #{client_idx + 1} on {cooldown_sec:.1f}s cooldown",
                                reason=err_str[:120],
                                details={
                                    "model": active_model,
                                    "key_index": client_idx,
                                    "cooldown_seconds": cooldown_sec,
                                },
                                severity="INFO" if self.is_pool_available() else "WARNING",
                            )
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[agent.core] Non-fatal exception suppressed: {e_suppressed}"
                            )

                        # 1. Try other keys in the pool first for the current model
                        if len(self._clients) > 1:
                            for next_idx in range(len(self._clients)):
                                if next_idx == client_idx:
                                    continue
                                try:
                                    fb_session = _create_session(
                                        self._clients[next_idx], active_model
                                    )
                                    response = fb_session.send_message(current_input)
                                    chat_session = fb_session
                                    client_idx = next_idx
                                    key_recovered = True
                                    try:
                                        from engine.telemetry import (
                                            record_event,
                                            EVENT_LLM_FAILOVER,
                                        )

                                        record_event(
                                            event_type=EVENT_LLM_FAILOVER,
                                            component="gemini_provider",
                                            action_taken=f"Rotated to API key #{next_idx + 1} for {active_model}",
                                            reason="Active key throttled or rate-limited",
                                            details={
                                                "new_key_index": next_idx,
                                                "model": active_model,
                                            },
                                            severity="INFO",
                                        )
                                    except Exception as e_suppressed:
                                        logger.debug(
                                            f"[agent.core] Non-fatal exception suppressed: {e_suppressed}"
                                        )
                                    break
                                except Exception:
                                    self._mark_key_cooldown(next_idx, cooldown_seconds=cooldown_sec)
                                    continue

                    if key_recovered:
                        pass
                    else:
                        # 2. Try fallback models across all pooled keys
                        fallback_models = [m for m in candidate_models if m != active_model]
                        model_recovered = False
                        for fb_model in fallback_models:
                            for c_idx, client_cand in enumerate(self._clients):
                                try:
                                    fb_session = _create_session(client_cand, fb_model)
                                    response = fb_session.send_message(current_input)
                                    chat_session = fb_session
                                    active_model = fb_model
                                    client_idx = c_idx
                                    model_recovered = True
                                    try:
                                        from engine.telemetry import (
                                            record_event,
                                            EVENT_LLM_FAILOVER,
                                        )

                                        record_event(
                                            event_type=EVENT_LLM_FAILOVER,
                                            component="gemini_provider",
                                            action_taken=f"Failover to fallback model {fb_model} (key #{c_idx + 1})",
                                            reason="Primary model throttled or high demand",
                                            details={
                                                "fallback_model": fb_model,
                                                "key_index": c_idx,
                                            },
                                            severity="INFO",
                                            priority="P3",
                                        )
                                    except Exception as e_suppressed:
                                        logger.debug(
                                            f"[agent.core] Non-fatal exception suppressed: {e_suppressed}"
                                        )
                                    break
                                except Exception:
                                    continue
                            if model_recovered:
                                break
                        if not model_recovered:
                            return f"[Gemini error: {e}]"
                else:
                    return f"[Gemini error: {e}]"

            # Check for function calls
            tool_calls = []
            text_parts = []

            if (
                not response.candidates
                or not response.candidates[0].content
                or not response.candidates[0].content.parts
            ):
                return "[Gemini returned empty response]"

            for part in response.candidates[0].content.parts:
                if part.function_call:
                    fc = part.function_call
                    tool_calls.append(
                        {
                            "name": fc.name,
                            "input": dict(fc.args) if fc.args else {},
                        }
                    )
                elif part.text:
                    text_parts.append(part.text)

            text = "".join(text_parts)

            if tool_calls:
                if text:
                    console.print(text, highlight=False)

                # Execute tools cleanly (parallel when multiple independent calls exist)
                fn_responses = []
                if len(tool_calls) > 1 and hasattr(self.registry, "execute_parallel"):
                    for tc in tool_calls:
                        _print_tool_call(tc["name"], tc["input"])
                    parallel_calls = [
                        {
                            "id": f"gemini_{idx}_{tc['name']}",
                            "name": tc["name"],
                            "input": tc["input"],
                        }
                        for idx, tc in enumerate(tool_calls)
                    ]
                    results = self.registry.execute_parallel(parallel_calls)
                    for tc, res_item in zip(tool_calls, results):
                        raw_res = (
                            res_item["content"]
                            if isinstance(res_item, dict) and "content" in res_item
                            else res_item
                        )
                        compacted = compact_tool_result_for_insert(raw_res, tool_name=tc["name"])
                        fn_responses.append(
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name=tc["name"],
                                    response={"result": compacted},
                                )
                            )
                        )
                else:
                    for tc in tool_calls:
                        _print_tool_call(tc["name"], tc["input"])
                        result = self.registry.execute(tc["name"], tc["input"])
                        compacted = compact_tool_result_for_insert(
                            result if isinstance(result, str) else compact_json_dumps(result),
                            tool_name=tc["name"],
                        )
                        fn_responses.append(
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name=tc["name"],
                                    response={"result": compacted},
                                )
                            )
                        )

                # Next iteration feeds function responses
                current_input = fn_responses

            else:
                # Final text response
                final_text = text
                if stream:
                    console.print(final_text, highlight=False)
                break
        else:
            final_text = "[Agent hit tool-round limit]"

        return final_text

    @staticmethod
    def _to_gemini_history(messages: list[dict]) -> list:
        """Convert our message format to Gemini history format."""
        history = []
        for msg in messages:
            if msg.get("role") == "system":
                continue
            role = "user" if msg["role"] == "user" else "model"
            content = msg["content"] if isinstance(msg["content"], str) else str(msg["content"])
            history.append({"role": role, "parts": [{"text": content}]})
        return history


# ── Gemini Vertex AI provider (subscription / GCP) ────────────


class GeminiVertexProvider(GeminiProvider):
    """
    Google Gemini via Vertex AI using the unified ``google-genai`` SDK
    (``genai.Client(vertexai=True, project=..., location=...)`` — zero deprecated ``vertexai`` SDK).
    """

    def __init__(self, model: str, registry: ToolRegistry, system_prompt: str) -> None:
        resolved = (
            model
            or os.environ.get("GEMINI_MODEL")
            or os.environ.get("AI_MODEL")
            or GEMINI_DEFAULT_MODEL
        )
        LLMProvider.__init__(self, resolved, registry, system_prompt)
        self._project = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
        self._location = os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1")
        if not self._project:
            raise RuntimeError(
                "GOOGLE_CLOUD_PROJECT not set.\n"
                "Run: gcloud config set project <PROJECT_ID>\n"
                "and add GOOGLE_CLOUD_PROJECT=<id> to .env"
            )
        try:
            from google import genai
            from google.genai import types as genai_types

            self._genai = genai
            self._genai_types = genai_types
            self._api_keys = ["vertex-adc"]
            self._clients = [
                genai.Client(
                    vertexai=True,
                    project=self._project,
                    location=self._location,
                    http_options={"timeout": 10000},
                )
            ]
            self._client_idx = 0
            self._client_cooldowns: dict[int, float] = {}
            self._pool_lock = threading.Lock()
            self._tools_schema = self._build_gemini_tools()
            self._last_call_time: float = 0.0
            self._min_interval: float = 0.25
        except ImportError:
            raise RuntimeError("google-genai package not installed.\nRun: pip install google-genai")

    @property
    def provider_name(self) -> str:
        return f"Google Vertex AI (google-genai) / {self.model or GEMINI_DEFAULT_MODEL} ({self._project})"
