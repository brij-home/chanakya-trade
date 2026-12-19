"""
tests/test_entry_precision_and_timing_calibration.py
──────────────────────────────────────────────────────
Deterministic regression suite for the 5 Index Option Entry-Precision & Timing Upgrades:
  1. Zero-volume spot index (`volume == 0`) hydrates RAM front-month Futures flow for LIMIT_FVG_50.
  2. `refine_index_fractal_entry()` prefers fresh `1m` LTF bars + Delta-Gamma pullback translation.
  3. Extended impulses (`extension_atr > 0.45` with `>= 4%` option discount) stage `PRIMED`
     with `entry_type="LIMIT_ON_PULLBACK"` and `trigger_level = limit_opt_entry` symmetrically across CE/PE.
  4. Proximity watches compute Delta-Gamma translated spot-pivot triggers instead of static `1.025x` markup.
  5. `INDEX_MICRO_SCALP` anchors on L2 `best_ask`, enforces coherent `ATR x |Delta| x Spot` SL, and ranks
     weekly `[0.50, 0.65]` Delta contracts with tight bid-ask spreads first.
  6. `check_and_ignite_early_warnings()` enforces `1m` candle-close confirmation on breakout watches and
     never pre-ignites F&O options on `0.25%` bid-ask proximity ticks.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd

from engine.alert_model import AutoAlert
from engine.auto_alert_engine import AutoAlertEngine
from engine.detectors.index_call_setup import detect_index_call_setup
from engine.detectors.index_directional_core import (
    build_delta_translated_spot_trigger,
    refine_index_fractal_entry,
    score_index_option_contract_quality,
)
from engine.detectors.index_micro_scalp import detect_index_micro_scalp
from engine.detectors.index_put_setup import detect_index_put_setup
from engine.fractal_entry_coordinator import coordinate_fractal_entry

IST = ZoneInfo("Asia/Kolkata")


def _make_sweep_choch_impulse_bars(
    *,
    is_bull: bool = True,
    freq: str = "5min",
    periods: int = 12,
    zero_vol: bool = True,
    extended_last_bar: bool = True,
    start_time: str = "2026-12-03 10:00",
) -> pd.DataFrame:
    dates = pd.date_range(start_time, periods=periods, freq=freq)
    rows = []
    if is_bull:
        base = 25050.0
        for i in range(periods - 3):
            c = base - i * 3.0
            rows.append(
                {
                    "open": c + 2.0,
                    "high": c + 6.0,
                    "low": c - 4.0,
                    "close": c,
                    "volume": 0.0 if zero_vol else 15000.0,
                }
            )
        # Micro sweep below base low
        rows.append(
            {
                "open": 25025.0,
                "high": 25030.0,
                "low": 24985.0,
                "close": 25028.0,
                "volume": 0.0 if zero_vol else 22000.0,
            }
        )
        # Strong displacement bar (CHoCH + FVG displacement)
        close_last = 25135.0 if extended_last_bar else 25062.0
        open_last = 25035.0 if extended_last_bar else 25030.0
        rows.append(
            {
                "open": 25028.0,
                "high": 25042.0,
                "low": 25024.0,
                "close": open_last,
                "volume": 0.0 if zero_vol else 20000.0,
            }
        )
        rows.append(
            {
                "open": open_last,
                "high": close_last + 3.0,
                "low": open_last - 2.0,
                "close": close_last,
                "volume": 0.0 if zero_vol else 65000.0,
            }
        )
    else:
        base = 25100.0
        for i in range(periods - 3):
            c = base + i * 3.0
            rows.append(
                {
                    "open": c - 2.0,
                    "high": c + 4.0,
                    "low": c - 6.0,
                    "close": c,
                    "volume": 0.0 if zero_vol else 15000.0,
                }
            )
        # Bearish liquidity sweep above highs
        rows.append(
            {
                "open": 25120.0,
                "high": 25165.0,
                "low": 25115.0,
                "close": 25118.0,
                "volume": 0.0 if zero_vol else 22000.0,
            }
        )
        close_last = 25005.0 if extended_last_bar else 25085.0
        open_last = 25105.0 if extended_last_bar else 25112.0
        rows.append(
            {
                "open": 25118.0,
                "high": 25122.0,
                "low": 25102.0,
                "close": open_last,
                "volume": 0.0 if zero_vol else 20000.0,
            }
        )
        rows.append(
            {
                "open": open_last,
                "high": open_last + 2.0,
                "low": close_last - 3.0,
                "close": close_last,
                "volume": 0.0 if zero_vol else 65000.0,
            }
        )
    return pd.DataFrame(rows, index=dates)


def _mock_chain(spot: float, exp: str) -> list[SimpleNamespace]:
    chain = []
    for k in (spot - 100.0, spot - 50.0, spot, spot + 50.0, spot + 100.0):
        k_round = round(k / 50.0) * 50.0
        ce_ltp = max(25.0, round(max(0.0, spot - k_round) + 120.0, 1))
        pe_ltp = max(25.0, round(max(0.0, k_round - spot) + 120.0, 1))
        chain.append(
            SimpleNamespace(
                symbol=f"NFO:NIFTY26DEC{int(k_round)}CE",
                strike=k_round,
                option_type="CE",
                last_price=ce_ltp,
                bid=ce_ltp - 0.5,
                ask=ce_ltp + 0.5,
                volume=450000,
                oi=200000,
                oi_change=45000,
                pchange=14.0,
                expiry=exp,
                delta=0.56 if k_round <= spot else 0.44,
                gamma=0.0012,
                iv=13.5,
            )
        )
        chain.append(
            SimpleNamespace(
                symbol=f"NFO:NIFTY26DEC{int(k_round)}PE",
                strike=k_round,
                option_type="PE",
                last_price=pe_ltp,
                bid=pe_ltp - 0.5,
                ask=pe_ltp + 0.5,
                volume=450000,
                oi=200000,
                oi_change=45000,
                pchange=14.0,
                expiry=exp,
                delta=-0.56 if k_round >= spot else -0.44,
                gamma=0.0012,
                iv=13.5,
            )
        )
    return chain


def test_zero_volume_spot_index_hydrates_ram_futures_for_fvg_50():
    """Zero-volume NIFTY spot bars overlay RAM futures volume to classify high-RVOL displacement as LIMIT_FVG_50."""
    spot_bars = _make_sweep_choch_impulse_bars(is_bull=True, zero_vol=True, extended_last_bar=True)
    fut_cvd = spot_bars.copy()
    fut_cvd["volume"] = [15000.0] * (len(fut_cvd) - 1) + [65000.0]

    fake_mm = SimpleNamespace(get_candles_cvd_df=lambda sym, timeframe="5m", limit=120: fut_cvd)
    with (
        patch(
            "engine.index_flow_proxy.resolve_front_month_index_future",
            return_value="NFO:NIFTY26DECFUT",
        ),
        patch("engine.market_matrix.get_market_matrix", return_value=fake_mm),
    ):
        bp = coordinate_fractal_entry(
            symbol="NIFTY",
            direction="BULLISH",
            htf_zone=(25060.0, 24980.0),
            htf_target=25400.0,
            df_ltf=spot_bars,
            ltp=25135.0,
        )

    assert bp.is_confirmed is True
    assert bp.entry_type == "LIMIT_FVG_50"
    assert bp.entry_price < 25135.0


def test_refine_index_fractal_prefers_1m_bars_and_flags_extended_pullback():
    """refine_index_fractal_entry prefers fresh 1m bars and flags extended moves for LIMIT_ON_PULLBACK."""
    df_5m = _make_sweep_choch_impulse_bars(
        is_bull=True,
        freq="5min",
        periods=8,
        zero_vol=False,
        extended_last_bar=False,
        start_time="2026-12-03 10:00",
    )
    df_1m = _make_sweep_choch_impulse_bars(
        is_bull=True,
        freq="1min",
        periods=15,
        zero_vol=False,
        extended_last_bar=True,
        start_time="2026-12-03 10:22",
    )
    fake_mm = SimpleNamespace(
        get_candles_df=lambda sym, timeframe="1m", limit=40: df_1m if timeframe == "1m" else df_5m
    )

    with patch("engine.market_matrix.get_market_matrix", return_value=fake_mm):
        res = refine_index_fractal_entry(
            clean_sym="NIFTY",
            direction="BULLISH",
            spot=25135.0,
            underlying_spot_sl=24960.0,
            htf_target=25400.0,
            df_ltf=df_5m,
            atr_5m=35.0,
            dynamic_spot_sl_floor=35.0,
            opt_ltp=160.0,
            eff_delta=0.58,
            opt_gamma=0.0014,
        )

    assert res["ltf_timeframe"] == "1m"
    assert res["is_confirmed"] is True
    assert res["extension_atr"] > 0.45
    assert res["pullback_recommended"] is True
    assert 100.0 < res["limit_opt_entry"] < 160.0


def test_index_call_and_put_setup_stage_extended_impulse_to_primed_pullback(monkeypatch):
    """Both Call and Put setups route extended impulses (>0.45 ATR from FVG/OTE) to PRIMED LIMIT_ON_PULLBACK."""
    ref_dt = datetime(2026, 12, 3, 10, 35, tzinfo=IST)
    exp = (ref_dt + timedelta(days=5)).strftime("%Y-%m-%d")

    bull_bars = _make_sweep_choch_impulse_bars(is_bull=True, zero_vol=False, extended_last_bar=True)
    bear_bars = _make_sweep_choch_impulse_bars(
        is_bull=False, zero_vol=False, extended_last_bar=True
    )
    spot_bull = 25135.0
    spot_bear = 25005.0

    monkeypatch.setattr(
        "engine.market_matrix.get_market_matrix",
        lambda: SimpleNamespace(get_candles_df=lambda *a, **kw: None),
    )

    ce_alerts = detect_index_call_setup(
        underlying="NIFTY",
        spot=spot_bull,
        chain=_mock_chain(spot_bull, exp),
        vwap=25040.0,
        day_high=25135.0,
        day_low=24985.0,
        prev_day_high=25090.0,
        prev_day_low=24900.0,
        ohlcv_5m=bull_bars,
        ref_time=ref_dt,
        ignore_time_gate=True,
    )
    assert len(ce_alerts) == 1
    ce = ce_alerts[0]
    assert ce.stage == "PRIMED"
    assert ce.entry_type == "LIMIT_ON_PULLBACK"
    assert ce.trigger_level < ce.ltp
    assert ce.ttl_seconds == 900
    assert ce.actionable_plan.get("broker_order_type") == "BUY LIMIT"
    assert ce.actionable_plan.get("confirmation_rule") == "LIMIT_ON_PULLBACK_OTE"

    pe_alerts = detect_index_put_setup(
        underlying="NIFTY",
        spot=spot_bear,
        chain=_mock_chain(spot_bear, exp),
        vwap=25110.0,
        day_high=25165.0,
        day_low=25005.0,
        prev_day_high=25200.0,
        prev_day_low=25050.0,
        ohlcv_5m=bear_bars,
        ref_time=ref_dt,
        ignore_time_gate=True,
    )
    assert len(pe_alerts) == 1
    pe = pe_alerts[0]
    assert pe.stage == "PRIMED"
    assert pe.entry_type == "LIMIT_ON_PULLBACK"
    assert pe.trigger_level < pe.ltp
    assert pe.ttl_seconds == 900
    assert pe.actionable_plan.get("broker_order_type") == "BUY LIMIT"
    assert pe.actionable_plan.get("confirmation_rule") == "LIMIT_ON_PULLBACK_OTE"


def test_delta_translated_spot_pivot_trigger_replaces_static_markup():
    """Spot breakout distance translates via Delta+Gamma from L2 ask instead of fixed 2.5% option markup."""
    trig, lim, exec_str = build_delta_translated_spot_trigger(
        spot=25085.0,
        spot_pivot=25100.0,
        direction="BULLISH",
        opt_ltp=150.0,
        ask=151.0,
        eff_delta=0.55,
        opt_gamma=0.002,
    )
    # 15 pts * 0.55 = 8.25 + 0.5*0.002*225 = 0.225 + 0.6 buffer => ~160.1 (vs static 150*1.025=153.8)
    assert trig > 158.0
    assert trig < 163.0
    assert lim > trig
    assert "SPOT_ABOVE_25,100.0_OPT_ABOVE_" in exec_str


def test_micro_scalp_coherent_ask_entry_and_atr_spot_risk_sl():
    """INDEX_MICRO_SCALP anchors entry on best_ask and honors ATR x |Delta| x Spot structure risk."""
    ref_dt = datetime(2026, 12, 3, 10, 45, tzinfo=IST)
    exp = (ref_dt + timedelta(days=4)).strftime("%Y-%m-%d")
    dates = pd.date_range("2026-12-03 10:00", periods=10, freq="5min")
    closes = [25000.0 + i * 10.0 for i in range(10)]
    df_5m = pd.DataFrame(
        {
            "open": [c - 6.0 for c in closes],
            "high": [c + 12.0 for c in closes],
            "low": [c - 14.0 for c in closes],
            "close": closes,
            "volume": [80000.0] * 10,
        },
        index=dates,
    )
    c_ce = SimpleNamespace(
        symbol="NFO:NIFTY26DEC25050CE",
        strike=25050.0,
        option_type="CE",
        last_price=198.0,
        best_bid=197.5,
        best_ask=200.5,
        bid=197.5,
        ask=200.5,
        volume=650000,
        oi=220000,
        pchange=18.0,
        expiry=exp,
        delta=0.60,
    )
    alerts = detect_index_micro_scalp(
        underlying="NIFTY",
        spot=25090.0,
        chain=[c_ce],
        ohlcv_5m=df_5m,
        vwap=25020.0,
        day_high=25092.0,
        day_low=24980.0,
        ref_time=ref_dt,
        ignore_time_gate=True,
    )
    assert len(alerts) == 1
    a = alerts[0]
    # Entry anchored on ask (200.5), NOT lagging LTP (198.0)
    assert a.trigger_level >= 200.5
    # Coherent risk reflects ATR (~26) & spot swing rather than shallow 9%
    assert 18.0 <= (a.trigger_level - a.stop_loss) <= 45.0


def test_strike_selector_prefers_target_delta_weekly_and_tight_spread():
    """Weekly contracts inside Delta [0.50, 0.65] with tight spreads outrank distant DTE or wide-spread strikes."""
    now_dt = datetime(2026, 12, 3, 10, 30, tzinfo=IST)
    weekly_exp = "2026-12-08"
    monthly_exp = "2026-12-29"

    ideal_weekly = SimpleNamespace(
        symbol="NFO:NIFTY_WEEKLY_ITM1_CE",
        strike=25000.0,
        option_type="CE",
        last_price=180.0,
        bid=179.6,
        ask=180.4,  # 0.44% tight spread
        volume=800000,
        oi=250000,
        expiry=weekly_exp,
        delta=0.58,
    )
    sluggish_monthly = SimpleNamespace(
        symbol="NFO:NIFTY_MONTHLY_OTM_CE",
        strike=25050.0,
        option_type="CE",
        last_price=420.0,
        bid=419.0,
        ask=421.0,
        volume=800000,
        oi=250000,
        expiry=monthly_exp,
        delta=0.45,
    )
    wide_spread_weekly = SimpleNamespace(
        symbol="NFO:NIFTY_WEEKLY_WIDE_CE",
        strike=25000.0,
        option_type="CE",
        last_price=180.0,
        bid=172.0,
        ask=188.0,  # 8.9% wide spread
        volume=800000,
        oi=250000,
        expiry=weekly_exp,
        delta=0.58,
    )

    ranked = sorted(
        [sluggish_monthly, wide_spread_weekly, ideal_weekly],
        key=lambda c: score_index_option_contract_quality(
            c, spot=25030.0, clean_sym="NIFTY", now_dt=now_dt
        ),
        reverse=True,
    )
    assert ranked[0].symbol == "NFO:NIFTY_WEEKLY_ITM1_CE"
    ideal_score = score_index_option_contract_quality(
        ideal_weekly, spot=25030.0, clean_sym="NIFTY", now_dt=now_dt
    )
    wide_score = score_index_option_contract_quality(
        wide_spread_weekly, spot=25030.0, clean_sym="NIFTY", now_dt=now_dt
    )
    monthly_score = score_index_option_contract_quality(
        sluggish_monthly, spot=25030.0, clean_sym="NIFTY", now_dt=now_dt
    )
    assert ideal_score > wide_score + 30.0
    assert ideal_score > monthly_score + 40.0


def test_1m_candle_close_confirmation_gates_breakout_ignition():
    """Breakout option watches wait for closed 1m bar confirmation and never pre-ignite on 0.25% bid-ask noise."""
    engine = AutoAlertEngine()
    engine.clear_alerts()

    alert = AutoAlert(
        alert_id="aa-idx-call-1m-gate",
        alert_type="INDEX_CALL_SETUP",
        stage="PRIMED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY 25100 CE Coiling at H4",
        summary="Awaiting breakout",
        ltp=198.0,
        trigger_level=200.0,
        stop_loss=165.0,
        target_level=260.0,
        strike=25100.0,
        option_type="CE",
        contract_symbol="NFO:NIFTY26DEC25100CE",
        entry_type="MOMENTUM_BREAKOUT",
        actionable_plan={
            "execution_trigger": "SPOT_ABOVE_25,100.0_OPT_ABOVE_₹200.0",
            "confirmation_rule": "1_MIN_CANDLE_CLOSE_MANDATORY",
        },
        is_live=True,
        environment="LIVE",
    )
    engine._alerts.append(alert)

    # 1. Option LTP at 199.7 (0.15% below trigger 200.0): must NOT pre-ignite on F&O option!
    ignited_pre = engine.check_and_ignite_early_warnings(
        quotes_map={"NFO:NIFTY26DEC25100CE": 199.7}
    )
    assert len(ignited_pre) == 0
    assert alert.stage == "PRIMED"

    # 2. Option ticks above 200.0 (201.0) during live forming minute, but closed 1m spot bar < 25100 -> HOLD
    now_ist = datetime.now(IST).replace(second=0, microsecond=0)
    unclosed_idx = pd.date_range(now_ist - timedelta(minutes=2), periods=3, freq="1min")
    df_spot_forming = pd.DataFrame(
        {
            "open": [25080.0, 25088.0, 25092.0],
            "high": [25090.0, 25096.0, 25106.0],
            "low": [25078.0, 25085.0, 25090.0],
            "close": [25088.0, 25092.0, 25105.0],  # prev closed bar iloc[-2] = 25092.0 < 25100.0
            "volume": [10000.0, 12000.0, 15000.0],
        },
        index=unclosed_idx,
    )
    mm_unconfirmed = SimpleNamespace(
        get_candles_df=lambda sym, timeframe="1m", limit=6: df_spot_forming
    )
    with patch("engine.market_matrix.get_market_matrix", return_value=mm_unconfirmed):
        ignited_wick = engine.check_and_ignite_early_warnings(
            quotes_map={"NFO:NIFTY26DEC25100CE": 201.0}
        )
    assert len(ignited_wick) == 0
    assert alert.stage == "PRIMED"

    # 3. Closed 1m bar confirms close >= 25100.0 -> IGNITED!
    df_spot_confirmed = pd.DataFrame(
        {
            "open": [25085.0, 25092.0, 25106.0],
            "high": [25095.0, 25108.0, 25112.0],
            "low": [25084.0, 25090.0, 25102.0],
            "close": [25092.0, 25106.0, 25110.0],  # closed bar iloc[-2] = 25106.0 >= 25100.0
            "volume": [10000.0, 20000.0, 18000.0],
        },
        index=unclosed_idx,
    )
    mm_confirmed = SimpleNamespace(
        get_candles_df=lambda sym, timeframe="1m", limit=6: df_spot_confirmed
    )
    with (
        patch("engine.market_matrix.get_market_matrix", return_value=mm_confirmed),
        patch.object(engine, "_dispatch"),
    ):
        ignited_ok = engine.check_and_ignite_early_warnings(
            quotes_map={"NFO:NIFTY26DEC25100CE": 202.0}
        )
    assert len(ignited_ok) == 1
    assert alert.stage == "IGNITED"


def test_cross_index_divergence_guard_detects_twin_weakness():
    """Cross-index divergence flags opposing twin benchmark trend while failing safe when unavailable."""
    from engine.detectors.index_directional_core import check_cross_index_divergence_guard

    empty_mm = SimpleNamespace(get_candles_df=lambda sym, timeframe="5m", limit=20: None)
    with patch("engine.market_matrix.get_market_matrix", return_value=empty_mm):
        res_empty = check_cross_index_divergence_guard(clean_sym="NIFTY", direction="BULLISH")
    assert res_empty["divergent"] is False
    assert res_empty["conf_delta"] == 0

    dates = pd.date_range("2026-12-03 10:00", periods=6, freq="5min")
    df_bear_bn = pd.DataFrame(
        {
            "open": [64100.0, 64050.0, 63980.0, 63900.0, 63820.0, 63740.0],
            "high": [64120.0, 64060.0, 63990.0, 63910.0, 63830.0, 63750.0],
            "low": [64030.0, 63960.0, 63880.0, 63800.0, 63720.0, 63640.0],
            "close": [64040.0, 63970.0, 63890.0, 63810.0, 63730.0, 63650.0],
        },
        index=dates,
    )
    div_mm = SimpleNamespace(
        get_candles_df=lambda sym, timeframe="5m", limit=20: (
            df_bear_bn if sym == "BANKNIFTY" else None
        )
    )
    with patch("engine.market_matrix.get_market_matrix", return_value=div_mm):
        res_div = check_cross_index_divergence_guard(clean_sym="NIFTY", direction="BULLISH")
    assert res_div["divergent"] is True
    assert res_div["twin_symbol"] == "BANKNIFTY"
    assert res_div["conf_delta"] < 0


def test_gamma_blast_ranks_weekly_target_delta_and_anchors_best_ask(monkeypatch):
    """GAMMA_BLAST ranks weekly [0.50, 0.65] Delta tight-spread contracts #1 and anchors entry on best_ask."""
    from engine.detectors.gamma_blast import detect_gamma_blast

    ref_dt = datetime(2026, 12, 3, 10, 40, tzinfo=IST)
    weekly_exp = (ref_dt + timedelta(days=4)).strftime("%Y-%m-%d")
    monthly_exp = (ref_dt + timedelta(days=25)).strftime("%Y-%m-%d")

    monthly_atm = SimpleNamespace(
        symbol="NFO:NIFTY_MON_25100CE",
        strike=25100.0,
        option_type="CE",
        last_price=360.0,
        bid=358.0,
        ask=362.0,
        volume=600000,
        oi=200000,
        oi_change=-60000,
        pchange=20.0,
        expiry=monthly_exp,
        delta=0.45,
        gamma=0.0008,
    )
    weekly_ideal = SimpleNamespace(
        symbol="NFO:NIFTY_WK_25050CE",
        strike=25050.0,
        option_type="CE",
        last_price=195.0,
        best_bid=194.6,
        best_ask=196.4,
        bid=194.6,
        ask=196.4,
        volume=700000,
        oi=220000,
        oi_change=-70000,
        pchange=22.0,
        expiry=weekly_exp,
        delta=0.58,
        gamma=0.0014,
    )

    monkeypatch.setattr(
        "engine.market_matrix.get_market_matrix",
        lambda: SimpleNamespace(get_candles_df=lambda *a, **kw: None),
    )
    alerts = detect_gamma_blast(
        underlying="NIFTY",
        spot=25090.0,
        chain=[monthly_atm, weekly_ideal],
        vwap=25010.0,
        day_high=25092.0,
        day_low=24990.0,
        now_dt=ref_dt,
    )
    assert len(alerts) >= 1
    assert alerts[0].contract_symbol == "NFO:NIFTY_WK_25050CE"
    assert alerts[0].trigger_level >= 196.4


