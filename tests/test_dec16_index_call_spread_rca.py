"""
tests/test_dec16_index_call_spread_rca.py
─────────────────────────────────────────
Regression tests for the 2026-12-16 09:27 IST NIFTY Bull Call Spread RCA:
1. Below-CPR / gap-down market breadth bypass & false PUT_WRITING_FLOOR prevention.
2. Live cross-session 5m OHLCV isolation (no silent yesterday-bars fallback).
3. Mutual exclusion of FAILED_DAY_LOW_BREAKDOWN + DAY_HIGH_BREAKOUT on tight ranges & REVERSAL setup_style.
4. Spread-aware Expected Value (EV) parity in scrutiny dossier (never leak naked option R:R into spread EV).
5. GEX gamma_regime coherence when spot < gex_flip_strike.
6. Spread width regime label & multi-DTE Expiry Pin target formatting.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

from bot.alert_templates import format_auto_alert_telegram
from engine.alert_model import AutoAlert
from engine.alert_scrutiny import AlertScrutinyAuditor
from engine.detectors.index_call_setup import detect_index_call_setup
from engine.detectors.index_directional_gates import isolate_and_validate_today_5m_ohlcv
from market.options import compute_chain_gex

IST = timezone(timedelta(hours=5, minutes=30))


class _Contract:
    def __init__(
        self,
        symbol: str,
        strike: float,
        option_type: str,
        last_price: float,
        *,
        volume: int = 120000,
        oi: int = 35000,
        pchange: float = 14.0,
        oi_change: int = 1000,
        iv: float = 14.0,
        expiry: str = "2026-12-22",
    ) -> None:
        self.symbol = symbol
        self.strike = strike
        self.option_type = option_type
        self.last_price = last_price
        self.ltp = last_price
        self.volume = volume
        self.oi = oi
        self.pchange = pchange
        self.oi_change = oi_change
        self.iv = iv
        self.expiry = expiry
        self.bid = round(last_price * 0.995, 2)
        self.ask = round(last_price * 1.005, 2)


def _make_session_bars(
    date_str: str,
    *,
    start_hm: str = "09:15:00",
    prices: list[tuple[float, float, float, float]],
) -> pd.DataFrame:
    ts = pd.date_range(
        f"{date_str} {start_hm}", periods=len(prices), freq="5min", tz="Asia/Kolkata"
    )
    rows = [
        {"open": o, "high": h, "low": l, "close": c, "volume": 25000 + i * 500}
        for i, (o, h, l, c) in enumerate(prices)
    ]
    return pd.DataFrame(rows, index=ts)


def test_live_5m_ohlcv_isolation_refuses_yesterday_fallback():
    """Live scan with zero bars for today must fail freshness rather than falling back to yesterday's bars."""
    yesterday_df = _make_session_bars(
        "2026-12-15",
        start_hm="15:00:00",
        prices=[(26000, 26010, 25995, 26005), (26005, 26015, 26000, 26008)],
    )
    now_dt = datetime(2026, 12, 16, 9, 27, 15, tzinfo=IST)
    with patch("market.calendar.is_market_open", return_value=True):
        df_today, active, is_fresh = isolate_and_validate_today_5m_ohlcv(
            ohlcv_5m=yesterday_df,
            now_dt=now_dt,
            exch_sched="NSE",
            clean_sym="NIFTY",
            direction="BULLISH",
            is_test_runner=False,
            ignore_time_gate=False,
            logger=logging.getLogger("test"),
        )
    assert df_today is None
    assert len(active) == 0
    assert is_fresh is False


