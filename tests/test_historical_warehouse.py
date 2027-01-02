"""
tests/test_historical_warehouse.py
───────────────────────────────────
Unit tests for the High-Performance Local Parquet Historical Market Warehouse.
"""

from datetime import datetime, timedelta
import pandas as pd

from engine.historical_warehouse import HistoricalWarehouse
import market.history as mh


def _create_synthetic_bars(count: int = 50, start_dt: datetime = None) -> pd.DataFrame:
    if start_dt is None:
        start_dt = datetime(2024, 10, 1, 9, 15)
    dates = [start_dt + timedelta(minutes=5 * i) for i in range(count)]
    data = []
    base_price = 2500.0
    for i, d in enumerate(dates):
        p = base_price + i * 2.0
        data.append(
            {
                "date": d,
                "open": p,
                "high": p + 5.0,
                "low": p - 3.0,
                "close": p + 2.0,
                "volume": 15000 + i * 100,
            }
        )
    df = pd.DataFrame(data)
    df = df.set_index("date")
    return df


def test_warehouse_save_and_load(tmp_path):
    """Verify saving and loading intraday bars from local Parquet warehouse."""
    wh = HistoricalWarehouse(base_dir=tmp_path)
    df = _create_synthetic_bars(30)

    saved_count = wh.save_bars("RELIANCE", interval="5minute", df=df)
    assert saved_count == 30
    assert wh.has_bars("RELIANCE", interval="5minute", min_bars=15) is True

    loaded_df = wh.load_bars("RELIANCE", interval="5minute")
    assert not loaded_df.empty
    assert len(loaded_df) == 30
    assert list(loaded_df.columns) == ["open", "high", "low", "close", "volume"]
    assert loaded_df.index[0] == df.index[0]
    assert loaded_df.index[-1] == df.index[-1]


def test_warehouse_deduplication_and_merge(tmp_path):
    """Verify that merging new overlapping candles deduplicates timestamps and sorts ascending."""
    wh = HistoricalWarehouse(base_dir=tmp_path)
    base_time = datetime(2024, 10, 1, 9, 15)

    # First batch: bars 0..20
    df1 = _create_synthetic_bars(20, start_dt=base_time)
    wh.save_bars("TCS", interval="15minute", df=df1)

    # Second batch: bars 15..35 (overlap from 15 to 20)
    overlap_time = base_time + timedelta(minutes=5 * 15)
    df2 = _create_synthetic_bars(20, start_dt=overlap_time)
    total_saved = wh.save_bars("TCS", interval="15minute", df=df2)

    # Total unique bars should be 35 (20 + 20 - 5 overlap)
    assert total_saved == 35

    loaded = wh.load_bars("TCS", interval="15minute")
    assert len(loaded) == 35
    assert loaded.index.is_monotonic_increasing


def test_warehouse_integration_with_market_history(tmp_path, monkeypatch):
    """Verify market.history.get_ohlcv transparently serves intraday data from the warehouse."""
    wh = HistoricalWarehouse(base_dir=tmp_path)
    monkeypatch.setattr("engine.historical_warehouse.historical_warehouse", wh)
    monkeypatch.setattr("market.calendar.is_market_open", lambda *args, **kwargs: False)
    mh.clear_df_memory_cache()

    from market.calendar import get_latest_trading_day

    latest_day = get_latest_trading_day(exchange="NSE")
    start_dt = datetime.combine(latest_day, datetime.min.time()) + timedelta(hours=9, minutes=15)
    df = _create_synthetic_bars(60, start_dt=start_dt)
    wh.save_bars("INFY", interval="5minute", df=df)

    res = mh.get_ohlcv("INFY", interval="5minute", days=1)
    assert not res.empty
    assert len(res) >= 10
    assert res.attrs.get("provenance", {}).get("data_source") == "LOCAL_PARQUET_WAREHOUSE"