def test_options_momentum_enforces_pullback_limit_on_climax_extension(monkeypatch):
    """OPTIONS_MOMENTUM climax-extended setups stage PRIMED LIMIT_ON_PULLBACK matching execution guidance."""
    from engine.detectors.options_momentum import detect_options_momentum_breakouts

    ref_dt = datetime(2026, 12, 3, 11, 0, tzinfo=IST)
    exp = (ref_dt + timedelta(days=4)).strftime("%Y-%m-%d")
    dates = pd.date_range("2026-12-03 10:00", periods=12, freq="5min")
    closes = [25000.0 + i * 25.0 for i in range(12)]
    df_5m = pd.DataFrame(
        {
            "open": [c - 10.0 for c in closes],
            "high": [c + 12.0 for c in closes],
            "low": [c - 12.0 for c in closes],
            "close": closes,
            "volume": [75000.0] * 12,
        },
        index=dates,
    )
    climax_ce = SimpleNamespace(
        symbol="NFO:NIFTY26DEC25250CE",
        strike=25250.0,
        option_type="CE",
        last_price=190.0,
        best_bid=189.5,
        best_ask=190.5,
        bid=189.5,
        ask=190.5,
        volume=900000,
        oi=250000,
        oi_change=40000,
        pchange=55.0,  # Climax extended (> +40%)
        expiry=exp,
        delta=0.56,
        gamma=0.0012,
    )
    fake_q = SimpleNamespace(
        last_price=25275.0,
        open=24980.0,
        high=25280.0,
        low=24970.0,
        close=24990.0,
        change_pct=1.14,
        vwap=25120.0,
    )
    with patch("market.history.get_ohlcv", return_value=df_5m):
        alerts = detect_options_momentum_breakouts(
            targets=["NIFTY"],
            watched_indices=["NIFTY"],
            batch_quotes={"NIFTY": fake_q, "NSE:NIFTY": fake_q, "NSE:NIFTY50-INDEX": fake_q},
            chains_map={"NIFTY": [climax_ce]},
            now_dt=ref_dt,
        )
    assert len(alerts) == 1
    a = alerts[0]
    assert a.stage == "PRIMED"
    assert a.entry_type == "LIMIT_ON_PULLBACK"
    assert a.trigger_level < a.ltp
    assert a.ttl_seconds == 900


