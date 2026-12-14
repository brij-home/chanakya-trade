"""
engine/backtest.py
──────────────────
Strategy backtester — test trading strategies on historical data.

Supports:
  - Simple strategies: moving average crossover, RSI, MACD
  - Custom signal functions
  - Multi-timeframe analysis
  - Performance metrics: CAGR, Sharpe, max drawdown, win rate

Usage:
    from engine.backtest import Backtester, RSIStrategy, MACrossStrategy

    bt = Backtester("RELIANCE", period="2y")
    result = bt.run(RSIStrategy(buy_level=30, sell_level=70))
    result.print_summary()

    # Or via REPL:
    backtest RELIANCE rsi           # RSI overbought/oversold
    backtest RELIANCE ma 20 50      # 20/50 EMA crossover
    backtest RELIANCE macd          # MACD signal crossover
"""

from __future__ import annotations
import logging


logger = logging.getLogger("engine.backtest")


from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console()
_IST_ZONE = ZoneInfo("Asia/Kolkata")


def _coerce_naive_ts(value: Any) -> Optional[pd.Timestamp]:
    from market.ohlcv_utils import ensure_tz_naive_ts

    if value is None:
        return None
    raw = value.now() if callable(getattr(value, "now", None)) else value
    return ensure_tz_naive_ts(raw)


def _fetch_backtest_ohlcv(
    symbol: str,
    *,
    exchange: str = "NSE",
    interval: str = "day",
    days: int = 365,
    from_date: Optional[Any] = None,
    to_date: Optional[Any] = None,
    as_of_ts: Optional[Any] = None,
    use_lake: bool = True,
    allow_legacy_fallback: bool = True,
) -> pd.DataFrame:
    """
    Point-in-time historical loader for event-driven backtests.

    Queries ``DuckDBMarketLake`` first so multi-year backtests use partitioned Parquet
    under DuckDB's 1.5 GB RAM cap with strict ``ts <= as_of_ts`` enforcement while
    keeping ``official_close`` and ``expiry_settlement_price`` columns distinct.
    """
    as_of_norm = _coerce_naive_ts(as_of_ts)
    end_norm = _coerce_naive_ts(to_date)
    start_norm = _coerce_naive_ts(from_date)

    if use_lake:
        try:
            from storage.market_lake import get_market_lake

            end_ref = (
                end_norm or as_of_norm or pd.Timestamp(datetime.now(_IST_ZONE).replace(tzinfo=None))
            )
            start_ref = start_norm or (end_ref - pd.Timedelta(days=days))
            lake_df = get_market_lake().query_bars(
                symbol=symbol,
                exchange=exchange,
                interval=interval,
                start_ts=start_ref,
                end_ts=end_norm,
                as_of_ts=as_of_norm,
                dataset="ohlcv",
            )
            if lake_df is not None and not lake_df.empty:
                from market.ohlcv_utils import normalize_ohlcv_df

                work = normalize_ohlcv_df(
                    lake_df,
                    min_bars=1,
                    require_open=False,
                    sort_index=True,
                    dedup_index=True,
                    preserve_extra_cols=True,
                )
                if work is not None and not work.empty:
                    return work
        except Exception as e_lake:
            logger.debug(f"[engine.backtest] DuckDB lake query bypassed for {symbol}: {e_lake}")

    if not allow_legacy_fallback:
        return pd.DataFrame()

    from market.history import get_ohlcv

    kwargs: dict[str, Any] = {
        "symbol": symbol,
        "exchange": exchange,
        "interval": interval,
        "days": days,
    }
    if from_date is not None:
        kwargs["from_date"] = from_date
    if to_date is not None:
        kwargs["to_date"] = to_date
    df = get_ohlcv(**kwargs)
    if df is None or df.empty:
        return pd.DataFrame()
    from market.ohlcv_utils import ensure_tz_naive_index

    work = df.copy()
    if not isinstance(work.index, pd.DatetimeIndex):
        work.index = pd.to_datetime(work.index)
    work = ensure_tz_naive_index(work)
    if as_of_norm is not None:
        work = work.loc[work.index <= as_of_norm]
    return work


# ── Data Models ──────────────────────────────────────────────


@dataclass
class Trade:
    """A single completed trade (entry + exit)."""

    entry_date: str
    exit_date: str
    direction: str  # "LONG" or "SHORT"
    entry_price: float
    exit_price: float
    quantity: int
    pnl: float
    pnl_pct: float
    hold_days: int
    signal: str = ""  # what triggered this trade


@dataclass
class DatasetManifest:
    """Immutable audit manifest for historical datasets used in backtests."""

    symbol: str
    source: str
    schema_version: str
    sha256: str
    row_count: int
    start_session: str
    end_session: str
    session_count: int
    columns: list[str]
    generated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "source": self.source,
            "schema_version": self.schema_version,
            "sha256": self.sha256,
            "row_count": self.row_count,
            "start_session": self.start_session,
            "end_session": self.end_session,
            "session_count": self.session_count,
            "columns": self.columns,
            "generated_at": self.generated_at,
        }


