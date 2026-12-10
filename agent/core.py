"""
agent/core.py
─────────────
TradingAgent — the AI guidance brain of the platform.

Supports multiple LLM providers and access modes:

  ┌─────────────────────────┬──────────────────────────────────────────────────────┐
  │ Provider                │ Access Method                                        │
  ├─────────────────────────┼──────────────────────────────────────────────────────┤
  │ anthropic               │ ANTHROPIC_API_KEY (API key / Claude Max API access)  │
  │ openai                  │ OPENAI_API_KEY   (API key)                           │
  │ gemini                  │ GEMINI_API_KEY   (Google AI Studio key, free tier)   │
  │ claude_subscription     │ `claude` CLI tool (Claude Pro/Max browser sub)       │
  │ openai_subscription     │ OPENAI_SESSION_TOKEN (ChatGPT Plus, unofficial)      │
  │ gemini_subscription     │ Vertex AI + Application Default Credentials (GCP)    │
  └─────────────────────────┴──────────────────────────────────────────────────────┘

Notes on subscriptions vs API keys:

  ANTHROPIC (Claude):
    • Claude API key → use `anthropic` provider  (ANTHROPIC_API_KEY)
    • Claude Pro/Max subscription, no key → use `claude_subscription`
      Delegates to the `claude` CLI binary (Claude Code) which auths via browser.
      Install: npm install -g @anthropic-ai/claude-code  then `claude login`
    • Claude Max with API access → still use `anthropic` (Max plan includes API quota)

  OPENAI (GPT):
    • OpenAI API key → use `openai` provider  (OPENAI_API_KEY)
    • ChatGPT Plus/Team subscription → use `openai_subscription`
      Uses browser session token (unofficial, may break; for personal use only)
      Get token: chatgpt.com → DevTools → Application → Cookies → __Secure-next-auth.session-token
    • Note: ChatGPT subscription does NOT include API credits (billed separately)

  GOOGLE (Gemini):
    • Google AI Studio key → use `gemini` provider  (GEMINI_API_KEY)
      Free at aistudio.google.com — supports Gemini 3.7 Flash, 3.5 Flash, etc.
    • Gemini Advanced (Google One) or Google Workspace → use `gemini_subscription`
      Uses Vertex AI with Application Default Credentials (gcloud auth login)
      Requires a GCP project: gcloud config set project <PROJECT_ID>
    • Note: Gemini Advanced UI subscription ≠ Vertex AI access automatically;
      Workspace/Enterprise Google customers get Vertex AI by default.

Provider selected via AI_PROVIDER env var or runtime argument.
Model selected via AI_MODEL env var or runtime argument.

The agent runs a tool-calling agentic loop:
  1. Send user message + history to LLM
  2. LLM returns tool calls → execute each via ToolRegistry
  3. Send tool results back to LLM
  4. Repeat until LLM returns final text (no more tool calls)
  5. Stream the final response to terminal
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from typing import Any

logger = logging.getLogger(__name__)

# Fix Windows charmap / cp1252 codec errors for unicode console prints
if sys.platform == "win32":
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

from rich.console import Console
from dotenv import load_dotenv

from agent.prompts import build_system_prompt
from agent.token_efficiency import (
    mask_stale_tool_observations,
    record_prompt_cache_telemetry,
    resolve_scoped_tools,
)
from agent.tools import build_registry, ToolRegistry
from config.credentials import get_credential, load_all, _is_placeholder

# Ensure .env and OS keychain credentials are fully loaded
if not os.environ.get("CHANAKYA_TESTING"):
    load_dotenv()
    load_all()

console = Console(legacy_windows=False)


# ── Constants ──────────────────────────────────────────────────

ANTHROPIC_DEFAULT_MODEL = "claude-sonnet-4-7"
OPENAI_DEFAULT_MODEL = "gpt-4o"
GEMINI_DEFAULT_MODEL = (
    "gemini-3.6-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-flash-lite-latest"
)
OLLAMA_DEFAULT_MODEL = "llama3.3"
NVIDIA_DEFAULT_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b,nvidia/nemotron-3.5-lightning-30b-a3b,nvidia/nemotron-3.5-bolt-e4b"
GROQ_DEFAULT_MODEL = "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b"

# Core market tools for rate-constrained cloud inference endpoints (e.g. Groq 7k TPM ceiling)
GROQ_CORE_TOOLS: set[str] = {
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

DEEPSEEK_DEFAULT_MODEL = "deepseek-chat"
OPENROUTER_DEFAULT_MODEL = "nvidia/nemotron-3.5-super-vl:free,nvidia/nemotron-3.5-lightning:free,nvidia/nemotron-3-ultra-550b-a55b:free,google/gemma-4-31b-it:free"
CEREBRAS_DEFAULT_MODEL = "gpt-oss-120b,qwen-3.8-27b"
SAMBANOVA_DEFAULT_MODEL = "gpt-oss-120b,gemma-4-31B-it,GLM-5.3"
GITHUB_DEFAULT_MODEL = "gpt-4o"
DEEPINFRA_DEFAULT_MODEL = "meta-llama/Meta-Llama-3.3-70B-Instruct"
TOGETHER_DEFAULT_MODEL = "meta-llama/Llama-3.3-70B-Instruct-Turbo"
CLOUDFLARE_DEFAULT_MODEL = "@cf/meta/llama-3.3-70b-instruct"

MAX_TOOL_ROUNDS = 10  # agentic loop safety cap


# ── Provider names ─────────────────────────────────────────────

PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_OPENAI = "openai"
PROVIDER_NVIDIA = "nvidia"
PROVIDER_GROQ = "groq"
PROVIDER_DEEPSEEK = "deepseek"
PROVIDER_OPENROUTER = "openrouter"
PROVIDER_CEREBRAS = "cerebras"
PROVIDER_SAMBANOVA = "sambanova"
PROVIDER_GITHUB = "github"
PROVIDER_DEEPINFRA = "deepinfra"
PROVIDER_TOGETHER = "together"
PROVIDER_CLOUDFLARE = "cloudflare"
PROVIDER_GEMINI = "gemini"
PROVIDER_CLAUDE_CLI = "claude_subscription"
PROVIDER_OPENAI_SUB = "openai_subscription"
PROVIDER_GEMINI_SUB = "gemini_subscription"
PROVIDER_OLLAMA = "ollama"

ALL_PROVIDERS = [
    PROVIDER_ANTHROPIC,
    PROVIDER_OPENAI,
    PROVIDER_GEMINI,
    PROVIDER_NVIDIA,
    PROVIDER_GROQ,
    PROVIDER_DEEPSEEK,
    PROVIDER_OPENROUTER,
    PROVIDER_CEREBRAS,
    PROVIDER_SAMBANOVA,
    PROVIDER_GITHUB,
    PROVIDER_DEEPINFRA,
    PROVIDER_TOGETHER,
    PROVIDER_CLOUDFLARE,
    PROVIDER_CLAUDE_CLI,
    PROVIDER_OPENAI_SUB,
    PROVIDER_GEMINI_SUB,
    PROVIDER_OLLAMA,
]


# ── Message helpers ────────────────────────────────────────────


def _user_msg(content: str) -> dict:
    return {"role": "user", "content": content}


def _assistant_msg(content: str) -> dict:
    return {"role": "assistant", "content": content}


# ── Abstract provider ──────────────────────────────────────────


def _retry_api_call(fn, *args, max_retries: int = 2, initial_delay: float = 0.5, **kwargs):
    """Execute an API function with adaptive retry on transient errors (503, 429, timeout)."""
    import re
    import time

    delay = initial_delay
    last_err = None
    for attempt in range(max_retries):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            last_err = e
            err_str = str(e).lower()
            is_transient = any(
                term in err_str
                for term in (
                    "503",
                    "429",
                    "resource_exhausted",
                    "unavailable",
                    "timeout",
                    "high demand",
                    "rate limit",
                    "overloaded",
                    "connection reset",
                    "econnreset",
                    "502",
                    "504",
                    "bad gateway",
                    "service unavailable",
                    "temporarily unavailable",
                    "quota exceeded",
                )
            )
            is_rate_limit = any(
                term in err_str
                for term in ("429", "resource_exhausted", "rate limit", "tpm", "quota exceeded")
            )
            # On rate limits (429/TPM), fail fast so multi-key pool rotates to next key immediately
            if is_rate_limit:
                raise last_err
            if is_transient and attempt < max_retries - 1:
                retry_match = re.search(r"retry in\s+([\d\.]+)\s*s", err_str) or re.search(
                    r"retrydelay['\":\s]+(\d+)", err_str
                )
                if retry_match:
                    wait_time = float(retry_match.group(1)) + 0.2
                else:
                    wait_time = delay
                time.sleep(min(wait_time, 2.0))
                delay = min(delay * 2.0, 2.0)
                continue
            raise last_err


class LLMProvider(ABC):
    """Common interface for all LLM providers."""

    def __init__(self, model: str, registry: ToolRegistry, system_prompt: str) -> None:
        self.model = model
        self.registry = registry
        self.system_prompt = system_prompt

    @abstractmethod
    def chat(
        self,
        messages: list[dict],
        stream: bool = True,
        tool_names: list[str] | set[str] | None = None,
        enable_tools: bool = True,
        **kwargs,
    ) -> str:
        """
        Send messages, run tool loop, return final text response.
        Streams text live to terminal when stream=True.
        """

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Human-readable name shown in the UI."""

    @property
    def model_name(self) -> str:
        """Alias for self.model for uniform attribute access."""
        return self.model


class CascadingLLMProvider(LLMProvider):
    """
    Chains multiple LLM providers together in priority order.
    If the primary provider (e.g. Groq) gets throttled or hits rate-limit cooldowns,
    requests automatically and seamlessly fail over to secondary providers
    (e.g. Gemini, NVIDIA, OpenRouter) before giving up.
    """

    def __init__(self, providers: list[LLMProvider]) -> None:
        if not providers:
            raise ValueError("CascadingLLMProvider requires at least one provider")
        flat: list[LLMProvider] = []
        seen_keys: set[tuple] = set()
        for p in providers:
            sub_list = p.providers if isinstance(p, CascadingLLMProvider) else [p]
            for sp in sub_list:
                if not type(sp).__module__.startswith("unittest.mock"):
                    dedup_key = (
                        type(sp),
                        getattr(sp, "_base_url", None),
                        str(getattr(sp, "model", "") or ""),
                    )
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                flat.append(sp)
        primary = flat[0]
        super().__init__(primary.model, primary.registry, primary.system_prompt)
        self.providers = flat

    @property
    def provider_name(self) -> str:
        names = [p.provider_name for p in self.providers]
        return " -> ".join(names)

    def is_pool_available(self) -> bool:
        """Available if at least one provider in the cascade has a healthy pool."""
        for p in self.providers:
            if hasattr(p, "is_pool_available"):
                if p.is_pool_available():
                    return True
            else:
                return True
        return False

    @staticmethod
    def _is_inline_provider_error(reply: Any) -> bool:
        """Detect error/empty sentinel strings returned by providers so cascade triggers failover."""
        if not isinstance(reply, str):
            return False
        stripped = reply.strip()
        if not stripped:
            return True
        return stripped.startswith(
            (
                "[Gemini error:",
                "[Anthropic error:",
                "[Vertex AI error:",
                "[ChatGPT",
                "[Claude CLI error:",
                "[OpenAI error:",
            )
        ) or (stripped == "[Gemini returned empty response]")

    @staticmethod
    def _remaining_llm_budget() -> float | None:
        try:
            from engine.llm_deadline import get_llm_thread_remaining

            return get_llm_thread_remaining()
        except Exception:
            return None

    def chat(
        self,
        messages: list[dict],
        stream: bool = True,
        tool_names: list[str] | set[str] | None = None,
        enable_tools: bool = True,
        max_tokens: int | None = None,
        **kwargs,
    ) -> str:
        last_exc = None
        for prov in self.providers:
            rem_budget = self._remaining_llm_budget()
            if rem_budget is not None and rem_budget <= 0.4:
                break
            # Skip provider if its entire pool is currently cooling down
            if hasattr(prov, "is_pool_available") and not prov.is_pool_available():
                continue

            try:
                reply = prov.chat(
                    messages=messages,
                    stream=stream,
                    tool_names=tool_names,
                    enable_tools=enable_tools,
                    max_tokens=max_tokens,
                    **kwargs,
                )
                if self._is_inline_provider_error(reply):
                    raise RuntimeError(str(reply).strip() or "Provider returned empty response")
                return reply
            except Exception as e:
                last_exc = e
                err_str = str(e).lower()
                try:
                    from engine.telemetry import record_event, EVENT_LLM_FAILOVER

                    record_event(
                        event_type=EVENT_LLM_FAILOVER,
                        component="cascading_provider",
                        action_taken=f"Cross-provider failover from {prov.provider_name}",
                        reason=err_str[:120],
                        details={"from_provider": prov.provider_name},
                        severity="INFO",
                    )
                except Exception as e_suppressed:
                    logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")
                continue

        if last_exc:
            raise last_exc
        return ""


# ── Anthropic provider (API key) ───────────────────────────────