def test_gap_down_below_cpr_broad_decline_blocks_false_call_and_put_writing_floor(monkeypatch):
    """Gap-down below CPR under BROAD_DECLINE must block counter-trend CE and not emit false PUT_WRITING_FLOOR."""
    monkeypatch.setenv("ENFORCE_TEST_BREADTH", "1")
    now_dt = datetime(2026, 12, 16, 9, 27, 15, tzinfo=IST)
    ohlcv = _make_session_bars(
        "2026-12-16",
        prices=[
            (25842.0, 25846.0, 25839.8, 25843.0),
            (25843.0, 25845.0, 25839.9, 25841.0),
            (25841.0, 25845.0, 25840.0, 25842.0),
            (25842.0, 25846.0, 25840.2, 25842.5),
            (25842.5, 25845.5, 25840.1, 25842.2),
            (25842.2, 25844.0, 25814.0, 25842.65),
        ],
    )
    # Call writers are dominating total OI additions (50k CE vs 10k PE), while ATM PE happens to have +800 OI chg
    chain = [
        _Contract("NFO:NIFTY26D2225750CE", 25750.0, "CE", 255.3, oi_change=20000),
        _Contract("NFO:NIFTY26D2225850CE", 25850.0, "CE", 185.0, oi_change=30000),
        _Contract("NFO:NIFTY26D2226050CE", 26050.0, "CE", 109.7, oi_change=15000),
        _Contract("NFO:NIFTY26D2225850PE", 25850.0, "PE", 150.0, pchange=-1.0, oi_change=800),
        _Contract("NFO:NIFTY26D2225750PE", 25750.0, "PE", 110.0, pchange=2.5, oi_change=5000),
    ]
    mock_breadth = SimpleNamespace(
        verdict="BROAD_DECLINE", ad_ratio=0.42, advances=150, declines=350
    )
    mock_hbcm = MagicMock(
        confluence_pass=True,
        total_heavyweights=5,
        summary="NEUTRAL",
        bullish_count=2,
        bearish_count=2,
        all_bearish=False,
        constituents=[],
    )
    mock_hbcm.to_dict.return_value = {}

    with (
        patch("market.sentiment.get_market_breadth", return_value=mock_breadth),
        patch("engine.hbcm.evaluate_hbcm", return_value=mock_hbcm),
        patch("market.indices.get_heavyweights_posture", return_value={}),
        patch("market.indices.get_vix", return_value=14.2),
    ):
        alerts = detect_index_call_setup(
            underlying="NIFTY",
            spot=25842.65,
            chain=chain,
            vwap=25840.0,  # Session VWAP reset near gap-down open
            day_high=25846.0,
            day_low=25839.8,
            prev_day_high=26020.0,
            prev_day_low=25995.0,
            prev_close=26010.0,  # -0.64% gap down
            ohlcv_5m=ohlcv,
            ref_time=now_dt,
            ignore_time_gate=True,
        )
    assert alerts == []


def test_bear_trap_tight_range_suppresses_day_high_breakout_and_sets_reversal_style():
    """FAILED_DAY_LOW_BREAKDOWN on tight range must not co-emit DAY_HIGH_BREAKOUT, and must label REVERSAL."""
    now_dt = datetime(2026, 12, 16, 10, 15, tzinfo=IST)
    ohlcv = _make_session_bars(
        "2026-12-16",
        prices=[
            (25842.0, 25846.0, 25839.8, 25843.0),
            (25843.0, 25845.0, 25839.9, 25841.0),
            (25841.0, 25845.0, 25840.0, 25842.0),
            (25842.0, 25846.0, 25840.2, 25842.5),
            (25842.5, 25845.5, 25840.1, 25842.2),
            # Bear trap wick below 25839.8 closing back at 25842.65
            (25841.0, 25844.0, 25814.0, 25842.65),
        ],
    )
    chain = [
        _Contract("NFO:NIFTY26D2225750CE", 25750.0, "CE", 255.3, oi_change=-5000),
        _Contract("NFO:NIFTY26D2226050CE", 26050.0, "CE", 109.7, oi_change=2000),
        _Contract("NFO:NIFTY26D2225850PE", 25850.0, "PE", 150.0, pchange=-5.0, oi_change=20000),
    ]
    mock_hbcm = MagicMock(
        confluence_pass=True,
        total_heavyweights=5,
        summary="BULLISH",
        bullish_count=3,
        bearish_count=1,
        all_bearish=False,
        constituents=[{"posture": "BULLISH", "weight_pct": 25.0}],
    )
    mock_hbcm.to_dict.return_value = {}

    with (
        patch("engine.hbcm.evaluate_hbcm", return_value=mock_hbcm),
        patch("market.indices.get_heavyweights_posture", return_value={}),
        patch("market.indices.get_vix", return_value=14.2),
    ):
        alerts = detect_index_call_setup(
            underlying="NIFTY",
            spot=25842.65,
            chain=chain,
            vwap=25840.0,
            day_high=25846.0,
            day_low=25839.8,
            prev_day_high=26020.0,
            prev_day_low=25995.0,
            prev_close=26010.0,
            ohlcv_5m=ohlcv,
            ref_time=now_dt,
            ignore_time_gate=True,
        )
    assert len(alerts) == 1
    sigs = alerts[0].metrics.get("signals", [])
    assert "FAILED_DAY_LOW_BREAKDOWN" in sigs
    assert "DAY_HIGH_BREAKOUT" not in sigs
    assert "TREND_PULLBACK_RECLAIM" not in sigs
    assert alerts[0].setup_style == "REVERSAL"
    assert alerts[0].metrics.get("pdl_sweep") is False
    assert alerts[0].metrics.get("day_low_sweep") is True
    hp = alerts[0].actionable_plan.get("hedge_plan") or {}
    if hp:
        assert "CHOP / RANGE DEFENSE" not in hp.get("adaptive_regime", "")


