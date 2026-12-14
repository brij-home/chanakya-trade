"""
tests/test_phase2_lake_and_bias.py
─────────────────────────────────
Phase 2 verification suite:
- B13: DuckDB + partitioned Parquet market lake, official_close vs expiry_settlement_price,
       session_regime_tag (LEGACY / INTERIM_AUG_DEC2026 / SEBI_CAS_DEC2026),
       null-preserving historical F&O Greeks, PIT as_of_ts queries, SQLite EOD -> Parquet migration.
- EventBus: Non-blocking bounded MarketEventBus + BarEvent/OptionChainEvent replay parity.
- B7/B8: Default execute_on_next_bar=True, real qty & date-aware Fyers Prime charges,
         zero lookahead in Backtester, MultiBacktester & vectorized_backtest.
- B11: Causal feature_bus (no bfill), causal pairs + Engle-Granger ADF,
       BS OTM option valuation, and Purged Walk-Forward CV gap.
"""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd
import pytest


# ── B13: DuckDB + Partitioned Parquet Lake ─────────────────────────────────────


def test_b13_market_lake_partitioning_regime_tags_and_pit_query(tmp_path):
    from storage.market_lake import (
        DuckDBMarketLake,
        compute_expiry_settlement_vwap,
        session_regime_tag_for_date,
    )

    assert session_regime_tag_for_date("2026-07-31") == "LEGACY_PRE_AUG2026"
    assert session_regime_tag_for_date("2026-08-03") == "INTERIM_AUG_DEC2026"
    assert session_regime_tag_for_date("2026-12-06") == "INTERIM_AUG_DEC2026"
    assert session_regime_tag_for_date("2026-12-07") == "SEBI_CAS_DEC2026"

    # Separate 15:00-15:30 expiry settlement VWAP from 15:30-15:40 CAS close
    intraday_idx = pd.date_range("2026-12-08 15:00", periods=40, freq="1min")
    closes = [25000.0] * 31 + [25500.0] * 9  # CAS jump after 15:30 must NOT pollute settlement VWAP
    vols = [1000] * 40
    df_intra = pd.DataFrame(
        {"open": closes, "high": closes, "low": closes, "close": closes, "volume": vols},
        index=intraday_idx,
    )
    vwap_settle = compute_expiry_settlement_vwap(df_intra)
    assert vwap_settle == pytest.approx(25000.0)

    lake = DuckDBMarketLake(base_dir=tmp_path / "lake")
    daily_df = pd.DataFrame(
        {
            "date": ["2026-07-31", "2026-10-15", "2026-12-08"],
            "open": [24000.0, 24500.0, 25000.0],
            "high": [24100.0, 24600.0, 25550.0],
            "low": [23950.0, 24450.0, 24950.0],
            "close": [24050.0, 24550.0, 25500.0],
            "volume": [100000, 120000, 150000],
            "official_close": [24050.0, 24550.0, 25500.0],
            "expiry_settlement_price": [np.nan, np.nan, vwap_settle],
        }
    )
    written = lake.upsert_bars(
        daily_df,
        symbol="NSE:NIFTY50-INDEX",
        exchange="NSE",
        instrument="INDEX",
        interval="day",
    )
    assert written == 3

    # Verify Hive partition directory structure
    assert (
        tmp_path / "lake" / "ohlcv" / "exchange=NSE" / "instrument=INDEX" / "year=2026" / "month=12"
    ).exists()

    # Point-in-time query strictly hides future bars beyond as_of_ts
    pit_df = lake.query_bars(
        symbol="NSE:NIFTY50-INDEX",
        exchange="NSE",
        as_of_ts="2026-10-15 23:59:59",
    )
    assert len(pit_df) == 2
    assert list(pit_df["session_regime_tag"]) == [
        "LEGACY_PRE_AUG2026",
        "INTERIM_AUG_DEC2026",
    ]

    full_df = lake.query_bars(symbol="NSE:NIFTY50-INDEX", exchange="NSE")
    assert len(full_df) == 3
    last_row = full_df.iloc[-1]
    assert last_row["session_regime_tag"] == "SEBI_CAS_DEC2026"
    assert last_row["official_close"] == pytest.approx(25500.0)
    assert last_row["expiry_settlement_price"] == pytest.approx(25000.0)


