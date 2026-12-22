"""
agent/provider_setup.py
───────────────────────
Provider auto-detection, default model resolution, and first-time interactive setup.
Extracted from agent/core.py.
"""

from __future__ import annotations

import logging
import os

from agent.providers_base import (
    ANTHROPIC_DEFAULT_MODEL,
    CEREBRAS_DEFAULT_MODEL,
    CLOUDFLARE_DEFAULT_MODEL,
    DEEPINFRA_DEFAULT_MODEL,
    DEEPSEEK_DEFAULT_MODEL,
    GEMINI_DEFAULT_MODEL,
    GITHUB_DEFAULT_MODEL,
    GROQ_DEFAULT_MODEL,
    NVIDIA_DEFAULT_MODEL,
    OLLAMA_DEFAULT_MODEL,
    OPENAI_DEFAULT_MODEL,
    OPENROUTER_DEFAULT_MODEL,
    PROVIDER_ANTHROPIC,
    PROVIDER_CEREBRAS,
    PROVIDER_CLAUDE_CLI,
    PROVIDER_CLOUDFLARE,
    PROVIDER_DEEPINFRA,
    PROVIDER_DEEPSEEK,
    PROVIDER_GEMINI,
    PROVIDER_GEMINI_SUB,
    PROVIDER_GITHUB,
    PROVIDER_GROQ,
    PROVIDER_NVIDIA,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_SUB,
    PROVIDER_OPENROUTER,
    PROVIDER_SAMBANOVA,
    PROVIDER_TOGETHER,
    SAMBANOVA_DEFAULT_MODEL,
    TOGETHER_DEFAULT_MODEL,
)

logger = logging.getLogger(__name__)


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
            "       Gemini 3.8 Flash / 3.5 Flash-Lite with generous rate limits.\n\n"
            "  [cyan][4][/cyan] [bold]OpenAI (GPT-6 Luna)[/bold]  [dim](platform.openai.com)[/dim]\n"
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
            _c.print("  [green]✓ Using OpenAI GPT-6 Luna[/green]\n")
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

    # Low-latency Groq primary when configured (with Gemini/Anthropic/OpenAI fallback)
    if _has_key("GROQ_API_KEY"):
        return PROVIDER_GROQ

    # Gemini native key is high-priority multimodal fallback engine
    if _has_key("GEMINI_API_KEY") or _has_key("GEMINI_API_KEYS") or _has_key("GOOGLE_API_KEY"):
        return PROVIDER_GEMINI

    # High-speed specialized & frontier providers
    if _has_key("ANTHROPIC_API_KEY"):
        return PROVIDER_ANTHROPIC
    if _has_key("OPENAI_API_KEY"):
        return PROVIDER_OPENAI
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
