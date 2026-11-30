"""
engine/defined_risk_spreads.py
──────────────────────────────
Defined-risk Options Spread Builder for Indian Markets (NIFTY, BANKNIFTY, FINNIFTY, Stock F&O).

Eliminates retail option buying Theta bleed and unhedged selling blowups by automatically
constructing multi-leg hedged strategies with guaranteed maximum loss boundaries:
  - Bull Call Spread (Moderately Bullish, defined risk)
  - Bear Put Spread (Moderately Bearish, defined risk)
  - Bull Put Spread / Credit Put Spread (Mildly Bullish/Neutral income)
  - Bear Call Spread / Credit Call Spread (Mildly Bearish/Neutral income)
  - Iron Condor (Range-bound market neutral)
  - Long Calendar Spread (Volatility expansion & low IV regime)

Calculates:
  - Max Profit, Max Loss, Payoff Ratio (R:R)
  - Breakeven spot prices
  - Net Debit / Net Credit
  - Greeks aggregation (Net Delta, Theta, Gamma, Vega)
  - Margin benefit / Capital requirement estimate
"""

from __future__ import annotations
import logging

logger = logging.getLogger("engine.defined_risk_spreads")


from dataclasses import dataclass
from typing import Literal, Optional, Any
from engine.options_backtest import bs_premium


StrategyName = Literal[
    "BULL_CALL_SPREAD",
    "BEAR_PUT_SPREAD",
    "BULL_PUT_SPREAD",
    "BEAR_CALL_SPREAD",
    "IRON_CONDOR",
    "CALENDAR_SPREAD",
]


@dataclass
class SpreadLeg:
    symbol: str
    option_type: Literal["CE", "PE"]
    strike: float
    side: Literal["BUY", "SELL"]
    premium: float
    lot_size: int
    quantity: int  # contracts * lot_size
    dte: int = 7


@dataclass
class DefinedRiskSpread:
    strategy_name: StrategyName
    underlying: str
    spot_price: float
    lot_size: int
    legs: list[SpreadLeg]
    net_debit_or_credit: float  # > 0 net debit paid, < 0 net credit received
    max_profit: float
    max_loss: float
    risk_reward_ratio: float
    breakeven_points: list[float]
    capital_required: float
    sentiment: Literal["BULLISH", "BEARISH", "NEUTRAL", "RANGE_BOUND"]
    thesis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_name": self.strategy_name,
            "underlying": self.underlying,
            "spot_price": round(self.spot_price, 2),
            "lot_size": self.lot_size,
            "net_cashflow": round(self.net_debit_or_credit, 2),
            "net_debit_per_unit": round(self.net_debit_or_credit / max(1, self.lot_size), 2),
            "flow_type": "NET_DEBIT" if self.net_debit_or_credit > 0 else "NET_CREDIT",
            "max_profit": round(self.max_profit, 2),
            "max_loss": round(self.max_loss, 2),
            "risk_reward_ratio": round(self.risk_reward_ratio, 2),
            "breakeven_points": [round(b, 2) for b in self.breakeven_points],
            # spot_move_to_profit: index pts underlying must move from current spot
            # for spread to reach full profit at expiry.
            # BEAR_PUT_SPREAD: negative = spot must FALL by this many pts.
            "spot_move_to_profit": round(
                (self.breakeven_points[0] - self.spot_price) if self.breakeven_points else 0.0, 1
            ),
            "capital_required": round(self.capital_required, 2),
            "sentiment": self.sentiment,
            "thesis": self.thesis,
            "legs": [
                {
                    "option_type": leg.option_type,
                    "strike": leg.strike,
                    "side": leg.side,
                    "premium": round(leg.premium, 2),
                    "quantity": leg.quantity,
                }
                for leg in self.legs
            ],
        }


def _get_lot_size(symbol: str) -> int:
    try:
        from market.instruments import get_fno_lot_size

        ls = get_fno_lot_size(symbol)
        if ls and ls > 0:
            return ls
    except Exception as e_suppressed:
        logger.debug(
            f"[engine.defined_risk_spreads] Non-fatal exception suppressed: {e_suppressed}"
        )
    return 100


def _infer_implied_iv(
    spot: float,
    strike: float,
    dte: int,
    market_prem: float,
    option_type: str,
    default_iv: float = 0.25,
) -> float:
    """Bisect implied volatility from a real option premium so synthetic hedge legs stay calibrated."""
    if spot <= 0 or strike <= 0 or market_prem <= 0:
        return default_iv
    lo, hi = 0.05, 1.50
    for _ in range(24):
        mid = 0.5 * (lo + hi)
        est = bs_premium(spot, strike, max(1, dte), mid, option_type)
        if est < market_prem:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi), 4)