def test_alert_scrutiny_demotes_trap_ignited_setup_to_limit_on_pullback():
    """verify_tier1_sanity automatically demotes DEMOTE_TO_LIMIT_RETEST breakouts from IGNITED to PRIMED pullback."""
    from engine.alert_scrutiny import alert_scrutiny_auditor
    from engine.trap_invalidator import TrapAuditResult

    alert = AutoAlert(
        alert_id="aa-scrutiny-demote-1",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY 25100 CE Breakout",
        summary="Testing dry breakout trap demotion",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=210.0,
        strike=25100.0,
        option_type="CE",
        contract_symbol="NFO:NIFTY26DEC25100CE",
        entry_type="MOMENTUM_BREAKOUT",
        actionable_plan={"execution_trigger": "ON_TRIGGER", "broker_order_type": "LIMIT_OR_MARKET"},
        metrics={"bid": 149.5, "ask": 150.5, "volume": 500000, "oi": 200000},
        is_live=True,
        environment="LIVE",
    )
    trap_res = TrapAuditResult(
        symbol="NIFTY",
        is_trap=True,
        trap_score=45,
        trap_type="VOLUME_EXHAUSTION_BREAKOUT",
        severity="MODERATE",
        falsification_evidence="Dry breakout RVOL 0.65x < 0.85x",
        recommended_action="DEMOTE_TO_LIMIT_RETEST",
        headroom_pts=80.0,
        headroom_r=2.5,
        flags=["DRY_VOLUME_BREAKOUT"],
    )
    with patch("engine.trap_invalidator.audit_trade_for_traps", return_value=trap_res):
        passed, reason, flags = alert_scrutiny_auditor.verify_tier1_sanity(alert)
    assert passed is True
    assert flags.get("trap_demoted_to_limit_retest") is True
    assert alert.stage == "PRIMED"
    assert alert.entry_type == "LIMIT_ON_PULLBACK"
    assert alert.trigger_level < 150.0
    assert alert.ttl_seconds == 900
    assert alert.actionable_plan.get("confirmation_rule") == "LIMIT_ON_PULLBACK_OTE"


