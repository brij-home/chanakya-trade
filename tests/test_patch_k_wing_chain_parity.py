"""Patch K regression tests: far-OTM wing LIVE_CHAIN BBO parity, BisectDepthBook OR fallback, strict floors, and monthly DTE trace suppression."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from config.constants import IST
from engine.defined_risk_spreads import (
    DefinedRiskSpread,
    SpreadLeg,
    _is_clean_l2_book,
    verify_spread_l2_quotes,
)
from engine.detection_context import DetectionContext
from engine.detectors.defined_risk_neutral import detect_defined_risk_neutral
from engine.detectors.initial_balance import detect_initial_balance_setups
from engine.gg4_trace import reset_gg4_trace_cache
from engine.shadow_evaluator import shadow_candidate_evaluator
from engine.telemetry import clear_telemetry, get_recent_events
from market.order_book import clear_depth_books, get_depth_book


def _make_daily_prior(end_date: str = "2026-12-14", close_px: float = 25900.0) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=30)
    rng = np.random.default_rng(11)
    rets = rng.normal(0.0, 0.004, len(dates))
    closes = close_px * np.cumprod(1.0 + rets)
    closes[-1] = close_px
    return pd.DataFrame(
        {
            "open": closes * 0.998,
            "high": closes * 1.005,
            "low": closes * 0.995,
            "close": closes,
            "volume": 100_000.0,
        },
        index=dates,
    )


def _make_ib_outside_pd_5m(day: str = "2026-12-15", base: float = 25940.0) -> pd.DataFrame:
    ts = pd.date_range(f"{day} 09:15", f"{day} 10:25", freq="5min", tz=IST)
    rows = [
        {
            "open": base,
            "high": base + 20.0,
            "low": base - 25.0,
            "close": base + 5.0,
            "volume": 20_000.0,
        }
        for _ in ts
    ]
    return pd.DataFrame(rows, index=ts)


def _make_s2_ib_pullback_df(day: str = "2026-12-15", *, base: float = 25900.0) -> pd.DataFrame:
    ts = pd.date_range(f"{day} 09:15", f"{day} 12:35", freq="5min", tz=IST)
    rows = []
    for i, t in enumerate(ts):
        if i < 12:
            o, h, l, c = (
                base - 20.0,
                base + 20.0 if i == 5 else base,
                base - 50.0 if i == 2 else base - 35.0,
                base - 10.0,
            )
        elif i < len(ts) - 1:
            b = base + 30.0 + (i - 12) * 3.0
            o, h, l, c = b, b + 6.0, b - 4.0, b + 4.0
        else:
            o, h, l, c = base + 80.0, base + 105.0, base + 40.0, base + 100.0
        rows.append(
            {"timestamp": t, "open": o, "high": h, "low": l, "close": c, "volume": 15_000.0}
        )
    return pd.DataFrame(rows)


def _empty_tbt_depth(_sym: str) -> dict:
    return {"status": "UNAVAILABLE", "bids": [], "asks": []}


def test_is_clean_l2_book_rejects_zero_crossed_and_equal_bbo():
    assert _is_clean_l2_book(0.0, 5.0, 5.0) is False
    assert _is_clean_l2_book(5.0, 5.0, 5.0) is False
    assert _is_clean_l2_book(5.2, 5.0, 5.0) is False
    assert _is_clean_l2_book(4.8, 5.2, 5.0) is True
    assert _is_clean_l2_book(9.0, 11.5, 10.0) is False  # width 2.5 > max(2.0, 1.23)


def test_s4_0dte_condor_approves_007d_wings_via_live_chain_bbo_without_tbt():
    reset_gg4_trace_cache()
    clear_depth_books()
    df_5m = _make_ib_outside_pd_5m("2026-12-15", base=25940.0)
    df_daily = _make_daily_prior("2026-12-14", close_px=25960.0)
    df_daily.iloc[-1, df_daily.columns.get_loc("high")] = (
        25950.0  # IB high 25960 > PDH -> S4 active
    )
    df_daily.iloc[-1, df_daily.columns.get_loc("low")] = 25880.0

    # 0.075d buy wings backed by /options-chain-v3 BBO (`bid`/`ask` attrs, >= ₹4.0, tight spread), zero TBT depth
    chain = [
        SimpleNamespace(
            symbol="NSE:NIFTY26D1525700PE",
            underlying="NIFTY",
            strike=25700.0,
            expiry="2026-12-15",
            option_type="PE",
            last_price=6.4,
            bid=6.2,
            ask=6.6,
            delta=-0.075,
            gamma=0.0002,
            oi=600_000,
            iv=22.0,
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26D1525850PE",
            underlying="NIFTY",
            strike=25850.0,
            expiry="2026-12-15",
            option_type="PE",
            last_price=28.0,
            bid=27.8,
            ask=28.2,
            delta=-0.20,
            gamma=0.0004,
            oi=900_000,
            iv=22.0,
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26D1526050CE",
            underlying="NIFTY",
            strike=26050.0,
            expiry="2026-12-15",
            option_type="CE",
            last_price=29.0,
            bid=28.8,
            ask=29.2,
            delta=0.20,
            gamma=0.0004,
            oi=950_000,
            iv=22.0,
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26D1526200CE",
            underlying="NIFTY",
            strike=26200.0,
            expiry="2026-12-15",
            option_type="CE",
            last_price=6.1,
            bid=5.9,
            ask=6.3,
            delta=0.075,
            gamma=0.0002,
            oi=650_000,
            iv=22.0,
        ),
    ]
    ctx = DetectionContext(
        symbol="NFO:NIFTY",
        canonical_symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        ltp=25945.0,
        prev_close=25960.0,
        candles_5m=df_5m,
        candles_15m=df_5m,
        candles_daily=df_daily,
        option_chain=chain,
        vix=14.2,
        timestamp=datetime(2026, 12, 15, 10, 27, tzinfo=IST),
    )
    with patch(
        "market.fyers_tbt_manager.fyers_tbt_manager.get_depth", side_effect=_empty_tbt_depth
    ):
        alert = detect_defined_risk_neutral(ctx, ref_time=ctx.timestamp, trinity_only=True)
    assert alert is not None
    assert alert.metrics["golden_goose_sleeve"] == "S4_0DTE_CONDOR_COMB"
    assert alert.metrics["hedged_spread"]["pricing_provenance"] == "LIVE_CHAIN"
    assert alert.metrics["hedged_spread"]["buy_wings_l2_clean"] is True


def test_s2_pm_pb_cr_approves_008d_wing_via_live_chain_bbo_without_tbt():
    reset_gg4_trace_cache()
    clear_depth_books()
    df_5m = _make_s2_ib_pullback_df("2026-12-15", base=25900.0)
    df_daily = _make_daily_prior("2026-12-14", close_px=25860.0)
    spot = 26000.0
    chain = [
        SimpleNamespace(
            symbol="NSE:NIFTY26D1525900PE",
            underlying="NIFTY",
            strike=25900.0,
            expiry="2026-12-15",
            option_type="PE",
            last_price=36.0,
            bid=35.6,
            ask=36.4,
            delta=-0.22,
            iv=24.0,
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26D1525800PE",
            underlying="NIFTY",
            strike=25800.0,
            expiry="2026-12-15",
            option_type="PE",
            last_price=7.2,
            bid=6.9,
            ask=7.4,
            delta=-0.08,
            iv=24.0,
        ),
    ]
    with patch(
        "market.fyers_tbt_manager.fyers_tbt_manager.get_depth", side_effect=_empty_tbt_depth
    ):
        alerts = detect_initial_balance_setups(
            symbol="NIFTY",
            spot=spot,
            df_5m=df_5m,
            chain=chain,
            ref_time=datetime(2026, 12, 15, 12, 35, tzinfo=IST),
            df_daily=df_daily,
        )
    s2 = [a for a in alerts if (a.metrics or {}).get("golden_goose_sleeve") == "S2_PM_PB_CR"]
    assert len(s2) == 1
    assert s2[0].actionable_plan["hedged_spread"]["pricing_provenance"] == "LIVE_CHAIN"
    assert s2[0].actionable_plan["hedged_spread"]["buy_wings_l2_clean"] is True


def test_wing_validation_or_bisect_depth_book_and_strict_rejections():
    clear_depth_books()
    # 1. Clean BisectDepthBook passes even if chain record has missing bid/ask
    book = get_depth_book("NSE:NIFTY26D1525700PE")
    book.update_level("BID", 6.1, 500)
    book.update_level("ASK", 6.5, 500)
    spread = DefinedRiskSpread(
        strategy_name="BULL_PUT_SPREAD",
        underlying="NIFTY",
        spot_price=25900.0,
        lot_size=65,
        legs=[
            SpreadLeg(
                "NSE:NIFTY26D1525850PE", "PE", 25850.0, "SELL", 28.0, 65, 195, 0, "2026-12-15"
            ),
            SpreadLeg("NSE:NIFTY26D1525700PE", "PE", 25700.0, "BUY", 6.3, 65, 195, 0, "2026-12-15"),
        ],
        net_debit_or_credit=-4231.5,
        max_profit=4231.5,
        max_loss=25018.5,
        risk_reward_ratio=0.17,
        breakeven_points=[25828.3],
        capital_required=25018.5,
        sentiment="BULLISH",
        thesis="Test BisectDepthBook OR fallback",
    )
    chain_partial = [
        SimpleNamespace(
            symbol="NSE:NIFTY26D1525850PE",
            strike=25850.0,
            option_type="PE",
            expiry="2026-12-15",
            last_price=28.0,
            bid=27.8,
            ask=28.2,
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26D1525700PE",
            strike=25700.0,
            option_type="PE",
            expiry="2026-12-15",
            last_price=6.3,
            bid=None,
            ask=None,
        ),
    ]
    with patch(
        "market.fyers_tbt_manager.fyers_tbt_manager.get_depth", side_effect=_empty_tbt_depth
    ):
        ok_b, reason_b = verify_spread_l2_quotes(spread, chain_partial, legs_filter="ALL")
    assert ok_b is True and reason_b == "OK"
    clear_depth_books()

    # 2. Strict rejections: < ₹4.0 leg, ask <= bid, and wide spread
    lt4_spread = DefinedRiskSpread(
        **{
            **spread.__dict__,
            "legs": [
                spread.legs[0],
                SpreadLeg(
                    "NSE:NIFTY26D1525700PE", "PE", 25700.0, "BUY", 3.8, 65, 195, 0, "2026-12-15"
                ),
            ],
        }
    )
    lt4_chain = [
        chain_partial[0],
        SimpleNamespace(
            symbol="NSE:NIFTY26D1525700PE",
            strike=25700.0,
            option_type="PE",
            expiry="2026-12-15",
            last_price=3.8,
            bid=3.7,
            ask=3.9,
        ),
    ]
    ok_lt4, reason_lt4 = verify_spread_l2_quotes(lt4_spread, lt4_chain, legs_filter="ALL")
    assert ok_lt4 is False and "ILLIQUID_WING_LT_4" in reason_lt4

    eq_bbo_chain = [
        chain_partial[0],
        SimpleNamespace(
            symbol="NSE:NIFTY26D1525700PE",
            strike=25700.0,
            option_type="PE",
            expiry="2026-12-15",
            last_price=6.3,
            bid=6.3,
            ask=6.3,
        ),
    ]
    ok_eq, reason_eq = verify_spread_l2_quotes(spread, eq_bbo_chain, legs_filter="ALL")
    assert ok_eq is False and "UNCLEAN_BID_ASK" in reason_eq

    wide_chain = [
        chain_partial[0],
        SimpleNamespace(
            symbol="NSE:NIFTY26D1525700PE",
            strike=25700.0,
            option_type="PE",
            expiry="2026-12-15",
            last_price=10.0,
            bid=8.5,
            ask=11.0,
        ),
    ]
    ok_w, reason_w = verify_spread_l2_quotes(spread, wide_chain, legs_filter="ALL")
    assert ok_w is False and "UNCLEAN_BID_ASK" in reason_w


def test_s2_silences_monthly_dte_gt_5_trace_noise_but_keeps_dte_le_5(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "dte_trace"))
    reset_gg4_trace_cache()
    clear_telemetry()
    with shadow_candidate_evaluator._lock:
        shadow_candidate_evaluator._candidates.clear()
        shadow_candidate_evaluator._seen_episodes.clear()

    df_5m = _make_s2_ib_pullback_df("2026-12-15", base=64000.0)
    df_daily = _make_daily_prior("2026-12-14", close_px=63950.0)
    # Monthly BANKNIFTY expiry -> trading DTE = 9 (> 5) must NOT emit GG4_DECISION_TRACE
    bn_chain = [
        SimpleNamespace(
            symbol="NFO:BANKNIFTY26DEC64000PE",
            underlying="BANKNIFTY",
            strike=64000.0,
            expiry="2026-12-29",
            option_type="PE",
            last_price=320.0,
            bid=319.0,
            ask=321.0,
            iv=16.0,
        )
    ]
    res_bn = detect_initial_balance_setups(
        symbol="BANKNIFTY",
        spot=64100.0,
        df_5m=df_5m,
        chain=bn_chain,
        ref_time=datetime(2026, 12, 15, 12, 35, tzinfo=IST),
        df_daily=df_daily,
    )
    assert [
        a for a in res_bn if (a.metrics or {}).get("golden_goose_sleeve") == "S2_PM_PB_CR"
    ] == []
    traces_after_bn = [
        e for e in get_recent_events(limit=50) if e.get("event_type") == "GG4_DECISION_TRACE"
    ]
    assert traces_after_bn == []

    # Weekly NIFTY at trading DTE = 1 (<= 5) MUST still emit TRADING_DTE_EXCLUDED:1
    df_n = _make_s2_ib_pullback_df("2026-12-14", base=25900.0)
    n_chain = [
        SimpleNamespace(
            symbol="NFO:NIFTY26D1525900PE",
            underlying="NIFTY",
            strike=25900.0,
            expiry="2026-12-15",
            option_type="PE",
            last_price=85.0,
            bid=84.5,
            ask=85.5,
            iv=20.0,
        )
    ]
    detect_initial_balance_setups(
        symbol="NIFTY",
        spot=26000.0,
        df_5m=df_n,
        chain=n_chain,
        ref_time=datetime(2026, 12, 14, 12, 35, tzinfo=IST),
        df_daily=_make_daily_prior("2026-12-11", close_px=25860.0),
    )
    traces_after_n = [
        e for e in get_recent_events(limit=50) if e.get("event_type") == "GG4_DECISION_TRACE"
    ]
    assert len(traces_after_n) == 1
    assert traces_after_n[0]["details"]["skip_reason"] == "TRADING_DTE_EXCLUDED:1"