def test_scrutiny_ev_uses_mandated_spread_rr_instead_of_naked_option():
    """When SPREAD_ONLY / OPTION_SPREAD is active, EV must reflect the spread R:R (~1:1.06), not naked 1:2.5."""
    alert = AutoAlert(
        alert_id="aa-index_call_setup-nifty-test-20261216",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Bull Call Spread NIFTY 25750/26050 CE",
        summary="Defined-risk Bull Call Spread",
        ltp=255.3,
        trigger_level=255.3,
        target_level=390.0,
        stop_loss=200.0,
        strike=25750.0,
        option_type="CE",
        option_premium=255.3,
        segment="FNO_INDEX",
        lot_size=65,
        confidence=84,
        underlying_spot=25842.65,
        actionable_plan={
            "instrument_type": "OPTION_SPREAD",
            "preferred_vehicle": "SPREAD_ONLY",
            "option_plan": {
                "entry_premium": 255.3,
                "sl_premium": 200.0,
                "t1_premium": 390.0,  # 2.43:1 naked R:R -> would give +0.81R if leaked
            },
            "hedge_plan": {
                "preferred_vehicle": "SPREAD_ONLY",
                "net_debit_per_share": 145.65,
                "max_loss": 9467.0,
                "max_profit": 10033.0,
                "strike_width": 300.0,
                "risk_reward": "1:1.1",
            },
        },
    )
    auditor = AlertScrutinyAuditor()
    dossier = auditor.compile_predatory_pipeline_dossier(alert, {"no_chase": True})
    assert dossier["sniper"]["rr_ratio"] < 1.15
    assert dossier["expected_value_r"] is None


def test_gex_regime_coherent_when_spot_below_zero_gamma_flip():
    """If net_gex > 0 overall but spot < gex_flip_strike, regime must be NEGATIVE_GAMMA_ACCELERATION."""
    from datetime import datetime, timedelta
    from config.constants import IST

    spot = 25450.0
    # Keep expiry at a deterministic +7d horizon so the fixture never decays with wall-clock date.
    # Exact continuous Black-76 spot-shifted zero-gamma flip sits around ~25,542 (between Put/Call gamma balance),
    # so spot=25450 < gex_flip_strike triggers NEGATIVE_GAMMA_ACCELERATION.
    future_exp = (datetime.now(IST).date() + timedelta(days=7)).isoformat()
    chain = [
        {"strike": 25800.0, "option_type": "PE", "oi": 200000, "iv": 14.0, "expiry": future_exp},
        {"strike": 26000.0, "option_type": "CE", "oi": 150000, "iv": 14.0, "expiry": future_exp},
        {"strike": 26200.0, "option_type": "CE", "oi": 180000, "iv": 14.0, "expiry": future_exp},
    ]
    gex = compute_chain_gex(chain, spot=spot, underlying="NIFTY", lot_size=65)
    assert gex["gex_flip_strike"] > spot
    assert gex["is_acceleration_zone"] is True
    assert gex["gamma_regime"] == "NEGATIVE_GAMMA_ACCELERATION"