def test_entry_precision_scorecard_and_operational_readiness_audit():
    """Scorecard compares LIMIT_ON_PULLBACK vs MOMENTUM_BREAKOUT MFE/MAE, and readiness stays fail-closed."""
    from engine.operational_readiness import audit_operational_readiness
    from engine.signal_expectancy import compute_entry_precision_scorecard

    sample_alerts = [
        {
            "alert_id": "a1",
            "symbol": "NIFTY",
            "alert_type": "INDEX_CALL_SETUP",
            "entry_type": "LIMIT_ON_PULLBACK",
            "segment": "FNO_INDEX",
            "stage": "TARGET_ACHIEVED",
            "is_live": True,
            "environment": "LIVE",
            "has_triggered": True,
            "r_multiple": 2.1,
            "trigger_level": 130.0,
            "stop_loss": 100.0,
            "ltp": 195.0,
            "metrics": {"mfe_r": 2.4, "mae_r": -0.25},
        },
        {
            "alert_id": "a2",
            "symbol": "BANKNIFTY",
            "alert_type": "INDEX_PUT_SETUP",
            "entry_type": "MOMENTUM_BREAKOUT",
            "segment": "FNO_INDEX",
            "stage": "STOPPED_OUT",
            "is_live": True,
            "environment": "LIVE",
            "has_triggered": True,
            "r_multiple": -1.0,
            "trigger_level": 280.0,
            "stop_loss": 240.0,
            "ltp": 240.0,
            "metrics": {"mfe_r": 0.3, "mae_r": -1.05},
        },
    ]
    sc = compute_entry_precision_scorecard(alerts=sample_alerts)
    assert sc["evaluated_trades"] == 2
    assert sc["qualification"] == "INSUFFICIENT_SAMPLE"
    assert sc["pullback_limit"]["sample_count"] == 1
    assert sc["pullback_limit"]["avg_mfe_r"] == 2.4
    assert sc["momentum_breakout"]["sample_count"] == 1
    assert sc["momentum_breakout"]["early_stopout_rate_pct"] == 100.0

    rep = audit_operational_readiness(check_warehouse_bars=False, check_tick_warehouse=False)
    assert rep["execution_safety"]["live_orders_blocked"] is True
    assert "live_qualification_checklist" in rep["execution_safety"]
    assert "entry_precision_scorecard" in rep["calibration_and_research"]


def test_fyers_screener_funnel_queries_ow001_fw001_and_cached_context():
    """Screener v3 queries ow001 short_covering, fw001 index futures OI, and recovery/fall scans cleanly."""
    from unittest.mock import MagicMock
    from market.fyers_screener_funnel import (
        clear_screener_funnel_cache,
        get_cached_screener_symbol_context,
        get_fyers_screener_focus_snapshot,
    )

    clear_screener_funnel_cache()
    calls: list[tuple[str, str]] = []
    brk = MagicMock()
    brk._is_mock = False
    brk.get_screener_config.return_value = {
        "s": "ok",
        "data": {
            "screeners_standard": [{"id": "top_gainers"}],
            "expiries": {
                "fw001": [{"epoch": 1999999999, "date": "2026-12-29", "display": "29 Dec 26"}],
                "fw002": [{"epoch": 1999999999, "date": "2026-12-29", "display": "29 Dec 26"}],
                "ow001": [{"epoch": 1999999999, "date": "2026-12-10", "display": "10 Dec 26"}],
                "ow002": [{"epoch": 1999999999, "date": "2026-12-29", "display": "29 Dec 26"}],
            },
        },
    }

    def _std(screener_id: str, universe: str = "", **kwargs):
        calls.append((screener_id, universe))
        if universe == "fw001" and screener_id == "fut_long_build_up":
            return {
                "s": "ok",
                "data": {
                    "body": [["NSE:NIFTY26DECFUT", 1.1, 12.5, 0.0, 500000, 1e9, 25650.0, 0.25]]
                },
            }
        if universe == "ow001" and screener_id == "short_covering":
            return {
                "s": "ok",
                "data": {
                    "body": [["NSE:NIFTY26D1025600CE", 35.0, -18.0, 400000, 900000, 8e8, 185.0]]
                },
            }
        if screener_id == "intraday_recovery_scan":
            return {
                "s": "ok",
                "data": {"body": [["NSE:RELIANCE-EQ", 1.4, 25.0, 1365.0, 5e8, 1375.0]]},
            }
        return {"s": "ok", "data": {"body": []}}

    brk.get_screener_standard.side_effect = _std
    with (
        patch("brokers.session.get_data_broker", return_value=brk),
        patch("market.fyers_screener_funnel.datetime") as mock_dt,
    ):
        from config.constants import IST

        mock_dt.now.return_value = datetime(2026, 12, 10, 11, 0, tzinfo=IST)
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        snap = get_fyers_screener_focus_snapshot(force_refresh=True, include_eod=False)

    assert ("fut_long_build_up", "fw001") in calls
    assert ("short_covering", "ow001") in calls
    assert ("short_covering", "ow002") in calls
    assert ("intraday_recovery_scan", "cs004") in calls
    assert ("intraday_fall_scan", "cs004") in calls
    assert snap.errors == []

    ctx = get_cached_screener_symbol_context("NIFTY")
    assert ctx["provenance"] in ("LIVE_FYERS_SCREENER_V3", "TEST_MOCK")
    assert ctx["fut_oi_bias"] == "LONG_BUILDUP"
    assert ctx["opt_flow_bias"] in ("SHORT_COVERING", "CALL_SHORT_COV")
    assert any("NIFTY26D1025600CE" in h for h in ctx["hot_contracts"])


def test_get_cached_screener_alignment_scores_oi_and_hot_contract():
    """Cached screener alignment boosts aligned flows + hot contracts and tempers conflicting OI."""
    from engine.detectors.index_directional_core import get_cached_screener_alignment

    mock_ctx = {
        "provenance": "LIVE_FYERS_SCREENER_V3",
        "found": True,
        "fut_oi_bias": "LONG_BUILDUP",
        "opt_flow_bias": "SHORT_COVERING",
        "hot_contracts": ["NSE:NIFTY26D1025600CE"],
        "matched_screens": ["IDX_FUT_LONG_OI", "IDX_OPT_SHORT_COV"],
    }
    with patch(
        "market.fyers_screener_funnel.get_cached_screener_symbol_context", return_value=mock_ctx
    ):
        bull = get_cached_screener_alignment(
            clean_sym="NIFTY", direction="BULLISH", contract_sym="NFO:NIFTY26D1025600CE"
        )
        bear = get_cached_screener_alignment(
            clean_sym="NIFTY", direction="BEARISH", contract_sym="NFO:NIFTY26D1025600PE"
        )

    assert bull["hot_contract_match"] is True
    assert bull["conf_delta"] == 5
    assert bear["conf_delta"] < 0


def test_tbt_get_active_slots_status_resolves_normalized_depth_cache():
    """get_active_slots_status reads live obi_50/density_score/spread via normalized cache keys cleanly."""
    from market.fyers_tbt_manager import FyersTbtManager

    mgr = FyersTbtManager()
    mgr._core_grid = ["NSE:NIFTY26DECFUT"]
    mgr._subscribed = ["NSE:NIFTY26DECFUT"]
    mgr._depth_cache["NIFTY26DECFUT"] = {
        "status": "LIVE",
        "ltp": None,
        "obi_50": -0.45,
        "density_score": 100.0,
        "spread": 3.5,
        "has_bid_wall": False,
        "has_ask_wall": True,
        "received_at": 9999999999.0,
    }
    st = mgr.get_active_slots_status()
    assert st["slots"][0]["obi_50"] == -0.45
    assert st["slots"][0]["density_score"] == 100.0
    assert st["slots"][0]["spread"] == 3.5
    assert st["slots"][0]["has_ask_wall"] is True


