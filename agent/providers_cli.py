"""
agent/providers_cli.py
──────────────────────
Claude CLI subscription provider and deprecated OpenAI session-token provider.
Extracted from agent/core.py.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess

from agent.providers_base import (
    ANTHROPIC_DEFAULT_MODEL,
    LLMProvider,
    _format_tool_results_directly,
    _print_tool_call,
    console,
)
from agent.symbol_extractor import _STOCK_NAMES, extract_symbol
from agent.tools import ToolRegistry

logger = logging.getLogger(__name__)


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
      OPENAI_MODEL=gpt-6-luna

    Option B — OpenRouter (free tier available, full tool calling):
      AI_PROVIDER=openai
      OPENAI_BASE_URL=https://openrouter.ai/api/v1
      OPENAI_API_KEY=sk-or-...         (from openrouter.ai)
      OPENAI_MODEL=openai/gpt-6-luna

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
        "      OPENAI_MODEL=openai/gpt-6-luna\n\n"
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
            "model": self.model or "gpt-6-luna",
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
