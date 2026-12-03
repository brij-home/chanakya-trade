"""Modular Option Setup card formatting helpers (Cost-BE, signed EV, dynamic Disaster Floor)."""

from __future__ import annotations

from typing import Any, Optional

from engine.alert_view_model import (
    compute_display_cost_be,
    format_signed_ev_r,
    resolve_display_disaster_pct,
)


def format_cost_be_and_ev_line(
    *,
    entry: Optional[float],
    lot_size: int = 0,
    exchange: str = "NFO",
    ev_val: Any = None,
    alert: Any = None,
) -> str:
    """Format true Cost-BE pill and correctly signed EV string."""
    parts: list[str] = []
    if entry and float(entry) > 0:
        cbe = compute_display_cost_be(
            float(entry),
            lot_size=int(lot_size or 0),
            exchange=exchange,
            is_option=True,
            alert=alert,
        )
        if cbe > 0:
            parts.append(f"Cost-BE: ₹{cbe:,.2f}")
    ev_fmt = format_signed_ev_r(ev_val)
    if ev_fmt:
        parts.append(f"🧠 <b>EV:</b> <b>{ev_fmt}</b>")
    return " | ".join(parts)


def format_disaster_floor_tag(
    entry: Optional[float],
    disaster_stop: Optional[float],
    *,
    fallback_pct: Optional[int] = None,
    decimals: int = 1,
) -> str:
    """Format accurate disaster floor label using computed actual percentage instead of static '-32%'."""
    if not disaster_stop or float(disaster_stop) <= 0:
        return ""
    d_val = float(disaster_stop)
    pct = resolve_display_disaster_pct(entry, d_val)
    if pct is None:
        pct = fallback_pct
    pct_str = f"{pct}% " if pct is not None else ""
    return f" [Disaster Floor: {pct_str}@ ₹{d_val:,.{decimals}f}]"
