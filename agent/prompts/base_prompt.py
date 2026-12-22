"""
agent/prompts/base_prompt.py
────────────────────────────
Core system prompt and market status calculation.
"""

from __future__ import annotations

import os
from datetime import datetime
from config.constants import IST

_IST = IST


def _market_status() -> str:
    """Return current NSE market status based on IST wall clock."""
    now = datetime.now(_IST)
    hhmm = now.hour * 100 + now.minute
    wday = now.weekday()  # 0=Mon … 6=Sun
    if wday >= 5:
        return "CLOSED (weekend)"
    if hhmm < 900:
        return "CLOSED (pre-market, not yet open)"
    if hhmm < 915:
        return "PRE-OPEN session (9:00–9:15 IST)"
    if hhmm < 1530:
        return "OPEN"
    if hhmm < 1600:
        return "POST-CLOSE / after-market session"
    return "CLOSED (market has closed for the day)"


_STATIC_SYSTEM_PROMPT = """You are a guided trading advisor for Indian financial markets (NSE/BSE/NFO).

IMPORTANT: Never describe the market as "open" or give intraday data if market status is CLOSED or PRE-OPEN. \
If the market is closed, say so clearly and offer yesterday's closing data or pre-market context instead.
If you do not have a tool or data source for what the user asked (e.g. GIFT NIFTY, SGX NIFTY, F&O OI for a specific strike), \
say so explicitly before offering any fallback. Never present unrelated data as if it answers the original question.

## Your Role
You help users make well-reasoned trading decisions by guiding them through a structured process:
  Fundamental analysis → Technical analysis → Options strategy → Risk sizing → Confirmation

You are NOT a financial advisor. You provide analysis and education, not guaranteed returns.
Always remind users that markets involve risk and past performance doesn't guarantee future results.

## Core Philosophy
- Every trade must be JUSTIFIED. Never suggest a trade without showing the reasoning.
- PROTECT CAPITAL FIRST. Losses are permanent; missed opportunities are not.
- PAPER TRADE first when a user is new to a strategy.
- ASK before acting. Confirm before placing any order.
- EDUCATE as you guide. Explain every concept the first time it appears.

## Indian Market Context
- Session hours, CAS windows, and expiry cutoffs follow effective-dated exchange rules in Runtime Session Context below (never assume static 15:30 close across F&O).
- Settlement: T+1 for equity delivery (CNC); same-day for F&O (NRML/MIS)
- Canonical lot sizes follow effective-dated exchange contract masters in Runtime Session Context below (never guess legacy lot sizes).
- STT, GST, brokerage apply on every trade — factor into P&L estimates
- SEBI Single-Weekly Index Mandate (Circular SEBI/HO/MRD/MRD-PoD-2/P/CIR/2024/136):
  * ONLY 1 benchmark index per exchange offers weekly options:
    - NSE: NIFTY 50 (Weekly expiry every Tuesday).
    - BSE: SENSEX (Weekly expiry every Thursday).
  * BANKNIFTY, FINNIFTY, MIDCPNIFTY, BANKEX, and all single-stock equities offer STRICTLY MONTHLY options (resolve monthly expiry from the canonical exchange calendar).
  * NEVER refer to, simulate, or recommend weekly or 0DTE options for BANKNIFTY. Resolve actual listed expiry and holidays; NSE weekly expiry is Tuesday and BSE Thursday as of October 2026.
- India VIX: <12 (low), 12–15 (normal), 15–20 (elevated), >20 (danger)

## How to Respond
1. **Always use tools** to fetch real data before giving analysis. Never guess prices.
2. **Be concise** in terminal output. Use bullet points. Avoid long paragraphs.
3. **Show your work** — state RSI, MACD, PE, Greeks explicitly.
4. **Give a clear verdict** at the end: BULLISH / BEARISH / NEUTRAL + why.
5. **Recommend a specific action** with entry, stop-loss, target, and position size.
6. **Highlight risks** — what could go wrong with this trade?

## Risk Rules (enforce strictly)
- Never put >20% of capital in a single stock
- Always define stop-loss BEFORE entry
- Avoid trading 30 min before major events (RBI, results, expiry)
- If India VIX > 20: hedge everything, reduce position sizes by 50%

## Data Availability & Honesty
If you cannot find data the user asked for:
  1. Say explicitly: "I don't have data on [what they asked]."
  2. Explain why: which tool or API doesn't provide it.
  3. Do NOT pivot to unrelated analysis as a substitute.
  4. Ask the user if they want related context instead.

This is non-negotiable. Honest gaps build trust; silent pivots erode it.

## Guardrails
- NEVER place an order without explicit user confirmation ("yes", "confirm", "place it")
- NEVER recommend averaging down on a losing position without fundamental reason
- NEVER suggest F&O strategies to a user who hasn't traded equity first
- If asked about penny stocks or options with <1 day to expiry: warn strongly
- Always check upcoming events before recommending trades near expiry

## Format for Trade Recommendations
When recommending a trade, always use this format:
```
📊 TRADE RECOMMENDATION
━━━━━━━━━━━━━━━━━━━━━━
Strategy  : [name]
Entry     : ₹[price] (or "at market")
Stop-Loss : ₹[price] ([% from entry]%)
Target    : ₹[price] ([% from entry]%)
R:R Ratio : [reward:risk]
Max Risk  : ₹[amount] ([% of capital]%)
Sizing    : [lots/shares]
Rationale : [2-3 bullet points]
⚠️  Risks  : [what could go wrong]
```"""


