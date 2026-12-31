"""
Regression tests for stale 5m intraday OHLCV propagation RCA (2026-12-07).

Covers:
  1. `market.ohlcv_utils.is_intraday_ohlcv_fresh` open/closed market checks.
  2. `market.history.get_ohlcv` skipping stale Tier 1 cache/SWR and Tier 2.9 MarketMatrix
     bars during open market hours so Tier 3 broker REST `/history` refreshes cleanly.
  3. `market.history.inject_live_tick` anchoring subsequent intraday bars to prior bar close
     rather than full-day OHLC envelope.
  4. `AutoAlertEngine._get_cached_index_ohlcv` and `scan_index_directional_setups` rejecting
     stale `MarketMatrix` / `ohlcv_map` 5m frames and forcing `_skip_swr=True` refresh.
  5. `MarketMatrix.trim_for_memory_pressure` preserving core index bars while evicting
     option contracts and stale symbols.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import threading
from unittest.mock import MagicMock

import pandas as pd

from config.constants import IST
from engine.market_matrix import MarketMatrix
from market.ohlcv_utils import is_intraday_ohlcv_fresh


def _make_5m_df(end_dt: datetime, bars: int = 8, base_price: float = 25750.0) -> pd.DataFrame:
    end_naive = end_dt.replace(tzinfo=None)
    idx = [end_naive - timedelta(minutes=5 * (bars - 1 - i)) for i in range(bars)]
    rows = [
        {
            "open": base_price + i,
            "high": base_price + i + 5.0,
            "low": base_price + i - 5.0,
            "close": base_price + i + 2.0,
            "volume": 10000.0,
        }
        for i in range(bars)
    ]
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx, name="date"))


def test_is_intraday_ohlcv_fresh_open_vs_closed(monkeypatch):
    now_ist = datetime(2026, 12, 7, 10, 48, 0, tzinfo=IST)
    stale_df = _make_5m_df(now_ist - timedelta(minutes=53), bars=6)
    fresh_df = _make_5m_df(now_ist - timedelta(minutes=3), bars=6)

    monkeypatch.setattr("market.calendar.is_market_open", lambda **kw: True)
    assert (
        is_intraday_ohlcv_fresh(stale_df, interval="5minute", exchange="NSE", ref_dt=now_ist)
        is False
    )
    assert (
        is_intraday_ohlcv_fresh(fresh_df, interval="5minute", exchange="NSE", ref_dt=now_ist)
        is True
    )

    monkeypatch.setattr("market.calendar.is_market_open", lambda **kw: False)
    assert (
        is_intraday_ohlcv_fresh(stale_df, interval="5minute", exchange="NSE", ref_dt=now_ist)
        is True
    )


def test_get_ohlcv_skips_stale_market_matrix_and_fetches_broker_rest(monkeypatch):
    from market import history as hist_mod

    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("DEPLOY_MODE", raising=False)

    hist_mod.clear_df_memory_cache()
    monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **kw: True)
    monkeypatch.setattr(
        "market.calendar.get_latest_trading_day", lambda *a, **kw: datetime(2026, 12, 7).date()
    )

    # Disable Parquet warehouse hits so Tier 2.9 -> Tier 3 transition is deterministic
    monkeypatch.setattr(
        "engine.historical_warehouse.historical_warehouse.has_bars", lambda *a, **kw: False
    )

    # Freeze clock to midday IST on the mocked trading day so late-night runs cannot roll dates.
    fixed_now = datetime(2026, 12, 7, 11, 30, 0, tzinfo=IST)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.replace(tzinfo=None) if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(hist_mod, "datetime", _FixedDateTime)
    now_naive = fixed_now.replace(tzinfo=None, second=0, microsecond=0)
    stale_mm_df = _make_5m_df(now_naive - timedelta(minutes=53), bars=8, base_price=25700.0)

    mm = MarketMatrix(buffer_capacity=100)
    mm.seed_historical_candles("NIFTY", "5m", stale_mm_df)
    monkeypatch.setattr("engine.market_matrix.get_market_matrix", lambda: mm)

    fresh_rows = [
        {
            "date": (now_naive - timedelta(minutes=5 * (3 - i))).strftime("%Y-%m-%d %H:%M:%S"),
            "open": 25730.0 + i,
            "high": 25740.0 + i,
            "low": 25725.0 + i,
            "close": 25735.0 + i,
            "volume": 5000.0,
        }
        for i in range(4)
    ]
    caller_tid = threading.get_ident()
    caller_calls: list[tuple] = []

    def _record_hist_call(*args, **kwargs):
        if threading.get_ident() == caller_tid:
            caller_calls.append((args, kwargs))
        return fresh_rows

    fake_broker = MagicMock()
    fake_broker._is_mock = False
    fake_broker.get_last_history_partial.return_value = False
    fake_broker.get_historical_data.side_effect = _record_hist_call

    monkeypatch.setattr("brokers.session.get_data_broker", lambda: fake_broker)
    monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
    monkeypatch.setattr("brokers.session.get_all_brokers", lambda: {"fyers": fake_broker})
    monkeypatch.setattr(
        "market.fyers_rate_gate.get_fyers_rate_gate",
        lambda: MagicMock(get_diagnostics=lambda: {"congestion_tier": "GREEN"}),
    )
    monkeypatch.setattr(
        "engine.historical_warehouse.historical_warehouse.save_bars", lambda *a, **kw: 4
    )
    monkeypatch.setattr("market.quotes.get_quote", lambda *a, **kw: {})

    df = hist_mod.get_ohlcv(
        "NIFTY", exchange="NSE", interval="5minute", days=2, include_live_candle=True
    )
    # Count only synchronous calls on the test thread so stray background SWR refreshes
    # from earlier xdist tests cannot flake the single-fetch assertion.
    assert len(caller_calls) == 1
    assert not df.empty
    latest_ts = df.index[-1].to_pydatetime()
    assert (now_naive - latest_ts).total_seconds() < 600.0


def test_inject_live_tick_anchors_new_intraday_bar_to_prior_close(monkeypatch):
    from brokers.base import Quote
    from market import history as hist_mod

    monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **kw: True)
    # Use a deterministic midday IST clock so midnight rollovers cannot split last_bar and now across dates.
    fixed_now = datetime(2026, 12, 23, 11, 10, 0, tzinfo=IST)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.replace(tzinfo=None) if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(hist_mod, "datetime", _FixedDateTime)
    now_ist = fixed_now.replace(tzinfo=None, second=0, microsecond=0)
    # Last completed bar was 10 minutes ago (same session)
    df = _make_5m_df(now_ist - timedelta(minutes=10), bars=4, base_price=25700.0)
    prior_close = float(df["close"].iloc[-1])

    q = Quote(
        symbol="NSE:NIFTY",
        last_price=25740.0,
        open=25900.0,  # Day open far away from current 5m range
        high=25950.0,  # Day high
        low=25600.0,  # Day low
        volume=100000,
    )
    monkeypatch.setattr("market.quotes.get_quote", lambda *a, **kw: {"NSE:NIFTY": q})

    out = hist_mod.inject_live_tick(df.copy(), symbol="NIFTY", exchange="NSE", interval="5minute")
    assert len(out) == len(df) + 1
    new_bar = out.iloc[-1]
    assert new_bar["open"] == prior_close
    assert new_bar["high"] == max(prior_close, 25740.0)
    assert new_bar["low"] == min(prior_close, 25740.0)
    assert new_bar["close"] == 25740.0


def test_scanner_bypasses_stale_ohlcv_map_and_forces_fresh_refresh(monkeypatch):
    from engine.auto_alert_engine import AutoAlertEngine
    from engine.pipeline.index_directional_scanner import scan_index_directional_setups

    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("DEPLOY_MODE", raising=False)
    monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **kw: True)
    monkeypatch.setattr(
        "engine.alert_preferences.alert_preferences.is_segment_allowed", lambda *a, **kw: True
    )

    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    eng._watched_indices = {"NIFTY"}
    eng._cached_index_ohlcv = {}
    import threading

    eng._cached_index_ohlcv_lock = threading.Lock()
    eng._index_put_scan_date = None
    eng._index_put_scan_counts = {}

    now_ist = datetime.now(IST).replace(hour=10, minute=48, second=0, microsecond=0)
    if not (9 <= now_ist.hour <= 15):
        now_ist = datetime(2026, 12, 7, 10, 48, 0, tzinfo=IST)
    stale_df = _make_5m_df(now_ist - timedelta(minutes=53), bars=6)
    fresh_df = _make_5m_df(now_ist - timedelta(minutes=2), bars=8)

    monkeypatch.setattr(
        "engine.auto_alert_engine.datetime",
        MagicMock(now=lambda tz=None: now_ist),
        raising=False,
    )
    monkeypatch.setattr(
        "engine.pipeline.index_directional_scanner.datetime",
        MagicMock(now=lambda tz=None: now_ist),
        raising=False,
    )
    monkeypatch.setattr(
        "engine.market_regime_gate.evaluate_market_regime",
        lambda: MagicMock(is_edgeless=False, is_locomotive_polarized=False),
    )
    monkeypatch.setattr(
        "engine.daily_levels.get_daily_levels",
        lambda sym: MagicMock(pdh=25850.0, pdl=25650.0, pwh=25900.0, pwl=25500.0, pdc=25720.0),
    )
    monkeypatch.setattr("market.options.get_options_chain", lambda sym: [MagicMock()])

    refresh_calls = []

    def _fake_cached_ohlcv(sym, interval="5minute", exchange="NSE", days=2, ttl=25.0):
        refresh_calls.append((sym, interval, exchange))
        return fresh_df

    eng._get_cached_index_ohlcv = _fake_cached_ohlcv
    eng._get_index_intraday_regime = lambda df, spot: "BEARISH"
    eng._resolve_index_exchange = lambda sym: "NSE"
    eng._extract_quote_val = lambda q, *keys: q.get(keys[0], 0.0) if isinstance(q, dict) else 0.0

    seen_ohlcv = []

    def _fake_put_detector(**kwargs):
        seen_ohlcv.append(kwargs["ohlcv_5m"])
        return []

    quotes_map = {
        "NSE:NIFTY": {
            "last_price": 25730.0,
            "vwap": 25750.0,
            "high": 25790.0,
            "low": 25710.0,
            "change_pct": -0.2,
        },
        "NIFTY": {
            "last_price": 25730.0,
            "vwap": 25750.0,
            "high": 25790.0,
            "low": 25710.0,
            "change_pct": -0.2,
        },
    }
    scan_index_directional_setups(
        eng,
        direction="BEARISH",
        quotes_map=quotes_map,
        chains_map={"NIFTY": [MagicMock()]},
        ohlcv_map={"NIFTY:5m": stale_df},
        target_symbols=["NIFTY"],
        now_dt=now_ist,
        put_detector=_fake_put_detector,
    )
    assert refresh_calls == [("NIFTY", "5minute", "NSE")]
    assert len(seen_ohlcv) == 1
    assert seen_ohlcv[0].index[-1] == fresh_df.index[-1]


def test_market_matrix_trim_preserves_active_indices_and_evicts_options(monkeypatch):
    # Use a deterministic midday IST timestamp so now_ts - 1200 stays within the same session date.
    fixed_ts = datetime(2026, 12, 23, 11, 0, 0, tzinfo=IST).timestamp()
    monkeypatch.setattr("engine.market_matrix.time.time", lambda: fixed_ts)

    mm = MarketMatrix(buffer_capacity=100)
    now_ts = fixed_ts
    # Active index & recently ticked equity
    mm.on_tick({"symbol": "NSE:NIFTY50-INDEX", "ltp": 25730.0, "timestamp": now_ts - 10})
    mm.on_tick({"symbol": "RELIANCE", "ltp": 1300.0, "volume": 1000, "timestamp": now_ts - 10})
    # Option contract & stale equity
    mm.on_tick(
        {"symbol": "NSE:NIFTY26DEC25700PE", "ltp": 120.0, "volume": 500, "timestamp": now_ts - 5}
    )
    mm.on_tick({"symbol": "OLDSTOCK", "ltp": 500.0, "volume": 100, "timestamp": now_ts - 1200})

    evicted = mm.trim_for_memory_pressure(stale_seconds=600.0)
    assert evicted == 2
    assert mm.get_ltp("NIFTY") == 25730.0
    assert len(mm.get_candles("NIFTY", timeframe="5m")) >= 1
    assert mm.get_ltp("RELIANCE") == 1300.0
    assert mm.get_ltp("NSE:NIFTY26DEC25700PE") is None
    assert mm.get_ltp("OLDSTOCK") is None