def test_warehouse_stats(tmp_path):
    """Verify stats tracking for files and intervals."""
    wh = HistoricalWarehouse(base_dir=tmp_path)
    df = _create_synthetic_bars(20)

    wh.save_bars("NIFTY", interval="5minute", df=df)
    wh.save_bars("BANKNIFTY", interval="15minute", df=df)

    stats = wh.get_warehouse_stats()
    assert stats["total_files"] == 2
    assert "5m" in stats["intervals"] or "5minute" in stats["intervals"]
    assert stats["total_size_mb"] >= 0.0


def test_save_bars_is_append_only_under_locked_reads(tmp_path, monkeypatch):
    """Writes never depend on reading history, so a read lock cannot fail a save."""
    monkeypatch.setattr("engine.historical_warehouse.time.sleep", lambda *_: None)
    wh = HistoricalWarehouse(base_dir=tmp_path)
    original = _create_synthetic_bars(10)
    assert wh.save_bars("RELIANCE", interval="5minute", df=original) == 10

    def _raise_locked(*args, **kwargs):
        raise PermissionError(32, "simulated WinError 32 sharing violation")

    monkeypatch.setattr(wh, "_read_parquet_with_retry", _raise_locked)
    overlap = _create_synthetic_bars(5, start_dt=datetime(2024, 10, 1, 9, 40))
    saved = wh.save_bars("RELIANCE", interval="5minute", df=overlap)
    assert saved > 0  # write succeeded while history was unreadable

    monkeypatch.undo()
    loaded = wh.load_bars("RELIANCE", interval="5minute")
    assert len(loaded) == 10  # overlap deduped, nothing lost


def test_compaction_merges_segments_and_preserves_rows(tmp_path):
    """Compaction must merge segments without changing the bar set."""
    wh = HistoricalWarehouse(base_dir=tmp_path)
    base = datetime(2024, 10, 1, 9, 15)
    for i in range(4):
        wh.save_bars(
            "TCS",
            interval="5minute",
            df=_create_synthetic_bars(5, start_dt=base + timedelta(minutes=25 * i)),
        )

    dataset = wh._dataset_dir("TCS", "5minute")
    before = len(wh.load_bars("TCS", "5minute"))
    assert before == 20

    absorbed = wh.compact("TCS", "5minute")
    assert absorbed >= 1
    assert len(list(dataset.glob("merged-*.parquet"))) == 1

    after = wh.load_bars("TCS", "5minute")
    assert len(after) == before


def test_watermark_ignores_covered_segments(tmp_path):
    """Crash between merged write and segment delete must not double count."""
    wh = HistoricalWarehouse(base_dir=tmp_path)
    df = _create_synthetic_bars(5)
    wh.save_bars("INFY", interval="5minute", df=df)
    wh.save_bars("INFY", interval="5minute", df=df)  # same bars again

    dataset = wh._dataset_dir("INFY", "5minute")
    parts = sorted(dataset.glob("part-*.parquet"))
    max_seq = max(wh._parse_seq(p) for p in parts)
    combined = pd.concat([pd.read_parquet(p) for p in parts])
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    wh._write_frame_atomic(combined, dataset / f"merged-{max_seq:020d}.parquet")

    assert len(list(dataset.glob("part-*.parquet"))) == 2  # crash: not deleted
    assert len(wh.load_bars("INFY", "5minute")) == 5  # not 10


def test_legacy_single_file_is_read_as_base(tmp_path):
    """Pre-segment single-file layout must remain readable alongside segments."""
    wh = HistoricalWarehouse(base_dir=tmp_path)
    legacy = wh._legacy_path("SBIN", "5minute")
    _create_synthetic_bars(3).to_parquet(legacy)

    wh.save_bars(
        "SBIN",
        interval="5minute",
        df=_create_synthetic_bars(2, start_dt=datetime(2024, 10, 1, 10, 0)),
    )

    loaded = wh.load_bars("SBIN", "5minute")
    assert len(loaded) == 5
    assert legacy.exists()  # legacy base is never modified or deleted