class AnthropicProvider(LLMProvider):
    """
    Anthropic Claude via official `anthropic` SDK.

    Access modes (both use same ANTHROPIC_API_KEY):
      - Personal API key from console.anthropic.com
      - Claude Max / Claude for Work (includes API access, same key)

    Set AI_PROVIDER=anthropic in .env
    """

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
            # Use required=False so we never prompt interactively inside a command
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
                # Build assistant content block list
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

                # Execute tools — safe tools run in parallel, unsafe sequentially
                for tc in tool_calls:
                    _print_tool_call(tc["name"], tc["input"])
                results = self.registry.execute_parallel(tool_calls)
                local.append({"role": "user", "content": results})
            else:
                final = text
                break
        else:
            try:
                final, _ = self._call_round(local, tools=None, max_tokens=effective_max_tokens)
            except Exception:
                final = "[Agent concluded analysis based on gathered tool data]"

        return final

    # ── Private ───────────────────────────────────────────────

    @staticmethod
    def _build_anthropic_cached_payload(
        system_prompt: str, tools: list[dict] | None
    ) -> tuple[str | list[dict], list[dict] | None]:
        """Attach Anthropic ephemeral cache_control breakpoints to static system & tools prefix."""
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

    def _call_round(self, messages, tools, max_tokens: int | None = None):
        cached_system, cached_tools = self._build_anthropic_cached_payload(
            self.system_prompt, tools
        )
        trimmed_messages = mask_stale_tool_observations(messages)
        r = _retry_api_call(
            self._client.messages.create,
            model=self.model,
            max_tokens=max_tokens or 4096,
            system=cached_system,
            tools=cached_tools,
            messages=trimmed_messages,
        )
        record_prompt_cache_telemetry("anthropic", self.model, r)
        text, tcs = "", []
        for blk in r.content:
            if blk.type == "text":
                text = blk.text
            elif blk.type == "tool_use":
                tcs.append({"id": blk.id, "name": blk.name, "input": blk.input})
        return text, tcs

    def _stream_round(self, messages, tools, max_tokens: int | None = None):
        text = ""
        tcs: list[dict] = []
        cur_tool: dict = {}
        cur_json = ""
        in_tool = False
        cached_system, cached_tools = self._build_anthropic_cached_payload(
            self.system_prompt, tools
        )
        trimmed_messages = mask_stale_tool_observations(messages)

        with self._client.messages.stream(
            model=self.model,
            max_tokens=max_tokens or 4096,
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


# ── OpenAI provider (API key) ──────────────────────────────────


class OpenAIProvider(LLMProvider):
    """
    OpenAI-compatible LLM provider via official `openai` SDK.

    Works with:
      - OpenAI GPT (default) — OPENAI_API_KEY
      - Ollama (local) — OPENAI_BASE_URL=http://localhost:11434/v1
      - Groq, Together, Fireworks, OpenRouter — set OPENAI_BASE_URL + key
      - LM Studio, vLLM, TGI — any OpenAI-compatible endpoint

    Config:
      AI_PROVIDER=openai    (or ollama for convenience)
      OPENAI_API_KEY=...    (not needed for Ollama)
      OPENAI_BASE_URL=...   (optional — overrides default OpenAI endpoint)
    """

    def __init__(
        self,
        model: str,
        registry: ToolRegistry,
        system_prompt: str,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> None:
        # Resolve model: explicit arg > env var > default
        resolved_model = model or os.environ.get("OPENAI_MODEL") or OPENAI_DEFAULT_MODEL
        super().__init__(resolved_model, registry, system_prompt)
        try:
            import re
            import openai as _sdk

            self._sdk = _sdk

            # Resolve base_url: explicit arg > env var > None (default OpenAI)
            resolved_base = base_url or os.environ.get("OPENAI_BASE_URL")

            # Resolve API key: explicit arg > env var > credential store
            resolved_key = api_key or os.environ.get("OPENAI_API_KEY")
            if not resolved_key:
                if resolved_base:
                    # Local/custom endpoint — use a dummy key
                    resolved_key = "not-needed"
                else:
                    resolved_key = get_credential("OPENAI_API_KEY", "OpenAI API Key", secret=True)

            raw_keys = resolved_key or ""
            self._api_keys = [k.strip() for k in re.split(r"[,;\n\r]+", raw_keys) if k.strip()]
            if not self._api_keys:
                self._api_keys = ["not-needed"] if resolved_base else [""]

            # Bound client HTTP timeout to 10s to ensure stalled network calls don't hang worker threads indefinitely
            self._clients = [
                _sdk.OpenAI(api_key=k, base_url=resolved_base, timeout=10.0) for k in self._api_keys
            ]
            self._client_idx = 0
            self._client_cooldowns: dict[int, float] = {}
            self._pool_lock = threading.Lock()
            self._client = self._clients[0]
            self._base_url = resolved_base
            self._last_call_time: float = 0.0
            self._min_interval: float = (
                0.25  # 250ms spacing between outbound calls to prevent burst rate limits
            )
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
            # Show the endpoint for custom providers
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
        """Return the earliest cooldown expiration timestamp across all pooled clients."""
        with self._pool_lock:
            return min(self._client_cooldowns.values()) if self._client_cooldowns else time.time()

    def _get_active_client(self) -> tuple[int, Any]:
        """Return (key_index, Client) using round-robin rotation, skipping rate-limited keys."""
        now = time.time()
        with self._pool_lock:
            n = len(self._clients)
            for i in range(n):
                idx = (self._client_idx + i) % n
                cooldown_until = self._client_cooldowns.get(idx, 0.0)
                if now >= cooldown_until:
                    self._client_idx = (idx + 1) % n
                    return idx, self._clients[idx]

            earliest_idx = (
                min(self._client_cooldowns, key=self._client_cooldowns.get)
                if self._client_cooldowns
                else 0
            )
            return earliest_idx, self._clients[earliest_idx]

    def _pace_request(self) -> None:
        """Enforce minimal leaky-bucket spacing between outbound calls to prevent burst spikes."""
        with self._pool_lock:
            now = time.time()
            elapsed = now - self._last_call_time
            if elapsed < self._min_interval:
                time.sleep(self._min_interval - elapsed)
            self._last_call_time = time.time()

    def _parse_retry_after(self, err_str: str, default: float = 6.0) -> float:
        """Extract exact reset duration from rate-limit response (e.g. '134ms' or '1.488s') instead of rigid 45s."""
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
                    return max(0.5, min(val + 0.3, 30.0))
            except ValueError as e_suppressed:
                logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

        if any(term in err_str for term in ("daily", "per day", "rpd", "quota exceeded")):
            return 60.0

        return default

    def _mark_key_cooldown(self, key_idx: int, cooldown_seconds: float = 6.0) -> None:
        """Mark a specific key index as temporarily in cooldown."""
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
        # OpenAI takes system message inline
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

        # Token-safe tool scoping:
        # Prune Groq Cloud (7k TPM) and optional LLM_SCOPE_CORE_TOOLS=1 runs to core tools
        active_tools = resolve_scoped_tools(
            enable_tools,
            tool_names,
            base_url=self._base_url or "",
            core_tools=GROQ_CORE_TOOLS,
        )

        tools = self.registry.openai_schema(include=active_tools) if enable_tools else None
        final = ""
        effective_max_tokens = max_tokens or kwargs.get("max_tokens")

        for _ in range(MAX_TOOL_ROUNDS):
            if stream:
                try:
                    text, tcs = self._stream_round(oai, tools, max_tokens=effective_max_tokens)
                except Exception:
                    text, tcs = self._call_round(oai, tools, max_tokens=effective_max_tokens)
            else:
                text, tcs = self._call_round(oai, tools, max_tokens=effective_max_tokens)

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
                    results = self.registry.execute_parallel(
                        [(tc["name"], tc["input"]) for tc in tcs]
                    )
                    for tc, result in zip(tcs, results):
                        oai.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "content": json.dumps(result),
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
                                "content": json.dumps(result),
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

    # ── Private ───────────────────────────────────────────────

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
        """Put an auth-failed (401/invalid key) client on extended cooldown and log telemetry."""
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
        """Ensure reasoning models get sufficient token headroom so internal chain-of-thought never truncates output."""
        if max_tokens is None:
            return None
        low = (model_name or "").lower()
        if any(tag in low for tag in ("gpt-oss", "o1", "o3", "o4-mini", "deepseek-r1")):
            return max(int(max_tokens), 1600)
        return max_tokens

    def _call_round(self, messages, tools, max_tokens: int | None = None):
        candidates = self._get_model_candidates()
        is_openrouter = "openrouter.ai" in (self._base_url or "").lower()
        last_exc = None

        import time

        if not self.is_pool_available():
            earliest_resume = self._earliest_resume()
            wait_sec = max(1.0, earliest_resume - time.time())
            raise RuntimeError(
                f"Rate limit cooldown active across all pooled API keys. Resumes in {wait_sec:.1f}s"
            )

        # Iterate in chunks of 3 for OpenRouter, or 1 for others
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
                    trimmed_messages = mask_stale_tool_observations(messages)
                    kwargs = {
                        "model": current_model,
                        "messages": trimmed_messages,
                        "tools": tools if tools else None,
                        "timeout": req_timeout,
                    }
                    if eff_tokens is not None:
                        kwargs["max_tokens"] = eff_tokens
                    if extra_body:
                        kwargs["extra_body"] = extra_body
                    self._pace_request()
                    r = client.chat.completions.create(**kwargs)
                    record_prompt_cache_telemetry("openai", current_model, r)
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
                    err_str = str(e).lower()
                    # If request payload / context length exceeds model limit, fail over immediately to next model candidate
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

                            record_event(
                                event_type=EVENT_LLM_FAILOVER,
                                component="openai_provider",
                                action_taken=f"Context ceiling/TPM exceeded for {current_model}; failing over to next candidate model",
                                reason=err_str[:120],
                                details={"failed_model": current_model, "base_url": self._base_url},
                                severity="INFO",
                                priority="P3",
                            )
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[agent.core] Non-fatal exception suppressed: {e_suppressed}"
                            )
                        last_exc = e
                        break

                    if self._is_auth_error(err_str):
                        self._quarantine_auth_failed_key(
                            client_idx, current_model, err_str, cooldown_seconds=3600.0
                        )
                        if self.is_pool_available():
                            continue
                        last_exc = e
                        break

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
                            from engine.telemetry import record_event, EVENT_LLM_COOLDOWN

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
                            logger.debug(
                                f"[agent.core] Non-fatal exception suppressed: {e_suppressed}"
                            )
                        if self.is_pool_available():
                            continue
                        last_exc = e
                        break

                    # If model is not found / retired on the endpoint, immediately fail over to next model candidate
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

                            record_event(
                                event_type=EVENT_LLM_FAILOVER,
                                component="openai_provider",
                                action_taken=f"Failing over from {current_model} to next candidate model",
                                reason=err_str[:120],
                                details={"failed_model": current_model, "base_url": self._base_url},
                                severity="INFO",
                                priority="P3",
                            )
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[agent.core] Non-fatal exception suppressed: {e_suppressed}"
                            )
                        last_exc = e
                        break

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

    def _stream_round(self, messages, tools, max_tokens: int | None = None):
        candidates = self._get_model_candidates()
        is_openrouter = "openrouter.ai" in (self._base_url or "").lower()
        last_exc = None

        import time

        if not self.is_pool_available():
            earliest_resume = self._earliest_resume()
            wait_sec = max(1.0, earliest_resume - time.time())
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
                    trimmed_messages = mask_stale_tool_observations(messages)
                    kwargs = {
                        "model": current_model,
                        "messages": trimmed_messages,
                        "tools": tools if tools else None,
                        "stream": True,
                        "timeout": req_timeout,
                    }
                    base_lower = (self._base_url or "").lower()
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
                        record_prompt_cache_telemetry("openai", current_model, usage_holder)
                    return text, tcs
                except Exception as e:
                    err_str = str(e).lower()
                    # If request payload / context length exceeds model limit, fail over immediately to next model candidate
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

                            record_event(
                                event_type=EVENT_LLM_FAILOVER,
                                component="openai_provider",
                                action_taken=f"Context ceiling/TPM exceeded for {current_model}; failing over to next candidate model",
                                reason=err_str[:120],
                                details={"failed_model": current_model, "base_url": self._base_url},
                                severity="WARNING",
                            )
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[agent.core] Non-fatal exception suppressed: {e_suppressed}"
                            )
                        last_exc = e
                        break

                    if self._is_auth_error(err_str):
                        self._quarantine_auth_failed_key(
                            client_idx, current_model, err_str, cooldown_seconds=3600.0
                        )
                        if self.is_pool_available():
                            continue
                        last_exc = e
                        break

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
                            from engine.telemetry import record_event, EVENT_LLM_COOLDOWN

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
                            logger.debug(
                                f"[agent.core] Non-fatal exception suppressed: {e_suppressed}"
                            )
                        if self.is_pool_available():
                            continue
                        last_exc = e
                        break

                    # If model is not found / retired on the endpoint, immediately fail over to next model candidate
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

                            record_event(
                                event_type=EVENT_LLM_FAILOVER,
                                component="openai_provider",
                                action_taken=f"Failing over from {current_model} to next candidate model",
                                reason=err_str[:120],
                                details={"failed_model": current_model, "base_url": self._base_url},
                                severity="WARNING",
                            )
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[agent.core] Non-fatal exception suppressed: {e_suppressed}"
                            )
                        last_exc = e
                        break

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


# Common stock name → NSE symbol (case-insensitive lookup)
_STOCK_NAMES: dict[str, str] = {
    "reliance": "RELIANCE",
    "hdfc": "HDFCBANK",
    "hdfc bank": "HDFCBANK",
    "infosys": "INFY",
    "infy": "INFY",
    "tcs": "TCS",
    "wipro": "WIPRO",
    "icici": "ICICIBANK",
    "icici bank": "ICICIBANK",
    "sbi": "SBIN",
    "state bank": "SBIN",
    "bharti": "BHARTIARTL",
    "airtel": "BHARTIARTL",
    "kotak": "KOTAKBANK",
    "kotak bank": "KOTAKBANK",
    "axis": "AXISBANK",
    "axis bank": "AXISBANK",
    "maruti": "MARUTI",
    "tata motors": "TATAMOTORS",
    "tatamotors": "TATAMOTORS",
    "tata steel": "TATASTEEL",
    "tatasteel": "TATASTEEL",
    "tata power": "TATAPOWER",
    "adani": "ADANIENT",
    "adani ports": "ADANIPORTS",
    "adani ent": "ADANIENT",
    "lt": "LT",
    "larsen": "LT",
    "bajaj auto": "BAJAJ-AUTO",
    "bajaj_auto": "BAJAJ-AUTO",
    "bajaj-auto": "BAJAJ-AUTO",
    "bajaj finance": "BAJFINANCE",
    "bajaj finserv": "BAJFINSV",
    "bajaj": "BAJFINANCE",
    "hul": "HINDUNILVR",
    "hindustan unilever": "HINDUNILVR",
    "itc": "ITC",
    "ongc": "ONGC",
    "coal india": "COALINDIA",
    "power grid": "POWERGRID",
    "ntpc": "NTPC",
    "sun pharma": "SUNPHARMA",
    "dr reddy": "DRREDDY",
    "divi": "DIVISLAB",
    "cipla": "CIPLA",
    "titan": "TITAN",
    "asian paints": "ASIANPAINT",
    "ultra cement": "ULTRACEMCO",
    "ultratech": "ULTRACEMCO",
    "m&m": "M&M",
    "mahindra": "M&M",
    "indusind": "INDUSINDBK",
    "bandhan": "BANDHANBNK",
    "zomato": "ZOMATO",
    "paytm": "PAYTM",
    "shakti": "SHAKTIPUMP",
    "shakti pumps": "SHAKTIPUMP",
    "muthoot": "MUTHOOTFIN",
    "muthoot finance": "MUTHOOTFIN",
    "oil india": "OIL",
    "63 moons": "63MOONS",
    "63moons": "63MOONS",
    "63 moons technologies": "63MOONS",
    "3m india": "3MINDIA",
    "3i infotech": "3IINFOLTD",
    "5paisa": "5PAISA",
    "20 microns": "20MICRONS",
    "coforge": "COFORGE",
    "hcl tech": "HCLTECH",
    "hcltech": "HCLTECH",
}


