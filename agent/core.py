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

import logging
import os
import sys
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
from agent.tools import build_registry, ToolRegistry
from config.credentials import get_credential, load_all, _is_placeholder

# Ensure .env and OS keychain credentials are fully loaded
if not os.environ.get("CHANAKYA_TESTING"):
    load_dotenv()
    load_all()

console = Console(legacy_windows=False)


from agent.provider_setup import (
    _auto_detect_provider as _auto_detect_provider,
    _clear_saved_provider as _clear_saved_provider,
    _default_model as _default_model,
    _first_time_provider_setup as _first_time_provider_setup,
    _has_anthropic_key as _has_anthropic_key,
)
from agent.providers_anthropic import AnthropicProvider as AnthropicProvider
from agent.providers_base import (
    ALL_PROVIDERS as ALL_PROVIDERS,
    ANTHROPIC_DEFAULT_MODEL as ANTHROPIC_DEFAULT_MODEL,
    CEREBRAS_DEFAULT_MODEL as CEREBRAS_DEFAULT_MODEL,
    CLOUDFLARE_DEFAULT_MODEL as CLOUDFLARE_DEFAULT_MODEL,
    DEEPINFRA_DEFAULT_MODEL as DEEPINFRA_DEFAULT_MODEL,
    DEEPSEEK_DEFAULT_MODEL as DEEPSEEK_DEFAULT_MODEL,
    GEMINI_DEFAULT_MODEL as GEMINI_DEFAULT_MODEL,
    GITHUB_DEFAULT_MODEL as GITHUB_DEFAULT_MODEL,
    GROQ_CORE_TOOLS as GROQ_CORE_TOOLS,
    GROQ_DEFAULT_MODEL as GROQ_DEFAULT_MODEL,
    MAX_TOOL_ROUNDS as MAX_TOOL_ROUNDS,
    NVIDIA_DEFAULT_MODEL as NVIDIA_DEFAULT_MODEL,
    OLLAMA_DEFAULT_MODEL as OLLAMA_DEFAULT_MODEL,
    OPENAI_DEFAULT_MODEL as OPENAI_DEFAULT_MODEL,
    OPENROUTER_DEFAULT_MODEL as OPENROUTER_DEFAULT_MODEL,
    PROVIDER_ANTHROPIC as PROVIDER_ANTHROPIC,
    PROVIDER_CEREBRAS as PROVIDER_CEREBRAS,
    PROVIDER_CLAUDE_CLI as PROVIDER_CLAUDE_CLI,
    PROVIDER_CLOUDFLARE as PROVIDER_CLOUDFLARE,
    PROVIDER_DEEPINFRA as PROVIDER_DEEPINFRA,
    PROVIDER_DEEPSEEK as PROVIDER_DEEPSEEK,
    PROVIDER_GEMINI as PROVIDER_GEMINI,
    PROVIDER_GEMINI_SUB as PROVIDER_GEMINI_SUB,
    PROVIDER_GITHUB as PROVIDER_GITHUB,
    PROVIDER_GROQ as PROVIDER_GROQ,
    PROVIDER_NVIDIA as PROVIDER_NVIDIA,
    PROVIDER_OLLAMA as PROVIDER_OLLAMA,
    PROVIDER_OPENAI as PROVIDER_OPENAI,
    PROVIDER_OPENAI_SUB as PROVIDER_OPENAI_SUB,
    PROVIDER_OPENROUTER as PROVIDER_OPENROUTER,
    PROVIDER_SAMBANOVA as PROVIDER_SAMBANOVA,
    PROVIDER_TOGETHER as PROVIDER_TOGETHER,
    SAMBANOVA_DEFAULT_MODEL as SAMBANOVA_DEFAULT_MODEL,
    TOGETHER_DEFAULT_MODEL as TOGETHER_DEFAULT_MODEL,
    CascadingLLMProvider as CascadingLLMProvider,
    LLMProvider as LLMProvider,
    _assistant_msg as _assistant_msg,
    _format_tool_results_directly as _format_tool_results_directly,
    _print_tool_call as _print_tool_call,
    _retry_api_call as _retry_api_call,
    _user_msg as _user_msg,
)
from agent.providers_cli import (
    ClaudeCLIProvider as ClaudeCLIProvider,
    OpenAISubscriptionProvider as OpenAISubscriptionProvider,
)
from agent.providers_gemini import (
    GeminiProvider as GeminiProvider,
    GeminiVertexProvider as GeminiVertexProvider,
    discover_available_gemini_models as discover_available_gemini_models,
)
from agent.providers_openai import OpenAIProvider as OpenAIProvider
from agent.symbol_extractor import (
    _STOCK_NAMES as _STOCK_NAMES,
    _get_nse_symbols as _get_nse_symbols,
    extract_symbol as extract_symbol,
)
from agent.trading_agent import TradingAgent as TradingAgent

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