def test_screener_funnel_option_score_cap_ce_pe_polarity_and_futures_vwap_hydration():
    """Verify opt: contract cap, CE/PE polarity, Index Futures VWAP/Basis/Vol, and F&O equity RAM hydration."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import pandas as pd
    from market.fyers_screener_funnel import (
        clear_screener_funnel_cache,
        get_fyers_screener_focus_snapshot,
    )

    clear_screener_funnel_cache()
    brk = MagicMock()
    brk._is_mock = False
    brk.get_screener_config.return_value = {
        "s": "ok",
        "data": {
            "screeners_standard": [{"id": "top_gainers"}],
            "expiries": {
                "fw001": [{"epoch": 1999999999, "date": "2026-12-29", "display": "29 Dec 26"}],
                "fw002": [{"epoch": 1999999999, "date": "2026-12-29", "display": "29 Dec 26"}],
                "ow001": [{"epoch": 1999999999, "date": "2026-12-10", "display": "10 Dec 26"}],
                "ow002": [{"epoch": 1999999999, "date": "2026-12-29", "display": "29 Dec 26"}],
            },
        },
    }

    sensex_pe_rows = [
        [f"BSE:SENSEX26D03{84000 + i * 100}PE", 42.0 - i, 15.0, 100000, 200000, 1e8, 220.0]
        for i in range(20)
    ]
    nifty_ce_rows = [
        ["NSE:NIFTY26D1025600CE", 35.0, -18.0, 400000, 900000, 8e8, 185.0],
        ["NSE:NIFTY26D1025700CE", 28.0, -14.0, 300000, 700000, 6e8, 140.0],
    ]

    def _std(screener_id: str, universe: str = "", **kwargs):
        if universe == "fw001" and screener_id == "fut_long_build_up":
            return {
                "s": "ok",
                "data": {
                    "body": [["NSE:NIFTY26DECFUT", 0.45, 2.4, 0.5, 500000, 6e9, 25810.0, 0.35]]
                },
            }
        if universe == "fw002" and screener_id == "fut_short_covering":
            return {
                "s": "ok",
                "data": {"body": [["NSE:BHEL26DECFUT", 1.9, -1.5, -0.4, 150000, 3e8, 296.0, 0.17]]},
            }
        if universe == "ow001" and screener_id == "short_covering":
            return {"s": "ok", "data": {"body": nifty_ce_rows}}
        if universe == "ow001" and screener_id == "gainers_by_premium":
            return {"s": "ok", "data": {"body": sensex_pe_rows}}
        return {"s": "ok", "data": {"body": []}}

    brk.get_screener_standard.side_effect = _std

    ticks = {
        "NSE:NIFTY50-INDEX": SimpleNamespace(ltp=25720.0, close=25600.0, change_pct=0.47, atp=0.0),
        "NSE:NIFTY26DECFUT": SimpleNamespace(
            ltp=25810.0, close=25700.0, change_pct=0.43, atp=25775.0
        ),
        "NSE:BHEL-EQ": SimpleNamespace(ltp=295.5, close=290.0, change_pct=1.9, atp=293.2),
    }

    idx_times = pd.date_range("2026-12-03 12:30:00", periods=6, freq="5min")
    candles = {
        "NIFTY": pd.DataFrame(
            {
                "open": [25620, 25630, 25640, 25660, 25690, 25710],
                "high": [25635, 25645, 25655, 25675, 25700, 25725],
                "low": [25615, 25625, 25630, 25650, 25680, 25705],
                "close": [25625, 25635, 25640, 25665, 25690, 25720],
                "volume": [0, 0, 0, 0, 0, 0],
            },
            index=idx_times,
        ),
        "NSE:NIFTY26DECFUT": pd.DataFrame(
            {
                "open": [25710, 25720, 25735, 25750, 25780, 25795],
                "high": [25725, 25740, 25750, 25770, 25795, 25820],
                "low": [25700, 25715, 25725, 25740, 25770, 25785],
                "close": [25715, 25730, 25740, 25760, 25785, 25810],
                "volume": [1000, 1000, 1000, 1000, 1000, 2500],
            },
            index=idx_times,
        ),
        "BHEL": pd.DataFrame(
            {
                "open": [291.0, 291.5, 292.0, 293.0, 294.0, 294.8],
                "high": [291.8, 292.2, 292.8, 293.8, 294.5, 295.8],
                "low": [290.8, 291.0, 291.8, 292.5, 293.6, 294.4],
                "close": [291.4, 292.0, 292.6, 293.5, 294.0, 295.5],
                "volume": [5000, 5000, 5000, 5000, 5000, 10000],
            },
            index=idx_times,
        ),
    }

    fake_ws = SimpleNamespace(get_tick=lambda sym: ticks.get(sym))
    fake_mm = SimpleNamespace(get_candles_df=lambda sym, timeframe="5m", limit=25: candles.get(sym))

    with (
        patch("brokers.session.get_data_broker", return_value=brk),
        patch("market.websocket.ws_manager", fake_ws),
        patch("engine.market_matrix.get_market_matrix", return_value=fake_mm),
        patch(
            "engine.index_flow_proxy.resolve_front_month_index_future",
            side_effect=lambda s: "NSE:NIFTY26DECFUT" if s == "NIFTY" else "",
        ),
        patch("market.quotes.get_quote", return_value={}),
    ):
        snap = get_fyers_screener_focus_snapshot(force_refresh=True, include_eod=False)

    by_sym = snap.candidates
    assert "SENSEX" in by_sym
    sensex = by_sym["SENSEX"]
    assert sensex.score < 40.0
    assert sensex.direction == "BEARISH"

    assert "NIFTY" in by_sym
    nifty = by_sym["NIFTY"]
    assert nifty.direction == "BULLISH"
    assert nifty.ltp == 25720.0
    assert nifty.day_chg_pct == 0.47
    assert nifty.chg_5m_pct == 0.12
    assert nifty.chg_15m_pct == 0.31
    assert nifty.vwap == 25775.0
    assert nifty.fut_premium_pct == 0.35
    assert nifty.vol_chg_pct == 150.0
    assert nifty.telemetry_source == "SPOT+FUT_VWAP"

    assert "BHEL" in by_sym
    bhel = by_sym["BHEL"]
    assert bhel.ltp == 295.5
    assert bhel.vwap == 293.2
    assert bhel.day_chg_pct == 1.9
    assert bhel.chg_5m_pct == 0.51
    assert bhel.vol_chg_pct == 100.0
    assert bhel.telemetry_source == "WS_RAM_HYDRATED"


def test_screener_funnel_niftynxt50_option_walls_and_writer_polarity():
    """Verify NIFTYNXT50 futures proxy, ow001 short_build_up writer polarity, and zero-REST OC walls/PCR."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from brokers.base import OptionsContract
    from engine.detectors.index_directional_core import get_cached_screener_alignment
    from engine.index_flow_proxy import resolve_front_month_index_future
    from market.fyers_screener_funnel import (
        clear_screener_funnel_cache,
        get_fyers_screener_focus_snapshot,
    )

    nxt_fut = resolve_front_month_index_future("NIFTYNXT50")
    assert nxt_fut.startswith("NSE:NIFTYNXT50") and nxt_fut.endswith("FUT")

    clear_screener_funnel_cache()
    brk = MagicMock()
    brk._is_mock = False
    brk.get_screener_config.return_value = {
        "s": "ok",
        "data": {
            "screeners_standard": [{"id": "top_gainers"}],
            "expiries": {
                "fw001": [{"epoch": 1999999999, "date": "2026-12-29", "display": "29 Dec 26"}],
                "ow001": [{"epoch": 1999999999, "date": "2026-12-10", "display": "10 Dec 26"}],
            },
        },
    }

    def _std(screener_id: str, universe: str = "", **kwargs):
        if universe == "fw001" and screener_id == "fut_long_build_up":
            return {
                "s": "ok",
                "data": {
                    "body": [["NSE:NIFTYNXT5026DECFUT", 0.9, 4.5, 0.2, 10000, 1e8, 73250.0, 0.2]]
                },
            }
        if universe == "ow001" and screener_id == "short_build_up":
            return {
                "s": "ok",
                "data": {
                    "body": [
                        ["NSE:BANKNIFTY26D1063000PE", -22.0, 28.0, 500000, 1200000, 9e8, 190.0]
                    ]
                },
            }
        if universe == "ow001" and screener_id == "gainers_by_premium":
            return {
                "s": "ok",
                "data": {
                    "body": [["BSE:SENSEX26D0383500CE", 15.0, 8.0, 200000, 300000, 2e8, 250.0]]
                },
            }
        return {"s": "ok", "data": {"body": []}}

    brk.get_screener_standard.side_effect = _std

    sensex_chain = [
        OptionsContract(
            symbol="BSE:SENSEX26D0383000PE",
            underlying="SENSEX",
            expiry="2026-12-03",
            strike=83000.0,
            option_type="PE",
            last_price=120.0,
            oi=4_000_000,
            oi_change=900_000,
            volume=100_000,
            iv=14.2,
        ),
        OptionsContract(
            symbol="BSE:SENSEX26D0383500CE",
            underlying="SENSEX",
            expiry="2026-12-03",
            strike=83500.0,
            option_type="CE",
            last_price=180.0,
            oi=2_000_000,
            oi_change=100_000,
            volume=90_000,
            iv=13.8,
        ),
    ]
    ticks = {
        "BSE:SENSEX-INDEX": SimpleNamespace(ltp=83250.0, close=83100.0, change_pct=0.18, atp=0.0),
        "BSE:SENSEX26DECFUT": SimpleNamespace(
            ltp=83950.0, close=83800.0, change_pct=0.18, atp=84100.0
        ),
    }
    fake_ws = SimpleNamespace(get_tick=lambda sym: ticks.get(sym))
    fake_ocm = SimpleNamespace(
        get_cached_chain=lambda sym, max_age_sec=900.0: sensex_chain if sym == "SENSEX" else []
    )

    with (
        patch("brokers.session.get_data_broker", return_value=brk),
        patch("market.websocket.ws_manager", fake_ws),
        patch("market.oc_manager.get_oc_manager", return_value=fake_ocm),
        patch("market.quotes.get_quote", return_value={}),
    ):
        snap = get_fyers_screener_focus_snapshot(force_refresh=True, include_eod=False)

    bn = snap.candidates["BANKNIFTY"]
    assert bn.opt_flow_bias == "PUT_WRITING_FLOOR"
    assert bn.direction == "BULLISH"

    sx = snap.candidates["SENSEX"]
    assert sx.pcr_oi == 2.0
    assert sx.max_put_oi_strike == 83000.0
    assert sx.max_call_oi_strike == 83500.0
    assert sx.atm_iv == 14.0
    assert sx.opt_flow_bias == "PUT_WRITING_SUPPORT"

    with patch(
        "market.fyers_screener_funnel.get_cached_screener_symbol_context",
        return_value={"provenance": "LIVE_FYERS_SCREENER_V3", "opt_flow_bias": "PUT_WRITING_FLOOR"},
    ):
        align_bull = get_cached_screener_alignment(clean_sym="BANKNIFTY", direction="BULLISH")
        align_bear = get_cached_screener_alignment(clean_sym="BANKNIFTY", direction="BEARISH")
    assert align_bull["conf_delta"] == 2
    assert align_bear["conf_delta"] == 0