_NSE_ALL_SYMBOLS: set[str] | None = None


def _get_nse_symbols() -> set[str]:
    """Return in-memory set of all valid NSE equity symbols."""
    global _NSE_ALL_SYMBOLS
    if _NSE_ALL_SYMBOLS is None:
        try:
            from config.paths import DATA_DIR

            p = DATA_DIR / "universes" / "nse_all_eq.json"
            if p.exists():
                import json

                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                _NSE_ALL_SYMBOLS = {item["symbol"] for item in data if "symbol" in item}
            else:
                _NSE_ALL_SYMBOLS = set()
        except Exception:
            _NSE_ALL_SYMBOLS = set()
    return _NSE_ALL_SYMBOLS


def extract_symbol(text: str) -> str:
    """
    Extract a stock symbol from user text.

    Handles:
      - Explicit symbols: "NSE:RELIANCE", "63MOONS", "NSE:63MOONS", "3MINDIA"
      - Natural names:    "63 moons", "reliance", "hdfc bank", "tata motors"
      - Verifies against known NSE equities universe to avoid false positives.
    """
    import re

    # 1. Try explicit prefix first: "NSE:SYMBOL" or "BSE:SYMBOL"
    m_exp = re.search(r"(?:NSE:|BSE:)([A-Za-z0-9&_-]{1,20})", text, re.IGNORECASE)
    if m_exp:
        return m_exp.group(1).upper().replace("_", "-")

    # 2. Try the stock-name dictionary (longest match wins)
    text_lower = text.lower()
    best_name = ""
    best_sym = ""
    for name, sym in _STOCK_NAMES.items():
        if name in text_lower and len(name) > len(best_name):
            best_name = name
            best_sym = sym
    if best_sym:
        return best_sym

    # 3. Match against known NSE symbols universe
    nse_symbols = _get_nse_symbols()
    _noise = {
        "NIFTY",
        "BANKNIFTY",
        "VIX",
        "SYSTEM",
        "USER",
        "ASSISTANT",
        "JSON",
        "NSE",
        "BSE",
        "IST",
        "RSI",
        "MACD",
        "PE",
        "CE",
        "PUT",
        "CALL",
        "BUY",
        "SELL",
        "STT",
        "GST",
        "RBI",
        "FII",
        "DII",
        "NOT",
        "USE",
        "THE",
        "FOR",
        "AND",
        "NFO",
        "CNC",
        "MIS",
        "NRML",
        "SL",
        "AM",
        "PM",
        "EMA",
        "SMA",
        "ATR",
        # Debate/analysis terms (not stock symbols)
        "BULLISH",
        "BEARISH",
        "NEUTRAL",
        "DEBATE",
        "BULL",
        "BEAR",
        "VERDICT",
        "HOLD",
        "STRONG",
        "ANALYSIS",
        "TRADE",
        "RISK",
        "FUND",
        "MANAGER",
        "RESEARCHER",
        "FACILITATOR",
        "ROUND",
        "TARGET",
        "ENTRY",
        "EXIT",
        "STOP",
        "LOSS",
        "PROFIT",
        "MARGIN",
        "CAPITAL",
        "PORTFOLIO",
        "SCORE",
        "CONFIDENCE",
        "HIGH",
        "LOW",
        "OPEN",
        "CLOSE",
        "ABOVE",
        "BELOW",
        "MARKET",
        "INDEX",
        "SECTOR",
        "IMPORTANT",
        "DATA",
        "OPTIONS",
        "OPTION",
        "FUTURES",
        "SPREAD",
        "STRADDLE",
        "STRANGLE",
        "CONDOR",
        "BUTTERFLY",
        "PREMIUM",
        "STRIKE",
        "EXPIRY",
        "SENTIMENT",
        "TECHNICAL",
        "FUNDAMENTAL",
        "EARNINGS",
        "RESULTS",
        "GROWTH",
        "REVENUE",
        "VOLUME",
        "SUPPORT",
        "RESISTANCE",
        "TREND",
        "SIGNAL",
        "PATTERN",
        "ANALYZE",
        "ANALYZING",
        "CHECK",
        "SCAN",
        "SCANNING",
        "SHOW",
        "GET",
        "VIEW",
        "LOOK",
        "TELL",
        "WHAT",
        "WHEN",
        "WHERE",
        "WHICH",
        "WHO",
        "WHY",
        "HOW",
        "WILL",
        "WOULD",
        "COULD",
        "ABOUT",
        "THIS",
        "THAT",
        "WITH",
        "FROM",
        "HAVE",
        "GIVE",
        "TODAY",
    }

    candidates: list[str] = []
    for m in re.finditer(r"\b([A-Za-z0-9&_-]{2,20})\b", text):
        cand_u = m.group(1).upper().replace("_", "-")
        if cand_u.isdigit():
            continue
        if cand_u in _noise:
            continue
        candidates.append(cand_u)

    # First priority: matches a verified NSE symbol
    if nse_symbols:
        for cand_u in candidates:
            if cand_u in nse_symbols:
                return cand_u

    # 4. Fallback: uppercase token not in noise
    for m in re.finditer(r"\b([A-Z0-9][A-Z0-9&_-]{1,19})\b", text):
        cand = m.group(1).replace("_", "-")
        if cand.isdigit():
            continue
        cand_clean = cand.replace("-", "")
        if cand_clean not in _noise and not cand.islower():
            return cand

    return ""


# ── Claude CLI provider (subscription) ────────────────────────


