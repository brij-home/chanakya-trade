"""
web/routers/skills_settings_export.py
─────────────────────────────────────
Telegram status, LLM provider inspection/switch, post-analysis followup chat,
PDF export, plain-English explain, settings GET/POST, and backtest report endpoints.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from web.routers.common import skill_err as _err, skill_ok as _ok
from web.services.chat_sessions import _chat_sessions

logger = logging.getLogger("chanakya.web.skills.settings_export")
router = APIRouter()


# ── Telegram ──────────────────────────────────────────────────


@router.get("/telegram/status")
def skill_telegram_status():
    """Get Telegram bot connection status."""
    try:
        import os

        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        configured = bool(token)
        running = False
        try:
            from bot.telegram_bot import _bot_running

            running = _bot_running
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        return {
            "status": "ok",
            "data": {
                "configured": configured,
                "running": running,
                "token_hint": f"...{token[-6:]}" if token else None,
            },
        }
    except Exception as e:
        raise _err(str(e))


# ── Provider ──────────────────────────────────────────────────


@router.post("/provider")
def skill_provider():
    """Get current AI provider information."""
    try:
        import os

        provider = os.environ.get("AI_PROVIDER", "anthropic")
        model = os.environ.get("AI_MODEL", "")
        available = []
        if os.environ.get("ANTHROPIC_API_KEY"):
            available.append("anthropic")
        if os.environ.get("OPENAI_API_KEY"):
            available.append("openai")
        if os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"):
            available.append("gemini")
        available.append("ollama")  # always available if installed
        return {
            "status": "ok",
            "data": {"current": provider, "model": model, "available": available},
        }
    except Exception as e:
        raise _err(str(e))


class ProviderSwitchRequest(BaseModel):
    provider: str
    model: Optional[str] = None


@router.post("/provider/switch")
def skill_provider_switch(req: ProviderSwitchRequest):
    """Switch the active AI provider (takes effect for next request)."""
    try:
        import os

        valid = {
            "anthropic",
            "openai",
            "gemini",
            "ollama",
            "claude_subscription",
            "openai_subscription",
        }
        if req.provider not in valid:
            raise _err(f"Unknown provider '{req.provider}'. Valid: {', '.join(sorted(valid))}", 400)
        os.environ["AI_PROVIDER"] = req.provider
        if req.model:
            os.environ["AI_MODEL"] = req.model
        return {
            "status": "ok",
            "data": {
                "current": req.provider,
                "model": req.model or os.environ.get("AI_MODEL", ""),
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


# ── Post-analysis follow-up chat (#103) ───────────────────────


class AnalyzeFollowupRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"
    question: str
    session_id: str = "default"
    context: dict = {}  # analysts, synthesis_text, report from the completed analysis


@router.post("/analyze/followup")
async def analyze_followup(req: AnalyzeFollowupRequest):
    """
    Answer a follow-up question about a completed analysis.

    Primes a TradingAgent session with the analyst verdicts and synthesis,
    then asks the user's question. The same session_id maintains conversation
    history so follow-up turns stay in context.

    Send the full analysis context on the first question; for follow-ups in
    the same session you can omit it (the agent remembers).
    """
    try:
        from agent.core import get_provider

        # Unique session per symbol so the LLM remembers the analysis context
        session_key = f"followup_{req.symbol}_{req.exchange}_{req.session_id}"

        # If new analysis context is provided, always create a fresh session
        # so a second analyze of the same symbol gets fresh context (not stale)
        has_new_context = bool(
            req.context.get("analysts")
            or req.context.get("synthesis_text")
            or req.context.get("report")
        )
        if _chat_sessions.get(session_key) is None or has_new_context:
            # Build a system message from the primed context
            analysts = req.context.get("analysts", [])
            synthesis_text = req.context.get("synthesis_text") or ""
            report = req.context.get("report") or ""

            ctx_lines = [
                f"You are a trading analysis assistant in follow-up mode for {req.symbol} ({req.exchange}).",
                f"All follow-up questions are about {req.symbol} unless the user explicitly names another stock.",
                f"Interpret all industry terms, product names, and business concepts in the context of {req.symbol}'s business — "
                f"for example, 'AI deals' means {req.symbol}'s AI contracts and partnerships, not a stock ticker called AI.",
                f"Be concise, direct, and always ground your answer in {req.symbol}'s specific situation.",
            ]
            if analysts or synthesis_text or report:
                ctx_lines.append(
                    f"\nThe following multi-agent analysis was just completed for {req.symbol} ({req.exchange}):\n"
                )
                if analysts:
                    ctx_lines.append("Analyst verdicts:")
                    for a in analysts:
                        verdict = a.get("verdict", "")
                        conf = a.get("confidence", "")
                        name = a.get("name", "")
                        ctx_lines.append(f"  • {name}: {verdict} ({conf}%)")
                        for pt in a.get("key_points") or []:
                            ctx_lines.append(f"    - {pt}")
                if synthesis_text:
                    ctx_lines.append(f"\nFund Manager Synthesis:\n{synthesis_text}")
                if report:
                    ctx_lines.append(
                        f"\nFull Report:\n{report[:3000]}"
                    )  # cap to avoid token overflow
                ctx_lines.append("\nUse the analysis above as your primary source of truth.")

            system_msg = "\n".join(ctx_lines)
            # Store session as dict with system prompt and message history
            # LRU store handles max-size eviction automatically.
            _chat_sessions.set(
                session_key,
                {
                    "system": system_msg,
                    "history": [],
                },
            )

        session = _chat_sessions.get(session_key)

        # Build messages: system + history + new question
        session["history"].append({"role": "user", "content": req.question})
        if len(session["history"]) > 20:
            session["history"] = session["history"][-20:]

        # Direct LLM call — empty registry so NO tools are available
        from agent.core import ToolRegistry

        provider = get_provider(registry=ToolRegistry())
        messages = [
            {"role": "system", "content": session["system"]},
        ] + session["history"]

        response = provider.chat(messages=messages, stream=False)

        session["history"].append({"role": "assistant", "content": response})
        if len(session["history"]) > 20:
            session["history"] = session["history"][-20:]

        return {
            "status": "ok",
            "data": {
                "response": response,
                "symbol": req.symbol,
                "session_id": session_key,
                "history_length": len(session["history"]),
            },
        }
    except Exception as e:
        raise _err(str(e))


# ── PDF Export ────────────────────────────────────────────────


class ExportPdfRequest(BaseModel):
    content: str
    title: str = "ChanakyaTrade Report"


@router.post("/export-pdf")
def skill_export_pdf(req: ExportPdfRequest):
    """
    Export analysis text to a PDF and return binary download.
    Returns 503 if fpdf2 is not installed.
    """
    try:
        from engine.output import export_to_pdf
        from fastapi.responses import Response

        filepath = export_to_pdf(req.content, title=req.title)
        if not filepath:
            raise HTTPException(
                status_code=503,
                detail="fpdf2 not installed. Run: pip install fpdf2",
            )

        with open(filepath, "rb") as f:
            pdf_bytes = f.read()

        import os

        filename = os.path.basename(filepath)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    except ImportError as e:
        raise HTTPException(status_code=503, detail=f"fpdf2 not installed: {e}")
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


# ── Explain / Simplify ────────────────────────────────────────


class ExplainRequest(BaseModel):
    content: str
    session_id: str = "default"


@router.post("/explain")
def skill_explain(req: ExplainRequest):
    """
    Explain complex analysis in simple, plain-English terms.
    Uses LLM if configured; falls back to rule-based simplification.
    """
    try:
        from engine.output import explain_simply

        # Try to get the active LLM provider (optional — rule-based fallback if not set)
        llm_provider = None
        try:
            from agent.core import ToolRegistry, get_provider

            llm_provider = get_provider(registry=ToolRegistry())
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        simplified = explain_simply(req.content, llm_provider=llm_provider)
        return _ok({"simplified": simplified})
    except Exception as e:
        raise _err(str(e))


# ── Settings ──────────────────────────────────────────────────

# Keys that can be read/written via the settings endpoints.
# Secrets are masked on GET; all can be written via POST.
_SETTINGS_READABLE: list[tuple[str, bool]] = [
    # (env_key, is_secret)
    ("AI_PROVIDER", False),
    ("AI_MODEL", False),
    ("AI_FAST_PROVIDER", False),
    ("AI_FAST_MODEL", False),
    ("AI_DEEP_PROVIDER", False),
    ("AI_DEEP_MODEL", False),
    ("ANTHROPIC_API_KEY", True),
    ("OPENAI_API_KEY", True),
    ("OPENAI_BASE_URL", False),
    ("OPENAI_MODEL", False),
    ("GEMINI_API_KEY", True),
    ("GEMINI_MODEL", False),
    ("GEMINI_FAST_MODEL", False),
    ("GROQ_API_KEY", True),
    ("GROQ_MODEL", False),
    ("NVIDIA_API_KEY", True),
    ("NVIDIA_MODEL", False),
    ("OPENROUTER_API_KEY", True),
    ("OPENROUTER_MODEL", False),
    ("CEREBRAS_API_KEY", True),
    ("CEREBRAS_MODEL", False),
    ("SAMBANOVA_API_KEY", True),
    ("SAMBANOVA_MODEL", False),
    ("TRADING_MODE", False),
    ("TOTAL_CAPITAL", False),
    ("TRADING_CAPITAL", False),
    ("DEFAULT_RISK_PCT", False),
    ("NEWSAPI_KEY", True),
    ("TELEGRAM_BOT_TOKEN", True),
    ("ALERT_ALLOWED_SEGMENTS", False),
]

_SETTINGS_ALLOWED_WRITE: set[str] = {k for k, _ in _SETTINGS_READABLE} - {"TRADING_MODE"}


class SettingsUpdateRequest(BaseModel):
    settings: dict[str, str]


@router.get("/settings")
def skill_settings_get():
    """Return current app configuration. Secrets are masked."""

    result: dict[str, object] = {}
    for key, is_secret in _SETTINGS_READABLE:
        val = os.environ.get(key, "")
        if is_secret:
            # Expose a boolean presence flag, not the value
            result[key.lower() + "_set"] = bool(val)
        else:
            result[key.lower()] = val

    return _ok(result)


@router.post("/settings")
def skill_settings_post(req: SettingsUpdateRequest):
    """Update app settings. Writes to os.environ + keychain."""

    disallowed = [k for k in req.settings if k not in _SETTINGS_ALLOWED_WRITE]
    if disallowed:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown or disallowed setting key(s): {disallowed}",
        )

    from config.credentials import set_credential
    from web.routers.onboarding_api import _validate_safe_provider_url

    updated = []
    for key, value in req.settings.items():
        clean_val = str(value).replace("\r", "").replace("\n", "")
        if key == "OPENAI_BASE_URL" and clean_val.strip():
            try:
                _validate_safe_provider_url(clean_val.strip())
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        set_credential(key, clean_val)
        os.environ[key] = clean_val
        if key == "ALERT_ALLOWED_SEGMENTS":
            try:
                from engine.alert_preferences import alert_preferences

                alert_preferences.set_allowed_segments(value)
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        updated.append(key)

    return _ok({"updated": updated})


# ── Backtest Report ───────────────────────────────────────────


class BacktestReportRequest(BaseModel):
    symbol: str
    strategies: list[str] = ["rsi"]
    period: str = "1y"
    exchange: str = "NSE"


@router.post("/backtest_report")
async def skill_backtest_report(req: BacktestReportRequest):
    """
    Run multiple strategies and return a self-contained HTML comparison report.
    Response includes the HTML inline in data.html and the saved file path.
    """

    def _run_all_backtests():
        from engine.backtest import run_backtest

        symbol = req.symbol.upper()
        results = []
        errors = []
        for strat in req.strategies:
            try:
                r = run_backtest(symbol=symbol, strategy_name=strat.lower(), period=req.period)
                results.append(r)
            except Exception as e:
                errors.append({"strategy": strat, "error": str(e)})
        return results, errors

    try:
        results, errors = await asyncio.to_thread(_run_all_backtests)
        if not results:
            raise HTTPException(status_code=500, detail=f"All strategies failed: {errors}")

        def _gen_report():
            from engine.backtest_report import generate_html_report
            import tempfile

            symbol = req.symbol.upper()
            with tempfile.NamedTemporaryFile(
                suffix=".html", delete=False, prefix=f"bt_{symbol}_"
            ) as f:
                tmp_path = f.name
            report_path = generate_html_report(results, output_path=tmp_path)
            return report_path, open(report_path).read()

        report_path, html_content = await asyncio.to_thread(_gen_report)
        return _ok(
            {
                "symbol": req.symbol.upper(),
                "strategies_run": [r.strategy_name for r in results],
                "errors": errors,
                "report_path": report_path,
                "html": html_content,
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))
