"""Modular PRIMED / EARLY_WARNING Watch-Only banner helper."""

from __future__ import annotations

from typing import Optional


def format_watch_only_banner(
    *,
    spot_trigger: Optional[str] = None,
    contract_display: str = "",
    invalidation: Optional[str] = None,
) -> str:
    """Render unambiguous WATCH ONLY warning so pre-breakout alerts are never market-chased."""
    details: list[str] = ["🔭 <b>WATCH ONLY · DO NOT ENTER YET</b>"]
    if spot_trigger:
        details.append(f"Trigger: <code>{spot_trigger}</code>")
    if contract_display:
        details.append(f"Contract: <b>{contract_display}</b>")
    if invalidation:
        details.append(f"Invalidation: <code>{invalidation}</code>")
    return " | ".join(details)