class ClaudeCLIProvider(LLMProvider):
    """
    Uses the `claude` CLI tool (Claude Code) to interact with Claude.

    This lets users with a Claude Pro or Max **subscription** (no API key
    required) use the same AI brain as the trading platform.

    How it works:
      - The `claude` CLI authenticates via your browser session at claude.ai
      - We call `claude -p "<prompt>"` as a subprocess and capture output
      - Tool results are injected back as follow-up prompts (no native tool loop)

    Limitations vs API mode:
      - No true streaming (output printed after full response)
      - No native tool_use protocol — tools are injected as JSON in the prompt
      - Slower round-trips (subprocess overhead)
      - Requires `claude` CLI installed: https://claude.ai/download
        or: npm install -g @anthropic-ai/claude-code

    Set AI_PROVIDER=claude_subscription in .env
    """

    def __init__(self, model: str, registry: ToolRegistry, system_prompt: str) -> None:
        resolved = (
            model
            or os.environ.get("ANTHROPIC_MODEL")
            or os.environ.get("AI_MODEL")
            or ANTHROPIC_DEFAULT_MODEL
        )
        super().__init__(resolved, registry, system_prompt)
        self._cli = self._find_claude_cli()

    @property
    def provider_name(self) -> str:
        return "Claude Subscription (CLI)"

    @staticmethod
    def _find_claude_cli() -> str:
        import shutil

        for name in ("claude", "claude-code"):
            path = shutil.which(name)
            if path:
                return path
        raise RuntimeError(
            "Claude CLI not found. Install it with:\n"
            "  npm install -g @anthropic-ai/claude-code\n"
            "Then run `claude login` to authenticate."
        )

    def chat(
        self,
        messages: list[dict],
        stream: bool = True,
        tool_names: list[str] | set[str] | None = None,
        enable_tools: bool = True,
        **kwargs,
    ) -> str:
        """
        Two-phase approach to avoid multiple slow subprocess calls.

        Problem: each `claude -p` subprocess takes 30–90 s to start + respond.
        The old approach made one call per tool round (5–6 for morning-brief)
        → 3–9 minutes total, always timing out.

        New approach (2 CLI calls total, regardless of tool count):

          Phase 1 — Planner call
            Send a tiny prompt (user question + bare tool names, no descriptions,
            no system prompt). Claude returns a JSON array of tool calls to make.
            Fast: small context, no tool descriptions to read.

          Phase 2 — Execute tools locally (Python, instant)
            Run every requested tool via the ToolRegistry in this process.
            No subprocess overhead at all.

          Phase 3 — Synthesis call
            Send ONE CLI call with: system prompt + user question + all tool
            results. Claude writes the final narrative.

        If the planner fails to return valid JSON (network error, unexpected
        output, etc.) we fall back to a direct synthesis call without tool data.
        """
        last_user_msg = ""
        for m in reversed(messages):
            if m["role"] == "user":
                last_user_msg = (
                    m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])
                )
                break

        # ── Phase 1: in-process tool matching (no subprocess) ─────
        # Instead of asking the Claude CLI which tools to call (which
        # triggers Claude Code's coding-agent behaviour and asks for
        # permission to run Python), we scan the prompt text for tool
        # names that exist in our registry.  This is instant and reliable.
        tool_plan = self._match_tools_in_text(last_user_msg)
        if tool_plan:
            console.print(
                f"[dim]  Matched {len(tool_plan)} tools: {[t[0] for t in tool_plan]}[/dim]"
            )

        # ── Phase 2: execute matched tools locally (fast) ─────────
        # Suppress interactive credential prompts during batch tool execution.
        # Without this, tools like get_stock_news pause for a NewsAPI key input,
        # blocking the entire flow.
        os.environ["_CLI_BATCH_MODE"] = "1"
        collected: list[str] = []
        for name, args in tool_plan:
            _print_tool_call(name, args)
            try:
                result = self.registry.execute(name, args)
                collected.append(
                    f'<tool_result name="{name}">\n{json.dumps(result, indent=2)}\n</tool_result>'
                )
                pass  # tool executed OK
            except Exception as exc:
                console.print(f"[dim]  ⚠ {name} skipped: {exc}[/dim]")
        os.environ.pop("_CLI_BATCH_MODE", None)

        if collected:
            console.print(f"[dim]  {len(collected)} tool results fetched[/dim]")

        # ── Fast path: simple data queries skip the LLM ──────────
        # If the only tools are data-only (quote, snapshot, vix, funds)
        # AND the user is asking a simple data question (not seeking advice),
        # format the results directly — no need for a 30s LLM call.
        data_only_tools = {
            "get_quote",
            "get_market_snapshot",
            "get_vix",
            "get_sector_snapshot",
            "get_funds",
            "get_holdings",
            "get_positions",
            "get_orders",
            "get_market_breadth",
            "get_fii_dii_data",
            "list_alerts",
        }
        # Detect if user wants reasoning (not just data)
        _reasoning_keywords = {
            "should",
            "buy",
            "sell",
            "hold",
            "recommend",
            "opinion",
            "think",
            "suggest",
            "advise",
            "compare",
            "better",
            "best",
            "worst",
            "analysis",
            "analyze",
            "analyse",
            "why",
            "how",
            "which",
            "strategy",
            "invest",
            "good time",
            "right time",
            "worth",
            "bullish",
            "bearish",
            "outlook",
            "view",
            "performing",
            "performance",
            "top",
            "bottom",
            "rank",
        }
        needs_reasoning = any(kw in last_user_msg.lower() for kw in _reasoning_keywords)
        matched_names = {t[0] for t in tool_plan}
        if (
            collected
            and matched_names
            and matched_names.issubset(data_only_tools)
            and not needs_reasoning
        ):
            # Format data directly — no LLM needed
            response = _format_tool_results_directly(collected, last_user_msg)
            console.print(response, highlight=False)
            return response

        # ── Phase 3: synthesis — ONE CLI call to write the response ─
        # Build the full prompt with: system context + conversation history
        # + tool results + latest user message.
        if collected:
            _extra = (
                "\n\nIMPORTANT: Market data has already been collected for you below. "
                "Use it to answer — do NOT run any code."
            )
        else:
            _extra = (
                "\n\nYou have access to WebSearch and WebFetch tools. "
                "USE THEM to look up live market data, current prices, news, "
                "option chains, and fundamentals before answering. "
                "Always fetch real data — never guess prices. Do NOT run any code."
            )
        _context = self.system_prompt + _extra

        # Include conversation history so follow-up messages have context
        # (e.g. user says "1 year" after asking about RELIANCE vs SHAKTI)
        history_parts: list[str] = []
        for msg in messages[:-1]:  # all messages except the last (already in last_user_msg)
            role = msg["role"].upper()
            content = (
                msg["content"] if isinstance(msg["content"], str) else json.dumps(msg["content"])
            )
            # Truncate very long assistant messages to keep prompt manageable
            if role == "ASSISTANT" and len(content) > 1500:
                content = content[:1500] + "\n[...truncated...]"
            history_parts.append(f"{role}: {content}")

        parts = [_context]

        if history_parts:
            parts.append("\n--- CONVERSATION HISTORY ---\n" + "\n\n".join(history_parts))

        if collected:
            parts.append("\n--- DATA COLLECTED FROM MARKET TOOLS ---\n" + "\n\n".join(collected))

        parts.append("\n--- CURRENT USER MESSAGE ---\n" + last_user_msg)

        if collected:
            parts.append(
                "\nWrite a concise, well-formatted response for a terminal. "
                "Use bullet points, cite the actual numbers from the data above."
            )

        synthesis_prompt = "\n".join(parts)

        console.print("[dim]  Generating response…[/dim]")
        response = self._call_cli(
            synthesis_prompt,
            timeout=300,
            label="Generating response",
        )
        console.print(response, highlight=False)
        return response

    # ── Private ───────────────────────────────────────────────

    def _call_cli(
        self,
        prompt: str,
        timeout: int = 300,
        label: str = "Claude is thinking",
    ) -> str:
        """
        Invoke `claude -p` non-interactively, sending the prompt via **stdin**.

        Args:
            prompt:  Full prompt text (sent via stdin to avoid OS arg-length limits).
                     The system prompt / trading context should already be embedded
                     in this text (not passed via CLI flags, which fail on long
                     strings with special characters).
            timeout: Seconds to wait before giving up (default 5 min).
            label:   Spinner label shown while waiting.

        Uses subprocess.Popen + a reader thread so we can show a live spinner
        while the process runs, and still collect stdout/stderr when it exits.

        --disallowedTools blocks all of Claude Code's built-in tools (Bash,
        Read, Edit, etc.) so it can ONLY respond with text.
        """
        import threading
        from rich.live import Live
        from rich.spinner import Spinner

        # Whitelist: ONLY allow WebSearch + WebFetch (for market data lookups).
        # This implicitly blocks Bash, Read, Write, Edit, etc.
        # Each tool must be a separate --allowedTools flag (space-separated
        # in a single string is treated as one tool name by the CLI parser).
        cmd = [
            self._cli,
            "-p",
            "--output-format",
            "text",
            "--allowedTools",
            "WebSearch",
            "--allowedTools",
            "WebFetch",
        ]

        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                # Write prompt via stdin then close so the CLI knows input is done
                if proc.stdin:
                    proc.stdin.write(prompt)
                    proc.stdin.close()

                out_buf: list[str] = []
                err_buf: list[str] = []

                def _read_out() -> None:
                    if proc and proc.stdout:
                        for line in proc.stdout:
                            out_buf.append(line)

                def _read_err() -> None:
                    if proc and proc.stderr:
                        for line in proc.stderr:
                            err_buf.append(line)

                t_out = threading.Thread(target=_read_out, daemon=True)
                t_err = threading.Thread(target=_read_err, daemon=True)
                t_out.start()
                t_err.start()

                with Live(
                    Spinner("dots", text=f" {label}… (may take 1–2 min)"),
                    console=console,
                    transient=True,
                    refresh_per_second=8,
                ):
                    try:
                        proc.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        t_out.join(timeout=2)
                        t_err.join(timeout=2)
                        mins = timeout // 60
                        return f"[Claude CLI timed out after {mins} min — try a simpler request]"

                t_out.join(timeout=5)
                t_err.join(timeout=5)

                stderr_text = "".join(err_buf).strip()

                if proc.returncode != 0:
                    err = stderr_text or "".join(out_buf).strip() or "non-zero exit"
                    return f"[Claude CLI error: {err}]"

                return "".join(out_buf).strip()
            finally:
                if proc and proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception as e_suppressed:
                        logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

        except FileNotFoundError:
            return (
                "[Claude CLI not found — install with:\n"
                "  npm install -g @anthropic-ai/claude-code\n"
                "then run: claude login]"
            )

    # ── Keyword → tool mapping for freeform questions ───────────
    # When users type "ai how's reliance doing?", no tool names appear in
    # the text.  This map lets us infer which tools are relevant from
    # natural-language keywords.

    _KEYWORD_TOOL_MAP: dict[str, list[str]] = {
        # Market overview
        "market": ["get_market_snapshot", "get_vix"],
        "nifty": ["get_market_snapshot"],
        "banknifty": ["get_market_snapshot"],
        "sensex": ["get_market_snapshot"],
        "vix": ["get_vix"],
        "sector": ["get_sector_snapshot"],
        "sectors": ["get_sector_snapshot"],
        # Stock analysis
        "price": ["get_quote"],
        "quote": ["get_quote"],
        "doing": ["get_quote"],
        "trading at": ["get_quote"],
        "ltp": ["get_quote"],
        "news": ["get_market_news"],
        "headlines": ["get_market_news"],
        "technical": ["technical_analyse"],
        "rsi": ["technical_analyse"],
        "macd": ["technical_analyse"],
        "chart": ["technical_analyse"],
        "support": ["technical_analyse", "get_oi_profile"],
        "resistance": ["technical_analyse", "get_oi_profile"],
        "fundamental": ["fundamental_analyse"],
        "pe ratio": ["fundamental_analyse"],
        "roe": ["fundamental_analyse"],
        "financials": ["fundamental_analyse"],
        "balance sheet": ["fundamental_analyse"],
        "analyze": ["get_quote", "technical_analyse", "fundamental_analyse"],
        "analyse": ["get_quote", "technical_analyse", "fundamental_analyse"],
        "analysis": ["get_quote", "technical_analyse", "fundamental_analyse"],
        # Advisory — needs analysis tools for proper reasoning
        "should": ["get_quote", "technical_analyse", "fundamental_analyse"],
        "buy": ["get_quote", "technical_analyse", "fundamental_analyse"],
        "sell": ["get_quote", "technical_analyse"],
        "invest": ["get_quote", "technical_analyse", "fundamental_analyse"],
        "recommend": ["get_quote", "technical_analyse", "fundamental_analyse"],
        "outlook": ["get_quote", "technical_analyse", "get_market_snapshot"],
        "compare": ["get_quote", "technical_analyse", "fundamental_analyse"],
        "good time": ["get_quote", "technical_analyse", "get_market_snapshot"],
        # Options
        "option": ["get_options_chain"],
        "options": ["get_options_chain"],
        "chain": ["get_options_chain"],
        "pcr": ["get_pcr"],
        "put call": ["get_pcr"],
        "max pain": ["get_max_pain"],
        "greeks": ["compute_greeks", "get_portfolio_greeks", "get_greeks_dashboard"],
        "iv rank": ["get_iv_rank"],
        "straddle": ["get_options_chain"],
        "strangle": ["get_options_chain"],
        "iron condor": ["get_options_chain"],
        # Portfolio
        "holdings": ["get_holdings"],
        "portfolio": ["get_holdings", "get_positions"],
        "positions": ["get_positions"],
        "orders": ["get_orders"],
        "funds": ["get_funds"],
        "balance": ["get_funds"],
        # Flows & breadth
        "fii": ["get_shareholding_pattern", "get_fii_dii_data"],
        "dii": ["get_shareholding_pattern", "get_fii_dii_data"],
        "breadth": ["get_market_breadth"],
        "advance": ["get_market_breadth"],
        "decline": ["get_market_breadth"],
        # Events
        "expiry": ["get_upcoming_events"],
        "earnings": ["get_upcoming_events"],
        "events": ["get_upcoming_events"],
        "rbi": ["get_upcoming_events"],
        # Alerts
        "alert": ["set_price_alert", "set_technical_alert"],
        "notify": ["set_price_alert"],
        "alerts": ["list_alerts"],
        # Morning brief (catch "brief" / "morning" without full command)
        "brief": [
            "get_market_snapshot",
            "get_market_news",
            "get_fii_dii_data",
            "get_market_breadth",
            "get_upcoming_events",
        ],
        "morning": [
            "get_market_snapshot",
            "get_market_news",
            "get_fii_dii_data",
            "get_market_breadth",
            "get_upcoming_events",
        ],
        # Shareholding & institutional
        "shareholding": ["get_shareholding_pattern", "fundamental_analyse"],
        "holding": ["get_shareholding_pattern", "fundamental_analyse"],
        "promoter": ["get_shareholding_pattern", "fundamental_analyse"],
        "institutional": ["get_shareholding_pattern"],
        "pledge": ["get_shareholding_pattern"],
        # Most active stocks
        "active": ["get_most_active_stocks"],
        "most active": ["get_most_active_stocks"],
        "trending": ["get_most_active_stocks"],
        "volume": ["get_most_active_stocks"],
        # Greeks & hedging
        "delta": ["get_greeks_dashboard", "suggest_delta_hedge"],
        "hedge": ["suggest_delta_hedge"],
        "theta": ["get_greeks_dashboard"],
        "gamma": ["get_gex_analysis"],
        # Options analytics
        "oi": ["get_oi_profile"],
        "open interest": ["get_oi_profile"],
        "gex": ["get_gex_analysis"],
        "gamma exposure": ["get_gex_analysis"],
        "scan": ["scan_options"],
        "scanner": ["scan_options"],
        "high iv": ["scan_options"],
        "unusual oi": ["scan_options"],
        "skew": ["get_options_chain"],
        "bulk deal": ["get_bulk_block_deals"],
        "block deal": ["get_bulk_block_deals"],
        # DCF / Valuation
        "dcf": ["compute_dcf"],
        "valuation": ["compute_dcf", "fundamental_analyse"],
        "intrinsic": ["compute_dcf"],
        "fair value": ["compute_dcf"],
        "undervalued": ["compute_dcf", "fundamental_analyse"],
        "overvalued": ["compute_dcf", "fundamental_analyse"],
    }

    # Common stock name → NSE symbol (case-insensitive lookup)
    _STOCK_NAMES = _STOCK_NAMES

    def _match_tools_in_text(self, text: str) -> list[tuple[str, dict]]:
        """
        Determine which tools to call, using two strategies:

          1. Exact tool-name matching — for structured command prompts
             (MORNING_BRIEF_PROMPT, ANALYZE_STOCK_PROMPT) which list tool
             names explicitly.  Instant and reliable.

          2. Keyword inference — for freeform ``ai`` questions like
             "how's Reliance doing?" where no tool names appear.
             Maps natural-language keywords to relevant tools.

        Also extracts stock symbols from natural language (both uppercase
        "RELIANCE" and lowercase "reliance" / "hdfc bank").

        Returns list of (tool_name, arguments_dict) tuples.
        """
        known = {t["name"] for t in self.registry.anthropic_schema()}
        seen: set[str] = set()
        matched: list[tuple[str, dict]] = []

        # ── Extract stock symbol ──────────────────────────────────
        symbol = self._extract_symbol(text)

        # ── Strategy 1: exact tool-name matching ──────────────────
        for name in known:
            if name in text and name not in seen:
                seen.add(name)

        # ── Strategy 2: keyword inference (freeform questions) ────
        text_lower = text.lower()
        for keyword, tools in self._KEYWORD_TOOL_MAP.items():
            if keyword in text_lower:
                for t in tools:
                    if t in known and t not in seen:
                        seen.add(t)

        # ── Auto-add stock-specific tools if symbol detected ──────
        if symbol and not seen.intersection(
            {
                "get_quote",
                "technical_analyse",
                "get_stock_news",
                "fundamental_analyse",
            }
        ):
            for default in ("get_quote",):
                if default in known:
                    seen.add(default)

        # ── Build (name, args) tuples ─────────────────────────────
        for name in seen:
            args: dict = {}
            schema = self.registry._tools[name].get("parameters", {})
            props = schema.get("properties", {})
            if symbol:
                if "symbol" in props:
                    args["symbol"] = symbol
                elif "instruments" in props:
                    args["instruments"] = [f"NSE:{symbol}"]
                elif "symbols" in props:
                    args["symbols"] = [f"NSE:{symbol}"]
                elif "underlying" in props:
                    args["underlying"] = symbol
            matched.append((name, args))

        return matched

    def _extract_symbol(self, text: str) -> str:
        """Extract a stock symbol from user text."""
        return extract_symbol(text)


# ── OpenAI subscription provider (session token) ───────────────