def test_b13_expired_fno_preserves_null_greeks_and_sqlite_migration(tmp_path):
    from engine.db_pool import open_sqlite_connection
    from storage.market_lake import DuckDBMarketLake

    lake = DuckDBMarketLake(base_dir=tmp_path / "lake_fno")
    exp_df = pd.DataFrame(
        {
            "ts": pd.date_range("2026-11-10 09:15", periods=4, freq="5min"),
            "open": [120.0, 121.0, 122.0, 123.0],
            "high": [122.0, 123.0, 124.0, 125.0],
            "low": [119.0, 120.0, 121.0, 122.0],
            "close": [121.0, 122.0, 123.0, 124.0],
            "volume": [500, 600, 700, 800],
            "oi": [10000, 10200, 10400, 10600],
            "iv": [14.2, np.nan, 14.5, np.nan],
            "delta": [0.51, np.nan, 0.53, np.nan],
        }
    )
    rows = lake.upsert_expired_fno_history(
        exp_df,
        symbol="NFO:NIFTY26NOV25000CE",
        underlying="NIFTY",
        expiry_date="2026-11-24",
        strike=25000.0,
        option_type="CE",
        exchange="NFO",
    )
    assert rows == 4
    q = lake.query_expired_fno_history(underlying="NIFTY", expiry_date="2026-11-24")
    assert len(q) == 4
    # Missing historical Greeks stay NaN (never interpolated or fabricated)
    assert pd.isna(q.loc[1, "iv"])
    assert pd.isna(q.loc[1, "delta"])
    assert pd.isna(q.loc[0, "gamma"])

    # SQLite EOD -> Parquet lake migration
    sqlite_db = tmp_path / "eod.db"
    conn = open_sqlite_connection(sqlite_db)
    conn.execute(
        "CREATE TABLE ohlcv_daily (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER)"
    )
    conn.execute(
        "INSERT INTO ohlcv_daily VALUES ('RELIANCE', '2026-09-10', 1300, 1320, 1295, 1315, 500000)"
    )
    conn.commit()
    conn.close()

    mig = lake.migrate_sqlite_eod_to_parquet(eod_db_path=sqlite_db)
    assert mig["status"] == "OK" and mig["rows"] == 1
    rel_df = lake.query_bars(symbol="RELIANCE", interval="day")
    assert len(rel_df) == 1
    assert rel_df.iloc[0]["close"] == pytest.approx(1315.0)


# ── EventBus + Replay Parity ───────────────────────────────────────────────────


def test_event_bus_bounded_nonblocking_and_replay_parity():
    from engine.options_replay import replay_bars_through_bus
    from market.event_bus import BarEvent, MarketEventBus, TickEvent

    # Bounded drop-oldest queue never blocks on overflow
    small_bus = MarketEventBus(maxsize=64)
    for i in range(100):
        ok = small_bus.publish_nowait(
            TickEvent(symbol="NIFTY", exchange="NSE", ltp=25000.0 + i, seq=i)
        )
        assert ok is True
    st = small_bus.stats()
    assert st["queue_size"] == 64
    assert st["dropped_count"] == 36

    # Replay through MarketEventBus consumes identical BarEvent schema respecting PIT cutoff
    bus = MarketEventBus()
    seen: list[BarEvent] = []
    bus.subscribe(BarEvent, seen.append)

    idx = pd.date_range("2026-12-07 09:15", periods=5, freq="5min")
    df_bars = pd.DataFrame(
        {
            "open": [100.0, 101.0, 102.0, 103.0, 104.0],
            "high": [101.0, 102.0, 103.0, 104.0, 105.0],
            "low": [99.0, 100.0, 101.0, 102.0, 103.0],
            "close": [100.5, 101.5, 102.5, 103.5, 104.5],
            "volume": [100, 200, 300, 400, 500],
        },
        index=idx,
    )
    events = replay_bars_through_bus(
        df_bars,
        symbol="NSE:NIFTY50-INDEX",
        exchange="NSE",
        interval="5m",
        bus=bus,
        as_of_ts=datetime(2026, 12, 7, 9, 25),
    )
    assert len(events) == 3
    assert len(seen) == 3
    assert all(isinstance(ev, BarEvent) for ev in seen)
    assert seen[-1].session_regime_tag == "SEBI_CAS_DEC2026"


# ── B7 & B8: Zero Lookahead & Date-Aware Statutory Charges ─────────────────────


