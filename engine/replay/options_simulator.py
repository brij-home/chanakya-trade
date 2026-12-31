"""
engine/replay/options_simulator.py
──────────────────────────────────
Event-driven OptionsBacktester simulation loop decomposed from ``engine/options_backtest.py``.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta
from typing import Any, Optional

import numpy as np
import pandas as pd

from engine.replay.options_bs import bs_premium
from engine.replay.options_strategies import (
    LOT_SIZES,
    CoveredCallStrategy,
    IronCondorStrategy,
    OptionsBacktestResult,
    OptionsLeg,
    OptionsStrategy,
    OptionsTrade,
    ProtectivePutStrategy,
    ShortStraddleStrategy,
    ShortStrangleStrategy,
    StraddleStrategy,
    _get_expiries,
    _nearest_expiry,
    _round_strike,
)

logger = logging.getLogger("engine.options_backtest")


class OptionsBacktester:
    """
    Backtest options strategies on historical data.

    Uses historical spot price + VIX (as IV proxy) to estimate
    option premiums via Black-Scholes at each point in time.
    """

    def __init__(
        self,
        underlying: str,
        period: str = "1y",
        capital: float = 100000,
        lot_size: Optional[int] = None,
        strike_step: Optional[float] = None,
        use_real_fno: bool = True,
        conservative_fills: bool = True,
        slippage_bps: float = 25.0,
        clock: Optional[Any] = None,
    ) -> None:
        self.underlying = underlying.upper()
        self.period = period
        self.initial_capital = capital
        self.lot_size = lot_size or LOT_SIZES.get(self.underlying, 1)
        from market.symbol_master import get_strike_step

        self.strike_step = strike_step or get_strike_step(self.underlying)
        self.use_real_fno = use_real_fno
        self.conservative_fills = conservative_fills
        self.slippage_bps = slippage_bps
        self.clock = clock
        self._spot_data: Optional[pd.DataFrame] = None
        self._vix_data: Optional[pd.DataFrame] = None
        self._option_candles_cache: dict[str, pd.DataFrame] = {}

    def _format_candidate_option_symbols(
        self,
        underlying: str,
        expiry: date,
        strike: float,
        option_type: str,
    ) -> list[str]:
        """
        Build only the canonical broker symbol for the listed contract expiry.
        """
        from brokers.fyers import format_fyers_option_symbol

        return [format_fyers_option_symbol(underlying, expiry, strike, option_type)]

    def _resolve_option_premium(
        self,
        underlying: str,
        strike: float,
        opt_type: str,
        dt_date: date,
        dte: int,
        iv: float,
        spot: float,
        expiry: Optional[date] = None,
    ) -> tuple[float, str, str]:
        """
        Resolves option premium for backtesting.
        Attempts to fetch real historical F&O contract candles from broker/cache.
        Falls back smoothly to Black-Scholes formula if real candles are unavailable.

        Returns:
            tuple[float, str, str]: (premium, provenance, contract_symbol)
        """
        if self.use_real_fno and expiry is not None:
            symbols_to_try = self._format_candidate_option_symbols(
                underlying, expiry, strike, opt_type
            )
            for sym in symbols_to_try:
                df_opt = self._option_candles_cache.get(sym)
                if df_opt is None:
                    try:
                        from brokers.session import get_data_broker

                        broker = get_data_broker()
                        if broker and not getattr(broker, "_is_mock", False):
                            fetch_fn = getattr(broker, "get_expired_fno_history", None) or getattr(
                                broker, "get_historical_data", None
                            )
                            if callable(fetch_fn):
                                from_dt = datetime.combine(
                                    expiry - timedelta(days=35), datetime.min.time()
                                )
                                to_dt = datetime.combine(
                                    expiry + timedelta(days=1), datetime.max.time()
                                )
                                raw = fetch_fn(
                                    symbol=sym,
                                    interval="day",
                                    from_date=from_dt,
                                    to_date=to_dt,
                                )
                                if raw:
                                    df_parsed = pd.DataFrame(raw)
                                    if "date" in df_parsed.columns and "close" in df_parsed.columns:
                                        df_parsed["date_norm"] = pd.to_datetime(
                                            df_parsed["date"]
                                        ).dt.date
                                        df_parsed = df_parsed.set_index("date_norm")
                                        self._option_candles_cache[sym] = df_parsed
                                        df_opt = df_parsed
                    except Exception as e_broker:
                        logger.debug(
                            f"[OptionsBacktest] Real F&O fetch error for {sym}: {e_broker}"
                        )

                if df_opt is not None and not df_opt.empty:
                    if dt_date in df_opt.index:
                        row = df_opt.loc[dt_date]
                        close_p = float(
                            row["close"].iloc[0]
                            if isinstance(row["close"], pd.Series)
                            else row["close"]
                        )
                        if close_p > 0:
                            return (round(close_p, 2), "REAL_EXPIRED_FNO", sym)

        # Fallback to Black-Scholes
        bs_p = bs_premium(spot, strike, max(dte, 0), iv, opt_type)
        return (round(bs_p, 2), "SYNTHETIC_BLACK_SCHOLES", "")

    def _load_data(self) -> None:
        """Load historical spot + VIX data."""
        if self._spot_data is not None:
            return

        from market.history import get_ohlcv

        period_days = {
            "1mo": 30,
            "3mo": 90,
            "6mo": 180,
            "1y": 365,
            "2y": 730,
            "3y": 1095,
            "5y": 1825,
        }
        days = period_days.get(self.period, 365)

        # Spot data
        self._spot_data = get_ohlcv(self.underlying, days=days)
        if self._spot_data.empty:
            raise RuntimeError(f"No historical data for {self.underlying}")

        if self.clock is not None:
            from market.ohlcv_utils import ensure_tz_naive_ts

            now_dt = self.clock.now() if callable(getattr(self.clock, "now", None)) else self.clock
            now_ts = ensure_tz_naive_ts(now_dt)
            self._spot_data = self._spot_data.loc[self._spot_data.index <= now_ts]

        # VIX data (India VIX from yfinance)
        try:
            self._vix_data = get_ohlcv("INDIA VIX", days=days)
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.options_backtest] Non-fatal exception suppressed: {e_suppressed}"
            )

        if self._vix_data is None or self._vix_data.empty:
            # Fallback: compute realized vol as IV proxy
            returns = np.log(self._spot_data["close"] / self._spot_data["close"].shift(1)).dropna()
            rv = (returns.rolling(30).std() * math.sqrt(252)).dropna()
            self._vix_data = pd.DataFrame({"close": rv * 100}, index=rv.index)

    def _get_iv(self, dt) -> Optional[float]:
        """Get IV (from VIX/RV series) for a given date as decimal; None when unavailable (never fabricate 0.20)."""
        if self._vix_data is not None and dt in self._vix_data.index:
            val = float(self._vix_data.loc[dt, "close"])
            if math.isfinite(val) and val > 0:
                return val / 100.0
        return None

    def run(self, strategy: OptionsStrategy) -> OptionsBacktestResult:
        """Execute the options backtest."""
        self._load_data()

        spot_df = self._spot_data
        dates = spot_df.index
        expiries = _get_expiries(
            self.underlying,
            dates[0].date() if hasattr(dates[0], "date") else dates[0],
            dates[-1].date() if hasattr(dates[-1], "date") else dates[-1],
        )

        capital = self.initial_capital
        trades: list[OptionsTrade] = []
        equity = [capital]
        real_fno_candle_count = 0
        priced_observation_count = 0

        # Position state
        in_position = False
        entry_date = None
        entry_spot = 0.0
        entry_premium_total = 0.0
        active_legs: list[dict] = []  # leg specs from strategy

        for i in range(len(dates)):
            dt = dates[i]
            dt_date = dt.date() if hasattr(dt, "date") else dt
            spot = float(spot_df.iloc[i]["close"])
            iv = self._get_iv(dt)
            if iv is None:
                equity.append(capital)
                continue
            vix = iv * 100  # convert back to VIX scale for strategy

            # Find nearest expiry
            nearest_exp = _nearest_expiry(dt_date, expiries)
            if nearest_exp is None:
                if in_position:
                    raise RuntimeError(
                        f"Open {self.underlying} option position has no canonical expiry on {dt_date}"
                    )
                equity.append(capital)
                continue
            dte = (nearest_exp - dt_date).days

            if not in_position:
                # Check entry
                legs_spec = strategy.should_enter(dt_date, spot, iv, dte, vix)
                if legs_spec:
                    # Calculate premiums for each leg
                    active_legs = []
                    entry_premium_total = 0.0
                    atm_strike = _round_strike(spot, self.strike_step)

                    # Resolve effective-dated contract lot size (e.g. SENSEX 20 Dec 2026 -> 25 Jan 2027+)
                    eff_lot = self.lot_size
                    try:
                        from market.instruments import get_fno_lot_size

                        master_lot = get_fno_lot_size(self.underlying, expiry_date=nearest_exp)
                        if master_lot and master_lot > 0:
                            eff_lot = int(master_lot)
                    except Exception as exc_lot:
                        logger.debug(
                            "[OptionsBacktester] Effective lot lookup fallback: %s", exc_lot
                        )

                    for spec in legs_spec:
                        strike = atm_strike + spec["strike_offset"]
                        premium, prov, leg_sym = self._resolve_option_premium(
                            self.underlying,
                            strike,
                            spec["type"],
                            dt_date,
                            dte,
                            iv,
                            spot,
                            nearest_exp,
                        )
                        priced_observation_count += 1
                        if prov == "REAL_EXPIRED_FNO":
                            real_fno_candle_count += 1

                        eff_prem = premium
                        if self.conservative_fills:
                            slip_mult = (
                                1.0 + (self.slippage_bps / 10000.0)
                                if spec["transaction"] == "BUY"
                                else max(0.0, 1.0 - (self.slippage_bps / 10000.0))
                            )
                            eff_prem = round(premium * slip_mult, 2)

                        sign = 1 if spec["transaction"] == "BUY" else -1
                        entry_premium_total += sign * eff_prem * eff_lot

                        active_legs.append(
                            {
                                **spec,
                                "strike": strike,
                                "entry_premium": eff_prem,
                                "lot_size": eff_lot,
                                "provenance": prov,
                                "symbol": leg_sym,
                            }
                        )

                    in_position = True
                    entry_date = str(dt_date)
                    entry_spot = spot
            else:
                # Calculate unrealised P&L
                unrealised = 0.0
                for leg in active_legs:
                    current_prem, _, _ = self._resolve_option_premium(
                        self.underlying,
                        leg["strike"],
                        leg["type"],
                        dt_date,
                        max(dte, 0),
                        iv,
                        spot,
                        nearest_exp,
                    )
                    sign = 1 if leg["transaction"] == "BUY" else -1
                    pnl_per_unit = sign * (current_prem - leg["entry_premium"])
                    unrealised += pnl_per_unit * int(leg.get("lot_size") or self.lot_size)

                # unrealised_pnl as % of premium deployed
                premium_deployed = abs(entry_premium_total) if entry_premium_total != 0 else 1
                unrealised_pct = (unrealised / premium_deployed) * 100

                days_held = (dt_date - date.fromisoformat(entry_date)).days if entry_date else 0

                # Check exit
                if strategy.should_exit(
                    dt_date, spot, iv, dte, entry_spot, days_held, unrealised_pct
                ):
                    # Close all legs
                    trade_legs = []
                    combined_pnl = 0.0
                    trade_provenance = "SYNTHETIC_BLACK_SCHOLES"

                    for leg in active_legs:
                        exit_prem, exit_prov, _ = self._resolve_option_premium(
                            self.underlying,
                            leg["strike"],
                            leg["type"],
                            dt_date,
                            max(dte, 0),
                            iv,
                            spot,
                            nearest_exp,
                        )
                        priced_observation_count += 1
                        if exit_prov == "REAL_EXPIRED_FNO":
                            trade_provenance = "REAL_EXPIRED_FNO"
                            real_fno_candle_count += 1
                        elif leg.get("provenance") == "REAL_EXPIRED_FNO":
                            trade_provenance = "REAL_EXPIRED_FNO"

                        eff_exit_prem = exit_prem
                        if self.conservative_fills:
                            # Closing leg: long sells (downward slip), short buys (upward slip)
                            slip_mult = (
                                max(0.0, 1.0 - (self.slippage_bps / 10000.0))
                                if leg["transaction"] == "BUY"
                                else 1.0 + (self.slippage_bps / 10000.0)
                            )
                            eff_exit_prem = round(exit_prem * slip_mult, 2)

                        sign = 1 if leg["transaction"] == "BUY" else -1
                        from engine.charges import calculate_transaction_charges

                        qty = int(leg.get("lot_size") or self.lot_size)
                        exch = "BSE" if self.underlying in ("SENSEX", "BANKEX") else "NSE"
                        entry_td = date.fromisoformat(entry_date) if entry_date else dt_date
                        entry_chg = calculate_transaction_charges(
                            price=max(0.05, float(leg["entry_premium"])),
                            quantity=qty,
                            segment="FNO_OPTIONS",
                            side=leg["transaction"],
                            trade_date=entry_td,
                            exchange=exch,
                        )
                        exit_side = "SELL" if leg["transaction"] == "BUY" else "BUY"
                        exit_chg = calculate_transaction_charges(
                            price=max(0.05, float(eff_exit_prem)),
                            quantity=qty,
                            segment="FNO_OPTIONS",
                            side=exit_side,
                            trade_date=dt_date,
                            exchange=exch,
                        )
                        leg_charges = round(
                            float(entry_chg.total_charges + exit_chg.total_charges), 2
                        )
                        leg_pnl = (
                            sign * (eff_exit_prem - leg["entry_premium"]) * qty
                        ) - leg_charges

                        trade_legs.append(
                            OptionsLeg(
                                option_type=leg["type"],
                                transaction=leg["transaction"],
                                strike=leg["strike"],
                                entry_premium=round(leg["entry_premium"], 2),
                                exit_premium=round(eff_exit_prem, 2),
                                lot_size=qty,
                                lots=1,
                                pnl=round(leg_pnl, 2),
                                charges=leg_charges,
                                provenance=leg.get("provenance", "SYNTHETIC_BLACK_SCHOLES"),
                                symbol=leg.get("symbol", ""),
                            )
                        )
                        combined_pnl += leg_pnl

                    capital += combined_pnl
                    pnl_pct = (combined_pnl / premium_deployed) * 100 if premium_deployed else 0

                    trades.append(
                        OptionsTrade(
                            entry_date=entry_date,
                            exit_date=str(dt_date),
                            underlying_entry=round(entry_spot, 2),
                            underlying_exit=round(spot, 2),
                            legs=trade_legs,
                            combined_pnl=round(combined_pnl, 2),
                            combined_pnl_pct=round(pnl_pct, 1),
                            hold_days=days_held,
                            strategy_name=strategy.name,
                            data_provenance=trade_provenance,
                        )
                    )

                    in_position = False
                    active_legs = []

            equity.append(capital)

        # ── Metrics ──────────────────────────────────────────
        total_pnl = capital - self.initial_capital
        total_return = (total_pnl / self.initial_capital) * 100

        winners = [t for t in trades if t.combined_pnl > 0]
        losers = [t for t in trades if t.combined_pnl < 0]
        win_rate = len(winners) / len(trades) * 100 if trades else 0
        avg_win = sum(t.combined_pnl for t in winners) / len(winners) if winners else 0
        avg_loss = sum(t.combined_pnl for t in losers) / len(losers) if losers else 0
        avg_hold = sum(t.hold_days for t in trades) / len(trades) if trades else 0

        # Sharpe
        eq = pd.Series(equity)
        daily_ret = eq.pct_change(fill_method=None).dropna()
        sharpe = 0.0
        if len(daily_ret) > 1 and daily_ret.std() > 0:
            sharpe = (daily_ret.mean() / daily_ret.std()) * math.sqrt(252)

        # Max drawdown
        peak = eq.expanding().max()
        dd = (eq - peak) / peak * 100
        max_dd = float(dd.min()) if not dd.empty else 0

        overall_provenance = (
            "REAL_EXPIRED_FNO"
            if real_fno_candle_count > 0 and real_fno_candle_count == priced_observation_count
            else (
                "MIXED_REAL_AND_MODELED" if real_fno_candle_count > 0 else "SYNTHETIC_BLACK_SCHOLES"
            )
        )

        return OptionsBacktestResult(
            underlying=self.underlying,
            strategy_name=strategy.name,
            period=self.period,
            start_date=str(dates[0])[:10] if len(dates) > 0 else "",
            end_date=str(dates[-1])[:10] if len(dates) > 0 else "",
            total_return=round(total_return, 2),
            total_pnl=round(total_pnl, 2),
            total_trades=len(trades),
            winning_trades=len(winners),
            losing_trades=len(losers),
            win_rate=round(win_rate, 1),
            avg_win=round(avg_win, 2),
            avg_loss=round(avg_loss, 2),
            max_drawdown=round(max_dd, 2),
            sharpe_ratio=round(sharpe, 2),
            avg_hold_days=round(avg_hold, 1),
            trades=trades,
            equity_curve=equity,
            data_provenance=overall_provenance,
            real_fno_candle_count=real_fno_candle_count,
        )


# ── Strategy Registry ────────────────────────────────────────

OPTIONS_STRATEGIES = {
    "straddle": lambda args: StraddleStrategy(
        entry_dte=int(args[0]) if args else 3,
    ),
    "short-straddle": lambda args: ShortStraddleStrategy(
        entry_dte=int(args[0]) if args else 0,
        adjust_points=int(args[1]) if len(args) > 1 else 50,
    ),
    "short-strangle": lambda args: ShortStrangleStrategy(
        otm_offset=int(args[0]) if args else 100,
        entry_dte=int(args[1]) if len(args) > 1 else 0,
    ),
    "iron-condor": lambda args: IronCondorStrategy(
        short_offset=int(args[0]) if args else 200,
        wing_width=int(args[1]) if len(args) > 1 else 100,
    ),
    "covered-call": lambda args: CoveredCallStrategy(
        call_offset=int(args[0]) if args else 200,
    ),
    "protective-put": lambda args: ProtectivePutStrategy(),
}


def run_options_backtest(
    underlying: str,
    strategy_name: str = "straddle",
    strategy_args: Optional[list[str]] = None,
    period: str = "1y",
    capital: float = 100000,
    lot_size: Optional[int] = None,
) -> OptionsBacktestResult:
    """Convenience function for running a named options strategy."""
    factory = OPTIONS_STRATEGIES.get(strategy_name.lower())
    if not factory:
        raise ValueError(
            f"Unknown options strategy: {strategy_name}. "
            f"Available: {', '.join(OPTIONS_STRATEGIES.keys())}"
        )

    strategy = factory(strategy_args or [])
    bt = OptionsBacktester(underlying, period=period, capital=capital, lot_size=lot_size)
    return bt.run(strategy)