def generate_dataset_manifest(
    df: pd.DataFrame,
    symbol: str,
    source: str = "HISTORICAL",
    schema_version: str = "1.0",
) -> DatasetManifest:
    """
    Generate cryptographic checksum and session audit manifest for a backtest dataset.
    """
    import hashlib
    from datetime import timezone

    if df.empty:
        raise ValueError("Cannot generate manifest for empty dataset")

    date_strs = [str(idx)[:10] for idx in df.index]
    cols = sorted(list(df.columns))
    data_digest = hashlib.sha256()
    data_digest.update(symbol.encode("utf-8"))
    for c in cols:
        data_digest.update(c.encode("utf-8"))
        data_digest.update(df[c].to_numpy().tobytes())
    digest_hex = data_digest.hexdigest()

    start_date = date_strs[0]
    end_date = date_strs[-1]
    unique_sessions = len(set(date_strs))

    return DatasetManifest(
        symbol=symbol,
        source=source,
        schema_version=schema_version,
        sha256=digest_hex,
        row_count=len(df),
        start_session=start_date,
        end_session=end_date,
        session_count=unique_sessions,
        columns=list(df.columns),
        generated_at=datetime.now(timezone.utc).isoformat(),
    )


@dataclass
class BacktestResult:
    """Complete backtest output."""

    symbol: str
    strategy_name: str
    period: str
    start_date: str
    end_date: str

    # Performance
    total_return: float  # %
    cagr: float  # %
    sharpe_ratio: float
    max_drawdown: float  # %
    max_drawdown_date: str = ""

    # Trade stats
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    win_rate: float = 0.0
    avg_win: float = 0.0  # %
    avg_loss: float = 0.0  # %
    profit_factor: float = 0.0
    avg_hold_days: float = 0.0

    # Comparison
    buy_hold_return: float = 0.0  # %

    # Institutional & QuantStats Disambiguation
    calmar_ratio: float = 0.0
    sortino_ratio: float = 0.0
    trade_win_rate: float = 0.0
    positive_period_pct: float = 0.0
    oos_robustness: float = 1.0

    trades: list[Trade] = field(default_factory=list)
    equity_curve: list[float] = field(default_factory=list)

    def print_summary(self) -> None:
        """Display backtest results as a Rich panel."""
        ret_style = "green" if self.total_return >= 0 else "red"
        bh_style = "green" if self.buy_hold_return >= 0 else "red"
        alpha = self.total_return - self.buy_hold_return
        alpha_style = "green" if alpha >= 0 else "red"

        lines = [
            f"  Strategy       : [bold]{self.strategy_name}[/bold]",
            f"  Symbol         : {self.symbol}",
            f"  Period         : {self.start_date} → {self.end_date}",
            "",
            "  [bold]Returns[/bold]",
            f"  Total Return   : [{ret_style}]{self.total_return:+.2f}%[/{ret_style}]",
            f"  CAGR           : [{ret_style}]{self.cagr:+.2f}%[/{ret_style}]",
            f"  Buy & Hold     : [{bh_style}]{self.buy_hold_return:+.2f}%[/{bh_style}]",
            f"  Alpha          : [{alpha_style}]{alpha:+.2f}%[/{alpha_style}]",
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
                title=f"[bold cyan]Backtest: {self.strategy_name} on {self.symbol}[/bold cyan]",
                border_style="cyan",
            )
        )

    def print_trades(self, n: int = 20) -> None:
        """Show individual trades."""
        trades = self.trades[-n:]
        if not trades:
            console.print("[dim]No trades executed.[/dim]")
            return

        table = Table(title=f"Trades ({len(self.trades)} total, last {n})")
        table.add_column("Entry", style="dim", width=12)
        table.add_column("Exit", style="dim", width=12)
        table.add_column("Dir", width=6)
        table.add_column("Entry ₹", justify="right", width=10)
        table.add_column("Exit ₹", justify="right", width=10)
        table.add_column("P&L %", justify="right", width=8)
        table.add_column("Days", justify="right", width=6)

        for t in trades:
            pnl_style = "green" if t.pnl >= 0 else "red"
            table.add_row(
                t.entry_date[:10],
                t.exit_date[:10],
                t.direction,
                f"{t.entry_price:,.1f}",
                f"{t.exit_price:,.1f}",
                f"[{pnl_style}]{t.pnl_pct:+.2f}%[/{pnl_style}]",
                str(t.hold_days),
            )
        console.print(table)


# ── Strategy Interface ───────────────────────────────────────