def _lookup_chain_premium(
    symbol: str,
    strike: float,
    option_type: str,
    expiry_date: Optional[str] = None,
) -> Optional[float]:
    """Fetch matching option contract LTP from live broker chain if connected."""
    try:
        from market.options import get_options_chain

        chain = get_options_chain(symbol) or []
        opt_u = option_type.upper()
        matches = [
            c
            for c in chain
            if getattr(c, "option_type", "").upper() == opt_u
            and abs(float(getattr(c, "strike", 0.0) or 0.0) - float(strike)) < 0.01
            and float(getattr(c, "last_price", 0.0) or 0.0) > 0
        ]
        if not matches:
            return None
        if expiry_date:
            exp_prefix = str(expiry_date)[:10]
            exact_exp = [
                c for c in matches if str(getattr(c, "expiry", "") or "")[:10] == exp_prefix
            ]
            if exact_exp:
                return float(getattr(exact_exp[0], "last_price", 0.0))
        return float(getattr(matches[0], "last_price", 0.0))
    except Exception:
        return None


def _select_debit_spread_short_wing(
    sym: str,
    spot: float,
    dte: int,
    eff_iv: float,
    option_type: Literal["CE", "PE"],
    buy_strike: float,
    buy_prem: float,
    step: float,
    *,
    short_strike: Optional[float] = None,
    short_premium: Optional[float] = None,
    expiry_date: Optional[str] = None,
) -> tuple[float, float]:
    """Select an OTM short hedge strike and premium with strictly positive debit < width."""
    is_call = option_type == "CE"
    default_step = (2 * step) if is_call else -(2 * step)
    has_valid_pinned_strike = bool(
        short_strike
        and ((short_strike > buy_strike) if is_call else (0 < short_strike < buy_strike))
    )
    best_sell = (
        float(short_strike) if has_valid_pinned_strike else max(step, buy_strike + default_step)
    )

    def _resolve_leg_premium(strike_val: float) -> float:
        bs_est = bs_premium(spot, strike_val, dte, eff_iv, option_type)
        chain_est = _lookup_chain_premium(sym, strike_val, option_type, expiry_date=expiry_date)
        if chain_est and chain_est > 0:
            # Reject stale/inverted OTM quotes exceeding long leg premium when BS est is coherent.
            if chain_est >= buy_prem and 0 < bs_est < buy_prem:
                return bs_est
            return chain_est
        return bs_est

    best_sell_prem = (
        float(short_premium)
        if short_premium and short_premium > 0
        else _resolve_leg_premium(best_sell)
    )

    if not has_valid_pinned_strike and not (short_premium and short_premium > 0):
        fallback_positive: Optional[tuple[float, float]] = None
        for mult in (2, 3, 4, 5):
            cand_s = buy_strike + (mult * step if is_call else -(mult * step))
            if cand_s <= 0:
                continue
            cand_p = _resolve_leg_premium(cand_s)
            width_c = (cand_s - buy_strike) if is_call else (buy_strike - cand_s)
            net_debit = buy_prem - cand_p
            if width_c > 0 and net_debit > 0:
                if fallback_positive is None:
                    fallback_positive = (cand_s, cand_p)
                if net_debit < (width_c * 0.85):
                    best_sell = cand_s
                    best_sell_prem = cand_p
                    break
        else:
            if best_sell_prem >= buy_prem and fallback_positive is not None:
                best_sell, best_sell_prem = fallback_positive

    return best_sell, best_sell_prem


