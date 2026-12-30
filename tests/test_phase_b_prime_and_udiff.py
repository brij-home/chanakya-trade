"""Phase B verification tests: DuckDB backtester PIT wiring, Fyers Prime expired F&O ingestor, and NSE/BSE UDiFF sync."""

from __future__ import annotations

import io
import os
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from data.exchange_udiff_sync import (
    ExchangeUDiFFSync,
    bse_udiff_cm_url,
    bse_udiff_fo_url,
    nse_sec_bhavdata_url,
    nse_udiff_cm_url,
    nse_udiff_fo_url,
)
from data.fyers_expired_ingestor import (
    FyersExpiredIngestor,
    SlidingWindowRateLimiter,
    select_atm_band_contracts,
)
from storage.market_lake import DuckDBMarketLake


def _zip_bytes(filename: str, csv_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, csv_text.encode("utf-8"))
    return buf.getvalue()


# ── 1. Backtester DuckDB PIT & Official Close vs Settlement Separation ─────────


def test_backtesters_use_duckdb_lake_pit_and_preserve_settlement_columns(tmp_path: Path):
    from engine.backtest import Backtester, RSIStrategy
    from engine.backtest_vectorized import _fetch_ohlcv, run_vectorized_backtest

    lake = DuckDBMarketLake(base_dir=tmp_path / "lake")
    dates = pd.bdate_range("2026-10-01", "2026-12-10")
    close = np.linspace(24000.0, 25000.0, len(dates))
    exp_settle = np.full(len(dates), np.nan)
    # Expiry session on 2026-11-12 has distinct official_close vs expiry_settlement_price
    exp_idx = list(dates.strftime("%Y-%m-%d")).index("2026-11-12")
    official_close = close.copy()
    official_close[exp_idx] = 24555.0
    exp_settle[exp_idx] = 24563.85

    df = pd.DataFrame(
        {
            "ts": dates,
            "open": close - 20.0,
            "high": close + 30.0,
            "low": close - 35.0,
            "close": close,
            "volume": 100000.0,
            "official_close": official_close,
            "expiry_settlement_price": exp_settle,
        }
    )
    written = lake.upsert_bars(
        df, symbol="NIFTY", exchange="NSE", instrument="INDEX", interval="day"
    )
    assert written == len(dates)

    with (
        patch("storage.market_lake.get_market_lake", return_value=lake),
        patch(
            "market.history.get_ohlcv",
            side_effect=AssertionError("legacy get_ohlcv must not be called"),
        ),
        patch(
            "market.yfinance_provider.yf_get_ohlcv",
            side_effect=AssertionError("legacy yf_get_ohlcv must not be called"),
        ),
    ):
        bt = Backtester("NIFTY", exchange="NSE", period="1y", clock="2026-11-13")
        loaded = bt._load_data()
        assert loaded.index.max() <= pd.Timestamp("2026-11-13")
        assert "official_close" in loaded.columns
        assert "expiry_settlement_price" in loaded.columns

        exp_row = loaded.loc[pd.Timestamp("2026-11-12")]
        assert exp_row["official_close"] == pytest.approx(24555.0)
        assert exp_row["expiry_settlement_price"] == pytest.approx(24563.85)
        assert exp_row["official_close"] != exp_row["expiry_settlement_price"]

        # Non-expiry day settlement price remains NaN (NULL)
        non_exp_ts = pd.Timestamp("2026-11-11")
        assert pd.isna(loaded.loc[non_exp_ts, "expiry_settlement_price"])

        res_bt = bt.run(RSIStrategy())
        assert res_bt.end_date <= "2026-11-13"

        vec_df = _fetch_ohlcv("NIFTY", period="1y", exchange="NSE", as_of_ts="2026-11-13")
        assert vec_df.index.max() <= pd.Timestamp("2026-11-13")
        res_vec = run_vectorized_backtest(
            "NIFTY", strategy_name="rsi", period="1y", exchange="NSE", as_of_ts="2026-11-13"
        )
        assert res_vec.end_date <= "2026-11-13"


