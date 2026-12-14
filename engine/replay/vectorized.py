"""
engine/replay/vectorized.py
───────────────────────────
Polars + DuckDB vectorized backtesting engine for rapid causal signal research.
Computes indicators via SSOT ``analysis.technical``, propagates causal next-bar states
columnarly with Polars, and prices full Fyers Prime statutory charges + slippage.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Optional

import numpy as np
import pandas as pd
import polars as pl

from analysis.technical import bollinger_bands, macd, rsi_array, sma
from engine.replay.equity_models import BacktestResult
from market.ohlcv_utils import (
    ensure_tz_naive_index,
    ensure_tz_naive_series,
    ensure_tz_naive_ts,
    normalize_ohlcv_df,
)

logger = logging.getLogger("engine.backtest_vectorized")


def _normalize_lake_df(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize DuckDBMarketLake query_bars output to tz-naive DatetimeIndex OHLCV frame."""
    norm = normalize_ohlcv_df(
        df,
        min_bars=0,
        require_open=False,
        sort_index=True,
        dedup_index=True,
        preserve_extra_cols=True,
    )
    if norm is not None:
        return norm
    work = df.copy()
    work.columns = [str(c).lower() for c in work.columns]
    if "ts" in work.columns:
        work.index = pd.DatetimeIndex(ensure_tz_naive_series(work["ts"]))
        work = work.drop(columns=["ts"])
    elif not isinstance(work.index, pd.DatetimeIndex):
        work.index = pd.to_datetime(work.index)
    work = ensure_tz_naive_index(work)
    return work[~work.index.duplicated(keep="last")].sort_index()


def _fetch_ohlcv(
    symbol: str,
    period: str = "1y",
    exchange: str = "NSE",
    *,
    as_of_ts: Optional[Any] = None,
    use_lake: bool = True,
    allow_legacy_fallback: bool = True,
) -> pd.DataFrame:
    """Fetch daily OHLCV data (DuckDBMarketLake first, optional legacy fallbacks)."""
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
    days = period_days.get(period, 365)

    as_of_norm = ensure_tz_naive_ts(as_of_ts)

    if use_lake:
        try:
            from config.constants import IST
            from datetime import datetime as _dt
            from storage.market_lake import get_market_lake

            end_ref = as_of_norm or pd.Timestamp(_dt.now(IST).replace(tzinfo=None))
            start_ref = end_ref - pd.Timedelta(days=days)
            lake_df = get_market_lake().query_bars(
                symbol=symbol,
                exchange=exchange,
                interval="day",
                start_ts=start_ref,
                as_of_ts=as_of_norm,
                dataset="ohlcv",
            )
            if lake_df is not None and not lake_df.empty:
                norm_df = _normalize_lake_df(lake_df)
                if not norm_df.empty:
                    return norm_df
        except Exception as e_lake:
            logger.debug(f"[engine.replay.vectorized] DuckDB lake read bypassed: {e_lake}")

    if not allow_legacy_fallback:
        raise ValueError(f"No historical OHLCV data returned from DuckDB lake for {symbol}")

    try:
        from market.history import get_ohlcv

        df = get_ohlcv(symbol=symbol, exchange=exchange, interval="day", days=days)
        if df is not None and not df.empty and len(df) >= 15:
            df = df.copy()
            df.columns = [str(c).lower() for c in df.columns]
            if not isinstance(df.index, pd.DatetimeIndex):
                df.index = pd.to_datetime(df.index)
            df = ensure_tz_naive_index(df)
            if as_of_norm is not None:
                df = df.loc[df.index <= as_of_norm]
            if not df.empty:
                return df
    except Exception as e_suppressed:
        logger.debug(f"[engine.replay.vectorized] market.history suppressed: {e_suppressed}")

    from market.yfinance_provider import yf_get_ohlcv

    df = yf_get_ohlcv(symbol=symbol, exchange=exchange, period=period, interval="1d")
    if df is not None and not df.empty:
        df = df.copy()
        df.columns = [str(c).lower() for c in df.columns]
        df = df.dropna()
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index)
        df = ensure_tz_naive_index(df)
        if as_of_norm is not None:
            df = df.loc[df.index <= as_of_norm]
        if not df.empty:
            return df
    raise ValueError(f"No historical OHLCV data returned for {symbol}")


def _signals_rsi(
    close: pd.Series, period: int = 14, oversold: int = 30, overbought: int = 70
) -> pd.Series:
    rsi_vals = rsi_array(np.asarray(close.to_numpy(), dtype=np.float64), period=period)
    rsi = pd.Series(rsi_vals, index=close.index)
    signal = pd.Series(0, index=close.index)
    signal[rsi > overbought] = -1
    signal[rsi < oversold] = 1
    return signal


def _signals_macd(
    close: pd.Series, fast: int = 12, slow: int = 26, signal_period: int = 9
) -> pd.Series:
    _, _, hist = macd(close, fast=fast, slow=slow, signal_span=signal_period)
    signal = pd.Series(0, index=close.index)
    signal[(hist > 0) & (hist.shift(1) <= 0)] = 1
    signal[(hist < 0) & (hist.shift(1) >= 0)] = -1
    return signal