def test_bisect_depth_book_evicts_crossed_levels_and_prefers_live_tick_ltp(monkeypatch):
    """Crossed bids/asks must evict opposing stale levels and L2 radar LTP must use live WS tick LTP over rolling VWAP."""
    from types import SimpleNamespace

    import pytest

    from market.order_book import (
        BisectDepthBook,
        analyze_symbol_order_book,
    )

    book = BisectDepthBook()
    book.update_level("BUY", 272.55, 100)
    book.update_level("SELL", 269.00, 150)
    # Ask at 269.00 must evict crossed stale bid at 272.55
    assert book.best_bid == 0.0
    assert book.best_ask == 269.00

    book.update_level("BUY", 268.50, 200)
    assert book.best_bid == 268.50
    assert book.best_ask == 269.00
    assert book.spread == pytest.approx(0.50)

    # Now update bid higher past ask -> must evict stale crossed ask
    book.update_level("BUY", 270.00, 250)
    assert book.best_bid == 270.00
    assert book.best_ask == 0.0

    # L2 LTP resolution: must prefer live WS tick.ltp over rolling_tick_vwap
    sym = "NSE:NIFTY26DECFUT"
    cached = BisectDepthBook()
    cached.update_level("BUY", 25793.50, 50)
    cached.update_level("SELL", 25794.50, 50)
    monkeypatch.setattr(BisectDepthBook, "rolling_tick_vwap", property(lambda self: 25767.896))
    monkeypatch.setattr("market.order_book.get_depth_book", lambda s: cached)

    fake_ws = SimpleNamespace(
        get_tick=lambda s: SimpleNamespace(ltp=25794.00) if "NIFTY26DECFUT" in str(s) else None
    )
    monkeypatch.setattr("market.websocket.ws_manager", fake_ws)
    snap = analyze_symbol_order_book(sym, allow_rest_fallback=False)

    assert snap.ltp == pytest.approx(25794.00)
    assert snap.spread == pytest.approx(1.00)


def test_tbt_sentinel_stale_obi_conflict_and_far_dte_guard():
    """TBT sentinel must mute stale feeds, flag OBI-conflicted walls as CAUTION, and reject >14 DTE JIT scouts."""
    from datetime import datetime, timedelta
    from unittest.mock import patch

    from config.constants import IST
    from market.fyers_tbt_manager import FyersTbtManager, build_sentinel_decision_intel

    stale_intel = build_sentinel_decision_intel(
        {
            "is_stale": True,
            "last_packet_age_seconds": 149.0,
            "fleeing_ask_wall_detected": True,
            "obi_50": -0.32,
        }
    )
    assert stale_intel["bias"] == "STALE"
    assert "STALE" in stale_intel["badge"]

    conflict_bid = build_sentinel_decision_intel(
        {
            "fortress_bid_wall_confirmed": True,
            "strongest_bid_wall": {"price": 14421.0, "qty": 500, "book_share_pct": 18.0},
            "obi_50": -0.28,
        }
    )
    assert conflict_bid["bias"] == "CAUTION"
    assert "FRAGILE BID" in conflict_bid["badge"]

    suppressed_spoof = build_sentinel_decision_intel(
        {
            "fleeing_ask_wall_detected": True,
            "obi_50": -0.32,
        }
    )
    assert suppressed_spoof["bias"] != "BULLISH"

    # JIT Scout > 14 DTE option rejection
    mgr = FyersTbtManager.__new__(FyersTbtManager)
    mgr._current_session = "EQUITY_NFO"
    mgr._slots_lock = __import__("threading").RLock()
    far_date = (datetime.now(IST) + timedelta(days=45)).date()
    fake_parsed = __import__("types").SimpleNamespace(is_option=True, expiry_date=far_date)
    with patch("market.instruments.parse_derivative_contract", return_value=fake_parsed):
        assert mgr.promote_jit_scout("NSE:BANKNIFTY27JAN62200CE", reason="PRE_INFLECTION") is False


def test_hbcm_5m_recovery_and_feature_bus_recent_impulse(monkeypatch):
    """Recovering heavyweights with strong green 5m candles turn NEUTRAL (not false BEARISH) and negate full-day opposed flag."""
    from types import SimpleNamespace

    import pandas as pd

    from engine.feature_bus import evaluate_index_constituent_confluence
    from engine.hbcm import evaluate_hbcm

    mock_quotes = {
        "HDFCBANK": SimpleNamespace(last_price=1705.0, vwap=1712.0, change_pct=-0.35),
        "ICICIBANK": SimpleNamespace(last_price=1295.0, vwap=1300.0, change_pct=-0.30),
        "RELIANCE": SimpleNamespace(last_price=1310.0, vwap=1305.0, change_pct=0.45),
        "INFY": SimpleNamespace(last_price=1860.0, vwap=1855.0, change_pct=0.30),
        "TCS": SimpleNamespace(last_price=4120.0, vwap=4110.0, change_pct=0.25),
    }
    mock_candles = {
        "HDFCBANK": {"open": 1700.0, "close": 1705.0},
        "ICICIBANK": {"open": 1291.0, "close": 1295.0},
    }
    res = evaluate_hbcm(
        "NIFTY",
        "BULLISH",
        mock_quotes=mock_quotes,
        mock_5m_candles=mock_candles,
        allow_weighted_fallback=True,
    )
    postures = {c["symbol"]: c["posture"] for c in res.constituents}
    assert postures["HDFCBANK"] == "NEUTRAL"
    assert postures["ICICIBANK"] == "NEUTRAL"
    assert res.bearish_count == 0
    assert res.bullish_count == 3

    # FeatureBus recent 5m MarketMatrix impulse negates stale morning-VWAP BEARISH_LEAD opposed flag
    bear_day_quotes = {
        "HDFCBANK": {"last_price": 1700.0, "vwap": 1715.0, "change_pct": -0.60},
        "ICICIBANK": {"last_price": 1290.0, "vwap": 1305.0, "change_pct": -0.55},
        "RELIANCE": {"last_price": 1300.0, "vwap": 1315.0, "change_pct": -0.50},
        "INFY": {"last_price": 1840.0, "vwap": 1860.0, "change_pct": -0.45},
        "TCS": {"last_price": 4090.0, "vwap": 4130.0, "change_pct": -0.40},
    }

    class _FakeMM:
        def get_candles_df(self, sym, timeframe="5m", limit=4):
            if sym not in bear_day_quotes:
                return None
            ltp_val = float(bear_day_quotes[sym]["last_price"])
            return pd.DataFrame(
                [
                    {"open": ltp_val * 0.997, "close": ltp_val * 0.9985},
                    {"open": ltp_val * 0.9985, "close": ltp_val},
                ]
            )

    from datetime import time as _dtime

    monkeypatch.setattr("engine.market_matrix.get_market_matrix", lambda: _FakeMM())
    monkeypatch.setattr("market.rule_schedule.is_cas_window", lambda *a, **kw: False)
    monkeypatch.setattr(
        "market.rule_schedule.is_cas_derivative_dispersion_window", lambda *a, **kw: False
    )
    monkeypatch.setattr(
        "market.rule_schedule.cash_continuous_close", lambda *a, **kw: _dtime(23, 59)
    )
    monkeypatch.setattr("market.rule_schedule.derivative_close", lambda *a, **kw: _dtime(23, 59))
    fb_res = evaluate_index_constituent_confluence("NIFTY", "BULLISH", quotes_map=bear_day_quotes)
    assert fb_res["opposed"] is False
    assert (fb_res.get("recent_5m_impulse_pct") or 0.0) >= 0.08


