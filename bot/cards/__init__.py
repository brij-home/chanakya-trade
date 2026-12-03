"""
bot/cards/
──────────
Modular Telegram card builders decomposed from alert_templates.py for institutional readability,
SEBI-clean formatting, explicit WATCH ONLY primed cards, and compact milestone threads.
"""

from bot.cards.milestone_reply import format_compact_milestone_reply
from bot.cards.option_setup import (
    format_cost_be_and_ev_line,
    format_disaster_floor_tag,
)
from bot.cards.spread_setup import format_spread_summary_line
from bot.cards.watch_primed import format_watch_only_banner

__all__ = [
    "format_cost_be_and_ev_line",
    "format_disaster_floor_tag",
    "format_spread_summary_line",
    "format_watch_only_banner",
    "format_compact_milestone_reply",
]
