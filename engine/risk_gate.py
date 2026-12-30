"""
engine/risk_gate.py
───────────────────
Deterministic risk gate — runs BEFORE any LLM call.

Pre-computes what actions are ALLOWED for a symbol and returns structured
constraints that get injected into the LLM synthesis prompt as hard limits.

Never calls the LLM. Pure deterministic rules, safe to call at any time.

Usage:
    from engine.risk_gate import compute_allowed_actions

    allowed = compute_allowed_actions("INFY", "NSE")
    if not allowed.allowed:
        # blocked — skip LLM, return a message
        ...
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date
from typing import Literal


@dataclass
class AllowedAction:
    """
    Pre-computed constraints for a symbol, produced by compute_allowed_actions().

    Passed to the LLM synthesis prompt as non-negotiable hard limits.
    """

    symbol: str
    allowed: bool  # False = blocked entirely
    direction: Literal["BUY_ONLY", "SELL_ONLY", "BOTH", "NONE"]
    max_qty: int  # max shares allowed (0 if blocked)
    max_capital: float  # max INR value (0 if blocked)
    flags: list[str]  # e.g. ["EARNINGS_PROXIMITY", "HIGH_VOLATILITY", "LOW_CASH", "TILT_LOCKOUT"]
    block_reason: str = ""  # non-empty if allowed=False
    warnings: list[str] = field(default_factory=list)  # non-blocking warnings
    requires_double_confirmation: bool = False
    disclaimers: list[str] = field(default_factory=list)
    coaching_recommendations: list[str] = field(default_factory=list)


# ── Internal helpers ──────────────────────────────────────────


def _get_risk_limits():
    """Return the global risk_limits singleton. Overridable in tests."""
    from engine.risk_limits import risk_limits

    return risk_limits


def _get_capital(capital: float | None) -> float:
    """Resolve total capital: use supplied value or fall back to env."""
    if capital is not None:
        return float(capital)
    return float(os.environ.get("TOTAL_CAPITAL", "200000"))


def _get_price(symbol: str, prices: dict | None) -> float | None:
    """Look up price from supplied prices dict (case-insensitive)."""
    if not prices:
        return None
    upper = symbol.upper()
    return prices.get(upper) or prices.get(symbol)


def _get_existing_position_value(
    symbol: str,
    portfolio: dict | None,
) -> float:
    """
    Return the current market value of an existing position for this symbol.

    portfolio: {symbol: {qty, avg_price, current_price}}
    """
    if not portfolio:
        return 0.0
    upper = symbol.upper()
    pos = portfolio.get(upper) or portfolio.get(symbol)
    if not pos:
        return 0.0
    qty = float(pos.get("qty", 0))
    price = float(pos.get("current_price") or pos.get("avg_price", 0))
    return qty * price


def _get_existing_sector_value(
    symbol: str,
    portfolio: dict | None,
    prices: dict | None = None,
) -> tuple[float, str, str]:
    """
    Compute total market value of existing positions in portfolio belonging to
    the same institutional sector as `symbol`.

    portfolio: {symbol: {qty, avg_price, current_price}}
    Returns: (total_sector_val, sector_id, sector_name)
    """
    if not portfolio:
        return 0.0, "", ""

    try:
        from analysis.universe import get_stock_sector

        target_sec_id, target_sec_name = get_stock_sector(symbol)
    except Exception:
        return 0.0, "", ""

    if not target_sec_id or target_sec_id in ("broad_market", "unknown", "currency", "etf"):
        return 0.0, target_sec_id, target_sec_name

    sector_total = 0.0
    for pos_sym, pos_data in portfolio.items():
        if not isinstance(pos_data, dict):
            continue
        qty = float(pos_data.get("qty", 0))
        if qty <= 0:
            continue

        try:
            pos_sec_id, _ = get_stock_sector(pos_sym)
        except Exception:
            continue

        if pos_sec_id == target_sec_id:
            p = float(pos_data.get("current_price") or pos_data.get("avg_price") or 0.0)
            if p <= 0 and prices:
                p = float(_get_price(pos_sym, prices) or 0.0)
            sector_total += qty * p

    return sector_total, target_sec_id, target_sec_name


def _days_until_event(symbol: str, upcoming_events: dict | None) -> int | None:
    """
    Return the number of calendar days until the next earnings event for this symbol.

    upcoming_events: {symbol: "YYYY-MM-DD"}
    Returns None if no event is known.
    """
    if not upcoming_events:
        return None
    upper = symbol.upper()
    event_str = upcoming_events.get(upper) or upcoming_events.get(symbol)
    if not event_str:
        return None
    try:
        from config.constants import now_ist

        today_val = now_ist().date()
    except Exception:
        today_val = date.today()
    try:
        event_date = date.fromisoformat(str(event_str))
        delta = (event_date - today_val).days
        return max(delta, 0)
    except (ValueError, TypeError):
        return None


# ── Core function ─────────────────────────────────────────────


def compute_allowed_actions(
    symbol: str,
    exchange: str = "NSE",
    portfolio: dict | None = None,  # {symbol: {qty, avg_price, current_price}}
    capital: float | None = None,  # total capital (reads from env if None)
    prices: dict | None = None,  # {symbol: current_price}
    upcoming_events: dict | None = None,  # {symbol: "YYYY-MM-DD"} earnings dates
    vix: float | None = None,  # India VIX value (None = skip VIX check)
    max_sector_pct: float = 0.30,  # Max portfolio concentration in a single sector (default 30%)
    dte: int | None = None,  # Days to expiry for derivative contracts
    direction: Literal["BULLISH", "BEARISH", "BOTH"] = "BULLISH",
    advisory_mode: bool = False,
    setup_tier: str | None = None,
) -> AllowedAction:
    """
    Compute what actions are allowed for this symbol before LLM sees it.

    Checks (in order):
    1. risk_limits.check() — daily loss cap, trade counts
    2. Earnings proximity — within 3 days? halve max_qty, add EARNINGS_PROXIMITY flag
    3. Position limit — existing position + new order > 10% of capital? reduce max_qty
    4. Sector concentration limit — existing sector exposure > max_sector_pct (30%)? cap/block
    5. Cash check — enough capital for at least 1 share?
    6. VIX regime — if VIX > 20, add HIGH_VOLATILITY flag, reduce max_qty by 50%

    Never calls LLM. Pure deterministic rules.
    Returns AllowedAction with all constraints pre-computed.
    """
    sym = symbol.upper()
    flags: list[str] = []
    warnings: list[str] = []
    disclaimers: list[str] = []
    coaching_recs: list[str] = []
    requires_double_confirmation: bool = False

    total_capital = _get_capital(capital)
    current_price = _get_price(sym, prices)

    # ── Guard: zero or missing capital ───────────────────────
    if total_capital <= 0:
        return AllowedAction(
            symbol=sym,
            allowed=False,
            direction="NONE",
            max_qty=0,
            max_capital=0.0,
            flags=flags,
            block_reason="No capital available",
            warnings=warnings,
        )

    # ── Check 1: Daily loss cap / trade counts / tilt lockout ────────────────
    rl = _get_risk_limits()
    is_advisory_active = advisory_mode or (
        os.environ.get("RISK_GATE_ADVISORY_MODE", "0").lower() in ("1", "true")
    )
    if is_advisory_active:
        preflight = rl.evaluate_preflight(
            sym, "BUY", 1, 0.0, allow_override=True, setup_tier=setup_tier
        )
        if preflight.flags:
            flags.extend(preflight.flags)
            warnings.extend(preflight.disclaimers)
            disclaimers.extend(preflight.disclaimers)
            coaching_recs.extend(preflight.coaching_recommendations)
            requires_double_confirmation = True
    else:
        try:
            # Use a zero-price dummy call to check daily caps and tilt lockout
            rl.check(sym, "BUY", 1, 0.0)
        except Exception as exc:
            reason = str(exc).splitlines()[0]
            if "tilt" in reason.lower():
                flags.append("TILT_LOCKOUT")
            return AllowedAction(
                symbol=sym,
                allowed=False,
                direction="NONE",
                max_qty=0,
                max_capital=0.0,
                flags=flags,
                block_reason=reason,
                warnings=warnings,
                requires_double_confirmation=True,
                disclaimers=[reason],
                coaching_recommendations=["Take a mindful break to protect mental clarity."],
            )

    # ── Single-Stock Position Limit (10% of capital) ──
    position_limit = total_capital * 0.10  # 10% cap

    existing_value = _get_existing_position_value(sym, portfolio)
    remaining_room = position_limit - existing_value

    # ── Sector Concentration Limit (e.g. 30% of total capital) ──
    if max_sector_pct and max_sector_pct > 0:
        sector_limit = total_capital * max_sector_pct
        existing_sector_value, sec_id, sec_name = _get_existing_sector_value(sym, portfolio, prices)
        if sec_id and sec_id not in ("broad_market", "unknown", "currency", "etf"):
            remaining_sector_room = sector_limit - existing_sector_value
            if remaining_sector_room <= 0:
                remaining_room = 0.0
                flags.append("SECTOR_CONCENTRATION_LIMIT")
                warnings.append(
                    f"Sector '{sec_name}' reached {max_sector_pct * 100:.0f}% concentration cap "
                    f"(₹{existing_sector_value:,.0f}/₹{sector_limit:,.0f})"
                )
            elif remaining_sector_room < remaining_room:
                remaining_room = remaining_sector_room
                flags.append("SECTOR_CONCENTRATION_LIMIT")
                warnings.append(
                    f"Sector '{sec_name}' capacity capped at remaining ₹{remaining_sector_room:,.0f} "
                    f"(max {max_sector_pct * 100:.0f}%)"
                )

    if current_price and current_price > 0:
        if remaining_room <= 0:
            # Already at or over the limit
            base_max_qty = 0
            if existing_value > 0 and "POSITION_LIMIT" not in flags:
                flags.append("POSITION_LIMIT")
        else:
            base_max_qty = int(remaining_room / current_price)
            if existing_value > 0:
                # There IS an existing position — flag that limit is partially consumed
                flags.append("POSITION_LIMIT")
    else:
        # Price is missing or non-positive — fail closed; do NOT invent /100 shares
        base_max_qty = 0
        flags.append("MISSING_PRICE")
        warnings.append("Missing current price — risk sizing cannot allocate shares")

    max_qty = base_max_qty
    max_capital = min(remaining_room, position_limit) if remaining_room > 0 else 0.0

    # ── Check 2: Earnings proximity ───────────────────────────
    days_to_event = _days_until_event(sym, upcoming_events)
    if days_to_event is not None and days_to_event <= 3:
        flags.append("EARNINGS_PROXIMITY")
        warnings.append(f"Earnings within {days_to_event} day(s) — position halved")
        max_qty = max(max_qty // 2, 0)
        max_capital = max_capital / 2.0

    # ── Check 3: Cash check ───────────────────────────────────
    if current_price and current_price > 0:
        if total_capital < current_price:
            # Can't even afford 1 share
            return AllowedAction(
                symbol=sym,
                allowed=False,
                direction="NONE",
                max_qty=0,
                max_capital=0.0,
                flags=flags,
                block_reason="Insufficient capital — cannot afford 1 share",
                warnings=warnings,
            )
        if total_capital < current_price * 5:
            flags.append("LOW_CASH")
            warnings.append("Low capital — fewer than 5 shares affordable")

    # ── Check 4: VIX regime ───────────────────────────────────
    if vix is not None and vix > 20:
        flags.append("HIGH_VOLATILITY")
        warnings.append(f"VIX {vix:.1f} — high volatility, position halved")
        max_qty = max(max_qty // 2, 0)
        max_capital = max_capital / 2.0

    # ── Check 5: SEBI Physical Settlement Delivery Risk (DTE <= 4) ───
    if dte is not None:
        from engine.position_sizer import check_sebi_physical_settlement_risk

        sebi_risk = check_sebi_physical_settlement_risk(
            sym, dte=dte, capital=total_capital, price=current_price
        )
        if sebi_risk.get("applicable"):
            if sebi_risk.get("blocked"):
                flags.append("SEBI_PHYSICAL_DELIVERY_RISK")
                return AllowedAction(
                    symbol=sym,
                    allowed=False,
                    direction="NONE",
                    max_qty=0,
                    max_capital=0.0,
                    flags=flags,
                    block_reason=sebi_risk["warning"],
                    warnings=warnings + [sebi_risk["warning"]],
                    requires_double_confirmation=True,
                )
            elif sebi_risk.get("warning"):
                flags.append("SEBI_PHYSICAL_DELIVERY_PROXIMITY")
                warnings.append(sebi_risk["warning"])

        # ── Check 6: SEBI 2026 Expiry Day 2% ELM & Margin Check (DTE == 0) ───
        if dte == 0:
            # For derivative indices/stocks on expiry date, warn about 2% ELM on short legs
            flags.append("SEBI_2026_EXPIRY_DAY")
            warnings.append(
                "[SEBI 2026] Expiry day derivative trading active: short option positions require an additional "
                "2.0% Extreme Loss Margin (ELM), and calendar spread offsets are eliminated."
            )

    # ── Check 7: Heavyweight Correlation Shield ───────────────
    try:
        from engine.options_hedging import audit_heavyweight_correlation_shield

        shield_res = audit_heavyweight_correlation_shield(
            sym, direction=direction, open_positions=portfolio
        )
        if shield_res.get("shield_triggered"):
            flags.append("CORRELATED_INDEX_EXPOSURE")
            haircut = shield_res.get("haircut_multiplier", 0.50)
            max_qty = max(1, int(max_qty * haircut)) if max_qty > 0 else 0
            max_capital = max_capital * haircut
            if shield_res.get("warning"):
                warnings.append(shield_res["warning"])
    except Exception as e_shield:
        import logging

        logging.getLogger(__name__).debug(f"[risk_gate] Correlation shield check: {e_shield}")

    # ── Final: determine direction ────────────────────────────
    if max_qty == 0:
        if existing_value > 0:
            direction_out: Literal["BUY_ONLY", "SELL_ONLY", "BOTH", "NONE"] = "SELL_ONLY"
            allowed_out = True  # Can manage / exit existing holding
            block_msg = ""
        else:
            direction_out = "NONE"
            allowed_out = False
            block_msg = (
                "Position limit reached — zero allocation allowed"
                if remaining_room <= 0
                else "Missing price or insufficient capacity — zero allocation allowed"
            )
    else:
        direction_out = "BOTH"
        allowed_out = True
        block_msg = ""

    # Co-pilot advisory sizing reduction: if behavioural flags triggered, advise 50% sizing
    if is_advisory_active and requires_double_confirmation and max_qty > 0:
        max_qty = max(1, int(max_qty * 0.5))
        max_capital = max_capital * 0.5

    return AllowedAction(
        symbol=sym,
        allowed=allowed_out,
        direction=direction_out,
        max_qty=max_qty,
        max_capital=max_capital,
        flags=flags,
        block_reason=block_msg,
        warnings=warnings,
        requires_double_confirmation=requires_double_confirmation,
        disclaimers=disclaimers,
        coaching_recommendations=coaching_recs,
    )
