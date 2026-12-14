"""
engine/replay/equity_walkforward.py
───────────────────────────────────
Multi-leg pair backtester & walk-forward validator decomposed from ``engine/backtest.py``.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

import pandas as pd
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from config.constants import DEFAULT_PAIR_MAX_ADVERSE_PCT
from config.constants import IST as _IST_ZONE
from engine.replay.equity_backtester import Backtester
from engine.replay.equity_models import BacktestResult, _fetch_backtest_ohlcv
from engine.replay.equity_strategies import STRATEGIES, Strategy

console = Console()
logger = logging.getLogger("engine.backtest")


@dataclass
class TradeLeg:
    """One leg of a multi-symbol trade."""

    symbol: str
    direction: str  # "LONG" or "SHORT"
    entry_price: float
    exit_price: float
    quantity: int
    pnl: float
    pnl_pct: float


@dataclass
class PairTrade:
    """A complete multi-symbol trade (entry + exit on all legs)."""

    entry_date: str
    exit_date: str
    legs: list[TradeLeg]
    combined_pnl: float
    combined_pnl_pct: float
    hold_days: int


@dataclass
class MultiBacktestResult:
    """Backtest result for multi-symbol strategies (pairs, hedged, etc.)."""

    symbols: list[str]
    strategy_name: str
    period: str
    start_date: str
    end_date: str

    # Performance
    total_return: float  # %
    cagr: float  # %
    sharpe_ratio: float
    max_drawdown: float  # %

    # Trade stats
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    win_rate: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    profit_factor: float = 0.0
    avg_hold_days: float = 0.0

    trades: list[PairTrade] = field(default_factory=list)
    equity_curve: list[float] = field(default_factory=list)

    def print_summary(self) -> None:
        """Display multi-symbol backtest results."""
        ret_style = "green" if self.total_return >= 0 else "red"

        lines = [
            f"  Strategy       : [bold]{self.strategy_name}[/bold]",
            f"  Symbols        : {', '.join(self.symbols)}",
            f"  Period         : {self.start_date} → {self.end_date}",
            "",
            "  [bold]Returns[/bold]",
            f"  Total Return   : [{ret_style}]{self.total_return:+.2f}%[/{ret_style}]",
            f"  CAGR           : [{ret_style}]{self.cagr:+.2f}%[/{ret_style}]",
            "",
            "  [bold]Risk[/bold]",
            f"  Sharpe Ratio   : {self.sharpe_ratio:.2f}",
            f"  Max Drawdown   : [red]{self.max_drawdown:.2f}%[/red]",
            "",
            "  [bold]Trades[/bold]",
            f"  Total          : {self.total_trades}",
            f"  Win Rate       : {self.win_rate:.1f}%",
            f"  Avg Win        : [green]{self.avg_win:+.2f}%[/green]",
            f"  Avg Loss       : [red]{self.avg_loss:+.2f}%[/red]",
            f"  Profit Factor  : {self.profit_factor:.2f}",
            f"  Avg Hold       : {self.avg_hold_days:.1f} days",
        ]

        console.print(
            Panel(
                "\n".join(lines),
                title=f"[bold cyan]Pairs Backtest: {self.strategy_name}[/bold cyan]",
                border_style="cyan",
            )
        )

    def print_trades(self, n: int = 20) -> None:
        """Show pair trades with all legs."""
        trades = self.trades[-n:]
        if not trades:
            console.print("[dim]No trades executed.[/dim]")
            return

        for i, t in enumerate(trades, 1):
            pnl_style = "green" if t.combined_pnl_pct >= 0 else "red"
            console.print(
                f"\n  [bold]Trade #{i}[/bold]: {t.entry_date} → {t.exit_date} "
                f"({t.hold_days}d)  "
                f"Combined P&L: [{pnl_style}]{t.combined_pnl_pct:+.2f}%[/{pnl_style}]"
            )
            for leg in t.legs:
                leg_style = "green" if leg.pnl_pct >= 0 else "red"
                dir_color = "green" if leg.direction == "LONG" else "red"
                console.print(
                    f"    [{dir_color}]{leg.direction:5s}[/{dir_color}] "
                    f"{leg.symbol:12s}  "
                    f"₹{leg.entry_price:>10,.1f} → ₹{leg.exit_price:>10,.1f}  "
                    f"[{leg_style}]{leg.pnl_pct:+.2f}%[/{leg_style}]"
                )
        console.print()


class MultiBacktester:
    """
    Backtest multi-symbol strategies (pairs, hedged, spread).

    Loads OHLCV data for all symbols, aligns to common dates,
    and tracks positions + P&L on all legs simultaneously.
    """

    def __init__(
        self,
        symbols: list[str],
        exchange: str = "NSE",
        period: str = "1y",
        capital: float = 100000,
        max_adverse_pct: float = DEFAULT_PAIR_MAX_ADVERSE_PCT,
        execute_on_next_bar: bool = True,
        include_charges: bool = True,
        slippage_bps: float = 10.0,
        segment: str = "EQUITY_DELIVERY",
        fyers_plan: str = "PRIME",
        clock: Optional[Any] = None,
        use_lake: bool = True,
        allow_legacy_fallback: bool = True,
    ) -> None:
        self.symbols = [s.upper() for s in symbols]
        self.exchange = exchange.upper()
        self.period = period
        self.initial_capital = capital
        self.max_adverse_pct = max_adverse_pct
        self.execute_on_next_bar = execute_on_next_bar
        self.include_charges = include_charges
        self.slippage_bps = slippage_bps
        self.segment = segment
        self.fyers_plan = fyers_plan
        self.clock = clock
        self.use_lake = use_lake
        self.allow_legacy_fallback = allow_legacy_fallback
        self._data: dict[str, pd.DataFrame] = {}

    def _load_data(self) -> dict[str, pd.DataFrame]:
        """Fetch and align OHLCV data for all symbols (DuckDB lake primary)."""
        if self._data:
            return self._data

        period_days = {
            "1mo": 30,
            "3mo": 90,
            "6mo": 180,
            "1y": 365,
            "2y": 730,
            "3y": 1095,
            "5y": 1825,
            "10y": 3650,
        }
        days = period_days.get(self.period, 365)

        raw = {}
        for sym in self.symbols:
            df = _fetch_backtest_ohlcv(
                symbol=sym,
                exchange=self.exchange,
                interval="day",
                days=days,
                as_of_ts=self.clock,
                use_lake=self.use_lake,
                allow_legacy_fallback=self.allow_legacy_fallback,
            )
            if df.empty:
                raise RuntimeError(f"No historical data for {sym}")
            df = df.dropna(subset=["close"])
            raw[sym] = df

        # Align to common dates
        common_idx = raw[self.symbols[0]].index
        for sym in self.symbols[1:]:
            common_idx = common_idx.intersection(raw[sym].index)

        if len(common_idx) < 20:
            raise RuntimeError(
                f"Only {len(common_idx)} common trading days across {self.symbols}. "
                "Need at least 20 for a meaningful backtest."
            )

        for sym in self.symbols:
            raw[sym] = raw[sym].loc[common_idx]

        self._data = raw
        return raw

    def run(self, strategy: Strategy) -> MultiBacktestResult:
        """Execute the multi-symbol backtest."""
        data = self._load_data()

        # Build a combined DataFrame with multi-level columns for the strategy
        # The strategy's generate_signals receives the primary symbol's df
        # but can access other symbols' data internally.
        # We pass the first symbol's df as the main input.
        primary_df = data[self.symbols[0]]
        signals = strategy.generate_signals(primary_df)

        # Handle both Series and DataFrame returns
        if isinstance(signals, pd.Series):
            # Single-symbol signal applied to first symbol only
            sig_df = pd.DataFrame({self.symbols[0]: signals})
            # Fill missing symbols with 0
            for sym in self.symbols[1:]:
                sig_df[sym] = 0
        elif isinstance(signals, pd.DataFrame):
            sig_df = signals
        else:
            raise TypeError(
                f"generate_signals must return Series or DataFrame, got {type(signals)}"
            )

        # Align signals to common index
        common_idx = primary_df.index
        sig_df = sig_df.reindex(common_idx, fill_value=0)

        # Simulation: track positions per symbol
        positions: dict[str, int] = {s: 0 for s in self.symbols}  # 0=flat, 1=long, -1=short
        entry_prices: dict[str, float] = {s: 0.0 for s in self.symbols}
        entry_date = ""

        capital = self.initial_capital
        capital_per_leg = capital / max(len(self.symbols), 1)
        equity = [capital]
        trades: list[PairTrade] = []

        from engine.charges import calculate_transaction_charges

        slip_frac = max(0.0, float(self.slippage_bps)) / 10_000.0
        for i in range(1, len(common_idx)):
            date_str = str(common_idx[i])[:10]
            bar_dt = pd.Timestamp(common_idx[i]).date()
            prices = {
                sym: float(
                    data[sym].iloc[i].get("open", data[sym].iloc[i]["close"])
                    if self.execute_on_next_bar and "open" in data[sym].columns
                    else data[sym].iloc[i]["close"]
                )
                for sym in self.symbols
            }

            # Read causal prior-bar signal when execute_on_next_bar=True
            sig_idx = (i - 1) if self.execute_on_next_bar else i
            bar_signals = {}
            for sym in self.symbols:
                if sym in sig_df.columns:
                    bar_signals[sym] = (
                        int(sig_df[sym].iloc[sig_idx]) if 0 <= sig_idx < len(sig_df) else 0
                    )
                else:
                    bar_signals[sym] = 0

            # Check for entry: all symbols go from flat to non-zero
            all_flat = all(positions[s] == 0 for s in self.symbols)
            any_signal = any(bar_signals[s] != 0 for s in self.symbols)

            if all_flat and any_signal:
                # Enter positions with adverse slippage
                for sym in self.symbols:
                    sig = bar_signals[sym]
                    if sig != 0:
                        positions[sym] = sig
                        raw_p = prices[sym]
                        entry_prices[sym] = (
                            raw_p * (1.0 + slip_frac) if sig == 1 else raw_p * (1.0 - slip_frac)
                        )
                entry_date = date_str

            # Check for exit: any symbol signals to close (goes to 0 or flips)
            any_position = any(positions[s] != 0 for s in self.symbols)
            if any_position:
                # Exit if any active symbol's signal returns to 0 or flips
                should_exit = False
                for sym in self.symbols:
                    if positions[sym] != 0:
                        new_sig = bar_signals[sym]
                        if new_sig == 0 or (new_sig != 0 and new_sig != positions[sym]):
                            should_exit = True
                            break

                # Cointegration Ruin Circuit Breaker:
                # If cointegration permanently breaks and pairs drift apart without reverting,
                # exit immediately once combined mark-to-market drawdown exceeds max_adverse_pct.
                if not should_exit and getattr(self, "max_adverse_pct", 0.0) > 0:
                    unrealized_pct_sum = 0.0
                    active_cnt = 0
                    for sym in self.symbols:
                        if positions[sym] != 0:
                            ep = entry_prices[sym]
                            xp = prices[sym]
                            if ep > 0:
                                leg_pct = (
                                    ((xp - ep) / ep * 100)
                                    if positions[sym] == 1
                                    else ((ep - xp) / ep * 100)
                                )
                                unrealized_pct_sum += leg_pct
                                active_cnt += 1
                    if active_cnt > 0:
                        avg_dd = unrealized_pct_sum / active_cnt
                        if avg_dd <= -self.max_adverse_pct:
                            should_exit = True

                if should_exit:
                    # Close all positions
                    legs = []
                    total_pnl = 0.0
                    for sym in self.symbols:
                        if positions[sym] != 0:
                            ep = entry_prices[sym]
                            raw_xp = prices[sym]
                            xp = (
                                raw_xp * (1.0 - slip_frac)
                                if positions[sym] == 1
                                else raw_xp * (1.0 + slip_frac)
                            )
                            direction = "LONG" if positions[sym] == 1 else "SHORT"
                            leg_qty = max(1, int(capital_per_leg / ep)) if ep > 0 else 0

                            if positions[sym] == 1:
                                gross_pnl = capital_per_leg * ((xp - ep) / ep) if ep > 0 else 0.0
                            else:
                                gross_pnl = capital_per_leg * ((ep - xp) / ep) if ep > 0 else 0.0

                            leg_fees = 0.0
                            if self.include_charges and leg_qty > 0 and ep > 0 and xp > 0:
                                side_e = "BUY" if positions[sym] == 1 else "SELL"
                                side_x = "SELL" if positions[sym] == 1 else "BUY"
                                leg_fees = float(
                                    calculate_transaction_charges(
                                        price=ep,
                                        quantity=leg_qty,
                                        segment=self.segment,
                                        side=side_e,
                                        trade_date=pd.Timestamp(entry_date).date()
                                        if entry_date
                                        else bar_dt,
                                        exchange=self.exchange,
                                        broker="fyers",
                                        broker_plan=self.fyers_plan,
                                    ).total_charges
                                ) + float(
                                    calculate_transaction_charges(
                                        price=xp,
                                        quantity=leg_qty,
                                        segment=self.segment,
                                        side=side_x,
                                        trade_date=bar_dt,
                                        exchange=self.exchange,
                                        broker="fyers",
                                        broker_plan=self.fyers_plan,
                                    ).total_charges
                                )

                            pnl = gross_pnl - leg_fees
                            pnl_pct = (pnl / max(capital_per_leg, 1e-9)) * 100.0
                            total_pnl += pnl

                            legs.append(
                                TradeLeg(
                                    symbol=sym,
                                    direction=direction,
                                    entry_price=round(ep, 2),
                                    exit_price=round(xp, 2),
                                    quantity=leg_qty,
                                    pnl=round(pnl, 2),
                                    pnl_pct=round(pnl_pct, 2),
                                )
                            )

                    capital += total_pnl
                    combined_pct = (
                        total_pnl / (capital_per_leg * len([l for l in legs])) * 100 if legs else 0
                    )

                    try:
                        from market.ohlcv_utils import ensure_tz_naive_ts

                        entry_dt = ensure_tz_naive_ts(entry_date)
                        exit_dt = ensure_tz_naive_ts(common_idx[i])
                        hold_days = (exit_dt - entry_dt).days
                    except Exception:
                        hold_days = 0

                    trades.append(
                        PairTrade(
                            entry_date=entry_date,
                            exit_date=date_str,
                            legs=legs,
                            combined_pnl=round(total_pnl, 2),
                            combined_pnl_pct=round(combined_pct, 2),
                            hold_days=hold_days,
                        )
                    )

                    # Reset
                    for sym in self.symbols:
                        positions[sym] = 0
                        entry_prices[sym] = 0.0

                    # Update capital per leg
                    capital_per_leg = capital / max(len(self.symbols), 1)

            # Update equity: mark-to-market open positions
            unrealized = 0.0
            for sym in self.symbols:
                if positions[sym] != 0:
                    ep = entry_prices[sym]
                    cp = prices[sym]
                    if positions[sym] == 1:
                        unrealized += capital_per_leg * (cp - ep) / ep
                    else:
                        unrealized += capital_per_leg * (ep - cp) / ep
            equity.append(capital + unrealized)

        # Close any open positions at last bar
        if any(positions[s] != 0 for s in self.symbols):
            last_prices = {sym: float(data[sym].iloc[-1]["close"]) for sym in self.symbols}
            legs = []
            total_pnl = 0.0
            for sym in self.symbols:
                if positions[sym] != 0:
                    ep = entry_prices[sym]
                    xp = last_prices[sym]
                    direction = "LONG" if positions[sym] == 1 else "SHORT"
                    pnl_pct = (
                        ((xp - ep) / ep * 100) if positions[sym] == 1 else ((ep - xp) / ep * 100)
                    )
                    pnl = capital_per_leg * pnl_pct / 100
                    total_pnl += pnl
                    legs.append(
                        TradeLeg(
                            sym,
                            direction,
                            round(ep, 2),
                            round(xp, 2),
                            0,
                            round(pnl, 2),
                            round(pnl_pct, 2),
                        )
                    )

            capital += total_pnl
            combined_pct = total_pnl / (capital_per_leg * len(legs)) * 100 if legs else 0
            trades.append(
                PairTrade(
                    entry_date=entry_date,
                    exit_date=str(common_idx[-1])[:10],
                    legs=legs,
                    combined_pnl=round(total_pnl, 2),
                    combined_pnl_pct=round(combined_pct, 2),
                    hold_days=0,
                )
            )

        # ── Metrics ──────────────────────────────────────────
        total_return = (capital - self.initial_capital) / self.initial_capital * 100
        days_total = (common_idx[-1] - common_idx[0]).days
        years = days_total / 365.25 if days_total > 0 else 1
        cagr = ((capital / self.initial_capital) ** (1 / years) - 1) * 100 if years > 0 else 0

        eq = pd.Series(equity)
        daily_ret = eq.pct_change(fill_method=None).dropna()
        sharpe = 0.0
        if len(daily_ret) > 1 and daily_ret.std() > 0:
            sharpe = (daily_ret.mean() / daily_ret.std()) * math.sqrt(252)

        peak = eq.expanding().max()
        dd = (eq - peak) / peak * 100
        max_dd = float(dd.min())

        winners = [t for t in trades if t.combined_pnl > 0]
        losers = [t for t in trades if t.combined_pnl < 0]
        win_rate = len(winners) / len(trades) * 100 if trades else 0
        avg_win = sum(t.combined_pnl_pct for t in winners) / len(winners) if winners else 0
        avg_loss = sum(t.combined_pnl_pct for t in losers) / len(losers) if losers else 0
        gross_profit = sum(t.combined_pnl for t in winners)
        gross_loss = abs(sum(t.combined_pnl for t in losers))
        pf = gross_profit / gross_loss if gross_loss > 0 else float("inf")
        avg_hold = sum(t.hold_days for t in trades) / len(trades) if trades else 0

        return MultiBacktestResult(
            symbols=self.symbols,
            strategy_name=strategy.name,
            period=self.period,
            start_date=str(common_idx[0])[:10],
            end_date=str(common_idx[-1])[:10],
            total_return=round(total_return, 2),
            cagr=round(cagr, 2),
            sharpe_ratio=round(sharpe, 2),
            max_drawdown=round(max_dd, 2),
            total_trades=len(trades),
            winning_trades=len(winners),
            losing_trades=len(losers),
            win_rate=round(win_rate, 1),
            avg_win=round(avg_win, 2),
            avg_loss=round(avg_loss, 2),
            profit_factor=round(pf, 2),
            avg_hold_days=round(avg_hold, 1),
            trades=trades,
            equity_curve=equity,
        )


def run_backtest(
    symbol: str,
    strategy_name: str = "rsi",
    strategy_args: Optional[list[str]] = None,
    period: str = "1y",
    capital: float = 100000,
) -> BacktestResult:
    """Convenience function for running a named strategy.

    If strategy_name starts with "user:", loads a user-saved strategy
    from ~/.trading_platform/strategies/ via StrategyStore.
    """
    # User-saved strategies: "user:my_strategy"
    if strategy_name.startswith("user:"):
        from engine.strategy_builder import strategy_store

        user_name = strategy_name[5:]
        strategy = strategy_store.load_strategy(user_name)
        bt = Backtester(symbol=symbol, period=period, capital=capital)
        return bt.run(strategy)

    factory = STRATEGIES.get(strategy_name.lower())
    if not factory:
        # Also check user strategies as fallback
        try:
            from engine.strategy_builder import strategy_store

            strategy = strategy_store.load_strategy(strategy_name)
            bt = Backtester(symbol=symbol, period=period, capital=capital)
            return bt.run(strategy)
        except Exception as e_suppressed:
            logger.debug(f"[engine.backtest] Non-fatal exception suppressed: {e_suppressed}")

        # Check options strategies
        try:
            from engine.options_backtest import OPTIONS_STRATEGIES, run_options_backtest

            if strategy_name.lower() in OPTIONS_STRATEGIES:
                return run_options_backtest(symbol, strategy_name, strategy_args, period, capital)
        except ImportError as e_suppressed:
            logger.debug(f"[engine.backtest] Non-fatal exception suppressed: {e_suppressed}")

        raise ValueError(
            f"Unknown strategy: {strategy_name}. Available: {', '.join(STRATEGIES.keys())}"
        )

    strategy = factory(strategy_args or [])
    if hasattr(strategy, "primary_symbol") and not getattr(strategy, "primary_symbol", None):
        strategy.primary_symbol = symbol
    bt = Backtester(symbol=symbol, period=period, capital=capital)
    return bt.run(strategy)


# ── Walk-Forward Testing ─────────────────────────────────────


@dataclass
class WalkForwardResult:
    """Result of walk-forward analysis."""

    symbol: str
    strategy_name: str
    windows: list[dict]  # each window's metrics
    avg_return: float
    avg_sharpe: float
    avg_win_rate: float
    consistency: float  # % of windows that were profitable
    vs_buy_hold: float  # avg alpha across windows

    def print_summary(self) -> None:
        from rich.panel import Panel

        console = Console()

        lines = [
            f"  Strategy    : {self.strategy_name}",
            f"  Symbol      : {self.symbol}",
            f"  Windows     : {len(self.windows)}",
            f"  Avg Return  : {self.avg_return:+.2f}%",
            f"  Avg Sharpe  : {self.avg_sharpe:.2f}",
            f"  Avg Win Rate: {self.avg_win_rate:.1f}%",
            f"  Consistency : {self.consistency:.0f}% of windows profitable",
            f"  Avg Alpha   : {self.vs_buy_hold:+.2f}% vs buy-hold",
        ]
        console.print(
            Panel(
                "\n".join(lines),
                title="[bold cyan]Walk-Forward Analysis[/bold cyan]",
                border_style="cyan",
            )
        )

        table = Table(title="Window Results", show_lines=False)
        table.add_column("Window", width=25)
        table.add_column("Return", justify="right", width=10)
        table.add_column("Sharpe", justify="right", width=8)
        table.add_column("Trades", justify="right", width=8)
        table.add_column("Win%", justify="right", width=8)
        table.add_column("B&H", justify="right", width=10)

        for w in self.windows:
            ret_style = "green" if w["return"] >= 0 else "red"
            table.add_row(
                w["period"],
                f"[{ret_style}]{w['return']:+.2f}%[/{ret_style}]",
                f"{w['sharpe']:.2f}",
                str(w["trades"]),
                f"{w['win_rate']:.0f}%",
                f"{w['buy_hold']:+.2f}%",
            )
        console.print(table)


def walk_forward_test(
    symbol: str,
    strategy_name: str = "rsi",
    strategy_args: Optional[list[str]] = None,
    total_period: str = "3y",
    window_months: int = 6,
    capital: float = 100000,
) -> WalkForwardResult:
    """
    Walk-forward backtest: split history into rolling windows,
    test strategy on each independently.

    E.g. 3 years split into 6 windows of 6 months each.
    Tests if the strategy works consistently across different regimes.
    """

    factory = STRATEGIES.get(strategy_name.lower())
    if not factory:
        raise ValueError(f"Unknown strategy: {strategy_name}")

    strategy = factory(strategy_args or [])

    period_days = {"1y": 365, "2y": 730, "3y": 1095, "5y": 1825}.get(total_period, 1095)
    end_date = datetime.now(_IST_ZONE).replace(tzinfo=None)
    start_date = end_date - timedelta(days=period_days)

    # Build windows
    window_days = window_months * 30
    windows = []
    current = start_date

    while current + timedelta(days=window_days) <= end_date:
        w_start = current
        w_end = current + timedelta(days=window_days)

        bt = Backtester(symbol=symbol, period="1y", capital=capital, clock=w_end)
        df = _fetch_backtest_ohlcv(
            symbol=symbol,
            from_date=w_start,
            to_date=w_end,
            as_of_ts=w_end,
            days=window_days,
        )
        if not df.empty:
            df = df.dropna(subset=["close"])
            bt._df = df
            try:
                result = bt.run(strategy)
                windows.append(
                    {
                        "period": f"{w_start.strftime('%Y-%m')} → {w_end.strftime('%Y-%m')}",
                        "return": result.total_return,
                        "sharpe": result.sharpe_ratio,
                        "trades": result.total_trades,
                        "win_rate": result.win_rate,
                        "buy_hold": result.buy_hold_return,
                        "max_dd": result.max_drawdown,
                    }
                )
            except Exception as e_suppressed:
                logger.debug(f"[engine.backtest] Non-fatal exception suppressed: {e_suppressed}")

        current += timedelta(days=window_days)

    if not windows:
        raise RuntimeError(f"No valid windows for {symbol} over {total_period}")

    avg_return = sum(w["return"] for w in windows) / len(windows)
    avg_sharpe = sum(w["sharpe"] for w in windows) / len(windows)
    avg_win_rate = sum(w["win_rate"] for w in windows) / len(windows)
    profitable = sum(1 for w in windows if w["return"] > 0)
    consistency = profitable / len(windows) * 100
    avg_alpha = sum(w["return"] - w["buy_hold"] for w in windows) / len(windows)

    return WalkForwardResult(
        symbol=symbol,
        strategy_name=strategy.name,
        windows=windows,
        avg_return=round(avg_return, 2),
        avg_sharpe=round(avg_sharpe, 2),
        avg_win_rate=round(avg_win_rate, 1),
        consistency=round(consistency, 1),
        vs_buy_hold=round(avg_alpha, 2),
    )
