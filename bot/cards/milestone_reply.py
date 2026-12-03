"""Compact threaded Telegram milestone reply card builder."""

from __future__ import annotations

from typing import Optional


def format_compact_milestone_reply(
    *,
    milestone_label: str,
    contract_title: str,
    ltp: float,
    r_multiple: Optional[float] = None,
    pnl_pts: Optional[float] = None,
    cost_be: Optional[float] = None,
    action_text: str = "",
    elapsed_txt: str = "",
) -> str:
    """Format crisp 3–5 line in-thread reply for T0.5/T1/T2/BE/SL updates."""
    metrics_bits: list[str] = []
    if r_multiple is not None:
        metrics_bits.append(f"{r_multiple:+.1f}R")
    if pnl_pts is not None:
        metrics_bits.append(f"{pnl_pts:+.1f} pts")
    if elapsed_txt:
        metrics_bits.append(elapsed_txt)
    m_line = f" ({' | '.join(metrics_bits)})" if metrics_bits else ""
    be_note = f" | Cost-BE: ₹{cost_be:,.2f}" if (cost_be and cost_be > 0) else ""
    lines = [
        f"📌 <b>[{milestone_label}] {contract_title}</b> @ <code>₹{ltp:,.2f}</code>{m_line}",
    ]
    if action_text:
        lines.append(f"• <b>Action:</b> {action_text}{be_note}")
    elif be_note:
        lines.append(f"• <b>Protection:</b> SL locked{be_note}")
    return "\n".join(lines)
