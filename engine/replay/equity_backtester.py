"""
engine/replay/equity_backtester.py
───────────────────────────────────
Single-asset event-driven Backtester engine decomposed from ``engine/backtest.py``.
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any, Optional

import pandas as pd

from engine.replay.equity_models import (
    BacktestResult,
    Trade,
    _coerce_naive_ts,
    _fetch_backtest_ohlcv,
)
from market.ohlcv_utils import ensure_tz_naive_index, ensure_tz_naive_ts

if TYPE_CHECKING:
    from engine.replay.equity_strategies import Strategy
    from engine.replay.equity_walkforward import MultiBacktestResult

logger = logging.getLogger("engine.backtest")

# ── Backtester Engine ────────────────────────────────────────


class Backtester:
    """
    Run a strategy against historical OHLCV data.

    Fetches data via market/history.py (broker API or yfinance fallback).
    """

    def __init__(
        self,
        symbol: str,
        exchange: str = "NSE",
        period: str = "1y",
        capital: float = 100000,
        conservative_fills: bool = False,
        slippage_bps: float = 10.0,
        clock: Optional[Any] = None,
        execute_on_next_bar: bool = True,
        include_charges: bool = True,
        segment: str = "EQUITY_DELIVERY",
        fyers_plan: str = "PRIME",
        use_lake: bool = True,
        allow_legacy_fallback: bool = True,
    ) -> None:
        self.symbol = symbol.upper()
        self.exchange = exchange.upper()
        self.period = period
        self.initial_capital = capital
        self.conservative_fills = conservative_fills
        self.slippage_bps = slippage_bps
        self.clock = clock
        self.execute_on_next_bar = execute_on_next_bar
        self.include_charges = include_charges
        self.segment = segment
        self.fyers_plan = fyers_plan
        self.use_lake = use_lake
        self.allow_legacy_fallback = allow_legacy_fallback
        self._df: Optional[pd.DataFrame] = None

    def _load_data(self) -> pd.DataFrame:
        """Fetch historical OHLCV data (DuckDBMarketLake primary, legacy fallback optional)."""
        if self._df is not None:
            df = self._df
            if self.clock is not None:
                now_ts = _coerce_naive_ts(self.clock)
                if now_ts is not None:
                    df = df.loc[df.index <= now_ts]
            return df

        norm_period = str(self.period or "1y").lower().strip()
        period_days = {
            "1mo": 30,
            "1m": 30,
            "3mo": 90,
            "3m": 90,
            "6mo": 180,
            "6m": 180,
            "ytd": 240,
            "1y": 365,
            "2y": 730,
            "3y": 1095,
            "5y": 1825,
            "10y": 3650,
        }
        days = period_days.get(norm_period, 365)

        df = _fetch_backtest_ohlcv(
            symbol=self.symbol,
            exchange=self.exchange,
            interval="day",
            days=days,
            as_of_ts=self.clock,
            use_lake=self.use_lake,
            allow_legacy_fallback=self.allow_legacy_fallback,
        )

        if df.empty:
            raise RuntimeError(f"No historical data available for {self.symbol}")

        # Drop rows with NaN close prices (common in yfinance for current day)
        df = df.dropna(subset=["close"])
        df.index = pd.to_datetime(df.index)
        df = ensure_tz_naive_index(df)

        if self.clock is not None:
            now_ts = _coerce_naive_ts(self.clock)
            if now_ts is not None:
                df = df.loc[df.index <= now_ts]

        self._df = df
        return df

    def run(self, strategy: Strategy) -> BacktestResult | MultiBacktestResult:
        """Execute the backtest and return results.

        If the strategy returns a DataFrame of signals (multi-symbol),
        automatically delegates to MultiBacktester.
        """
        df = self._load_data()
        signals = strategy.generate_signals(df)

        # Auto-detect multi-symbol strategies
        if isinstance(signals, pd.DataFrame) and len(signals.columns) > 1:
            from engine.replay.equity_walkforward import MultiBacktester

            symbols = list(signals.columns)
            multi = MultiBacktester(
                symbols=symbols,
                exchange=self.exchange,
                period=self.period,
                capital=self.initial_capital,
            )
            return multi.run(strategy)

        trades: list[Trade] = []
        position = 0  # 0 = flat, 1 = long
        entry_price = 0.0
        entry_qty = 0
        entry_charges = 0.0
        entry_date = ""
        capital = self.initial_capital
        equity = [capital]

        from engine.charges import calculate_transaction_charges

        for i in range(1, len(df)):
            date_str = str(df.index[i])[:10]
            bar_dt = pd.Timestamp(df.index[i]).date()
            close_p = float(df.iloc[i]["close"])
            open_p = float(df.iloc[i].get("open", close_p)) if "open" in df.columns else close_p
            high_p = float(df.iloc[i].get("high", close_p)) if "high" in df.columns else close_p
            low_p = float(df.iloc[i].get("low", close_p)) if "low" in df.columns else close_p
            if self.execute_on_next_bar:
                signal = int(signals.iloc[i - 1]) if (i - 1) >= 0 and (i - 1) < len(signals) else 0
                base_exec_p = open_p
            else:
                signal = int(signals.iloc[i]) if i < len(signals) else 0
                base_exec_p = close_p

            price = base_exec_p

            if position == 0 and signal == 1:
                # Enter long
                position = 1
                if self.conservative_fills:
                    # Conservative entry: pay higher of open/close plus adverse slippage
                    fill_p = max(open_p, close_p) * (1.0 + self.slippage_bps / 10000.0)
                    entry_price = min(high_p, fill_p) if high_p >= fill_p else fill_p
                else:
                    entry_price = base_exec_p
                entry_qty = max(1, int(capital / max(entry_price, 1e-6)))
                entry_charges = 0.0
                if self.include_charges and entry_price > 0:
                    entry_charges = float(
                        calculate_transaction_charges(
                            price=entry_price,
                            quantity=entry_qty,
                            segment=self.segment,
                            side="BUY",
                            trade_date=bar_dt,
                            exchange=self.exchange,
                            broker="fyers",
                            broker_plan=self.fyers_plan,
                        ).total_charges
                    )
                entry_date = date_str

            elif position == 1 and signal == -1:
                # Exit long
                if self.conservative_fills:
                    # Conservative exit: receive lower of open/close minus adverse slippage
                    fill_p = min(open_p, close_p) * (1.0 - self.slippage_bps / 10000.0)
                    exit_price = max(low_p, fill_p) if low_p <= fill_p else fill_p
                else:
                    exit_price = base_exec_p

                exit_charges = 0.0
                if self.include_charges and exit_price > 0:
                    exit_charges = float(
                        calculate_transaction_charges(
                            price=exit_price,
                            quantity=max(1, entry_qty),
                            segment=self.segment,
                            side="SELL",
                            trade_date=bar_dt,
                            exchange=self.exchange,
                            broker="fyers",
                            broker_plan=self.fyers_plan,
                        ).total_charges
                    )
                gross_pnl = (
                    (capital * ((exit_price - entry_price) / entry_price))
                    if entry_price > 0
                    else 0.0
                )
                total_fees = entry_charges + exit_charges
                pnl = gross_pnl - total_fees
                pnl_pct = (pnl / max(capital, 1e-9)) * 100.0
                capital += pnl

                try:
                    entry_dt = ensure_tz_naive_ts(entry_date)
                    exit_dt = ensure_tz_naive_ts(df.index[i])
                    hold_days = (exit_dt - entry_dt).days
                except Exception:
                    hold_days = 0

                trades.append(
                    Trade(
                        entry_date=entry_date,
                        exit_date=date_str,
                        direction="LONG",
                        entry_price=entry_price,
                        exit_price=exit_price,
                        quantity=entry_qty,
                        pnl=round(pnl, 2),
                        pnl_pct=round(pnl_pct, 2),
                        hold_days=hold_days,
                        signal=strategy.name,
                    )
                )
                position = 0
                entry_qty = 0
                entry_charges = 0.0

            equity.append(
                capital
                + (
                    (capital * (price - entry_price) / entry_price) - entry_charges
                    if position and entry_price
                    else 0
                )
            )

        # Close any open position at last price
        if position == 1:
            last_price = float(df.iloc[-1]["close"])
            last_dt = pd.Timestamp(df.index[-1]).date()
            exit_charges = 0.0
            if self.include_charges and last_price > 0:
                exit_charges = float(
                    calculate_transaction_charges(
                        price=last_price,
                        quantity=max(1, entry_qty),
                        segment=self.segment,
                        side="SELL",
                        trade_date=last_dt,
                        exchange=self.exchange,
                        broker="fyers",
                        broker_plan=self.fyers_plan,
                    ).total_charges
                )
            gross_pnl = (
                (capital * ((last_price - entry_price) / entry_price)) if entry_price > 0 else 0.0
            )
            pnl = gross_pnl - (entry_charges + exit_charges)
            pnl_pct = (pnl / max(capital, 1e-9)) * 100.0
            capital += pnl
            trades.append(
                Trade(
                    entry_date=entry_date,
                    exit_date=str(df.index[-1])[:10],
                    direction="LONG",
                    entry_price=entry_price,
                    exit_price=last_price,
                    quantity=entry_qty,
                    pnl=round(pnl, 2),
                    pnl_pct=round(pnl_pct, 2),
                    hold_days=0,
                    signal=strategy.name + " (open)",
                )
            )

        # Calculate metrics
        total_return = (capital - self.initial_capital) / self.initial_capital * 100
        first_close = float(df["close"].dropna().iloc[0]) if not df["close"].dropna().empty else 1
        last_close = (
            float(df["close"].dropna().iloc[-1]) if not df["close"].dropna().empty else first_close
        )
        buy_hold = (last_close - first_close) / first_close * 100 if first_close else 0

        # CAGR
        try:
            start_dt = ensure_tz_naive_ts(df.index[0])
            end_dt = ensure_tz_naive_ts(df.index[-1])
            days_total = (end_dt - start_dt).days
        except Exception:
            days_total = len(df)
        years = days_total / 365.25 if days_total > 0 else 1
        cagr = ((capital / self.initial_capital) ** (1 / years) - 1) * 100 if years > 0 else 0

        # Sharpe ratio (daily returns)
        equity_series = pd.Series(equity)
        daily_returns = equity_series.pct_change(fill_method=None).dropna()
        sharpe = 0.0
        if len(daily_returns) > 1 and daily_returns.std() > 0:
            sharpe = (daily_returns.mean() / daily_returns.std()) * math.sqrt(252)

        # Max drawdown
        peak = equity_series.expanding().max()
        drawdown = (equity_series - peak) / peak * 100
        max_dd = float(drawdown.min())
        max_dd_idx = int(drawdown.idxmin()) if not drawdown.empty else 0
        max_dd_date = (
            str(df.index[min(max_dd_idx, len(df) - 1)])[:10] if max_dd_idx < len(df) else ""
        )

        # Trade stats
        winners = [t for t in trades if t.pnl > 0]
        losers = [t for t in trades if t.pnl < 0]
        win_rate = len(winners) / len(trades) * 100 if trades else 0
        avg_win = sum(t.pnl_pct for t in winners) / len(winners) if winners else 0
        avg_loss = sum(t.pnl_pct for t in losers) / len(losers) if losers else 0
        gross_profit = sum(t.pnl for t in winners)
        gross_loss = abs(sum(t.pnl for t in losers))
        profit_factor = (
            round(gross_profit / gross_loss, 2)
            if gross_loss > 0
            else (99.99 if gross_profit > 0 else 0.0)
        )
        avg_hold = sum(t.hold_days for t in trades) / len(trades) if trades else 0

        # Institutional metrics & Two Win Rates
        trade_win_rate = round(win_rate, 1)
        pos_periods = (daily_returns > 0).mean() * 100.0 if not daily_returns.empty else 0.0
        positive_period_pct = round(float(pos_periods), 1)
        calmar = round(abs(cagr / max_dd), 2) if abs(max_dd) > 0.01 else 0.0

        neg_rets = daily_returns[daily_returns < 0]
        downside_std = float(neg_rets.std()) if len(neg_rets) > 1 else 0.0
        sortino = (
            round((float(daily_returns.mean()) / downside_std) * math.sqrt(252), 2)
            if downside_std > 0
            else 0.0
        )

        oos_robustness = 1.0
        try:
            from engine.quantstats_report import calculate_robustness_score

            oos_robustness = calculate_robustness_score(daily_returns)
        except Exception as e_suppressed:
            logger.debug(f"[engine.backtest] Non-fatal exception suppressed: {e_suppressed}")

        return BacktestResult(
            symbol=self.symbol,
            strategy_name=strategy.name,
            period=self.period,
            start_date=str(df.index[0])[:10],
            end_date=str(df.index[-1])[:10],
            total_return=round(total_return, 2),
            cagr=round(cagr, 2),
            sharpe_ratio=round(sharpe, 2),
            max_drawdown=round(max_dd, 2),
            max_drawdown_date=max_dd_date,
            total_trades=len(trades),
            winning_trades=len(winners),
            losing_trades=len(losers),
            win_rate=round(win_rate, 1),
            avg_win=round(avg_win, 2),
            avg_loss=round(avg_loss, 2),
            profit_factor=round(profit_factor, 2),
            avg_hold_days=round(avg_hold, 1),
            buy_hold_return=round(buy_hold, 2),
            calmar_ratio=calmar,
            sortino_ratio=sortino,
            trade_win_rate=trade_win_rate,
            positive_period_pct=positive_period_pct,
            oos_robustness=oos_robustness,
            trades=trades,
            equity_curve=equity,
        )


# ── Multi-Symbol (Pairs) Backtester ──────────────────────────
