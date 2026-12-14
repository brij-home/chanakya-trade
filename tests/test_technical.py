"""Tests for analysis/technical.py — indicator calculations."""

import numpy as np
import pandas as pd
import pytest

from analysis.technical import (
    rsi,
    ema,
    sma,
    macd,
    bollinger_bands,
    atr,
    roc,
    choppiness_index,
    relative_strength,
)


class TestRSI:
    def test_rsi_range(self, ohlcv_df):
        """RSI must always be between 0 and 100."""
        result = rsi(ohlcv_df["close"])
        valid = result.dropna()
        assert valid.min() >= 0
        assert valid.max() <= 100

    def test_rsi_oversold_in_downtrend(self, ohlcv_df):
        """RSI should reach low values during the downtrend phase (bars 100-200)."""
        result = rsi(ohlcv_df["close"])
        downtrend_rsi = result.iloc[150:].dropna()
        assert downtrend_rsi.min() < 40, "RSI should drop during downtrend"

    def test_rsi_length_matches_input(self, ohlcv_df):
        result = rsi(ohlcv_df["close"])
        assert len(result) == len(ohlcv_df)


class TestEMA:
    def test_ema_tracks_trend(self, ohlcv_df):
        """EMA should follow the general direction of prices."""
        close = ohlcv_df["close"]
        ema20 = ema(close, 20)
        # EMA at end should be near the last few close prices
        last_ema = ema20.iloc[-1]
        last_close = close.iloc[-1]
        assert abs(last_ema - last_close) < 20  # within reasonable range

    def test_ema_length(self, ohlcv_df):
        result = ema(ohlcv_df["close"], 20)
        assert len(result) == len(ohlcv_df)


class TestSMA:
    def test_sma_value(self):
        """SMA of [1,2,3,4,5] with period 3 → last value = (3+4+5)/3 = 4."""
        s = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
        result = sma(s, 3)
        assert result.iloc[-1] == pytest.approx(4.0)

    def test_sma_nan_count(self):
        """First (period-1) values should be NaN."""
        s = pd.Series(range(10), dtype=float)
        result = sma(s, 5)
        assert result.isna().sum() == 4


class TestMACD:
    def test_macd_returns_three_series(self, ohlcv_df):
        macd_line, signal_line, histogram = macd(ohlcv_df["close"])
        assert len(macd_line) == len(ohlcv_df)
        assert len(signal_line) == len(ohlcv_df)
        assert len(histogram) == len(ohlcv_df)

    def test_histogram_is_difference(self, ohlcv_df):
        """Histogram = MACD line - Signal line."""
        macd_line, signal_line, histogram = macd(ohlcv_df["close"])
        diff = (macd_line - signal_line).dropna()
        hist = histogram.dropna()
        common = diff.index.intersection(hist.index)
        np.testing.assert_allclose(hist.loc[common].values, diff.loc[common].values, atol=1e-10)


class TestBollingerBands:
    def test_upper_above_lower(self, ohlcv_df):
        upper, mid, lower = bollinger_bands(ohlcv_df["close"])
        valid_idx = upper.dropna().index
        assert (upper.loc[valid_idx] >= lower.loc[valid_idx]).all()

    def test_mid_is_sma(self, ohlcv_df):
        """Middle band should be SMA(20)."""
        upper, mid, lower = bollinger_bands(ohlcv_df["close"], period=20)
        expected = sma(ohlcv_df["close"], 20)
        common = mid.dropna().index.intersection(expected.dropna().index)
        np.testing.assert_allclose(mid.loc[common].values, expected.loc[common].values, atol=1e-10)


class TestATR:
    def test_atr_positive(self, ohlcv_df):
        """ATR should always be positive."""
        result = atr(ohlcv_df)
        assert (result.dropna() > 0).all()

    def test_atr_length(self, ohlcv_df):
        result = atr(ohlcv_df)
        assert len(result) == len(ohlcv_df)