def test_spread_telegram_card_labels_multi_dte_pin_and_mandate_reason():
    """Multi-DTE spread card must label Expiry Pin and render explicit mandate_reason."""
    alert = AutoAlert(
        alert_id="aa-index_call_setup-nifty-ce-25750-20261216",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        setup_style="REVERSAL",
        headline="🛡️ [HEDGED SPREAD MANDATE] ⚡ FAILED DAY LOW BREAKDOWN: NIFTY 25750 CE",
        summary="Bear Trap below Day Low",
        ltp=255.3,
        trigger_level=255.3,
        target_level=390.0,
        stop_loss=200.0,
        strike=25750.0,
        option_type="CE",
        contract_symbol="NFO:NIFTY26D2225750CE",
        expiry_date="2026-12-22",
        option_premium=255.3,
        underlying_spot=25842.65,
        structural_spot_sl=25754.6,
        segment="FNO_INDEX",
        lot_size=65,
        confidence=80,
        metrics={
            "expected_value_r": 0.09,
            "gex_call_wall": 26000.0,
            "gex_put_wall": 25800.0,
            "zero_gamma_level": 26650.0,
            "gamma_regime": "NEGATIVE_GAMMA_ACCELERATION",
        },
        actionable_plan={
            "action": "BULL CALL SPREAD",
            "instrument": "NIFTY 25750/26050 Bull Call Spread",
            "instrument_type": "OPTION_SPREAD",
            "preferred_vehicle": "SPREAD_ONLY",
            "structural_spot_sl": 25754.6,
            "hedge_plan": {
                "strategy": "BULL_CALL_SPREAD",
                "sentiment": "BULLISH",
                "preferred_vehicle": "SPREAD_ONLY",
                "mandate_reason": "Defined Risk / Wide Spot Stop (88 pts)",
                "dte": 6,
                "buy_leg": "BUY NIFTY 25750 CE @ ₹255.3",
                "sell_leg": "SELL NIFTY 26050 CE @ ₹109.7",
                "net_debit_per_share": 145.7,
                "max_loss": 9467.0,
                "max_profit": 10033.0,
                "risk_reward": "1:1.1",
                "booking_target_70": 253.7,
                "short_strike": 26050.0,
                "spread_stop_loss": 72.8,
                "adaptive_regime": "WIDE STRUCTURE SPREAD (300 pt width)",
                "legs": [{"strike": 25750, "side": "BUY"}, {"strike": 26050, "side": "SELL"}],
            },
        },
    )
    rendered = format_auto_alert_telegram(alert, in_market=True)
    assert "NEW CALL" not in rendered
    assert "NEW SETUP" in rendered
    assert "HEDGED SPREAD MANDATED 👇" not in rendered
    assert (
        "<b>Legs:</b> <code>BUY NIFTY 25750 CE @ ₹255.3</code> | <code>SELL NIFTY 26050 CE @ ₹109.7</code>"
        in rendered
    )
    assert "Defined Risk / Wide Spot Stop (88 pts)" in rendered
    assert "Expiry Pin: Spot" in rendered
    assert "NEGATIVE GAMMA ACCELERATION" in rendered
    assert (
        "Style:</i> <i>REVERSAL" in rendered
        or "Style: REVERSAL" in rendered
        or "<i>REVERSAL</i>" in rendered
    )


def test_scrutiny_prompt_uses_spread_payoff_cpr_gex_and_day_low_sweep():
    """Tier-2 scrutiny prompt must show spread R:R, CPR, GEX walls, and DAY_LOW_LIQUIDITY_SWEEP (not PDL)."""
    from engine.pipeline.scrutiny_dossier import build_scrutiny_prompt

    alert = AutoAlert(
        alert_id="aa-index_call_setup-nifty-prompt-20261216",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        setup_style="REVERSAL",
        headline="FAILED DAY LOW BREAKDOWN: NIFTY 25750 CE",
        summary="Bear Trap below Day Low",
        ltp=255.3,
        trigger_level=255.3,
        target_level=390.0,
        stop_loss=200.0,
        strike=25750.0,
        option_type="CE",
        contract_symbol="NFO:NIFTY26D2225750CE",
        underlying_spot=25842.65,
        metrics={
            "spot": 25842.65,
            "choch": True,
            "pdl_sweep": False,
            "day_low_sweep": True,
            "cpr_type": "NARROW",
            "cpr_data": {"bc": 26000.9, "tc": 26015.1, "pivot": 26008.0},
            "gex_call_wall": 26000.0,
            "gex_put_wall": 25800.0,
            "gamma_regime": "NEGATIVE_GAMMA_ACCELERATION",
            "delta": 0.62,
            "iv": 14.0,
        },
        actionable_plan={
            "action": "BULL CALL SPREAD",
            "instrument_type": "OPTION_SPREAD",
            "preferred_vehicle": "SPREAD_ONLY",
            "hedge_plan": {
                "preferred_vehicle": "SPREAD_ONLY",
                "net_debit_per_share": 145.65,
                "spread_stop_loss": 72.8,
                "booking_target_70": 253.7,
                "max_loss": 9467.0,
                "max_profit": 10033.0,
            },
        },
    )
    prompt = build_scrutiny_prompt(AlertScrutinyAuditor(), alert)
    assert "DAY_LOW_LIQUIDITY_SWEEP" in prompt
    assert "PDL_LIQUIDITY_SWEEP" not in prompt
    assert "1:1.06" in prompt
    assert "BELOW_CPR" in prompt
    assert "Call ₹26,000" in prompt
    assert "SETUP STYLE: REVERSAL" in prompt