def test_telegram_apex_gate_allows_ignited_index_micro_scalp_at_80_while_holding_equity(
    monkeypatch,
):
    """IGNITED index micro-scalp at conf=80 passes Telegram Apex gate; ACTIONABLE stock equity at conf=82 stays HELD."""
    import threading
    from datetime import datetime

    from config.constants import IST
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    monkeypatch.setenv("TELEGRAM_APEX_ONLY", "1")
    engine = AutoAlertEngine.__new__(AutoAlertEngine)
    engine._lock = threading.RLock()
    engine._alerts = []
    engine._cooldowns = {}
    engine._dispatched_milestones = set()
    engine._dispatch_cooldowns = {}
    engine._hourly_telegram_dispatches = {"INDEX": [], "STOCKS": [], "FNO_STOCK": [], "EQUITY": []}
    engine._daily_telegram_dispatches = {"INDEX": 0, "STOCKS": 0, "FNO_STOCK": 0, "EQUITY": 0}
    engine._daily_alert_date = datetime.now(IST).date()
    engine._last_tg_alert_time = {}

    nifty_scalp = AutoAlert(
        alert_id="aa-index_micro_scalp-nifty-20261203",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="Nifty 25300 CE Scalp",
        summary="V-reversal impulse",
        ltp=384.0,
        trigger_level=384.0,
        target_level=450.0,
        stop_loss=360.0,
        confidence=80,
        environment="LIVE",
        is_live=True,
        metrics={"source": "LIVE_FYERS"},
    )
    allowed_idx, reason_idx = engine._eval_telegram_apex_gate(nifty_scalp, in_market=True)
    assert allowed_idx is True, f"Expected IGNITED NIFTY conf=80 to pass, got held: {reason_idx}"

    eq_alert = AutoAlert(
        alert_id="aa-intraday_mover_spark-wipro-20261203",
        alert_type="INTRADAY_MOVER_SPARK",
        stage="ACTIONABLE",
        symbol="WIPRO",
        exchange="NSE",
        direction="BULLISH",
        headline="Wipro Mover",
        summary="Intraday mover",
        ltp=550.0,
        trigger_level=550.0,
        target_level=570.0,
        stop_loss=540.0,
        confidence=82,
        environment="LIVE",
        is_live=True,
        metrics={"source": "LIVE_FYERS"},
    )
    allowed_eq, _ = engine._eval_telegram_apex_gate(eq_alert, in_market=True)
    assert allowed_eq is False


def test_fyers_tbt_socket_non_singleton_and_l2_obi_polarity_symmetry(monkeypatch, tmp_path):
    """FyersTbtSocket must allocate isolated instances per worker and _build_l2_decision_intel must match OBI sign accurately."""
    import importlib.util

    if importlib.util.find_spec("fyers_apiv3") is not None:
        import market.fyers_sdk_hardening as hardening

        assert hardening.install_fyers_sdk_hardening() is True

        from fyers_apiv3.FyersWebsocket import tbt_ws

        monkeypatch.setattr(tbt_ws, "getUrl", lambda tok: "wss://example.invalid/versova")
        ws1 = tbt_ws.FyersTbtSocket(access_token="tok_1", reconnect=False, log_path=str(tmp_path))
        ws2 = tbt_ws.FyersTbtSocket(access_token="tok_2", reconnect=False, log_path=str(tmp_path))
        assert ws1 is not ws2

    from market.universe_depth_radar import _build_l2_decision_intel

    bid_slightly_neg = _build_l2_decision_intel(
        symbol="NSE:BANKNIFTY26DECFUT",
        ltp=63510.0,
        obi=-0.056,
        spread_bps=3.1,
        micro_skew_bps=-1.9,
        has_resting_wall=True,
        wall_side="BID",
        wall_price=63489.8,
        wall_ratio=3.0,
        iceberg_detected=False,
        iceberg_side=None,
        tbt_depth=None,
    )
    assert "positive" not in bid_slightly_neg["meaning"].lower()
    assert "slightly negative" in bid_slightly_neg["meaning"].lower()

    ask_l3_squeeze = _build_l2_decision_intel(
        symbol="NSE:NIFTY26DECFUT",
        ltp=25800.0,
        obi=0.10,
        spread_bps=2.0,
        micro_skew_bps=1.0,
        has_resting_wall=True,
        wall_side="ASK",
        wall_price=25810.0,
        wall_ratio=4.0,
        iceberg_detected=False,
        iceberg_side=None,
        tbt_depth={"status": "LIVE", "obi_50": 0.42},
    )
    assert ask_l3_squeeze["bias"] == "BULLISH"
    assert "FRAGILE ASK" in ask_l3_squeeze["badge"]


def test_history_and_order_book_skip_saturated_flattrade_failover(monkeypatch):
    """Scanner workers must skip 30s Flattrade TPSeries/SearchScrip queue when rate gate is saturated or deadline is tight."""
    from types import SimpleNamespace

    from market.flattrade_rate_gate import get_flattrade_rate_gate
    from market.fyers_rate_gate import set_thread_rate_deadline
    from market.history import get_ohlcv

    called = {"ft_hist": 0}
    fake_pri = SimpleNamespace(_is_mock=False, get_historical_data=lambda **kw: [])
    fake_sec = SimpleNamespace(
        _is_mock=False,
        get_historical_data=lambda **kw: called.__setitem__("ft_hist", called["ft_hist"] + 1) or [],
    )
    rg = get_flattrade_rate_gate()
    orig_waiters = list(getattr(rg, "_waiters", []))
    try:
        rg._waiters = [("w1",), ("w2",)]  # Simulate >=2 queued waiters
        monkeypatch.setattr("brokers.session.get_data_broker", lambda: fake_pri)
        monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
        monkeypatch.setattr(
            "brokers.session.get_all_brokers", lambda: {"fyers": fake_pri, "flattrade": fake_sec}
        )
        monkeypatch.setattr("market.history._yfinance_fallback", lambda *a, **kw: [])
        df = get_ohlcv("RELIANCE", interval="5m", days=1, use_cache=False)
        assert df is None or df.empty
        assert called["ft_hist"] == 0
    finally:
        rg._waiters = orig_waiters

    # Tight thread deadline (< 6s) also bypasses secondary backfill
    try:
        set_thread_rate_deadline(2.0)
        df2 = get_ohlcv("RELIANCE", interval="5m", days=1, use_cache=False)
        assert df2 is None or df2.empty
        assert called["ft_hist"] == 0
    finally:
        set_thread_rate_deadline(None)


