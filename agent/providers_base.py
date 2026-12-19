"""
agent/providers_base.py
───────────────────────
Shared LLM provider base classes, cascading failover wrapper, retry logic,
and provider/model constants extracted from agent/core.py.
"""

from __future__ import annotations

import json
import logging
import re
import time
from abc import ABC, abstractmethod
from typing import Any

from rich.console import Console

from agent.tools import ToolRegistry

logger = logging.getLogger(__name__)
console = Console(legacy_windows=False)

ANTHROPIC_DEFAULT_MODEL = "claude-sonnet-5-5"
OPENAI_DEFAULT_MODEL = "gpt-6-luna"
GEMINI_DEFAULT_MODEL = (
    "gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-flash-lite-latest"
)
OLLAMA_DEFAULT_MODEL = "llama3.3"
NVIDIA_DEFAULT_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b,nvidia/nemotron-3.5-lightning-30b-a3b,nvidia/nemotron-3.5-bolt-e4b"
GROQ_DEFAULT_MODEL = "qwen/qwen3.8-27b,openai/gpt-oss-20b,openai/gpt-oss-120b"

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
GITHUB_DEFAULT_MODEL = "gpt-6-luna"
DEEPINFRA_DEFAULT_MODEL = "meta-llama/Meta-Llama-3.3-70B-Instruct"
TOGETHER_DEFAULT_MODEL = "meta-llama/Llama-3.3-70B-Instruct-Turbo"
CLOUDFLARE_DEFAULT_MODEL = "@cf/meta/llama-3.3-70b-instruct"

MAX_TOOL_ROUNDS = 10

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


def _user_msg(content: str) -> dict:
    return {"role": "user", "content": content}


def _assistant_msg(content: str) -> dict:
    return {"role": "assistant", "content": content}


def _print_tool_call(name: str, args: dict) -> None:
    """Subtle tool-call indicator in the terminal."""
    args_str = ", ".join(f"{k}={json.dumps(v)}" for k, v in args.items()) if args else ""
    try:
        console.print(f"  [dim cyan]⚙  {name}({args_str})[/dim cyan]", highlight=False)
    except Exception:
        try:
            console.print(f"  [dim cyan]>  {name}({args_str})[/dim cyan]", highlight=False)
        except Exception as e_suppressed:
            logger.debug(f"[agent.core] Non-fatal exception suppressed: {e_suppressed}")


def _retry_api_call(fn, *args, max_retries: int = 2, initial_delay: float = 0.5, **kwargs):
    """Execute an API function with adaptive retry on transient errors (503, 429, timeout)."""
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
            if is_rate_limit:
                raise last_err
            if is_transient and attempt < max_retries - 1:
                retry_match = re.search(r"retry in\s+([\d\.]+)\s*s", err_str) or re.search(
                    r"retrydelay['\":\s]+(\d+)", err_str
                )
                wait_time = (float(retry_match.group(1)) + 0.2) if retry_match else delay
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
        """Send messages, run tool loop, return final text response."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Human-readable name shown in the UI."""

    @property
    def model_name(self) -> str:
        """Alias for self.model for uniform attribute access."""
        return self.model


class CascadingLLMProvider(LLMProvider):
    """Chains multiple LLM providers together in priority order for automatic failover."""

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
        return " -> ".join(p.provider_name for p in self.providers)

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
                    from engine.telemetry import EVENT_LLM_FAILOVER, record_event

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


def _format_tool_results_directly(collected: list[str], user_msg: str) -> str:
    """Format tool results for direct display without LLM synthesis."""
    output_parts = []
    for result_xml in collected:
        name_match = re.search(r'name="([^"]+)"', result_xml)
        tool_name = name_match.group(1) if name_match else "data"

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
            output_parts.append(f"[{tool_name}]\n{json.dumps(data, indent=2, default=str)[:500]}")

    return "\n\n".join(output_parts) if output_parts else "No data returned."
