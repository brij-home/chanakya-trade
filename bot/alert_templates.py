"""
bot/alert_templates.py — Compatibility facade for ChanakyaTrade Telegram card renderers & view models.

Pure view-model formatting and expiry/hedge helpers now live in `engine/alert_view_models/`.
Typed data contracts and HTML Telegram card renderers live in `bot/cards/`.
This facade preserves every public & private symbol exported by `bot.alert_templates`
so existing callers, monkeypatches, and tests require zero import changes.
"""

from __future__ import annotations

import logging

from engine.alert_view_models.contracts import (  # noqa: F401
    FMCG_SYMBOLS,
    HOTEL_SYMBOLS,
    INDEX_EXPIRY_WEEKDAY,
    INDEX_SYMBOLS,
    RETAIL_SYMBOLS,
    SHORT_SECTOR_MAP,
    _format_call_time_and_elapsed,
    _monthly_contract_expiry,
    _parse_ts_to_dt,
    get_last_thursday_of_month,
    get_no_chase_comparator,
    resolve_expiry_cycle,
    shorten_sector_name,
)
from engine.alert_view_models.formatting import (  # noqa: F401
    build_signal_ref,
    escape_tg,
    format_contract_display,
    format_price,
    format_short_pct,
    format_signal_badge_and_lot,
    generate_signal_ref,
    normalize_env_tag,
    parse_contract_components,
    strip_provenance_and_icons,
    wrap_expandable_blockquote,
)
from engine.alert_view_models.hedge_plan_vm import (  # noqa: F401
    _format_spread_leg_str,
    _resolve_monotonic_display_targets,
    _resolve_renderable_hedge_plan,
    format_runway_progress_bar,
    humanize_decisive_action,
)
from bot.cards.alert_data import EquityAlertData, FNOAlertData  # noqa: F401
from bot.cards.milestone_data import MilestoneAlertData  # noqa: F401
from bot.cards.standard_cards import (  # noqa: F401
    render_equity_alert,
    render_fno_alert,
    render_in_flight_warning_alert,
    render_precursor_alert,
    render_price_alert,
    render_primed_strike_clock_alert,
)
from bot.cards.asymmetric_card import render_asymmetric_alert  # noqa: F401
from bot.cards.milestone_card_targets import render_milestone_alert  # noqa: F401
from bot.cards.auto_alert_footer import render_auto_alert  # noqa: F401

format_auto_alert_telegram = render_auto_alert

logger = logging.getLogger("bot.alert_templates")

__all__ = [
    "INDEX_EXPIRY_WEEKDAY",
    "INDEX_SYMBOLS",
    "SHORT_SECTOR_MAP",
    "HOTEL_SYMBOLS",
    "RETAIL_SYMBOLS",
    "FMCG_SYMBOLS",
    "shorten_sector_name",
    "get_last_thursday_of_month",
    "resolve_expiry_cycle",
    "get_no_chase_comparator",
    "format_contract_display",
    "format_signal_badge_and_lot",
    "parse_contract_components",
    "build_signal_ref",
    "generate_signal_ref",
    "escape_tg",
    "format_price",
    "format_short_pct",
    "normalize_env_tag",
    "strip_provenance_and_icons",
    "wrap_expandable_blockquote",
    "humanize_decisive_action",
    "format_runway_progress_bar",
    "FNOAlertData",
    "EquityAlertData",
    "MilestoneAlertData",
    "render_fno_alert",
    "render_equity_alert",
    "render_precursor_alert",
    "render_primed_strike_clock_alert",
    "render_asymmetric_alert",
    "render_milestone_alert",
    "render_price_alert",
    "render_in_flight_warning_alert",
    "render_auto_alert",
    "format_auto_alert_telegram",
]