def test_duckdb_lake_multi_year_query_and_backtest_under_2s(tmp_path: Path):
    """Benchmark 20,000+ rows across 24 monthly Parquet partitions using dynamic RuntimeProfile."""
    from config.runtime_profile import RuntimeProfile
    from engine.backtest_vectorized import run_vectorized_backtest

    lake = DuckDBMarketLake(base_dir=tmp_path / "lake")
    prof = RuntimeProfile.detect(mode=lake.mode, data_root=lake.base_dir)
    con = lake._open_duckdb()
    try:
        mem_limit = str(con.execute("SELECT current_setting('memory_limit')").fetchone()[0]).lower()
        threads = int(con.execute("SELECT current_setting('threads')").fetchone()[0])
    finally:
        con.close()
    assert any(u in mem_limit for u in ("gib", "mib", "gb", "mb"))
    assert threads == prof.duckdb_threads

    dates = pd.bdate_range("2024-01-01", "2025-12-31")
    symbols = [f"SYM{i}" for i in range(40)]
    rows = []
    for sym in symbols:
        base_px = 100.0 + np.sin(np.arange(len(dates)) / 10.0) * 5.0
        rows.append(
            pd.DataFrame(
                {
                    "ts": dates,
                    "symbol": sym,
                    "open": base_px - 0.5,
                    "high": base_px + 1.0,
                    "low": base_px - 1.0,
                    "close": base_px,
                    "volume": 50000.0,
                }
            )
        )
    batch_df = pd.concat(rows, ignore_index=True)
    assert len(batch_df) >= 20000
    lake.upsert_bars_batch(batch_df, exchange="NSE", instrument="EQ", interval="day")

    t0 = time.perf_counter()
    with patch("storage.market_lake.get_market_lake", return_value=lake):
        out = lake.query_bars(
            symbol="SYM12",
            exchange="NSE",
            instrument="EQ",
            interval="day",
            as_of_ts="2025-10-31",
        )
        vec_res = run_vectorized_backtest(
            "SYM12", strategy_name="rsi", period="2y", exchange="NSE", as_of_ts="2025-10-31"
        )
    elapsed = time.perf_counter() - t0
    assert not out.empty
    assert vec_res.end_date <= "2025-10-31"
    # Strict 2.0s SLA standalone; allow 8-worker xdist CPU scheduling jitter.
    max_elapsed_s = 5.0 if os.environ.get("PYTEST_XDIST_WORKER") else 2.0
    assert elapsed < max_elapsed_s, (
        f"DuckDB query + vectorized backtest took {elapsed:.3f}s (>= {max_elapsed_s:.1f}s)"
    )


# ── 2. Fyers Prime Expired F&O Ingestor ───────────────────────────────────────