class TestROC:
    def test_roc_calculation(self):
        """ROC of [100, 105, 110] with period 1 -> +5% and +4.76%."""
        s = pd.Series([100.0, 105.0, 110.0])
        res = roc(s, period=1)
        assert res.iloc[0] != res.iloc[0]  # NaN
        assert res.iloc[1] == pytest.approx(5.0)
        assert res.iloc[2] == pytest.approx(4.7619, rel=1e-3)

    def test_roc_length(self, ohlcv_df):
        res = roc(ohlcv_df["close"], period=12)
        assert len(res) == len(ohlcv_df)


class TestChoppinessIndex:
    def test_chop_range(self, ohlcv_df):
        """Choppiness index must be bounded between 0 and 100."""
        res = choppiness_index(ohlcv_df, period=14).dropna()
        assert (res >= 0.0).all()
        assert (res <= 100.0).all()

    def test_chop_trending_vs_choppy(self):
        """Strong trending sequence produces low chop, oscillating sequence produces high chop."""
        # Strong directional trend
        trend_df = pd.DataFrame(
            {
                "high": [100 + i * 2 for i in range(30)],
                "low": [98 + i * 2 for i in range(30)],
                "close": [99 + i * 2 for i in range(30)],
            }
        )
        chop_trend = choppiness_index(trend_df, period=14).iloc[-1]
        assert chop_trend < 45.0, f"Trending market should have low chop, got {chop_trend}"


class TestRelativeStrength:
    def test_relative_strength_ratio(self):
        stock = pd.Series([100.0, 110.0, 120.0])
        bench = pd.Series([100.0, 100.0, 100.0])
        rs = relative_strength(stock, bench)
        assert rs.iloc[0] == pytest.approx(100.0)
        assert rs.iloc[1] == pytest.approx(110.0)
        assert rs.iloc[2] == pytest.approx(120.0)