def _signals_bollinger(close: pd.Series, period: int = 20, std_dev: float = 2.0) -> pd.Series:
    upper, _, lower = bollinger_bands(close, period=period, std_k=std_dev)
    signal = pd.Series(0, index=close.index)
    signal[(close < lower) & (close.shift(1) >= lower.shift(1))] = 1
    signal[(close > upper) & (close.shift(1) <= upper.shift(1))] = -1
    return signal


def _signals_ma_cross(close: pd.Series, fast: int = 20, slow: int = 50) -> pd.Series:
    ma_fast = sma(close, fast)
    ma_slow = sma(close, slow)
    signal = pd.Series(0, index=close.index)
    signal[(ma_fast > ma_slow) & (ma_fast.shift(1) <= ma_slow.shift(1))] = 1
    signal[(ma_fast < ma_slow) & (ma_fast.shift(1) >= ma_slow.shift(1))] = -1
    return signal


_STRATEGY_MAP = {
    "rsi": _signals_rsi,
    "macd": _signals_macd,
    "bollinger": _signals_bollinger,
    "bb": _signals_bollinger,
    "ma": _signals_ma_cross,
    "ema": _signals_ma_cross,
}


def _calc_sharpe(returns: pd.Series, risk_free: float = 0.0, periods: int = 252) -> float:
    excess = returns - risk_free / periods
    std = excess.std()
    if std == 0 or math.isnan(std):
        return 0.0
    return float((excess.mean() / std) * math.sqrt(periods))


def _calc_max_drawdown(equity: pd.Series) -> float:
    rolling_max = equity.cummax()
    drawdown = (equity - rolling_max) / rolling_max * 100
    return float(drawdown.min())


def _calc_cagr(total_return: float, years: float) -> float:
    if years <= 0:
        return total_return
    return ((1 + total_return / 100) ** (1 / years) - 1) * 100