def test_fyers_expired_ingestor_3step_futures_guard_chunking_null_greeks_and_resume(
    tmp_path: Path,
):
    lake = DuckDBMarketLake(base_dir=tmp_path / "lake")
    manifest_path = tmp_path / "manifests" / "expired.json"

    strikes = [24000 + i * 100 for i in range(25)]  # 25 strikes around 25200 spot
    raw_contracts = [{"symbol": "NFO:NIFTY25NOVFUT", "option_type": "FUT", "strike": 0}]
    for s in strikes:
        raw_contracts.append({"symbol": f"NFO:NIFTY25NOV{s}CE", "option_type": "CE", "strike": s})
        raw_contracts.append({"symbol": f"NFO:NIFTY25NOV{s}PE", "option_type": "PE", "strike": s})

    # Check ATM +-10 selector narrows 25 strikes -> 21 strikes (42 options) + 1 FUT = 43
    from data.fyers_expired_ingestor import parse_contract_spec

    specs = [
        parse_contract_spec(c, underlying="NIFTY", expiry_date="2025-11-27") for c in raw_contracts
    ]
    selected = select_atm_band_contracts(
        [s for s in specs if s is not None],
        spot_price=25210.0,
        atm_band=10,
        include_futures=True,
    )
    selected_opt_strikes = sorted({s.strike for s in selected if s.is_option})
    assert len(selected_opt_strikes) == 21
    assert selected_opt_strikes[0] == 24200.0
    assert selected_opt_strikes[-1] == 26200.0

    # Minimal 3-contract mock broker to test Futures include_greeks=0, s='no_data', dynamic columns & NULLs
    calls: list[dict] = []
    # Epochs on expiry date 2025-11-27 15:10 & 15:20 IST (= 09:40 & 09:50 UTC)
    ep1 = int(datetime(2025, 11, 27, 9, 40, tzinfo=timezone.utc).timestamp())
    ep2 = int(datetime(2025, 11, 27, 9, 50, tzinfo=timezone.utc).timestamp())

    class FakeRawSDK:
        def fno_historical_data(self, payload: dict) -> dict:
            calls.append(dict(payload))
            sym = payload["symbol"]
            if sym.endswith("FUT"):
                assert payload["include_greeks"] == 0, "Futures must NEVER set include_greeks=1!"
                return {
                    "s": "ok",
                    "columns": [
                        "timestamp",
                        "open",
                        "high",
                        "low",
                        "close",
                        "volume",
                        "open_interest",
                    ],
                    "candles": [[ep1, 25210, 25220, 25205, 25215, 1000, 50000]],
                }
            if sym.endswith("25200PE"):
                return {"s": "no_data", "candles": []}
            # CE contract with reordered columns and explicit None delta on 2nd bar, missing theta/vega
            return {
                "s": "ok",
                "columns": [
                    "timestamp",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "delta",
                    "implied_volatility",
                    "open_interest",
                ],
                "candles": [
                    [ep1, 110.0, 115.0, 108.0, 112.0, 200, 0.52, 16.4, 80000],
                    [ep2, 112.0, 118.0, 111.0, 116.0, 300, None, 16.9, 82000],
                ],
            }

    fake_broker = MagicMock()
    fake_broker.get_expired_expiries.return_value = ["2025-11-27"]
    fake_broker.get_expired_fno_contracts.return_value = {
        "s": "ok",
        "data": {
            "spot_price": 25200.0,
            "contracts": [
                {"symbol": "NFO:NIFTY25NOVFUT", "option_type": "FUT", "strike": 0},
                {"symbol": "NFO:NIFTY25NOV25200CE", "option_type": "CE", "strike": 25200},
                {"symbol": "NFO:NIFTY25NOV25200PE", "option_type": "PE", "strike": 25200},
            ],
        },
    }
    fake_broker._get_fyers.return_value = FakeRawSDK()

    sleep_log: list[float] = []
    now_clock = {"t": 100.0}
    limiter = SlidingWindowRateLimiter(
        max_rps=8.0,
        clock=lambda: now_clock["t"],
        sleeper=lambda d: (sleep_log.append(d), now_clock.__setitem__("t", now_clock["t"] + d)),
    )

    ingestor = FyersExpiredIngestor(
        broker=fake_broker,
        lake=lake,
        manifest_path=manifest_path,
        rate_limiter=limiter,
        chunk_days=90,
    )

    expiries = ingestor.fetch_expiry_dates("NIFTY", from_date="2025-11-01", to_date="2025-11-30")
    assert expiries == ["2025-11-27"]

    report1 = ingestor.ingest_expiry("NIFTY", "2025-11-27", interval="5m", lookback_days=200)
    assert report1.contracts_fetched == 2  # FUT + 25200CE
    assert report1.contracts_empty == 1  # 25200PE s=="no_data"
    assert report1.contracts_failed == 0
    assert report1.rows_upserted == 3

    # 200-day lookback split into <= 100 day chunks per contract (3 contracts x 3 chunks = 9 history calls)
    assert len(calls) == 9
    for c in calls:
        d_from = datetime.strptime(c["range_from"], "%Y-%m-%d").date()
        d_to = datetime.strptime(c["range_to"], "%Y-%m-%d").date()
        assert (d_to - d_from).days + 1 <= 100

    # Verify rate limiter forced wait when > 8 calls fired in same monotonic second
    assert len(sleep_log) >= 1

    # Query lake and verify NULL preservation (never 0 or forward-filled) + VWAP settlement
    ce_df = lake.query_expired_fno_history(
        underlying="NIFTY", symbol="NFO:NIFTY25NOV25200CE", expiry_date="2025-11-27"
    )
    assert len(ce_df) == 2
    assert ce_df.iloc[0]["iv"] == pytest.approx(16.4)
    assert ce_df.iloc[0]["delta"] == pytest.approx(0.52)
    assert pd.isna(ce_df.iloc[1]["delta"])  # Must stay NULL, NEVER forward-filled to 0.52 or 0.0
    assert pd.isna(ce_df.iloc[0]["gamma"])
    assert pd.isna(ce_df.iloc[0]["theta"])
    assert pd.isna(ce_df.iloc[0]["vega"])
    # Settlement VWAP = (112*200 + 116*300)/500 = 114.4 vs official_close[1] = 116.0
    assert ce_df.iloc[1]["official_close"] == pytest.approx(116.0)
    assert ce_df.iloc[1]["expiry_settlement_price"] == pytest.approx(114.4)

    fut_df = lake.query_expired_fno_history(
        underlying="NIFTY", symbol="NFO:NIFTY25NOVFUT", expiry_date="2025-11-27"
    )
    assert len(fut_df) == 1
    assert pd.isna(fut_df.iloc[0]["iv"])

    # Checkpoint resume skips ALL already-completed & no_data contracts with 0 history calls
    calls.clear()
    report2 = ingestor.ingest_expiry(
        "NIFTY", "2025-11-27", interval="5m", lookback_days=200, resume=True
    )
    assert report2.contracts_skipped_resume == 3
    assert report2.contracts_fetched == 0
    assert len(calls) == 0


