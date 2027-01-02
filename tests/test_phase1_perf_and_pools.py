"""Phase 1 regression tests: hot-path data structures, vectorized Greeks, L1 caps, and DB pools."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd


def test_broker_dataclasses_use_slots() -> None:
    from brokers.base import Funds, Quote, UserProfile

    q = Quote(symbol="NSE:NIFTY50-INDEX", last_price=24500.0)
    f = Funds(available_cash=100000.0, used_margin=0.0, total_balance=100000.0)
    u = UserProfile(user_id="U1", name="Trader", email="t@example.com", broker="PAPER")

    for obj in (q, f, u):
        assert hasattr(obj, "__slots__")
        assert not hasattr(obj, "__dict__")


def test_rolling_tick_buffer_numpy_and_native_outputs() -> None:
    from engine.ring_buffer import RollingTickBuffer

    buf = RollingTickBuffer(capacity=5)
    assert isinstance(buf._prices, np.ndarray)
    assert buf._prices.dtype == np.float64
    assert isinstance(buf._volumes, np.ndarray)
    assert buf._volumes.dtype == np.int64

    for p, v, ts in [
        (100.0, 10, 1.0),
        (102.0, 20, 2.0),
        (104.0, 30, 3.0),
        (101.0, 15, 4.0),
        (103.0, 25, 5.0),
        (105.0, 50, 6.0),
    ]:
        buf.append(p, v, ts)

    assert buf.count == 5
    assert type(buf.last_price) is float and buf.last_price == 105.0
    assert type(buf.max_price) is float and buf.max_price == 105.0
    assert type(buf.min_price) is float and buf.min_price == 101.0
    assert type(buf.median) is float and buf.median == 103.0

    snap = buf.get_snapshot()
    assert type(snap["last_price"]) is float
    assert type(snap["min"]) is float
    assert type(snap["max"]) is float
    assert type(snap["total_volume"]) is int and snap["total_volume"] == 140

    recs = buf.to_records()
    assert len(recs) == 5
    assert [r["price"] for r in recs] == [102.0, 104.0, 101.0, 103.0, 105.0]
    assert all(type(r["price"]) is float and type(r["volume"]) is int for r in recs)


def test_tick_warehouse_query_ticks_zero_copy_dedup_and_filter(tmp_path: Path) -> None:
    from engine.tick_warehouse import TickWarehouse

    wh = TickWarehouse(base_dir=tmp_path)
    date_str = wh._get_current_date_partition()
    ts_base = 1765700000000
    ticks = [
        {"timestamp_ms": ts_base + 200, "ltp": 24502.0, "volume": 10},
        {"timestamp_ms": ts_base + 100, "ltp": 24500.0, "volume": 5},
        # Exact duplicate row (same timestamp, price, volume) -> deduped
        {"timestamp_ms": ts_base + 100, "ltp": 24500.0, "volume": 5},
        # Distinct trade in the exact same millisecond -> must survive
        {"timestamp_ms": ts_base + 100, "ltp": 24500.5, "volume": 7},
        {"timestamp_ms": ts_base + 300, "ltp": 24503.0, "volume": 12},
    ]
    for t in ticks:
        wh.record_tick("NIFTY", ltp=t["ltp"], volume=t["volume"], timestamp_ms=t["timestamp_ms"])
    wh.flush("NIFTY")

    df = wh.query_ticks(
        "NIFTY",
        date_str=date_str,
        start_time_ms=ts_base + 100,
        end_time_ms=ts_base + 250,
        as_dataframe=True,
    )
    assert isinstance(df, pd.DataFrame)
    assert len(df) == 3
    assert df["timestamp"].tolist() == [ts_base + 100, ts_base + 100, ts_base + 200]
    assert sorted(df["ltp"].tolist()) == [24500.0, 24500.5, 24502.0]

    tbl = wh.query_ticks("NIFTY", date_str=date_str, as_dataframe=False)
    assert tbl.num_rows == 4


def test_eod_store_l1_caps_and_vectorized_save(tmp_path: Path, monkeypatch) -> None:
    from engine import eod_store

    monkeypatch.setenv("CHANAKYA_EOD_DB_PATH", str(tmp_path / "eod.db"))
    eod_store.reset_store_connections()
    eod_store.init_eod_store()
    monkeypatch.setattr(eod_store, "_L1_MAX_ITEMS", 5)

    fund_batch = {f"SYM{i}": {"pe": float(10 + i)} for i in range(8)}
    forensic_batch = {f"SYM{i}": {"beneish_m_score": -2.5} for i in range(8)}
    eod_store.save_fundamentals_batch(fund_batch)
    eod_store.save_forensics_batch(forensic_batch)

    assert len(eod_store._l1_fundamentals_cache) == 5
    assert len(eod_store._l1_forensics_cache) == 5

    idx = pd.date_range("2026-12-01", periods=3, freq="D")
    ohlcv_df = pd.DataFrame(
        {
            "open": [100.0, 101.0, 102.0],
            "high": [105.0, 106.0, 107.0],
            "low": [99.0, 100.0, 101.0],
            "close": [104.0, 105.0, 106.0],
            "volume": [1000, 1500, 2000],
        },
        index=idx,
    )
    saved = eod_store.save_ohlcv_batch({"RELIANCE": ohlcv_df})
    assert saved == 3
    eod_store.reset_store_connections()


def test_enrich_options_chain_deltas_vectorized() -> None:
    from datetime import datetime, timedelta

    from brokers.base import OptionsContract
    from config.constants import IST
    from market.options import enrich_options_chain_deltas

    exp = (datetime.now(IST).date() + timedelta(days=20)).isoformat()
    contracts = [
        OptionsContract(
            symbol="NFO:NIFTY27JAN24400CE",
            underlying="NIFTY",
            expiry=exp,
            strike=24400.0,
            option_type="CE",
            last_price=200.0,
            oi=100000,
            oi_change=1000,
            volume=50000,
            iv=14.0,
        ),
        OptionsContract(
            symbol="NFO:NIFTY27JAN24500CE",
            underlying="NIFTY",
            expiry=exp,
            strike=24500.0,
            option_type="CE",
            last_price=130.0,
            oi=120000,
            oi_change=2000,
            volume=60000,
            iv=13.5,
        ),
        OptionsContract(
            symbol="NFO:NIFTY27JAN24600CE",
            underlying="NIFTY",
            expiry=exp,
            strike=24600.0,
            option_type="CE",
            last_price=80.0,
            oi=90000,
            oi_change=1500,
            volume=40000,
            iv=0.0,
        ),
        OptionsContract(
            symbol="NFO:NIFTY27JAN24400PE",
            underlying="NIFTY",
            expiry=exp,
            strike=24400.0,
            option_type="PE",
            last_price=90.0,
            oi=110000,
            oi_change=1200,
            volume=45000,
            iv=14.5,
        ),
        OptionsContract(
            symbol="NFO:NIFTY27JAN24500PE",
            underlying="NIFTY",
            expiry=exp,
            strike=24500.0,
            option_type="PE",
            last_price=125.0,
            oi=130000,
            oi_change=2200,
            volume=55000,
            iv=13.8,
        ),
    ]
    enriched = enrich_options_chain_deltas(contracts, "NIFTY", expiry=exp, allow_nse_scrape=False)
    c0, c1, c2, p0, p1 = enriched

    assert 0.5 < c0.delta < 1.0
    assert 0.4 < c1.delta < 0.7
    assert c2.delta > 0.0  # moneyness fallback when iv=0
    assert -1.0 < p0.delta < 0.0
    assert -0.7 < p1.delta < -0.3
    assert c1.gamma > 0.0 and p1.theta <= 0.0


def test_sqlite_pool_registry_and_depth_book_memory_guard(tmp_path: Path) -> None:
    from engine.db_pool import close_sqlite_pool, get_sqlite_pool
    from engine.memory_guard import _trim_callbacks
    from market.order_book import clear_depth_books, get_depth_book

    db_file = tmp_path / "shared_test.db"
    p1 = get_sqlite_pool(db_file, max_conns=4)
    p2 = get_sqlite_pool(db_file, max_conns=4)
    assert p1 is p2
    with p1.transaction() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
        conn.execute("INSERT INTO t (x) VALUES (42)")
    with p2.acquire() as conn:
        row = conn.execute("SELECT x FROM t").fetchone()
        assert row[0] == 42
    close_sqlite_pool(db_file)
    assert p1._closed

    get_depth_book("RELIANCE")
    assert clear_depth_books in _trim_callbacks
    assert clear_depth_books() >= 1