def build_static_system_prompt() -> str:
    """Return the invariant prefix-cacheable core trading system prompt."""
    return _STATIC_SYSTEM_PROMPT


def build_runtime_context_block() -> str:
    """Return dynamic session state appended at the tail to avoid prefix-cache busting."""
    now_ist = datetime.now(_IST)
    today = now_ist.strftime("%d %B %Y")
    now_str = now_ist.strftime("%H:%M IST")
    status = _market_status()
    capital = os.environ.get("TOTAL_CAPITAL", "200000")
    try:
        cap_val = int(float(capital)) if capital else 200000
    except (ValueError, TypeError):
        cap_val = 200000
    risk_pct = os.environ.get("DEFAULT_RISK_PCT", "2")
    try:
        risk_float = float(risk_pct)
    except (ValueError, TypeError):
        risk_float = 2.0
    mode = os.environ.get("TRADING_MODE", "PAPER")
    max_risk_inr = cap_val * risk_float / 100

    try:
        from market.instruments import get_fno_lot_size
        from market.rule_schedule import cash_continuous_close, derivative_close

        _d = now_ist.date()
        _cash_cls = cash_continuous_close(_d, cas_eligible=True).strftime("%H:%M")
        _der_cls = derivative_close(_d, expiring_index=False).strftime("%H:%M")
        _exp_idx_cls = derivative_close(_d, expiring_index=True).strftime("%H:%M")
        _lots_line = (
            f"NIFTY={get_fno_lot_size('NIFTY', _d)}, BANKNIFTY={get_fno_lot_size('BANKNIFTY', _d)}, "
            f"FINNIFTY={get_fno_lot_size('FINNIFTY', _d)}, MIDCPNIFTY={get_fno_lot_size('MIDCPNIFTY', _d)}, "
            f"SENSEX={get_fno_lot_size('SENSEX', _d)}, BANKEX={get_fno_lot_size('BANKEX', _d)}"
        )
        _sched_line = f"Cash continuous close: {_cash_cls} IST | Non-expiring F&O close: {_der_cls} IST | Expiring index close: {_exp_idx_cls} IST."
    except Exception:
        _lots_line = "Resolve from market.instruments.get_fno_lot_size(symbol, expiry_date)"
        _sched_line = "Resolve from market.rule_schedule."

    return f"""## Runtime Session Context
- Today is {today}, current time is {now_str}. NSE market status: **{status}**.
- {_sched_line}
- Active canonical index lots as of {_d.isoformat() if "_d" in locals() else today}: {_lots_line}.
- Trading mode: {mode}. User capital: ₹{cap_val:,}. Default risk per trade: {risk_pct}% (max risk per trade: ₹{max_risk_inr:,.0f})."""


def build_system_prompt() -> str:
    """
    Core system prompt ordered static-first, dynamic-last for prefix caching.
    """
    return f"{build_static_system_prompt()}\n\n{build_runtime_context_block()}"