def build_defined_risk_spread(
    underlying: str,
    spot_price: float,
    strategy: StrategyName,
    iv: float = 0.15,
    dte: int = 7,
    lot_size: Optional[int] = None,
    num_lots: int = 1,
    primary_strike: Optional[float] = None,
    primary_premium: Optional[float] = None,
    expiry_date: Optional[str] = None,
    short_strike: Optional[float] = None,
    short_premium: Optional[float] = None,
) -> DefinedRiskSpread:
    """
    Construct a defined-risk hedged options spread with mathematical payout constraints.

    Args:
        primary_strike: When provided, anchors the long leg to the alert's actual option
            strike instead of computing ATM from spot. Prevents phantom strike generation
            when alert.ltp (option premium) was mistakenly used as spot_price in legacy code.
        primary_premium: Actual market premium for the primary (long) leg. When provided,
            used directly instead of the Black-Scholes estimate, giving realistic cashflow.
    """
    sym = underlying.upper()
    lots = lot_size or _get_lot_size(sym)
    total_qty = lots * num_lots
    spot = float(spot_price)

    # Calculate canonical strike interval from exchange master
    try:
        from market.symbol_master import get_strike_step

        step = float(get_strike_step(sym, spot=spot))
    except Exception:
        step = 0.0

    if step <= 0.0:
        # Fallback to standard price ladder if master is unavailable
        if spot > 30000:
            step = 100.0
        elif spot > 15000:
            step = 50.0
        elif spot > 1000:
            step = 20.0
        elif spot > 500:
            step = 10.0
        else:
            step = 5.0

    atm_strike = round(spot / step) * step

    legs = []
    breakevens = []
    sentiment: Literal["BULLISH", "BEARISH", "NEUTRAL", "RANGE_BOUND"] = "NEUTRAL"
    thesis = ""

    if strategy == "BULL_CALL_SPREAD":
        sentiment = "BULLISH"
        buy_strike = primary_strike if primary_strike and primary_strike > 0 else atm_strike
        buy_prem = (
            float(primary_premium)
            if primary_premium and primary_premium > 0
            else bs_premium(spot, buy_strike, dte, iv, "CE")
        )
        eff_iv = (
            _infer_implied_iv(spot, buy_strike, dte, buy_prem, "CE", default_iv=iv)
            if primary_premium and primary_premium > 0
            else iv
        )

        sell_strike, sell_prem = _select_debit_spread_short_wing(
            sym,
            spot,
            dte,
            eff_iv,
            "CE",
            buy_strike,
            buy_prem,
            step,
            short_strike=short_strike,
            short_premium=short_premium,
            expiry_date=expiry_date,
        )

        legs.append(SpreadLeg(sym, "CE", buy_strike, "BUY", buy_prem, lots, total_qty, dte))
        legs.append(SpreadLeg(sym, "CE", sell_strike, "SELL", sell_prem, lots, total_qty, dte))

        net_debit_per_unit = buy_prem - sell_prem
        net_flow = net_debit_per_unit * total_qty
        strike_width = sell_strike - buy_strike

        max_loss = max(0.0, net_flow)
        max_profit = max(0.0, (strike_width - net_debit_per_unit) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [buy_strike + net_debit_per_unit]
        capital = max_loss
        thesis = f"Moderately Bullish: Buy ATM {buy_strike:.0f} CE & Sell OTM {sell_strike:.0f} CE. Caps upside to hedge Theta bleed."

    elif strategy == "BEAR_PUT_SPREAD":
        sentiment = "BEARISH"
        # Anchor long leg to alert's actual strike when available (prevents phantom ATM from spot)
        buy_strike = primary_strike if primary_strike and primary_strike > 0 else atm_strike

        # Use real market premium for long leg when provided; chain quote or implied-IV BS estimate for hedge leg
        buy_prem = (
            float(primary_premium)
            if primary_premium and primary_premium > 0
            else bs_premium(spot, buy_strike, dte, iv, "PE")
        )
        eff_iv = (
            _infer_implied_iv(spot, buy_strike, dte, buy_prem, "PE", default_iv=iv)
            if primary_premium and primary_premium > 0
            else iv
        )
        sell_strike, sell_prem = _select_debit_spread_short_wing(
            sym,
            spot,
            dte,
            eff_iv,
            "PE",
            buy_strike,
            buy_prem,
            step,
            short_strike=short_strike,
            short_premium=short_premium,
            expiry_date=expiry_date,
        )

        legs.append(SpreadLeg(sym, "PE", buy_strike, "BUY", buy_prem, lots, total_qty, dte))
        legs.append(SpreadLeg(sym, "PE", sell_strike, "SELL", sell_prem, lots, total_qty, dte))

        net_debit_per_unit = buy_prem - sell_prem
        net_flow = net_debit_per_unit * total_qty
        strike_width = buy_strike - sell_strike

        max_loss = max(0.0, net_flow)
        max_profit = max(0.0, (strike_width - net_debit_per_unit) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [buy_strike - net_debit_per_unit]
        capital = max_loss
        _anchor_note = " [Anchored to alert strike]" if primary_strike else ""
        thesis = (
            f"Moderately Bearish: Buy {buy_strike:.0f} PE & Sell OTM {sell_strike:.0f} PE."
            f" Defined downside play with reduced premium outlay.{_anchor_note}"
        )

    elif strategy == "BULL_PUT_SPREAD":
        sentiment = "BULLISH"
        sell_strike = atm_strike - step
        buy_strike = atm_strike - (3 * step)

        sell_prem = bs_premium(spot, sell_strike, dte, iv, "PE")
        buy_prem = bs_premium(spot, buy_strike, dte, iv, "PE")

        legs.append(SpreadLeg(sym, "PE", sell_strike, "SELL", sell_prem, lots, total_qty, dte))
        legs.append(SpreadLeg(sym, "PE", buy_strike, "BUY", buy_prem, lots, total_qty, dte))

        net_credit_per_unit = sell_prem - buy_prem
        net_flow = -(net_credit_per_unit * total_qty)  # negative indicates credit received
        strike_width = sell_strike - buy_strike

        max_profit = max(0.0, net_credit_per_unit * total_qty)
        max_loss = max(0.0, (strike_width - net_credit_per_unit) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [sell_strike - net_credit_per_unit]
        capital = max_loss
        thesis = f"Mildly Bullish Credit Spread: Sell OTM {sell_strike:.0f} PE & Buy hedge {buy_strike:.0f} PE to harvest Theta decay."

    elif strategy == "IRON_CONDOR":
        sentiment = "RANGE_BOUND"
        put_sell = atm_strike - (2 * step)
        put_buy = atm_strike - (4 * step)
        call_sell = atm_strike + (2 * step)
        call_buy = atm_strike + (4 * step)

        p_sell_prem = bs_premium(spot, put_sell, dte, iv, "PE")
        p_buy_prem = bs_premium(spot, put_buy, dte, iv, "PE")
        c_sell_prem = bs_premium(spot, call_sell, dte, iv, "CE")
        c_buy_prem = bs_premium(spot, call_buy, dte, iv, "CE")

        legs.append(SpreadLeg(sym, "PE", put_sell, "SELL", p_sell_prem, lots, total_qty, dte))
        legs.append(SpreadLeg(sym, "PE", put_buy, "BUY", p_buy_prem, lots, total_qty, dte))
        legs.append(SpreadLeg(sym, "CE", call_sell, "SELL", c_sell_prem, lots, total_qty, dte))
        legs.append(SpreadLeg(sym, "CE", call_buy, "BUY", c_buy_prem, lots, total_qty, dte))

        net_credit_per_unit = (p_sell_prem - p_buy_prem) + (c_sell_prem - c_buy_prem)
        net_flow = -(net_credit_per_unit * total_qty)
        wing_width = 2 * step

        max_profit = max(0.0, net_credit_per_unit * total_qty)
        max_loss = max(0.0, (wing_width - net_credit_per_unit) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [put_sell - net_credit_per_unit, call_sell + net_credit_per_unit]
        capital = max_loss
        thesis = f"Range-Bound Non-Directional: Neutral income between {put_sell:.0f} and {call_sell:.0f} with defined safety wings."

    else:  # BEAR_CALL_SPREAD or fallback
        sentiment = "BEARISH"
        sell_strike = atm_strike + step
        buy_strike = atm_strike + (3 * step)

        sell_prem = bs_premium(spot, sell_strike, dte, iv, "CE")
        buy_prem = bs_premium(spot, buy_strike, dte, iv, "CE")

        legs.append(SpreadLeg(sym, "CE", sell_strike, "SELL", sell_prem, lots, total_qty, dte))
        legs.append(SpreadLeg(sym, "CE", buy_strike, "BUY", buy_prem, lots, total_qty, dte))

        net_credit_per_unit = sell_prem - buy_prem
        net_flow = -(net_credit_per_unit * total_qty)
        strike_width = buy_strike - sell_strike

        max_profit = max(0.0, net_credit_per_unit * total_qty)
        max_loss = max(0.0, (strike_width - net_credit_per_unit) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [sell_strike + net_credit_per_unit]
        capital = max_loss
        thesis = f"Mildly Bearish Credit Spread: Sell OTM {sell_strike:.0f} CE & Buy hedge {buy_strike:.0f} CE."

    return DefinedRiskSpread(
        strategy_name=strategy,
        underlying=sym,
        spot_price=spot,
        lot_size=lots,
        legs=legs,
        net_debit_or_credit=net_flow,
        max_profit=max_profit,
        max_loss=max_loss,
        risk_reward_ratio=rr,
        breakeven_points=breakevens,
        capital_required=capital,
        sentiment=sentiment,
        thesis=thesis,
    )


def recommend_defined_risk_spreads(
    underlying: str,
    spot_price: Optional[float] = None,
    sentiment_hint: Optional[str] = None,
) -> list[DefinedRiskSpread]:
    """
    Generate all viable defined-risk options spreads for an underlying and rank them.
    """
    sym = underlying.upper()
    spot = spot_price
    if spot is None or spot <= 0:
        try:
            from market.quotes import get_quote

            inst = f"NSE:{sym}" if ":" not in sym else sym
            q = get_quote([inst])
            if q and inst in q:
                spot = q[inst].last_price
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.defined_risk_spreads] Non-fatal exception suppressed: {e_suppressed}"
            )
    if not spot or spot <= 0:
        spot = 24500.0 if "NIFTY" in sym else 1500.0

    strategies: list[StrategyName] = [
        "BULL_CALL_SPREAD",
        "BEAR_PUT_SPREAD",
        "BULL_PUT_SPREAD",
        "BEAR_CALL_SPREAD",
        "IRON_CONDOR",
    ]

    spreads = [build_defined_risk_spread(sym, spot, strat) for strat in strategies]

    if sentiment_hint:
        hint_upper = sentiment_hint.upper()
        if "BULL" in hint_upper:
            spreads = [s for s in spreads if s.sentiment == "BULLISH"] + [
                s for s in spreads if s.sentiment != "BULLISH"
            ]
        elif "BEAR" in hint_upper:
            spreads = [s for s in spreads if s.sentiment == "BEARISH"] + [
                s for s in spreads if s.sentiment != "BEARISH"
            ]
        elif "RANGE" in hint_upper or "NEUTRAL" in hint_upper:
            spreads = [s for s in spreads if s.sentiment in ("RANGE_BOUND", "NEUTRAL")] + [
                s for s in spreads if s.sentiment not in ("RANGE_BOUND", "NEUTRAL")
            ]

    return spreads


def print_defined_risk_spread(spread: DefinedRiskSpread) -> None:
    """Display defined-risk option spread payoff card in Rich terminal format."""
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    console = Console()
    flow_style = "green" if spread.net_debit_or_credit < 0 else "yellow"
    flow_label = (
        f"Net Credit ₹{abs(spread.net_debit_or_credit):,.2f}"
        if spread.net_debit_or_credit < 0
        else f"Net Debit ₹{spread.net_debit_or_credit:,.2f}"
    )

    lines = [
        f"  [bold]Underlying Spot[/bold]   : [bold white]{spread.underlying} @ ₹{spread.spot_price:,.2f}[/bold white] (Lot Size: {spread.lot_size})",
        f"  [bold]Strategy Bias[/bold]     : [cyan]{spread.strategy_name}[/cyan] ([bold]{spread.sentiment}[/bold])",
        f"  [bold]Net Cashflow[/bold]      : [{flow_style}]{flow_label}[/{flow_style}]",
        f"  [bold]Max Profit[/bold]        : [bold green]₹{spread.max_profit:,.2f}[/bold green]",
        f"  [bold]Max Loss (Capped)[/bold] : [bold red]₹{spread.max_loss:,.2f}[/bold red]",
        f"  [bold]R:R Ratio[/bold]         : [bold]1 : {spread.risk_reward_ratio:.2f}[/bold]",
        f"  [bold]Breakeven(s)[/bold]      : {', '.join(f'₹{b:,.2f}' for b in spread.breakeven_points)}",
        f"  [bold]Capital / Margin[/bold]  : ₹{spread.capital_required:,.2f}",
    ]

    console.print()
    console.print(
        Panel(
            "\n".join(lines),
            title="[bold cyan]🛡 Defined-Risk Options Spread Generator[/bold cyan]",
            border_style="cyan",
        )
    )

    # Legs table
    table = Table(title="Multi-Leg Execution Structure", show_header=True, header_style="bold cyan")
    table.add_column("Action", style="bold")
    table.add_column("Option Type", justify="center")
    table.add_column("Strike", justify="right")
    table.add_column("Est. Premium", justify="right")
    table.add_column("Qty (Shares)", justify="right")

    for leg in spread.legs:
        side_style = "green" if leg.side == "BUY" else "red"
        table.add_row(
            f"[{side_style}]{leg.side}[/{side_style}]",
            leg.option_type,
            f"₹{leg.strike:,.0f}",
            f"₹{leg.premium:,.2f}",
            str(leg.quantity),
        )

    console.print(table)
    console.print(f"[dim]  Thesis: {spread.thesis}[/dim]\n")
