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


def format_compact_watch_card(
    *,
    contract_display: str,
    trigger_price: float,
    stop_loss: float,
    targets: list[float],
    lot_size: int = 1,
    dte: Optional[int] = None,
    context: str = "",
) -> str:
    """Render an ultra-scannable 4-line advance conditional WATCHLIST card."""
    dte_tag = f" ({dte} DTE" if dte is not None else " ("
    lot_tag = f" · Lot {lot_size})" if lot_size > 1 else (")" if dte is not None else "")
    meta = f"{dte_tag}{lot_tag}".strip()
    if meta == "()":
        meta = ""
    risk_pts = max(0.0, trigger_price - stop_loss)
    risk_rs = f" (₹{round(risk_pts * lot_size):,.0f}/lot)" if lot_size > 1 and risk_pts > 0 else ""
    tgt_str = " / ".join(f"{t:,.1f}" for t in targets if t > 0)
    lines = [
        f"<b>[WATCH] {contract_display}</b> {meta}".strip(),
        f"<b>BUY ABOVE:</b> <code>₹{trigger_price:,.1f}</code> | <b>SL:</b> <code>₹{stop_loss:,.1f}</code>{risk_rs}",
        f"<b>TGT:</b> <code>{tgt_str}</code>",
    ]
    if context:
        lines.append(f"<i>{context}</i>")
    return "\n".join(lines)
