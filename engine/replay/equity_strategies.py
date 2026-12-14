"""
engine/replay/equity_strategies.py
──────────────────────────────────
Parameterized equity backtest strategies decomposed from ``engine/backtest.py``.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any, Optional

import pandas as pd

from engine.replay.equity_models import _fetch_backtest_ohlcv

logger = logging.getLogger("engine.backtest")


class Strategy(ABC):
    """Base class for backtesting strategies."""

    name: str = "Base"

    # Override this for multi-symbol strategies (e.g., pairs trading)
    symbols: list[str] = []

    @abstractmethod
    def generate_signals(self, df: pd.DataFrame) -> pd.Series | pd.DataFrame:
        """
        Generate trading signals from OHLCV data.

        Args:
            df: DataFrame with columns: open, high, low, close, volume
                (indexed by date)

        Returns:
            - pd.Series of signals: 1 = BUY, -1 = SELL, 0 = HOLD
              (single-symbol mode)
            - pd.DataFrame with one column per symbol, each containing
              1 (LONG), -1 (SHORT), 0 (FLAT)
              (multi-symbol / pairs mode)
        """


class RSIStrategy(Strategy):
    """Buy when RSI crosses below oversold, sell when crosses above overbought."""

    def __init__(self, period: int = 14, buy_level: int = 30, sell_level: int = 70):
        self.period = period
        self.buy_level = buy_level
        self.sell_level = sell_level
        self.name = f"RSI({period}, {buy_level}/{sell_level})"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        from analysis.technical import rsi

        rsi_values = rsi(df["close"], self.period)
        signals = pd.Series(0, index=df.index)
        signals[rsi_values < self.buy_level] = 1
        signals[rsi_values > self.sell_level] = -1
        return signals


class MACrossStrategy(Strategy):
    """Buy when fast EMA crosses above slow EMA, sell on cross below."""

    def __init__(self, fast: int = 20, slow: int = 50):
        self.fast = fast
        self.slow = slow
        self.name = f"EMA Cross({fast}/{slow})"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        from analysis.technical import ema

        fast_ema = ema(df["close"], self.fast)
        slow_ema = ema(df["close"], self.slow)
        signals = pd.Series(0, index=df.index)

        # Cross above = buy, cross below = sell
        prev_fast = fast_ema.shift(1)
        prev_slow = slow_ema.shift(1)
        signals[(prev_fast <= prev_slow) & (fast_ema > slow_ema)] = 1
        signals[(prev_fast >= prev_slow) & (fast_ema < slow_ema)] = -1
        return signals


class MACDStrategy(Strategy):
    """Buy on MACD histogram turning positive, sell on turning negative."""

    name = "MACD Signal"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        from analysis.technical import ema

        ema12 = ema(df["close"], 12)
        ema26 = ema(df["close"], 26)
        macd_line = ema12 - ema26
        signal_line = ema(macd_line, 9)
        histogram = macd_line - signal_line

        signals = pd.Series(0, index=df.index)
        prev_hist = histogram.shift(1)
        signals[(prev_hist <= 0) & (histogram > 0)] = 1
        signals[(prev_hist >= 0) & (histogram < 0)] = -1
        return signals


class BollingerStrategy(Strategy):
    """Buy at lower band, sell at upper band."""

    def __init__(self, period: int = 20, std_dev: float = 2.0):
        self.period = period
        self.std_dev = std_dev
        self.name = f"Bollinger({period}, {std_dev}σ)"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        from analysis.technical import sma

        mid = sma(df["close"], self.period)
        std = df["close"].rolling(self.period).std()
        upper = mid + self.std_dev * std
        lower = mid - self.std_dev * std

        signals = pd.Series(0, index=df.index)
        signals[df["close"] < lower] = 1
        signals[df["close"] > upper] = -1
        return signals


# ── Strategy Registry ────────────────────────────────────────

STRATEGIES = {
    "rsi": lambda args: RSIStrategy(
        buy_level=int(args[0]) if args else 30,
        sell_level=int(args[1]) if len(args) > 1 else 70,
    ),
    "ma": lambda args: MACrossStrategy(
        fast=int(args[0]) if args else 20,
        slow=int(args[1]) if len(args) > 1 else 50,
    ),
    "ema": lambda args: MACrossStrategy(
        fast=int(args[0]) if args else 20,
        slow=int(args[1]) if len(args) > 1 else 50,
    ),
    "macd": lambda args: MACDStrategy(),
    "bollinger": lambda args: BollingerStrategy(),
    "bb": lambda args: BollingerStrategy(),
    "supertrend": lambda args: SupertrendStrategy(
        period=int(args[0]) if args else 10,
        multiplier=float(args[1]) if len(args) > 1 else 3.0,
    ),
    "heikin_ashi": lambda args: HeikinAshiStrategy(
        ema_period=int(args[0]) if args else 21,
    ),
    "donchian": lambda args: DonchianStrategy(
        period=int(args[0]) if args else 20,
    ),
    "psar": lambda args: ParabolicSARStrategy(
        step=float(args[0]) if args else 0.02,
        max_step=float(args[1]) if len(args) > 1 else 0.20,
    ),
    "zscore": lambda args: ZScoreStrategy(
        lookback=int(args[0]) if args else 20,
        entry_z=float(args[1]) if len(args) > 1 else 2.0,
    ),
    "keltner": lambda args: KeltnerStrategy(
        ema_period=int(args[0]) if args else 20,
        atr_multiplier=float(args[1]) if len(args) > 1 else 2.0,
    ),
    "inside_bar": lambda args: InsideBarStrategy(),
    "dual_momentum": lambda args: DualMomentumStrategy(
        lookback=int(args[0]) if args else 90,
    ),
    "smc": lambda args: SMCStrategy(
        swing_lookback=int(args[0]) if args else 5,
    ),
    "market_structure": lambda args: SMCStrategy(),
    "turtle_soup": lambda args: TurtleSoupStrategy(
        period=int(args[0]) if args else 20,
    ),
    "smt_sweep": lambda args: SMTSweepStrategy(
        lookback=int(args[0]) if args else 20,
    ),
    "smt": lambda args: SMTSweepStrategy(
        lookback=int(args[0]) if args else 20,
    ),
}


# ── Extended Strategy Classes ─────────────────────────────────


class SupertrendStrategy(Strategy):
    """ATR-based trailing stop that flips direction on trend change."""

    def __init__(self, period: int = 10, multiplier: float = 3.0):
        self.period = period
        self.multiplier = multiplier
        self.name = f"Supertrend({period}, {multiplier})"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        high, low, close = df["high"], df["low"], df["close"]

        # ATR
        tr = pd.concat(
            [high - low, (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1
        ).max(axis=1)
        atr = tr.rolling(self.period).mean()

        hl2 = (high + low) / 2
        upper_band = hl2 + self.multiplier * atr
        lower_band = hl2 - self.multiplier * atr

        # Iteratively compute Supertrend direction
        trend_arr = [1] * len(df)  # 1 = bullish, -1 = bearish
        fu = upper_band.to_numpy(dtype=float).copy()
        fl = lower_band.to_numpy(dtype=float).copy()
        cl = close.to_numpy(dtype=float)

        import math

        for i in range(1, len(df)):
            curr_lb = lower_band.iloc[i]
            curr_ub = upper_band.iloc[i]

            if math.isnan(curr_lb):
                # ATR not ready yet — hold previous values
                fl[i] = fl[i - 1]
                fu[i] = fu[i - 1]
            elif math.isnan(fl[i - 1]):
                # Bootstrap: first bar with valid ATR
                fl[i] = curr_lb
                fu[i] = curr_ub
            else:
                # Lower band (support): raise only, never lower below previous
                fl[i] = curr_lb if curr_lb > fl[i - 1] or cl[i - 1] < fl[i - 1] else fl[i - 1]
                # Upper band (resistance): lower only, never raise above previous
                fu[i] = curr_ub if curr_ub < fu[i - 1] or cl[i - 1] > fu[i - 1] else fu[i - 1]

            # Trend direction flip
            if trend_arr[i - 1] == -1 and cl[i] > fu[i - 1]:
                trend_arr[i] = 1
            elif trend_arr[i - 1] == 1 and cl[i] < fl[i - 1]:
                trend_arr[i] = -1
            else:
                trend_arr[i] = trend_arr[i - 1]

        trend = pd.Series(trend_arr, index=df.index)

        # Signal: 1 on flip to bullish, -1 on flip to bearish
        signals = pd.Series(0, index=df.index)
        prev_trend = trend.shift(1)
        signals[(prev_trend == -1) & (trend == 1)] = 1
        signals[(prev_trend == 1) & (trend == -1)] = -1
        return signals


class HeikinAshiStrategy(Strategy):
    """Trade on full Heikin Ashi candles (no opposing wicks) with EMA filter."""

    def __init__(self, ema_period: int = 21):
        self.ema_period = ema_period
        self.name = f"Heikin Ashi(EMA {ema_period})"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        # Compute Heikin Ashi candles
        ha_close = (df["open"] + df["high"] + df["low"] + df["close"]) / 4
        ha_open = ha_close.copy()
        for i in range(1, len(df)):
            ha_open.iloc[i] = (ha_open.iloc[i - 1] + ha_close.iloc[i - 1]) / 2
        ha_high = pd.concat([df["high"], ha_open, ha_close], axis=1).max(axis=1)
        ha_low = pd.concat([df["low"], ha_open, ha_close], axis=1).min(axis=1)

        # Full bullish HA candle: no lower wick (ha_low == ha_open), green (close > open)
        bull_no_lower = (ha_low == ha_open) & (ha_close > ha_open)
        # Full bearish HA candle: no upper wick (ha_high == ha_open), red (close < open)
        bear_no_upper = (ha_high == ha_open) & (ha_close < ha_open)

        # EMA filter
        from analysis.technical import ema as calc_ema

        ema_vals = calc_ema(df["close"], self.ema_period)

        signals = pd.Series(0, index=df.index)
        signals[bull_no_lower & (df["close"] > ema_vals)] = 1
        signals[bear_no_upper & (df["close"] < ema_vals)] = -1
        return signals


class DonchianStrategy(Strategy):
    """Turtle Trading: buy 20-day high breakout, sell 20-day low breakdown."""

    def __init__(self, period: int = 20, filter_period: int = 50):
        self.period = period
        self.filter_period = filter_period
        self.name = f"Donchian({period})"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        high_break = df["high"].rolling(self.period).max().shift(1)
        low_break = df["low"].rolling(self.period).min().shift(1)
        filter_high = df["high"].rolling(self.filter_period).max().shift(1)
        filter_low = df["low"].rolling(self.filter_period).min().shift(1)

        signals = pd.Series(0, index=df.index)
        # Buy on new N-day high only if price is above 50-day Donchian mid
        mid_filter = (filter_high + filter_low) / 2
        signals[(df["close"] > high_break) & (df["close"] > mid_filter)] = 1
        signals[(df["close"] < low_break) & (df["close"] < mid_filter)] = -1
        return signals


class TurtleSoupStrategy(Strategy):
    """ICT / Linda Raschke Turtle Soup: fade 20-period high/low liquidity sweeps with instant candle rejection."""

    def __init__(self, period: int = 20):
        self.period = period
        self.name = f"TurtleSoup({period})"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        high_prev = df["high"].rolling(self.period).max().shift(1)
        low_prev = df["low"].rolling(self.period).min().shift(1)

        signals = pd.Series(0, index=df.index)
        spring = (df["low"] < low_prev) & (df["close"] > low_prev)
        upthrust = (df["high"] > high_prev) & (df["close"] < high_prev)

        signals[spring] = 1
        signals[upthrust] = -1
        return signals


class SMTSweepStrategy(Strategy):
    """
    Smart Money Technique (SMT) Inter-Market Divergence Liquidity Sweep Strategy.

    Institutional upgrade to Turtle Soup: fades swing high/low liquidity sweeps on a primary
    symbol ONLY when a correlated sibling index (e.g., BANKNIFTY vs NIFTY) diverges (non-confirms).

    Key Invariants:
      1. Spring (Bullish Reversal / Buy):
         Primary sweeps rolling N-period low (low < low_prev, close > low_prev).
         Correlated sibling non-confirms: sibling holds above its prior low (sib_low >= sib_low_prev).
         Primary candle demonstrates absorption wick (lower wick >= min_wick_pct) or positive close.
         -> Signal: +1 (BUY / Enter Long)
      2. Upthrust (Bearish Reversal / Exit):
         Primary sweeps rolling N-period high (high > high_prev, close < high_prev).
         Correlated sibling non-confirms: sibling fails to make higher high (sib_high <= sib_high_prev).
         Primary candle demonstrates rejection wick (upper wick >= min_wick_pct) or negative close.
         -> Signal: -1 (SELL / Exit Long)
      3. Harmonious Breakout Protection:
         If BOTH primary and sibling make new highs/lows in unison, SMT divergence is FALSE.
         The trade is strictly passed over, shielding the account from runaway trend breakout losses.
    """

    def __init__(
        self,
        lookback: int = 20,
        sibling_symbol: Optional[str] = None,
        sibling_df: Optional[pd.DataFrame] = None,
        min_wick_pct: float = 25.0,
        primary_symbol: Optional[str] = None,
    ):
        self.lookback = lookback
        self.sibling_symbol = sibling_symbol
        self.sibling_df = sibling_df
        self.min_wick_pct = min_wick_pct
        self.primary_symbol = primary_symbol
        self.name = f"SMT Sweep({lookback})"

    def _resolve_sibling_df(self, primary_df: pd.DataFrame) -> Optional[pd.DataFrame]:
        if self.sibling_df is not None and not self.sibling_df.empty:
            return self.sibling_df

        # Check if primary_df has sibling columns directly (e.g. synthetic paired test DataFrame)
        if "sib_close" in primary_df.columns:
            return pd.DataFrame(
                {
                    "open": primary_df.get("sib_open", primary_df["sib_close"]),
                    "high": primary_df.get("sib_high", primary_df["sib_close"]),
                    "low": primary_df.get("sib_low", primary_df["sib_close"]),
                    "close": primary_df["sib_close"],
                    "volume": primary_df.get("sib_volume", 0),
                },
                index=primary_df.index,
            )

        # Attempt to load sibling from DuckDB lake first (fallback to legacy market history)
        try:
            from engine.smt_divergence import get_sibling_index

            primary_name = self.primary_symbol or "NIFTY"
            sib_sym = self.sibling_symbol or get_sibling_index(primary_name)

            if len(primary_df) > 0:
                start_dt = primary_df.index[0]
                end_dt = primary_df.index[-1]
                days = (
                    max(30, (end_dt - start_dt).days + 15)
                    if hasattr(start_dt, "days") or isinstance(start_dt, pd.Timestamp)
                    else 365
                )
                sib_data = _fetch_backtest_ohlcv(
                    symbol=sib_sym,
                    interval="day",
                    days=int(days),
                    from_date=start_dt,
                    to_date=end_dt,
                    as_of_ts=end_dt,
                )
                if sib_data is not None and not sib_data.empty:
                    from market.ohlcv_utils import ensure_tz_naive_index

                    sib_data = ensure_tz_naive_index(sib_data.dropna(subset=["close"]))
                    return sib_data
        except Exception as e:
            logger.debug(f"[SMTSweepStrategy] Sibling auto-fetch note: {e}")

        return None

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        high_prev = df["high"].rolling(self.lookback).max().shift(1)
        low_prev = df["low"].rolling(self.lookback).min().shift(1)

        high = df["high"]
        low = df["low"]
        close = df["close"]
        open_val = df["open"] if "open" in df.columns else close

        body_top = pd.concat([open_val, close], axis=1).max(axis=1)
        body_bottom = pd.concat([open_val, close], axis=1).min(axis=1)
        candle_range = (high - low).replace(0, float("nan"))
        upper_wick_pct = (high - body_top) / candle_range * 100.0
        lower_wick_pct = (body_bottom - low) / candle_range * 100.0

        sib_df = self._resolve_sibling_df(df)
        if sib_df is not None and not sib_df.empty:
            sib_aligned = sib_df.reindex(df.index, method="ffill")
            sib_high = (
                sib_aligned["high"] if "high" in sib_aligned.columns else sib_aligned["close"]
            )
            sib_low = sib_aligned["low"] if "low" in sib_aligned.columns else sib_aligned["close"]
            sib_high_prev = sib_high.rolling(self.lookback).max().shift(1)
            sib_low_prev = sib_low.rolling(self.lookback).min().shift(1)

            # SMT Divergence conditions:
            # Bearish SMT: sibling failed to exceed prior high (non-confirmation of primary's new high)
            bearish_smt_div = sib_high <= sib_high_prev
            # Bullish SMT: sibling held above prior low (non-confirmation of primary's new low)
            bullish_smt_div = sib_low >= sib_low_prev
        else:
            bearish_smt_div = pd.Series(True, index=df.index)
            bullish_smt_div = pd.Series(True, index=df.index)

        # Sweep signals with rejection candle filter
        spring = (
            (low < low_prev)
            & (close > low_prev)
            & bullish_smt_div
            & ((lower_wick_pct >= self.min_wick_pct) | (close > open_val))
        )
        upthrust = (
            (high > high_prev)
            & (close < high_prev)
            & bearish_smt_div
            & ((upper_wick_pct >= self.min_wick_pct) | (close < open_val))
        )

        signals = pd.Series(0, index=df.index)
        signals[spring] = 1
        signals[upthrust] = -1
        return signals


class ParabolicSARStrategy(Strategy):
    """Trailing stop that accelerates with the trend — flip on SAR touch."""

    def __init__(self, step: float = 0.02, max_step: float = 0.20):
        self.step = step
        self.max_step = max_step
        self.name = f"Parabolic SAR({step}, {max_step})"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        high, low = df["high"].values, df["low"].values
        n = len(df)

        sar = low[0]
        ep = high[0]
        af = self.step
        bull = True  # current trend direction

        sar_vals = [sar]
        trend = [1]

        for i in range(1, n):
            prev_sar = sar
            if bull:
                sar = prev_sar + af * (ep - prev_sar)
                sar = min(sar, low[i - 1], low[max(0, i - 2)])
                if low[i] < sar:
                    bull = False
                    sar = ep
                    ep = low[i]
                    af = self.step
                else:
                    if high[i] > ep:
                        ep = high[i]
                        af = min(af + self.step, self.max_step)
            else:
                sar = prev_sar + af * (ep - prev_sar)
                sar = max(sar, high[i - 1], high[max(0, i - 2)])
                if high[i] > sar:
                    bull = True
                    sar = ep
                    ep = high[i]
                    af = self.step
                else:
                    if low[i] < ep:
                        ep = low[i]
                        af = min(af + self.step, self.max_step)

            sar_vals.append(sar)
            trend.append(1 if bull else -1)

        trend_series = pd.Series(trend, index=df.index)
        prev_trend = trend_series.shift(1)
        signals = pd.Series(0, index=df.index)
        signals[(prev_trend == -1) & (trend_series == 1)] = 1
        signals[(prev_trend == 1) & (trend_series == -1)] = -1
        return signals


class ZScoreStrategy(Strategy):
    """Rolling z-score mean reversion: fade extremes, exit at mean."""

    def __init__(self, lookback: int = 20, entry_z: float = 2.0):
        self.lookback = lookback
        self.entry_z = entry_z
        self.name = f"Z-Score({lookback}, ±{entry_z})"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        close = df["close"]
        roll_mean = close.rolling(self.lookback).mean()
        roll_std = close.rolling(self.lookback).std()
        z = (close - roll_mean) / roll_std.replace(0, float("nan"))

        signals = pd.Series(0, index=df.index)
        signals[z < -self.entry_z] = 1  # oversold → buy
        signals[z > self.entry_z] = -1  # overbought → sell
        return signals.fillna(0).astype(int)


class KeltnerStrategy(Strategy):
    """ATR-based Keltner Channel: fade price at extreme bands."""

    def __init__(self, ema_period: int = 20, atr_multiplier: float = 2.0, atr_period: int = 10):
        self.ema_period = ema_period
        self.atr_multiplier = atr_multiplier
        self.atr_period = atr_period
        self.name = f"Keltner({ema_period}, {atr_multiplier}×ATR)"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        from analysis.technical import ema as calc_ema

        mid = calc_ema(df["close"], self.ema_period)
        tr = pd.concat(
            [
                df["high"] - df["low"],
                (df["high"] - df["close"].shift()).abs(),
                (df["low"] - df["close"].shift()).abs(),
            ],
            axis=1,
        ).max(axis=1)
        atr = tr.rolling(self.atr_period).mean()

        upper = mid + self.atr_multiplier * atr
        lower = mid - self.atr_multiplier * atr

        signals = pd.Series(0, index=df.index)
        signals[df["close"] < lower] = 1
        signals[df["close"] > upper] = -1
        return signals


class InsideBarStrategy(Strategy):
    """Inside bar (range within prior candle) breakout on daily charts."""

    def __init__(self):
        self.name = "Inside Bar Breakout"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        prev_high = df["high"].shift(1)
        prev_low = df["low"].shift(1)

        # Inside bar: current high < prev high AND current low > prev low
        is_inside = (df["high"] < prev_high) & (df["low"] > prev_low)

        # Signal fires on the candle AFTER the inside bar
        inside_shifted = is_inside.shift(1)
        signals = pd.Series(0, index=df.index)
        # Break above prior high after inside bar = bullish
        signals[inside_shifted & (df["close"] > prev_high)] = 1
        # Break below prior low after inside bar = bearish
        signals[inside_shifted & (df["close"] < prev_low)] = -1
        return signals


class DualMomentumStrategy(Strategy):
    """
    Antonacci Dual Momentum: absolute + relative momentum with monthly rebalance.

    Absolute: if N-day return > 0 → stay in equities.
    Signal on rebalance days only (approx every 21 trading days).
    """

    def __init__(self, lookback: int = 90):
        self.lookback = lookback
        self.name = f"Dual Momentum({lookback}d)"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        close = df["close"]
        momentum = close / close.shift(self.lookback) - 1  # N-day return

        signals = pd.Series(0, index=df.index)
        # Rebalance approximately monthly (every 21 trading days)
        rebalance_days = range(self.lookback, len(df), 21)
        for i in rebalance_days:
            if i < len(df):
                if momentum.iloc[i] > 0:
                    signals.iloc[i] = 1  # positive momentum → stay/go long
                else:
                    signals.iloc[i] = -1  # negative → exit / go to safety
        return signals


class SMCStrategy(Strategy):
    """Smart Money Concepts (SMC): Break of Structure (BOS), Order Block & Liquidity Sweep."""

    def __init__(self, swing_lookback: int = 5, ob_lookback: int = 15):
        self.swing_lookback = swing_lookback
        self.ob_lookback = ob_lookback

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        signals = pd.Series(0, index=df.index)
        if len(df) < self.ob_lookback + 5:
            return signals

        high = df["high"]
        low = df["low"]
        close = df["close"]

        # 5-bar swing highs / lows
        swing_high = high.rolling(window=self.swing_lookback).max()
        swing_low = low.rolling(window=self.swing_lookback).min()

        for i in range(self.ob_lookback, len(df)):
            prev_high = swing_high.iloc[i - 1]
            prev_low = swing_low.iloc[i - 1]
            curr_close = close.iloc[i]
            prev_close = close.iloc[i - 1]

            if pd.notna(prev_high) and curr_close > prev_high and prev_close <= prev_high:
                signals.iloc[i] = 1  # Bullish BOS Breakout / Order Block demand tap
            elif pd.notna(prev_low) and curr_close < prev_low and prev_close >= prev_low:
                signals.iloc[i] = -1  # Bearish MSS Breakdown / Supply tap

        return signals


class MTFOTEStochStrategy(Strategy):
    """Causal 1m/3m/5m (+ optional 15m) Trend-Pullback OTE + StochRSI + Free-Runaway Strategy."""

    name: str = "MTF_OTE_STOCH"

    def __init__(
        self,
        *,
        use_ote_zone: bool = True,
        use_stoch_rsi: bool = True,
        use_free_runaway: bool = True,
        allow_neutral_extremes: bool = True,
        min_runway_rr: float = 2.0,
        cutoff_time: Optional[Any] = None,
    ):
        from datetime import time as _dtime

        self.use_ote_zone = use_ote_zone
        self.use_stoch_rsi = use_stoch_rsi
        self.use_free_runaway = use_free_runaway
        self.allow_neutral_extremes = allow_neutral_extremes
        self.min_runway_rr = min_runway_rr
        self.cutoff_time = _dtime(14, 45) if cutoff_time is None else cutoff_time

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        from analysis.mtf_ote_stoch import evaluate_mtf_ote_stoch_setup
        from analysis.mtf_ote_stoch_zones import classify_timeframe_regime, resample_causal_bars

        signals = pd.Series(0, index=df.index)
        if df is None or len(df) < 30:
            return signals

        for i in range(29, len(df)):
            ts_i = df.index[i]
            if (
                self.cutoff_time
                and hasattr(ts_i, "time")
                and ts_i.time() != ts_i.time().min
                and ts_i.time() > self.cutoff_time
            ):
                continue
            prefix = df.iloc[: i + 1]
            if not self.use_ote_zone and not self.use_stoch_rsi and not self.use_free_runaway:
                df_5m = resample_causal_bars(prefix, 5)
                reg = classify_timeframe_regime(df_5m if df_5m is not None else prefix)
                signals.iloc[i] = (
                    1 if reg["regime"] == "BULLISH" else (-1 if reg["regime"] == "BEARISH" else 0)
                )
                continue

            ev = evaluate_mtf_ote_stoch_setup(
                "BACKTEST",
                ohlcv_1m=prefix,
                min_runway_rr=self.min_runway_rr if self.use_free_runaway else 0.0,
            )
            if ev.status == "SIGNAL":
                if not self.allow_neutral_extremes and ev.setup_mode == "NEUTRAL_RANGE_EXTREME":
                    continue
                signals.iloc[i] = (
                    1 if ev.direction == "BULLISH" else (-1 if ev.direction == "BEARISH" else 0)
                )

        return signals
