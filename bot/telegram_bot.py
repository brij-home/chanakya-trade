"""
bot/telegram_bot.py
───────────────────
Telegram bot for the ChanakyaTrade CLI platform.

Commands:
  /start          — Welcome + command list
  /quote SYM      — Live quote for a stock
  /analyze SYM    — Quick analysis (scorecard, no full debate)
  /brief          — Morning market brief
  /flows          — FII/DII flow intelligence
  /earnings       — Upcoming earnings calendar
  /events         — Event-driven strategy recommendations
  /macro          — USD/INR, crude, gold snapshot
  /alert SYM above 2800  — Set a price alert
  /alerts         — List active alerts
  /asymmetric     — Scan low risk : big reward setups (1:3+ R:R)
  /memory         — Recent trade analyses
  /pnl            — Portfolio P&L summary
  /help           — Command reference

Also receives push notifications:
  - Alert triggers (price/technical/conditional)
  - Morning brief (scheduled, if configured)

Setup:
  1. Create a bot via @BotFather on Telegram → get the token
  2. Save: credentials setup → Telegram Bot Token
  3. Start: `telegram` command in REPL, or `python -m bot.telegram_bot`

Install: pip install python-telegram-bot
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Optional

from dotenv import load_dotenv

from bot.alert_templates import (
    render_fno_alert,
    render_equity_alert,
    render_precursor_alert,
    render_asymmetric_alert,
    wrap_expandable_blockquote,
)

load_dotenv(Path(__file__).parent.parent / ".env")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_TG_HTTP_CLIENT_LOCK = threading.Lock()
_TG_HTTP_CLIENT: Any = None
_TG_CHAT_RETRY_LOCK = threading.Lock()
_TG_CHAT_RETRY_UNTIL: dict[str, float] = {}
try:
    import httpx as _httpx_boot

    _ORIG_HTTPX_POST: Any = _httpx_boot.post
except Exception:
    _ORIG_HTTPX_POST = None


def _get_telegram_http_client():
    import httpx

    global _TG_HTTP_CLIENT
    with _TG_HTTP_CLIENT_LOCK:
        if _TG_HTTP_CLIENT is None or getattr(_TG_HTTP_CLIENT, "is_closed", False):
            _TG_HTTP_CLIENT = httpx.Client(
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8)
            )
        return _TG_HTTP_CLIENT


def _telegram_post(
    url: str,
    *,
    json: dict[str, Any],
    timeout: float = 12.0,
    chat_id: Optional[str] = None,
):
    """Connection-pooled Telegram HTTP POST with shared per-chat 429 retry_after pacing."""
    import httpx

    chat_key = str(chat_id or (json or {}).get("chat_id") or "").strip()
    if chat_key:
        with _TG_CHAT_RETRY_LOCK:
            until = _TG_CHAT_RETRY_UNTIL.get(chat_key, 0.0)
            wait_sec = min(max(0.0, until - time.monotonic()), 15.0)
        if wait_sec > 0.0:
            time.sleep(wait_sec)

    if _ORIG_HTTPX_POST is not None and httpx.post is not _ORIG_HTTPX_POST:
        resp = httpx.post(url, json=json, timeout=timeout)
    else:
        resp = _get_telegram_http_client().post(url, json=json, timeout=timeout)

    if chat_key and getattr(resp, "status_code", 0) == 429:
        try:
            err_data = resp.json() or {}
            ra = float((err_data.get("parameters") or {}).get("retry_after", 5) or 5)
        except Exception:
            ra = 5.0
        capped = max(1.0, min(ra, 15.0))
        with _TG_CHAT_RETRY_LOCK:
            _TG_CHAT_RETRY_UNTIL[chat_key] = max(
                _TG_CHAT_RETRY_UNTIL.get(chat_key, 0.0), time.monotonic() + capped
            )
    return resp


try:
    from config.credentials import load_all as _load_keychain

    _load_keychain()
except Exception as e_suppressed:
    logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")

# Suppress chatty third-party loggers at import time so they never
# flood the REPL regardless of when the bot thread starts.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("telegram.ext").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("market.websocket").setLevel(logging.WARNING)
logging.getLogger("market").setLevel(logging.WARNING)


class _BotThreadFilter(logging.Filter):
    """
    Attached to the root logger's handlers.
    Only allows log records from the main thread (the REPL) through.
    All background threads (telegram-bot, executor pool, websocket, etc.)
    are silenced so their output never appears in the REPL.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return threading.current_thread().name == "MainThread"


class _BotThreadFileWrapper:
    """
    Wraps any file-like object and suppresses all writes from the
    telegram-bot thread at call time.

    Used in two places:
      1. Replaces sys.stdout so plain print() calls are silenced.
      2. Replaces the _file attribute on every existing Rich Console
         instance so that console.print() / progress spinners are
         silenced too (Rich stores a direct file reference at init time,
         so replacing sys.stdout alone is not enough).

    Thread-safe: the thread check happens at write time.
    """

    _bot_patched = True  # sentinel to avoid double-wrapping

    def __init__(self, wrapped: object) -> None:
        self._wrapped = wrapped

    def _is_bot_thread(self) -> bool:
        # Only the main thread (REPL) is allowed to produce terminal output.
        # All other threads (telegram-bot, executor pool, websocket, etc.)
        # are silenced.
        return threading.current_thread().name != "MainThread"

    def write(self, s: str) -> int:
        if self._is_bot_thread() or self._wrapped is None:
            return len(s) if isinstance(s, str) else 0
        return self._wrapped.write(s)  # type: ignore[union-attr]

    def flush(self) -> None:
        if not self._is_bot_thread() and self._wrapped is not None:
            self._wrapped.flush()  # type: ignore[union-attr]

    def __getattr__(self, name: str) -> object:
        return getattr(self._wrapped, name)


# ── Telegram → REPL status badge ─────────────────────────────

import functools
from bot.status import set_active, clear_active


def get_allowed_user_ids() -> set[str]:
    """Retrieve set of authorized Telegram user IDs from environment."""
    raw = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "")
    if not raw:
        return set()
    return {item.strip() for item in raw.replace(",", " ").split() if item.strip()}


def get_allowed_chat_ids() -> set[str]:
    """Retrieve set of authorized Telegram chat IDs from environment."""
    raw = os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "")
    if not raw:
        return set()
    return {item.strip() for item in raw.replace(",", " ").split() if item.strip()}


def is_telegram_authorized(update: Any) -> bool:
    """
    Check if the incoming Telegram update is from an authorized owner user or chat.
    Enforces owner allowlist (TELEGRAM_ALLOWED_USER_IDS / TELEGRAM_ALLOWED_CHAT_IDS).
    Fails closed if neither allowlist is configured or if user/chat does not match.
    """
    if update is None:
        return False

    allowed_users = get_allowed_user_ids()
    allowed_chats = get_allowed_chat_ids()

    # Fail-closed: If no allowlist is configured, reject all incoming interactions
    if not allowed_users and not allowed_chats:
        logger.warning(
            "[TelegramBot] Unauthorized interaction blocked: no TELEGRAM_ALLOWED_USER_IDS "
            "or TELEGRAM_ALLOWED_CHAT_IDS configured in environment."
        )
        return False

    user_id: Optional[str] = None
    chat_id: Optional[str] = None

    if hasattr(update, "effective_user") and update.effective_user:
        user_id = str(getattr(update.effective_user, "id", "") or "").strip()
    elif (
        hasattr(update, "message") and update.message and getattr(update.message, "from_user", None)
    ):
        user_id = str(getattr(update.message.from_user, "id", "") or "").strip()
    elif (
        hasattr(update, "callback_query")
        and update.callback_query
        and getattr(update.callback_query, "from_user", None)
    ):
        user_id = str(getattr(update.callback_query.from_user, "id", "") or "").strip()

    if hasattr(update, "effective_chat") and update.effective_chat:
        chat_id = str(getattr(update.effective_chat, "id", "") or "").strip()
    elif hasattr(update, "message") and update.message and getattr(update.message, "chat", None):
        chat_id = str(getattr(update.message.chat, "id", "") or "").strip()
    elif (
        hasattr(update, "callback_query")
        and update.callback_query
        and getattr(update.callback_query, "message", None)
    ):
        msg = update.callback_query.message
        if hasattr(msg, "chat") and msg.chat:
            chat_id = str(getattr(msg.chat, "id", "") or "").strip()

    if allowed_users and user_id and user_id in allowed_users:
        return True
    if allowed_chats and chat_id and chat_id in allowed_chats:
        return True

    logger.warning(
        f"[TelegramBot] Unauthorized interaction blocked: user_id='{user_id}', chat_id='{chat_id}'"
    )
    return False


def _track_command(func):
    """Decorator / middleware that authorizes updates and sets/clears the REPL status badge."""

    @functools.wraps(func)
    async def wrapper(update, context=None):
        if not is_telegram_authorized(update):
            logger.warning(
                f"[bot.telegram_bot] Unauthorized interaction rejected by middleware for {func.__name__}"
            )
            return None
        cmd_text = (
            update.message.text
            if (update and hasattr(update, "message") and update.message)
            else func.__name__
        )
        set_active(cmd_text)
        try:
            return await func(update, context)
        finally:
            clear_active()

    return wrapper


# ── Markdown → Telegram HTML helper ────────────────────────


def _md_to_html(text: str) -> str:
    """Convert common markdown to Telegram-compatible HTML.

    Handles: **bold**, *italic*, `code`, ```blocks```, ### headers,
    horizontal rules (━━━ / ---), and escapes HTML special chars first.
    """
    import re as _re

    # 1. Escape HTML special chars FIRST
    text = text.replace("&", "&amp;")
    text = text.replace("<", "&lt;")
    text = text.replace(">", "&gt;")

    # 2. Code blocks (``` ... ```) — must be before inline code
    text = _re.sub(r"```(?:\w*\n)?(.*?)```", r"<pre>\1</pre>", text, flags=_re.DOTALL)

    # 3. Inline code (`code`)
    text = _re.sub(r"`([^`]+)`", r"<code>\1</code>", text)

    # 4. Bold (**text**) — must be before italic
    text = _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)

    # 5. Italic (*text*) — but not **
    text = _re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<i>\1</i>", text)

    # 6. Headers (###, ##, #) — convert to bold
    text = _re.sub(r"^#{1,3}\s+(.+)$", r"<b>\1</b>", text, flags=_re.MULTILINE)

    # 7. Horizontal rules
    text = _re.sub(r"━{3,}", "—", text)
    text = _re.sub(r"^-{3,}$", "—", text, flags=_re.MULTILINE)

    return text


# ── Lazy imports to avoid startup overhead ───────────────────


def _get_telegram():
    try:
        from telegram import Update, Bot
        from telegram.ext import (
            ApplicationBuilder,
            CommandHandler,
            ContextTypes,
            MessageHandler,
            CallbackQueryHandler,
            filters,
        )

        return (
            Update,
            Bot,
            ApplicationBuilder,
            CommandHandler,
            ContextTypes,
            MessageHandler,
            CallbackQueryHandler,
            filters,
        )
    except ImportError:
        raise RuntimeError(
            "python-telegram-bot not installed. Run:\n  pip install python-telegram-bot"
        )


# ── Bot token management ─────────────────────────────────────