class OpenAISubscriptionProvider(LLMProvider):
    """
    ⛔  DEPRECATED — non-functional as of 2025.

    This provider used an unofficial ChatGPT web API which:
      - Does NOT support tool calling (the platform requires it for analysis)
      - Violates OpenAI's Terms of Service for automated use
      - Has been broken by OpenAI web app updates

    ─── MIGRATION ────────────────────────────────────────────────────────────
    To use OpenAI models, choose one of these working alternatives:

    Option A — OpenAI API key (pay-as-you-go):
      AI_PROVIDER=openai
      OPENAI_API_KEY=sk-...            (from platform.openai.com)
      OPENAI_MODEL=gpt-4o

    Option B — OpenRouter (free tier available, full tool calling):
      AI_PROVIDER=openai
      OPENAI_BASE_URL=https://openrouter.ai/api/v1
      OPENAI_API_KEY=sk-or-...         (from openrouter.ai)
      OPENAI_MODEL=openai/gpt-4o

    Option C — Groq (free tier, very fast, tool calling):
      AI_PROVIDER=openai
      OPENAI_BASE_URL=https://api.groq.com/openai/v1
      OPENAI_API_KEY=gsk_...           (from console.groq.com)
      OPENAI_MODEL=qwen/qwen3.8-27b
    ──────────────────────────────────────────────────────────────────────────
    """

    _DEPRECATION_MSG = (
        "openai_subscription is no longer functional.\n\n"
        "This provider used an unofficial ChatGPT web API that does not support\n"
        "tool calling (required by the analysis pipeline) and violates OpenAI ToS.\n\n"
        "Alternatives:\n"
        "  • OpenRouter (free tier, full tool calling):\n"
        "      AI_PROVIDER=openai\n"
        "      OPENAI_BASE_URL=https://openrouter.ai/api/v1\n"
        "      OPENAI_API_KEY=<key from openrouter.ai>\n"
        "      OPENAI_MODEL=openai/gpt-4o\n\n"
        "  • Groq (free, fast):\n"
        "      AI_PROVIDER=openai\n"
        "      OPENAI_BASE_URL=https://api.groq.com/openai/v1\n"
        "      OPENAI_API_KEY=<key from console.groq.com>\n"
        "      OPENAI_MODEL=qwen/qwen3.8-27b\n\n"
        "  • OpenAI API key: AI_PROVIDER=openai, OPENAI_API_KEY=sk-...\n"
        "    (platform.openai.com → usage-based billing)\n"
    )

    BACKEND_URL = "https://chat.openai.com/backend-api/conversation"
    AUTH_URL = "https://chat.openai.com/api/auth/session"

    def __init__(self, model: str, registry: ToolRegistry, system_prompt: str) -> None:
        raise RuntimeError(self._DEPRECATION_MSG)

    @property
    def provider_name(self) -> str:
        return "OpenAI ChatGPT Subscription (session)"

    def _get_access_token(self) -> str:
        """Exchange session cookie for a bearer access token."""
        cookies = {"__Secure-next-auth.session-token": self._session_token}
        try:
            r = self._httpx.get(
                self.AUTH_URL,
                cookies=cookies,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=15,
                follow_redirects=True,
            )
            r.raise_for_status()
            return r.json().get("accessToken", "")
        except Exception as e:
            raise RuntimeError(
                f"Failed to authenticate with ChatGPT session token: {e}\n"
                "Token may be expired — log in to chatgpt.com and get a fresh token."
            )

    def chat(
        self,
        messages: list[dict],
        stream: bool = True,
        tool_names: list[str] | set[str] | None = None,
        enable_tools: bool = True,
        **kwargs,
    ) -> str:
        """
        Best-effort ChatGPT backend call.
        Does NOT support native tool calling (no tool loop).
        Tools are described in the system prompt as JSON instructions.
        """
        # Build payload — simplified, no tool calling
        user_text = "\n\n".join(
            msg["content"] for msg in messages if isinstance(msg.get("content"), str)
        )

        combined = (
            f"{self.system_prompt}\n\n"
            f"User request: {user_text}\n\n"
            f"(Note: You are running in subscription mode without tool access. "
            f"Provide analysis based on your knowledge and ask the user for specific data if needed.)"
        )

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
        }

        payload = {
            "action": "next",
            "messages": [
                {
                    "id": "msg-001",
                    "role": "user",
                    "content": {"content_type": "text", "parts": [combined]},
                }
            ],
            "model": self.model or "gpt-4o",
            "parent_message_id": "00000000-0000-0000-0000-000000000000",
        }

        console.print("[yellow]⚠  Running in subscription mode — tool calls unavailable.[/yellow]")

        try:
            r = self._httpx.post(
                self.BACKEND_URL,
                json=payload,
                headers=headers,
                timeout=90,
            )
            r.raise_for_status()

            # Extract the last text message from SSE stream
            text = ""
            for line in r.text.splitlines():
                if line.startswith("data: ") and line != "data: [DONE]":
                    try:
                        chunk = json.loads(line[6:])
                        parts = chunk.get("message", {}).get("content", {}).get("parts", [])
                        if parts:
                            text = parts[-1]
                    except json.JSONDecodeError as e_suppressed:
                        logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

            console.print(text, highlight=False)
            return text

        except Exception as e:
            msg = f"[ChatGPT subscription request failed: {e}]"
            console.print(f"[red]{msg}[/red]")
            return msg


# ── Gemini provider (API key) ──────────────────────────────────

_cached_gemini_models: list[str] = []
_cached_gemini_models_time: float = 0.0
_GEMINI_MODELS_CACHE_TTL = 3600.0 * 6  # 6-hour in-memory cache


