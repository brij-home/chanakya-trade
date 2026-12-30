"""
tests/test_causal_replay_and_validation.py
──────────────────────────────────────────
Unit tests for causal replay, controllable clock, dataset manifest generation,
and conservative same-bar fill logic (R01 / R02).
"""

from __future__ import annotations

from datetime import datetime
import pandas as pd
import pytest

from engine.backtest import (
    Backtester,
    Strategy,
    generate_dataset_manifest,
)
from engine.options_backtest import (
    OptionsBacktester,
)


class DummyClock:
    def __init__(self, current_dt: datetime):
        self._dt = current_dt

    def now(self) -> datetime:
        return self._dt


class SimpleSignalStrategy(Strategy):
    name = "SimpleSignal"

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        # Buy on day 2, sell on day 4
        signals = pd.Series(0, index=df.index)
        if len(signals) > 4:
            signals.iloc[2] = 1
            signals.iloc[4] = -1
        return signals


def _build_test_df(n: int = 10) -> pd.DataFrame:
    idx = pd.date_range("2026-01-01", periods=n, freq="D")
    data = {
        "open": [100.0 + i for i in range(n)],
        "high": [105.0 + i for i in range(n)],
        "low": [98.0 + i for i in range(n)],
        "close": [102.0 + i for i in range(n)],
        "volume": [10000] * n,
    }
    return pd.DataFrame(data, index=idx)


def test_dataset_manifest_generation():
    df = _build_test_df(10)
    manifest = generate_dataset_manifest(df, symbol="RELIANCE", source="TEST_SOURCE")

    assert manifest.symbol == "RELIANCE"
    assert manifest.source == "TEST_SOURCE"
    assert manifest.schema_version == "1.0"
    assert len(manifest.sha256) == 64
    assert manifest.row_count == 10
    assert manifest.start_session == "2026-01-01"
    assert manifest.end_session == "2026-01-10"
    assert manifest.session_count == 10
    assert "close" in manifest.columns

    manifest_dict = manifest.to_dict()
    assert manifest_dict["sha256"] == manifest.sha256

    with pytest.raises(ValueError, match="Cannot generate manifest for empty dataset"):
        generate_dataset_manifest(pd.DataFrame(), symbol="RELIANCE")


def test_backtester_clock_causality():
    df = _build_test_df(10)
    clock = DummyClock(datetime(2026, 1, 5, 15, 30))

    bt = Backtester(symbol="TEST", period="1y", clock=clock)
    bt._df = df  # preset DataFrame
    loaded = bt._load_data()

    # Dates after 2026-01-05 should be excluded
    assert len(loaded) == 5
    assert str(loaded.index[-1])[:10] == "2026-01-05"


def test_backtester_conservative_fills_adverse_pricing():
    df = _build_test_df(10)
    strat = SimpleSignalStrategy()

    # Naive fills
    bt_naive = Backtester(symbol="TEST", capital=100000, conservative_fills=False)
    bt_naive._df = df.copy()
    res_naive = bt_naive.run(strat)

    # Conservative fills with 50bps slippage
    bt_cons = Backtester(symbol="TEST", capital=100000, conservative_fills=True, slippage_bps=50.0)
    bt_cons._df = df.copy()
    res_cons = bt_cons.run(strat)

    assert len(res_naive.trades) == 1
    assert len(res_cons.trades) == 1

    t_naive = res_naive.trades[0]
    t_cons = res_cons.trades[0]

    # In conservative fills:
    # Entry price should be higher than naive (paying adverse ask / intrabar high)
    assert t_cons.entry_price > t_naive.entry_price
    # Exit price should be lower than naive (receiving adverse bid / intrabar low)
    assert t_cons.exit_price < t_naive.exit_price
    # Net PnL must be strictly less for conservative fills
    assert t_cons.pnl < t_naive.pnl


def test_options_backtester_conservative_fills():
    bt_naive = OptionsBacktester(
        underlying="NIFTY",
        period="1mo",
        capital=100000,
        conservative_fills=False,
    )
    bt_cons = OptionsBacktester(
        underlying="NIFTY",
        period="1mo",
        capital=100000,
        conservative_fills=True,
        slippage_bps=50.0,
    )

    assert bt_cons.conservative_fills is True
    assert bt_cons.slippage_bps == 50.0
    assert bt_naive.conservative_fills is False


