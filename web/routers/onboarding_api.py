"""
web/routers/onboarding_api.py
─────────────────────────────
Modular FastAPI onboarding & credential setup endpoints extracted from web/api.py.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import shutil
import subprocess
import urllib.parse

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from config.paths import app_data_path
from market.http_pool import get_async_client
from web.auth import get_session, user_count

logger = logging.getLogger("chanakya.web.onboarding")

router = APIRouter(tags=["Onboarding"])


def _validate_safe_provider_url(url_str: str) -> str:
    """Validate AI provider URL against SSRF attacks (SEC-08)."""
    parsed = urllib.parse.urlparse(url_str)
    if parsed.scheme != "https":
        deploy_mode = os.environ.get("DEPLOY_MODE", "")
        is_hosted = deploy_mode not in ("", "desktop", "local", "test")
        if is_hosted or parsed.hostname not in ("localhost", "127.0.0.1"):
            raise ValueError(f"Insecure scheme '{parsed.scheme}'. Only HTTPS is permitted.")
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError("Invalid URL: missing hostname.")
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            deploy_mode = os.environ.get("DEPLOY_MODE", "")
            is_hosted = deploy_mode not in ("", "desktop", "local", "test")
            if is_hosted or not ip.is_loopback:
                raise ValueError(f"Access to private/internal IP {hostname} is blocked.")
    except ValueError as val_err:
        if "is blocked" in str(val_err):
            raise
        if hostname in ("instance-data", "metadata.google.internal") or hostname.endswith(
            ".internal"
        ):
            raise ValueError(f"Access to cloud metadata endpoint {hostname} is blocked.")
    return url_str


@router.get("/api/onboarding/status")
async def onboarding_status(request: Request):
    from config.credentials import _kr_get

    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")
    session_id = request.cookies.get("__Host-session_id") or request.cookies.get("session_id")
    session = get_session(session_id) if session_id else None
    is_authenticated = bool(session)

    ai_provider = os.environ.get("AI_PROVIDER") or _kr_get("AI_PROVIDER") or ""
    newsapi = bool(os.environ.get("NEWSAPI_KEY") or _kr_get("NEWSAPI_KEY"))
    onboarding_done = bool(os.environ.get("ONBOARDING_COMPLETE") or _kr_get("ONBOARDING_COMPLETE"))

    broker_connected = False
    try:
        from brokers.session import get_broker

        get_broker()
        broker_connected = True
    except Exception as e_suppressed:
        logger.debug(f"[web.onboarding] Non-fatal exception suppressed: {e_suppressed}")

    res = {
        "onboarding_complete": onboarding_done or bool(ai_provider),
        "ai_provider": ai_provider
        if (not is_hosted or is_authenticated or user_count() == 0)
        else ("configured" if ai_provider else ""),
        "newsapi_key_set": newsapi,
        "broker_connected": broker_connected,
    }
    if not is_hosted or is_authenticated or user_count() == 0:
        res["capital"] = os.environ.get("TOTAL_CAPITAL") or _kr_get("TOTAL_CAPITAL") or "200000"
        res["risk_pct"] = os.environ.get("DEFAULT_RISK_PCT") or _kr_get("DEFAULT_RISK_PCT") or "2"
        res["trading_mode"] = os.environ.get("TRADING_MODE") or _kr_get("TRADING_MODE") or "PAPER"
    return res


class CredentialRequest(BaseModel):
    key: str
    value: str


@router.post("/api/onboarding/credential")
async def onboarding_set_credential(req: CredentialRequest):
    from config.credentials import set_credential

    set_credential(req.key, req.value)
    return {"ok": True, "key": req.key}


class TestProviderRequest(BaseModel):
    provider: str
    api_key: str = ""
    model: str = ""


@router.post("/api/onboarding/test-provider")
async def onboarding_test_provider(req: TestProviderRequest):
    try:
        client = get_async_client()
        if req.provider == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models?key={req.api_key}"
            r = await client.get(url, timeout=10)
            if r.status_code == 200:
                return {"ok": True, "message": "Gemini API key is valid"}
            return {"ok": False, "error": f"Invalid key (HTTP {r.status_code})"}

        elif req.provider == "anthropic":
            r = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": req.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-haiku-4-5-20251001",
                    "max_tokens": 10,
                    "messages": [{"role": "user", "content": "Hi"}],
                },
                timeout=15,
            )
            if r.status_code == 200:
                return {"ok": True, "message": "Anthropic API key is valid"}
            return {"ok": False, "error": f"Invalid key (HTTP {r.status_code})"}

        elif req.provider == "openai":
            if req.model and req.model.startswith("http"):
                try:
                    base = _validate_safe_provider_url(req.model)
                except ValueError as ssrf_err:
                    return {"ok": False, "error": f"Invalid model URL: {ssrf_err}"}
            else:
                base = "https://api.openai.com/v1"
            r = await client.get(
                f"{base}/models",
                headers={"Authorization": f"Bearer {req.api_key}"},
                timeout=10,
            )
            if r.status_code == 200:
                return {"ok": True, "message": "OpenAI API key is valid"}
            return {"ok": False, "error": f"Invalid key (HTTP {r.status_code})"}

        elif req.provider == "ollama":
            r = await client.get("http://localhost:11434/api/tags", timeout=5)
            if r.status_code == 200:
                models = r.json().get("models", [])
                return {
                    "ok": True,
                    "message": f"Ollama running with {len(models)} models",
                }
            return {"ok": False, "error": "Ollama not running. Run: ollama serve"}

        else:
            return {"ok": False, "error": f"Unknown provider: {req.provider}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class SetupProviderRequest(BaseModel):
    provider: str
    step: str = "check"  # check | install | pull_model


@router.post("/api/onboarding/setup-provider")
async def onboarding_setup_provider(req: SetupProviderRequest):
    """Run setup commands for Ollama or Claude subscription (desktop only)."""
    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")
    if is_hosted and user_count() > 0:
        raise HTTPException(
            status_code=403,
            detail="Software installation/setup is strictly prohibited in hosted environments.",
        )

    try:
        if req.provider == "ollama":
            if req.step == "check":
                ollama_path = shutil.which("ollama")
                if ollama_path:
                    try:
                        r = await get_async_client().get(
                            "http://localhost:11434/api/tags", timeout=3
                        )
                        models = r.json().get("models", [])
                        return {
                            "ok": True,
                            "installed": True,
                            "running": True,
                            "models": [m["name"] for m in models],
                            "message": f"Ollama running with {len(models)} model(s)",
                        }
                    except Exception:
                        return {
                            "ok": True,
                            "installed": True,
                            "running": False,
                            "models": [],
                            "message": "Ollama installed but not running. Starting...",
                            "next_step": "start",
                        }
                return {
                    "ok": True,
                    "installed": False,
                    "running": False,
                    "models": [],
                    "message": "Ollama not installed",
                    "next_step": "install",
                }

            elif req.step == "install":
                brew_path = shutil.which("brew")
                if not brew_path:
                    return {
                        "ok": False,
                        "error": "Homebrew not found. Install Ollama manually from https://ollama.com/download",
                        "download_url": "https://ollama.com/download",
                    }
                result = await asyncio.to_thread(
                    subprocess.run,
                    [brew_path, "install", "ollama"],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if result.returncode == 0:
                    return {
                        "ok": True,
                        "message": "Ollama installed successfully",
                        "output": result.stdout[-500:],
                        "next_step": "start",
                    }
                return {
                    "ok": False,
                    "error": f"Install failed: {result.stderr[-500:]}",
                }

            elif req.step == "start":
                subprocess.Popen(
                    ["ollama", "serve"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                await asyncio.sleep(2)
                return {"ok": True, "message": "Ollama started", "next_step": "pull_model"}

            elif req.step == "pull_model":
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["ollama", "pull", "llama3.1"],
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
                if result.returncode == 0:
                    return {
                        "ok": True,
                        "message": "Model llama3.1 downloaded",
                        "output": result.stdout[-500:],
                    }
                return {
                    "ok": False,
                    "error": f"Pull failed: {result.stderr[-500:]}",
                }

        elif req.provider == "claude_subscription":
            if req.step == "check":
                claude_path = shutil.which("claude")
                if claude_path:
                    result = await asyncio.to_thread(
                        subprocess.run,
                        [claude_path, "--version"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    return {
                        "ok": True,
                        "installed": True,
                        "message": f"Claude CLI found: {result.stdout.strip()}",
                    }
                npm_path = shutil.which("npm")
                return {
                    "ok": True,
                    "installed": False,
                    "npm_available": bool(npm_path),
                    "message": "Claude CLI not installed",
                    "next_step": "install",
                }

            elif req.step == "install":
                npm_path = shutil.which("npm")
                if not npm_path:
                    return {
                        "ok": False,
                        "error": "npm not found. Install Node.js from https://nodejs.org first.",
                    }
                result = await asyncio.to_thread(
                    subprocess.run,
                    [npm_path, "i", "-g", "@anthropic-ai/claude-code"],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if result.returncode == 0:
                    return {
                        "ok": True,
                        "message": "Claude CLI installed. Run 'claude login' in your terminal to authenticate.",
                        "output": result.stdout[-500:],
                        "needs_login": True,
                    }
                return {
                    "ok": False,
                    "error": f"Install failed: {result.stderr[-500:]}",
                }

        return {"ok": False, "error": f"Unknown provider: {req.provider}"}

    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Command timed out"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class TestNewsAPIRequest(BaseModel):
    key: str


@router.post("/api/onboarding/test-newsapi")
async def onboarding_test_newsapi(req: TestNewsAPIRequest):
    try:
        r = await get_async_client().get(
            f"https://newsapi.org/v2/top-headlines?country=in&pageSize=1&apiKey={req.key}",
            timeout=10,
        )
        if r.status_code == 200 and r.json().get("status") == "ok":
            return {"ok": True}
        return {"ok": False, "error": f"Invalid key (HTTP {r.status_code})"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class OnboardingCompleteRequest(BaseModel):
    capital: int = 200000
    risk_pct: float = 2.0
    trading_mode: str = "PAPER"


@router.post("/api/onboarding/complete")
async def onboarding_complete(req: OnboardingCompleteRequest):
    from config.credentials import set_credential

    if req.capital <= 0:
        raise HTTPException(status_code=422, detail="Capital must be a positive integer.")
    if not (0 < req.risk_pct <= 10.0):
        raise HTTPException(status_code=422, detail="Risk percentage must be between 0 and 10%.")

    clean_mode = req.trading_mode.strip().upper()
    if clean_mode not in ("PAPER", "SIMULATE", "DEMO", "OBSERVE", "LIVE"):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid trading mode '{clean_mode}' for onboarding. Allowed: PAPER, SIMULATE, DEMO, OBSERVE, LIVE.",
        )

    set_credential("TOTAL_CAPITAL", str(req.capital))
    risk_val = int(req.risk_pct) if req.risk_pct == int(req.risk_pct) else req.risk_pct
    set_credential("DEFAULT_RISK_PCT", str(risk_val))
    set_credential("ONBOARDING_COMPLETE", "1")
    os.environ["TRADING_MODE"] = clean_mode

    env_path = app_data_path(".env")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    if env_path.exists():
        lines = env_path.read_text().splitlines()

    for key, val in [
        ("TOTAL_CAPITAL", str(req.capital)),
        ("DEFAULT_RISK_PCT", str(req.risk_pct)),
        ("TRADING_MODE", req.trading_mode),
        ("ONBOARDING_COMPLETE", "1"),
        ("AI_PROVIDER", os.environ.get("AI_PROVIDER", "")),
        ("NEWSAPI_KEY", os.environ.get("NEWSAPI_KEY", "")),
    ]:
        if not val:
            continue
        found = False
        for i, line in enumerate(lines):
            if line.startswith(f"{key}="):
                lines[i] = f"{key}={val}"
                found = True
                break
        if not found:
            lines.append(f"{key}={val}")

    env_path.write_text("\n".join(lines) + "\n")

    return {"ok": True}
