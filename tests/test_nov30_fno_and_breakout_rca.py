"""Regression tests for Nov 30, 2026 F&O universe completeness, ORB/Spark latency, and blowoff guards."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from analysis.universe import THEMATIC_PRESETS
from config.constants import IST
from config.market_universes import FNO_EQUITY_SYMBOLS
from engine.auto_alert_engine import AutoAlertEngine
from engine.detectors.intraday_spark import detect_intraday_mover_sparks
from engine.detectors.liquidity_inversion import detect_liquidity_inversion
from engine.detectors.opening_drive import detect_opening_drive
from engine.detectors.orb import detect_opening_range_breakout
from market.instruments import get_fno_lot_size, is_derivative_eligible


def _daily_levels_stub(symbol: str, *, h: float, l: float, c: float, tc: float, bc: float):
    p = round((h + l + c) / 3.0, 2)
    return SimpleNamespace(
        symbol=symbol,
        prev_high=h,
        prev_low=l,
        prev_close=c,
        prev_open=l,
        cpr={
            "tc": tc,
            "pivot": p,
            "bc": bc,
            "top": max(tc, bc),
            "bottom": min(tc, bc),
            "width_pct": round(abs(tc - bc) / p * 100.0, 2),
            "is_narrow": False,
            "is_wide": False,
        },
        camarilla={
            "h3": round(c + (h - l) * 0.275, 2),
            "h4": round(c + (h - l) * 0.55, 2),
            "h5": round(c + (h - l) * 1.10, 2),
            "l3": round(c - (h - l) * 0.275, 2),
            "l4": round(c - (h - l) * 0.55, 2),
            "l5": round(c - (h - l) * 1.10, 2),
        },
        pdh=h,
        pdl=l,
        pdc=c,
    )


def test_syrma_and_dec2026_fno_additions_and_lot_revisions():
    """Verify SYRMA and Oct/Nov 2026 NSE F&O additions, lot revisions, and exclusions are synchronized."""
    as_of_dec1 = date(2026, 12, 1)
    added = {
        "ACUTAAS": 150,
        "APARINDS": 50,
        "COROMANDEL": 300,
        "CUB": 2325,
        "DATAPATTNS": 125,
        "KARURVYSYA": 1550,
        "NAVINFLUOR": 75,
        "SYRMA": 325,
    }
    eng = AutoAlertEngine()
    watched = set(eng.watched_equities)
    fno_preset = set(THEMATIC_PRESETS["fno_universe"]["symbols"])

    for sym, lot in added.items():
        assert is_derivative_eligible(sym, as_of=as_of_dec1) is True, sym
        assert get_fno_lot_size(sym) == lot, sym
        assert sym in FNO_EQUITY_SYMBOLS, sym
        assert sym in fno_preset, sym
        assert sym in watched, sym

    revised = {
        "ABCAPITAL": 1550,
        "AUBANK": 500,
        "CUMMINSIND": 100,
        "LAURUSLABS": 425,
        "OFSS": 50,
        "SOLARINDS": 25,
        "TECHM": 1200,
        "ZYDUSLIFE": 450,
    }
    for sym, lot in revised.items():
        assert get_fno_lot_size(sym) == lot, sym

    assert is_derivative_eligible("BAJAJHLDNG", as_of=as_of_dec1) is False
    assert is_derivative_eligible("IEX", as_of=as_of_dec1) is False
    assert is_derivative_eligible("IREDA", as_of=as_of_dec1) is False


def test_bharatforg_fresh_orb_breakout_captured_and_stale_chase_blocked():
    """Fresh high-RVOL ORB breakout candle (1804 > 1802.4 chase) stages LIMIT_ON_PULLBACK; stale chases stay blocked."""
    idx = pd.to_datetime(
        [
            "2026-11-30 09:15:00",
            "2026-11-30 09:20:00",
            "2026-11-30 09:25:00",
            "2026-11-30 09:30:00",
            "2026-11-30 09:35:00",
        ]
    )
    df_fresh = pd.DataFrame(
        {
            "open": [1794.0, 1787.8, 1787.3, 1786.1, 1788.7],
            "high": [1796.0, 1788.9, 1789.9, 1790.9, 1805.0],
            "low": [1777.7, 1782.6, 1784.2, 1786.0, 1787.7],
            "close": [1787.5, 1787.8, 1787.0, 1789.0, 1804.0],
            "volume": [66417.0, 10487.0, 14628.0, 25086.0, 60528.0],
        },
        index=idx,
    )
    dl = _daily_levels_stub("BHARATFORG", h=1785.8, l=1735.8, c=1771.0, tc=1767.6, bc=1760.8)
    with (
        patch("engine.daily_levels.get_daily_levels", return_value=dl),
        patch("engine.position_sizer.get_lot_size", return_value=1),
    ):
        alert = detect_opening_range_breakout(
            "BHARATFORG",
            df_fresh,
            ltp=1804.0,
            vwap=1792.0,
            rvol=2.08,
            ref_time=datetime(2026, 11, 30, 9, 40, 5, tzinfo=IST),
        )
    assert alert is not None
    assert alert.alert_type == "ORB_BREAKOUT"
    assert alert.direction == "BULLISH"
    assert alert.entry_type == "LIMIT_ON_PULLBACK"
    assert alert.no_chase_boundary >= 1804.0

    # Stale multi-bar extended ORB (prior post-09:30 bars already closed above 1796) MUST stay blocked
    idx_stale = pd.to_datetime(
        [
            "2026-11-30 09:15:00",
            "2026-11-30 09:20:00",
            "2026-11-30 09:25:00",
            "2026-11-30 09:30:00",
            "2026-11-30 09:35:00",
            "2026-11-30 09:40:00",
        ]
    )
    df_stale = pd.DataFrame(
        {
            "open": [1794.0, 1787.8, 1787.3, 1786.1, 1788.7, 1803.0],
            "high": [1796.0, 1788.9, 1789.9, 1790.9, 1805.0, 1806.0],
            "low": [1777.7, 1782.6, 1784.2, 1786.0, 1787.7, 1801.0],
            "close": [1787.5, 1787.8, 1787.0, 1797.5, 1804.0, 1804.0],
            "volume": [66417.0, 10487.0, 14628.0, 25086.0, 60528.0, 52000.0],
        },
        index=idx_stale,
    )
    with (
        patch("engine.daily_levels.get_daily_levels", return_value=dl),
        patch("engine.position_sizer.get_lot_size", return_value=1),
    ):
        stale_alert = detect_opening_range_breakout(
            "BHARATFORG",
            df_stale,
            ltp=1804.0,
            vwap=1792.0,
            rvol=2.08,
            ref_time=datetime(2026, 11, 30, 9, 45, 5, tzinfo=IST),
        )
    assert stale_alert is None

    # Symmetric BEARISH fresh ORB breakdown past 0.35*range fires cleanly
    df_bear = pd.DataFrame(
        {
            "open": [1780.0, 1787.0, 1788.0, 1786.0, 1784.0],
            "high": [1796.0, 1791.0, 1790.0, 1789.0, 1785.0],
            "low": [1777.7, 1782.0, 1783.0, 1780.0, 1768.5],
            "close": [1788.0, 1787.5, 1787.0, 1785.0, 1770.0],
            "volume": [60000.0, 12000.0, 14000.0, 20000.0, 58000.0],
        },
        index=idx,
    )
    dl_bear = _daily_levels_stub("BHARATFORG", h=1810.0, l=1785.0, c=1798.0, tc=1802.0, bc=1794.0)
    with (
        patch("engine.daily_levels.get_daily_levels", return_value=dl_bear),
        patch("engine.position_sizer.get_lot_size", return_value=1),
    ):
        bear_alert = detect_opening_range_breakout(
            "BHARATFORG",
            df_bear,
            ltp=1770.0,
            vwap=1782.0,
            rvol=2.1,
            ref_time=datetime(2026, 11, 30, 9, 40, 5, tzinfo=IST),
        )
    assert bear_alert is not None
    assert bear_alert.alert_type == "ORB_BREAKDOWN"
    assert bear_alert.direction == "BEARISH"
    assert bear_alert.entry_type == "LIMIT_ON_PULLBACK"


def test_intraday_spark_0930_0944_uses_bar_volume_surge_and_symmetry(monkeypatch):
    """09:30-09:44 IntradaySpark captures 2.0x+ 5m bar-volume ignition despite low cumulative TOD-RVOL."""
    monkeypatch.setenv("ENFORCE_SESSION_TIME_GATES", "1")
    idx = pd.to_datetime(
        [
            "2026-11-30 09:15:00",
            "2026-11-30 09:20:00",
            "2026-11-30 09:25:00",
            "2026-11-30 09:30:00",
            "2026-11-30 09:35:00",
        ]
    )
    df_surge = pd.DataFrame(
        {
            "open": [1794.0, 1787.8, 1787.3, 1786.1, 1788.7],
            "high": [1796.0, 1788.9, 1789.9, 1790.9, 1805.0],
            "low": [1777.7, 1782.6, 1784.2, 1786.0, 1787.7],
            "close": [1787.5, 1787.8, 1787.0, 1789.0, 1804.0],
            "volume": [66417.0, 10487.0, 14628.0, 25086.0, 60528.0],
        },
        index=idx,
    )
    dl = _daily_levels_stub("BHARATFORG", h=1785.8, l=1735.8, c=1771.0, tc=1767.6, bc=1760.8)
    q_bull = SimpleNamespace(
        last_price=1804.0, ltp=1804.0, change_pct=1.86, volume=177146, vwap=1792.0, open=1794.0
    )
    q_nifty = SimpleNamespace(last_price=25857.0, ltp=25857.0, change_pct=0.97, vwap=25810.0)

    with (
        patch("engine.auto_alert_engine.datetime") as mdt,
        patch("engine.detectors.intraday_spark.get_cached_avg_volume_20", return_value=1_387_864.0),
        patch(
            "market.quotes.get_quote",
            return_value={"NSE:BHARATFORG": q_bull, "NSE:NIFTY 50": q_nifty},
        ),
        patch("market.history.get_ohlcv", return_value=df_surge),
        patch("engine.daily_levels.get_daily_levels", return_value=dl),
        patch("engine.trade_plan.calculate_trade_plan", return_value=None),
        patch("analysis.sector_rotation.get_stock_tailwind", return_value=None),
        patch(
            "engine.market_regime_gate.evaluate_index_tide_gate",
            return_value=SimpleNamespace(is_vetoed=False, veto_reason=None),
        ),
        patch("market.order_book.get_depth_book", return_value=None),
    ):
        mdt.now.return_value = datetime(2026, 11, 30, 9, 40, 5, tzinfo=IST)
        alerts = detect_intraday_mover_sparks(universe=["BHARATFORG"])
    assert len(alerts) == 1
    assert alerts[0].alert_type == "INTRADAY_BREAKOUT_SPARK"

    # Symmetric BEARISH spark with low TOD-RVOL (0.78x) and 2.08x bar surge
    dl_bear = _daily_levels_stub("BHARATFORG", h=1820.0, l=1780.0, c=1810.0, tc=1806.0, bc=1800.0)
    q_bear = SimpleNamespace(
        last_price=1776.0, ltp=1776.0, change_pct=-1.88, volume=177146, vwap=1788.0, open=1794.0
    )
    q_nifty_bear = SimpleNamespace(last_price=25400.0, ltp=25400.0, change_pct=-0.80, vwap=25500.0)
    with (
        patch("engine.auto_alert_engine.datetime") as mdt,
        patch("engine.detectors.intraday_spark.get_cached_avg_volume_20", return_value=1_387_864.0),
        patch(
            "market.quotes.get_quote",
            return_value={"NSE:BHARATFORG": q_bear, "NSE:NIFTY 50": q_nifty_bear},
        ),
        patch("market.history.get_ohlcv", return_value=df_surge),
        patch("engine.daily_levels.get_daily_levels", return_value=dl_bear),
        patch("engine.trade_plan.calculate_trade_plan", return_value=None),
        patch("analysis.sector_rotation.get_stock_tailwind", return_value=None),
        patch(
            "engine.market_regime_gate.evaluate_index_tide_gate",
            return_value=SimpleNamespace(is_vetoed=False, veto_reason=None),
        ),
        patch("market.order_book.get_depth_book", return_value=None),
    ):
        mdt.now.return_value = datetime(2026, 11, 30, 9, 40, 5, tzinfo=IST)
        bear_alerts = detect_intraday_mover_sparks(universe=["BHARATFORG"])
    assert len(bear_alerts) == 1
    assert bear_alerts[0].alert_type == "INTRADAY_BREAKDOWN_SPARK"


def test_scheduler_promotes_fresh_orb_break_into_surge_set():
    """Quiet-open ORB breakouts (+1.86%) are promoted to surge_set on quote check without waiting for batch rotation."""
    eng = AutoAlertEngine()
    eng._watched_indices = []
    eng._override_watched_equities = True
    eng._watched_equities = [f"STK{i}" for i in range(60)] + ["BHARATFORG"]
    today_slug = "20261130"
    eng._cached_orb_levels["NSE:BHARATFORG"] = (today_slug, 1796.0, 1777.7, 18.3, 1786.85)
    quotes = {
        "NSE:BHARATFORG": SimpleNamespace(
            last_price=1804.0, ltp=1804.0, change_pct=1.86, open=1794.0, high=1805.0, low=1777.7
        )
    }
    with patch("engine.auto_alert_engine.datetime") as mdt:
        mdt.now.return_value = datetime(2026, 11, 30, 9, 40, 5, tzinfo=IST)
        selected = eng._get_prioritized_targets(
            max_targets=15, quotes_map=quotes, stagger_rotate=True, cycle_index=0
        )
    assert "BHARATFORG" in selected
    assert "BHARATFORG" in eng._prioritized_surge_set_cache


def test_enrin_opening_blowoff_blocked_in_liquidity_inversion_and_opening_drive():
    """Early +5%+ climax blowoffs (ENRIN 09:29 top tick and Bar-0/1 parabolic exhaustions) are rejected symmetrically."""
    idx = pd.to_datetime(["2026-11-30 09:15:00", "2026-11-30 09:20:00", "2026-11-30 09:25:00"])
    df_enrin = pd.DataFrame(
        {
            "open": [3186.6, 3303.1, 3337.9],
            "high": [3319.0, 3345.5, 3354.8],
            "low": [3180.0, 3303.1, 3322.3],
            "close": [3303.9, 3338.4, 3348.0],
            "volume": [316836.0, 247927.0, 188344.0],
        },
        index=idx,
    )
    # 09:29:11 top tick (+7.91%) must be rejected by LiquidityInversion
    assert (
        detect_liquidity_inversion(
            symbol="ENRIN",
            df=df_enrin,
            ltp=3347.4,
            vwap=3310.0,
            change_pct=7.91,
            rvol=1.2,
            now_dt=datetime(2026, 11, 30, 9, 29, 11, tzinfo=IST),
        )
        is None
    )
    # Symmetric bearish early crash blowoff (-6.5%) must also be rejected
    assert (
        detect_liquidity_inversion(
            symbol="ENRIN",
            df=df_enrin,
            ltp=2900.0,
            vwap=2940.0,
            change_pct=-6.50,
            rvol=1.4,
            now_dt=datetime(2026, 11, 30, 9, 29, 11, tzinfo=IST),
        )
        is None
    )
    # Normal +2.8% pullback within VWAP bounds still succeeds
    normal = detect_liquidity_inversion(
        symbol="KALYANKJIL",
        df=pd.DataFrame(
            {
                "open": [535.0, 538.0, 539.0],
                "high": [539.0, 542.0, 541.5],
                "low": [534.5, 537.0, 538.5],
                "close": [538.0, 539.5, 541.0],
                "volume": [100000.0, 150000.0, 180000.0],
            },
            index=idx,
        ),
        ltp=541.0,
        vwap=537.0,
        change_pct=2.85,
        rvol=2.2,
        failed_sweep_type="BEARISH_UPTHRUST",
        now_dt=datetime(2026, 11, 30, 9, 30, 0, tzinfo=IST),
    )
    assert normal is not None and normal.direction == "BULLISH"

    # OpeningDrive rejects >= 5% opening climax exhaustions (even if wick = 0%)
    df_blowoff = pd.DataFrame(
        {
            "open": [3240.0],
            "high": [3310.0],
            "low": [3240.0],
            "close": [3305.0],
            "volume": [316836.0],
        },
        index=pd.to_datetime(["2026-11-30 09:15:00"]),
    )
    assert (
        detect_opening_drive(
            "ENRIN",
            df_blowoff,
            ltp=3305.0,
            ref_time=datetime(2026, 11, 30, 9, 19, 0, tzinfo=IST),
            prev_close=3102.0,
        )
        is None
    )