def test_option_chain_replay_resolves_lot_size_per_expiry_and_api_channel():
    """SENSEX Dec 2026 (lot 20) vs Jan 2027 (lot 25) resolve per snapshot with FYERS Prime API ₹10/order."""
    from unittest.mock import patch

    from engine.replay import options_event_replay as oer

    rows: list[dict] = []
    strikes = [80000.0, 80100.0, 80200.0, 80300.0, 80400.0]
    for session_day, expiry_day in (("2026-12-28", "2026-12-31"), ("2027-01-04", "2027-01-07")):
        t0 = pd.Timestamp(f"{session_day} 10:00:00+05:30")
        for i in range(4):
            dt = t0 + pd.Timedelta(minutes=i * 5)
            ts_ms = int(dt.timestamp() * 1000)
            for k in strikes:
                for opt_t in ("CE", "PE"):
                    px = 200.0 + i * 5.0
                    rows.append(
                        {
                            "timestamp": ts_ms,
                            "dt_ist": dt.tz_localize(None),
                            "spot": 80200.0,
                            "expiry": expiry_day,
                            "strike": k,
                            "option_type": opt_t,
                            "ltp": px,
                            "bid": px - 0.5,
                            "ask": px + 0.5,
                            "oi": 10000,
                            "delta": 0.5,
                            "gamma": 0.001,
                        }
                    )
    chain_df = pd.DataFrame(rows)
    snaps = oer.build_option_chain_snapshots(chain_df)
    assert snaps[0]["expiry_date"] == "2026-12-31"
    assert snaps[-1]["expiry_date"] == "2027-01-07"

    seen_calls: list[tuple[int, str, str]] = []
    real_calc = oer.calculate_transaction_charges

    def _spy(*args, **kwargs):
        seen_calls.append(
            (int(kwargs["quantity"]), str(kwargs["order_channel"]), str(kwargs["trade_date"]))
        )
        return real_calc(*args, **kwargs)

    entries = [
        pd.Timestamp("2026-12-28 10:00:00+05:30"),
        pd.Timestamp("2027-01-04 10:00:00+05:30"),
    ]
    with patch.object(oer, "calculate_transaction_charges", side_effect=_spy):
        res = oer.evaluate_option_chain_payoffs(
            None,
            entries,
            direction="BULLISH",
            structure="NAKED_LONG",
            underlying="SENSEX",
            horizon_bars=3,
            broker="fyers",
            broker_plan="PRIME",
            prepared_snapshots=snaps,
        )

    assert res["trades"] == 2
    assert (20, "API", "2026-12-28") in seen_calls
    assert (25, "API", "2027-01-04") in seen_calls


def test_option_chain_replay_buys_spread_and_condor_wings_at_ask():
    """Long protective wings on CREDIT_VERTICAL and IRON_CONDOR must fill at ask (never optimistic bid)."""
    from unittest.mock import patch

    from engine.replay import options_event_replay as oer

    rows: list[dict] = []
    t0 = pd.Timestamp("2026-12-21 10:00:00+05:30")
    strikes = [24300.0, 24500.0, 24700.0, 25000.0, 25300.0, 25500.0, 25700.0]
    deltas_c = {
        24300.0: 0.90,
        24500.0: 0.80,
        24700.0: 0.70,
        25000.0: 0.50,
        25300.0: 0.30,
        25500.0: 0.18,
        25700.0: 0.08,
    }
    ce_mids = {
        24300.0: 760.0,
        24500.0: 560.0,
        24700.0: 390.0,
        25000.0: 210.0,
        25300.0: 190.0,
        25500.0: 150.0,
        25700.0: 80.0,
    }
    pe_mids = {
        24300.0: 80.0,
        24500.0: 150.0,
        24700.0: 190.0,
        25000.0: 210.0,
        25300.0: 390.0,
        25500.0: 560.0,
        25700.0: 760.0,
    }
    for i in range(5):
        dt = t0 + pd.Timedelta(minutes=i * 5)
        ts_ms = int(dt.timestamp() * 1000)
        for k in strikes:
            dc = deltas_c[k]
            dp = dc - 1.0
            for opt_t, d_val, mid in (("CE", dc, ce_mids[k]), ("PE", dp, pe_mids[k])):
                rows.append(
                    {
                        "timestamp": ts_ms,
                        "dt_ist": dt.tz_localize(None),
                        "spot": 25000.0,
                        "expiry": "2026-12-29",
                        "strike": k,
                        "option_type": opt_t,
                        "ltp": mid,
                        "bid": mid - 2.0,
                        "ask": mid + 2.0,
                        "oi": 50000,
                        "delta": d_val,
                        "gamma": 0.001,
                    }
                )
    snaps = oer.build_option_chain_snapshots(pd.DataFrame(rows))
    real_calc = oer.calculate_transaction_charges

    for struct, direc in (("CREDIT_VERTICAL", "BULLISH"), ("IRON_CONDOR", "NEUTRAL")):
        buy_prices: list[float] = []

        def _spy(*args, **kwargs):
            if kwargs["side"] == "BUY":
                buy_prices.append(float(kwargs["price"]))
            return real_calc(*args, **kwargs)

        with patch.object(oer, "calculate_transaction_charges", side_effect=_spy):
            res = oer.evaluate_option_chain_payoffs(
                None,
                [t0],
                direction=direc,
                structure=struct,
                underlying="NIFTY",
                horizon_bars=4,
                prepared_snapshots=snaps,
            )
        assert res["trades"] == 1
        # Entry wing BUY legs must hit ask (82.0), never bid (78.0)
        assert buy_prices[0] == 82.0, (struct, buy_prices)
        if struct == "IRON_CONDOR":
            assert buy_prices[1] == 82.0, buy_prices


def test_flattrade_option_expiry_does_not_misparse_fyers_monthly_strike():
    """SENSEX26DEC82500CE must resolve to 2026-12-31, never 1982-12-26."""
    from datetime import date

    from brokers.flattrade_parsers import extract_flattrade_option_expiry

    assert extract_flattrade_option_expiry({"exch": "BFO", "tsym": "SENSEX26DEC82500CE"}) == date(
        2026, 12, 31
    )
    assert extract_flattrade_option_expiry({"exch": "NFO", "tsym": "NIFTY26DEC25000CE"}) == date(
        2026, 12, 29
    )
    # Noren-format DDMMMYY still parses cleanly
    assert extract_flattrade_option_expiry({"exch": "NFO", "tsym": "NIFTY29DEC26C25000"}) == date(
        2026, 12, 29
    )