def test_bar_segment_sequence_clears_watermark(tmp_path):
    """A wall-clock rollback must never hide newly written bar segments."""
    wh = HistoricalWarehouse(base_dir=tmp_path)
    base = datetime(2024, 10, 1, 9, 15)

    wh.save_bars("SBIN", interval="5minute", df=_create_synthetic_bars(3, start_dt=base))
    dataset = wh._dataset_dir("SBIN", "5minute")

    future_gen = 9_999_999_999_999_999_999
    merged = pd.concat([pd.read_parquet(p) for p in dataset.glob("part-*.parquet")])
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    wh._write_frame_atomic(merged, dataset / f"merged-{future_gen:020d}.parquet")

    wh.save_bars(
        "SBIN",
        interval="5minute",
        df=_create_synthetic_bars(2, start_dt=datetime(2024, 10, 1, 10, 0)),
    )

    newest = max(dataset.glob("part-*.parquet"), key=wh._parse_seq)
    assert wh._parse_seq(newest) > future_gen
    assert len(wh.load_bars("SBIN", "5minute")) == 5


def test_capture_offpeak_selects_recent_expiries_and_atm_contracts_5m(tmp_path, monkeypatch):
    """Expired capture must pick most-recent expiries & near-ATM options at 5minute (no deep-tail 1m stalls)."""
    from unittest.mock import MagicMock, patch

    wh = HistoricalWarehouse(base_dir=tmp_path)
    # Seed local 5minute spot anchor ~80,020 for SENSEX
    dates = [datetime(2026, 12, 4, 15, 0) + timedelta(minutes=5 * i) for i in range(6)]
    spot_df = pd.DataFrame(
        {
            "open": [80000.0] * 6,
            "high": [80050.0] * 6,
            "low": [79980.0] * 6,
            "close": [80000.0, 80010.0, 80005.0, 80015.0, 80018.0, 80020.0],
            "volume": [1000] * 6,
        },
        index=pd.DatetimeIndex(dates),
    )
    wh.save_bars("SENSEX", interval="5minute", df=spot_df)

    exp_calls: list[tuple[str, str, str]] = []

    class _FakeFyersBroker:
        _is_mock = False

        def get_history(self, *args, **kwargs):
            return []

        def get_expired_expiries(self, und):
            # Intentionally return unsorted older-first dates
            return ["2026-06-11", "2026-06-18", "2026-11-26", "2026-12-03"]

        def get_expired_fno_contracts(self, und, exp_str):
            return [
                "BSE:SENSEX2661166500CE",
                "BSE:SENSEX2661166500PE",
                "BSE:SENSEX26DEC80000CE",
                "BSE:SENSEX26DEC80000PE",
                "BSE:SENSEX26DEC92000CE",
            ]

        def get_expired_fno_history(self, symbol, *, exchange, interval, from_date, to_date):
            exp_calls.append((symbol, exchange, interval))
            return [
                {
                    "date": datetime(2026, 12, 3, 15, 25),
                    "open": 120.0,
                    "high": 125.0,
                    "low": 118.0,
                    "close": 122.0,
                    "volume": 500,
                }
            ]

    monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
    monkeypatch.setattr("brokers.session.get_data_broker", lambda: _FakeFyersBroker())
    cb = MagicMock()
    cb.is_tripped.return_value = False
    monkeypatch.setattr("market.fyers_circuit_breaker.get_fyers_circuit_breaker", lambda: cb)
    with patch("storage.market_lake.get_market_lake") as mock_lake_fn:
        mock_lake = MagicMock()
        mock_lake_fn.return_value = mock_lake
        res = wh.capture_offpeak_seconds_and_expired(
            symbols=["SENSEX"],
            seconds_interval="30S",
            expired_underlyings=["SENSEX"],
        )

    assert res["status"] == "OK"
    assert res["expired_contracts_checked"] == 2
    assert res["expired_bars_saved"] == 4
    assert all(
        sym in ("BSE:SENSEX26DEC80000CE", "BSE:SENSEX26DEC80000PE") for sym, _, _ in exp_calls
    )
    assert all(ex == "BFO" and iv == "5minute" for _, ex, iv in exp_calls)
    assert mock_lake.upsert_bars.call_count == 0
    assert mock_lake.upsert_expired_fno_history.call_count == 4
    for call in mock_lake.upsert_expired_fno_history.call_args_list:
        assert call.kwargs["underlying"] == "SENSEX"
        assert call.kwargs["exchange"] == "BFO"
        assert call.kwargs["strike"] == 80000.0
        assert call.kwargs["option_type"] in ("CE", "PE")
        assert call.kwargs["expiry_date"] in ("2026-12-03", "2026-11-26")