# ── 3. NSE & BSE UDiFF Bhavcopy Synchronizer + Archive Guard ──────────────────


def test_exchange_udiff_sync_nse_bse_join_and_holiday_archive_guard(tmp_path: Path):
    lake = DuckDBMarketLake(base_dir=tmp_path / "lake")
    td = "2026-12-03"

    nse_cm_csv = (
        " TradDt , BizDt , Sgmt , FinInstrmTp , ISIN , TckrSymb , SctySrs , "
        "OpnPric , HghPric , LwPric , ClsPric , PrvsClsgPric , TtlTradgVol , TtlTrfVal , TtlNbOfTxsExctd \n"
        " 2026-12-03 , 2026-12-03 , CM , STK , INE002A01018 , RELIANCE , EQ , "
        " 1280.00 , 1295.50 , 1275.00 , 1290.25 , 1281.00 , 5432100 , 7000000000 , 120000 \n"
        " 2026-12-03 , 2026-12-03 , CM , STK , INE009A01021 , INFY , EQ , "
        " 1850.00 , 1860.00 , 1840.00 , 1855.00 , 1845.00 , 2100000 , 3890000000 , 65000 \n"
    )
    sec_full_csv = (
        " SYMBOL , SERIES , DATE1 , PREV_CLOSE , OPEN_PRICE , HIGH_PRICE , LOW_PRICE , CLOSE_PRICE , DELIV_QTY , DELIV_PER \n"
        " RELIANCE , EQ , 03-Dec-2026 , 1281.00 , 1280.00 , 1295.50 , 1275.00 , 1290.25 , 2716050 , 50.00 \n"
        " INFY , EQ , 03-Dec-2026 , 1845.00 , 1850.00 , 1860.00 , 1840.00 , 1855.00 , - , NA \n"
    )
    nse_fo_csv = (
        "TradDt,TckrSymb,XpryDt,StrkPric,OptnTp,OpnPric,HghPric,LwPric,ClsPric,SttlmPric,TtlTradgVol,OpnIntrst\n"
        "2026-12-03,NIFTY,2026-12-03,25000,CE,140.0,155.0,120.0,132.5,134.85,950000,1200000\n"
        "2026-12-03,NIFTY,2026-12-10,-,FUT,25050.0,25120.0,25010.0,25085.0,25090.0,120000,450000\n"
    )
    bse_cm_csv = (
        "TradDt,TckrSymb,ISIN,SctySrs,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol,TtlTrfVal\n"
        "2026-12-03,SENSEX_ETF,INF001B01011,B,820.0,825.0,818.0,822.5,15000,12337500\n"
    )
    bse_fo_csv = (
        "TradDt,TckrSymb,XpryDt,StrkPric,OptnTp,OpnPric,HghPric,LwPric,ClsPric,SttlmPric,TtlTradgVol,OpnIntrst\n"
        "2026-12-03,SENSEX,2026-12-04,82000,PE,210.0,235.0,195.0,220.0,221.5,88000,95000\n"
    )

    from datetime import date

    d_obj = date(2026, 12, 3)
    payloads = {
        nse_udiff_cm_url(d_obj): _zip_bytes("BhavCopy_NSE_CM.csv", nse_cm_csv),
        nse_sec_bhavdata_url(d_obj): sec_full_csv.encode("utf-8"),
        nse_udiff_fo_url(d_obj): _zip_bytes("BhavCopy_NSE_FO.csv", nse_fo_csv),
        bse_udiff_cm_url(d_obj): bse_cm_csv.encode("utf-8"),
        bse_udiff_fo_url(d_obj): bse_fo_csv.encode("utf-8"),
        # Holiday / prior-day archive returned HTTP 200 when requesting 2026-12-04
        nse_udiff_cm_url(date(2026, 12, 4)): _zip_bytes("BhavCopy_NSE_CM.csv", nse_cm_csv),
        bse_udiff_cm_url(date(2026, 12, 4)): bse_cm_csv.encode("utf-8"),
    }

    sync = ExchangeUDiFFSync(
        lake=lake,
        downloader=lambda url, _hdrs: payloads[url],
    )
    reports = sync.sync_all(td)
    assert reports["nse_cm"].status == "OK"
    assert reports["nse_cm"].rows_written == 2
    assert reports["nse_cm"].delivery_joined_rows == 1  # INFY had 'NA' -> NaN safely
    assert reports["nse_fo"].status == "OK"
    assert reports["nse_fo"].rows_written == 2
    assert reports["bse_cm"].status == "OK"
    assert reports["bse_fo"].status == "OK"

    # Verify NSE CM delivery_pct & bars in DuckDB
    rel_bars = lake.query_bars(symbol="RELIANCE", exchange="NSE", instrument="EQ", interval="day")
    assert len(rel_bars) == 1
    assert rel_bars.iloc[0]["official_close"] == pytest.approx(1290.25)

    # Query NSE F&O expiry option bar: official_close (132.5) != expiry_settlement_price (134.85)
    nfo_opt = lake.query_bars(
        symbol="NIFTY_20261203_25000CE", exchange="NFO", instrument="OPT", interval="day"
    )
    assert len(nfo_opt) == 1
    assert nfo_opt.iloc[0]["official_close"] == pytest.approx(132.5)
    assert nfo_opt.iloc[0]["expiry_settlement_price"] == pytest.approx(134.85)

    # Non-expiring FUT row retains NaN expiry_settlement_price
    nfo_fut = lake.query_bars(
        symbol="NIFTY_20261210_FUT", exchange="NFO", instrument="FUT", interval="day"
    )
    assert len(nfo_fut) == 1
    assert pd.isna(nfo_fut.iloc[0]["expiry_settlement_price"])

    # Archive Guard: 2026-12-04 holiday duplicate HTTP-200 containing 2026-12-03 MUST be rejected
    stale_nse = sync.sync_nse_cm("2026-12-04")
    stale_bse = sync.sync_bse_cm("2026-12-04")
    assert stale_nse.status == "STALE_ARCHIVE_REJECTED"
    assert stale_nse.rows_written == 0
    assert stale_bse.status == "STALE_ARCHIVE_REJECTED"
    assert stale_bse.rows_written == 0
    assert lake.query_bars(symbol="RELIANCE", exchange="NSE", start_ts="2026-12-04").empty


# ── 4. Fyers Prime Native Live Batch Endpoint Routing ─────────────────────────


def test_fyers_prime_live_batch_routes_and_contracts():
    from market.quote_dispatcher import QuoteDispatcher

    disp = QuoteDispatcher(use_v2=True)
    max_syms, max_chars = disp._resolve_active_batch_limits()
    assert max_syms == 1000
    assert max_chars >= 100_000
    assert disp is not None

    from brokers.fyers import FyersAPI

    for attr in (
        "get_options_chain",
        "get_options_snapshot",
        "get_futures_chain",
        "get_screener_standard",
        "get_expired_expiries",
        "get_expired_fno_contracts",
        "get_expired_fno_history",
    ):
        assert callable(getattr(FyersAPI, attr, None))