def discover_available_gemini_models(api_key: str | None = None) -> list[str]:
    """
    Dynamically discover active Gemini models from Google's live Generative Language API.
    Caches results for 6 hours so overhead is negligible.
    Prioritizes active modern flash / fast models:
      1. gemini-3.6-flash, gemini-3.5-flash-lite, gemini-3.5-flash
      2. gemini-flash-latest, gemini-flash-lite-latest
      3. Other discovered active flash models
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
        return ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-flash-latest"]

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
                "gemini-3.6-flash",
                "gemini-3.7-flash",
                "gemini-3.5-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-flash-lite-latest",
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
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-flash-lite-latest",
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

    Models: gemini-3.6-flash, gemini-3.5-flash-lite, dynamically evaluated from live API.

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
        """Enforce minimal pacing between Gemini outbound calls."""
        with self._pool_lock:
            now = time.time()
            elapsed = now - self._last_call_time
            if elapsed < self._min_interval:
                time.sleep(self._min_interval - elapsed)
            self._last_call_time = time.time()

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
        if kwargs.get("response_mime_type"):
            config_kwargs["response_mime_type"] = kwargs.get("response_mime_type")
        if kwargs.get("response_schema"):
            config_kwargs["response_schema"] = kwargs.get("response_schema")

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
                "gemini-3.6-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-flash-lite-latest",
            ]
        active_model = candidate_models[0]

        def _build_model_config(model_name: str):
            per_model_kwargs = dict(config_kwargs)
            if hasattr(types, "ThinkingConfig") and "lite" not in str(model_name or "").lower():
                # Apply per candidate model so a lite fallback never disables thinking on primary models
                if thinking_budget is not None:
                    try:
                        per_model_kwargs["thinking_config"] = types.ThinkingConfig(
                            thinking_budget=int(thinking_budget)
                        )
                    except Exception as e_tb:
                        logger.debug(
                            f"[AgentCore] Failed setting thinking_budget={thinking_budget}: {e_tb}"
                        )
                elif thinking_level:
                    try:
                        per_model_kwargs["thinking_config"] = types.ThinkingConfig(
                            thinking_level=str(thinking_level).lower()
                        )
                    except Exception as e_tl:
                        logger.debug(
                            f"[AgentCore] Failed setting thinking_level={thinking_level}: {e_tl}"
                        )
            return types.GenerateContentConfig(**per_model_kwargs)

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
                record_prompt_cache_telemetry("gemini", active_model, response)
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
                    results = self.registry.execute_parallel(
                        [(tc["name"], tc["input"]) for tc in tool_calls]
                    )
                    for tc, result in zip(tool_calls, results):
                        fn_responses.append(
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name=tc["name"],
                                    response={"result": result},
                                )
                            )
                        )
                else:
                    for tc in tool_calls:
                        _print_tool_call(tc["name"], tc["input"])
                        result = self.registry.execute(tc["name"], tc["input"])
                        fn_responses.append(
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name=tc["name"],
                                    response={"result": result},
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


class GeminiVertexProvider(LLMProvider):
    """
    Google Gemini via Vertex AI — for Google Workspace / GCP customers.

    Access modes:
      - Google Workspace Business/Enterprise (includes Gemini Advanced + Vertex AI)
      - GCP project with Vertex AI API enabled
      - Authentication: Application Default Credentials (ADC)
        → Run: gcloud auth application-default login
        → Set: GOOGLE_CLOUD_PROJECT in .env

    This is the enterprise/subscription path for Gemini — no API key needed,
    billing goes through your GCP project.

    Install extras: pip install google-cloud-aiplatform

    Set AI_PROVIDER=gemini_subscription in .env
    """

    def __init__(self, model: str, registry: ToolRegistry, system_prompt: str) -> None:
        resolved = (
            model
            or os.environ.get("GEMINI_MODEL")
            or os.environ.get("AI_MODEL")
            or GEMINI_DEFAULT_MODEL
        )
        super().__init__(resolved, registry, system_prompt)
        self._project = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
        self._location = os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1")

        try:
            import vertexai
            from vertexai.generative_models import GenerativeModel, FunctionDeclaration, Tool

            self._GenerativeModel = GenerativeModel
            self._FunctionDeclaration = FunctionDeclaration
            self._Tool = Tool

            if not self._project:
                raise RuntimeError(
                    "GOOGLE_CLOUD_PROJECT not set.\n"
                    "Run: gcloud config set project <PROJECT_ID>\n"
                    "and add GOOGLE_CLOUD_PROJECT=<id> to .env"
                )

            vertexai.init(project=self._project, location=self._location)

            tools = self._build_vertex_tools()
            self._model_obj = GenerativeModel(
                model_name=self.model or "gemini-3.7-flash",
                system_instruction=self.system_prompt,
                tools=[tools] if tools else [],
            )

        except ImportError:
            raise RuntimeError(
                "google-cloud-aiplatform not installed.\nRun: pip install google-cloud-aiplatform"
            )

    @property
    def provider_name(self) -> str:
        return f"Google Vertex AI / {self.model or 'gemini-3.7-flash'} ({self._project})"

    def _build_vertex_tools(self, include: list[str] | set[str] | None = None):
        declarations = []
        for t in self.registry.anthropic_schema(include=include):
            declarations.append(
                self._FunctionDeclaration(
                    name=t["name"],
                    description=t["description"],
                    parameters=t.get("input_schema", {}),
                )
            )
        return self._Tool(function_declarations=declarations) if declarations else None

    def chat(
        self,
        messages: list[dict],
        stream: bool = True,
        tool_names: list[str] | set[str] | None = None,
        enable_tools: bool = True,
        **kwargs,
    ) -> str:
        """Same agentic loop as GeminiProvider, using Vertex AI client."""
        gemini_history = (
            GeminiProvider._to_gemini_history(messages[:-1]) if len(messages) > 1 else []
        )
        last_msg = messages[-1]["content"] if messages else ""

        chat_session = self._model_obj.start_chat(history=gemini_history)
        current_input = last_msg
        final_text = ""

        for _ in range(MAX_TOOL_ROUNDS):
            try:
                response = chat_session.send_message(current_input)
            except Exception as e:
                return f"[Vertex AI error: {e}]"

            tool_calls, text_parts = [], []
            for part in response.candidates[0].content.parts:
                if part.function_call.name:
                    fc = part.function_call
                    tool_calls.append({"name": fc.name, "input": dict(fc.args)})
                elif part.text:
                    text_parts.append(part.text)

            text = "".join(text_parts)

            if tool_calls:
                if text:
                    console.print(text, highlight=False)

                from vertexai.generative_models import Part

                fn_responses = []
                for tc in tool_calls:
                    _print_tool_call(tc["name"], tc["input"])
                    result = self.registry.execute(tc["name"], tc["input"])
                    fn_responses.append(
                        Part.from_function_response(
                            name=tc["name"],
                            response={"result": result},
                        )
                    )
                current_input = fn_responses
            else:
                final_text = text
                if stream:
                    console.print(final_text, highlight=False)
                break
        else:
            final_text = "[Agent hit tool-round limit]"

        return final_text


# ── Provider factory ───────────────────────────────────────────


def _build_custom_openai_provider(
    prov_name: str, model: str | None, registry: ToolRegistry, sys_prompt: str
) -> LLMProvider | None:
    """Build OpenAI-compatible providers: NVIDIA, Groq, DeepSeek, OpenRouter, Ollama."""
    if prov_name == PROVIDER_OLLAMA:
        base = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1")
        mdl = model or os.environ.get("OLLAMA_MODEL", OLLAMA_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key="ollama")
    if prov_name == PROVIDER_NVIDIA:
        base = os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1")
        key = os.environ.get("NVIDIA_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        mdl = model or os.environ.get("NVIDIA_MODEL", NVIDIA_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    if prov_name == PROVIDER_GROQ:
        base = os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
        key = os.environ.get("GROQ_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        mdl = model or os.environ.get("GROQ_MODEL", GROQ_DEFAULT_MODEL)
        # Ensure active Groq candidate models are in the fallback chain (Speed + Reasoning + Tools)
        fallbacks = [
            "openai/gpt-oss-120b",
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-20b",
        ]
        models_list = [m.strip() for m in mdl.split(",") if m.strip()]
        for fb in fallbacks:
            if fb not in models_list:
                models_list.append(fb)
        mdl = ",".join(models_list)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    if prov_name == PROVIDER_DEEPSEEK:
        base = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
        key = os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        mdl = model or os.environ.get("DEEPSEEK_MODEL", DEEPSEEK_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    if prov_name == PROVIDER_OPENROUTER:
        base = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
        key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        mdl = model or os.environ.get("OPENROUTER_MODEL", OPENROUTER_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    if prov_name == PROVIDER_CEREBRAS:
        base = os.environ.get("CEREBRAS_BASE_URL", "https://api.cerebras.ai/v1")
        key = os.environ.get("CEREBRAS_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        mdl = model or os.environ.get("CEREBRAS_MODEL", CEREBRAS_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    if prov_name == PROVIDER_SAMBANOVA:
        base = os.environ.get("SAMBANOVA_BASE_URL", "https://api.sambanova.ai/v1")
        key = os.environ.get("SAMBANOVA_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        mdl = model or os.environ.get("SAMBANOVA_MODEL", SAMBANOVA_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    if prov_name == PROVIDER_GITHUB:
        base = os.environ.get("GITHUB_BASE_URL", "https://models.inference.ai.azure.com")
        key = os.environ.get("GITHUB_TOKEN") or os.environ.get("GITHUB_API_KEY", "")
        mdl = model or os.environ.get("GITHUB_MODEL", GITHUB_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    if prov_name == PROVIDER_DEEPINFRA:
        base = os.environ.get("DEEPINFRA_BASE_URL", "https://api.deepinfra.com/v1/openai")
        key = os.environ.get("DEEPINFRA_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        mdl = model or os.environ.get("DEEPINFRA_MODEL", DEEPINFRA_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    if prov_name == PROVIDER_TOGETHER:
        base = os.environ.get("TOGETHER_BASE_URL", "https://api.together.xyz/v1")
        key = os.environ.get("TOGETHER_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        mdl = model or os.environ.get("TOGETHER_MODEL", TOGETHER_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    if prov_name == PROVIDER_CLOUDFLARE:
        account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
        base = os.environ.get(
            "CLOUDFLARE_BASE_URL",
            f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1"
            if account_id
            else "https://api.cloudflare.com/client/v4/ai/v1",
        )
        key = os.environ.get("CLOUDFLARE_API_TOKEN") or os.environ.get("CLOUDFLARE_API_KEY", "")
        mdl = model or os.environ.get("CLOUDFLARE_MODEL", CLOUDFLARE_DEFAULT_MODEL)
        return OpenAIProvider(mdl, registry, sys_prompt, base_url=base, api_key=key)
    return None


def get_provider(
    provider: str | None = None,
    model: str | None = None,
    registry: ToolRegistry | None = None,
) -> LLMProvider:
    """
    Build the configured LLM provider.

    Provider resolution order:
      1. Explicit `provider` argument
      2. AI_PROVIDER env var / keychain
      3. Auto-detect from which keys/tokens are present in env
      4. If nothing found: interactive first-time setup menu

    If a saved provider fails (e.g. package not installed), the bad value is
    cleared from the keychain and the setup wizard runs automatically so the
    user can pick a working provider without ever seeing a raw traceback.
    """
    # Remember whether the caller explicitly specified a provider so we know
    # whether to propagate construction failures or silently recover.
    explicit_provider = bool(provider)

    chosen = provider or os.environ.get("AI_PROVIDER", "").lower()

    # If no explicit provider or saved provider has no key, check auto-detection
    if not chosen or (chosen == PROVIDER_ANTHROPIC and not _has_anthropic_key()):
        auto = _auto_detect_provider()
        if auto != PROVIDER_ANTHROPIC or _has_anthropic_key():
            chosen = auto

    # If still empty or anthropic without a key, run setup if interactive, else auto-detect or fail fast
    if (not chosen or chosen == PROVIDER_ANTHROPIC) and not _has_anthropic_key():
        import sys

        if sys.stdin and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
            chosen = _first_time_provider_setup()
        else:
            auto = _auto_detect_provider()
            chosen = auto if auto != PROVIDER_ANTHROPIC else "none"

    if chosen == "none":
        raise RuntimeError(
            "No AI provider configured.\n"
            "Run credentials setup → AI Provider or set GEMINI_API_KEY / OPENAI_API_KEY in .env."
        )

    if model:
        chosen_model = model
    elif chosen == os.environ.get("AI_PROVIDER", "").lower() and os.environ.get("AI_MODEL"):
        chosen_model = os.environ.get("AI_MODEL")
    else:
        chosen_model = _default_model(chosen)

    # Build registry & system prompt only after a concrete provider is resolved.
    reg = registry or build_registry()
    system = build_system_prompt()

    dispatch = {
        PROVIDER_ANTHROPIC: AnthropicProvider,
        PROVIDER_OPENAI: OpenAIProvider,
        PROVIDER_GEMINI: GeminiProvider,
        PROVIDER_CLAUDE_CLI: ClaudeCLIProvider,
        PROVIDER_OPENAI_SUB: OpenAISubscriptionProvider,
        PROVIDER_GEMINI_SUB: GeminiVertexProvider,
        PROVIDER_OLLAMA: None,  # handled specially below
    }

    def _build_provider(prov_name, model, registry, sys_prompt):
        """Construct a provider, with special handling for Ollama and NVIDIA."""
        custom = _build_custom_openai_provider(prov_name, model, registry, sys_prompt)
        if custom is not None:
            return custom
        prov_cls = dispatch.get(prov_name, AnthropicProvider)
        return prov_cls(model, registry, sys_prompt)

    try:
        primary = _build_provider(chosen, chosen_model, reg, system)
        if not explicit_provider:
            fallbacks = _build_fallback_fast_providers(chosen, reg, system)
            if fallbacks:
                return CascadingLLMProvider([primary] + fallbacks)
        return primary
    except RuntimeError as exc:
        if explicit_provider:
            raise

        first_line = str(exc).splitlines()[0]
        console.print(
            f"\n[yellow]⚠  Saved AI provider [bold]{chosen!r}[/bold] is unavailable:[/yellow]"
            f" {first_line}\n"
            "[dim]Clearing saved provider and running one-time setup...[/dim]\n"
        )
        _clear_saved_provider()

        chosen = _first_time_provider_setup()
        if chosen == "none":
            raise RuntimeError(
                "No AI provider configured.\n"
                "Run [bold]credentials setup[/bold] → AI Provider to set one up."
            ) from exc

        return _build_provider(chosen, _default_model(chosen), reg, system)


def _has_anthropic_key() -> bool:
    """Check whether an Anthropic API key is available without prompting."""
    from config.credentials import _kr_get

    return bool(os.environ.get("ANTHROPIC_API_KEY") or _kr_get("ANTHROPIC_API_KEY"))


def _clear_saved_provider() -> None:
    """
    Remove AI_PROVIDER from the OS keychain and the current process environment.

    Called when a saved provider fails to construct (e.g. required package not
    installed) so the next call to get_provider() doesn't keep hitting the same
    broken value.
    """
    try:
        from config.credentials import _kr_set

        _kr_set("AI_PROVIDER", "")  # blank it — falsy, so load_all() won't set os.environ
    except Exception as e_suppressed:
        logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")
    os.environ.pop("AI_PROVIDER", None)


def _first_time_provider_setup() -> str:
    """
    First-time AI provider setup — shown when no provider is configured.

    Saves the choice to the OS keychain so it's never asked again.
    Returns the chosen provider name string.
    """
    import sys

    if (
        not sys.stdin
        or not getattr(sys.stdin, "isatty", lambda: False)()
        or os.environ.get("CHANAKYA_TESTING") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("DEPLOY_MODE") == "test"
    ):
        return "none"

    import shutil
    from rich.console import Console
    from rich.panel import Panel
    from rich.prompt import Prompt
    from config.credentials import _kr_set

    _c = Console()

    # Check what's available to inform the menu
    has_claude_cli = bool(shutil.which("claude") or shutil.which("claude-code"))

    subscription_hint = (
        "[bold green]✓ claude CLI detected[/bold green]"
        if has_claude_cli
        else "[dim](install: npm i -g @anthropic-ai/claude-code)[/dim]"
    )

    _c.print()
    _c.print(
        Panel(
            "\n"
            "  No AI provider configured yet. Pick one to continue:\n\n"
            f"  [cyan][1][/cyan] [bold]Claude subscription[/bold]  {subscription_hint}\n"
            "       Use your Claude Pro or Max plan — no API costs.\n\n"
            "  [cyan][2][/cyan] [bold]Claude API key[/bold]  [dim](console.anthropic.com)[/dim]\n"
            "       Pay-per-use. Claude Haiku is very cheap for trading analysis.\n\n"
            "  [cyan][3][/cyan] [bold]Gemini (Google)[/bold]  [dim][green]Free tier available — aistudio.google.com[/green][/dim]\n"
            "       Gemini 2.5 Pro is free with generous rate limits.\n\n"
            "  [cyan][4][/cyan] [bold]OpenAI (GPT-4o)[/bold]  [dim](platform.openai.com)[/dim]\n"
            "       Pay-per-use API key.\n\n"
            "  [cyan][5][/cyan] ChatGPT Plus subscription  "
            "[dim](session token, unofficial)[/dim]\n\n"
            "  [cyan][6][/cyan] Skip AI for now\n",
            title="[bold yellow]🤖  AI Provider Setup[/bold yellow]",
            border_style="yellow",
            padding=(0, 2),
        )
    )

    choice = Prompt.ask(
        "  [bold]Choose[/bold]",
        choices=["1", "2", "3", "4", "5", "6"],
        default="1" if has_claude_cli else "3",
    )

    def _save(key: str, value: str) -> None:
        _kr_set(key, value)
        os.environ[key] = value

    if choice == "1":
        if not has_claude_cli:
            _c.print(
                "\n  [yellow]claude CLI not found.[/yellow]  Install it first:\n"
                "    npm install -g @anthropic-ai/claude-code\n"
                "    claude login\n\n"
                "  Falling back to Gemini free tier for now.\n"
            )
            _save("AI_PROVIDER", PROVIDER_GEMINI)
            return PROVIDER_GEMINI
        _save("AI_PROVIDER", PROVIDER_CLAUDE_CLI)
        _c.print("  [green]✓ Using Claude subscription (claude CLI)[/green]\n")
        return PROVIDER_CLAUDE_CLI

    elif choice == "2":
        from config.credentials import get_credential

        api_key = get_credential(
            "ANTHROPIC_API_KEY", "Anthropic API Key", secret=True, required=False
        )
        if api_key:
            _save("AI_PROVIDER", PROVIDER_ANTHROPIC)
            _c.print("  [green]✓ Using Anthropic API[/green]\n")
            return PROVIDER_ANTHROPIC
        _c.print("  [yellow]No key entered — skipping AI.[/yellow]\n")
        _save("AI_PROVIDER", "none")
        return "none"

    elif choice == "3":
        from config.credentials import get_credential

        api_key = get_credential(
            "GEMINI_API_KEY", "Google Gemini API Key", secret=True, required=False
        )
        if api_key:
            _save("AI_PROVIDER", PROVIDER_GEMINI)
            _c.print(
                "  [green]✓ Using Gemini.[/green]  "
                "[dim]Get a free key at aistudio.google.com[/dim]\n"
            )
            return PROVIDER_GEMINI
        _c.print("  [yellow]No key entered — skipping AI.[/yellow]\n")
        _save("AI_PROVIDER", "none")
        return "none"

    elif choice == "4":
        from config.credentials import get_credential

        api_key = get_credential("OPENAI_API_KEY", "OpenAI API Key", secret=True, required=False)
        if api_key:
            _save("AI_PROVIDER", PROVIDER_OPENAI)
            _c.print("  [green]✓ Using OpenAI GPT-4o[/green]\n")
            return PROVIDER_OPENAI
        _c.print("  [yellow]No key entered — skipping AI.[/yellow]\n")
        _save("AI_PROVIDER", "none")
        return "none"

    elif choice == "5":
        _c.print(
            "\n  [dim]Get token: chatgpt.com → F12 DevTools → Application → Cookies[/dim]\n"
            "  [dim]→ __Secure-next-auth.session-token[/dim]\n"
        )
        from config.credentials import get_credential

        token = get_credential(
            "OPENAI_SESSION_TOKEN", "ChatGPT Session Token", secret=True, required=False
        )
        if token:
            _save("AI_PROVIDER", PROVIDER_OPENAI_SUB)
            _c.print("  [green]✓ Using ChatGPT Plus subscription[/green]\n")
            return PROVIDER_OPENAI_SUB
        _c.print("  [yellow]No token entered — skipping AI.[/yellow]\n")
        _save("AI_PROVIDER", "none")
        return "none"

    else:  # skip
        _c.print("  [dim]AI skipped for this session.[/dim]\n")
        return "none"


def _auto_detect_provider() -> str:
    """
    Infer provider from environment — whichever credentials are present and valid.

    Priority order (most explicit intent first):
      1. Explicit API keys — user clearly set these for this app
      2. claude CLI binary — present means Claude subscription is available
      3. Session tokens — slightly less reliable
      4. GOOGLE_CLOUD_PROJECT — too ambient (Claude Code, gcloud, etc. set this
         even without user intent to use Gemini), so it's last
    """
    env = os.environ
    from config.credentials import _is_placeholder, get_credential

    def _has_key(k: str) -> bool:
        if k in env:
            v = env.get(k, "")
        elif os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
            v = ""
        else:
            v = get_credential(k, required=False)
        return bool(v and v.strip() and not _is_placeholder(v))

    # Gemini native key is high-priority institutional multimodal engine
    if _has_key("GEMINI_API_KEY") or _has_key("GEMINI_API_KEYS") or _has_key("GOOGLE_API_KEY"):
        return PROVIDER_GEMINI

    # High-speed specialized & frontier providers
    if _has_key("ANTHROPIC_API_KEY"):
        return PROVIDER_ANTHROPIC
    if _has_key("OPENAI_API_KEY"):
        return PROVIDER_OPENAI
    if _has_key("GROQ_API_KEY"):
        return PROVIDER_GROQ
    if _has_key("DEEPSEEK_API_KEY"):
        return PROVIDER_DEEPSEEK
    if _has_key("NVIDIA_API_KEY"):
        return PROVIDER_NVIDIA
    if _has_key("OPENROUTER_API_KEY"):
        return PROVIDER_OPENROUTER
    if _has_key("CEREBRAS_API_KEY"):
        return PROVIDER_CEREBRAS
    if _has_key("SAMBANOVA_API_KEY"):
        return PROVIDER_SAMBANOVA
    if _has_key("DEEPINFRA_API_KEY"):
        return PROVIDER_DEEPINFRA
    if _has_key("TOGETHER_API_KEY"):
        return PROVIDER_TOGETHER
    if env.get("CLOUDFLARE_API_TOKEN") or env.get("CLOUDFLARE_API_KEY"):
        return PROVIDER_CLOUDFLARE

    # Ollama: check if OLLAMA_BASE_URL is set or if ollama is running locally
    if env.get("OLLAMA_BASE_URL") or env.get("OLLAMA_MODEL"):
        return PROVIDER_OLLAMA

    # claude CLI binary — skip filesystem PATH probe under automated test runners
    if (
        os.environ.get("CHANAKYA_TESTING") != "1"
        and "PYTEST_CURRENT_TEST" not in os.environ
        and os.environ.get("DEPLOY_MODE") != "test"
    ):
        import shutil

        if shutil.which("claude") or shutil.which("claude-code"):
            return PROVIDER_CLAUDE_CLI

    # Less-reliable ambient signals
    if env.get("OPENAI_SESSION_TOKEN"):
        return PROVIDER_OPENAI_SUB

    # GOOGLE_CLOUD_PROJECT is set by many tools (gcloud, Claude Code workspace,
    # GCP VMs, etc.) — only use it as fallback, not auto-trigger
    if env.get("GOOGLE_CLOUD_PROJECT") and env.get("GOOGLE_APPLICATION_CREDENTIALS"):
        return PROVIDER_GEMINI_SUB

    return PROVIDER_ANTHROPIC  # triggers first-time setup via _first_time_provider_setup


def _default_model(provider: str) -> str:
    if provider == PROVIDER_OPENAI:
        return os.environ.get("OPENAI_MODEL", OPENAI_DEFAULT_MODEL)
    if provider == PROVIDER_NVIDIA:
        return os.environ.get("NVIDIA_MODEL", NVIDIA_DEFAULT_MODEL)
    if provider == PROVIDER_GROQ:
        return os.environ.get("GROQ_MODEL", GROQ_DEFAULT_MODEL)
    if provider == PROVIDER_DEEPSEEK:
        return os.environ.get("DEEPSEEK_MODEL", DEEPSEEK_DEFAULT_MODEL)
    if provider == PROVIDER_OPENROUTER:
        return os.environ.get("OPENROUTER_MODEL", OPENROUTER_DEFAULT_MODEL)
    if provider == PROVIDER_CEREBRAS:
        return os.environ.get("CEREBRAS_MODEL", CEREBRAS_DEFAULT_MODEL)
    if provider == PROVIDER_SAMBANOVA:
        return os.environ.get("SAMBANOVA_MODEL", SAMBANOVA_DEFAULT_MODEL)
    if provider == PROVIDER_GITHUB:
        return os.environ.get("GITHUB_MODEL", GITHUB_DEFAULT_MODEL)
    if provider == PROVIDER_DEEPINFRA:
        return os.environ.get("DEEPINFRA_MODEL", DEEPINFRA_DEFAULT_MODEL)
    if provider == PROVIDER_TOGETHER:
        return os.environ.get("TOGETHER_MODEL", TOGETHER_DEFAULT_MODEL)
    if provider == PROVIDER_CLOUDFLARE:
        return os.environ.get("CLOUDFLARE_MODEL", CLOUDFLARE_DEFAULT_MODEL)
    if provider in (PROVIDER_GEMINI, PROVIDER_GEMINI_SUB):
        return os.environ.get("GEMINI_MODEL") or os.environ.get("AI_MODEL") or GEMINI_DEFAULT_MODEL
    if provider == PROVIDER_OLLAMA:
        return os.environ.get("OLLAMA_MODEL", OLLAMA_DEFAULT_MODEL)
    return os.environ.get("ANTHROPIC_MODEL", ANTHROPIC_DEFAULT_MODEL)


# ── Trading Agent ──────────────────────────────────────────────


class TradingAgent:
    """
    Stateful trading agent: manages conversation history, routes messages
    through the configured LLM provider, and handles tool execution.

    Supports hot-switching providers mid-session (history preserved).

    Usage:
        agent = TradingAgent()
        agent.chat("Analyse RELIANCE for me")
        agent.chat("What's the options chain saying?")
        agent.switch_provider("openai")
        agent.chat("Give me a second opinion")
    """

    def __init__(
        self,
        provider: str | None = None,
        model: str | None = None,
        stream: bool = True,
    ) -> None:
        self._registry = build_registry()
        self._stream = stream
        self._history: list[dict] = []

        self._provider = get_provider(provider=provider, model=model, registry=self._registry)

        try:
            console.print(
                f"\n[dim]🤖  AI: {self._provider.provider_name}[/dim]",
                highlight=False,
            )
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

    # ── Public API ────────────────────────────────────────────

    def chat(self, user_message: str) -> str:
        """
        Send a message, run the agentic loop, return the response.
        Response is also printed live to the terminal.
        """
        self._history.append(_user_msg(user_message))

        try:
            console.print()
            console.rule("[bold cyan]Agent[/bold cyan]", style="cyan dim")
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

        try:
            response = self._provider.chat(
                messages=self._history,
                stream=self._stream,
            )
            # If the provider returned an internal error message string
            if response.startswith("[") and (
                "error" in response.lower() or "failed" in response.lower()
            ):
                raise RuntimeError(response)
        except Exception as exc:
            try:
                from engine.telemetry import EVENT_LLM_FAILOVER, record_event

                record_event(
                    event_type=EVENT_LLM_FAILOVER,
                    component="trading_agent",
                    action_taken="Falling back to deterministic quantitative analysis engine",
                    reason=str(exc)[:120],
                    severity="WARNING",
                )
            except Exception as e_suppressed:
                logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")
            response = self._fallback_chat(user_message, str(exc))

        self._history.append(_assistant_msg(response))

        try:
            console.rule(style="cyan dim")
            console.print()
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

        return response

    @staticmethod
    def _extract_symbol(text: str) -> str:
        """Extract a stock symbol from user text."""
        return extract_symbol(text)

    def _fallback_chat(self, user_message: str, error_reason: str = "") -> str:
        """
        Deterministic quantitative fallback when LLMs are unavailable or encountering errors.
        Extracts stock symbols or market context and generates institutional real-market data.
        """

        # Extract symbol
        symbol = self._extract_symbol(user_message)

        if symbol:
            # Fetch live market data
            q_res = self._registry.execute("get_quote", {"instruments": [f"NSE:{symbol}"]})
            quote = q_res.get(f"NSE:{symbol}") or q_res.get(symbol) or {}
            ltp = float(quote.get("last_price") or quote.get("close") or 0.0)
            chg = float(quote.get("change") or 0.0)
            chg_pct = float(quote.get("change_pct") or 0.0)
            vol = int(quote.get("volume") or 0)

            # Fetch technical analysis
            t_res = self._registry.execute(
                "technical_analyse", {"symbol": symbol, "exchange": "NSE"}
            )
            rsi = t_res.get("rsi")
            sup = float(t_res.get("support") or (round(ltp * 0.97, 2) if ltp else 0.0))
            res = float(t_res.get("resistance") or (round(ltp * 1.03, 2) if ltp else 0.0))
            ema20 = t_res.get("ema_20")
            ema50 = t_res.get("ema_50")

            # Determine posture
            is_bullish = bool((rsi and rsi >= 50) or (ema20 and ltp >= ema20) or chg >= 0)
            verdict = "BUY" if is_bullish else "SELL"
            posture = (
                "BULLISH MARKUP / ACCUMULATION" if is_bullish else "BEARISH PRESSURE / DISTRIBUTION"
            )

            # Compute mathematically verified R-multiples
            if is_bullish:
                sl = sup if (0 < sup < ltp) else round(ltp * 0.98, 2)
                risk = round(ltp - sl, 2) if ltp > sl else round(ltp * 0.02, 2)
                t1 = round(ltp + 2.0 * risk, 2)
                t2 = round(ltp + 3.5 * risk, 2)
                strat = "SWING_DELIVERY (MOMENTUM)"
            else:
                sl = res if res > ltp else round(ltp * 1.02, 2)
                risk = round(sl - ltp, 2) if sl > ltp else round(ltp * 0.02, 2)
                t1 = round(ltp - 2.0 * risk, 2)
                t2 = round(ltp - 3.5 * risk, 2)
                strat = "INTRADAY / F&O SHORT"

            pct_1 = round(((t1 - ltp) / ltp) * 100, 2) if ltp else 0.0
            pct_2 = round(((t2 - ltp) / ltp) * 100, 2) if ltp else 0.0

            clean_err = (
                error_reason.split(":")[-1].strip() if error_reason else "LLM Provider Unavailable"
            )

            return (
                f"> ℹ️ **Quantitative Intelligence Engine (Real-Time Fallback)**\n"
                f"> *Note: AI reasoning provider fallback triggered ({clean_err}). Instant quantitative analysis computed below from live market feeds.*\n\n"
                f"### 📊 Institutional Market Briefing: **{symbol}**\n\n"
                f"**Market Snapshot**:\n"
                f"- **Last Traded Price (LTP)**: ₹{ltp:,.2f} ({chg:+.2f} / {chg_pct:+.2f}%)\n"
                f"- **Daily Volume**: {vol:,} shares\n"
                f"- **RSI (14)**: {f'{rsi:.1f}' if rsi else 'N/A'}\n"
                f"- **Key Moving Averages**: EMA 20 = {f'₹{ema20:,.2f}' if ema20 else 'N/A'}, EMA 50 = {f'₹{ema50:,.2f}' if ema50 else 'N/A'}\n"
                f"- **Quantitative Posture**: `{posture}`\n\n"
                f"### 🎯 Quant Trade Setup ({verdict}):\n"
                f"- **Strategy**: `{strat}`\n"
                f"- **Entry Level**: ₹{ltp:,.2f}\n"
                f"- **SL**: ₹{sl:,.2f} (Risk $1R = ₹{risk:,.2f}$)\n"
                f"- **T1 (2.0R)**: ₹{t1:,.2f} ({pct_1:+.2f}%)\n"
                f"- **T2 (3.5R)**: ₹{t2:,.2f} ({pct_2:+.2f}%)\n"
                f"- **R:R**: `1:2.0` (T1) / `1:3.5` (T2)\n\n"
                f"**Key Levels & Structure**:\n"
                f"- Major Structural Support: ₹{sup:,.2f}\n"
                f"- Major Overhead Resistance: ₹{res:,.2f}\n"
            )

        # General market overview fallback
        snap = self._registry.execute("get_market_snapshot", {})
        nifty = snap.get("nifty") or {}
        banknifty = snap.get("banknifty") or {}
        vix = snap.get("vix") or {}

        return (
            f"> ℹ️ **Quantitative Intelligence Engine**\n\n"
            f"**Market Status Overview**:\n"
            f"- **NIFTY 50**: ₹{nifty.get('last_price', 'N/A')} ({nifty.get('change_pct', 0.0):+.2f}%)\n"
            f"- **BANK NIFTY**: ₹{banknifty.get('last_price', 'N/A')} ({banknifty.get('change_pct', 0.0):+.2f}%)\n"
            f"- **INDIA VIX**: {vix.get('last_price', 'N/A')} ({vix.get('change_pct', 0.0):+.2f}%)\n\n"
            f"Type any command to run instant deep analysis:\n"
            f"- `analyze BAJAJ-AUTO` — Full Multi-Agent Debate\n"
            f"- `structure RELIANCE` — Smart Money Concepts & Order Blocks\n"
            f"- `top10` — Institutional Conviction Radar\n"
            f"- `rrg` — Sector Rotation Matrix\n"
        )

    def run_command(self, command: str, **template_vars) -> str:
        """
        Run a structured command prompt (morning_brief, analyze, strategy).
        One-shot — does NOT add to conversation history.
        """
        from agent.prompts import MORNING_BRIEF_PROMPT, ANALYZE_STOCK_PROMPT, STRATEGY_PROMPT

        templates = {
            "morning_brief": MORNING_BRIEF_PROMPT,
            "analyze": ANALYZE_STOCK_PROMPT,
            "strategy": STRATEGY_PROMPT,
        }

        tmpl = templates.get(command, command)
        prompt = tmpl.format(**template_vars) if template_vars else tmpl

        console.print()
        console.rule(
            f"[bold cyan]{command.replace('_', ' ').title()}[/bold cyan]",
            style="cyan dim",
        )

        response = self._provider.chat(
            messages=[_user_msg(prompt)],
            stream=self._stream,
        )

        console.rule(style="cyan dim")
        console.print()

        return response

    def run_multi_agent_analysis(
        self, symbol: str, exchange: str = "NSE", risk_debate: bool = False
    ) -> str:
        """
        Run multi-agent analysis pipeline: analysts + bull/bear debate + synthesis.

        Args:
            symbol:      Stock symbol e.g. RELIANCE
            exchange:    NSE (default) or BSE
            risk_debate: Enable the 3-way risk debate (aggressive/conservative/neutral)
                         after the investment debate. Adds 3 LLM calls. Default: False.

        Falls back to single-agent analysis if multi-agent fails.
        """
        try:
            from agent.multi_agent import MultiAgentAnalyzer

            analyzer = MultiAgentAnalyzer(
                registry=self._registry,
                llm_provider=self._provider,
                parallel=True,
                verbose=True,
                risk_debate=risk_debate,
            )
            result = analyzer.analyze(symbol, exchange)
            self._last_trade_plans = getattr(analyzer, "last_trade_plans", {})
            return result
        except Exception as exc:
            console.print(
                f"[yellow]Multi-agent pipeline failed: {exc}[/yellow]\n"
                "[dim]Falling back to single-agent analysis...[/dim]"
            )
            return self.run_command("analyze", symbol=symbol)

    def switch_provider(self, provider: str, model: str | None = None) -> None:
        """
        Hot-switch LLM provider mid-session and persist the choice to keychain.
        Conversation history is preserved; new provider picks up context.
        """
        self._provider = get_provider(provider=provider, model=model, registry=self._registry)

        # Save choice to keychain + env so it survives restarts
        try:
            from config.credentials import _kr_set

            _kr_set("AI_PROVIDER", provider)
            os.environ["AI_PROVIDER"] = provider
            if model:
                _kr_set("AI_MODEL", model)
                os.environ["AI_MODEL"] = model
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

        console.print(
            f"[green]✓ Switched to {self._provider.provider_name}[/green]"
            f" [dim](saved — will persist on restart)[/dim]"
        )

    def run_setup_wizard(self) -> None:
        """
        Re-run the interactive AI provider setup wizard.
        Updates the current session and saves the choice to keychain.
        """
        chosen = _first_time_provider_setup()
        if chosen and chosen != "none":
            try:
                self._provider = get_provider(provider=chosen, registry=self._registry)
                console.print(
                    f"\n[green]✓ Provider set to {self._provider.provider_name}[/green]"
                    f" [dim](saved to keychain)[/dim]\n"
                )
            except Exception as e:
                console.print(f"[yellow]Provider saved but could not activate: {e}[/yellow]")

    def clear_history(self) -> None:
        """Start a fresh conversation (clear history)."""
        self._history = []
        console.print("[dim]Conversation history cleared.[/dim]")

    def list_providers(self) -> None:
        """Print available providers and how to configure them."""
        console.print("\n[bold]Available AI providers:[/bold]")
        rows = [
            ("anthropic", "ANTHROPIC_API_KEY", "Claude API key"),
            ("claude_subscription", "claude CLI installed", "Claude Pro/Max subscription"),
            ("openai", "OPENAI_API_KEY", "OpenAI API key"),
            ("gemini", "GEMINI_API_KEY", "Google AI Studio key (free tier)"),
            ("ollama", "ollama running locally", "Local models (free, no key needed)"),
            ("openai_subscription", "OPENAI_SESSION_TOKEN", "ChatGPT Plus/Team (unofficial)"),
            ("gemini_subscription", "GOOGLE_CLOUD_PROJECT", "Vertex AI / GCP"),
        ]
        for name, cred, note in rows:
            active = "✓" if name == _infer_current_name(self._provider) else " "
            console.print(f"  [{active}] [cyan]{name:<22}[/cyan]  {cred:<28}  [dim]{note}[/dim]")

        # Show custom endpoint hint if OPENAI_BASE_URL is set
        base_url = os.environ.get("OPENAI_BASE_URL", "")
        if base_url:
            console.print(f"\n  [dim]Custom endpoint: {base_url}[/dim]")

        console.print(
            "\n  [bold]Switch provider:[/bold]\n"
            "    [cyan]provider setup[/cyan]               → guided wizard (saves to keychain)\n"
            "    [cyan]provider gemini[/cyan]              → switch directly (also saves)\n"
            "    [cyan]provider anthropic claude-opus-4-5[/cyan]  → switch + override model\n"
            "\n  [bold]Custom endpoint[/bold] (OpenRouter, Groq, etc.):\n"
            "    [cyan]credentials set OPENAI_BASE_URL[/cyan]  → set the base URL\n"
            "    [cyan]credentials set OPENAI_API_KEY[/cyan]   → set the API key\n"
            "    [cyan]provider openai[/cyan]               → switch to it\n"
        )

    @property
    def history(self) -> list[dict]:
        return list(self._history)

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name


# ── Helpers ────────────────────────────────────────────────────


def _infer_current_name(provider: LLMProvider) -> str:
    if isinstance(provider, AnthropicProvider):
        return PROVIDER_ANTHROPIC
    if isinstance(provider, OpenAIProvider):
        if provider._base_url and "11434" in provider._base_url:
            return PROVIDER_OLLAMA
        return PROVIDER_OPENAI
    if isinstance(provider, GeminiProvider):
        return PROVIDER_GEMINI
    if isinstance(provider, GeminiVertexProvider):
        return PROVIDER_GEMINI_SUB
    if isinstance(provider, ClaudeCLIProvider):
        return PROVIDER_CLAUDE_CLI
    if isinstance(provider, OpenAISubscriptionProvider):
        return PROVIDER_OPENAI_SUB
    return ""


def _format_tool_results_directly(collected: list[str], user_msg: str) -> str:
    """
    Format tool results for direct display without LLM synthesis.
    Used for simple data queries like "what is RELIANCE trading at?"
    """
    import re

    output_parts = []
    for result_xml in collected:
        # Extract tool name and JSON data
        name_match = re.search(r'name="([^"]+)"', result_xml)
        tool_name = name_match.group(1) if name_match else "data"

        # Extract JSON between tags
        json_match = re.search(r">\n(.*?)\n</tool_result>", result_xml, re.DOTALL)
        if not json_match:
            continue

        try:
            data = json.loads(json_match.group(1))
        except (json.JSONDecodeError, ValueError):
            continue

        if tool_name == "get_quote" and isinstance(data, dict):
            for key, quote in data.items():
                if isinstance(quote, dict):
                    sym = quote.get("symbol", key)
                    ltp = quote.get("last_price", 0)
                    chg = quote.get("change", 0)
                    chg_pct = quote.get("change_pct", 0)
                    vol = quote.get("volume", 0)
                    emoji = "📈" if chg >= 0 else "📉"
                    output_parts.append(
                        f"{emoji} {sym}\n"
                        f"  LTP     : ₹{ltp:,.2f}\n"
                        f"  Change  : {chg:+.2f} ({chg_pct:+.2f}%)\n"
                        f"  Open    : ₹{quote.get('open', 0):,.2f}\n"
                        f"  High    : ₹{quote.get('high', 0):,.2f}\n"
                        f"  Low     : ₹{quote.get('low', 0):,.2f}\n"
                        f"  Volume  : {vol:,}"
                    )

        elif tool_name == "get_market_snapshot" and isinstance(data, dict):
            nifty = data.get("nifty", {})
            bnf = data.get("banknifty", {})
            vix = data.get("vix", {})
            posture = data.get("posture", "")
            output_parts.append(
                f"🇮🇳 Market Snapshot\n"
                f"  NIFTY     : {nifty.get('ltp', 0):,.0f} ({nifty.get('change_pct', 0):+.2f}%)\n"
                f"  BANKNIFTY : {bnf.get('ltp', 0):,.0f} ({bnf.get('change_pct', 0):+.2f}%)\n"
                f"  VIX       : {vix.get('ltp', 0):.1f}\n"
                f"  Posture   : {posture}\n"
                f"  {data.get('posture_reason', '')}"
            )

        elif tool_name == "get_vix" and isinstance(data, dict):
            vix_val = data.get("vix", 0)
            output_parts.append(f"⚡ India VIX: {vix_val:.1f}")

        else:
            # Generic: just pretty-print the JSON
            output_parts.append(f"[{tool_name}]\n{json.dumps(data, indent=2, default=str)[:500]}")

    return "\n\n".join(output_parts) if output_parts else "No data returned."


def _print_tool_call(name: str, args: dict) -> None:
    """Subtle tool-call indicator in the terminal."""
    args_str = ", ".join(f"{k}={json.dumps(v)}" for k, v in args.items()) if args else ""
    try:
        console.print(
            f"  [dim cyan]⚙  {name}({args_str})[/dim cyan]",
            highlight=False,
        )
    except Exception:
        try:
            console.print(
                f"  [dim cyan]>  {name}({args_str})[/dim cyan]",
                highlight=False,
            )
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")


# ── Dual LLM routing helpers (#91) ────────────────────────────


def get_deep_provider(
    registry: "ToolRegistry | None" = None,
) -> "LLMProvider":
    """
    Build the deep reasoning provider.

    Uses AI_DEEP_PROVIDER + AI_DEEP_MODEL env vars, falling back to
    AI_PROVIDER + AI_MODEL if the deep-specific vars aren't set.

    This provider is used for: bull/bear debate, risk debate, synthesis.
    """
    deep_prov = os.environ.get("AI_DEEP_PROVIDER") or os.environ.get("AI_PROVIDER", "")
    if not deep_prov:
        deep_prov = _auto_detect_provider()

    deep_model = (
        os.environ.get("AI_DEEP_MODEL")
        or (os.environ.get("NVIDIA_MODEL") if deep_prov == PROVIDER_NVIDIA else None)
        or (os.environ.get("GROQ_MODEL") if deep_prov == PROVIDER_GROQ else None)
        or (os.environ.get("DEEPSEEK_MODEL") if deep_prov == PROVIDER_DEEPSEEK else None)
        or (os.environ.get("OPENROUTER_MODEL") if deep_prov == PROVIDER_OPENROUTER else None)
        or (os.environ.get("OPENAI_MODEL") if deep_prov == PROVIDER_OPENAI else None)
        or (os.environ.get("ANTHROPIC_MODEL") if deep_prov == PROVIDER_ANTHROPIC else None)
        or (
            os.environ.get("GEMINI_MODEL")
            if deep_prov in (PROVIDER_GEMINI, PROVIDER_GEMINI_SUB)
            else None
        )
        or _default_model(deep_prov)
    )
    primary = get_provider(provider=deep_prov, model=deep_model, registry=registry)
    reg = registry or build_registry()
    system = build_system_prompt()
    fallbacks = _build_fallback_fast_providers(deep_prov, reg, system)
    if fallbacks:
        return CascadingLLMProvider([primary] + fallbacks)
    return primary


def _build_fallback_fast_providers(
    exclude_prov: str, registry: ToolRegistry, system: str
) -> list[LLMProvider]:
    """Build secondary fast LLM providers available in the environment for resilient failover."""
    env = os.environ
    from config.credentials import _is_placeholder, get_credential

    def _has(k: str) -> bool:
        v = env.get(k) or get_credential(k, required=False)
        return bool(v and v.strip() and not _is_placeholder(v))

    fallbacks: list[LLMProvider] = []

    # Gemini Flash is premier high-throughput fast fallback (sub-400ms, massive RPM)
    if exclude_prov not in (PROVIDER_GEMINI, PROVIDER_GEMINI_SUB) and (
        _has("GEMINI_API_KEY") or _has("GEMINI_API_KEYS") or _has("GOOGLE_API_KEY")
    ):
        try:
            gem_model = (
                os.environ.get("GEMINI_FAST_MODEL")
                or os.environ.get("GEMINI_MODEL")
                or GEMINI_DEFAULT_MODEL
            )
            fallbacks.append(GeminiProvider(gem_model, registry, system))
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

    # NVIDIA NIM fallback
    if exclude_prov != PROVIDER_NVIDIA and _has("NVIDIA_API_KEY"):
        try:
            p = _build_custom_openai_provider(PROVIDER_NVIDIA, None, registry, system)
            if p:
                fallbacks.append(p)
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

    # OpenRouter fallback
    if exclude_prov != PROVIDER_OPENROUTER and _has("OPENROUTER_API_KEY"):
        try:
            p = _build_custom_openai_provider(PROVIDER_OPENROUTER, None, registry, system)
            if p:
                fallbacks.append(p)
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

    # Groq fallback if primary was something else
    if exclude_prov != PROVIDER_GROQ and _has("GROQ_API_KEY"):
        try:
            p = _build_custom_openai_provider(PROVIDER_GROQ, None, registry, system)
            if p:
                fallbacks.append(p)
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

    # Cerebras & SambaNova free ultra-fast fallbacks when configured
    for opt_prov, opt_key in (
        (PROVIDER_CEREBRAS, "CEREBRAS_API_KEY"),
        (PROVIDER_SAMBANOVA, "SAMBANOVA_API_KEY"),
    ):
        if exclude_prov != opt_prov and _has(opt_key):
            try:
                p = _build_custom_openai_provider(opt_prov, None, registry, system)
                if p:
                    fallbacks.append(p)
            except Exception as e_suppressed:
                logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")

    return fallbacks


_fast_provider_cache: tuple[tuple, Any] | None = None


def get_fast_provider(
    registry: "ToolRegistry | None" = None,
    deep_provider: "LLMProvider | None" = None,
) -> "LLMProvider":
    """
    Build the fast extraction provider.

    Uses AI_FAST_PROVIDER + AI_FAST_MODEL env vars.
    Falls back to `deep_provider` if the fast-specific vars aren't set —
    ensuring zero breaking change for existing callers.

    This provider is used for: news sentiment classification, signal extraction.

    Args:
        registry:      ToolRegistry (built if None)
        deep_provider: The deep provider to fall back to if fast not configured.
                       If None, calls get_provider() as fallback.

    Returns:
        A fast LLMProvider, or deep_provider if fast not configured.
    """
    global _fast_provider_cache

    fast_prov = os.environ.get("AI_FAST_PROVIDER", "")
    fast_model = os.environ.get("AI_FAST_MODEL", "")

    # Fast-path cache when deep_provider is not custom-injected
    if deep_provider is None:
        cache_key = (
            fast_prov,
            fast_model,
            os.environ.get("AI_PROVIDER", ""),
            os.environ.get("GROQ_MODEL", ""),
            os.environ.get("GEMINI_MODEL", ""),
            id(registry) if registry is not None else 0,
        )
        if _fast_provider_cache is not None and _fast_provider_cache[0] == cache_key:
            return _fast_provider_cache[1]

    # No fast config → return deep provider (zero cost, zero breaking change)
    if not fast_prov and not fast_model:
        if deep_provider is not None:
            return deep_provider
        return build_provider_from_env(registry=registry)

    # Build fast provider with overridden env
    reg = registry or build_registry()
    system = build_system_prompt()

    chosen_prov = fast_prov or os.environ.get("AI_PROVIDER", PROVIDER_ANTHROPIC)
    chosen_model = fast_model or _default_model(chosen_prov)

    dispatch = {
        PROVIDER_ANTHROPIC: AnthropicProvider,
        PROVIDER_OPENAI: OpenAIProvider,
        PROVIDER_GEMINI: GeminiProvider,
        PROVIDER_CLAUDE_CLI: ClaudeCLIProvider,
        PROVIDER_GEMINI_SUB: GeminiVertexProvider,
        PROVIDER_OLLAMA: None,
    }

    try:
        primary = _build_custom_openai_provider(chosen_prov, chosen_model, reg, system)
        if primary is None:
            prov_cls = dispatch.get(chosen_prov, AnthropicProvider)
            primary = prov_cls(chosen_model, reg, system)

        # Collect available secondary fallback providers configured in .env
        fallbacks = _build_fallback_fast_providers(chosen_prov, reg, system)
        if (
            deep_provider is not None
            and deep_provider not in fallbacks
            and deep_provider != primary
        ):
            fallbacks.append(deep_provider)

        result_provider = CascadingLLMProvider([primary] + fallbacks) if fallbacks else primary
        if deep_provider is None:
            _fast_provider_cache = (cache_key, result_provider)
        return result_provider
    except Exception:
        # If fast provider fails to build, fall back to deep
        if deep_provider is not None:
            return deep_provider
        return get_provider(registry=registry)


# ── Singleton access ───────────────────────────────────────────

_agent_instance: TradingAgent | None = None


def get_agent(
    provider: str | None = None,
    model: str | None = None,
    force_new: bool = False,
) -> TradingAgent:
    """
    Return the shared TradingAgent singleton (creates it on first call).
    Pass force_new=True to create a fresh agent (e.g., after login).
    """
    global _agent_instance
    if _agent_instance is None or force_new:
        _agent_instance = TradingAgent(provider=provider, model=model)
    return _agent_instance


def ensure_ai_provider_configured() -> None:
    """
    Check whether an AI provider is already configured; if not, run the
    first-time setup wizard immediately.

    Called at startup (before the REPL) so the user is prompted once, cleanly,
    rather than mid-session when they first type `analyze`.
    """
    chosen = os.environ.get("AI_PROVIDER", "").lower() or _auto_detect_provider()
    if chosen == PROVIDER_ANTHROPIC and not _has_anthropic_key():
        _first_time_provider_setup()


# Backward-compatibility aliases
build_fast_provider_from_env = get_fast_provider
build_provider_from_env = get_provider
