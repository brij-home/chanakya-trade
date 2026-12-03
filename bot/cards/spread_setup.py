"""Modular Defined-Risk Spread card helper."""

from __future__ import annotations

from typing import Any


def format_spread_summary_line(hedge_plan: dict[str, Any]) -> str:
    """Render concise 1-line defined-risk spread summary (legs, net debit, max P&L, breakeven)."""
    if not isinstance(hedge_plan, dict) or not hedge_plan:
        return ""
    strat = str(hedge_plan.get("strategy", "DEFINED SPREAD")).replace("_", " ").title()
    buy_leg = hedge_plan.get("buy_leg", "")
    sell_leg = hedge_plan.get("sell_leg", "")
    net_debit = hedge_plan.get("net_debit_per_share")
    max_loss = hedge_plan.get("max_loss")
    max_profit = hedge_plan.get("max_profit")
    be_spot = hedge_plan.get("breakeven_spot")
    rr = hedge_plan.get("risk_reward", "")
    debit_txt = f"Net Debit ₹{float(net_debit):,.1f}" if net_debit else ""
    risk_txt = f"Max Loss ₹{float(max_loss):,.0f}" if max_loss else ""
    prof_txt = f"Max Gain ₹{float(max_profit):,.0f}" if max_profit else ""
    be_txt = f"BE Spot {float(be_spot):,.0f}" if be_spot else ""
    metrics_row = " | ".join(x for x in (debit_txt, risk_txt, prof_txt, rr, be_txt) if x)
    return f"🛡️ <b>{strat}:</b> {buy_leg} / {sell_leg}\n  └ <i>{metrics_row}</i>"