def _get_bot_token() -> str:
    """Get Telegram bot token from keychain or env."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        try:
            from config.credentials import _kr_get

            token = _kr_get("TELEGRAM_BOT_TOKEN") or ""
        except Exception as e_suppressed:
            logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN not set.\n"
            "1. Talk to @BotFather on Telegram → create a bot → copy the token\n"
            "2. Run: credentials setup → enter Telegram Bot Token\n"
            "   Or set TELEGRAM_BOT_TOKEN in .env"
        )
    return token


# Chat ID for push notifications (set on first /start)
_chat_id: Optional[int] = None

# Background bot thread — kept here to prevent starting duplicates
_bot_thread: Optional[threading.Thread] = None

# Bounded push notification executor to prevent thread explosion on alert storms
_push_executor: Optional[Any] = None
_push_lock = threading.Lock()
_ALLOW_TEST_DISPATCH = False


def _get_push_executor() -> Any:
    global _push_executor
    with _push_lock:
        if _push_executor is None or getattr(_push_executor, "_shutdown", False):
            import concurrent.futures

            _push_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=3, thread_name_prefix="tg-push"
            )
        return _push_executor


# Thread-local flag: set to True on any thread that should produce no output.
# Used to silence executor threads spawned by run_in_executor during analysis,
# which have a different name from "telegram-bot" and would otherwise bypass
# the _BotThreadFileWrapper name check.
_suppress_output = threading.local()
_CHAT_ID_FILE = os.path.expanduser("~/.trading_platform/telegram_chat_id")


def _save_chat_id(chat_id: int) -> None:
    global _chat_id
    _chat_id = chat_id
    try:
        os.makedirs(os.path.dirname(_CHAT_ID_FILE), exist_ok=True)
        with open(_CHAT_ID_FILE, "w") as f:
            f.write(str(chat_id))
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")


def _load_chat_id() -> Optional[int]:
    global _chat_id
    if _chat_id:
        return _chat_id
    env_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if env_id:
        try:
            _chat_id = int(env_id)
            return _chat_id
        except ValueError as e_suppressed:
            logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from config.credentials import _kr_get

        kr_id = _kr_get("TELEGRAM_CHAT_ID")
        if kr_id:
            _chat_id = int(kr_id.strip())
            return _chat_id
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
    try:
        with open(_CHAT_ID_FILE) as f:
            _chat_id = int(f.read().strip())
            return _chat_id
    except Exception:
        return None


# ── Command Handlers ─────────────────────────────────────────


async def cmd_start(update, context) -> None:
    """Handle /start and /help commands with grouped HTML reference."""
    chat = update.effective_chat
    if chat and chat.type == "private":
        _save_chat_id(chat.id)
        summary_card = (
            "🏛️ <b>ChanakyaTrade Terminal Bot</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "⚡ <b>Cockpit &amp; Execution:</b>\n"
            "  • /desk — Unified mode, token, P&amp;L, VIX &amp; radar pulse\n"
            "  • /pnl · /alerts · /flatten — Portfolio, active alerts &amp; emergency exit\n\n"
            "🔍 <b>Scanners &amp; Research:</b>\n"
            "  • /quote SYM · /conviction SYM · /analyze SYM\n"
            "  • /scan · /precursors · /dryup · /squeeze · /asymmetric\n"
            "  • /strikes · /orb · /quantradar · /movers\n\n"
            "🌍 <b>Macro, EOD &amp; Controls:</b>\n"
            "  • /brief · /flows · /macro · /earnings · /events · /eod\n"
            "  • /readiness · /filter · /snooze · /mute · /unmute"
        )
        details = wrap_expandable_blockquote(
            [
                "<b>Command Examples &amp; Details:</b>",
                "• <code>/quote NIFTY</code> or <code>/quote RELIANCE</code> — Live quote, day range &amp; VWAP",
                "• <code>/conviction NIFTY</code> — 12-factor score + zero-guesswork trade plan",
                "• <code>/eod [YYYY-MM-DD]</code> — 3-part EOD audit + 5-tab Excel workbook",
                "• <code>/dryup [FNO|ALL]</code> — Seller exhaustion accumulation radar",
                "• <code>/snooze NIFTY 60</code> — Silence new alert pushes for a symbol (mins)",
                "• <code>/alert RELIANCE above 2800</code> — Set custom price trigger",
                "• <code>/channels</code> · <code>/ping_all</code> · <code>/recalibrate</code> · <code>/memory</code>",
            ]
        )
        await update.message.reply_text(f"{summary_card}\n{details}", parse_mode="HTML")
    else:
        title = (chat.title if chat else "") or "Telegram Group"
        cid = chat.id if chat else "unknown"
        await update.message.reply_text(
            f"⚡ <b>{title}</b> connected to ChanakyaTrade Terminal!\n\n"
            f"Group Chat ID: <code>{cid}</code>\n"
            "Institutional F&amp;O signals and alerts are configured to stream here.",
            parse_mode="HTML",
        )


async def cmd_help(update, context) -> None:
    await cmd_start(update, context)


async def cmd_quote(update, context) -> None:
    """Handle /quote SYMBOL — supports equities, indices, F&O contracts, and MCX."""
    if not context.args:
        await update.message.reply_text("Usage: /quote RELIANCE (or NIFTY, BANKNIFTY, CRUDEOIL)")
        return

    raw_input = " ".join(context.args).strip().upper()
    try:
        from market.quotes import get_quote, normalize_instrument

        inst = normalize_instrument(raw_input) if ":" not in raw_input else raw_input
        quotes = get_quote([inst])
        q = quotes.get(inst) or (next(iter(quotes.values())) if quotes else None)
        if (not q or not q.last_price) and ":" in inst and not inst.startswith("NSE:"):
            fallback_inst = f"NSE:{raw_input}"
            quotes = get_quote([fallback_inst])
            q = quotes.get(fallback_inst)
            if q and q.last_price:
                inst = fallback_inst

        if q and q.last_price:
            venue = inst.split(":", 1)[0] if ":" in inst else "NSE"
            disp_sym = inst.split(":", 1)[1] if ":" in inst else raw_input
            chg = q.change or 0.0
            chg_pct = q.change_pct or 0.0
            chg_icon = "🟢" if chg >= 0 else "🔴"
            sign = "+" if chg >= 0 else ""

            low = q.low or q.last_price
            high = q.high or q.last_price
            ltp = q.last_price
            range_span = high - low
            pos_ratio = (ltp - low) / range_span if range_span > 0 else 0.5
            bar_len = 8
            dot_pos = min(max(int(round(pos_ratio * bar_len)), 0), bar_len)
            range_bar = "─" * dot_pos + "●" + "─" * (bar_len - dot_pos)

            card_lines = [
                f"📊 <b>{disp_sym}</b> · <code>{venue}</code>",
                f"<b>LTP:</b> <code>₹{ltp:,.2f}</code> ({chg_icon} <b>{sign}{chg_pct:.2f}%</b> · <code>{sign}{chg:,.2f}</code>)\n",
                f"<b>Day Range:</b> <code>₹{low:,.1f}</code> [{range_bar}] <code>₹{high:,.1f}</code>",
                f"<b>Open:</b> <code>₹{q.open:,.2f}</code> | <b>Vol:</b> <code>{q.volume:,.0f}</code>",
            ]
            if hasattr(q, "vwap") and q.vwap:
                card_lines.append(f"<b>VWAP:</b> <code>₹{q.vwap:,.2f}</code>")
            if getattr(q, "oi", None):
                card_lines.append(f"<b>OI:</b> <code>{int(q.oi):,}</code>")

            await update.message.reply_text("\n".join(card_lines), parse_mode="HTML")
        else:
            await update.message.reply_text(f"Could not get quote for {raw_input}")
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


# ── Slash command handlers extracted to bot/commands_*.py (re-exported at module bottom) ──


# ── Token validation ─────────────────────────────────────────


def validate_token(token: str) -> tuple[bool, str]:
    """
    Validate a bot token by calling the Telegram getMe API.

    Returns:
        (True,  "@username (Bot Name)")  on success
        (False, "error description")     on failure
    """
    try:
        import httpx

        resp = httpx.get(
            f"https://api.telegram.org/bot{token}/getMe",
            timeout=10,
        )
        data = resp.json()
        if data.get("ok"):
            info = data["result"]
            return True, f"@{info.get('username', '?')} ({info.get('first_name', '?')})"
        return False, data.get("description", "Unknown error from Telegram API")
    except Exception as e:
        return False, f"Could not reach Telegram: {e}"


def send_test_push(chat_id: Optional[int] = None, token: Optional[str] = None) -> bool:
    """
    Send a test message to verify the full setup is working.
    Uses the provided chat_id/token or falls back to stored values.
    Returns True if the message was delivered successfully.
    """
    cid = chat_id or _load_chat_id()
    if not cid:
        return False
    try:
        tok = token or _get_bot_token()
    except Exception:
        return False
    try:
        import httpx

        resp = httpx.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            json={
                "chat_id": cid,
                "text": (
                    "✅ ChanakyaTrade CLI connected!\n\n"
                    "You'll receive notifications here for:\n"
                    "  • Price alert triggers\n"
                    "  • Paper trade executions\n"
                    "  • Strategy signals\n\n"
                    "Try /help to see all available commands."
                ),
                "parse_mode": "HTML",
            },
            timeout=10,
        )
        return resp.json().get("ok", False)
    except Exception:
        return False


def wait_for_start(timeout: int = 120) -> bool:
    """
    Wait (poll) until the user sends /start to the bot, which saves the chat ID.
    The bot must already be running in the background before calling this.

    Args:
        timeout: Maximum seconds to wait (default 120).

    Returns:
        True if the chat ID was received within the timeout, False otherwise.
    """
    import time

    for _ in range(timeout):
        if _load_chat_id():
            return True
        time.sleep(1)
    return False


def run_setup_wizard() -> None:
    """
    Full end-to-end interactive Telegram setup wizard.

    Flow:
      Step 1 — Collect / confirm bot token
      Step 2 — Validate token with Telegram API
      Step 3 — Start bot, wait for user to send /start, send test message
    """
    from rich.console import Console
    from rich.prompt import Prompt

    console = Console()

    console.print("\n[bold cyan]━━━ Telegram Bot Setup ━━━[/bold cyan]")
    console.print("[dim]Connects your bot for push notifications and Telegram commands.[/dim]\n")

    # ── Step 1: Token ─────────────────────────────────────────
    console.print("[bold]Step 1 of 3 — Bot Token[/bold]")

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        try:
            from config.credentials import _kr_get

            token = _kr_get("TELEGRAM_BOT_TOKEN") or ""
        except Exception as e_suppressed:
            logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")

    if token:
        console.print("  [green]✓ Token found in keychain/env[/green]")
    else:
        console.print(
            "\n  No token found. Here's how to create one:\n\n"
            "    1. Open Telegram → search [bold cyan]@BotFather[/bold cyan]\n"
            "    2. Send [cyan]/newbot[/cyan]\n"
            "    3. Choose a name    e.g. [dim]My Trade Bot[/dim]\n"
            "    4. Choose a username ending in [bold]bot[/bold]    e.g. [dim]mytrade_bot[/dim]\n"
            "    5. Copy the token BotFather gives you\n"
        )
        token = Prompt.ask("  Paste your bot token", password=True).strip()
        if not token:
            console.print("[red]No token provided. Setup cancelled.[/red]")
            return

        try:
            from config.credentials import _kr_set

            if _kr_set("TELEGRAM_BOT_TOKEN", token):
                os.environ["TELEGRAM_BOT_TOKEN"] = token
                console.print("  [green]✓ Token saved to keychain[/green]")
            else:
                os.environ["TELEGRAM_BOT_TOKEN"] = token
                console.print(
                    "  [yellow]⚠  Keychain unavailable — token active for this session only.[/yellow]"
                )
        except Exception:
            os.environ["TELEGRAM_BOT_TOKEN"] = token

    # ── Step 2: Validate ──────────────────────────────────────
    console.print("\n[bold]Step 2 of 3 — Validate Token[/bold]")
    console.print("  Checking with Telegram...")

    ok, info = validate_token(token)
    if not ok:
        console.print(
            f"  [red]✗ Token rejected: {info}[/red]\n"
            "  [dim]Double-check the token from @BotFather and run [bold]telegram setup[/bold] again.[/dim]"
        )
        return

    console.print(f"  [green]✓ Bot verified: {info}[/green]")

    # ── Step 3: Connect chat ───────────────────────────────────
    console.print("\n[bold]Step 3 of 3 — Connect Your Chat[/bold]")

    existing = _load_chat_id()
    if existing:
        console.print(f"  [green]✓ Chat already connected (ID: {existing})[/green]")
        console.print("  Sending test notification...")
        if send_test_push(existing, token):
            console.print("  [green]✓ Test message sent! Check your Telegram.[/green]")
        else:
            console.print("  [yellow]⚠  Message failed — check the bot isn't blocked.[/yellow]")
    else:
        bot_handle = info.split("(")[0].strip()  # e.g. "@mytrade_bot"
        console.print(
            f"\n  Open Telegram and send [bold]/start[/bold] to your bot [cyan]{bot_handle}[/cyan]\n"
            "  Waiting up to 2 minutes...\n"
        )

        run_bot_background()

        if wait_for_start(timeout=120):
            chat_id = _load_chat_id()
            console.print(f"  [green]✓ Connected! (Chat ID: {chat_id})[/green]")
            console.print("  Sending test notification...")
            if send_test_push(chat_id, token):
                console.print("  [green]✓ Test message delivered. Check your Telegram.[/green]")
            else:
                console.print(
                    "  [yellow]⚠  Bot connected but test message failed — try /start again.[/yellow]"
                )
        else:
            console.print(
                "\n  [yellow]⏱  Timed out — didn't receive /start within 2 minutes.[/yellow]\n"
                "  The bot is still running in the background.\n"
                "  [dim]Send /start to your bot whenever you're ready.[/dim]"
            )
            return

    console.print(
        "\n[bold green]✓  Telegram setup complete![/bold green]\n"
        "[dim]The bot will push alerts, paper trade signals, and strategy\n"
        "notifications here automatically. Use [bold]telegram[/bold] in the\n"
        "REPL to restart the bot in future sessions.[/dim]\n"
    )


# ── Push Notifications & Anti-Duplicate Buffer ────────────────
_recent_push_digests: dict[str, float] = {}
_push_dedup_lock = threading.Lock()
_PUSH_DEDUP_WINDOW_SEC = 300.0  # 5 minutes suppression for duplicate messages


def _normalize_push_message(msg: str) -> str:
    """Strips timestamps, tags, and dynamic spacing for canonical deduplication hashing."""
    import re

    # Remove timestamps like 2026-09-07 15:45:00, 15:45:00 IST, etc.
    s = re.sub(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(\s+IST)?", "", msg)
    s = re.sub(r"\d{2}:\d{2}:\d{2}(\s+IST)?", "", s)
    # Remove HTML tags
    s = re.sub(r"<[^>]+>", "", s)
    # Collapse whitespace
    return " ".join(s.split()).strip().lower()


def get_telegram_destinations() -> dict[str, Any]:
    """Returns available Telegram destinations: default private chat, F&O group, channel ID."""
    default_chat = _load_chat_id() or ""
    channel_id = os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
    fno_chat_id = os.environ.get("TELEGRAM_FNO_CHAT_ID", "").strip()
    if not channel_id:
        try:
            from config.credentials import _kr_get

            channel_id = _kr_get("TELEGRAM_CHANNEL_ID") or ""
        except Exception:
            channel_id = ""
    if not fno_chat_id:
        try:
            from engine.alert_preferences import alert_preferences

            fno_chat_id = alert_preferences._preferences.fno_chat_id or ""
        except Exception as e_suppressed:
            logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
    if "-1004393392375" in fno_chat_id:
        fno_name = "Premium_Alpha_Vortex_FnO_Channel"
    elif "-5352373809" in fno_chat_id:
        fno_name = "Alpha_Vortex_Signals"
    elif fno_chat_id:
        fno_name = "Premium FnO Channel"
    else:
        fno_name = ""
    fno_index_chat_id = os.environ.get("TELEGRAM_FNO_INDEX_CHAT_ID", "").strip()
    if not fno_index_chat_id:
        try:
            from engine.alert_preferences import alert_preferences

            fno_index_chat_id = alert_preferences._preferences.fno_index_chat_id or ""
        except Exception as e_suppressed:
            logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
    if not fno_index_chat_id:
        fno_index_chat_id = "-1004380788314"

    if "-1004380788314" in fno_index_chat_id:
        fno_index_name = "Premium_Alpha_Vortex_FnO_Index"
    elif fno_index_chat_id:
        fno_index_name = "Premium FnO Index Channel"
    else:
        fno_index_name = ""

    mcx_chat_id = (
        os.environ.get("TELEGRAM_MCX_CHAT_ID", "").strip()
        or os.environ.get("TELEGRAM_COMMODITY_CHAT_ID", "").strip()
    )
    if not mcx_chat_id:
        try:
            from engine.alert_preferences import alert_preferences

            mcx_chat_id = alert_preferences._preferences.mcx_chat_id or ""
        except Exception as e_suppressed:
            logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
    if not mcx_chat_id:
        mcx_chat_id = "-1004320002599"

    if "-1004320002599" in mcx_chat_id:
        mcx_name = "Premium_Alpha_Vortex_MCX_Channel"
    elif mcx_chat_id:
        mcx_name = "Premium MCX Channel"
    else:
        mcx_name = ""

    equity_chat_id = os.environ.get("TELEGRAM_EQUITY_CHAT_ID", "").strip()
    if not equity_chat_id:
        try:
            from engine.alert_preferences import alert_preferences

            equity_chat_id = alert_preferences._preferences.equity_chat_id or ""
        except Exception as e_suppressed:
            logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
    if not equity_chat_id:
        equity_chat_id = "-1003524867091"

    if "-1003524867091" in equity_chat_id:
        equity_name = "Premium_Alpha_Vortex_Equity_Channel"
    elif equity_chat_id:
        equity_name = "Premium Equity Channel"
    else:
        equity_name = ""

    free_index_chat_id = os.environ.get("TELEGRAM_FREE_INDEX_CHAT_ID", "").strip()
    if not free_index_chat_id:
        try:
            from engine.alert_preferences import alert_preferences

            free_index_chat_id = alert_preferences._preferences.free_index_chat_id or ""
        except Exception as e_suppressed:
            logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
    if not free_index_chat_id:
        free_index_chat_id = "-1004298387260"

    if "-1004298387260" in free_index_chat_id:
        free_index_name = "Nifty BankNifty Free Signals"
    elif free_index_chat_id:
        free_index_name = "Free Index Signals Channel"
    else:
        free_index_name = ""

    return {
        "default_chat_id": str(default_chat) if default_chat else "",
        "channel_id": channel_id.strip(),
        "fno_chat_id": fno_chat_id.strip(),
        "fno_chat_name": fno_name,
        "fno_index_chat_id": fno_index_chat_id.strip(),
        "fno_index_chat_name": fno_index_name,
        "free_index_chat_id": free_index_chat_id.strip(),
        "free_index_chat_name": free_index_name,
        "free_index_link": "https://t.me/IndiaIndexSignals",
        "mcx_chat_id": mcx_chat_id.strip(),
        "mcx_chat_name": mcx_name,
        "equity_chat_id": equity_chat_id.strip(),
        "equity_chat_name": equity_name,
        "is_configured": bool(
            default_chat
            or fno_chat_id
            or fno_index_chat_id
            or free_index_chat_id
            or mcx_chat_id
            or equity_chat_id
        ),
    }


_THREADS_FILE = Path(__file__).parent.parent / "data" / "telegram_threads.json"
_ROOT_TEXTS_FILE = Path(__file__).parent.parent / "data" / "telegram_root_texts.json"
_signal_message_map: dict[str, int] = {}
_signal_text_map: dict[str, str] = {}
_signal_map_lock = threading.Lock()
_MAX_SIGNAL_MAP_SIZE = 5000
_threads_loaded = False


def _load_threads_if_needed() -> None:
    global _threads_loaded
    if _threads_loaded:
        return
    with _signal_map_lock:
        if _threads_loaded:
            return
        if _THREADS_FILE.exists():
            try:
                with open(_THREADS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        _signal_message_map.update(
                            {str(k): int(v) for k, v in data.items() if str(v).isdigit()}
                        )
            except Exception as e_suppressed:
                logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
        if _ROOT_TEXTS_FILE.exists():
            try:
                with open(_ROOT_TEXTS_FILE, "r", encoding="utf-8") as f:
                    t_data = json.load(f)
                    if isinstance(t_data, dict):
                        _signal_text_map.update(
                            {str(k): str(v) for k, v in t_data.items() if isinstance(v, str)}
                        )
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.telegram_bot] Non-fatal exception suppressed loading root texts: {e_suppressed}"
                )
        _threads_loaded = True


def _save_threads() -> None:
    from engine.storage.atomic_json import atomic_write_json

    try:
        with _signal_map_lock:
            data = dict(_signal_message_map)
            text_data = dict(_signal_text_map)
        atomic_write_json(_THREADS_FILE, data, indent=None, compact=True, fsync=False)
        if text_data:
            atomic_write_json(_ROOT_TEXTS_FILE, text_data, indent=None, compact=True, fsync=False)
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")


def get_signal_message_id(
    signal_id: str,
    chat_id: Optional[str] = None,
    alert_id: Optional[str] = None,
) -> Optional[int]:
    """Retrieve original Telegram message_id for a given signal_id to thread replies."""
    if not signal_id and not alert_id:
        return None
    _load_threads_if_needed()
    sig = signal_id.lstrip("#").strip() if signal_id else ""
    candidates: list[str] = []
    if sig:
        candidates.append(sig)
    if alert_id:
        aid = alert_id.strip()
        if aid and aid not in candidates:
            candidates.append(aid)
    if sig:
        base_sig = re.sub(r"_\d{4}$", "", sig)
        if base_sig not in candidates:
            candidates.append(base_sig)

    with _signal_map_lock:
        if chat_id:
            clean_chat = str(chat_id).strip()
            if ":" in clean_chat:
                clean_chat = clean_chat.split(":", 1)[0].strip()
            if clean_chat:
                for c in candidates:
                    val = _signal_message_map.get(f"{clean_chat}:{c}")
                    if val is not None:
                        return int(val)
                # When chat_id is specified, never return message IDs belonging to a DIFFERENT chat.
                # Only fall back if the key was saved without ANY chat prefix (single-chat test/legacy)
                # and does NOT have an entry for another chat.
                for c in candidates:
                    val = _signal_message_map.get(c)
                    if val is not None:
                        has_other_chat = any(
                            k.endswith(f":{c}") and not k.startswith(f"{clean_chat}:")
                            for k in _signal_message_map.keys()
                        )
                        if not has_other_chat:
                            return int(val)
                return None
        for c in candidates:
            val = _signal_message_map.get(c)
            if val is not None:
                return int(val)
    return None


def get_signal_root_text(
    signal_id: str,
    chat_id: Optional[str] = None,
    alert_id: Optional[str] = None,
) -> Optional[str]:
    """Retrieve original Telegram root message text for a given signal_id/alert_id."""
    if not signal_id and not alert_id:
        return None
    _load_threads_if_needed()
    sig = signal_id.lstrip("#").strip() if signal_id else ""
    candidates: list[str] = []
    if sig:
        candidates.append(sig)
    if alert_id:
        aid = alert_id.strip()
        if aid and aid not in candidates:
            candidates.append(aid)
    if sig:
        base_sig = re.sub(r"_\d{4}$", "", sig)
        if base_sig not in candidates:
            candidates.append(base_sig)

    with _signal_map_lock:
        if chat_id:
            clean_chat = str(chat_id).strip()
            if ":" in clean_chat:
                clean_chat = clean_chat.split(":", 1)[0].strip()
            if clean_chat:
                for c in candidates:
                    val = _signal_text_map.get(f"{clean_chat}:{c}")
                    if val is not None:
                        return val
                for c in candidates:
                    val = _signal_text_map.get(c)
                    if val is not None:
                        has_other_chat = any(
                            k.endswith(f":{c}") and not k.startswith(f"{clean_chat}:")
                            for k in _signal_text_map.keys()
                        )
                        if not has_other_chat:
                            return val
                return None
        for c in candidates:
            val = _signal_text_map.get(c)
            if val is not None:
                return val
    return None


def record_signal_message_id(
    signal_id: str,
    message_id: int,
    chat_id: Optional[str] = None,
    alert_id: Optional[str] = None,
    overwrite: bool = True,
    text: Optional[str] = None,
) -> None:
    """Record Telegram message_id and optional root message text for a signal to thread future updates."""
    if not (signal_id or alert_id) or not message_id:
        return
    _load_threads_if_needed()
    sig = signal_id.lstrip("#").strip() if signal_id else ""
    keys_to_index: list[str] = []
    if sig:
        keys_to_index.append(sig)
        base_sig = re.sub(r"_\d{4}$", "", sig)
        if base_sig not in keys_to_index:
            keys_to_index.append(base_sig)
    if alert_id:
        aid = alert_id.strip()
        if aid and aid not in keys_to_index:
            keys_to_index.append(aid)

    clean_chat = ""
    if chat_id:
        clean_chat = str(chat_id).strip()
        if ":" in clean_chat:
            clean_chat = clean_chat.split(":", 1)[0].strip()

    with _signal_map_lock:
        if len(_signal_message_map) >= _MAX_SIGNAL_MAP_SIZE:
            for k in list(_signal_message_map.keys())[:200]:
                _signal_message_map.pop(k, None)
        if len(_signal_text_map) >= _MAX_SIGNAL_MAP_SIZE:
            for k in list(_signal_text_map.keys())[:200]:
                _signal_text_map.pop(k, None)
        for k in keys_to_index:
            if overwrite or k not in _signal_message_map:
                _signal_message_map[k] = int(message_id)
            if text:
                if overwrite or k not in _signal_text_map:
                    _signal_text_map[k] = text
            if clean_chat:
                ck = f"{clean_chat}:{k}"
                if overwrite or ck not in _signal_message_map:
                    _signal_message_map[ck] = int(message_id)
                if text:
                    if overwrite or ck not in _signal_text_map:
                        _signal_text_map[ck] = text
    try:
        _save_threads()
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")


def clear_signal_message_ids() -> None:
    """Clear in-memory and persisted signal-to-message mapping (useful for testing/cleanup)."""
    with _signal_map_lock:
        _signal_message_map.clear()
        _signal_text_map.clear()
    try:
        if _THREADS_FILE.exists():
            _THREADS_FILE.unlink(missing_ok=True)
        if _ROOT_TEXTS_FILE.exists():
            _ROOT_TEXTS_FILE.unlink(missing_ok=True)
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")


# ── Callback Data Registry & 64-Byte Bounded Sanitizer ──────────

_CALLBACKS_FILE = Path(__file__).parent.parent / "data" / "telegram_callbacks.json"
_callback_data_registry: dict[str, str] = {}
_callback_lock = threading.Lock()
_MAX_CALLBACK_REGISTRY_SIZE = 5000
_callbacks_loaded = False


def _load_callbacks_if_needed() -> None:
    global _callbacks_loaded
    if _callbacks_loaded:
        return
    with _callback_lock:
        if _callbacks_loaded:
            return
        if _CALLBACKS_FILE.exists():
            try:
                with open(_CALLBACKS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        _callback_data_registry.update({str(k): str(v) for k, v in data.items()})
            except Exception as e_suppressed:
                logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")
        _callbacks_loaded = True


def _save_callbacks() -> None:
    from engine.storage.atomic_json import atomic_write_json

    try:
        with _callback_lock:
            data = dict(_callback_data_registry)
        atomic_write_json(_CALLBACKS_FILE, data, indent=None, compact=True, fsync=False)
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")


def build_alert_callback_data(action: str, alert_id: str) -> str:
    """
    Construct safe, protocol-compliant callback_data for Telegram InlineKeyboardButtons.
    Telegram Bot API strictly enforces that callback_data must be 1 to 64 bytes in UTF-8.
    For alerts with long IDs (e.g. commodities or multi-token names > 53 chars),
    compacts the identifier using a deterministic SHA-256 slice registered in the callback registry.
    """
    clean_action = str(action or "").strip()
    clean_aid = str(alert_id or "").strip()
    raw = f"{clean_action}:{clean_aid}"
    if len(raw.encode("utf-8")) <= 64:
        return raw

    import hashlib

    # Deterministic 16-char hash token guarantees total payload <= 64 bytes
    h_token = f"h_{hashlib.sha256(clean_aid.encode('utf-8')).hexdigest()[:16]}"
    compact_data = f"{clean_action}:{h_token}"

    _load_callbacks_if_needed()
    with _callback_lock:
        _callback_data_registry[h_token] = clean_aid
        if len(_callback_data_registry) > _MAX_CALLBACK_REGISTRY_SIZE:
            for k in list(_callback_data_registry.keys())[:200]:
                _callback_data_registry.pop(k, None)
    _save_callbacks()
    return compact_data


def resolve_alert_callback_data(raw_data: str) -> tuple[str, str]:
    """
    Resolve callback query data back to (action, alert_id), decoding compact tokens if present.
    """
    if not raw_data or ":" not in raw_data:
        return ("", "")
    parts = raw_data.split(":", 1)
    action, target = parts[0].strip(), parts[1].strip()
    if target.startswith("h_"):
        _load_callbacks_if_needed()
        with _callback_lock:
            resolved_aid = _callback_data_registry.get(target, target)
        return (action, resolved_aid)
    return (action, target)


def build_alert_execution_keyboard(alert_id: str) -> dict[str, Any]:
    """
    Construct 1-tap mobile execution & trader utility buttons:
      Row 1: ⚡ Execute Live, 🛡️ Paper Trade, ❌ Dismiss
      Row 2: 🔄 Live CMP, 📐 Risk Size, 🔕 Mute 1h
    All callback_data payloads are bounded <= 64 bytes.
    """
    return {
        "inline_keyboard": [
            [
                {
                    "text": "⚡ Execute Live",
                    "callback_data": build_alert_callback_data("exec_live", alert_id),
                },
                {
                    "text": "🛡️ Paper Trade",
                    "callback_data": build_alert_callback_data("exec_paper", alert_id),
                },
                {
                    "text": "❌ Dismiss",
                    "callback_data": build_alert_callback_data("dismiss", alert_id),
                },
            ],
            [
                {
                    "text": "🔄 Live CMP",
                    "callback_data": build_alert_callback_data("live_cmp", alert_id),
                },
                {
                    "text": "📐 Risk Size",
                    "callback_data": build_alert_callback_data("risk_size", alert_id),
                },
                {
                    "text": "🔕 Mute 1h",
                    "callback_data": build_alert_callback_data("snooze_1h", alert_id),
                },
            ],
        ]
    }


def sanitize_reply_markup(reply_markup: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """
    Sanitize reply_markup payload ensuring all callback_data values strictly obey Telegram's
    64-byte protocol limit. If any oversized callback data is found, it is safely compacted.
    """
    if not reply_markup or not isinstance(reply_markup, dict):
        return reply_markup
    inline_kb = reply_markup.get("inline_keyboard")
    if not inline_kb or not isinstance(inline_kb, list):
        return reply_markup

    sanitized_rows: list[list[dict[str, Any]]] = []
    for row in inline_kb:
        if not isinstance(row, list):
            continue
        sanitized_row: list[dict[str, Any]] = []
        for btn in row:
            if not isinstance(btn, dict):
                continue
            btn_copy = dict(btn)
            cb = btn_copy.get("callback_data")
            if cb is not None and len(str(cb).encode("utf-8")) > 64:
                cb_str = str(cb).strip()
                if ":" in cb_str:
                    act, val = cb_str.split(":", 1)
                    btn_copy["callback_data"] = build_alert_callback_data(act, val)
                else:
                    import hashlib

                    h = f"cb_{hashlib.sha256(cb_str.encode('utf-8')).hexdigest()[:24]}"
                    _load_callbacks_if_needed()
                    with _callback_lock:
                        _callback_data_registry[h] = cb_str
                    _save_callbacks()
                    btn_copy["callback_data"] = h
            sanitized_row.append(btn_copy)
        sanitized_rows.append(sanitized_row)

    res = dict(reply_markup)
    res["inline_keyboard"] = sanitized_rows
    return res


# ── Symbol Snooze Registry (Temporary New-Setup Mute) ─────────

_snoozed_symbols: dict[str, float] = {}
_snooze_lock = threading.Lock()


def snooze_symbol(symbol: str, minutes: int = 60) -> float:
    """Temporarily mute new Telegram push alerts for `symbol` for `minutes`."""
    import time

    clean = str(symbol or "").strip().upper().split(":")[-1]
    if not clean:
        return 0.0
    ttl_sec = max(1, min(1440, int(minutes))) * 60
    until = time.time() + ttl_sec
    with _snooze_lock:
        _snoozed_symbols[clean] = until
    return until


def unsnooze_symbol(symbol: str) -> bool:
    """Clear a temporary symbol snooze."""
    clean = str(symbol or "").strip().upper().split(":")[-1]
    with _snooze_lock:
        return _snoozed_symbols.pop(clean, None) is not None


def is_symbol_snoozed(symbol: Optional[str]) -> tuple[bool, int]:
    """Return (True, remaining_minutes) if `symbol` is currently snoozed."""
    import time

    if not symbol:
        return (False, 0)
    clean = str(symbol).strip().upper().split(":")[-1]
    now = time.time()
    with _snooze_lock:
        until = _snoozed_symbols.get(clean)
        if until is None:
            return (False, 0)
        if until <= now:
            _snoozed_symbols.pop(clean, None)
            return (False, 0)
        rem_mins = max(1, int((until - now + 59) // 60))
        return (True, rem_mins)


def get_snoozed_symbols() -> dict[str, int]:
    """Return active snoozed symbols mapped to remaining minutes."""
    import time

    now = time.time()
    active: dict[str, int] = {}
    with _snooze_lock:
        expired = [k for k, v in _snoozed_symbols.items() if v <= now]
        for k in expired:
            _snoozed_symbols.pop(k, None)
        for k, v in _snoozed_symbols.items():
            active[k] = max(1, int((v - now + 59) // 60))
    return active


async def cmd_snooze(update, context=None) -> None:
    """Handle /snooze [SYMBOL [MINUTES] | clear SYMBOL | list] — temporarily mute new alerts per symbol."""
    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if not msg:
        return
    args = getattr(context, "args", None) or []
    if not args or args[0].lower() == "list":
        active = get_snoozed_symbols()
        if not active:
            await msg.reply_text(
                "🔔 <b>No symbols currently snoozed.</b>\n"
                "Usage: <code>/snooze NIFTY 60</code> or <code>/snooze clear NIFTY</code>",
                parse_mode="HTML",
            )
            return
        rows = [f"• <b>{s}</b>: <code>{m}m</code> remaining" for s, m in sorted(active.items())]
        await msg.reply_text(
            "🔕 <b>Snoozed Symbols (New Calls Muted):</b>\n" + "\n".join(rows),
            parse_mode="HTML",
        )
        return

    first = args[0].strip().upper()
    if first in ("CLEAR", "UNMUTE", "OFF") and len(args) >= 2:
        sym = args[1].strip().upper()
        removed = unsnooze_symbol(sym)
        reply = (
            f"🔔 <b>Snooze Cleared:</b> <code>{sym}</code> will receive new alerts again."
            if removed
            else f"ℹ️ <code>{sym}</code> was not snoozed."
        )
        await msg.reply_text(reply, parse_mode="HTML")
        return

    mins = 60
    if len(args) >= 2:
        try:
            mins = max(1, min(1440, int(args[1])))
        except ValueError:
            mins = 60
    snooze_symbol(first, minutes=mins)
    await msg.reply_text(
        f"🔕 <b>Snoozed {first}</b> for <code>{mins}m</code>.\n"
        f"<i>New trade calls for {first} are muted; active trade milestones/SL updates still deliver.</i>",
        parse_mode="HTML",
    )


# ── Quiet Mode & 1-Tap Execution Handlers ──────────────────────


async def cmd_mute(update, context) -> None:
    """Silence audible alert chimes (Quiet mode during meetings/zoom calls)."""
    try:
        from engine.alert_preferences import get_alert_preferences_manager

        mgr = get_alert_preferences_manager()
        mgr.update_preferences({"sound": {"enabled": False}})
        msg = (
            "🔇 <b>Quiet Mode Active:</b> Audio alerts are muted.\n"
            "System is operating in silent mode. All quantitative scanning, "
            "terminal SSE updates, and Telegram setups run at full unconstrained power."
        )
    except Exception as e:
        msg = f"⚠️ Could not set quiet mode: {e}"
    if update and update.message:
        await update.message.reply_text(msg, parse_mode="HTML")


async def cmd_unmute(update, context) -> None:
    """Enable audible alert chimes."""
    try:
        from engine.alert_preferences import get_alert_preferences_manager

        mgr = get_alert_preferences_manager()
        mgr.update_preferences({"sound": {"enabled": True}})
        msg = "🔊 <b>Audio Unmuted:</b> Audio chime alerts are now active."
    except Exception as e:
        msg = f"⚠️ Could not unmute audio: {e}"
    if update and update.message:
        await update.message.reply_text(msg, parse_mode="HTML")


async def cmd_flatten(update, context=None) -> None:
    """Handle /flatten — 1-Click Emergency Flatten All Positions & Order Cancellation."""
    if not is_telegram_authorized(update):
        logger.warning("[TelegramBot] Unauthorized /flatten command blocked.")
        return

    # Check if confirmed via command line argument: e.g. /flatten confirm
    args = getattr(context, "args", []) or []
    is_confirmed = any(arg.lower() in ("confirm", "yes", "force") for arg in args)

    if not is_confirmed:
        # Prompt for confirmation using Inline Keyboard
        from engine.modes import get_trading_mode

        m_info = get_trading_mode()
        mode_str = "LIVE" if m_info.is_execute else ("DEMO" if m_info.is_observe else "PAPER")

        try:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup

            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🚨 Confirm Emergency Flatten", callback_data="flatten_confirm"
                        ),
                        InlineKeyboardButton("❌ Cancel", callback_data="flatten_cancel"),
                    ]
                ]
            )
        except Exception:
            markup = {
                "inline_keyboard": [
                    [
                        {
                            "text": "🚨 Confirm Emergency Flatten",
                            "callback_data": "flatten_confirm",
                        },
                        {"text": "❌ Cancel", "callback_data": "flatten_cancel"},
                    ]
                ]
            }

        if update and update.message:
            await update.message.reply_text(
                f"⚠️ <b>EMERGENCY FLATTEN CONFIRMATION REQUIRED</b>\n\n"
                f"• Mode: <b>{mode_str}</b>\n"
                f"• Action: Cancel ALL resting orders & flatten ALL open positions.\n\n"
                f"Are you sure you want to proceed?",
                reply_markup=markup,
                parse_mode="HTML",
            )
        return

    # Confirmed execution
    try:
        from engine.order_lifecycle import emergency_flatten_all_positions
        from engine.modes import get_trading_mode

        result = await asyncio.to_thread(
            emergency_flatten_all_positions,
            actor="TELEGRAM_BOT",
            reason="TELEGRAM_EMERGENCY_FLATTEN",
        )
        status = (
            result.get("status")
            if isinstance(result, dict)
            else getattr(result, "status", "UNKNOWN")
        )
        cancelled = (
            result.get("cancelled_orders_count", 0)
            if isinstance(result, dict)
            else getattr(result, "cancelled_orders_count", 0)
        )
        flattened = (
            result.get("flattened_positions_count", 0)
            if isinstance(result, dict)
            else getattr(result, "flattened_positions_count", 0)
        )
        msg = (
            result.get("message", "Emergency flatten completed.")
            if isinstance(result, dict)
            else getattr(result, "message", "Emergency flatten completed.")
        )
        m_info = get_trading_mode()
        mode_str = "LIVE" if m_info.is_execute else ("DEMO" if m_info.is_observe else "PAPER")

        reply = (
            f"🚨 <b>EMERGENCY FLATTEN EXECUTED ({mode_str})</b>\n\n"
            f"• <b>Status:</b> {status}\n"
            f"• <b>Cancelled Orders:</b> {cancelled}\n"
            f"• <b>Flattened Positions:</b> {flattened}\n"
            f"• <b>Circuit Breaker:</b> 60-Minute Cooling-Off Active\n\n"
            f"<i>{msg}</i>"
        )
    except Exception as e:
        reply = f"🚨 <b>Flatten All Failed:</b> {e}"

    if update and update.message:
        await update.message.reply_text(reply, parse_mode="HTML")


async def handle_alert_callback(update, context=None) -> None:
    """Handle 1-tap mobile interactive actions: Execute Live, Paper Trade, Dismiss, Emergency Flatten."""
    query = update.callback_query if update else None
    if not query:
        return
    try:
        await query.answer()
    except Exception as e_suppressed:
        logger.debug(f"[TelegramBot] Callback answer exception: {e_suppressed}")

    raw_data = str(getattr(query, "data", "") or "").strip()

    # Handle Flatten confirmation / cancellation callbacks
    if raw_data in ("flatten_confirm", "flatten_cancel"):
        if not is_telegram_authorized(update):
            logger.warning("[TelegramBot] Unauthorized flatten confirmation callback blocked.")
            return

        if raw_data == "flatten_cancel":
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception as e_suppressed:
                logger.debug(f"[TelegramBot] Callback markup remove exception: {e_suppressed}")
            if query.message:
                await query.message.reply_text(
                    "🛑 <b>Emergency Flatten Aborted.</b>", parse_mode="HTML"
                )
            return

        if raw_data == "flatten_confirm":
            try:
                from engine.order_lifecycle import emergency_flatten_all_positions
                from engine.modes import get_trading_mode

                result = await asyncio.to_thread(
                    emergency_flatten_all_positions,
                    actor="TELEGRAM_BOT",
                    reason="TELEGRAM_EMERGENCY_FLATTEN",
                )
                status = (
                    result.get("status")
                    if isinstance(result, dict)
                    else getattr(result, "status", "UNKNOWN")
                )
                cancelled = (
                    result.get("cancelled_orders_count", 0)
                    if isinstance(result, dict)
                    else getattr(result, "cancelled_orders_count", 0)
                )
                flattened = (
                    result.get("flattened_positions_count", 0)
                    if isinstance(result, dict)
                    else getattr(result, "flattened_positions_count", 0)
                )
                msg = (
                    result.get("message", "Emergency flatten completed.")
                    if isinstance(result, dict)
                    else getattr(result, "message", "Emergency flatten completed.")
                )
                m_info = get_trading_mode()
                mode_str = (
                    "LIVE" if m_info.is_execute else ("DEMO" if m_info.is_observe else "PAPER")
                )

                reply = (
                    f"🚨 <b>EMERGENCY FLATTEN EXECUTED ({mode_str})</b>\n\n"
                    f"• <b>Status:</b> {status}\n"
                    f"• <b>Cancelled Orders:</b> {cancelled}\n"
                    f"• <b>Flattened Positions:</b> {flattened}\n"
                    f"• <b>Circuit Breaker:</b> 60-Minute Cooling-Off Active\n\n"
                    f"<i>{msg}</i>"
                )
            except Exception as e:
                reply = f"🚨 <b>Flatten All Failed:</b> {e}"

            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception as e_suppressed:
                logger.debug(f"[TelegramBot] Callback markup remove exception: {e_suppressed}")

            if query.message:
                await query.message.reply_text(reply, parse_mode="HTML")
            return

    action, alert_id = resolve_alert_callback_data(raw_data)
    if not action or not alert_id:
        logger.debug(f"[TelegramBot] Unrecognized callback data ignored: {raw_data}")
        return

    if action == "dismiss":
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception as e_suppressed:
            logger.debug(f"[TelegramBot] Callback markup remove exception: {e_suppressed}")
        if query.message:
            await query.message.reply_text(
                f"❌ <b>Alert Dismissed:</b> <code>{alert_id}</code>", parse_mode="HTML"
            )
        return

    if action == "live_cmp":
        try:
            from engine.auto_alert_engine import get_auto_alert_engine
            from market.quotes import get_quote, normalize_instrument

            engine = get_auto_alert_engine()
            alert = await asyncio.to_thread(engine.get_alert, alert_id)
            if not alert:
                if query.message:
                    await query.message.reply_text(
                        f"⚠️ <b>Alert Not Found:</b> <code>{alert_id}</code>", parse_mode="HTML"
                    )
                return

            plan = getattr(alert, "actionable_plan", {}) or {}
            contract = (
                getattr(alert, "contract_symbol", None)
                or plan.get("contract_symbol")
                or plan.get("contract")
                or getattr(alert, "symbol", "")
            )
            inst = normalize_instrument(str(contract))
            quotes = await asyncio.to_thread(get_quote, [inst])
            q = quotes.get(inst) or (next(iter(quotes.values())) if quotes else None)
            if not q or not q.last_price:
                if query.message:
                    await query.message.reply_text(
                        f"⚠️ <b>Live Quote Unavailable</b> for <code>{contract}</code>",
                        parse_mode="HTML",
                    )
                return

            live_ltp = float(q.last_price)
            entry_ref = float(
                getattr(alert, "entry_price", 0.0)
                or getattr(alert, "trigger_level", 0.0)
                or getattr(alert, "ltp", 0.0)
                or 0.0
            )
            sl_val = float(getattr(alert, "stop_loss", 0.0) or 0.0)
            t1_val = float(
                getattr(alert, "target_level", 0.0) or getattr(alert, "target_1", 0.0) or 0.0
            )
            no_chase = float(
                getattr(alert, "no_chase_boundary", 0.0) or plan.get("no_chase_boundary") or 0.0
            )

            diff_pct = ((live_ltp - entry_ref) / entry_ref * 100.0) if entry_ref > 0 else 0.0
            status_badge = "✅ IN ZONE"
            if sl_val > 0 and (
                (entry_ref > sl_val and live_ltp <= sl_val)
                or (entry_ref < sl_val and live_ltp >= sl_val)
            ):
                status_badge = "🛑 SL BREACHED"
            elif no_chase > 0 and live_ltp > no_chase:
                status_badge = f"⚠️ EXTENDED (Past No-Chase ₹{no_chase:,.1f})"

            if query.message:
                await query.message.reply_text(
                    f"🔄 <b>LIVE CHECK · {contract}</b>\n"
                    f"• <b>Live CMP:</b> <code>₹{live_ltp:,.2f}</code> ({diff_pct:+.1f}% vs Entry)\n"
                    f"• <b>Status:</b> <b>{status_badge}</b>\n"
                    f"• <b>Levels:</b> Entry <code>₹{entry_ref:,.1f}</code> | SL <code>₹{sl_val:,.1f}</code> | T1 <code>₹{t1_val:,.1f}</code>",
                    parse_mode="HTML",
                )
        except Exception as e:
            if query.message:
                await query.message.reply_text(f"⚠️ Live CMP check failed: {e}", parse_mode="HTML")
        return

    if action == "risk_size":
        try:
            from engine.auto_alert_engine import get_auto_alert_engine

            engine = get_auto_alert_engine()
            alert = await asyncio.to_thread(engine.get_alert, alert_id)
            if not alert:
                if query.message:
                    await query.message.reply_text(
                        f"⚠️ <b>Alert Not Found:</b> <code>{alert_id}</code>", parse_mode="HTML"
                    )
                return

            plan = getattr(alert, "actionable_plan", {}) or {}
            sym = getattr(alert, "contract_symbol", None) or getattr(alert, "symbol", "SYMBOL")
            lot_sz = int(getattr(alert, "lot_size", 0) or plan.get("lot_size") or 1)
            entry_px = float(
                getattr(alert, "entry_price", 0.0)
                or getattr(alert, "trigger_level", 0.0)
                or getattr(alert, "ltp", 0.0)
                or 0.0
            )
            sl_px = float(getattr(alert, "stop_loss", 0.0) or 0.0)
            t1_px = float(
                getattr(alert, "target_level", 0.0) or getattr(alert, "target_1", 0.0) or 0.0
            )
            risk_per_unit = abs(entry_px - sl_px) if (entry_px > 0 and sl_px > 0) else 0.0
            reward_per_unit = abs(t1_px - entry_px) if (entry_px > 0 and t1_px > 0) else 0.0
            lot_cap = entry_px * lot_sz
            lot_risk = risk_per_unit * lot_sz
            lot_reward = reward_per_unit * lot_sz

            rec_line = ""
            try:
                from engine.portfolio import get_portfolio_summary

                cap = float(get_portfolio_summary().total_value or 0.0)
                if cap > 0 and lot_risk > 0:
                    one_pct = cap * 0.01
                    rec_lots = max(1, int(one_pct // lot_risk))
                    rec_line = f"\n• <b>1% Risk Sizing (₹{one_pct:,.0f} budget):</b> <b>{rec_lots} lot(s)</b> (<code>{rec_lots * lot_sz} qty</code>)"
            except Exception as e_port:
                logger.debug(f"[TelegramBot] Portfolio risk-size lookup skipped: {e_port}")

            if query.message:
                await query.message.reply_text(
                    f"📐 <b>RISK &amp; SIZING · {sym}</b>\n"
                    f"• <b>1 Lot / Unit:</b> <code>{lot_sz} qty</code> @ ₹{entry_px:,.2f}\n"
                    f"• <b>Capital / Lot:</b> <code>₹{lot_cap:,.0f}</code>\n"
                    f"• <b>Max Risk / Lot:</b> <code>₹{lot_risk:,.0f}</code> | <b>T1 Reward:</b> <code>₹{lot_reward:,.0f}</code>"
                    f"{rec_line}",
                    parse_mode="HTML",
                )
        except Exception as e:
            if query.message:
                await query.message.reply_text(f"⚠️ Risk sizing failed: {e}", parse_mode="HTML")
        return

    if action == "snooze_1h":
        try:
            from engine.auto_alert_engine import get_auto_alert_engine

            engine = get_auto_alert_engine()
            alert = await asyncio.to_thread(engine.get_alert, alert_id)
            sym = getattr(alert, "symbol", "") if alert else ""
            if sym:
                snooze_symbol(sym, minutes=60)
                if query.message:
                    await query.message.reply_text(
                        f"🔕 <b>Snoozed {sym} for 60m</b>\n"
                        f"<i>New signals for {sym} muted. Use <code>/snooze clear {sym}</code> to resume early.</i>",
                        parse_mode="HTML",
                    )
            elif query.message:
                await query.message.reply_text(
                    f"⚠️ <b>Alert Not Found:</b> <code>{alert_id}</code>", parse_mode="HTML"
                )
        except Exception as e:
            if query.message:
                await query.message.reply_text(f"⚠️ Snooze failed: {e}", parse_mode="HTML")
        return

    if action in ("exec_paper", "exec_paper_force"):
        try:
            from engine.modes import get_trading_mode

            m_info = get_trading_mode()
            if m_info.is_execute or m_info.is_observe:
                if query.message:
                    await query.message.reply_text(
                        f"⚠️ <b>[🛡️ Paper Trade] Blocked in {m_info.mode.name} Mode</b>\n"
                        "Paper execution cannot dispatch while <code>TRADING_MODE</code> is "
                        f"<code>{m_info.mode.name}</code>. Switch to <code>PAPER</code> mode first.",
                        parse_mode="HTML",
                    )
                return

            from engine.auto_alert_engine import get_auto_alert_engine

            engine = get_auto_alert_engine()
            alert = await asyncio.to_thread(engine.get_alert, alert_id)
            if not alert:
                if query.message:
                    await query.message.reply_text(
                        f"⚠️ <b>Alert Not Found:</b> <code>{alert_id}</code>", parse_mode="HTML"
                    )
                return

            plan = getattr(alert, "actionable_plan", {}) or {}
            # Live No-Chase Guard on mobile tap (prevents chasing stale alerts unless forced)
            if action == "exec_paper":
                no_chase_val = float(
                    getattr(alert, "no_chase_boundary", 0.0) or plan.get("no_chase_boundary") or 0.0
                )
                if no_chase_val > 0:
                    try:
                        from market.quotes import get_quote, normalize_instrument

                        chk_sym = (
                            getattr(alert, "contract_symbol", None)
                            or plan.get("contract_symbol")
                            or plan.get("contract")
                            or getattr(alert, "symbol", "")
                        )
                        q_map = await asyncio.to_thread(
                            get_quote, [normalize_instrument(str(chk_sym))]
                        )
                        q_obj = next(iter(q_map.values()), None) if q_map else None
                        live_px = float(getattr(q_obj, "last_price", 0.0) or 0.0)
                        if live_px > no_chase_val * 1.005:
                            if query.message:
                                kb = {
                                    "inline_keyboard": [
                                        [
                                            {
                                                "text": "⚠️ Force Paper Entry",
                                                "callback_data": build_alert_callback_data(
                                                    "exec_paper_force", alert_id
                                                ),
                                            },
                                            {
                                                "text": "❌ Cancel",
                                                "callback_data": build_alert_callback_data(
                                                    "dismiss", alert_id
                                                ),
                                            },
                                        ]
                                    ]
                                }
                                await query.message.reply_text(
                                    f"🛑 <b>NO-CHASE WARNING · {chk_sym}</b>\n"
                                    f"Live CMP <code>₹{live_px:,.2f}</code> is above the No-Chase boundary "
                                    f"<code>₹{no_chase_val:,.2f}</code>.\n"
                                    f"<i>Tap Force Paper Entry only if you intentionally accept slippage.</i>",
                                    parse_mode="HTML",
                                    reply_markup=sanitize_reply_markup(kb),
                                )
                            return
                    except Exception as e_nc:
                        logger.debug(f"[TelegramBot] Live no-chase check skipped: {e_nc}")

            hedge_plan = plan.get("hedge_plan") or getattr(alert, "hedge_plan", None)
            if hedge_plan and isinstance(hedge_plan, dict) and hedge_plan.get("legs"):
                from engine.multi_leg_executor import execute_defined_risk_spread
                from engine.defined_risk_spreads import DefinedRiskSpread, SpreadLeg

                legs = [
                    SpreadLeg(
                        symbol=l.get("symbol", ""),
                        option_type=l.get("option_type", "CE"),
                        strike=float(l.get("strike", 0.0)),
                        side=l.get("side", "BUY"),
                        premium=float(l.get("premium", 0.0)),
                        lot_size=int(l.get("lot_size", 1)),
                        quantity=int(l.get("quantity", l.get("lot_size", 1))),
                    )
                    for l in hedge_plan.get("legs", [])
                ]
                strat_name = hedge_plan.get("strategy_name", "BULL_CALL_SPREAD")
                spread_obj = DefinedRiskSpread(
                    strategy_name=strat_name,
                    underlying=getattr(alert, "canonical_symbol", None)
                    or getattr(alert, "symbol", "NIFTY"),
                    spot_price=float(getattr(alert, "ltp", 0.0) or 0.0),
                    lot_size=int(legs[0].lot_size if legs else 1),
                    legs=legs,
                    net_debit_or_credit=float(hedge_plan.get("net_debit_per_share", 0.0) or 0.0),
                    max_profit=float(hedge_plan.get("max_profit", 0.0) or 0.0),
                    max_loss=float(hedge_plan.get("max_loss", 0.0) or 0.0),
                    risk_reward_ratio=2.5,
                    breakeven_points=[],
                    capital_required=float(hedge_plan.get("max_loss", 0.0) or 0.0),
                    sentiment="BULLISH" if "BULL" in strat_name.upper() else "BEARISH",
                    thesis="Telegram mobile execution",
                )
                res = await asyncio.to_thread(
                    execute_defined_risk_spread, spread=spread_obj, product="MIS"
                )
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[telegram_bot] Non-fatal reply markup edit error: {e_suppressed}"
                    )
                if query.message:
                    from engine.modes import get_trading_mode

                    m_info = get_trading_mode()
                    mode_label = (
                        "LIVE" if m_info.is_execute else ("DEMO" if m_info.is_observe else "PAPER")
                    )
                    legs = getattr(res, "legs", []) or []
                    total_legs = len(legs)
                    filled_legs = sum(
                        1
                        for leg in legs
                        if str(getattr(leg, "status", "")).upper()
                        in (
                            "FILLED",
                            "FILLED_PAPER",
                            "ORDERSTATUS.FILLED",
                            "ORDERSTATUS.FILLED_PAPER",
                        )
                        or str(getattr(getattr(leg, "status", None), "value", "")).upper()
                        in ("FILLED", "FILLED_PAPER")
                    )
                    status_str = getattr(res.status, "value", str(res.status))
                    await query.message.reply_text(
                        f"🛡️ <b>{mode_label} SPREAD DISPATCHED</b>\n"
                        f"• Alert: <code>{alert_id}</code>\n"
                        f"• Strategy: <b>{res.strategy_name}</b>\n"
                        f"• Status: <b>{status_str}</b>\n"
                        f"• Legs Filled: {filled_legs}/{total_legs}\n"
                        f"• Net Fill: ₹{res.net_fill_price:.2f}/sh",
                        parse_mode="HTML",
                    )
            else:
                from engine.order_lifecycle import (
                    preview_order_intent,
                    confirm_order_intent,
                    execute_order_intent,
                )

                # Resolve exact tradable contract symbol (derivative contract if option/future)
                sym = (
                    getattr(alert, "contract_symbol", None)
                    or plan.get("contract_symbol")
                    or plan.get("contract")
                    or getattr(alert, "canonical_symbol", None)
                    or getattr(alert, "symbol", "NIFTY")
                )
                act = (plan.get("action") or "BUY").upper()
                side = "SELL" if "SELL" in act or "SHORT" in act else "BUY"
                qty = int(getattr(alert, "lot_size", 1) or plan.get("quantity") or 1)
                px = float(
                    plan.get("limit_price")
                    or getattr(alert, "entry_price", getattr(alert, "ltp", 100.0))
                    or 100.0
                )

                # Standardize product routing (MIS vs NRML vs CNC)
                th_upper = (getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY").upper()
                is_swing = th_upper in (
                    "SWING_SHORT",
                    "SWING_MID",
                    "SWING",
                    "POSITIONAL",
                    "LONG_TERM",
                    "MULTIBAGGER",
                )
                is_deriv = bool(
                    getattr(alert, "option_type", None)
                    or getattr(alert, "contract_symbol", None)
                    or (getattr(alert, "segment", "") or "").upper()
                    in ("FNO", "OPTIONS", "FUTURES")
                    or (plan.get("instrument_type") in ("OPTION", "FUTURE"))
                    or str(sym).upper().endswith(("CE", "PE", "FUT"))
                )
                product = plan.get("product") or (
                    "NRML" if (is_swing and is_deriv) else ("CNC" if is_swing else "MIS")
                )
                order_type = plan.get("order_type") or "LIMIT"
                import uuid

                def _run_paper_oms():
                    intent = preview_order_intent(
                        symbol=sym,
                        side=side,
                        quantity=qty,
                        price=px,
                        order_type=order_type,
                        product=product,
                        idempotency_key=f"TG-PAPER-{alert_id}-{uuid.uuid4().hex[:8]}",
                    )
                    conf = confirm_order_intent(intent.order_id, intent.preview_hash)
                    return execute_order_intent(conf.order_id)

                exec_res = await asyncio.to_thread(_run_paper_oms)
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[telegram_bot] Non-fatal reply markup edit error: {e_suppressed}"
                    )
                if query.message:
                    from engine.modes import get_trading_mode

                    m_info = get_trading_mode()
                    mode_label = (
                        "LIVE" if m_info.is_execute else ("DEMO" if m_info.is_observe else "PAPER")
                    )
                    await query.message.reply_text(
                        f"🛡️ <b>{mode_label} ORDER EXECUTED</b>\n"
                        f"• Symbol: <b>{sym}</b> ({side} {qty} qty)\n"
                        f"• Order ID: <code>{exec_res.order_id}</code>\n"
                        f"• Status: <b>{exec_res.status}</b>\n"
                        f"• Price: ₹{exec_res.price:.2f}",
                        parse_mode="HTML",
                    )
        except Exception as e:
            logger.error(f"[TelegramBot] Paper execution error for {alert_id}: {e}", exc_info=True)
            if query.message:
                await query.message.reply_text(f"❌ <b>Execution Error:</b> {e}", parse_mode="HTML")
        return

    if action in ("exec_live", "exec_live_confirm"):
        from engine.modes import get_trading_mode

        m_info = get_trading_mode()
        if (
            not m_info.is_execute
            or os.environ.get("ALLOW_LIVE_TRADING") != "1"
            or os.environ.get("LIVE_EXECUTION_QUALIFIED") != "1"
        ):
            if query.message:
                await query.message.reply_text(
                    "⚠️ <b>LIVE EXECUTION LOCKED (Safety Guardrail)</b>\n"
                    "Requires <code>TRADING_MODE=EXECUTE</code>, <code>ALLOW_LIVE_TRADING=1</code>, "
                    "and owner-controlled <code>LIVE_EXECUTION_QUALIFIED=1</code>.\n"
                    "Tap <b>[🛡️ Paper Trade]</b> in PAPER mode for simulation.",
                    parse_mode="HTML",
                )
            return

        if action == "exec_live_confirm" and not is_telegram_authorized(update):
            logger.warning("[TelegramBot] Unauthorized exec_live_confirm callback blocked.")
            return

        if action == "exec_live":
            try:
                from telegram import InlineKeyboardButton, InlineKeyboardMarkup

                kb = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ CONFIRM LIVE ORDER",
                                callback_data=f"exec_live_confirm:{alert_id}",
                            ),
                            InlineKeyboardButton("❌ Cancel", callback_data=f"dismiss:{alert_id}"),
                        ]
                    ]
                )
                if query.message:
                    await query.message.reply_text(
                        f"⚠️ <b>2-Step Live Order Confirmation Required</b>\n"
                        f"Tap <b>CONFIRM LIVE ORDER</b> to submit real capital for <code>{alert_id}</code>.",
                        parse_mode="HTML",
                        reply_markup=kb,
                    )
            except Exception as e_kb:
                logger.warning(f"[TelegramBot] 2-step confirmation prompt failed: {e_kb}")
            return

        try:
            from engine.auto_alert_engine import get_auto_alert_engine

            engine = get_auto_alert_engine()
            alert = await asyncio.to_thread(engine.get_alert, alert_id)
            if not alert:
                if query.message:
                    await query.message.reply_text(
                        f"⚠️ <b>Alert Not Found:</b> <code>{alert_id}</code>", parse_mode="HTML"
                    )
                return

            plan = getattr(alert, "actionable_plan", {}) or {}
            from engine.order_lifecycle import (
                preview_order_intent,
                confirm_order_intent,
                execute_order_intent,
            )

            # Resolve exact tradable contract symbol (derivative contract if option/future)
            sym = (
                getattr(alert, "contract_symbol", None)
                or plan.get("contract_symbol")
                or plan.get("contract")
                or getattr(alert, "canonical_symbol", None)
                or getattr(alert, "symbol", "NIFTY")
            )
            act = (plan.get("action") or "BUY").upper()
            side = "SELL" if "SELL" in act or "SHORT" in act else "BUY"
            qty = int(getattr(alert, "lot_size", 1) or plan.get("quantity") or 1)
            px = float(
                plan.get("limit_price")
                or getattr(alert, "entry_price", getattr(alert, "ltp", 100.0))
                or 100.0
            )

            # Standardize product routing (MIS vs NRML vs CNC)
            th_upper = (getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY").upper()
            is_swing = th_upper in (
                "SWING_SHORT",
                "SWING_MID",
                "SWING",
                "POSITIONAL",
                "LONG_TERM",
                "MULTIBAGGER",
            )
            is_deriv = bool(
                getattr(alert, "option_type", None)
                or getattr(alert, "contract_symbol", None)
                or (getattr(alert, "segment", "") or "").upper() in ("FNO", "OPTIONS", "FUTURES")
                or (plan.get("instrument_type") in ("OPTION", "FUTURE"))
                or str(sym).upper().endswith(("CE", "PE", "FUT"))
            )
            product = plan.get("product") or (
                "NRML" if (is_swing and is_deriv) else ("CNC" if is_swing else "MIS")
            )
            order_type = plan.get("order_type") or "LIMIT"
            import uuid

            def _run_live_oms():
                intent = preview_order_intent(
                    symbol=sym,
                    side=side,
                    quantity=qty,
                    price=px,
                    order_type=order_type,
                    product=product,
                    idempotency_key=f"TG-LIVE-{alert_id}-{uuid.uuid4().hex[:8]}",
                )
                conf = confirm_order_intent(intent.order_id, intent.preview_hash)
                return execute_order_intent(conf.order_id)

            exec_res = await asyncio.to_thread(_run_live_oms)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception as e_suppressed:
                logger.debug(f"[telegram_bot] Non-fatal reply markup edit error: {e_suppressed}")
            if query.message:
                await query.message.reply_text(
                    f"⚡ <b>LIVE BROKER ORDER SUBMITTED</b>\n"
                    f"• Symbol: <b>{sym}</b> ({side} {qty} qty)\n"
                    f"• Order ID: <code>{exec_res.order_id}</code>\n"
                    f"• Status: <b>{exec_res.status}</b>\n"
                    f"• Broker Order ID: <code>{exec_res.broker_order_id}</code>",
                    parse_mode="HTML",
                )
        except Exception as e:
            logger.error(f"[TelegramBot] Live execution error for {alert_id}: {e}", exc_info=True)
            if query.message:
                await query.message.reply_text(
                    f"❌ <b>Live Execution Failure:</b> {e}", parse_mode="HTML"
                )
        return


def sanitize_telegram_html(text: str) -> str:
    """
    Sanitize text for Telegram HTML parse_mode:
    Preserves valid supported HTML tags (b, strong, i, em, u, ins, s, strike, del,
    code, pre, blockquote, tg-spoiler, a, span), while escaping stray or invalid
    literal '<' and '>' characters (e.g. '< 0.5%', '<>', '<<') to prevent HTTP 400
    'Unsupported start tag' entity parsing errors.
    """
    if not text or ("<" not in text and ">" not in text):
        return text

    # Regex matching supported Telegram tags
    tag_pattern = re.compile(
        r"(</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler)"
        r'(?:\s+[^>]*)?>|<span\s+class="tg-spoiler">|</span>|<a\s+href="[^"]*">|</a>)',
        re.IGNORECASE,
    )

    tokens = []
    last_idx = 0
    for match in tag_pattern.finditer(text):
        start, end = match.span()
        # Text before the valid tag: escape literal < and >
        segment = text[last_idx:start]
        segment = segment.replace("<", "&lt;").replace(">", "&gt;")
        tokens.append(segment)
        # Valid tag preserved verbatim
        tokens.append(match.group(0))
        last_idx = end

    # Remaining text after the last tag
    trailing = text[last_idx:]
    trailing = trailing.replace("<", "&lt;").replace(">", "&gt;")
    tokens.append(trailing)

    return "".join(tokens)


def format_telegram_push_payload(
    message: str,
    chat_id: Optional[str] = None,
    reply_to_message_id: Optional[int] = None,
    disable_notification: Optional[bool] = None,
    signal_id: Optional[str] = None,
    message_thread_id: Optional[int] = None,
    parse_mode: str = "HTML",
    alert_id: Optional[str] = None,
    is_update: Optional[bool] = None,
    reply_markup: Optional[dict[str, Any]] = None,
    symbol: Optional[str] = None,
) -> dict[str, Any]:
    """
    Construct the canonical Telegram sendMessage payload.
    Handles:
      1. Topic/Thread Partitioning: extracts topic ID from 'chat_id:topic_id' or TELEGRAM_TOPIC_ID.
      2. Thread Partitioning via reply_to_message_id: links updates/milestones back to the original call.
      3. Audio / Tone Differentiator: sets disable_notification=True for minor trailing ratchets or silent alerts.
      4. Explicit Lifecycle State: enforces top-level delivery when is_update is False.
    """
    target_chat_id = (
        str(chat_id).strip() if chat_id is not None and str(chat_id).strip() else _load_chat_id()
    )

    # Topic/thread parsing: support "chat_id:thread_id" syntax
    if target_chat_id and ":" in str(target_chat_id):
        parts = str(target_chat_id).split(":", 1)
        if parts[1].strip().isdigit():
            target_chat_id = parts[0].strip()
            if message_thread_id is None:
                message_thread_id = int(parts[1].strip())

    if message_thread_id is None:
        env_tid = os.environ.get("TELEGRAM_TOPIC_ID") or os.environ.get(
            "TELEGRAM_MESSAGE_THREAD_ID"
        )
        if env_tid and env_tid.strip().isdigit():
            message_thread_id = int(env_tid.strip())

    # Guard: FNO_INDEX channels (-1004380788314 and Free -1004298387260) strictly restricted to Nifty, Banknifty, Midcp, and Sensex
    fno_idx_env_id = os.environ.get("TELEGRAM_FNO_INDEX_CHAT_ID", "-1004380788314").strip()
    free_idx_env_id = os.environ.get("TELEGRAM_FREE_INDEX_CHAT_ID", "-1004298387260").strip()
    if target_chat_id and str(target_chat_id) in (fno_idx_env_id, free_idx_env_id):
        from engine.alert_preferences import is_fno_index_channel_allowed

        if symbol and not is_fno_index_channel_allowed(symbol):
            return {}
        # Check ONLY header/contract lines (top 3 non-empty lines) with HTML stripped,
        # never body bias prose (so a valid NIFTY alert mentioning NIFTYIT leadership passes).
        _hdr_lines = [
            re.sub(r"<[^>]+>", " ", ln).strip()
            for ln in str(message or "").splitlines()
            if ln.strip()
        ][:3]
        header_text = "\n".join(_hdr_lines)
        m_blocked = re.search(
            r"\b(FINNIFTY|BANKEX|NIFTYNXT50|CNXIT|NIFTYIT|NIFTYAUTO|NIFTYPHARMA|NIFTYMETAL|NIFTYENERGY)\b",
            header_text,
            re.IGNORECASE,
        )
        if m_blocked:
            return {}

    clean_message = (
        sanitize_telegram_html(message) if (parse_mode or "").upper() == "HTML" else message
    )
    payload: dict[str, Any] = {"chat_id": target_chat_id, "text": clean_message}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if message_thread_id:
        payload["message_thread_id"] = message_thread_id

    # Extract signal_id if not explicitly provided
    resolved_sig = (signal_id or "").lstrip("#").strip()
    if not resolved_sig:
        m = re.search(r"#(SIG_[a-zA-Z0-9_]+)", message)
        if m:
            resolved_sig = m.group(1).lstrip("#").strip()

    # Thread Partitioning via reply_to_message_id:
    # 1. Explicit False: Initial trade calls NEVER thread under prior messages
    if is_update is False:
        reply_to_message_id = None
    elif reply_to_message_id is None and (
        resolved_sig or alert_id or re.search(r"#(SIG_[a-zA-Z0-9_]+)", message)
    ):
        # 2. Defensive heuristic when caller did not pass is_update explicitly
        if is_update is None:
            is_new_call = bool(
                re.search(
                    r"\b(?:NEW\s+CALL|NEW\s+SETUP|CALL\s+SETUP|PUT\s+SETUP|NEW\s+TRADE\s+SETUP|NEW\s+RADAR|PRECURSOR\s+RADAR|EOD\s+WATCHLIST|WATCHLIST|ALPHA\s+VORTEX)\b",
                    message,
                    re.IGNORECASE,
                )
            )
            if is_new_call:
                is_update = False
            else:
                # Genuine update must carry an explicit UPDATE marker or milestone event header
                is_update = bool(
                    re.search(r"\bUPDATE\s*(?:#?\d+|·|:|-)\b", message, re.IGNORECASE)
                    or re.search(
                        r"\b(?:TARGET\s+\d+|FINAL\s+TARGET|TRAILING\s+STOP|VIEW\s+INVALIDATED|STOP\s+LOSS\s+HIT|RUNNER\s+EXIT|PROFIT\s+SECURED|BREAKEVEN\s+LOCKED|SPREAD\s+FREE-ROLL\s+UNLOCKED)\b",
                        message,
                        re.IGNORECASE,
                    )
                )

        if is_update:
            if resolved_sig or alert_id:
                reply_to_message_id = get_signal_message_id(
                    resolved_sig, chat_id=target_chat_id, alert_id=alert_id
                )
            if not reply_to_message_id:
                m_tag = re.search(r"#(SIG_[a-zA-Z0-9_]+)", message)
                if m_tag:
                    reply_to_message_id = get_signal_message_id(
                        m_tag.group(1), chat_id=target_chat_id, alert_id=alert_id
                    )

    if reply_to_message_id:
        payload["reply_to_message_id"] = int(reply_to_message_id)
        payload["allow_sending_without_reply"] = True
        payload["reply_parameters"] = {
            "message_id": int(reply_to_message_id),
            "allow_sending_without_reply": True,
        }

    # Audio / Tone Differentiator:
    # Silent (disable_notification=True): TRAIL RATCHET, PRECURSOR RADAR, EOD, morning brief
    # Audible (disable_notification=False): NEW CALL (non-precursor), TARGET 1/2/FINAL, STOP LOSS EXIT, INVALIDATED
    if disable_notification is None:
        header_lines = [ln.strip().upper() for ln in message.splitlines() if ln.strip()][:3]
        header_upper = "\n".join(header_lines) if header_lines else message.upper()
        _is_always_quiet = any(
            q in header_upper
            for q in (
                "PRECURSOR RADAR",
                "EARLY WARNING",
                "ADVANCE CALL",
                "WATCH ONLY",
                "MORNING BRIEF",
                "EOD REPORT",
                "POST-MARKET EOD WATCHLIST",
                "EOD WATCHLIST",
                "[SILENT]",
            )
        )
        _is_high_urgency = any(
            u in header_upper
            for u in (
                "TARGET 1 HIT",
                "TARGET 2 HIT",
                "T1 HIT",
                "T2 HIT",
                "FINAL TARGET HIT",
                "SL HIT",
                "INVALIDATED",
            )
        ) or (
            any(tok in header_upper for tok in ("NEW CALL", "NEW SETUP", "CALL SETUP", "PUT SETUP"))
            and not _is_always_quiet
        )
        _is_quiet_card = _is_always_quiet or any(
            q in header_upper
            for q in (
                "TRAIL_RATCHET",
                "TRAILING STOP RATCHET",
                "RISK_COMPRESSED",
                "RISK COMPRESSED",
                "BREAKEVEN_LOCKED",
            )
        )
        disable_notification = bool(_is_quiet_card and not _is_high_urgency)

    if disable_notification:
        payload["disable_notification"] = True

    if reply_markup is not None:
        payload["reply_markup"] = sanitize_reply_markup(reply_markup)

    return payload


def send_push(
    message: str,
    parse_mode: str = "HTML",
    bypass_dedup: bool = False,
    chat_id: Optional[str] = None,
    reply_to_message_id: Optional[int] = None,
    disable_notification: Optional[bool] = None,
    signal_id: Optional[str] = None,
    message_thread_id: Optional[int] = None,
    on_success: Optional[Callable[[int], None]] = None,
    alert_id: Optional[str] = None,
    is_update: Optional[bool] = None,
    reply_markup: Optional[dict[str, Any]] = None,
    wait: bool = False,
    symbol: Optional[str] = None,
) -> Optional[bool]:
    """
    Send a push notification to the configured Telegram chat, group, or channel.
    Called from alerts, morning brief scheduler, execution gate, etc.
    Non-blocking — runs in a background thread.
    Includes a 5-minute anti-flood message deduplication guard.
    Supports in-thread replies (reply_to_message_id), topic routing (message_thread_id),
    audible vs silent notification delivery (disable_notification), explicit lifecycle typing (is_update),
    and on_success callbacks.
    """
    import hashlib
    import time

    target_chat_id = (chat_id or "").strip() or _load_chat_id()
    if not target_chat_id:
        return False if wait else None

    try:
        token = _get_bot_token()
    except Exception:
        return False if wait else None

    resolved_sig = (signal_id or "").lstrip("#").strip()
    tags = [t.lstrip("#").strip() for t in re.findall(r"#(SIG_[a-zA-Z0-9_]+)", message)]
    if not resolved_sig and tags:
        resolved_sig = tags[0]

    is_update_flag = is_update
    if is_update_flag is None:
        head_sample = "\n".join((message or "").splitlines()[:4])
        is_new_call = bool(
            re.search(
                r"\b(?:NEW\s+CALL|NEW\s+TRADE\s+SETUP|NEW\s+RADAR|PRECURSOR\s+RADAR|EOD\s+WATCHLIST|WATCHLIST|ALPHA\s+VORTEX)\b",
                head_sample,
                re.IGNORECASE,
            )
            and not re.search(r"\bUPDATE\s*(?:#?\d+|·|:|-)\b", head_sample, re.IGNORECASE)
        )
        if is_new_call:
            is_update_flag = False
        else:
            is_update_flag = bool(
                re.search(r"\bUPDATE\s*(?:#?\d+|·|:|-)\b", head_sample, re.IGNORECASE)
                or re.search(
                    r"\b(?:TARGET\s+(?:0\.5|\d+)|FINAL\s+TARGET|TRAILING\s+STOP|VIEW\s+INVALIDATED|STOP\s+LOSS\s+HIT|STOP-LOSS\s+HIT|STOPPED\s+OUT|RUNNER\s+(?:EXIT|CLOSED)|PROFIT\s+SECURED|BREAKEVEN\s+LOCKED|SPREAD\s+(?:FREE-ROLL|70%\s+PROFIT|SHORT\s+STRIKE|RISK\s+MITIGATION)|VELOCITY\s+TIME-STOP|SETUP\s+(?:EXPIRED|DISQUALIFIED))\b",
                    head_sample,
                    re.IGNORECASE,
                )
            )

    now = time.time()
    if symbol and not is_update_flag:
        snoozed, rem_mins = is_symbol_snoozed(symbol)
        if snoozed:
            logger.info(
                f"[TelegramPush] Suppressed new alert push for snoozed symbol {symbol} ({rem_mins}m left)"
            )
            return False if wait else None

    if not bypass_dedup:
        normalized = _normalize_push_message(message)
        digest = hashlib.sha256(f"{target_chat_id}:{normalized}".encode("utf-8")).hexdigest()

        sig_root_key = (
            f"SIG_ROOT:{target_chat_id}:{resolved_sig}"
            if (resolved_sig and not is_update_flag)
            else None
        )
        sig_upd_key = None
        if resolved_sig and is_update_flag:
            head_line_norm = re.sub(
                r"\bupdate\s*(?:#\d+\s*)?",
                "update ",
                _normalize_push_message((message or "").splitlines()[0] if message else ""),
            ).strip()
            # Keep distinct SL ratchet values distinct while blocking duplicate un-numbered retries
            lvl_hint = ""
            if "trail" in head_line_norm or "ratchet" in head_line_norm:
                lvl_hint = _normalize_push_message(" ".join((message or "").splitlines()[:5]))
            sig_upd_key = hashlib.sha256(
                f"SIG_UPD:{target_chat_id}:{resolved_sig}:{head_line_norm}:{lvl_hint}".encode(
                    "utf-8"
                )
            ).hexdigest()

        with _push_dedup_lock:
            # Clean expired items if buffer is growing
            if len(_recent_push_digests) > 200:
                expired = [
                    k
                    for k, ts in _recent_push_digests.items()
                    if now - ts
                    > (1800.0 if str(k).startswith("SIG_ROOT:") else _PUSH_DEDUP_WINDOW_SEC)
                ]
                for k in expired:
                    del _recent_push_digests[k]

            last_sent = _recent_push_digests.get(digest, 0.0)
            if (now - last_sent) < _PUSH_DEDUP_WINDOW_SEC:
                logger.debug(
                    f"[TelegramPush] Suppressed duplicate push notification (hash={digest[:8]})"
                )
                return True if wait else None

            if sig_root_key:
                last_sig_root = _recent_push_digests.get(sig_root_key, 0.0)
                if (now - last_sig_root) < 1800.0:
                    logger.info(
                        f"[TelegramPush] Suppressed duplicate root signal #{resolved_sig} for chat {target_chat_id}"
                    )
                    return True if wait else None
                _recent_push_digests[sig_root_key] = now

            if sig_upd_key:
                last_sig_upd = _recent_push_digests.get(sig_upd_key, 0.0)
                if (now - last_sig_upd) < 180.0:
                    logger.info(
                        f"[TelegramPush] Suppressed duplicate milestone update for #{resolved_sig} in chat {target_chat_id}"
                    )
                    return True if wait else None
                _recent_push_digests[sig_upd_key] = now

            _recent_push_digests[digest] = now

    payload = format_telegram_push_payload(
        message=message,
        chat_id=target_chat_id,
        reply_to_message_id=reply_to_message_id,
        disable_notification=disable_notification,
        signal_id=signal_id,
        symbol=symbol,
        message_thread_id=message_thread_id,
        parse_mode=parse_mode,
        alert_id=alert_id,
        is_update=is_update,
        reply_markup=reply_markup,
    )
    if not payload or not payload.get("text"):
        return False if wait else None

    def _send() -> bool:
        if os.environ.get("CHANAKYA_TESTING") == "1" and not _ALLOW_TEST_DISPATCH:
            logger.debug(
                "[TelegramPush] Network call skipped during test execution (CHANAKYA_TESTING=1)"
            )
            return True
        if not _ALLOW_TEST_DISPATCH:
            _head_u = "\n".join(str(payload.get("text") or "").splitlines()[:3]).upper()
            if any(
                tag in _head_u
                for tag in ("[TEST]", "[SYNTHETIC]", "[DEMO]", "[MOCK]", "SYNTHETIC_TEST")
            ):
                logger.warning(
                    "[TelegramPush] Blocked explicit synthetic/test payload from production channel."
                )
                return False
        try:
            import httpx

            url = f"https://api.telegram.org/bot{token}/sendMessage"

            def _record_and_callback(data: dict[str, Any]) -> None:
                try:
                    msg_id = data.get("result", {}).get("message_id")
                    if msg_id:
                        keys_to_record = set()
                        if resolved_sig:
                            keys_to_record.add(resolved_sig)
                        for t in tags:
                            keys_to_record.add(t)
                        if alert_id:
                            keys_to_record.add(alert_id)
                        for k in keys_to_record:
                            record_signal_message_id(
                                k,
                                msg_id,
                                chat_id=target_chat_id,
                                alert_id=alert_id,
                                overwrite=not bool(is_update_flag),
                                text=message if not bool(is_update_flag) else None,
                            )
                        if is_update_flag and not _is_immutable_alerts_enabled():
                            # Scan ONLY the alert's header lines so footer Playbook/Original Plan
                            # text (e.g. "Book 50% at Target 1") never falsely promotes the root call.
                            head_upper = "\n".join((message or "").splitlines()[:3]).upper()
                            badge = None
                            if re.search(
                                r"\b(?:TARGET\s*1\s*(?:HIT|ACHIEVED)|T1\s*(?:HIT|REACHED|ACHIEVED))\b",
                                head_upper,
                            ):
                                badge = "[🏆 T1 HIT · SL TO COST]"
                            elif re.search(
                                r"\b(?:TARGET\s*2\s*(?:HIT|ACHIEVED)|T2\s*(?:HIT|REACHED|ACHIEVED))\b",
                                head_upper,
                            ):
                                badge = "[🎯 T2 HIT · FULL EXTENSION]"
                            elif re.search(
                                r"\b(?:FINAL\s+TARGET(?:\s+ACHIEVED)?|T3\s*(?:HIT|ACHIEVED))\b",
                                head_upper,
                            ):
                                badge = "[🏁 FINAL TARGET ACHIEVED]"
                            elif re.search(
                                r"\bSPREAD\s+70%\s+PROFIT\b",
                                head_upper,
                            ):
                                badge = "[🎯 SPREAD 70% PROFIT]"
                            elif re.search(
                                r"\bSPREAD\s+FREE-ROLL\b",
                                head_upper,
                            ):
                                badge = "[🛡️ SPREAD FREE-ROLL]"
                            elif re.search(
                                r"\b(?:TARGET\s*0\.5\s*(?:HIT|ACHIEVED)|T0\.5\s*(?:HIT|REACHED|ACHIEVED|DE-RISK))\b",
                                head_upper,
                            ):
                                badge = "[⚡ T0.5 SCALED]"
                            elif any(
                                w in head_upper
                                for w in (
                                    "INVALIDATED",
                                    "STOP LOSS HIT",
                                    "STOP-LOSS HIT",
                                    "STOPPED OUT",
                                    "SPREAD RISK MITIGATION EXIT",
                                    "SETUP DISQUALIFIED",
                                )
                            ):
                                badge = "[🛑 INVALIDATED / STOPPED OUT]"
                            elif any(
                                w in head_upper
                                for w in ("RUNNER CLOSED", "RUNNER EXIT", "PROFIT SECURED")
                            ):
                                badge = "[🏁 RUNNER CLOSED]"
                            elif "BREAKEVEN LOCKED" in head_upper:
                                badge = "[🛡️ BREAKEVEN LOCKED]"
                            elif any(
                                w in head_upper
                                for w in (
                                    "TRAILING STOP RATCHET",
                                    "TRAIL_RATCHET",
                                    "TRAIL RATCHET",
                                    "TRAIL SL",
                                )
                            ):
                                badge = "[🛡️ TRAIL RATCHETED]"

                            if badge and (resolved_sig or alert_id):
                                update_root_signal_status(
                                    signal_id=resolved_sig,
                                    alert_id=alert_id,
                                    status_badge=badge,
                                    chat_id=target_chat_id,
                                )
                        if on_success and callable(on_success):
                            try:
                                on_success(int(msg_id))
                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[bot.telegram_bot] Non-fatal on_success exception: {e_suppressed}"
                                )
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.telegram_bot] Non-fatal record_signal exception: {e_suppressed}"
                    )

            def _post_with_transient_retry(req_payload: dict[str, Any], req_timeout: float = 12.0):
                try:
                    return _telegram_post(
                        url, json=req_payload, timeout=req_timeout, chat_id=target_chat_id
                    )
                except (httpx.TimeoutException, httpx.ConnectError) as e_transient:
                    logger.info(
                        f"[TelegramPush] Transient network pause ({type(e_transient).__name__}) for chat {target_chat_id}; retrying once..."
                    )
                    time.sleep(0.8)
                    return _telegram_post(
                        url, json=req_payload, timeout=req_timeout, chat_id=target_chat_id
                    )

            # Stage 1: Attempt standard formatted dispatch
            resp = _post_with_transient_retry(payload, req_timeout=12.0)
            if resp.is_success:
                _record_and_callback(resp.json())
                return True

            err_data: dict[str, Any] = {}
            try:
                err_data = resp.json()
            except Exception as e_json:
                logger.debug("[TelegramPush] Non-JSON error response from Telegram: %s", e_json)

            # Respect Telegram 429 Retry-After backoff without triggering barebones flood spam
            if resp.status_code in (401, 403):
                logger.warning(
                    f"[TelegramPush] Telegram auth/permission error (HTTP {resp.status_code}) for chat {target_chat_id}; aborting retries."
                )
                return False
            if resp.status_code == 429:
                retry_after = float((err_data.get("parameters") or {}).get("retry_after", 5) or 5)
                capped_wait = max(1.0, min(retry_after, 15.0))
                logger.warning(
                    f"[TelegramPush] Telegram 429 flood control for chat {target_chat_id}; backing off {capped_wait:.1f}s"
                )
                time.sleep(capped_wait)
                resp_rl = _telegram_post(url, json=payload, timeout=10, chat_id=target_chat_id)
                if resp_rl.is_success:
                    _record_and_callback(resp_rl.json())
                    return True
                return False
            err_desc = err_data.get("description", resp.text[:200])

            logger.warning(
                f"[TelegramPush] Telegram API rejected message for chat {target_chat_id}: "
                f"HTTP {resp.status_code} - {err_desc}"
            )

            # Stage 2: Multi-Stage Adaptive Recovery based on Telegram error cause
            adaptive_payload = dict(payload)
            needs_adaptive_retry = False
            err_desc_lower = err_desc.lower()

            # 2a. Button data error (e.g. BUTTON_DATA_INVALID) -> strip reply_markup
            if "button_data_invalid" in err_desc_lower or "button" in err_desc_lower:
                if "reply_markup" in adaptive_payload:
                    adaptive_payload.pop("reply_markup", None)
                    needs_adaptive_retry = True
                    logger.info(
                        f"[TelegramPush] Stripped reply_markup for chat {target_chat_id} due to button error: {err_desc}"
                    )

            # 2b. Reply reference error (e.g. replied message not found) -> strip reply parameters
            if any(
                k in err_desc_lower
                for k in (
                    "replied",
                    "reply_to_message_id",
                    "message to be replied not found",
                    "reply_parameters",
                )
            ):
                if (
                    "reply_to_message_id" in adaptive_payload
                    or "reply_parameters" in adaptive_payload
                ):
                    adaptive_payload.pop("reply_to_message_id", None)
                    adaptive_payload.pop("reply_parameters", None)
                    adaptive_payload.pop("allow_sending_without_reply", None)
                    needs_adaptive_retry = True
                    logger.info(
                        f"[TelegramPush] Stripped reply parameters for chat {target_chat_id} due to reply error: {err_desc}"
                    )

            # 2c. Thread error (e.g. message thread not found) -> strip message_thread_id
            if "thread" in err_desc_lower:
                if "message_thread_id" in adaptive_payload:
                    adaptive_payload.pop("message_thread_id", None)
                    needs_adaptive_retry = True
                    logger.info(
                        f"[TelegramPush] Stripped message_thread_id for chat {target_chat_id} due to thread error: {err_desc}"
                    )

            # 2d. HTML parsing / entities error
            if any(
                k in err_desc_lower
                for k in ("can't parse entities", "parse", "tag", "html", "entity")
            ):
                clean_text = (
                    re.sub(r"<[^>]*>", "", message).replace("<", "").replace(">", "").strip()
                )
                adaptive_payload.pop("parse_mode", None)
                adaptive_payload["text"] = clean_text
                needs_adaptive_retry = True
                logger.info(
                    f"[TelegramPush] Stripped HTML formatting for chat {target_chat_id} due to parse error: {err_desc}"
                )

            if needs_adaptive_retry:
                resp2 = _post_with_transient_retry(adaptive_payload, req_timeout=12.0)
                if resp2.is_success:
                    logger.info(
                        f"[TelegramPush] Telegram adaptive retry succeeded for chat {target_chat_id}"
                    )
                    _record_and_callback(resp2.json())
                    return True

                err2_data: dict[str, Any] = {}
                try:
                    err2_data = resp2.json()
                except Exception as e_json:
                    logger.debug("[TelegramPush] Non-JSON error response on retry: %s", e_json)
                err2_desc = err2_data.get("description", resp2.text[:200])
                logger.warning(
                    f"[TelegramPush] Telegram adaptive retry failed for chat {target_chat_id}: "
                    f"HTTP {resp2.status_code} - {err2_desc}"
                )

            # Stage 3: Ultimate Fail-Safe Barebones Delivery (Zero-Blackout Guarantee)
            # Guarantees market setups and critical alerts are never lost
            barebones_text = (
                re.sub(r"<[^>]*>", "", message).replace("<", "").replace(">", "")[:4096].strip()
            )
            if barebones_text:
                barebones_payload = {
                    "chat_id": target_chat_id,
                    "text": barebones_text,
                }
                if barebones_payload != adaptive_payload:
                    resp3 = _post_with_transient_retry(barebones_payload, req_timeout=12.0)
                    if resp3.is_success:
                        logger.info(
                            f"[TelegramPush] Telegram barebones fail-safe succeeded for chat {target_chat_id}"
                        )
                        _record_and_callback(resp3.json())
                        return True

                    err3_data: dict[str, Any] = {}
                    try:
                        err3_data = resp3.json()
                    except Exception as e_json:
                        logger.debug(
                            "[TelegramPush] Non-JSON error response on fail-safe: %s", e_json
                        )
                    err3_desc = err3_data.get("description", resp3.text[:200])
                    logger.error(
                        f"[TelegramPush] Telegram barebones fail-safe failed for chat {target_chat_id}: "
                        f"HTTP {resp3.status_code} - {err3_desc}"
                    )
            return False
        except Exception as e:
            safe_err = re.sub(r"bot\d+:[A-Za-z0-9_-]{20,}", "bot<REDACTED>", str(e))
            logger.warning(
                f"[TelegramPush] Exception delivering push to Telegram chat {target_chat_id}: {safe_err}",
            )
            return False

    fut = _get_push_executor().submit(_send)
    if wait:
        try:
            return bool(fut.result(timeout=25.0))
        except Exception as exc_wait:
            logger.warning(f"[TelegramPush] Push timed out/failed waiting for delivery: {exc_wait}")
            return False
    return None


# Canonical alias for sending messages / broadcasts
send_message = send_push


def dispatch_audited_system_push(
    message: str,
    *,
    channel_source: str,
    parse_mode: str = "HTML",
    bypass_dedup: bool = False,
    chat_id: Optional[str] = None,
    reply_to_message_id: Optional[int] = None,
    disable_notification: Optional[bool] = None,
    signal_id: Optional[str] = None,
    message_thread_id: Optional[int] = None,
    on_success: Optional[Callable[[int], None]] = None,
    alert_id: Optional[str] = None,
    is_update: Optional[bool] = None,
    reply_markup: Optional[dict[str, Any]] = None,
    wait: bool = False,
) -> Optional[bool]:
    """
    Canonical audited delivery wrapper for non-alert-setup Telegram pushes
    (pre-market radars, ORB radars, API manual triggers, broker circuit-breaker alerts).

    Trade setups MUST still go through `auto_alert_engine` / `alert_manager` -> outbox_worker.
    """
    import os
    import sys

    if os.environ.get("CHANAKYA_TESTING") == "1" or os.environ.get("DEPLOY_MODE") == "test":
        # Allow unit tests that explicitly monkeypatch `bot.telegram_bot.send_push`
        if getattr(send_push, "__module__", "") == __name__:
            return None

    if (
        sys.argv
        and sys.argv[0] == "-c"
        and os.environ.get("ALLOW_MANUAL_TELEGRAM_DISPATCH", "0").lower() not in ("1", "true")
    ):
        return None

    logger.debug(
        "[TG_AUDIT] Dispatching audited push source=%s alert_id=%s signal_id=%s",
        channel_source,
        alert_id or "-",
        signal_id or "-",
    )
    try:
        return send_push(
            message,
            parse_mode=parse_mode,
            bypass_dedup=bypass_dedup,
            chat_id=chat_id,
            reply_to_message_id=reply_to_message_id,
            disable_notification=disable_notification,
            signal_id=signal_id,
            message_thread_id=message_thread_id,
            on_success=on_success,
            alert_id=alert_id,
            is_update=is_update,
            reply_markup=reply_markup,
            wait=wait,
        )
    except TypeError:
        return send_push(
            message,
            parse_mode=parse_mode,
            bypass_dedup=bypass_dedup,
            chat_id=chat_id,
        )


def push_alert(alert_desc: str) -> None:
    """Push an alert trigger notification."""
    send_push(f"🔔 <b>ALERT TRIGGERED</b>\n\n{alert_desc}")


def push_brief(brief_text: str) -> None:
    """Push a morning brief."""
    send_push(f"🇮🇳 <b>Morning Brief</b>\n\n{brief_text}")


def format_execution_alert_message(d: dict) -> str:
    """Format a crisp, actionable, zero-redundancy Execution Readiness notification for Telegram."""
    return render_equity_alert(d)


def push_execution_alert(report_dict: dict) -> None:
    """Push rich Execution Readiness notification to Telegram."""
    try:
        msg = format_execution_alert_message(report_dict)
        send_push(msg, parse_mode="HTML")
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")


def format_blast_alert(
    d: dict,
    underlying: str = "NIFTY",
    spot: float = 0.0,
    conviction_score: dict | None = None,
) -> str:
    """Format a crisp, high-conviction Gamma Blast / Order Book Squeeze alert for Telegram."""
    return render_fno_alert(d, underlying=underlying, spot=spot, conviction_score=conviction_score)


def send_blast_push(
    blast_data: dict,
    underlying: str = "NIFTY",
    spot: float = 0.0,
    conviction_score: dict | None = None,
    chat_id: Optional[str] = None,
) -> bool:
    """
    [DEPRECATED direct shadow helper] Prefer routing via auto_alert_engine.record_alert().
    Send an actionable Blast alert notification to Telegram.
    """
    logger.warning(
        f"[TelegramBot] Deprecated direct shadow push send_blast_push invoked for {underlying}; "
        "route production blasts via auto_alert_engine.record_alert()."
    )
    try:
        # Compute live conviction score if not provided
        if conviction_score is None:
            try:
                from engine.conviction_score import get_conviction_score

                cs = get_conviction_score(
                    underlying=underlying,
                    spot=spot,
                    blast_score=blast_data.get("score"),
                    vol_oi_ratio=blast_data.get("vol_oi_ratio"),
                    imbalance_ratio=blast_data.get("imbalance_ratio"),
                )
                conviction_score = cs.as_dict()
            except Exception:
                conviction_score = None

        msg = format_blast_alert(blast_data, underlying, spot, conviction_score)
        target_chat_id = (
            (chat_id or "").strip()
            or os.environ.get("TELEGRAM_FNO_CHAT_ID", "").strip()
            or os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
            or _load_chat_id()
        )
        send_push(msg, parse_mode="HTML", bypass_dedup=True, chat_id=target_chat_id)
        return True
    except Exception as e:
        logger.warning(f"Failed to send blast push to Telegram: {e}")
        return False


def format_precursor_alert(candidate_dict: dict) -> str:
    """Format a high-conviction Precursor Radar alert for Telegram push."""
    return render_precursor_alert(candidate_dict)


def send_precursor_push(candidate_dict: dict) -> bool:
    """[DEPRECATED direct shadow helper] Send an actionable Precursor Radar alert notification."""
    logger.warning(
        "[TelegramBot] Deprecated direct shadow push send_precursor_push invoked; "
        "prefer auto_alert_engine.record_alert()."
    )
    try:
        from engine.alert_preferences import alert_preferences, classify_alert_segment

        seg = classify_alert_segment(candidate_dict)
        target_chat_id = alert_preferences.get_telegram_chat_id(seg)
        msg = format_precursor_alert(candidate_dict)
        send_push(msg, parse_mode="HTML", bypass_dedup=True, chat_id=target_chat_id)
        return True
    except Exception as e:
        logger.warning(f"Failed to send precursor push to Telegram: {e}")
        return False


def format_asymmetric_alert(opp_dict: dict) -> str:
    """Format a high-conviction Asymmetric Opportunity (1:3+ R:R) alert for Telegram push."""
    return render_asymmetric_alert(opp_dict)


def send_asymmetric_push(opp_dict: dict) -> bool:
    """[DEPRECATED direct shadow helper] Send an actionable Asymmetric Opportunity alert notification."""
    logger.warning(
        "[TelegramBot] Deprecated direct shadow push send_asymmetric_push invoked; "
        "prefer auto_alert_engine.record_alert()."
    )
    try:
        from engine.alert_preferences import alert_preferences, classify_alert_segment

        seg = classify_alert_segment(opp_dict)
        target_chat_id = alert_preferences.get_telegram_chat_id(seg)
        msg = format_asymmetric_alert(opp_dict)
        send_push(msg, parse_mode="HTML", bypass_dedup=True, chat_id=target_chat_id)
        return True
    except Exception as e:
        logger.warning(f"Failed to send asymmetric push to Telegram: {e}")
        return False


# ── Alert Integration ────────────────────────────────────────


def patch_alert_manager() -> None:
    """
    Monkey-patch AlertManager._notify to also send Telegram push.
    Call this when the bot starts.
    """
    try:
        from engine.alerts import alert_manager

        original_notify = alert_manager._notify

        def _patched_notify(alert):
            original_notify(alert)
            push_alert(alert.describe())

        alert_manager._notify = _patched_notify
        logger.debug("Alert manager patched for Telegram push notifications")
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")


# ── Bot Runner ───────────────────────────────────────────────


def run_bot() -> None:
    """Start the Telegram bot (blocking — runs the event loop)."""
    (
        Update,
        Bot,
        ApplicationBuilder,
        CommandHandler,
        ContextTypes,
        MessageHandler,
        CallbackQueryHandler,
        filters,
    ) = _get_telegram()

    token = _get_bot_token()

    app = ApplicationBuilder().token(token).build()

    # Register command handlers (wrapped with _track_command for REPL badge)
    app.add_handler(CommandHandler("start", _track_command(cmd_start)))
    app.add_handler(CommandHandler("help", _track_command(cmd_help)))
    app.add_handler(CommandHandler("quote", _track_command(cmd_quote)))
    app.add_handler(CommandHandler("analyze", _track_command(cmd_analyze)))
    app.add_handler(CommandHandler("deepanalyze", _track_command(cmd_deepanalyze)))
    app.add_handler(CommandHandler("brief", _track_command(cmd_brief)))
    app.add_handler(CommandHandler("strikes", _track_command(cmd_strike_radar)))
    app.add_handler(CommandHandler("battleplan", _track_command(cmd_strike_radar)))
    app.add_handler(CommandHandler("orb", _track_command(cmd_orb_radar)))
    app.add_handler(CommandHandler("eod", _track_command(cmd_eod)))
    app.add_handler(CommandHandler("conviction", _track_command(cmd_conviction)))
    app.add_handler(CommandHandler("movers", _track_command(cmd_movers)))
    app.add_handler(CommandHandler("precursors", _track_command(cmd_precursors)))
    app.add_handler(CommandHandler("dryup", _track_command(cmd_dryup)))
    app.add_handler(CommandHandler("preinflection", _track_command(cmd_dryup)))
    app.add_handler(CommandHandler("pre_inflection", _track_command(cmd_dryup)))
    app.add_handler(CommandHandler("squeeze", _track_command(cmd_squeeze)))
    app.add_handler(CommandHandler("coilers", _track_command(cmd_squeeze)))
    app.add_handler(CommandHandler("recalibrate", _track_command(cmd_recalibrate)))
    app.add_handler(CommandHandler("calibrate", _track_command(cmd_recalibrate)))
    app.add_handler(CommandHandler("asymmetric", _track_command(cmd_asymmetric)))
    app.add_handler(CommandHandler("opps", _track_command(cmd_asymmetric)))
    app.add_handler(CommandHandler("scan", _track_command(cmd_scan)))
    app.add_handler(CommandHandler("radar", _track_command(cmd_scan)))
    app.add_handler(CommandHandler("quantradar", _track_command(cmd_quantradar)))
    app.add_handler(CommandHandler("armed", _track_command(cmd_quantradar)))
    app.add_handler(CommandHandler("readiness", _track_command(cmd_readiness)))
    app.add_handler(CommandHandler("desk", _track_command(cmd_desk)))
    app.add_handler(CommandHandler("pulse", _track_command(cmd_desk)))
    app.add_handler(CommandHandler("snooze", _track_command(cmd_snooze)))
    app.add_handler(CommandHandler("flows", _track_command(cmd_flows)))
    app.add_handler(CommandHandler("earnings", _track_command(cmd_earnings)))
    app.add_handler(CommandHandler("events", _track_command(cmd_events)))
    app.add_handler(CommandHandler("macro", _track_command(cmd_macro)))
    app.add_handler(CommandHandler("alert", _track_command(cmd_alert)))
    app.add_handler(CommandHandler("alerts", _track_command(cmd_alerts)))
    app.add_handler(CommandHandler("filter", _track_command(cmd_filter)))
    app.add_handler(CommandHandler("segments", _track_command(cmd_filter)))
    app.add_handler(CommandHandler("mute", _track_command(cmd_mute)))
    app.add_handler(CommandHandler("unmute", _track_command(cmd_unmute)))
    app.add_handler(CommandHandler("channels", _track_command(cmd_channels)))
    app.add_handler(CommandHandler("ping_all", _track_command(cmd_ping_all)))
    app.add_handler(CommandHandler("memory", _track_command(cmd_memory)))
    app.add_handler(CommandHandler("pnl", _track_command(cmd_pnl)))
    app.add_handler(CommandHandler("flatten", _track_command(cmd_flatten)))
    app.add_handler(CommandHandler("flattenall", _track_command(cmd_flatten)))
    app.add_handler(CallbackQueryHandler(_track_command(handle_alert_callback)))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _track_command(cmd_unknown)))

    async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.warning("Telegram bot update handler error: %s", context.error)

    app.add_error_handler(_on_error)

    # Patch alerts for push notifications
    patch_alert_manager()

    logger.debug("Telegram bot starting...")

    # ── Silence ALL output from this thread ──────────────────────────────
    # 1. Logging filter: blocks log records (httpx, websocket, LLM API, etc.)
    _thread_filter = _BotThreadFilter()
    for _handler in logging.root.handlers:
        _handler.addFilter(_thread_filter)

    # Also silence any logger that adds its own handlers (e.g. FyersDataSocket)
    logging.getLogger("FyersDataSocket").setLevel(logging.CRITICAL)

    # 2. Stdout wrapper: blocks plain print() calls from this thread.
    import sys

    if not isinstance(sys.stdout, _BotThreadFileWrapper):
        sys.stdout = _BotThreadFileWrapper(sys.stdout)

    # 3. Rich Console patch: Rich stores a direct reference to sys.stdout at
    #    Console() creation time, so replacing sys.stdout is not enough.
    #    Walk every live Console instance and wrap its _file attribute too.
    try:
        import gc
        from rich.console import Console as _RichConsole

        for _obj in gc.get_objects():
            if isinstance(_obj, _RichConsole):
                if _obj._file is not None and not getattr(_obj._file, "_bot_patched", False):
                    _obj._file = _BotThreadFileWrapper(_obj._file)
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")

    # run_polling() registers OS signal handlers which only work on the main
    # thread. Use the lower-level async API instead — no signal handlers at all.
    async def _run() -> None:
        async with app:
            await app.start()
            try:
                from telegram import BotCommand

                await app.bot.set_my_commands(
                    [
                        BotCommand("desk", "Unified desk pulse (mode, token, P&L, VIX, radar)"),
                        BotCommand("quote", "Live quote for stock, index, F&O or commodity"),
                        BotCommand("conviction", "12-factor conviction score & trade plan"),
                        BotCommand("alerts", "Active autonomous & manual alerts"),
                        BotCommand("scan", "Scan liquid universe for breakouts"),
                        BotCommand("precursors", "Pre-ignition coiling setups"),
                        BotCommand("dryup", "Pre-inflection volume dry-up radar"),
                        BotCommand("squeeze", "TTM squeeze coiling F&O radar"),
                        BotCommand("asymmetric", "1:3+ R:R asymmetric radar"),
                        BotCommand("strikes", "Pre-market index strike radar"),
                        BotCommand("orb", "Opening range breakout radar"),
                        BotCommand("quantradar", "Staged WATCH/ARMED/TRIGGERED radar"),
                        BotCommand("flows", "FII/DII institutional flows"),
                        BotCommand("macro", "Global macro dashboard"),
                        BotCommand("eod", "Post-market EOD report + Excel workbook"),
                        BotCommand("pnl", "Portfolio P&L snapshot"),
                        BotCommand("snooze", "Mute new alerts for a symbol temporarily"),
                        BotCommand("readiness", "Operational readiness & live gates"),
                        BotCommand("flatten", "Emergency flatten all positions"),
                        BotCommand("help", "Command reference"),
                    ]
                )
            except Exception as e_cmd:
                logger.debug(f"[TelegramBot] set_my_commands non-fatal error: {e_cmd}")
            await app.updater.start_polling()
            logger.info("Telegram bot polling started successfully.")
            # Keep running until cancelled or process exit
            while True:
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.warning("Bot polling event loop exception: %s", e)
                    await asyncio.sleep(5)

    while True:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_run())
            break
        except (KeyboardInterrupt, SystemExit):
            break
        except Exception as e:
            logger.error("Telegram bot runner error: %s. Retrying in 5 seconds...", e)
            import time

            time.sleep(5)
        finally:
            try:
                loop.close()
            except Exception as e_suppressed:
                logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")


def run_bot_background() -> threading.Thread:
    """Start the bot in a background thread (non-blocking, for REPL integration).
    If the bot is already running, returns the existing thread without starting a new one.
    """
    global _bot_thread
    if _bot_thread is not None and _bot_thread.is_alive():
        logger.debug("Bot thread already running — skipping duplicate start.")
        return _bot_thread
    _bot_thread = threading.Thread(target=run_bot, daemon=True, name="telegram-bot")
    _bot_thread.start()
    return _bot_thread


# ── CLI entry point ──────────────────────────────────────────


def _is_immutable_alerts_enabled() -> bool:
    """Return True when original/prior Telegram alerts are immutable (append-only threaded replies)."""
    return os.environ.get("TELEGRAM_IMMUTABLE_MESSAGES", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def edit_message_text(
    message_id: int,
    text: str,
    chat_id: Optional[str] = None,
    parse_mode: str = "HTML",
    reply_markup: Optional[dict[str, Any]] = None,
) -> bool:
    """
    Edits an existing Telegram message in-place via Telegram Bot API editMessageText.
    Enables live status badge updating and dynamic progress updates on root alerts.
    Non-blocking / thread-safe execution.
    """
    target_chat_id = (chat_id or "").strip() or _load_chat_id()
    if not target_chat_id or not message_id or not text:
        return False

    if os.environ.get("CHANAKYA_TESTING") == "1" and not _ALLOW_TEST_DISPATCH:
        logger.debug(
            f"[TelegramEdit] Skipped during test execution: editMessageText msg={message_id} chat={target_chat_id}"
        )
        return True

    try:
        token = _get_bot_token()
    except Exception:
        return False

    payload: dict[str, Any] = {
        "chat_id": target_chat_id,
        "message_id": int(message_id),
        "text": text,
        "parse_mode": parse_mode,
    }
    if reply_markup is not None:
        payload["reply_markup"] = sanitize_reply_markup(reply_markup)

    def _do_edit():
        try:
            url = f"https://api.telegram.org/bot{token}/editMessageText"
            resp = _telegram_post(url, json=payload, timeout=10, chat_id=target_chat_id)
            if resp.is_success:
                logger.info(
                    f"[TelegramEdit] Successfully updated message {message_id} in chat {target_chat_id}"
                )
                return True
            else:
                logger.debug(
                    f"[TelegramEdit] Telegram API rejected editMessageText for msg {message_id}: "
                    f"HTTP {resp.status_code} - {resp.text[:200]}"
                )
                return False
        except Exception as e:
            logger.debug(f"[TelegramEdit] editMessageText exception: {e}")
            return False

    threading.Thread(target=_do_edit, daemon=True, name="telegram-edit-worker").start()
    return True


def update_root_signal_status(
    signal_id: Optional[str] = None,
    alert_id: Optional[str] = None,
    status_badge: str = "[✅ T1 HIT · +36%]",
    chat_id: Optional[str] = None,
    new_text: Optional[str] = None,
) -> bool:
    """
    Locates the recorded root alert message in Telegram for a signal/alert and
    updates its status badge in-place via edit_message_text.

    Disabled by default when TELEGRAM_IMMUTABLE_MESSAGES=1 (append-only audit ledger).
    """
    if _is_immutable_alerts_enabled():
        logger.debug(
            "[TelegramImmutable] Refusing in-place badge edit for %s (%s); original alerts are immutable.",
            signal_id or alert_id,
            status_badge,
        )
        return False
    cand = (signal_id or alert_id or "").strip()
    if not cand:
        return False
    msg_id = get_signal_message_id(cand, chat_id=chat_id, alert_id=alert_id)
    if not msg_id:
        logger.debug(f"[TelegramEdit] No recorded message_id for {cand}; cannot update status")
        return False

    clean_chat = (chat_id or "").strip()
    if ":" in clean_chat:
        clean_chat = clean_chat.split(":", 1)[0].strip()

    badge = status_badge.strip()
    if not badge.startswith("["):
        badge = f"[{badge}]"

    if new_text:
        updated_text = new_text
    else:
        root_txt = get_signal_root_text(cand, chat_id=clean_chat, alert_id=alert_id)
        if not root_txt:
            logger.info(
                f"[TelegramEdit] Located root msg {msg_id} for {cand}, but no root text cached. Using fallback status: {badge}"
            )
            updated_text = f"<b>{badge}</b> <code>#{cand}</code>"
        else:
            # Status badge injection / replacement into root header
            # Match <b>[PROVENANCE] ...</b> with optional existing status badge [ ... ]
            prov_match = re.search(r"<b>\[(LIVE|TEST|OFF-MARKET)\](?:\s*\[[^\]]+\])?", root_txt)
            if prov_match:
                updated_text = re.sub(
                    r"<b>\[(LIVE|TEST|OFF-MARKET)\](?:\s*\[[^\]]+\])?",
                    lambda m: f"<b>[{m.group(1)}] {badge}",
                    root_txt,
                    count=1,
                )
            else:
                lines = root_txt.split("\n", 1)
                if len(lines) > 1:
                    updated_text = f"<b>{badge}</b> {lines[0]}\n{lines[1]}"
                else:
                    updated_text = f"<b>{badge}</b> {root_txt}"

    with _signal_map_lock:
        _signal_text_map[cand] = updated_text
        if clean_chat:
            _signal_text_map[f"{clean_chat}:{cand}"] = updated_text
    try:
        _save_threads()
    except Exception as e_suppressed:
        logger.debug(f"[bot.telegram_bot] Non-fatal exception suppressed: {e_suppressed}")

    logger.info(
        f"[TelegramEdit] Located root alert msg {msg_id} for {cand}. Dispatching in-place badge update: {badge}"
    )
    return edit_message_text(message_id=msg_id, text=updated_text, chat_id=clean_chat or None)


class TelegramBotProxy:
    """Thread-safe facade for Telegram push notifications and automated channel dispatch."""

    @staticmethod
    def send_push(*args, **kwargs) -> bool:
        return send_push(*args, **kwargs)

    @staticmethod
    def send_message(*args, **kwargs) -> bool:
        return send_message(*args, **kwargs)

    @staticmethod
    def push_alert(*args, **kwargs) -> bool:
        return push_alert(*args, **kwargs)

    @staticmethod
    def push_brief(*args, **kwargs) -> bool:
        return push_brief(*args, **kwargs)

    @staticmethod
    def send_blast_push(*args, **kwargs) -> bool:
        return send_blast_push(*args, **kwargs)

    @staticmethod
    def push_execution_alert(*args, **kwargs) -> bool:
        return push_execution_alert(*args, **kwargs)

    @staticmethod
    def edit_message_text(*args, **kwargs) -> bool:
        return edit_message_text(*args, **kwargs)

    @staticmethod
    def update_root_signal_status(*args, **kwargs) -> bool:
        return update_root_signal_status(*args, **kwargs)

    @staticmethod
    def get_signal_root_text(*args, **kwargs) -> Optional[str]:
        return get_signal_root_text(*args, **kwargs)


_telegram_bot_proxy = TelegramBotProxy()


def get_telegram_bot() -> TelegramBotProxy:
    """Return the singleton Telegram bot dispatch facade."""
    return _telegram_bot_proxy


if __name__ == "__main__":
    run_bot()


# ── Extracted Telegram command handler re-exports (backward compatibility) ──
from bot.commands_alerts import (
    cmd_alert as cmd_alert,
    cmd_alerts as cmd_alerts,
    cmd_channels as cmd_channels,
    cmd_desk as cmd_desk,
    cmd_filter as cmd_filter,
    cmd_memory as cmd_memory,
    cmd_ping_all as cmd_ping_all,
    cmd_pnl as cmd_pnl,
    cmd_readiness as cmd_readiness,
    cmd_unknown as cmd_unknown,
)
from bot.commands_analysis import (
    cmd_analyze as cmd_analyze,
    cmd_brief as cmd_brief,
    cmd_deepanalyze as cmd_deepanalyze,
    cmd_earnings as cmd_earnings,
    cmd_eod as cmd_eod,
    cmd_events as cmd_events,
    cmd_flows as cmd_flows,
    cmd_macro as cmd_macro,
    cmd_orb_radar as cmd_orb_radar,
    cmd_strike_radar as cmd_strike_radar,
)
from bot.commands_scanners import (
    cmd_asymmetric as cmd_asymmetric,
    cmd_conviction as cmd_conviction,
    cmd_dryup as cmd_dryup,
    cmd_movers as cmd_movers,
    cmd_precursors as cmd_precursors,
    cmd_quantradar as cmd_quantradar,
    cmd_recalibrate as cmd_recalibrate,
    cmd_scan as cmd_scan,
    cmd_squeeze as cmd_squeeze,
)