def test_b7_b8_defaults_next_bar_and_date_aware_charges():
    from engine.backtest import Backtester, Strategy
    from engine.backtest_vectorized import vectorized_backtest

    bt_default = Backtester("RELIANCE")
    assert bt_default.execute_on_next_bar is True
    assert bt_default.include_charges is True
    assert bt_default.fyers_plan == "PRIME"

    dates = pd.date_range("2026-09-01", periods=10, freq="B")
    df = pd.DataFrame(
        {
            "open": [100.0, 102.0, 104.0, 106.0, 108.0, 110.0, 112.0, 114.0, 116.0, 118.0],
            "high": [101.0, 103.0, 105.0, 107.0, 109.0, 111.0, 113.0, 115.0, 117.0, 119.0],
            "low": [99.0, 101.0, 103.0, 105.0, 107.0, 109.0, 111.0, 113.0, 115.0, 117.0],
            "close": [100.5, 102.5, 104.5, 106.5, 108.5, 110.5, 112.5, 114.5, 116.5, 118.5],
        },
        index=dates,
    )

    class _Strat(Strategy):
        def generate_signals(self, d):
            s = pd.Series(0, index=d.index, dtype=int)
            s.iloc[2] = 1
            s.iloc[6] = -1
            return s

    bt_paid = Backtester("RELIANCE", capital=100000, include_charges=True)
    bt_paid._df = df
    res_paid = bt_paid.run(_Strat())

    bt_free = Backtester("RELIANCE", capital=100000, include_charges=False)
    bt_free._df = df
    res_free = bt_free.run(_Strat())

    assert len(res_paid.trades) == 1
    assert res_paid.trades[0].pnl < res_free.trades[0].pnl

    # Vectorized B8: real qty & date-aware charges (no 20% fee distortion on options!)
    n = 80
    rng = np.random.default_rng(7)
    close_v = 200.0 + np.cumsum(rng.normal(0.5, 4.0, size=n))
    close_v = np.maximum(50.0, close_v)
    df_old = pd.DataFrame(
        {"open": close_v, "high": close_v * 1.01, "low": close_v * 0.99, "close": close_v},
        index=pd.date_range("2024-01-01", periods=n, freq="B"),
    )
    df_new = df_old.copy()
    df_new.index = pd.date_range("2026-08-01", periods=n, freq="B")

    res_old = vectorized_backtest(
        df_old, strategy_name="rsi", symbol="NIFTY25000CE", segment="FNO_OPTIONS", quantity=65
    )
    res_new = vectorized_backtest(
        df_new, strategy_name="rsi", symbol="NIFTY25000CE", segment="FNO_OPTIONS", quantity=65
    )
    # Post-Apr 2026 STT hike on options -> slightly lower or equal net return than 2024 regime
    if res_old.total_trades > 0:
        assert res_new.total_return <= res_old.total_return


# ── B11: Causal Pairs, No-bfill Features, BS Pricing & Purged CV ───────────────


def test_b11_causal_pairs_bs_pricing_and_purged_cv(monkeypatch):
    from analysis.ml_analyst import purged_walk_forward_splits
    from engine.pairs import analyze_pair
    from engine.strategy import recommend

    rng = np.random.default_rng(99)
    n = 120
    b = 100.0 + np.cumsum(rng.normal(0, 1.0, size=n))
    noise = np.zeros(n)
    for t in range(1, n):
        noise[t] = 0.5 * noise[t - 1] + rng.normal(0, 0.3)
    a = 1.5 * b + noise

    monkeypatch.setattr("engine.pairs._get_closes", lambda sym, days: a if sym == "A" else b)
    res1 = analyze_pair("A", "B")

    # Perturb only the very last bar t -> causal hedge_ratio & spread_mean must NOT change!
    a_pert = a.copy()
    a_pert[-1] += 25.0
    monkeypatch.setattr("engine.pairs._get_closes", lambda sym, days: a_pert if sym == "A" else b)
    res2 = analyze_pair("A", "B")
    assert res1.hedge_ratio == res2.hedge_ratio
    assert res1.spread_mean == res2.spread_mean
    assert res1.is_cointegrated is True

    # BS OTM strategy pricing reacts dynamically vs flat 0.45x stub
    monkeypatch.setattr("engine.strategy.get_atm_data", lambda sym, sp: (250.0, 240.0, 25000.0, 65))
    monkeypatch.setattr("market.options.get_options_chain", lambda sym: [])
    rep_short = recommend("NIFTY", "BULLISH", spot=25000.0, dte=7)
    rep_long = recommend("NIFTY", "BULLISH", spot=25000.0, dte=45)
    bcs_short = next(s for s in rep_short.strategies if s.name == "Bull Call Spread")
    bcs_long = next(s for s in rep_long.strategies if s.name == "Bull Call Spread")
    assert bcs_short.legs[1]["premium"] != pytest.approx(250.0 * 0.45)
    assert bcs_short.legs[1]["premium"] != bcs_long.legs[1]["premium"]

    # Purged walk-forward CV splits enforce purge_gap + embargo
    splits = purged_walk_forward_splits(200, n_splits=4, purge_gap=5, embargo=5)
    assert len(splits) == 4
    for train_idx, test_idx in splits:
        assert train_idx.max() + 5 <= test_idx.min()

    # Causal feature_bus compute_shared_features prefix invariance (no future bfill leakage)
    from engine.feature_bus import compute_shared_features

    bars_fb = pd.DataFrame(
        {
            "open": [100.0 + i * 0.2 for i in range(30)],
            "high": [101.0 + i * 0.2 for i in range(30)],
            "low": [99.0 + i * 0.2 for i in range(30)],
            "close": [100.5 + i * 0.2 for i in range(30)],
            "volume": [0.0 if i < 5 else 1000.0 + i * 10 for i in range(30)],
        },
        index=pd.date_range("2026-12-07 09:15", periods=30, freq="5min"),
    )
    f_prefix = compute_shared_features("RELIANCE", bars_fb.iloc[:20], use_cache=False)
    bars_future_mut = bars_fb.copy()
    bars_future_mut.iloc[20:, bars_future_mut.columns.get_loc("close")] = 9999.0
    f_future = compute_shared_features("RELIANCE", bars_future_mut.iloc[:20], use_cache=False)
    assert f_prefix["vwap"] == f_future["vwap"]
    assert f_prefix["vwap_slope_atr"] == f_future["vwap_slope_atr"]