def test_tick_warehouse_compaction_race_resnapshots_merged_table(tmp_path, monkeypatch):
    """If compaction removes a part-*.parquet mid-read, query_option_chain must re-snapshot the new merged file without data loss."""
    from datetime import datetime
    import pyarrow as pa
    import pyarrow.parquet as pq

    from config.constants import IST
    from engine.tick_warehouse import OPTION_CHAIN_SCHEMA, TickWarehouse

    wh = TickWarehouse(base_dir=tmp_path)
    today = datetime.now(IST).date()
    d_str = today.strftime("%Y%m%d")
    parts_dir = tmp_path / f"date={d_str}" / "option_chains" / "NIFTY"
    parts_dir.mkdir(parents=True, exist_ok=True)

    part_path = parts_dir / "part-0001-p1.parquet"
    merged_path = parts_dir / "merged-0001.parquet"
    row_tbl = pa.Table.from_pylist(
        [
            {
                "timestamp": 1_796_288_400_000,
                "underlying": "NIFTY",
                "expiry": "2026-12-03",
                "strike": 25700.0,
                "option_type": "CE",
                "symbol": "NSE:NIFTY26D0325700CE",
                "ltp": 150.0,
                "oi": 100000,
                "oi_change": 5000,
                "volume": 20000,
                "iv": 13.5,
                "delta": 0.5,
                "gamma": 0.01,
                "theta": -10.0,
                "vega": 5.0,
                "bid": 149.5,
                "ask": 150.5,
                "spot": 25730.0,
                "vix": 13.8,
                "provider": "fyers",
            }
        ],
        schema=OPTION_CHAIN_SCHEMA,
    )
    pq.write_table(row_tbl, merged_path)

    orig_read = wh._read_parquet_with_retry
    calls = {"n": 0}

    def _racy_visible(pdir, mgen, merged_path=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return [part_path]  # Simulate part removed by compaction right after listing
        return []

    monkeypatch.setattr(wh, "_visible_parts", _racy_visible)
    assert orig_read(part_path) is None
    df = wh.query_option_chain_snapshots("NIFTY", date_str=d_str)
    assert len(df) == 1
    assert float(df["ltp"].iloc[0]) == 150.0


def test_screener_funnel_populates_opt_flow_detail_and_fut_opt_divergence():
    """Fyers Screener funnel must record exact triggering strike OI/LTP detail and flag Futures-vs-Options divergence."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from market.fyers_screener_funnel import (
        clear_screener_funnel_cache,
        get_cached_screener_symbol_context,
        get_fyers_screener_focus_snapshot,
    )

    clear_screener_funnel_cache()

    class _FakeDivBroker:
        _is_mock = False

        def get_screener_config(self):
            return {
                "s": "ok",
                "data": {
                    "screeners_standard": [{"id": "fut_short_build_up"}],
                    "expiries": {
                        "fw001": [
                            {"epoch": 1999999999, "date": "2026-12-29", "display": "29 Dec 26"}
                        ],
                        "ow001": [
                            {"epoch": 1999999999, "date": "2026-12-08", "display": "08 Dec 26"}
                        ],
                    },
                },
            }

        def get_screener_standard(self, screener_id, universe="", **kwargs):
            if screener_id == "fut_short_build_up" and universe == "fw001":
                return {
                    "s": "ok",
                    "data": {
                        "body": [
                            {
                                "symbolticker": "NSE:NIFTY26DECFUT",
                                "t0_close_ltp": 25750.0,
                                "t0_per_change": -0.4,
                                "oichp": 4.2,
                                "ttv": 5e10,
                            }
                        ]
                    },
                }
            if screener_id == "short_covering" and universe == "ow001":
                return {
                    "s": "ok",
                    "data": {
                        "body": [
                            {
                                "symbolticker": "NSE:NIFTY26D0825300CE",
                                "t0_close_ltp": 384.0,
                                "t0_per_change": 31.0,
                                "oichp": -14.2,
                                "ttv": 2e10,
                            }
                        ]
                    },
                }
            return {"s": "ok", "data": {"body": []}}

        def get_screener_technical(self, **kwargs):
            return {"data": []}

        def get_screener_candlestick(self, **kwargs):
            return {"data": []}

    fake_ws = SimpleNamespace(get_tick=lambda sym: None)
    fake_ocm = SimpleNamespace(get_cached_chain=lambda sym, max_age_sec=900.0: [])
    with (
        patch("brokers.session.get_data_broker", return_value=_FakeDivBroker()),
        patch("market.websocket.ws_manager", fake_ws),
        patch("market.oc_manager.get_oc_manager", return_value=fake_ocm),
        patch("market.quotes.get_quote", return_value={}),
    ):
        snap = get_fyers_screener_focus_snapshot(force_refresh=True, include_eod=False)

    nifty = snap.candidates["NIFTY"]
    assert nifty.fut_oi_bias == "SHORT_BUILDUP"
    assert nifty.opt_flow_bias == "CALL_SHORT_COV"
    assert "NIFTY26D0825300CE" in nifty.opt_flow_detail
    assert "-14.2%" in nifty.opt_flow_detail
    assert nifty.fut_opt_divergence == "BULLISH_OPT_VS_BEAR_FUT"

    ctx = get_cached_screener_symbol_context("NIFTY")
    assert ctx["opt_flow_detail"] == nifty.opt_flow_detail
    assert ctx["fut_opt_divergence"] == "BULLISH_OPT_VS_BEAR_FUT"


def test_tbt_sync_no_redundant_switch_channel_and_honest_slot_provenance():
    """Verify TbtSocketWorker skips redundant switchChannel on unchanged syncs and slots expose honest depth_source."""
    import threading
    import time
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from market.fyers_tbt_manager import (
        FyersTbtManager,
        TbtSocketWorker,
        build_sentinel_decision_intel,
    )

    # 1. Worker switchChannel must fire once on initial sync and NOT spam on unchanged re-syncs
    worker = TbtSocketWorker(
        worker_id=0,
        auth_token_getter=lambda: "tok",
        on_depth=lambda sym, data: None,
        on_status=lambda wid, st: None,
    )
    fake_ws = MagicMock()
    worker.ws = fake_ws
    worker.connected = True
    worker.desired = ["NSE:NIFTY26DECFUT"]

    worker.sync()
    assert fake_ws.subscribe.call_count == 1
    assert fake_ws.switchChannel.call_count == 1

    # Repeated no-op syncs must not re-fire switchChannel
    worker.sync()
    worker.sync()
    assert fake_ws.subscribe.call_count == 1
    assert fake_ws.switchChannel.call_count == 1

    # Disconnect resets _channel_resumed so reconnect resumes channel cleanly once
    worker._on_close()
    assert worker._channel_resumed is False

    # 2. Honest slot provenance & pre-allocation ghost cache suppression
    now = time.time()
    mgr = FyersTbtManager.__new__(FyersTbtManager)
    mgr._slots_lock = threading.RLock()
    mgr._depth_lock = threading.Lock()
    mgr._evicted_cooldowns = {}
    mgr._in_flight = []
    mgr._core_grid = ["NSE:NIFTY26DECFUT"]
    mgr._todays_expiry = []
    mgr._scout = {
        "NSE:VBL26DECFUT": "PROMOTED",
        "NSE:BIOCON26DECFUT": "PROMOTED",
        "NSE:MCX26DECFUT": "PROMOTED",
    }
    mgr._sector_scouts = []
    mgr._subscribed = [
        "NSE:NIFTY26DECFUT",
        "NSE:VBL26DECFUT",
        "NSE:BIOCON26DECFUT",
        "NSE:MCX26DECFUT",
    ]
    mgr._last_desired = list(mgr._subscribed)
    mgr._slot_allocated_at = {
        "NSE:NIFTY26DECFUT": now - 300.0,
        "NSE:VBL26DECFUT": now - 4.0,
        "NSE:BIOCON26DECFUT": now - 10.0,
        "NSE:MCX26DECFUT": now - 10.0,
    }
    mgr._workers = []
    mgr._depth_cache = {
        "NSE:NIFTY26DECFUT": {
            "status": "LIVE",
            "ltp": 25783.0,
            "obi_50": -0.28,
            "received_at": now - 455.0,
        },
        # Pre-allocation 457s stale ghost for freshly promoted VBL
        "NSE:VBL26DECFUT": {
            "status": "LIVE",
            "ltp": 427.25,
            "obi_50": -0.11,
            "received_at": now - 457.0,
        },
    }

    fake_ws_mgr = SimpleNamespace(
        get_l2_depth=lambda k: (
            {
                "ltp": 4082.0,
                "received_at": now - 6.0,
                "bids": [{"price": 4081.0, "quantity": 50}],
                "asks": [{"price": 4083.0, "quantity": 120}],
            }
            if "MCX26DECFUT" in str(k)
            else None
        ),
        get_tick=lambda sym: (
            SimpleNamespace(ltp=388.80, received_at=now - 1.0, timestamp=now - 1.0)
            if "BIOCON26DECFUT" in str(sym)
            else (
                SimpleNamespace(ltp=428.00, received_at=now - 1.0, timestamp=now - 1.0)
                if "VBL26DECFUT" in str(sym)
                else None
            )
        ),
    )

    with (
        patch("market.websocket.ws_manager", fake_ws_mgr),
        patch("market.quotes.get_quote", return_value={}),
    ):
        st = mgr.get_active_slots_status()

    by_sym = {s["symbol"]: s for s in st["slots"]}

    # Core grid genuinely stale -> STALE
    assert by_sym["NSE:NIFTY26DECFUT"]["depth_source"] == "LIVE"
    assert by_sym["NSE:NIFTY26DECFUT"]["is_stale"] is True
    assert by_sym["NSE:NIFTY26DECFUT"]["sentinel_intel"]["bias"] == "STALE"

    # Fresh 4s VBL scout must ignore 457s pre-alloc ghost and await first L3 packet while showing L1 LTP
    assert by_sym["NSE:VBL26DECFUT"]["depth_source"] == "WS_L1"
    assert by_sym["NSE:VBL26DECFUT"]["ltp"] == 428.00
    assert by_sym["NSE:VBL26DECFUT"]["last_packet_age_seconds"] is None
    assert by_sym["NSE:VBL26DECFUT"]["obi_50"] == 0.0
    assert by_sym["NSE:VBL26DECFUT"]["sentinel_intel"]["bias"] == "PENDING"

    # L1-only BIOCON must NEVER report fake 6s TBT freshness or BALANCED AUCTION
    assert by_sym["NSE:BIOCON26DECFUT"]["depth_source"] == "WS_L1"
    assert by_sym["NSE:BIOCON26DECFUT"]["last_packet_age_seconds"] is None
    assert by_sym["NSE:BIOCON26DECFUT"]["sentinel_intel"]["bias"] == "PENDING"

    # 5L proxy MCX must carry DATA_SOCKET_5L provenance and L2_PROXY bias
    assert by_sym["NSE:MCX26DECFUT"]["depth_source"] == "DATA_SOCKET_5L"
    assert by_sym["NSE:MCX26DECFUT"]["is_stale"] is False
    assert by_sym["NSE:MCX26DECFUT"]["sentinel_intel"]["bias"] == "L2_PROXY"

    assert build_sentinel_decision_intel({"status": "PENDING_TBT"})["bias"] == "PENDING"
