"""
engine/replay/options_strategies.py
───────────────────────────────────
Multi-leg options strategy definitions & expiry helpers decomposed from ``engine/options_backtest.py``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

from rich.console import Console
from rich.panel import Panel


console = Console()


@dataclass
class OptionsLeg:
    """One leg of an options trade."""

    option_type: str  # "CE" or "PE"
    transaction: str  # "BUY" or "SELL"
    strike: float
    entry_premium: float
    exit_premium: float = 0.0
    lot_size: int = 1
    lots: int = 1
    pnl: float = 0.0
    charges: float = 0.0
    provenance: str = "SYNTHETIC_BLACK_SCHOLES"
    symbol: str = ""


@dataclass
class OptionsTrade:
    """A complete options trade (entry + exit, potentially multi-leg)."""

    entry_date: str
    exit_date: str
    underlying_entry: float
    underlying_exit: float
    legs: list[OptionsLeg]
    combined_pnl: float
    combined_pnl_pct: float  # % return on margin/premium deployed
    hold_days: int
    charges: float = 0.0
    strategy_name: str = ""
    data_provenance: str = "SYNTHETIC_BLACK_SCHOLES"


@dataclass
class OptionsBacktestResult:
    """Complete options backtest output."""

    underlying: str
    strategy_name: str
    period: str
    start_date: str
    end_date: str

    total_return: float = 0.0
    total_pnl: float = 0.0
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    win_rate: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    max_drawdown: float = 0.0
    sharpe_ratio: float = 0.0
    avg_hold_days: float = 0.0
    trades: list[OptionsTrade] = field(default_factory=list)
    equity_curve: list[float] = field(default_factory=list)
    data_provenance: str = "SYNTHETIC_BLACK_SCHOLES"
    real_fno_candle_count: int = 0
    execution_model: str = "DAILY_CLOSE_RESEARCH_ONLY: no intraday bid/ask, queue position, latency, partial-fill, or market-impact model"

    def print_summary(self) -> None:
        ret_style = "green" if self.total_pnl >= 0 else "red"
        lines = [
            f"  Strategy       : [bold]{self.strategy_name}[/bold]",
            f"  Underlying     : {self.underlying}",
            f"  Period         : {self.start_date} → {self.end_date}",
            f"  Data Source    : {self.data_provenance} ({self.real_fno_candle_count} real bars)",
            f"  Execution      : {self.execution_model}",
            "",
            "  [bold]Returns[/bold]",
            f"  Total P&L      : [{ret_style}]₹{self.total_pnl:,.0f}[/{ret_style}]",
            f"  Total Return   : [{ret_style}]{self.total_return:+.2f}%[/{ret_style}]",
            "",
            "  [bold]Risk[/bold]",
            f"  Sharpe Ratio   : {self.sharpe_ratio:.2f}",
            f"  Max Drawdown   : [red]{self.max_drawdown:.2f}%[/red]",
            "",
            "  [bold]Trades[/bold]",
            f"  Total          : {self.total_trades}",
            f"  Win Rate       : {self.win_rate:.1f}%",
            f"  Avg Win        : [green]₹{self.avg_win:,.0f}[/green]",
            f"  Avg Loss       : [red]₹{self.avg_loss:,.0f}[/red]",
            f"  Avg Hold       : {self.avg_hold_days:.1f} days",
        ]
        console.print(
            Panel(
                "\n".join(lines),
                title=f"[bold cyan]Options Backtest: {self.strategy_name} on {self.underlying}[/bold cyan]",
                border_style="cyan",
            )
        )

    def print_trades(self, n: int = 20) -> None:
        trades = self.trades[-n:]
        if not trades:
            console.print("[dim]No trades executed.[/dim]")
            return

        for i, t in enumerate(trades, 1):
            pnl_style = "green" if t.combined_pnl >= 0 else "red"
            console.print(
                f"\n  [bold]Trade #{i}[/bold]: {t.entry_date} → {t.exit_date} "
                f"({t.hold_days}d)  "
                f"P&L: [{pnl_style}]₹{t.combined_pnl:,.0f} ({t.combined_pnl_pct:+.1f}%)[/{pnl_style}]"
            )
            console.print(f"    Underlying: ₹{t.underlying_entry:,.0f} → ₹{t.underlying_exit:,.0f}")
            for leg in t.legs:
                dir_color = "green" if leg.transaction == "BUY" else "red"
                leg_pnl_style = "green" if leg.pnl >= 0 else "red"
                console.print(
                    f"    [{dir_color}]{leg.transaction:4s}[/{dir_color}] "
                    f"{leg.option_type} {leg.strike:>8,.0f}  "
                    f"₹{leg.entry_premium:>7,.1f} → ₹{leg.exit_premium:>7,.1f}  "
                    f"[{leg_pnl_style}]₹{leg.pnl:>+8,.0f}[/{leg_pnl_style}]"
                )
        console.print()


# ── Options Strategy Interface ───────────────────────────────


class OptionsStrategy(ABC):
    """Base class for options-specific strategies."""

    name: str = "Base"

    @abstractmethod
    def should_enter(
        self,
        dt: date,
        spot: float,
        iv: float,
        dte: int,
        vix: float,
    ) -> Optional[list[dict]]:
        """
        Return list of legs to enter, or None to skip.

        Each leg dict: {
            "type": "CE" or "PE",
            "transaction": "BUY" or "SELL",
            "strike_offset": int  (0 = ATM, +100 = OTM call, -100 = OTM put)
        }
        """

    @abstractmethod
    def should_exit(
        self,
        dt: date,
        spot: float,
        iv: float,
        dte: int,
        entry_spot: float,
        days_held: int,
        unrealised_pnl: float,
    ) -> bool:
        """Return True to close all legs."""


# ── Built-in Strategies ──────────────────────────────────────


class StraddleStrategy(OptionsStrategy):
    """
    Buy ATM Straddle — long CE + long PE at same strike.

    Entry: N days before expiry.
    Exit: On expiry, or stop-loss/profit-target hit.
    """

    name = "Straddle"

    def __init__(
        self,
        entry_dte: int = 3,
        stop_loss_pct: float = 50.0,
        profit_target_pct: float = 100.0,
    ):
        self.entry_dte = entry_dte
        self.stop_loss_pct = stop_loss_pct
        self.profit_target_pct = profit_target_pct

    def should_enter(self, dt, spot, iv, dte, vix):
        if dte <= self.entry_dte and dte > 0:
            return [
                {"type": "CE", "transaction": "BUY", "strike_offset": 0},
                {"type": "PE", "transaction": "BUY", "strike_offset": 0},
            ]
        return None

    def should_exit(self, dt, spot, iv, dte, entry_spot, days_held, unrealised_pnl):
        if dte <= 0:
            return True
        if unrealised_pnl <= -self.stop_loss_pct:
            return True
        if unrealised_pnl >= self.profit_target_pct:
            return True
        return False


class IronCondorStrategy(OptionsStrategy):
    """
    Sell Iron Condor — sell OTM CE + PE, buy further OTM for protection.

    Entry: At start of series (DTE >= min_dte), VIX below threshold.
    Exit: On expiry, stop-loss, or profit target.
    """

    name = "Iron Condor"

    def __init__(
        self,
        short_offset: int = 200,
        wing_width: int = 100,
        min_dte: int = 3,
        max_dte: int = 8,
        max_vix: float = 25.0,
        stop_loss_pct: float = 100.0,
        profit_target_pct: float = 50.0,
    ):
        self.short_offset = short_offset
        self.wing_width = wing_width
        self.min_dte = min_dte
        self.max_dte = max_dte
        self.max_vix = max_vix
        self.stop_loss_pct = stop_loss_pct
        self.profit_target_pct = profit_target_pct

    def should_enter(self, dt, spot, iv, dte, vix):
        if vix > self.max_vix:
            return None
        if self.min_dte <= dte <= self.max_dte:
            return [
                {"type": "CE", "transaction": "SELL", "strike_offset": self.short_offset},
                {
                    "type": "CE",
                    "transaction": "BUY",
                    "strike_offset": self.short_offset + self.wing_width,
                },
                {"type": "PE", "transaction": "SELL", "strike_offset": -self.short_offset},
                {
                    "type": "PE",
                    "transaction": "BUY",
                    "strike_offset": -(self.short_offset + self.wing_width),
                },
            ]
        return None

    def should_exit(self, dt, spot, iv, dte, entry_spot, days_held, unrealised_pnl):
        if dte <= 0:
            return True
        if unrealised_pnl <= -self.stop_loss_pct:
            return True
        if unrealised_pnl >= self.profit_target_pct:
            return True
        return False


class CoveredCallStrategy(OptionsStrategy):
    """Sell OTM call monthly against holdings."""

    name = "Covered Call"

    def __init__(self, call_offset: int = 200, min_dte: int = 20, max_dte: int = 35):
        self.call_offset = call_offset
        self.min_dte = min_dte
        self.max_dte = max_dte

    def should_enter(self, dt, spot, iv, dte, vix):
        if self.min_dte <= dte <= self.max_dte:
            return [
                {"type": "CE", "transaction": "SELL", "strike_offset": self.call_offset},
            ]
        return None

    def should_exit(self, dt, spot, iv, dte, entry_spot, days_held, unrealised_pnl):
        return dte <= 0


class ProtectivePutStrategy(OptionsStrategy):
    """Buy OTM put for portfolio protection when VIX is low."""

    name = "Protective Put"

    def __init__(self, put_offset: int = -300, max_vix_entry: float = 15.0, min_dte: int = 20):
        self.put_offset = put_offset
        self.max_vix_entry = max_vix_entry
        self.min_dte = min_dte

    def should_enter(self, dt, spot, iv, dte, vix):
        if vix <= self.max_vix_entry and dte >= self.min_dte:
            return [
                {"type": "PE", "transaction": "BUY", "strike_offset": self.put_offset},
            ]
        return None

    def should_exit(self, dt, spot, iv, dte, entry_spot, days_held, unrealised_pnl):
        if dte <= 0:
            return True
        if unrealised_pnl >= 200:  # 3x premium
            return True
        return False


class ShortStraddleStrategy(OptionsStrategy):
    """
    Sell ATM Straddle — sell CE + sell PE at same strike.

    Entry: on expiry day (DTE = entry_dte, default 0).
    Adjustment: if spot moves >= adjust_points from entry, re-center.
    Exit: on expiry, stop-loss, or profit target.
    """

    name = "Short Straddle"

    def __init__(
        self,
        entry_dte: int = 0,
        adjust_points: int = 50,
        max_loss_pct: float = 100.0,
        profit_target_pct: float = 50.0,
    ):
        self.entry_dte = entry_dte
        self.adjust_points = adjust_points
        self.max_loss_pct = max_loss_pct
        self.profit_target_pct = profit_target_pct

    def should_enter(self, dt, spot, iv, dte, vix):
        if dte <= self.entry_dte:
            return [
                {"type": "CE", "transaction": "SELL", "strike_offset": 0},
                {"type": "PE", "transaction": "SELL", "strike_offset": 0},
            ]
        return None

    def should_exit(self, dt, spot, iv, dte, entry_spot, days_held, unrealised_pnl):
        if dte <= 0 and days_held > 0:
            return True
        if unrealised_pnl <= -self.max_loss_pct:
            return True
        if unrealised_pnl >= self.profit_target_pct:
            return True
        return False

    def should_adjust(self, spot: float, entry_spot: float, adjust_points: int) -> bool:
        """Check if spot has moved enough to warrant re-centering the straddle."""
        return abs(spot - entry_spot) >= adjust_points


class ShortStrangleStrategy(OptionsStrategy):
    """
    Sell OTM Strangle — sell OTM CE + sell OTM PE.

    Entry: on expiry day (DTE = entry_dte).
    Wider breakevens than straddle, lower premium collected.
    """

    name = "Short Strangle"

    def __init__(
        self,
        otm_offset: int = 100,
        entry_dte: int = 0,
        adjust_points: int = 75,
        max_loss_pct: float = 100.0,
        profit_target_pct: float = 50.0,
    ):
        self.otm_offset = otm_offset
        self.entry_dte = entry_dte
        self.adjust_points = adjust_points
        self.max_loss_pct = max_loss_pct
        self.profit_target_pct = profit_target_pct

    def should_enter(self, dt, spot, iv, dte, vix):
        if dte <= self.entry_dte:
            return [
                {"type": "CE", "transaction": "SELL", "strike_offset": self.otm_offset},
                {"type": "PE", "transaction": "SELL", "strike_offset": -self.otm_offset},
            ]
        return None

    def should_exit(self, dt, spot, iv, dte, entry_spot, days_held, unrealised_pnl):
        if dte <= 0 and days_held > 0:
            return True
        if unrealised_pnl <= -self.max_loss_pct:
            return True
        if unrealised_pnl >= self.profit_target_pct:
            return True
        return False

    def should_adjust(self, spot: float, entry_spot: float, adjust_points: int) -> bool:
        return abs(spot - entry_spot) >= adjust_points


# ── Expiry Calendar ──────────────────────────────────────────


def _get_expiries(underlying: str, start: date, end: date) -> list[date]:
    """Generate effective-dated, holiday-adjusted expiries for this underlying."""
    from market.calendar import get_active_derivative_expiry

    expiries = []
    current = start
    while current <= end:
        if get_active_derivative_expiry(underlying, ref_date=current) == current:
            expiries.append(current)
        current += timedelta(days=1)
    return expiries


def _get_weekly_expiries(start: date, end: date) -> list[date]:
    """Backward-compatible NIFTY expiry helper; holidays can shift the weekday."""
    return _get_expiries("NIFTY", start, end)


def _nearest_expiry(dt: date, expiries: list[date]) -> Optional[date]:
    """Find the nearest future expiry on or after dt."""
    for exp in expiries:
        if exp >= dt:
            return exp
    return None


def _round_strike(spot: float, step: float) -> float:
    """Round to the canonical instrument-master strike interval."""
    return round(spot / step) * step


# ── Options Backtester ───────────────────────────────────────

# Default lot sizes for popular Indian underlyings (SSOT from market.instruments)
from market.instruments import STANDARD_LOT_SIZES

LOT_SIZES = STANDARD_LOT_SIZES
