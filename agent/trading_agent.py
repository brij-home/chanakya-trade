"""
agent/trading_agent.py
──────────────────────
Stateful TradingAgent managing conversation history and hot-swapping LLM providers.
Extracted from agent/core.py.
"""

from __future__ import annotations

import logging
import os
import sys

from agent.providers_base import (
    _assistant_msg,
    _user_msg,
    console,
)
from agent.symbol_extractor import extract_symbol
from agent.tools import build_registry

logger = logging.getLogger(__name__)


def _resolve_core(name: str, fallback):
    mod = sys.modules.get("agent.core")
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return fallback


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
        self._registry = _resolve_core("build_registry", build_registry)()
        self._stream = stream
        self._history: list[dict] = []

        from agent.core import get_provider as _gp

        self._provider = _resolve_core("get_provider", _gp)(
            provider=provider, model=model, registry=self._registry
        )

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
        from agent.core import get_provider as _gp

        self._provider = _resolve_core("get_provider", _gp)(
            provider=provider, model=model, registry=self._registry
        )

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
        from agent.core import _first_time_provider_setup as _ftps
        from agent.core import get_provider as _gp

        chosen = _resolve_core("_first_time_provider_setup", _ftps)()
        if chosen and chosen != "none":
            try:
                self._provider = _resolve_core("get_provider", _gp)(
                    provider=chosen, registry=self._registry
                )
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
        from agent.core import _infer_current_name as _icn

        infer_fn = _resolve_core("_infer_current_name", _icn)
        for name, cred, note in rows:
            active = "✓" if name == infer_fn(self._provider) else " "
            console.print(f"  [{active}] [cyan]{name:<22}[/cyan]  {cred:<28}  [dim]{note}[/dim]")

        # Show custom endpoint hint if OPENAI_BASE_URL is set
        base_url = os.environ.get("OPENAI_BASE_URL", "")
        if base_url:
            console.print(f"\n  [dim]Custom endpoint: {base_url}[/dim]")

        console.print(
            "\n  [bold]Switch provider:[/bold]\n"
            "    [cyan]provider setup[/cyan]               → guided wizard (saves to keychain)\n"
            "    [cyan]provider gemini[/cyan]              → switch directly (also saves)\n"
            "    [cyan]provider anthropic claude-sonnet-5-5[/cyan]  → switch + override model\n"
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