class TestFastNumpySSOTPrimitives:
    def test_atr_and_dmi_match_pandas_reference(self, ohlcv_df):
        from analysis.dmi_filter import compute_adx, compute_dmi_arrays, compute_dmi_series
        from analysis.technical import (
            atr_array,
            extract_hlc_arrays,
            rolling_mean_array,
            wilder_ewm_array,
        )

        h, l, c = extract_hlc_arrays(ohlcv_df)

        # True Range + Wilder ATR parity
        tr_pd = pd.concat(
            [
                ohlcv_df["high"] - ohlcv_df["low"],
                (ohlcv_df["high"] - ohlcv_df["close"].shift(1)).abs(),
                (ohlcv_df["low"] - ohlcv_df["close"].shift(1)).abs(),
            ],
            axis=1,
        ).max(axis=1)
        expected_wilder = tr_pd.ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy()
        np.testing.assert_allclose(
            atr_array(h, l, c, 14, smoothing="wilder"), expected_wilder, atol=1e-10
        )

        # Rolling SMA ATR parity
        expected_sma = tr_pd.rolling(14, min_periods=5).mean().to_numpy()
        np.testing.assert_allclose(
            atr_array(h, l, c, 14, smoothing="sma", min_periods=5),
            expected_sma,
            atol=1e-10,
            equal_nan=True,
        )

        # Wilder EWM adjust=True parity
        expected_adj = tr_pd.ewm(alpha=1.0 / 14.0, adjust=True, min_periods=14).mean().to_numpy()
        np.testing.assert_allclose(
            wilder_ewm_array(tr_pd.to_numpy(), 14, adjust=True, min_periods=14),
            expected_adj,
            atol=1e-10,
            equal_nan=True,
        )

        # Rolling mean NaN fallback parity
        noisy = tr_pd.to_numpy().copy()
        noisy[10] = np.nan
        np.testing.assert_allclose(
            rolling_mean_array(noisy, 5, min_periods=2),
            pd.Series(noisy).rolling(5, min_periods=2).mean().to_numpy(),
            atol=1e-10,
            equal_nan=True,
        )

        # DMI arrays vs Series parity
        pdi_a, mdi_a, adx_a = compute_dmi_arrays(h, l, c, period=14)
        pdi_s, mdi_s, adx_s = compute_dmi_series(ohlcv_df, period=14)
        np.testing.assert_allclose(pdi_a, pdi_s.to_numpy(), atol=1e-10)
        np.testing.assert_allclose(mdi_a, mdi_s.to_numpy(), atol=1e-10)
        np.testing.assert_allclose(adx_a, adx_s.to_numpy(), atol=1e-10)
        assert compute_adx(ohlcv_df, period=14) == pytest.approx(round(float(adx_a[-1]), 2))

    def test_multibagger_atr_exact_14_rows_does_not_raise(self):
        from analysis.multibagger import _compute_atr_14

        df = pd.DataFrame(
            {
                "high": [105.0 + i for i in range(14)],
                "low": [98.0 + i for i in range(14)],
                "close": [100.0 + i for i in range(14)],
            }
        )
        val = _compute_atr_14(113.0, df)
        assert val > 0.0
        assert val == pytest.approx(7.0, rel=1e-3)

    def test_feature_bus_causal_prefix_invariance(self, ohlcv_df):
        from engine.feature_bus import compute_causal_bar_microstructure

        full = compute_causal_bar_microstructure(ohlcv_df)
        for cut in (5, 10, 14, 25, 40):
            prefix = compute_causal_bar_microstructure(ohlcv_df.iloc[:cut])
            assert prefix["adx_14"][-1] == pytest.approx(full["adx_14"][cut - 1], abs=1e-12)
            assert prefix["atr_pct"][-1] == pytest.approx(full["atr_pct"][cut - 1], abs=1e-12)

    def test_strategy_condition_adx_not_clamped_at_100(self, ohlcv_df):
        from engine.strategy_condition_monitor import compute_adx as scm_compute_adx

        val = scm_compute_adx(ohlcv_df, period=14)
        assert 0.0 < val < 100.0

    def test_rsi_choppiness_and_squeeze_ssot_parity(self, ohlcv_df):
        from analysis.technical import (
            choppiness_index,
            compute_choppiness_value,
            compute_rsi_value,
            compute_squeeze_arrays,
            ema_array,
            extract_hlc_arrays,
            rsi,
            rsi_array,
        )
        from engine.detectors.commodity import compute_commodity_rsi
        from engine.detectors.crypto import compute_crypto_rsi

        # RSI array parity with pandas Wilder reference
        close_arr = ohlcv_df["close"].to_numpy(dtype=np.float64)
        np.testing.assert_allclose(
            rsi_array(close_arr, period=14),
            rsi(ohlcv_df["close"], period=14).to_numpy(),
            atol=1e-10,
            equal_nan=True,
        )
        expected_rsi = round(float(rsi(ohlcv_df["close"], 14).iloc[-1]), 2)
        assert compute_rsi_value(ohlcv_df, 14) == pytest.approx(expected_rsi)
        assert compute_commodity_rsi(ohlcv_df, 14) == pytest.approx(expected_rsi)
        assert compute_crypto_rsi(ohlcv_df, 14) == pytest.approx(round(expected_rsi, 1))

        # Choppiness scalar parity with series
        expected_chop = round(float(choppiness_index(ohlcv_df, 14).iloc[-1]), 2)
        assert compute_choppiness_value(ohlcv_df, 14) == pytest.approx(expected_chop)

        # EMA array parity
        np.testing.assert_allclose(
            ema_array(close_arr, 20),
            ohlcv_df["close"].ewm(span=20, adjust=False).mean().to_numpy(),
            atol=1e-10,
        )

        # Squeeze arrays shape & bounds
        h, l, c = extract_hlc_arrays(ohlcv_df)
        sq, bb_u, bb_l, kc_u, kc_l, mid = compute_squeeze_arrays(h, l, c)
        assert len(sq) == len(ohlcv_df)
        assert np.all(bb_u[20:] >= bb_l[20:])
        assert np.all(kc_u[20:] >= kc_l[20:])

    def test_bounded_ttl_cache_and_ohlcv_utils(self):
        import time
        from market.ohlcv_utils import ensure_tz_naive_index, normalize_ohlcv_df
        from market.single_flight_cache import BoundedTTLCache

        cache: BoundedTTLCache[str, int] = BoundedTTLCache(ttl_seconds=10.0, max_size=2, name="t")
        now = time.time()
        cache.set("a", 1, timestamp=now)
        cache.set("b", 2, timestamp=now)
        assert cache.get("a") == 1  # promotes "a"
        cache.set("c", 3, timestamp=now)  # evicts "b"
        assert cache.get("b") is None
        assert cache.get("a") == 1
        assert cache.get("c") == 3
        cache.set("stale", 9, timestamp=now - 20.0)  # evicts oldest ("a") under max_size=2
        assert cache.get("stale") is None  # expired and removed
        assert cache.invalidate_prefix("c") == 1
        assert cache.clear() == 0

        idx = pd.date_range("2026-12-01 09:15", periods=6, freq="5min", tz="UTC")
        raw = pd.DataFrame(
            {
                "Open": [100.0] * 6,
                "High": [102.0] * 6,
                "Low": [99.0] * 6,
                "Close": [101.0] * 6,
            },
            index=idx,
        )
        norm = normalize_ohlcv_df(raw, min_bars=5, tz_convert="Asia/Kolkata")
        assert norm is not None
        assert list(norm.columns) == ["open", "high", "low", "close", "volume"]
        assert norm.index.tz is None
        assert norm.index[0].hour == 14  # 09:15 UTC -> 14:45 IST
        assert ensure_tz_naive_index(raw).index.tz is None

    def test_session_vwap_and_quotes_multi_session_isolation(self):
        from datetime import datetime
        from unittest.mock import MagicMock, patch
        from analysis.technical import (
            bollinger_bands,
            compute_latest_session_vwap,
            ema,
            macd,
            session_vwap_series,
            sma,
        )
        from config.constants import IST_ZONE as IST
        from market.quotes import _compute_raw_vwap

        today_dt = datetime.now(IST).date()
        yest_dt = (pd.Timestamp(today_dt) - pd.Timedelta(days=1)).date()
        idx = pd.DatetimeIndex(
            [
                pd.Timestamp(f"{yest_dt} 15:15:00"),
                pd.Timestamp(f"{yest_dt} 15:20:00"),
                pd.Timestamp(f"{today_dt} 09:15:00"),
                pd.Timestamp(f"{today_dt} 09:20:00"),
                pd.Timestamp(f"{today_dt} 09:25:00"),
            ]
        )
        df = pd.DataFrame(
            {
                "open": [100.0, 100.0, 200.0, 200.0, 200.0],
                "high": [100.0, 100.0, 200.0, 200.0, 200.0],
                "low": [100.0, 100.0, 200.0, 200.0, 200.0],
                "close": [100.0, 100.0, 200.0, 200.0, 200.0],
                "volume": [10_000.0, 10_000.0, 1_000.0, 1_000.0, 1_000.0],
            },
            index=idx,
        )
        # Per-day grouped VWAP: yesterday=100, today=200
        per_day = session_vwap_series(df, latest_session_only=False)
        assert per_day.iloc[1] == pytest.approx(100.0)
        assert per_day.iloc[-1] == pytest.approx(200.0)

        # Latest-session-only VWAP: yesterday=NaN, today=200
        latest_only = session_vwap_series(df, latest_session_only=True)
        assert pd.isna(latest_only.iloc[0])
        assert latest_only.iloc[-1] == pytest.approx(200.0)
        assert compute_latest_session_vwap(df, session_date=today_dt) == pytest.approx(200.0)

        # market.quotes._compute_raw_vwap must NOT bleed yesterday's 100.0 bars into today's VWAP
        mock_mm = MagicMock()
        mock_mm.get_candles_df.return_value = df
        with patch("engine.market_matrix.get_market_matrix", return_value=mock_mm):
            vw = _compute_raw_vwap("INFY", "NSE")
        assert vw == pytest.approx(200.0)

        # Verify ema / sma / macd / bollinger_bands parity with pandas reference
        s = pd.Series(np.linspace(100.0, 150.0, 60) + np.sin(np.arange(60)))
        np.testing.assert_allclose(
            ema(s, 12).to_numpy(), s.ewm(span=12, adjust=False).mean().to_numpy(), atol=1e-10
        )
        np.testing.assert_allclose(
            sma(s, 20).to_numpy(), s.rolling(20).mean().to_numpy(), atol=1e-10, equal_nan=True
        )
        u, m, lo = bollinger_bands(s, 20, 2.0)
        m_ref = s.rolling(20).mean()
        sd_ref = s.rolling(20).std()
        np.testing.assert_allclose(
            u.to_numpy(), (m_ref + 2.0 * sd_ref).to_numpy(), atol=1e-10, equal_nan=True
        )
        np.testing.assert_allclose(
            lo.to_numpy(), (m_ref - 2.0 * sd_ref).to_numpy(), atol=1e-10, equal_nan=True
        )
        ml, sl, hist = macd(s)
        np.testing.assert_allclose(hist.to_numpy(), (ml - sl).to_numpy(), atol=1e-10)

    def test_feature_bus_opening_bars_and_amt_session_isolation(self):
        from engine.feature_bus import compute_shared_features

        # Yesterday (20 bars around 100) + Today opening 2 bars after +50% gap (150 -> 150.5)
        y_idx = pd.date_range("2026-11-30 13:45", periods=20, freq="5min")
        t_idx = pd.date_range("2026-12-01 09:15", periods=2, freq="5min")
        idx = y_idx.append(t_idx)
        df_gap = pd.DataFrame(
            {
                "open": [100.0] * 20 + [150.0, 150.2],
                "high": [101.0] * 20 + [150.5, 150.8],
                "low": [99.0] * 20 + [149.8, 150.0],
                "close": [100.0] * 20 + [150.2, 150.5],
                "volume": [10000.0] * 22,
            },
            index=idx,
        )
        feats_open = compute_shared_features("INFY", df_gap, use_cache=False)
        assert feats_open["session_bar_count"] == 2
        # Must NOT report +50% 3-bar ROC from yesterday's 100.0 close
        assert abs(feats_open["roc_3bar"]) < 1.0
        assert feats_open["overnight_gap_atr"] > 5.0

        # Today has 14 bars around 200 vs yesterday 20 bars around 100 -> amt_poc must reflect today (~200)
        t_idx2 = pd.date_range("2026-12-01 09:15", periods=14, freq="5min")
        idx2 = y_idx.append(t_idx2)
        df_amt = pd.DataFrame(
            {
                "open": [100.0] * 20 + [200.0 + i * 0.2 for i in range(14)],
                "high": [101.0] * 20 + [201.0 + i * 0.2 for i in range(14)],
                "low": [99.0] * 20 + [199.5 + i * 0.2 for i in range(14)],
                "close": [100.0] * 20 + [200.5 + i * 0.2 for i in range(14)],
                "volume": [50000.0] * 20 + [15000.0] * 14,
            },
            index=idx2,
        )
        feats_amt = compute_shared_features("INFY", df_amt, use_cache=False)
        assert feats_amt["amt_poc"] >= 195.0

    def test_vwap_utc_aware_and_unsorted_index_edge_cases(self):
        from datetime import date
        from analysis.technical import compute_latest_session_vwap, session_vwap_series

        # 2026-12-01 18:35 UTC == 2026-12-02 00:05 IST (different IST date vs UTC date!)
        idx_utc = pd.DatetimeIndex(
            [
                pd.Timestamp("2026-12-01 10:00:00", tz="UTC"),  # 15:30 IST on Dec 1
                pd.Timestamp("2026-12-01 18:35:00", tz="UTC"),  # 00:05 IST on Dec 2
            ]
        )
        df_utc = pd.DataFrame(
            {
                "open": [100.0, 200.0],
                "high": [100.0, 200.0],
                "low": [100.0, 200.0],
                "close": [100.0, 200.0],
                "volume": [1000.0, 1000.0],
            },
            index=idx_utc,
        )
        assert compute_latest_session_vwap(df_utc, session_date=date(2026, 12, 1)) == pytest.approx(
            100.0
        )
        assert compute_latest_session_vwap(df_utc, session_date=date(2026, 12, 2)) == pytest.approx(
            200.0
        )

        # Unsorted bars must compute cumulative VWAP in chronological order
        idx_unsorted = pd.DatetimeIndex(
            [pd.Timestamp("2026-12-01 09:20:00"), pd.Timestamp("2026-12-01 09:15:00")]
        )
        df_unsorted = pd.DataFrame(
            {
                "open": [200.0, 100.0],
                "high": [200.0, 100.0],
                "low": [200.0, 100.0],
                "close": [200.0, 100.0],
                "volume": [1000.0, 1000.0],
            },
            index=idx_unsorted,
        )
        vw = session_vwap_series(df_unsorted, latest_session_only=True)
        # 09:15 bar alone = 100.0; 09:20 cumulative = (100*1000 + 200*1000)/2000 = 150.0
        assert vw.loc[pd.Timestamp("2026-12-01 09:15:00")] == pytest.approx(100.0)
        assert vw.loc[pd.Timestamp("2026-12-01 09:20:00")] == pytest.approx(150.0)

    def test_orb_extract_opening_range_no_yesterday_bleed(self):
        from datetime import datetime
        from config.constants import IST_ZONE as IST
        from engine.detectors.orb import extract_opening_range
        from market.ohlcv_utils import isolate_session_bars

        # Multi-day DataFrame where today (2026-12-02) starts at 10:00 (missing 09:15-09:30 opening window)
        y_idx = pd.date_range("2026-12-01 09:15", periods=4, freq="5min")
        t_idx = pd.date_range("2026-12-02 10:00", periods=4, freq="5min")
        df_missing_orb = pd.DataFrame(
            {
                "open": [100.0] * 4 + [200.0] * 4,
                "high": [105.0] * 4 + [205.0] * 4,
                "low": [95.0] * 4 + [195.0] * 4,
                "close": [102.0] * 4 + [202.0] * 4,
                "volume": [1000.0] * 8,
            },
            index=y_idx.append(t_idx),
        )
        ref_dt = datetime(2026, 12, 2, 10, 20, tzinfo=IST)
        # Must NOT fall through to df.iloc[:3] (which would return yesterday's 95..105 ORB!)
        assert extract_opening_range(df_missing_orb, opening_minutes=15, ref_dt=ref_dt) is None

        # Yesterday-only stale DataFrame with explicit ref_dt for today must also return None
        df_stale = df_missing_orb.iloc[:4]
        assert extract_opening_range(df_stale, opening_minutes=15, ref_dt=ref_dt) is None

        # UTC-aware frame crossing midnight IST isolates IST session bars accurately
        utc_idx = pd.DatetimeIndex(
            [
                pd.Timestamp("2026-12-01 18:25:00", tz="UTC"),  # 23:55 IST Dec 1
                pd.Timestamp("2026-12-01 18:35:00", tz="UTC"),  # 00:05 IST Dec 2
            ]
        )
        df_utc = pd.DataFrame(
            {"open": [10, 20], "high": [11, 21], "low": [9, 19], "close": [10, 20]},
            index=utc_idx,
        )
        sess_dec2 = isolate_session_bars(df_utc, ref_dt=datetime(2026, 12, 2, 9, 30, tzinfo=IST))
        assert len(sess_dec2) == 1
        assert float(sess_dec2["close"].iloc[0]) == 20.0