def _polars_position_state(
    close_arr: np.ndarray,
    sig_arr: np.ndarray,
    execute_on_next_bar: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Propagate position states, entry/exit masks & bar returns cleanly using Polars columns."""
    pl_frame = (
        pl.DataFrame(
            {
                "close": close_arr,
                "sig": sig_arr.astype(np.int32),
            }
        )
        .with_columns(
            pl.when(pl.col("sig") != 0)
            .then(pl.col("sig"))
            .otherwise(None)
            .forward_fill()
            .fill_null(0)
            .alias("state")
        )
        .with_columns((pl.col("state") == 1).cast(pl.Int8).alias("raw_pos"))
    )

    if execute_on_next_bar:
        pl_frame = pl_frame.with_columns(
            pl.col("raw_pos").shift(1).fill_null(0).cast(pl.Int8).alias("pos")
        )
    else:
        pl_frame = pl_frame.with_columns(pl.col("raw_pos").alias("pos"))

    pos_arr = pl_frame["pos"].to_numpy().copy()
    prev_pos = np.roll(pos_arr, 1)
    prev_pos[0] = 0
    entry_mask = (pos_arr == 1) & (prev_pos == 0)
    exit_mask = (pos_arr == 0) & (prev_pos == 1)
    if pos_arr[-1] == 1:
        pos_arr[-1] = 0
        exit_mask[-1] = True

    held = pl_frame["pos"].to_numpy()
    if not execute_on_next_bar:
        held = np.roll(pos_arr, 1)
        held[0] = 0
    bar_ret = pl_frame.select(pl.col("close").pct_change().fill_null(0.0))["close"].to_numpy()
    return pos_arr, entry_mask, exit_mask, (bar_ret * held)


def vectorized_backtest(
    df: pd.DataFrame,
    strategy_name: str = "rsi",
    symbol: str = "UNKNOWN",
    *,
    segment: str = "EQUITY_DELIVERY",
    slippage_bps: float = 5.0,
    include_charges: bool = True,
    notional_per_trade: float = 100_000.0,
    quantity: int | None = None,
    fyers_plan: str = "PRIME",
    execute_on_next_bar: bool = True,
) -> BacktestResult:
    """Run Polars/NumPy vectorized backtest with causal next-bar execution and statutory charges."""
    from engine.charges import calculate_transaction_charges

    close = df["close"].astype(float)
    if len(close) < 30:
        raise ValueError(f"Not enough data: {len(close)} bars (need ≥30)")

    signal_fn = _STRATEGY_MAP.get(strategy_name.lower(), _signals_rsi)
    sig_arr = signal_fn(close).fillna(0).to_numpy(dtype=np.int8)
    close_arr = close.to_numpy(dtype=np.float64)
    open_arr = (
        df["open"].astype(float).to_numpy(dtype=np.float64) if "open" in df.columns else close_arr
    )
    idx_arr = close.index

    _, entry_mask, exit_mask, gross_held_ret = _polars_position_state(
        close_arr, sig_arr, execute_on_next_bar
    )

    entry_indices = np.flatnonzero(entry_mask)
    exit_indices = np.flatnonzero(exit_mask)
    slip_frac = max(0.0, float(slippage_bps)) / 10_000.0
    exits: list[tuple[Any, float, float]] = []
    trade_bar_costs = np.zeros(len(close_arr), dtype=np.float64)

    n_pairs = min(len(entry_indices), len(exit_indices))
    for k in range(n_pairs):
        e_idx = int(entry_indices[k])
        x_idx = int(exit_indices[k])
        if x_idx <= e_idx:
            continue
        raw_e = float(open_arr[e_idx] if execute_on_next_bar else close_arr[e_idx])
        raw_x = float(open_arr[x_idx] if execute_on_next_bar else close_arr[x_idx])
        eff_e = raw_e * (1.0 + slip_frac)
        eff_x = raw_x * (1.0 - slip_frac)

        eff_qty = (
            int(quantity)
            if quantity is not None and int(quantity) > 0
            else max(1, int(float(notional_per_trade) / max(eff_e, 1e-6)))
        )

        cost_pct = 0.0
        if include_charges and eff_e > 0:
            entry_dt = pd.Timestamp(idx_arr[e_idx]).date()
            exit_dt = pd.Timestamp(idx_arr[x_idx]).date()
            buy_c = float(
                calculate_transaction_charges(
                    price=eff_e,
                    quantity=eff_qty,
                    segment=segment,
                    side="BUY",
                    trade_date=entry_dt,
                    broker="fyers",
                    broker_plan=fyers_plan,
                ).total_charges
            )
            sell_c = float(
                calculate_transaction_charges(
                    price=eff_x,
                    quantity=eff_qty,
                    segment=segment,
                    side="SELL",
                    trade_date=exit_dt,
                    broker="fyers",
                    broker_plan=fyers_plan,
                ).total_charges
            )
            cost_pct = (buy_c + sell_c) / max(eff_e * eff_qty, 1e-9)
            trade_bar_costs[x_idx] = cost_pct

        net_pct = ((eff_x / max(eff_e, 1e-9)) - 1.0 - cost_pct) * 100.0
        exits.append((idx_arr[x_idx], round(eff_x, 4), net_pct))

    entry_drag = np.where(entry_mask, slip_frac, 0.0)
    exit_drag = np.where(exit_mask, slip_frac, 0.0) + trade_bar_costs
    net_ret = gross_held_ret - entry_drag - exit_drag
    strategy_returns = pd.Series(net_ret, index=close.index)
    equity_arr = ((1.0 + pl.Series("ret", net_ret)).cum_prod() * 100.0).to_numpy()
    equity = pd.Series(equity_arr, index=close.index)

    trade_rets = [e[2] for e in exits]
    wins = [r for r in trade_rets if r > 0]
    losses = [r for r in trade_rets if r <= 0]

    total_return = float(equity.iloc[-1] - 100.0)
    bh_return = (float(close.iloc[-1]) / float(close.iloc[0]) - 1.0) * 100.0
    years = len(close) / 252.0
    cagr = _calc_cagr(total_return, years)
    sharpe = _calc_sharpe(strategy_returns)
    max_dd = _calc_max_drawdown(equity)

    win_rate = len(wins) / max(len(trade_rets), 1) * 100
    avg_win = float(np.mean(wins)) if wins else 0.0
    avg_loss = float(np.mean(losses)) if losses else 0.0
    profit_factor = (
        abs(sum(wins)) / max(abs(sum(losses)), 1e-9)
        if losses
        else (float(sum(wins)) if wins else 0.0)
    )

    return BacktestResult(
        symbol=symbol.upper(),
        strategy_name=strategy_name.lower(),
        period=f"{round(years, 1)}y",
        start_date=str(close.index[0])[:10],
        end_date=str(close.index[-1])[:10],
        total_return=round(total_return, 2),
        cagr=round(cagr, 2),
        sharpe_ratio=round(sharpe, 2),
        max_drawdown=round(max_dd, 2),
        total_trades=len(trade_rets),
        winning_trades=len(wins),
        losing_trades=len(losses),
        win_rate=round(win_rate, 1),
        avg_win=round(avg_win, 2),
        avg_loss=round(avg_loss, 2),
        profit_factor=round(profit_factor, 2),
        avg_hold_days=0.0,
        buy_hold_return=round(bh_return, 2),
        equity_curve=equity.tolist(),
    )


def run_vectorized_backtest(
    symbol: str,
    strategy_name: str = "rsi",
    period: str = "1y",
    exchange: str = "NSE",
    *,
    as_of_ts: Optional[Any] = None,
    use_lake: bool = True,
    allow_legacy_fallback: bool = True,
) -> BacktestResult:
    """Fetch OHLCV data (DuckDBMarketLake first) and run Polars vectorized backtest."""
    df = _fetch_ohlcv(
        symbol,
        period=period,
        exchange=exchange,
        as_of_ts=as_of_ts,
        use_lake=use_lake,
        allow_legacy_fallback=allow_legacy_fallback,
    )
    return vectorized_backtest(df, strategy_name=strategy_name, symbol=symbol)
