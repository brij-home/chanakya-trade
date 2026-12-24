"""Pure stateless HTML formatting, keyboard sanitization, and payload builders for Telegram.

Extracted from `bot/telegram_bot.py` so formatting rules, FNO_INDEX header guards, quiet-card
audio classification, and 64-byte inline-keyboard bounds stay cohesive and testable without
touching bot I/O or callback-registry state.
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable, Optional


def md_to_html(text: str) -> str:
    """Convert common markdown to Telegram-compatible HTML.

    Handles: **bold**, *italic*, `code`, ```blocks```, ### headers,
    horizontal rules (━━━ / ---), and escapes HTML special chars first.
    """
    text = text.replace("&", "&amp;")
    text = text.replace("<", "&lt;")
    text = text.replace(">", "&gt;")
    text = re.sub(r"```(?:\w*\n)?(.*?)```", r"<pre>\1</pre>", text, flags=re.DOTALL)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"^#{1,3}\s+(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    text = re.sub(r"━{3,}", "—", text)
    text = re.sub(r"^-{3,}$", "—", text, flags=re.MULTILINE)
    return text


def sanitize_telegram_html(text: str) -> str:
    """Sanitize text for Telegram HTML parse_mode.

    Preserves valid supported HTML tags (b, strong, i, em, u, ins, s, strike, del,
    code, pre, blockquote, tg-spoiler, a, span), while escaping stray or invalid
    literal '<' and '>' characters (e.g. '< 0.5%', '<>', '<<') to prevent HTTP 400
    'Unsupported start tag' entity parsing errors.
    """
    if not text or ("<" not in text and ">" not in text):
        return text

    tag_pattern = re.compile(
        r"(</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler)"
        r'(?:\s+[^>]*)?>|<span\s+class="tg-spoiler">|</span>|<a\s+href="[^"]*">|</a>)',
        re.IGNORECASE,
    )

    tokens = []
    last_idx = 0
    for match in tag_pattern.finditer(text):
        start, end = match.span()
        segment = text[last_idx:start]
        segment = segment.replace("<", "&lt;").replace(">", "&gt;")
        tokens.append(segment)
        tokens.append(match.group(0))
        last_idx = end

    trailing = text[last_idx:]
    trailing = trailing.replace("<", "&lt;").replace(">", "&gt;")
    tokens.append(trailing)
    return "".join(tokens)


def build_alert_execution_keyboard(
    alert_id: str,
    callback_data_builder: Callable[[str, str], str],
) -> dict[str, Any]:
    """Construct 1-tap mobile execution & trader utility buttons bounded <= 64 bytes."""
    return {
        "inline_keyboard": [
            [
                {
                    "text": "⚡ Execute Live",
                    "callback_data": callback_data_builder("exec_live", alert_id),
                },
                {
                    "text": "🛡️ Paper Trade",
                    "callback_data": callback_data_builder("exec_paper", alert_id),
                },
                {
                    "text": "❌ Dismiss",
                    "callback_data": callback_data_builder("dismiss", alert_id),
                },
            ],
            [
                {
                    "text": "🔄 Live CMP",
                    "callback_data": callback_data_builder("live_cmp", alert_id),
                },
                {
                    "text": "📐 Risk Size",
                    "callback_data": callback_data_builder("risk_size", alert_id),
                },
                {
                    "text": "🔕 Mute 1h",
                    "callback_data": callback_data_builder("snooze_1h", alert_id),
                },
            ],
        ]
    }


def sanitize_reply_markup(
    reply_markup: Optional[dict[str, Any]],
    callback_data_builder: Callable[[str, str], str],
    raw_callback_compactor: Callable[[str], str],
) -> Optional[dict[str, Any]]:
    """Sanitize reply_markup ensuring all callback_data obey Telegram's 64-byte limit."""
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
                    btn_copy["callback_data"] = callback_data_builder(act, val)
                else:
                    btn_copy["callback_data"] = raw_callback_compactor(cb_str)
            sanitized_row.append(btn_copy)
        sanitized_rows.append(sanitized_row)

    res = dict(reply_markup)
    res["inline_keyboard"] = sanitized_rows
    return res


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
    *,
    load_chat_id_fn: Callable[[], str],
    get_signal_message_id_fn: Callable[..., Optional[int]],
    sanitize_reply_markup_fn: Callable[[Optional[dict[str, Any]]], Optional[dict[str, Any]]],
) -> dict[str, Any]:
    """Construct the canonical Telegram sendMessage payload."""
    target_chat_id = (
        str(chat_id).strip() if chat_id is not None and str(chat_id).strip() else load_chat_id_fn()
    )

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

    fno_idx_env_id = os.environ.get("TELEGRAM_FNO_INDEX_CHAT_ID", "-1004380788314").strip()
    free_idx_env_id = os.environ.get("TELEGRAM_FREE_INDEX_CHAT_ID", "-1004298387260").strip()
    if target_chat_id and str(target_chat_id) in (fno_idx_env_id, free_idx_env_id):
        from engine.alert_preferences import is_fno_index_channel_allowed

        if symbol and not is_fno_index_channel_allowed(symbol):
            return {}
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

    resolved_sig = (signal_id or "").lstrip("#").strip()
    if not resolved_sig:
        m = re.search(r"#(SIG_[a-zA-Z0-9_]+)", message)
        if m:
            resolved_sig = m.group(1).lstrip("#").strip()

    if is_update is False:
        reply_to_message_id = None
    elif reply_to_message_id is None and (
        resolved_sig or alert_id or re.search(r"#(SIG_[a-zA-Z0-9_]+)", message)
    ):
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
                reply_to_message_id = get_signal_message_id_fn(
                    resolved_sig, chat_id=target_chat_id, alert_id=alert_id
                )
            if not reply_to_message_id:
                m_tag = re.search(r"#(SIG_[a-zA-Z0-9_]+)", message)
                if m_tag:
                    reply_to_message_id = get_signal_message_id_fn(
                        m_tag.group(1), chat_id=target_chat_id, alert_id=alert_id
                    )

    if reply_to_message_id:
        payload["reply_to_message_id"] = int(reply_to_message_id)
        payload["allow_sending_without_reply"] = True
        payload["reply_parameters"] = {
            "message_id": int(reply_to_message_id),
            "allow_sending_without_reply": True,
        }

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
        payload["reply_markup"] = sanitize_reply_markup_fn(reply_markup)

    return payload