def test_market_lake_blocks_ohlcv_only_upsert_into_fno_history(tmp_path):
    """upsert_bars/upsert_bars_batch must refuse dataset='fno_history' to preserve option schema."""
    import pandas as pd
    import pytest

    from storage.market_lake import DuckDBMarketLake

    lake = DuckDBMarketLake(base_dir=tmp_path / "lake")
    df = pd.DataFrame(
        {
            "ts": [datetime(2026, 12, 3, 9, 15)],
            "symbol": ["BSE:SENSEX26DEC80000CE"],
            "open": [100.0],
            "high": [105.0],
            "low": [95.0],
            "close": [102.0],
            "volume": [10.0],
        }
    )
    with pytest.raises(ValueError, match="upsert_expired_fno_history"):
        lake.upsert_bars(df, symbol="BSE:SENSEX26DEC80000CE", dataset="fno_history")
    with pytest.raises(ValueError, match="upsert_expired_fno_history"):
        lake.upsert_bars_batch(df, exchange="BFO", instrument="OPT", dataset="fno_history")


def test_capture_offpeak_skips_already_archived_expired_contracts(tmp_path, monkeypatch):
    """Expired F&O contracts already archived through expiry (>=10 5m bars) must not re-fetch on subsequent cycles."""
    from unittest.mock import MagicMock, patch

    wh = HistoricalWarehouse(base_dir=tmp_path / "warehouse")
    exp_calls = []

    class _FakeFyersBroker:
        _is_mock = False

        def get_history(self, *args, **kwargs):
            return []

        def get_expired_expiries(self, und):
            return ["2026-11-26"]

        def get_expired_fno_contracts(self, und, exp_str):
            return ["NSE:BANKNIFTY26NOV64200CE", "NSE:BANKNIFTY26NOV64200PE"]

        def get_expired_fno_history(self, symbol, *, exchange, interval, from_date, to_date):
            exp_calls.append(symbol)
            return [
                {
                    "date": datetime(2026, 11, 26, 9, 15) + timedelta(minutes=5 * i),
                    "open": 200.0 + i,
                    "high": 205.0 + i,
                    "low": 195.0 + i,
                    "close": 202.0 + i,
                    "volume": 1000 + i,
                }
                for i in range(12)
            ]

    monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
    monkeypatch.setattr("brokers.session.get_data_broker", lambda: _FakeFyersBroker())
    cb = MagicMock()
    cb.is_tripped.return_value = False
    monkeypatch.setattr("market.fyers_circuit_breaker.get_fyers_circuit_breaker", lambda: cb)

    with patch("storage.market_lake.get_market_lake"):
        res_first = wh.capture_offpeak_seconds_and_expired(
            symbols=["BANKNIFTY"],
            seconds_interval="30S",
            expired_underlyings=["BANKNIFTY"],
        )
        assert res_first["expired_bars_saved"] == 24
        assert len(exp_calls) == 2

        exp_calls.clear()
        res_second = wh.capture_offpeak_seconds_and_expired(
            symbols=["BANKNIFTY"],
            seconds_interval="30S",
            expired_underlyings=["BANKNIFTY"],
        )
        assert res_second["status"] == "OK"
        assert res_second["expired_bars_saved"] == 0
        assert exp_calls == []
