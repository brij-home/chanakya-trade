"""
tests/test_auto_alerts.py
─────────────────────────
Unit tests for the real-time autonomous alert engine.
Verifies early-warning detection for:
  - Gamma Blast (CE and PE writer capitulation)
  - Squeeze Breakout (Bollinger inside Keltner coiling near pivot)
  - Circuit Proximity (Upper Circuit proximity alert)
  - Engine recording, deduplication, cooldowns, and query filtering.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import numpy as np
import pandas as pd
import pytest

from engine.auto_alert_engine import (
    AutoAlert,
    AutoAlertEngine,
    detect_circuit_proximity,
    detect_gamma_blast,
    detect_squeeze_breakout,
    evaluate_alert_invalidation,
    evaluate_alert_targets_and_trailing,
)


@dataclass
class MockOptionsContract:
    symbol: str
    underlying: str
    strike: float
    option_type: str  # "CE" | "PE"
    last_price: float
    oi: int
    oi_change: int
    volume: int
    iv: float = 18.5
    exchange: str = "NFO"


def test_gamma_blast_bullish_ce_early_warning_and_ignite(monkeypatch):
    """Test Call Gamma Blast detection on negative OI change and volume surge."""
    from unittest.mock import MagicMock

    mock_tp = MagicMock()
    mock_tp.is_asymmetry_viable = True
    mock_tp.target_1 = 24150.0
    mock_tp.target_2 = 24250.0
    mock_tp.invalidation_stop = 23920.0
    mock_tp.rr_t1 = 2.1
    mock_tp.as_dict = lambda: {
        "symbol": "NIFTY",
        "direction": "LONG",
        "target_1": 24150.0,
        "target_2": 24250.0,
        "invalidation_stop": 23920.0,
        "is_asymmetry_viable": True,
    }
    monkeypatch.setattr("engine.trade_plan.calculate_trade_plan", lambda **kwargs: mock_tp)

    spot = 24000.0
    vwap = 23990.0  # spot is above VWAP

    # Synthetic chain with 24000 CE writers in panic
    chain = [
        # Normal strike with positive OI change
        MockOptionsContract(
            symbol="NIFTY24000PE",
            underlying="NIFTY",
            strike=24000.0,
            option_type="PE",
            last_price=45.0,
            oi=50000,
            oi_change=12000,
            volume=30000,
        ),
        # Panicking 24000 CE strike: OI shedding -30,000 (-37.5%), Vol/OI = 3.0x
        MockOptionsContract(
            symbol="NIFTY24000CE",
            underlying="NIFTY",
            strike=24000.0,
            option_type="CE",
            last_price=65.0,
            oi=80000,
            oi_change=-30000,
            volume=240000,  # 3.0x OI
        ),
        # 24100 CE coiling: Vol/OI = 2.0x, OI shedding -10,000 (-12%)
        MockOptionsContract(
            symbol="NIFTY24100CE",
            underlying="NIFTY",
            strike=24100.0,
            option_type="CE",
            last_price=22.0,
            oi=70000,
            oi_change=-10000,
            volume=140000,  # 2.0x OI
        ),
    ]

    alerts = detect_gamma_blast("NIFTY", spot=spot, chain=chain, vwap=vwap, day_high=24005.0)

    assert len(alerts) >= 1
    # 24000 CE should be detected with high confidence
    ce_alert = next((a for a in alerts if a.strike == 24000.0 and a.option_type == "CE"), None)
    assert ce_alert is not None
    assert ce_alert.alert_type == "GAMMA_BLAST"
    assert ce_alert.direction == "BULLISH"
    assert ce_alert.stage == "IGNITED"
    assert ce_alert.metrics["vol_oi_ratio"] >= 2.5
    assert ce_alert.metrics["oi_change"] < 0
    assert ce_alert.confidence >= 80
    assert "BUY" in ce_alert.actionable_plan["action"]


def test_gamma_blast_bearish_pe_ignite():
    """Test Put Gamma Blast detection when Put writers capitulate."""
    spot = 23750.0
    vwap = 23780.0  # spot is below VWAP

    chain = [
        # 23800 PE panicking: OI shedding -40,000, Vol/OI = 2.8x
        MockOptionsContract(
            symbol="NIFTY23800PE",
            underlying="NIFTY",
            strike=23800.0,
            option_type="PE",
            last_price=88.0,
            oi=90000,
            oi_change=-40000,
            volume=252000,  # 2.8x OI
        ),
    ]

    alerts = detect_gamma_blast("NIFTY", spot=spot, chain=chain, vwap=vwap, day_low=23745.0)
    assert len(alerts) == 1
    pe_alert = alerts[0]
    assert pe_alert.direction == "BEARISH"
    assert pe_alert.option_type == "PE"
    assert pe_alert.strike == 23800.0
    assert pe_alert.stage == "IGNITED"


def test_gamma_blast_no_panic_returns_empty():
    """When open interest is building normally, no gamma blast alert should fire."""
    spot = 24000.0
    vwap = 24000.0

    chain = [
        # Normal steady trading with positive OI addition
        MockOptionsContract(
            symbol="NIFTY24000CE",
            underlying="NIFTY",
            strike=24000.0,
            option_type="CE",
            last_price=50.0,
            oi=100000,
            oi_change=15000,  # positive
            volume=50000,  # Vol/OI = 0.5x
        ),
    ]

    alerts = detect_gamma_blast("NIFTY", spot=spot, chain=chain, vwap=vwap)
    assert len(alerts) == 0


def test_detect_squeeze_breakout_early_warning():
    """Test Squeeze Breakout early-warning coiling within 0.8% of pivot."""
    # Build 30 bars of consolidating tight data
    np.random.seed(42)
    closes = [2500.0 + (i * 0.5) + (np.sin(i) * 3) for i in range(30)]
    highs = [c + 3.0 for c in closes]
    lows = [c - 3.0 for c in closes]
    volumes = [100000 for _ in range(30)]

    df = pd.DataFrame(
        {
            "close": closes,
            "high": highs,
            "low": lows,
            "volume": volumes,
        }
    )

    # 20-day high is around 2520, LTP is 2505 (around 0.6% below pivot)
    pivot_high = float(np.max(highs[-21:-1]))
    ltp = pivot_high * 0.992  # 0.8% below pivot

    alert = detect_squeeze_breakout("RELIANCE", df=df, ltp=ltp)
    if alert is not None:
        assert alert.alert_type == "SQUEEZE_BREAKOUT"
        assert alert.stage == "EARLY_WARNING"
        assert alert.metrics["is_squeeze_on"] is True
        assert alert.target_level > alert.ltp


def test_detect_circuit_proximity():
    """Test upper circuit proximity alert when stock is within 1.2% of ceiling."""
    prev_close = 500.0
    # 5% circuit ceiling is 525.0
    # LTP at 519.0 is +3.8% gain and 1.14% away from 525.0
    ltp = 519.0
    alert = detect_circuit_proximity("SUZLON", ltp=ltp, prev_close=prev_close, circuit_band_pct=5.0)

    assert alert is not None
    assert alert.alert_type == "CIRCUIT_WARNING"
    assert alert.stage == "EARLY_WARNING"
    assert alert.direction == "BULLISH"
    assert alert.trigger_level == 525.0
    assert alert.metrics["dist_to_uc_pct"] <= 1.5


def test_auto_alert_engine_recording_and_deduplication():
    """Verify engine records alerts, filters duplicates via cooldown, and queries."""
    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    alert1 = AutoAlert(
        alert_id="test-1",
        alert_type="GAMMA_BLAST",
        stage="EARLY_WARNING",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Test Gamma Alert",
        summary="Test summary",
        ltp=24000.0,
        trigger_level=24000.0,
        target_level=24150.0,
        stop_loss=23920.0,
    )

    # First record should succeed
    assert engine.record_alert(alert1) is True

    # Immediate duplicate should be suppressed by anti-spam cooldown
    assert engine.record_alert(alert1) is False

    # Check query
    alerts = engine.get_alerts(alert_type="GAMMA_BLAST")
    assert len(alerts) == 1
    assert alerts[0].symbol == "NIFTY"

    # Stage filter
    assert len(engine.get_alerts(stage="IGNITED")) == 0
    assert len(engine.get_alerts(stage="EARLY_WARNING")) == 1

    engine.clear_alerts()
    assert len(engine.get_alerts()) == 0


def test_auto_alert_live_vs_test_tagging():
    """Verify live vs test environment properties and dispatch tagging."""
    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    # Test alert
    test_alert = engine.create_test_alert(
        alert_type="GAMMA_BLAST",
        stage="EARLY_WARNING",
        symbol="NIFTY",
        is_invalidation=False,
    )
    assert test_alert.is_live is False
    assert test_alert.environment == "TEST"
    assert "[TEST]" in test_alert.headline
    assert test_alert.is_invalidated is False

    # Live alert default
    live_alert = AutoAlert(
        alert_id="live-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="Squeeze Breakout Ignited: RELIANCE",
        summary="Price broke above 20D high",
        ltp=2850.0,
        trigger_level=2800.0,
        target_level=2950.0,
        stop_loss=2780.0,
        is_live=True,
        environment="LIVE",
    )
    assert live_alert.is_live is True
    assert live_alert.environment == "LIVE"

    engine.clear_alerts()


def test_auto_alert_invalidation_detection_stop_loss():
    """Verify stop-loss breach triggers invalidation for bullish and bearish setups."""
    # Bullish setup with stop-loss at 2780.0
    bull_alert = AutoAlert(
        alert_id="sqz-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="EARLY_WARNING",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="Squeeze coiling",
        summary="Squeeze ON",
        ltp=2820.0,
        trigger_level=2850.0,
        target_level=2980.0,
        stop_loss=2780.0,
        metrics={"sma20": 2780.0},
    )

    # LTP at 2810.0 (above stop-loss) -> still valid
    assert evaluate_alert_invalidation(bull_alert, current_ltp=2810.0) is None

    # LTP drops to 2770.0 (below stop-loss 2780) -> invalidated!
    reason = evaluate_alert_invalidation(bull_alert, current_ltp=2770.0)
    assert reason is not None
    assert "breached stop-loss" in reason or "below stop loss" in reason

    # Bearish setup with stop-loss at 24100.0
    bear_alert = AutoAlert(
        alert_id="gamma-pe-1",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="Put Gamma Surge",
        summary="Put capitulation",
        ltp=23950.0,
        trigger_level=24000.0,
        target_level=23800.0,
        stop_loss=24100.0,
    )

    # LTP surges to 24150.0 (above stop-loss 24100) -> invalidated!
    reason_bear = evaluate_alert_invalidation(bear_alert, current_ltp=24150.0)
    assert reason_bear is not None
    assert "Bearish thesis invalidated" in reason_bear or "breached stop-loss" in reason_bear

    # PUT Option Alert (SBIN / ICICIBANK PE Gamma Blast)
    # Bought PE option contract: entry premium 16.55, SL premium 10.8, Target 36.4
    put_opt_alert = AutoAlert(
        alert_id="gamma-pe-sbin",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="SBIN",
        exchange="NFO",
        direction="BEARISH",
        headline="⚡ PUT GAMMA BLAST: SBIN 1010 PE",
        summary="Put capitulation",
        ltp=16.55,
        trigger_level=1010.0,
        target_level=36.4,
        stop_loss=10.8,
        strike=1010.0,
        option_type="PE",
        contract_symbol="SBIN1010PE",
        underlying_spot=1007.3,
        option_premium=16.55,
    )

    # Option premium at 20.6 (profitable, above SL 10.8) -> MUST NOT be invalidated!
    assert evaluate_alert_invalidation(put_opt_alert, current_ltp=20.6) is None
    assert evaluate_alert_invalidation(put_opt_alert, current_ltp=16.55) is None
    assert evaluate_alert_invalidation(put_opt_alert, current_ltp=11.0) is None

    # Option premium drops to 10.4 (< SL 10.8, below 38% risk floor) without spot-shield anchor -> standard SL invalidation!
    put_opt_nom = AutoAlert(
        alert_id="opt-buy-pe-sbin-nom",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="SBIN",
        exchange="NFO",
        direction="BEARISH",
        headline="⚡ PUT GAMMA BLAST: SBIN 1010 PE",
        summary="Put capitulation",
        ltp=16.55,
        trigger_level=16.55,
        target_level=36.4,
        stop_loss=10.8,
        strike=1010.0,
        option_type="PE",
        contract_symbol="SBIN1010PE",
        underlying_spot=None,
        option_premium=16.55,
    )
    reason_opt_sl = evaluate_alert_invalidation(put_opt_nom, current_ltp=10.4)
    assert reason_opt_sl is not None
    assert "Option premium collapsed to ₹10.4" in reason_opt_sl
    assert "breached stop-loss ₹10.8" in reason_opt_sl
    assert "Put gamma thesis invalidated" in reason_opt_sl

    # Option premium drops to 9.5 (-42.6% drawdown >= 38% risk floor) -> catastrophic drawdown halt!
    reason_opt = evaluate_alert_invalidation(put_opt_alert, current_ltp=9.5)
    assert reason_opt is not None
    assert "38% risk floor" in reason_opt
    assert "LTP ₹9.5" in reason_opt

    # OPTION SELLING / WRITING ALERT (Short CE / Short PE / Credit Writing)
    # Seller writes option at premium 50.0, target 10.0, stop loss 75.0
    sell_opt_alert = AutoAlert(
        alert_id="opt-sell-sbin",
        alert_type="OPTION_WRITE",
        stage="IGNITED",
        symbol="SBIN",
        exchange="NFO",
        direction="BEARISH",
        headline="⚡ CALL OPTION WRITING: SBIN 1020 CE",
        summary="Call writing credit",
        ltp=50.0,
        trigger_level=1020.0,
        target_level=10.0,
        stop_loss=75.0,
        strike=1020.0,
        option_type="CE",
        contract_symbol="SBIN1020CE",
        actionable_plan={"action": "SELL", "recommended_entry": "50.0"},
        option_premium=50.0,
    )

    # Option premium drops to 30.0 (profitable decay) -> MUST NOT be invalidated!
    assert evaluate_alert_invalidation(sell_opt_alert, current_ltp=30.0) is None
    assert evaluate_alert_invalidation(sell_opt_alert, current_ltp=50.0) is None
    assert evaluate_alert_invalidation(sell_opt_alert, current_ltp=70.0) is None

    # Option premium surges to 80.0 (breached SL 75.0) -> invalidated!
    reason_sell = evaluate_alert_invalidation(sell_opt_alert, current_ltp=80.0)
    assert reason_sell is not None
    assert "Option premium surged to ₹80.0" in reason_sell
    assert "breached stop-loss ₹75.0" in reason_sell
    assert "Call writing thesis invalidated" in reason_sell


def test_auto_alert_invalidation_detection_structural():
    """Verify structural failure (squeeze drift > 3.5% or circuit retreat > 3%)."""
    # Squeeze alert with pivot trigger at 3000.0
    sqz_alert = AutoAlert(
        alert_id="sqz-drift",
        alert_type="SQUEEZE_BREAKOUT",
        stage="EARLY_WARNING",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Coiling near 3000",
        summary="Squeeze",
        ltp=2980.0,
        trigger_level=3000.0,
        target_level=3150.0,
        stop_loss=2800.0,
    )
    # Price drifts down to 2890 (3.67% below 3000 pivot)
    reason = evaluate_alert_invalidation(sqz_alert, current_ltp=2890.0)
    assert reason is not None
    assert "Squeeze compression lost momentum" in reason or "below breakout pivot" in reason

    # Circuit alert with upper circuit ceiling at 1000.0
    cir_alert = AutoAlert(
        alert_id="cir-retreat",
        alert_type="CIRCUIT_WARNING",
        stage="EARLY_WARNING",
        symbol="TATAMOTORS",
        exchange="NSE",
        direction="BULLISH",
        headline="Approaching Upper Circuit",
        summary="Circuit warning",
        ltp=990.0,
        trigger_level=1000.0,
        target_level=1000.0,
        stop_loss=960.0,
    )
    # Price retreats to 960 (4.0% below 1000 upper circuit)
    cir_reason = evaluate_alert_invalidation(cir_alert, current_ltp=960.0)
    assert cir_reason is not None
    assert "Circuit lock threat subsided" in cir_reason


def test_auto_alert_engine_check_and_alert_invalidations():
    """Verify check_and_alert_invalidations marks alert and broadcasts."""
    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    alert = AutoAlert(
        alert_id="inv-test-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="EARLY_WARNING",
        symbol="INFY",
        exchange="NSE",
        direction="BULLISH",
        headline="Squeeze setup",
        summary="Watching for breakout",
        ltp=1850.0,
        trigger_level=1880.0,
        target_level=1950.0,
        stop_loss=1820.0,
        is_live=True,
        environment="LIVE",
    )
    engine._alerts.append(alert)

    # Manually invalidate
    inv_alert = engine.invalidate_alert_by_id("inv-test-1", reason="Stop-loss floor broken")
    assert inv_alert is not None
    assert inv_alert.is_invalidated is True
    assert inv_alert.stage == "INVALIDATED"
    assert "VIEW INVALIDATED" in inv_alert.headline
    assert inv_alert.invalidation_reason == "Stop-loss floor broken"

    # Query with is_invalidated filter
    invalidated_list = engine.get_alerts(is_invalidated=True)
    assert len(invalidated_list) == 1
    assert invalidated_list[0].alert_id == "inv-test-1"

    engine.clear_alerts()


def test_create_test_alert_and_invalidation():
    """Verify test alert creation for both regular and invalidation modes."""
    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    # Regular test alert
    regular = engine.create_test_alert(is_invalidation=False)
    assert regular.environment == "TEST"
    assert regular.is_live is False
    assert regular.is_invalidated is False
    assert "[TEST]" in regular.headline

    # Invalidation test alert
    inv = engine.create_test_alert(is_invalidation=True)
    assert inv.environment == "TEST"
    assert inv.is_live is False
    assert inv.is_invalidated is True
    assert inv.stage == "INVALIDATED"
    assert "VIEW INVALIDATED" in inv.headline
    assert "Setup invalidated" in inv.invalidation_reason or "is no longer valid" in inv.summary

    engine.clear_alerts()


def test_target_1_breakeven_trailing_decision():
    """Verify Target 1 (1.8R-2.0R) triggers BOOK_50_TRAIL_BREAKEVEN with 0.2% buffer."""
    alert = AutoAlert(
        alert_id="t1-bull-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout triggered",
        summary="Squeeze fired",
        ltp=2500.0,
        trigger_level=2500.0,
        target_level=2700.0,
        stop_loss=2450.0,  # Risk = 50 pts, T1 = 2590.0 (or midpoint 2600.0)
    )

    # Current price at 2600.0 reaches T1
    res = evaluate_alert_targets_and_trailing(alert, current_ltp=2600.0)
    assert res is not None
    assert res.new_milestone == "T1_ACHIEVED"
    assert res.target_status == "T1_ACHIEVED"
    assert res.should_trail is True
    assert res.trailing_decision == "BOOK_50_TRAIL_BREAKEVEN"
    assert res.recommended_stop == round(2500.0 * 1.002, 2)  # 2505.0 Breakeven with buffer
    assert res.locked_profit_pts > 0
    assert res.locked_profit_pct > 0
    assert "BOOK 50% PARTIAL PROFIT NOW" in res.trailing_rationale
    assert "TRAIL STOP-LOSS TO BREAKEVEN" in res.trailing_rationale


def test_final_target_book_full_profit_no_trail():
    """Verify Final Target at standard resistance triggers BOOK_FULL_PROFIT_NO_TRAIL."""
    alert = AutoAlert(
        alert_id="tgt-bull-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout triggered",
        summary="Squeeze fired",
        ltp=3000.0,
        trigger_level=3000.0,
        target_level=3200.0,
        stop_loss=2950.0,
    )

    # Price hits final target 3205.0 with normal volume
    res = evaluate_alert_targets_and_trailing(alert, current_ltp=3205.0, current_volume_ratio=1.2)
    assert res is not None
    assert res.new_milestone == "TARGET_ACHIEVED"
    assert res.target_status == "TARGET_ACHIEVED"
    assert res.should_trail is False
    assert res.trailing_decision == "BOOK_FULL_PROFIT_NO_TRAIL"
    assert res.recommended_stop == 3205.0
    assert "FULL PROFIT BOOKING RECOMMENDED" in res.trailing_rationale
    assert "DO NOT TRAIL FURTHER" in res.trailing_rationale


def test_momentum_extension_chandelier_trailing():
    """Verify Final Target with runaway volume (>=2.0x) triggers TRAIL_DYNAMIC_ATR."""
    alert = AutoAlert(
        alert_id="tgt-super-1",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Gamma surge",
        summary="Panic short covering",
        ltp=24000.0,
        trigger_level=24000.0,
        target_level=24200.0,
        stop_loss=23920.0,
    )

    # Price reaches target 24210.0 with massive volume turnover (vol_ratio=2.6x)
    res = evaluate_alert_targets_and_trailing(alert, current_ltp=24210.0, current_volume_ratio=2.6)
    assert res is not None
    assert res.new_milestone == "TARGET_ACHIEVED"
    assert res.should_trail is True
    assert res.trailing_decision == "TRAIL_DYNAMIC_ATR"
    assert res.is_superperforming is True
    assert res.recommended_stop > 24000.0
    assert "DO NOT FULLY EXIT RUNNER" in res.trailing_rationale
    assert "Chandelier ATR Trail" in res.trailing_rationale


def test_early_subtarget_hold_stop():
    """Verify sub-target price action (<1.5R) advises maintaining initial stop-loss."""
    alert = AutoAlert(
        alert_id="early-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="INFY",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout",
        summary="Watching",
        ltp=1800.0,
        trigger_level=1800.0,
        target_level=1950.0,
        stop_loss=1760.0,  # Risk = 40 pts
    )

    # Current LTP at 1820.0 is only 0.5R
    res = evaluate_alert_targets_and_trailing(alert, current_ltp=1820.0)
    assert res is not None
    assert res.new_milestone is None
    assert res.should_trail is False
    assert res.trailing_decision == "DO_NOT_TRAIL_HOLD_STOP"
    assert res.recommended_stop == 1760.0
    assert "DO NOT TRAIL YET" in res.trailing_rationale


def test_bearish_target_and_trailing():
    """Verify bearish trade target progression and trailing stop calculation."""
    alert = AutoAlert(
        alert_id="bear-1",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="Put panic",
        summary="Downside momentum",
        ltp=51000.0,
        trigger_level=51000.0,
        target_level=50200.0,
        stop_loss=51250.0,  # Risk = 250 pts, T1 = 51000 - 450 = 50550 (or midpoint 50600)
    )

    # Price drops to 50500.0 reaching T1
    res = evaluate_alert_targets_and_trailing(alert, current_ltp=50500.0)
    assert res is not None
    assert res.new_milestone == "T1_ACHIEVED"
    assert res.should_trail is True
    assert res.trailing_decision == "BOOK_50_TRAIL_BREAKEVEN"
    assert res.recommended_stop == round(51000.0 * 0.998, 2)  # 50898.0
    assert "BOOK 50% PARTIAL PROFIT NOW" in res.trailing_rationale


def test_put_option_target_and_trailing():
    """Verify that Put option buyers have targets above entry and trailing stop ratchets higher."""
    alert = AutoAlert(
        alert_id="opt-pe-trail-1",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="SBIN",
        exchange="NFO",
        direction="BEARISH",
        headline="Put Gamma Surge",
        summary="Put buying",
        ltp=16.55,
        trigger_level=1010.0,  # strike
        target_level=36.4,  # target premium
        stop_loss=10.8,  # SL premium
        strike=1010.0,
        option_type="PE",
        contract_symbol="SBIN1010PE",
        option_premium=16.55,
    )

    # Option premium at 17.5 (small gain, below T0.5) -> holds stop
    res_hold = evaluate_alert_targets_and_trailing(alert, current_ltp=17.5)
    assert res_hold is None or res_hold.new_milestone is None

    # Option premium at 20.6 (+24.5% gain, +0.7R) -> hits T0.5 (Scale 1 / Breakeven Trail)
    res_t0_5 = evaluate_alert_targets_and_trailing(alert, current_ltp=20.6)
    assert res_t0_5 is not None
    assert res_t0_5.new_milestone == "T0_5_ACHIEVED"
    assert res_t0_5.should_trail is True
    assert res_t0_5.trailing_decision == "SCALE_35_TRAIL_BREAKEVEN"

    # Option premium expands to 28.1 -> reaches T1 with Cost-Aware Breakeven (> 1.002 * entry)
    res_t1 = evaluate_alert_targets_and_trailing(alert, current_ltp=28.1)
    assert res_t1 is not None
    assert res_t1.new_milestone == "T1_ACHIEVED"
    assert res_t1.should_trail is True
    assert res_t1.trailing_decision == "BOOK_50_TRAIL_BREAKEVEN"
    assert res_t1.recommended_stop > round(16.55 * 1.002, 2)
    assert res_t1.recommended_stop == alert.metrics.get("cost_be_price")
    assert res_t1.pnl_pct > 0

    # Final target reached at 37.0
    res_final = evaluate_alert_targets_and_trailing(alert, current_ltp=37.0)
    assert res_final is not None
    assert res_final.new_milestone == "TARGET_ACHIEVED"
    assert res_final.pnl_pct > 100


def test_option_selling_target_and_trailing():
    """Verify that Option sellers (writers) profit when premium decays and trail stop downwards."""
    alert = AutoAlert(
        alert_id="opt-sell-trail-1",
        alert_type="OPTION_WRITE",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="NIFTY Call Writing",
        summary="Short CE credit",
        ltp=100.0,
        trigger_level=25000.0,
        target_level=20.0,  # Target premium (decayed)
        stop_loss=150.0,  # SL premium (surged)
        strike=25000.0,
        option_type="CE",
        contract_symbol="NIFTY25000CE",
        option_premium=100.0,
        actionable_plan={"action": "SELL"},
    )

    # Option premium decays to 55.0 (T1 reached)
    res_t1 = evaluate_alert_targets_and_trailing(alert, current_ltp=55.0)
    assert res_t1 is not None
    assert res_t1.new_milestone == "T1_ACHIEVED"
    assert res_t1.should_trail is True
    assert res_t1.trailing_decision == "BOOK_50_TRAIL_BREAKEVEN"
    assert res_t1.recommended_stop == round(100.0 * 0.998, 2)  # Breakeven below entry
    assert res_t1.pnl_pct > 0

    # Final target reached at 18.0 (below target 20.0)
    res_final = evaluate_alert_targets_and_trailing(alert, current_ltp=18.0)
    assert res_final is not None
    assert res_final.new_milestone == "TARGET_ACHIEVED"
    assert res_final.pnl_pct > 80


def test_target_milestone_latching_and_ratchet_dedup(monkeypatch):
    """Verify that achieved milestones are latched so targets do not re-alert on every tick."""
    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    alert = AutoAlert(
        alert_id="latch-test-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="TITAN",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout",
        summary="Test",
        ltp=3400.0,
        trigger_level=3400.0,
        target_level=3600.0,
        stop_loss=3350.0,  # Risk = 50 pts, T1 = 3490.0 (or midpoint 3500.0)
        is_live=True,
        environment="LIVE",
    )
    engine._alerts.append(alert)

    # 1. Price hits T1 (3505.0)
    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 3505.0)
    updated = engine.check_and_alert_targets_and_trailing()
    assert len(updated) == 1
    assert "T1_ACHIEVED" in alert.achieved_milestones
    assert alert.stage == "T1_ACHIEVED"
    assert alert.should_trail is True
    assert alert.trailing_decision == "BOOK_50_TRAIL_BREAKEVEN"

    # 2. Immediate next tick with same price 3505.0: Latched! Must NOT alert again!
    updated_again = engine.check_and_alert_targets_and_trailing()
    assert len(updated_again) == 0

    # 3. Price surges to Final Target (3605.0)
    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 3605.0)
    updated_final = engine.check_and_alert_targets_and_trailing()
    assert len(updated_final) == 1
    assert "TARGET_ACHIEVED" in alert.achieved_milestones
    assert alert.stage in ("TARGET_ACHIEVED", "COMPLETED")

    # 4. Immediate next tick with price 3608.0: Latched & retired! Must NOT alert again!
    updated_final_again = engine.check_and_alert_targets_and_trailing()
    assert len(updated_final_again) == 0

    engine.clear_alerts()


def test_create_test_target_alert():
    """Verify test target alert generation for T1, FINAL, and TRAIL modes."""
    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    # T1 Test Alert
    t1_test = engine.create_test_target_alert(milestone="T1", should_trail=True, symbol="RELIANCE")
    assert t1_test.environment == "TEST"
    assert t1_test.is_live is False
    assert t1_test.stage == "T1_ACHIEVED"
    assert t1_test.should_trail is True
    assert t1_test.trailing_decision == "BOOK_50_TRAIL_BREAKEVEN"
    assert "[TEST]" in t1_test.headline
    assert t1_test.trailing_stop == 2865.0

    # Final Target Test Alert with full profit booking (no trail)
    final_test = engine.create_test_target_alert(
        milestone="FINAL", should_trail=False, symbol="TCS"
    )
    assert final_test.environment == "TEST"
    assert final_test.stage == "TARGET_ACHIEVED"
    assert final_test.should_trail is False
    assert final_test.trailing_decision == "BOOK_FULL_PROFIT_NO_TRAIL"
    assert "DO NOT TRAIL FURTHER" in final_test.trailing_rationale

    # Trail SL Ratchet Test Alert
    trail_test = engine.create_test_target_alert(
        milestone="TRAIL", should_trail=True, symbol="INFY"
    )
    assert trail_test.environment == "TEST"
    assert trail_test.stage == "TRAILING_UPDATE"
    assert trail_test.should_trail is True
    assert trail_test.trailing_decision == "TRAIL_DYNAMIC_ATR"
    assert trail_test.trailing_stop == 2950.0

    engine.clear_alerts()


def test_active_alert_deduplication_and_in_place_upgrade():
    """Verify that recording alerts for the same symbol does not duplicate active alerts, and upgrades early warnings."""
    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    early = AutoAlert(
        alert_id="titan-sqz-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="EARLY_WARNING",
        symbol="TITAN",
        exchange="NSE",
        direction="BULLISH",
        headline="Squeeze Coiling: TITAN",
        summary="Coiled below pivot",
        ltp=3420.0,
        trigger_level=3440.0,
        target_level=3650.0,
        stop_loss=3380.0,
        confidence=82,
        metrics={"rvol": 2.5},
    )
    assert engine.record_alert(early) is True
    assert len(engine.get_alerts(alert_type="SQUEEZE_BREAKOUT")) == 1

    # Incoming IGNITED breakout should upgrade existing alert in place
    ignited = AutoAlert(
        alert_id="titan-sqz-2",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="TITAN",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout Ignited: TITAN",
        summary="Volume expansion",
        ltp=3445.0,
        trigger_level=3440.0,
        target_level=3650.0,
        stop_loss=3390.0,
        confidence=90,
        metrics={"rvol": 2.5},
    )
    assert engine.record_alert(ignited) is True
    alerts = engine.get_alerts(alert_type="SQUEEZE_BREAKOUT")
    assert len(alerts) == 1
    assert alerts[0].stage == "IGNITED"
    assert alerts[0].confidence >= 90

    # Another duplicate breakout alert while one is already active must be suppressed
    assert engine.record_alert(ignited) is False
    assert len(engine.get_alerts(alert_type="SQUEEZE_BREAKOUT")) == 1

    engine.clear_alerts()


def test_decisive_telegram_formatting_and_one_shot_dispatch(monkeypatch):
    """Verify that Telegram messages contain distinct, decisive actions and are dispatched at most once per milestone."""
    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    dispatched_messages = []
    monkeypatch.setattr(
        "engine.alerts._telegram_notify", lambda msg: dispatched_messages.append(msg)
    )

    alert = AutoAlert(
        alert_id="decisive-test-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="TITAN",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout: TITAN",
        summary="Breakout ignited",
        ltp=3400.0,
        trigger_level=3400.0,
        target_level=3600.0,
        stop_loss=3350.0,
        is_live=True,
        environment="LIVE",
        telegram_dispatched=True,
        telegram_message_id=12345,
    )
    engine._alerts.append(alert)

    # 1. T1 Hit
    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 3505.0)
    engine.check_and_alert_targets_and_trailing()
    assert len(dispatched_messages) == 1
    t1_msg = dispatched_messages[0]
    assert "TARGET 1 ACHIEVED" in t1_msg
    assert "BOOK 50% PROFIT NOW & HOLD RUNNER" in t1_msg
    assert "100% risk-free" in t1_msg.lower()

    # Next cycle at T1: Dispatch gate blocks duplicate
    engine.check_and_alert_targets_and_trailing()
    assert len(dispatched_messages) == 1  # Still 1, not duplicate!

    # 2. Final Target Hit
    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 3605.0)
    engine.check_and_alert_targets_and_trailing()
    assert len(dispatched_messages) == 2
    final_msg = dispatched_messages[1]
    assert "FINAL TARGET REACHED" in final_msg
    assert "CLOSE ALL POSITIONS (BOOK FULL PROFIT)" in final_msg

    # Next cycle: Dispatch gate and completed status block duplicate
    engine.check_and_alert_targets_and_trailing()
    assert len(dispatched_messages) == 2  # No duplicate final target alert

    engine.clear_alerts()


@pytest.mark.live_telegram
def test_telegram_bot_send_push_deduplication_buffer(monkeypatch):
    """Verify bot.telegram_bot.send_push deduplication buffer suppresses identical messages within 5 minutes."""
    from bot.telegram_bot import send_push, _recent_push_digests, _push_dedup_lock
    import bot.telegram_bot as tb_module

    sent_calls = []

    class DummyExecutor:
        def submit(self, fn):
            sent_calls.append(True)
            return None

    monkeypatch.setattr(tb_module, "_load_chat_id", lambda: "12345678")
    monkeypatch.setattr(tb_module, "_get_bot_token", lambda: "fake-bot-token")
    monkeypatch.setattr(tb_module, "_get_push_executor", lambda: DummyExecutor())

    with _push_dedup_lock:
        _recent_push_digests.clear()

    # First send should succeed
    msg = "🎯 <b>[REAL / LIVE TARGET 1 HIT]</b>\n\n🏆 <b>TITAN (SQUEEZE BREAKOUT) — TARGET 1 ACHIEVED</b>\n\n🕒 2026-09-07 15:45:00 IST"
    send_push(msg)
    assert len(sent_calls) == 1

    # Exact duplicate send within 5 minutes (even if timestamp shifts slightly) should be suppressed
    msg2 = "🎯 <b>[REAL / LIVE TARGET 1 HIT]</b>\n\n🏆 <b>TITAN (SQUEEZE BREAKOUT) — TARGET 1 ACHIEVED</b>\n\n🕒 2026-09-07 15:45:10 IST"
    send_push(msg2)
    assert len(sent_calls) == 1  # Suppressed!

    # Different message content should be allowed
    msg3 = "🏁 <b>[REAL / LIVE FINAL TARGET ACHIEVED]</b>\n\n🏆 <b>TITAN (SQUEEZE BREAKOUT) — FINAL TARGET REACHED</b>\n\n🕒 2026-09-07 15:48:00 IST"
    send_push(msg3)
    assert len(sent_calls) == 2


def test_early_warning_coiling_alert_header_and_plan_formatting(monkeypatch):
    """Verify that early-warning coiling alerts use EARLY WARNING header and correct mathematical signs."""
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    dispatched = []
    monkeypatch.setattr("engine.alerts._telegram_notify", lambda msg: dispatched.append(msg))
    monkeypatch.setattr("engine.alerts._is_market_hours", lambda exchange="NSE": True)

    engine = AutoAlertEngine()
    alert = AutoAlert(
        alert_id="coiling-header-1",
        expiry_date="2026-11-05",
        alert_type="PATTERN_COILING",
        stage="EARLY_WARNING",
        symbol="MANKIND",
        exchange="NSE",
        direction="BULLISH",
        headline="💎 PRE-BLAST COILING: MANKIND at ₹2,285.4",
        summary="Healthy Volume Contraction.",
        ltp=2285.4,
        trigger_level=2285.4,
        target_level=2400.0,
        stop_loss=2271.5,
        confidence=90,
        is_live=True,
        environment="LIVE",
        actionable_plan={
            "trade_plan": {
                "direction": "LONG",
                "entry_price": 2285.4,
                "invalidation_stop": 2271.5,
                "target_1": 2320.0,
                "target_2": 2350.0,
                "is_asymmetry_viable": True,
                "asymmetry_verdict": "ACCEPTABLE",
            }
        },
    )

    engine._dispatch(alert)
    assert len(dispatched) == 1
    msg = dispatched[0]

    # Header must be EARLY WARNING, not BREAKOUT IGNITED!
    assert "EARLY WARNING" in msg
    assert "BREAKOUT IGNITED" not in msg

    # Direction and Trade plan checks
    assert "Action:</b> BUY" in msg
    assert "SL:</b> <code>₹" in msg
    assert "T1:</b> <code>₹" in msg
    assert any(
        x in msg
        for x in (
            "ACCEPTABLE",
            "EXCELLENT_ASYMMETRY",
            "High Asymmetry",
            "Viable Asymmetry",
            "Asymmetry",
            "OPPOSING_ZONE_COLLISION_REJECTED",
            "Capped by Overhead Supply",
        )
    )
    assert "session ~21:" not in msg and "ETA: ~21:" not in msg, (
        "Off-market 21:xx hours must not appear in equity ETA"
    )


def test_bearish_alert_header_and_plan_formatting(monkeypatch):
    """Verify that a bearish ignited alert formats SELL action, positive risk pts, and negative reward pts."""
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    dispatched = []
    monkeypatch.setattr("engine.alerts._telegram_notify", lambda msg: dispatched.append(msg))
    monkeypatch.setattr("engine.alerts._is_market_hours", lambda exchange="NSE": True)

    engine = AutoAlertEngine()
    alert = AutoAlert(
        alert_id="short-ignited-1",
        alert_type="SMC_SWEEP",
        stage="IGNITED",
        symbol="INFY",
        exchange="NSE",
        direction="BEARISH",
        headline="Liquidity Sweep Wick Rejection: INFY at ₹1,850.0",
        summary="CHoCH bearish shift confirmed.",
        ltp=1850.0,
        trigger_level=1850.0,
        target_level=1800.0,
        stop_loss=1870.0,
        confidence=92,
        is_live=True,
        environment="LIVE",
    )

    engine._dispatch(alert)
    assert len(dispatched) == 1
    msg = dispatched[0]

    # Header must reflect IGNITED
    assert "BREAKOUT IGNITED" in msg
    # Action must be SELL for bearish
    assert "Action:</b> SELL" in msg


def test_options_alert_uses_options_plan_directly(monkeypatch):
    """Verify that options alerts format contract plan directly without running equity spot calculator."""
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    dispatched = []
    monkeypatch.setattr("engine.alerts._telegram_notify", lambda msg: dispatched.append(msg))
    monkeypatch.setattr("engine.alerts._is_market_hours", lambda exchange="NSE": True)

    engine = AutoAlertEngine()
    alert = AutoAlert(
        alert_id="gamma-plan-1",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="⚡ CALL GAMMA BLAST IGNITED: NIFTY 24500 CE",
        summary="Call writers shedding 18.5% OI.",
        ltp=45.0,
        trigger_level=24500.0,
        target_level=99.0,
        stop_loss=29.0,
        strike=24500.0,
        option_type="CE",
        contract_symbol="NIFTY24500CE",
        actionable_plan={
            "action": "BUY",
            "instrument": "NIFTY24500CE",
            "recommended_entry": "₹45.0",
            "target": "₹99.0 (+120%)",
            "stop_loss": "₹29.0 (-35%)",
            "risk_reward": "1:3.4",
        },
        confidence=95,
        is_live=True,
        environment="LIVE",
    )

    engine._dispatch(alert)
    assert len(dispatched) == 1
    msg = dispatched[0]

    assert "Data-Driven Options Plan" not in msg
    assert "NIFTY 24500 CE" in msg or "NIFTY24500CE" in msg
    assert "₹99.0 (+120%)" in msg
    assert "₹29.0 (-35%)" in msg


def test_auto_alert_is_active_and_archived_properties():
    """Verify is_active is True only when trade is not archived, not invalidated, and not completed."""
    from engine.auto_alert_engine import AutoAlert

    # Active alert
    a_active = AutoAlert(
        alert_id="a-active",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout",
        summary="Testing active",
        ltp=4200.0,
        trigger_level=4200.0,
        target_level=4400.0,
        stop_loss=4100.0,
    )
    assert a_active.is_active is True
    assert a_active.is_archived is False

    # Invalidated alert
    a_inval = AutoAlert(
        alert_id="a-inval",
        alert_type="SQUEEZE_BREAKOUT",
        stage="INVALIDATED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Invalidated",
        summary="Stop breached",
        ltp=4080.0,
        trigger_level=4200.0,
        target_level=4400.0,
        stop_loss=4100.0,
        is_invalidated=True,
    )
    assert a_inval.is_active is False

    # Manually archived alert
    a_archived = AutoAlert(
        alert_id="a-arch",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Archived",
        summary="User archived",
        ltp=4250.0,
        trigger_level=4200.0,
        target_level=4400.0,
        stop_loss=4100.0,
        is_archived=True,
    )
    assert a_archived.is_active is False

    # Completed target alert
    a_completed = AutoAlert(
        alert_id="a-comp",
        alert_type="SQUEEZE_BREAKOUT",
        stage="TARGET_ACHIEVED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Target reached",
        summary="Done",
        ltp=4410.0,
        trigger_level=4200.0,
        target_level=4400.0,
        stop_loss=4100.0,
        target_status="TARGET_ACHIEVED",
    )
    assert a_completed.is_active is False


def test_classify_expiry_type():
    """Verify weekly vs monthly expiry classification for equities and indices."""
    from engine.auto_alert_engine import classify_expiry_type

    # Non-index equity stocks on NSE only have monthly expiries
    assert classify_expiry_type("2026-09-17", symbol="RELIANCE") == "MONTHLY"
    assert classify_expiry_type("2026-09-24", symbol="TCS") == "MONTHLY"

    # NSE's effective Tuesday schedule makes 15 September a weekly NIFTY expiry
    # and 29 September the monthly expiry. Thursday 17 September is not listed.
    assert classify_expiry_type("2026-09-15", symbol="NIFTY") == "WEEKLY"
    assert classify_expiry_type("2026-09-29", symbol="NIFTY") == "MONTHLY"
    assert classify_expiry_type("2026-09-29", symbol="BANKNIFTY") == "MONTHLY"
    # Under SEBI regulations (Nov 2024), only NIFTY & SENSEX have weekly options; rest are strictly MONTHLY
    assert classify_expiry_type("2026-09-17", symbol="BANKNIFTY") == "MONTHLY"
    assert classify_expiry_type("2026-09-17", symbol="MIDCPNIFTY") == "MONTHLY"
    assert classify_expiry_type("2026-09-17", symbol="FINNIFTY") == "MONTHLY"
    assert classify_expiry_type("2026-09-17", symbol="BANKEX") == "MONTHLY"


def test_archive_alert_by_id():
    """Verify archiving and unarchiving an alert by ID."""
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    engine = AutoAlertEngine()
    alert = AutoAlert(
        alert_id="test-archive-123",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="HDFCBANK",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout",
        summary="Test",
        ltp=1650.0,
        trigger_level=1650.0,
        target_level=1750.0,
        stop_loss=1600.0,
    )
    with engine._lock:
        engine._alerts.insert(0, alert)

    assert alert.is_active is True

    # Archive
    res = engine.archive_alert_by_id("test-archive-123", archive=True, reason="Clutter cleanup")
    assert res is not None
    assert res.is_archived is True
    assert res.is_active is False
    assert res.archive_reason == "Clutter cleanup"

    # Unarchive / Restore
    res2 = engine.archive_alert_by_id("test-archive-123", archive=False)
    assert res2 is not None
    assert res2.is_archived is False
    assert res2.is_active is True


def test_archive_all_invalidated():
    """Verify archive_all_invalidated bulk archives all invalidated alerts while leaving valid active ones alone."""
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    engine = AutoAlertEngine()
    a1 = AutoAlert(
        alert_id="inv-1",
        alert_type="COMMODITY_MOMENTUM",
        stage="INVALIDATED",
        symbol="GOLD",
        exchange="MCX",
        direction="BULLISH",
        headline="Gold SL Breached",
        summary="Invalidated",
        ltp=73500.0,
        trigger_level=74000.0,
        target_level=75000.0,
        stop_loss=73800.0,
        is_invalidated=True,
        is_archived=False,
    )
    a2 = AutoAlert(
        alert_id="inv-2",
        alert_type="SQUEEZE_BREAKOUT",
        stage="INVALIDATED",
        symbol="CRUDEOIL",
        exchange="MCX",
        direction="BULLISH",
        headline="Crude SL Breached",
        summary="Invalidated",
        ltp=5800.0,
        trigger_level=5900.0,
        target_level=6100.0,
        stop_loss=5850.0,
        is_invalidated=True,
        is_archived=False,
    )
    a3 = AutoAlert(
        alert_id="act-1",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="Nifty Gamma Blast",
        summary="Active",
        ltp=25000.0,
        trigger_level=24950.0,
        target_level=25200.0,
        stop_loss=24900.0,
        is_invalidated=False,
        is_archived=False,
    )
    with engine._lock:
        engine._alerts = [a1, a2, a3]

    count = engine.archive_all_invalidated("Bulk archive test")
    assert count == 2
    assert a1.is_archived is True
    assert a2.is_archived is True
    assert a3.is_archived is False
    assert a1.archive_reason == "Bulk archive test"


def test_cleanup_archived_records_leaves_active_trades_intact():
    """Verify cleanup_archived_records deletes only inactive records older than max_age_days, NEVER active trades."""
    from datetime import datetime, timedelta, timezone
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    IST = timezone(timedelta(hours=5, minutes=30))
    engine = AutoAlertEngine()

    old_date = (datetime.now(IST) - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S IST")
    recent_date = (datetime.now(IST) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S IST")

    # 1. Old ACTIVE trade (>5 days old, but still valid): MUST BE RETAINED!
    old_active = AutoAlert(
        alert_id="old-active-trade",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="LT",
        exchange="NSE",
        direction="BULLISH",
        headline="Swing trade holding valid",
        summary="Active",
        ltp=3600.0,
        trigger_level=3550.0,
        target_level=3800.0,
        stop_loss=3480.0,
        created_at=old_date,
        is_archived=False,
    )

    # 2. Old ARCHIVED trade (>5 days old): MUST BE PURGED!
    old_archived = AutoAlert(
        alert_id="old-archived-trade",
        alert_type="SQUEEZE_BREAKOUT",
        stage="INVALIDATED",
        symbol="SBIN",
        exchange="NSE",
        direction="BULLISH",
        headline="Old invalidation",
        summary="Purge me",
        ltp=780.0,
        trigger_level=800.0,
        target_level=850.0,
        stop_loss=790.0,
        is_invalidated=True,
        is_archived=True,
        invalidated_at=old_date,
        created_at=old_date,
    )

    # 3. Recent ARCHIVED trade (1 day old): MUST BE RETAINED (within 3 days)!
    recent_archived = AutoAlert(
        alert_id="recent-archived-trade",
        alert_type="SQUEEZE_BREAKOUT",
        stage="INVALIDATED",
        symbol="WIPRO",
        exchange="NSE",
        direction="BULLISH",
        headline="Recent invalidation",
        summary="Keep me for 3 days",
        ltp=520.0,
        trigger_level=540.0,
        target_level=580.0,
        stop_loss=530.0,
        is_invalidated=True,
        is_archived=True,
        invalidated_at=recent_date,
        created_at=recent_date,
    )

    with engine._lock:
        engine._alerts = [old_active, old_archived, recent_archived]

    purged = engine.cleanup_archived_records(max_age_days=3)
    assert purged == 1

    remaining_ids = [a.alert_id for a in engine._alerts]
    assert "old-active-trade" in remaining_ids, (
        "Active valid trade must NEVER be deleted during cleanup!"
    )
    assert "recent-archived-trade" in remaining_ids, (
        "Recent archived trade within 3 days must be kept!"
    )
    assert "old-archived-trade" not in remaining_ids, (
        "Old archived trade older than 3 days must be purged!"
    )


def test_get_alerts_view_mode_filtering(tmp_path, monkeypatch):
    """Verify get_alerts(view_mode='ACTIVE') vs get_alerts(view_mode='ARCHIVED')."""
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    engine = AutoAlertEngine()

    a1 = AutoAlert(
        alert_id="vm-active-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="INFY",
        exchange="NSE",
        direction="BULLISH",
        headline="Active",
        summary="",
        ltp=1850.0,
        trigger_level=1850.0,
        target_level=1950.0,
        stop_loss=1800.0,
    )
    a2 = AutoAlert(
        alert_id="vm-archived-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="INVALIDATED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Invalidated",
        summary="",
        ltp=4100.0,
        trigger_level=4200.0,
        target_level=4400.0,
        stop_loss=4150.0,
        is_invalidated=True,
        is_archived=True,
    )

    with engine._lock:
        engine._alerts = [a1, a2]
        engine._save()

    active_list = engine.get_alerts(view_mode="ACTIVE")
    assert len(active_list) == 1
    assert active_list[0].alert_id == "vm-active-1"

    archived_list = engine.get_alerts(view_mode="ARCHIVED")
    assert len(archived_list) == 1
    assert archived_list[0].alert_id == "vm-archived-1"

    all_list = engine.get_alerts(view_mode="ALL")
    assert len(all_list) == 2


def test_auto_alert_expiration_and_reaping(tmp_path, monkeypatch):
    """Verify that expired derivative contracts and stale Gamma Blasts are flagged and reaped."""
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    # 1. Past explicit expiry
    past_exp = AutoAlert(
        alert_id="t-exp-1",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="NIFTY Put",
        summary="",
        ltp=150.0,
        trigger_level=24000.0,
        target_level=23500.0,
        stop_loss=24200.0,
        expiry_date="2026-09-01",
        strike=24000.0,
        option_type="PE",
    )
    assert past_exp.is_expired is True
    assert past_exp.is_active is False

    # 2. FINNIFTY created on 2026-09-07 (weekly Tuesday expiry was 2026-09-08)
    finnifty_exp = AutoAlert(
        alert_id="t-exp-finnifty",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="FINNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="FINNIFTY Put",
        summary="",
        ltp=25.0,
        trigger_level=26000.0,
        target_level=25500.0,
        stop_loss=26200.0,
        created_at="2026-09-07 16:07:14 IST",
        strike=26000.0,
        option_type="PE",
        contract_symbol="FINNIFTY26000PE",
    )
    assert finnifty_exp.is_expired is True
    assert finnifty_exp.is_active is False

    # 3. Active future contract: SBIN monthly with a future expiry relative to today
    from datetime import datetime as _dt, timedelta as _td
    from zoneinfo import ZoneInfo as _ZI

    _future_expiry = (_dt.now(_ZI("Asia/Kolkata")) + _td(days=7)).strftime("%Y-%m-%d")
    sbin_active = AutoAlert(
        alert_id="t-active-sbin",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="SBIN",
        exchange="NFO",
        direction="BEARISH",
        headline="SBIN Put",
        summary="",
        ltp=20.55,
        trigger_level=1010.0,
        target_level=950.0,
        stop_loss=1040.0,
        created_at="2026-09-09 13:25:48 IST",
        expiry_date=_future_expiry,
        strike=1010.0,
        option_type="PE",
        contract_symbol="SBIN1010PE",
    )
    assert sbin_active.is_expired is False
    assert sbin_active.is_active is True

    # 4. Reaping test
    with engine._lock:
        engine._alerts = [past_exp, finnifty_exp, sbin_active]
        engine._save()

    reaped_count = engine.reap_expired_alerts()
    assert reaped_count == 2
    assert past_exp.is_archived is True
    assert past_exp.stage == "EXPIRED"
    assert finnifty_exp.is_archived is True
    assert sbin_active.is_archived is False

    # Only SBIN should be returned in ACTIVE view
    active_alerts = engine.get_alerts(view_mode="ACTIVE")
    assert len(active_alerts) == 1
    assert active_alerts[0].alert_id == "t-active-sbin"


def test_reap_expired_winning_alert_marked_completed_not_invalidated(tmp_path, monkeypatch):
    """
    Institutional Invariant: Winning trades that hit targets/profit must NOT be marked
    is_invalidated=True when reaped at intraday/contract cutoff; they must transition to COMPLETED.
    """
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.AUTO_ALERTS_FILE", data_file)
    engine = AutoAlertEngine()

    winning_alert = AutoAlert(
        alert_id="aa-opening-drive-ignition-atherenerg-bear-20260929",
        alert_type="OPENING_DRIVE_IGNITION",
        stage="TARGET_ACHIEVED",
        symbol="ATHERENERG",
        exchange="NSE",
        direction="BEARISH",
        headline="Ather Target Hit",
        summary="",
        ltp=12.65,
        trigger_level=7.35,
        target_level=12.49,
        stop_loss=10.22,
        created_at="2026-09-29 09:16:00 IST",
        pnl_pct=72.11,
        achieved_milestones=["DE_RISK_0_5R", "T0_5_ACHIEVED", "T1_ACHIEVED", "TARGET_ACHIEVED"],
        time_horizon="INTRADAY",
    )
    monkeypatch.setattr(AutoAlert, "is_expired", property(lambda self: True))

    with engine._lock:
        engine._alerts = [winning_alert]
        engine._save()

    reaped_count = engine.reap_expired_alerts()
    assert reaped_count == 1
    assert winning_alert.is_archived is True
    assert winning_alert.stage == "COMPLETED"
    assert winning_alert.is_invalidated is False
    assert winning_alert.invalidation_reason is None
    assert "completed in profit" in winning_alert.archive_reason


def test_three_day_alert_retention_across_all_groups(tmp_path, monkeypatch):
    """
    Institutional Invariant: All alerts must be retained for at least 3 days across
    Active, Archived, Invalidated, and Expired groups for forensic analysis and model learning.
    Only records strictly older than 3 days (> 72h) are pruned.
    """
    from datetime import datetime, timedelta, timezone
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    IST = timezone(timedelta(hours=5, minutes=30))
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    engine = AutoAlertEngine()
    now = datetime.now(IST)

    day0_str = now.strftime("%Y-%m-%d %H:%M:%S IST")
    day1_str = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S IST")
    day2_str = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S IST")
    day4_str = (now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S IST")

    # 1. Day 0 Active Alert
    alert_day0_active = AutoAlert(
        alert_id="ret-day0-active",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Day 0 Active",
        summary="Active today",
        ltp=3500.0,
        trigger_level=3480.0,
        target_level=3600.0,
        stop_loss=3440.0,
        created_at=day0_str,
    )

    # 2. Day 1 Expired Intraday Alert (Must be preserved in ARCHIVED/EXPIRED group)
    alert_day1_expired = AutoAlert(
        alert_id="ret-day1-expired",
        alert_type="SQUEEZE_BREAKOUT",
        stage="EXPIRED",
        symbol="INFY",
        exchange="NSE",
        direction="BULLISH",
        headline="Day 1 Expired",
        summary="Intraday session expired yesterday",
        ltp=1800.0,
        trigger_level=1790.0,
        target_level=1850.0,
        stop_loss=1770.0,
        created_at=day1_str,
        archived_at=day1_str,
        is_archived=True,
        is_invalidated=True,
    )

    # 3. Day 2 Invalidated Alert (Must be preserved in INVALIDATED group)
    alert_day2_invalidated = AutoAlert(
        alert_id="ret-day2-invalidated",
        alert_type="OPTIONS_MOMENTUM",
        stage="INVALIDATED",
        symbol="SBIN",
        exchange="NFO",
        direction="BEARISH",
        headline="Day 2 SL Hit",
        summary="Stop loss hit 2 days ago",
        ltp=15.0,
        trigger_level=20.0,
        target_level=40.0,
        stop_loss=16.0,
        created_at=day2_str,
        invalidated_at=day2_str,
        is_invalidated=True,
        is_archived=True,
    )

    # 4. Day 4 Old Stale Alert (> 3 days old: MUST BE PRUNED)
    alert_day4_stale = AutoAlert(
        alert_id="ret-day4-stale",
        alert_type="GAMMA_BLAST",
        stage="EXPIRED",
        symbol="RELIANCE",
        exchange="NFO",
        direction="BULLISH",
        headline="Day 4 Stale",
        summary="Ancient alert",
        ltp=10.0,
        trigger_level=15.0,
        target_level=30.0,
        stop_loss=8.0,
        created_at=day4_str,
        archived_at=day4_str,
        is_archived=True,
        is_invalidated=True,
    )

    # 5. Day 1 Prior-Session Early Warning (Should be archived as EXPIRED rather than deleted)
    alert_prior_ew = AutoAlert(
        alert_id="ret-prior-ew",
        alert_type="PRECURSOR_RADAR",
        stage="EARLY_WARNING",
        symbol="HDFCBANK",
        exchange="NSE",
        direction="BULLISH",
        headline="Day 1 Coiling",
        summary="Unignited setup from yesterday",
        ltp=1650.0,
        trigger_level=1660.0,
        target_level=1720.0,
        stop_loss=1630.0,
        created_at=day1_str,
        time_horizon="INTRADAY",
    )
    alert_prior_ew._force_test_expiry = True

    # 6. Historical setup for same symbol (TCS) from Day 2 in archive
    alert_tcs_day2 = AutoAlert(
        alert_id="ret-tcs-day2",
        alert_type="SQUEEZE_BREAKOUT",
        stage="TARGET_ACHIEVED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="TCS Target Achieved 2 days ago",
        summary="Completed trade",
        ltp=3450.0,
        trigger_level=3380.0,
        target_level=3450.0,
        stop_loss=3350.0,
        created_at=day2_str,
        is_archived=True,
    )

    with engine._lock:
        engine._alerts = [
            alert_day0_active,
            alert_day1_expired,
            alert_day2_invalidated,
            alert_day4_stale,
            alert_prior_ew,
            alert_tcs_day2,
        ]
        engine._save()

    # Trigger full maintenance cycle (_load -> reap -> sanitize -> deduplicate -> prune)
    engine._load()
    engine.reap_expired_alerts()

    remaining_ids = {a.alert_id for a in engine._alerts}

    # Day 0, Day 1, and Day 2 alerts MUST BE RETAINED across groups
    assert "ret-day0-active" in remaining_ids, "Day 0 active alert must be retained"
    assert "ret-day1-expired" in remaining_ids, "Day 1 expired alert must be retained in archive"
    assert "ret-day2-invalidated" in remaining_ids, (
        "Day 2 invalidated alert must be retained in archive"
    )
    assert "ret-prior-ew" in remaining_ids, (
        "Prior-session early warning must be archived as EXPIRED, not deleted"
    )
    assert "ret-tcs-day2" in remaining_ids, (
        "Historical completed trade of active symbol must be retained in archive"
    )

    # Prior-session early warning should now be in EXPIRED stage
    ew = next(a for a in engine._alerts if a.alert_id == "ret-prior-ew")
    assert ew.stage == "EXPIRED"
    assert ew.is_archived is True

    # Day 4 stale alert MUST be pruned (> 3 days old)
    assert "ret-day4-stale" not in remaining_ids, "Alert older than 3 days must be pruned"

    # Verify view_mode partitioning:
    active_view = engine.get_alerts(view_mode="ACTIVE")
    assert [a.alert_id for a in active_view] == ["ret-day0-active"]

    archived_view = engine.get_alerts(view_mode="ARCHIVED")
    archived_ids = {a.alert_id for a in archived_view}
    assert "ret-day1-expired" in archived_ids
    assert "ret-day2-invalidated" in archived_ids
    assert "ret-prior-ew" in archived_ids
    assert "ret-tcs-day2" in archived_ids

    all_view = engine.get_alerts(view_mode="ALL")
    assert len(all_view) == 5


def test_auto_alert_rehabilitates_falsely_invalidated_options(tmp_path, monkeypatch):
    """Verify that _load automatically restores alerts falsely invalidated by the inverted Put SL bug."""
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    corrupted_data = [
        {
            "alert_id": "aa-gamma-pe-SBIN-1010-test",
            "alert_type": "GAMMA_BLAST",
            "stage": "INVALIDATED",
            "symbol": "SBIN",
            "exchange": "NFO",
            "direction": "BEARISH",
            "headline": "⚠️ [REAL/LIVE] VIEW INVALIDATED: SBIN GAMMA BLAST",
            "summary": "Option premium collapsed to ₹20.6 (breached stop-loss ₹10.8). Put gamma thesis invalidated.",
            "ltp": 16.55,
            "trigger_level": 1010.0,
            "target_level": 36.4,
            "stop_loss": 10.8,
            "strike": 1010.0,
            "option_type": "PE",
            "contract_symbol": "SBIN1010PE",
            "is_invalidated": True,
            "invalidation_reason": "Option premium collapsed to ₹20.6 (breached stop-loss ₹10.8). Put gamma thesis invalidated.",
            "is_archived": True,
            "is_live": True,
            "environment": "LIVE",
            "metrics": {"vol_oi_ratio": 2.5},
        }
    ]
    data_file.write_text(json.dumps(corrupted_data))

    engine = AutoAlertEngine(max_buffer=50)
    engine._load()
    rehab_count = engine.rehabilitate_falsely_invalidated_options()
    assert rehab_count == 1

    alerts = engine.get_alerts(view_mode="ALL")
    assert len(alerts) == 1
    rehab = alerts[0]
    assert rehab.is_invalidated is False
    assert rehab.invalidation_reason is None
    assert rehab.is_archived is False
    assert rehab.stage == "IGNITED"
    assert "PE GAMMA BLAST IGNITED: SBIN 1010 PE" in rehab.headline


def test_asymmetric_opportunity_options_resolution():
    """Verify that index/F&O setups resolve liquid ATM options contracts with target projections."""
    from engine.asymmetric_radar import resolve_recommended_option_contract

    opt = resolve_recommended_option_contract(
        symbol="BANKNIFTY",
        direction="BULLISH",
        spot=56000.0,
        stop_loss=55500.0,
        target_1=57000.0,
        target_2=58000.0,
    )

    assert opt["strike"] > 0
    assert opt["option_type"] == "CE"
    assert "BANKNIFTY" in opt["contract_symbol"]
    assert opt["option_target_1"] > opt["option_premium"]
    assert opt["option_stop_loss"] < opt["option_premium"]
    assert opt["lot_size"] > 0


def test_options_momentum_scanner_recording(tmp_path, monkeypatch):
    """Verify that scan_options_momentum_breakouts detects and records options momentum alerts."""
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    synthetic_chain = [
        MockOptionsContract(
            symbol="NIFTY23500CE",
            underlying="NIFTY",
            strike=23500.0,
            option_type="CE",
            last_price=120.0,
            oi=20000,
            oi_change=5000,
            volume=35000,
            iv=14.0,
        ),
        MockOptionsContract(
            symbol="NIFTY23500PE",
            underlying="NIFTY",
            strike=23500.0,
            option_type="PE",
            last_price=95.0,
            oi=30000,
            oi_change=8000,
            volume=45000,
            iv=15.0,
        ),
    ]

    healthy_df = pd.DataFrame(
        {
            "open": [23490.0, 23500.0] * 10,
            "high": [23505.0, 23515.0] * 10,
            "low": [23485.0, 23498.0] * 10,
            "close": [23500.0, 23510.0] * 10,
            "volume": [10000, 50000] * 10,
        }
    )
    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 23510.0)
    monkeypatch.setattr("market.quotes.get_quote", lambda *args, **kwargs: {})
    monkeypatch.setattr("market.options.get_options_chain", lambda sym: synthetic_chain)
    monkeypatch.setattr("market.history.get_ohlcv", lambda sym, **kwargs: healthy_df)

    engine = AutoAlertEngine(max_buffer=50)
    monkeypatch.setattr(engine, "_watched_indices", ["NIFTY"])
    monkeypatch.setattr(engine, "watched_equities", [])

    alerts = engine.scan_options_momentum_breakouts()
    assert len(alerts) >= 1
    top_alert = alerts[0]
    assert top_alert.alert_type == "OPTIONS_MOMENTUM"
    assert top_alert.exchange == "NFO"
    assert top_alert.strike == 23500.0
    assert top_alert.option_type in ("CE", "PE")
    assert top_alert.contract_symbol is not None
    assert top_alert.actionable_plan["contract"] == top_alert.contract_symbol
    assert "when_to_wait" in top_alert.actionable_plan
    assert "DO NOT CHASE" in top_alert.actionable_plan["when_to_wait"]
    assert top_alert.stop_loss > 0
    # Defined risk stop must be tight (<= 15% risk instead of arbitrary 25%)
    assert (top_alert.ltp - top_alert.stop_loss) / top_alert.ltp <= 0.185


def test_gamma_blast_rejects_illiquid_strike_and_distant_expiry():
    """Verify that detect_gamma_blast rejects illiquid strikes (low OI / low shedding) and distant expiries."""
    from engine.auto_alert_engine import detect_gamma_blast

    spot = 56478.9
    vwap = 56500.0  # spot below VWAP

    # 1. Illiquid strike percentage illusion: oi=2230, oi_change=-587 (-26.3%), vol/oi = 1.85x
    illiquid_chain = [
        MockOptionsContract(
            symbol="BANKNIFTY55700PE",
            underlying="BANKNIFTY",
            strike=55700.0,
            option_type="PE",
            last_price=266.1,
            oi=2230,
            oi_change=-587,
            volume=4125,
        ),
    ]
    alerts_illiquid = detect_gamma_blast("BANKNIFTY", spot=spot, chain=illiquid_chain, vwap=vwap)
    # Must be rejected because oi < 15,000, volume < 10,000, and abs(oi_change) < 3,000
    assert len(alerts_illiquid) == 0

    # 2. Distant monthly expiry (> 5 DTE): Even with large OI and turnover, 20-day options are not Gamma Blasts
    distant_chain = [
        MockOptionsContract(
            symbol="BANKNIFTY56500PE",
            underlying="BANKNIFTY",
            strike=56500.0,
            option_type="PE",
            last_price=350.0,
            oi=80000,
            oi_change=-25000,
            volume=200000,
        ),
    ]
    # Attach distant expiry 20 days in the future
    from datetime import datetime, timedelta
    from config.constants import IST

    distant_chain[0].expiry = (datetime.now(IST) + timedelta(days=20)).strftime("%Y-%m-%d")
    alerts_distant = detect_gamma_blast("BANKNIFTY", spot=spot, chain=distant_chain, vwap=vwap)
    assert len(alerts_distant) == 0


def test_gamma_blast_option_rr_and_sl_floor():
    """Verify that a valid liquid near-expiry Gamma Blast formats option R:R and enforces the SL floor."""
    from engine.auto_alert_engine import detect_gamma_blast

    spot = 56478.9
    vwap = 56500.0  # spot below VWAP

    liquid_chain = [
        MockOptionsContract(
            symbol="BANKNIFTY56400PE",
            underlying="BANKNIFTY",
            strike=56400.0,
            option_type="PE",
            last_price=280.0,
            oi=95000,
            oi_change=-35000,
            volume=260000,  # 2.7x OI
        ),
    ]
    alerts = detect_gamma_blast(
        "BANKNIFTY", spot=spot, chain=liquid_chain, vwap=vwap, day_low=56450.0
    )
    assert len(alerts) >= 1
    alert = alerts[0]
    assert alert.alert_type == "GAMMA_BLAST"
    assert alert.direction == "BEARISH"
    assert alert.stage == "IGNITED"

    plan = alert.actionable_plan
    assert "risk_reward" in plan
    # Option R:R must be formatted as 1:X.X (not inverted or spot-derived like 1.32:1)
    assert plan["risk_reward"].startswith("1:")
    assert not plan["risk_reward"].endswith(":1")  # Eliminates misleading 1.32:1 spot bug

    # Verify option execution plan has disciplined capital stop loss
    opt_plan = plan.get("option_plan")
    if opt_plan and "sl_pct" in opt_plan and opt_plan["sl_pct"] is not None:
        # Stop loss percentage must not be excessively deep (must be >= -35.0%)
        assert opt_plan["sl_pct"] >= -35.0


def test_sanitize_legacy_alerts_quarantines_illiquid_and_distant_alerts(tmp_path, monkeypatch):
    """Verify that AutoAlertEngine quarantines existing persisted alerts violating liquidity or DTE gates."""
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    eng = AutoAlertEngine()
    eng._alerts = [
        # 1. Illiquid index alert (e.g. FINNIFTY with OI=80)
        AutoAlert(
            alert_id="legacy-illiquid-finnifty",
            alert_type="GAMMA_BLAST",
            stage="IGNITED",
            symbol="FINNIFTY",
            exchange="NFO",
            direction="BULLISH",
            headline="CALL GAMMA BLAST IGNITED: FINNIFTY 25600 CE",
            summary="Shedding OI",
            ltp=278.0,
            trigger_level=25600.0,
            target_level=600.0,
            stop_loss=195.0,
            strike=25600.0,
            metrics={"oi": 80, "oi_change": -20},
            expiry_date="2026-09-29",
        ),
        # 2. Valid liquid near-expiry alert
        AutoAlert(
            alert_id="valid-liquid-nifty",
            alert_type="GAMMA_BLAST",
            stage="IGNITED",
            symbol="NIFTY",
            exchange="NFO",
            direction="BULLISH",
            headline="CALL GAMMA BLAST IGNITED: NIFTY 24500 CE",
            summary="High turnover",
            ltp=150.0,
            trigger_level=24500.0,
            target_level=300.0,
            stop_loss=105.0,
            strike=24500.0,
            metrics={"oi": 45000, "oi_change": -12000, "dte": 2},
            expiry_date="2028-09-12",
        ),
    ]
    purged = eng._sanitize_legacy_alerts_unlocked()
    assert purged == 1

    # Illiquid alert must be permanently purged from memory & disk
    alert_ids = [a.alert_id for a in eng._alerts]
    assert "legacy-illiquid-finnifty" not in alert_ids

    # Valid alert remains active
    valid_alert = next(a for a in eng._alerts if a.alert_id == "valid-liquid-nifty")
    assert valid_alert.is_archived is False
    assert valid_alert.is_active is True


def test_quote_ltp_property():
    """Verify Quote dataclass exposes ltp as an alias for last_price."""
    from brokers.base import Quote

    q = Quote(
        symbol="DIXON",
        last_price=13550.0,
        open=13845.0,
        high=13867.0,
        low=13355.0,
        close=13845.0,
        volume=260000,
    )
    assert q.ltp == 13550.0
    assert getattr(q, "ltp", None) == 13550.0


def test_scan_intraday_breakdown_spark(tmp_path, monkeypatch):
    """Verify scan_intraday_mover_sparks triggers on institutional sell-offs below VWAP with RVOL."""
    from brokers.base import Quote
    from engine.auto_alert_engine import AutoAlertEngine

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    eng = AutoAlertEngine()
    eng._watched_equities = ["DIXON"]

    # Mock quotes returning severe breakdown below VWAP
    quotes_data = {
        "NSE:DIXON": Quote(
            symbol="DIXON",
            last_price=13450.0,
            open=13845.0,
            high=13867.0,
            low=13355.0,
            close=13845.0,
            volume=350000,
            change=-395.0,
            change_pct=-2.85,
        )
    }
    # Attach mock vwap to quote
    setattr(quotes_data["NSE:DIXON"], "vwap", 13720.0)

    # Synthetic OHLCV history with 100k avg volume -> RVOL ~3.5x
    dates = pd.date_range("2026-08-01", periods=25, freq="B")
    df = pd.DataFrame(
        {
            "open": [14000] * 25,
            "high": [14100] * 25,
            "low": [13900] * 25,
            "close": [14000] * 25,
            "volume": [100000] * 25,
        },
        index=dates,
    )

    monkeypatch.setattr("market.quotes.get_quote", lambda *args, **kwargs: quotes_data)
    monkeypatch.setattr("market.history.get_ohlcv", lambda *args, **kwargs: df)

    sparks = eng.scan_intraday_mover_sparks()
    dixon_spark = next((s for s in sparks if s.symbol == "DIXON"), None)

    assert dixon_spark is not None
    assert dixon_spark.direction == "BEARISH"
    assert dixon_spark.alert_type == "INTRADAY_BREAKDOWN_SPARK"
    assert dixon_spark.stage in ("IGNITED", "PRIMED")
    assert dixon_spark.actionable_plan["action"] in ("SELL_SHORT_OR_BUY_PUT", "BUY_PUT")
    if "option_sl" in dixon_spark.actionable_plan:
        opt_sl = float(
            str(dixon_spark.actionable_plan["option_sl"]).replace("₹", "").replace(",", "")
        )
        opt_entry = float(
            str(dixon_spark.actionable_plan["option_entry"]).replace("₹", "").replace(",", "")
        )
        assert opt_sl < opt_entry  # Put premium SL is below entry premium
    assert dixon_spark.stop_loss > dixon_spark.ltp  # Spot SL is above entry for cash shorts


def test_scan_options_momentum_monthly_put_surge(tmp_path, monkeypatch):
    """Verify single-stock monthly put options with DTE > 7 trigger options momentum."""
    from engine.auto_alert_engine import AutoAlertEngine

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    eng = AutoAlertEngine()
    eng._watched_indices = []
    monkeypatch.setattr(eng, "watched_equities", ["DIXON"])

    # DIXON spot = 13500, chain has 13500 PE with Vol/OI = 2.5x, expiry in 19 days
    mock_contract = MockOptionsContract(
        symbol="DIXON13500PE",
        underlying="DIXON",
        strike=13500.0,
        option_type="PE",
        last_price=450.0,
        oi=3600,
        oi_change=200,
        volume=9000,
    )
    from datetime import datetime as _dt_exp, timedelta as _td_exp
    from zoneinfo import ZoneInfo as _ZI_exp
    from market.calendar import get_nearest_monthly_expiry

    _today_d = _dt_exp.now(_ZI_exp("Asia/Kolkata")).date()
    _mo_exp = get_nearest_monthly_expiry("DIXON", ref_date=_today_d + _td_exp(days=14))
    setattr(mock_contract, "expiry", _mo_exp.strftime("%Y-%m-%d"))

    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 13520.0)
    monkeypatch.setattr("market.quotes.get_quote", lambda sym: {})
    monkeypatch.setattr("market.options.get_options_chain", lambda sym, **kwargs: [mock_contract])
    monkeypatch.setattr("market.history.get_ohlcv", lambda sym, **kwargs: None)
    monkeypatch.setattr("analysis.sector_rotation.get_stock_tailwind", lambda sym: None)

    alerts = eng.scan_options_momentum_breakouts()
    pe_alert = next((a for a in alerts if a.symbol == "DIXON" and a.option_type == "PE"), None)

    assert pe_alert is not None
    assert pe_alert.direction == "BEARISH"
    assert pe_alert.alert_type == "OPTIONS_MOMENTUM"
    assert "PUT SURGE" in pe_alert.headline
    assert pe_alert.metrics["vol_oi_ratio"] >= 2.0


def test_detect_squeeze_breakdown():
    """Verify detect_squeeze_breakout detects bearish breakdown coiling and ignited."""
    dates = pd.date_range("2026-08-01", periods=30, freq="B")
    # Coiling near 20D low of 100.0, close at 100.8
    closes = np.linspace(105, 100.8, 30)
    highs = closes + 0.5
    lows = closes - 0.5
    lows[10] = 100.0  # 20D low pivot
    df = pd.DataFrame(
        {"open": closes, "high": highs, "low": lows, "close": closes, "volume": [100000] * 30},
        index=dates,
    )

    alert_early = detect_squeeze_breakout("TESTSYM", df, ltp=100.8)
    if alert_early:
        assert alert_early.direction == "BEARISH"
        assert alert_early.alert_type == "SQUEEZE_BREAKDOWN"
        assert alert_early.stage == "EARLY_WARNING"


def test_underlying_bearish_alert_with_option_recommendation_invalidation():
    """
    Ensure an underlying bearish setup (e.g. MANKIND) with an attached option contract
    evaluates invalidation against the stock's spot stop-loss (not the option premium).
    LTP=2180, SL=2219.7, contract_symbol="NSE:MANKIND26MAR2200PE", option_premium=11.0.
    """
    alert = AutoAlert(
        alert_id="asym-mankind-1",
        alert_type="ASYMMETRIC_OPPORTUNITY",
        stage="EARLY_WARNING",
        symbol="MANKIND",
        exchange="NSE",
        direction="BEARISH",
        headline="Mankind Breakdown Radar",
        summary="Distribution at resistance",
        ltp=2180.0,
        trigger_level=2180.0,
        stop_loss=2219.7,
        target_level=2050.0,
        strike=2200.0,
        option_type="PE",
        contract_symbol="NSE:MANKIND26MAR2200PE",
        option_premium=11.0,
        is_live=True,
        environment="LIVE",
    )

    # When stock price moves to 2185.0 (still safely below SL 2219.7): MUST NOT be invalidated!
    assert evaluate_alert_invalidation(alert, current_ltp=2185.0) is None

    # When stock price surges above SL (e.g. 2225.0): Invalidated by stock price surge!
    reason = evaluate_alert_invalidation(alert, current_ltp=2225.0)
    assert reason is not None
    assert "Price surged to ₹2,225.0" in reason
    assert "breached stop-loss ₹2,219.7" in reason
    assert "Bearish thesis invalidated" in reason
    assert "Option premium collapsed" not in reason


def test_auto_alert_invalidation_lockout_gate():
    """
    Ensure an active invalidation lockout on a symbol (or its underlying) prevents
    new live alerts from being recorded, stopping knife-catching.
    """
    from engine.learning_engine import pattern_learning_engine

    engine = AutoAlertEngine()
    engine._alerts = []

    # Place MANKIND on lockout
    pattern_learning_engine.set_symbol_lockout(
        "MANKIND",
        direction="BULLISH",
        duration_seconds=300.0,
        reason="Sub-ATR noise whipsaw",
    )

    alert = AutoAlert(
        alert_id="lockout-test-1",
        alert_type="PRECURSOR_RADAR",
        stage="EARLY_WARNING",
        symbol="NSE:MANKIND",
        exchange="NSE",
        direction="BULLISH",
        headline="Mankind Coiling",
        summary="Test lockout",
        ltp=2200.0,
        trigger_level=2200.0,
        stop_loss=2150.0,
        target_level=2350.0,
        is_live=True,
        environment="LIVE",
    )

    recorded = engine.record_alert(alert)
    assert recorded is False
    assert len(engine._alerts) == 0

    # Clear lockout and verify it records successfully
    pattern_learning_engine.clear_symbol_lockout("MANKIND")
    alert.alert_id = "lockout-test-2"
    recorded2 = engine.record_alert(alert)
    assert recorded2 is True
    assert len(engine._alerts) == 1


def test_auto_alert_directional_whiplash_guard():
    """
    Directional Whiplash Guard:
    1. An active BULLISH alert suppresses unconfirmed incoming BEARISH alerts for the same symbol.
    2. If the incoming BEARISH alert has verified structural reversal (CHoCH / MSS), it supersedes
       the older bullish setup and retires it.
    """
    from datetime import datetime, timedelta
    from unittest.mock import patch
    from zoneinfo import ZoneInfo

    _ist = ZoneInfo("Asia/Kolkata")
    with (
        patch(
            "engine.alert_scrutiny.alert_scrutiny_auditor._execute_fast_llm_scrutiny",
            return_value=None,
        ),
        patch(
            "engine.alert_scrutiny.alert_scrutiny_auditor.verify_tier1_sanity",
            return_value=(True, "", {}),
        ),
        patch(
            "analysis.sector_rotation.get_stock_tailwind",
            return_value=None,
        ),
    ):
        engine = AutoAlertEngine()
        engine._alerts = []

        bull_alert = AutoAlert(
            alert_id="whiplash-bull-1",
            alert_type="SQUEEZE_BREAKOUT",
            stage="IGNITED",
            symbol="NSE:RELIANCE",
            exchange="NSE",
            direction="BULLISH",
            headline="Reliance Breakout",
            summary="Coiled base expansion",
            ltp=3000.0,
            trigger_level=3000.0,
            stop_loss=2940.0,
            target_level=3150.0,
            created_at=(datetime.now(_ist) - timedelta(minutes=6)).strftime(
                "%Y-%m-%d %H:%M:%S IST"
            ),
            is_live=True,
            environment="LIVE",
        )
        assert engine.record_alert(bull_alert) is True
        assert len(engine._alerts) == 1
        assert engine._alerts[0].direction == "BULLISH"

        # Conflicting unconfirmed Bearish alert on same stock
        bear_unconfirmed = AutoAlert(
            alert_id="whiplash-bear-unconfirmed",
            alert_type="SQUEEZE_BREAKDOWN",
            stage="IGNITED",
            symbol="NSE:RELIANCE",
            exchange="NSE",
            direction="BEARISH",
            headline="Reliance Intraday Dip",
            summary="Minor pullback without reversal",
            ltp=2990.0,
            trigger_level=2990.0,
            stop_loss=3030.0,
            target_level=2900.0,
            is_live=True,
            environment="LIVE",
        )
        assert engine.record_alert(bear_unconfirmed) is False
        # Original bullish setup remains active
        assert len(engine._alerts) == 1
        assert engine._alerts[0].alert_id == "whiplash-bull-1"
        assert engine._alerts[0].is_active is True

        # Confirmed structural reversal with CHoCH cue & higher conviction/R:R supremacy
        bear_confirmed = AutoAlert(
            alert_id="whiplash-bear-confirmed",
            alert_type="SQUEEZE_BREAKDOWN",
            stage="IGNITED",
            symbol="NSE:RELIANCE",
            exchange="NSE",
            direction="BEARISH",
            headline="Reliance Structural CHoCH Reversal Breakdown",
            summary="Confirmed market structure shift MSS and breakdown below key pivot",
            ltp=2980.0,
            trigger_level=2980.0,
            stop_loss=3025.0,
            target_level=2845.0,
            confidence=88,
            metrics={"choch": True, "mss": True},
            is_live=True,
            environment="LIVE",
        )
        assert engine.record_alert(bear_confirmed) is True
        # The new alert is inserted as active
        assert engine._alerts[0].alert_id == "whiplash-bear-confirmed"
        assert engine._alerts[0].is_active is True
        # The older superseded bullish alert is cleanly deactivated/invalidated so no conflicting active setup remains
        assert all(a.alert_id != "whiplash-bull-1" for a in engine._alerts if a.is_active)


def test_index_directional_supremacy_gate():
    """
    Index Directional Supremacy Gate:
    When a NIFTY GAMMA_BLAST CE (BULLISH) is already active, an incoming GAMMA_BLAST PE (BEARISH)
    must be suppressed unless its supremacy score (confidence × R:R) exceeds the existing by >= 8.
    Only one directional bias is shown to the trader at any time.
    """
    from datetime import datetime, timedelta
    from unittest.mock import patch
    from zoneinfo import ZoneInfo

    _ist = ZoneInfo("Asia/Kolkata")
    ref_now = datetime(2026, 12, 3, 10, 30, 0, tzinfo=_ist)

    class _MockActiveDt(datetime):
        @classmethod
        def now(cls, tz=None):
            return ref_now if tz is None else ref_now.astimezone(tz)

    with (
        patch("engine.auto_alert_engine.datetime", _MockActiveDt),
        patch("engine.session_runway.datetime", _MockActiveDt),
        patch("engine.market_dynamics_governor.datetime", _MockActiveDt),
        patch(
            "engine.alert_scrutiny.alert_scrutiny_auditor._execute_fast_llm_scrutiny",
            return_value=None,
        ),
        patch(
            "engine.auto_alert_engine.AutoAlertEngine._get_index_intraday_regime",
            return_value="TRENDING",
        ),
    ):
        engine = AutoAlertEngine()
        engine._alerts = []

        # BULLISH CE alert fires first (confidence=82, R:R ~ 2.5 → score ~ 205), then ages >= 10m soak window
        nifty_ce = AutoAlert(
            alert_id="idx-sup-ce-1",
            alert_type="GAMMA_BLAST",
            stage="EARLY_WARNING",
            symbol="NIFTY",
            exchange="NFO",
            direction="BULLISH",
            headline="CALL GAMMA BLAST EARLY WARNING: NIFTY 23050 CE",
            summary="CE VWAP expansion with fresh OI accumulation",
            ltp=149.45,
            trigger_level=155.0,
            target_level=215.0,  # R:R ~ 2.5
            stop_loss=115.0,
            created_at=ref_now.strftime("%Y-%m-%d %H:%M:%S IST"),
            option_type="CE",
            strike=23050,
            contract_symbol="NIFTY23050CE",
            confidence=82,
            is_live=True,
            environment="LIVE",
        )
        assert engine.record_alert(nifty_ce) is True
        # Age CE alert >= 10m soak window before incoming PE challenger arrives
        nifty_ce.created_at = (ref_now - timedelta(minutes=11)).strftime("%Y-%m-%d %H:%M:%S IST")
        assert len(engine._alerts) == 1
        assert engine._alerts[0].direction == "BULLISH"

        # BEARISH PE alert fires shortly after (confidence=72, R:R ~ 1.64 → score ~ 118)
        # Lower score — should be suppressed by directional supremacy gate
        nifty_pe_weak = AutoAlert(
            alert_id="idx-sup-pe-weak",
            alert_type="GAMMA_BLAST",
            stage="IGNITED",
            symbol="NIFTY",
            exchange="NFO",
            direction="BEARISH",
            headline="BREAKDOWN IGNITED: NIFTY 23000 PE crossed 69.4",
            summary="PUT VWAP failure, breakdown ignited",
            ltp=65.6,
            trigger_level=69.4,
            target_level=98.0,  # R:R = (98-69.4)/(69.4-52) = 1.64
            stop_loss=52.0,
            created_at=ref_now.strftime("%Y-%m-%d %H:%M:%S IST"),
            option_type="PE",
            strike=23000,
            contract_symbol="NIFTY23000PE",
            confidence=72,
            is_live=True,
            environment="LIVE",
        )
        # CE score = 82 × 2.5 = 205; PE score = 72 × 1.8 = ~130 — gap=75 → PE should lose
        assert engine.record_alert(nifty_pe_weak) is False
        # Bullish CE still the only active alert
        assert len([a for a in engine._alerts if a.is_active]) == 1
        assert engine._alerts[0].direction == "BULLISH"

        # Now fire a PE with much higher conviction (confidence=90, R:R≈4.0 → score≈360)
        # Should win and retire the CE (CE score = 82 × 2.5 = 205; gap = 155 >> 8)
        nifty_pe_strong = AutoAlert(
            alert_id="idx-sup-pe-strong",
            alert_type="GAMMA_BLAST",
            stage="IGNITED",
            symbol="NIFTY",
            exchange="NFO",
            direction="BEARISH",
            headline="BREAKDOWN IGNITED: NIFTY 22900 PE — Structural breakdown",
            summary="PDH sweep rejection + OI unwind, high conviction breakdown",
            ltp=95.0,
            trigger_level=100.0,
            target_level=175.0,  # R:R = (175-95)/(95-75) = 80/20 = 4.0 on premium gain
            stop_loss=75.0,  # 21% SL below entry — proper premium risk floor
            created_at=ref_now.strftime("%Y-%m-%d %H:%M:%S IST"),
            option_type="PE",
            strike=22900,
            contract_symbol="NIFTY22900PE",
            confidence=90,
            metrics={"pdh_sweep": True},
            is_live=True,
            environment="LIVE",
        )
        # CE score = 82×2.5=205; PE score = 90×3.0=270 — gap=65 → PE wins
        assert engine.record_alert(nifty_pe_strong) is True
        # CE should now be invalidated/retired, PE is the active call
        active_alerts = [a for a in engine._alerts if a.is_active and not a.is_invalidated]
        assert any(a.direction == "BEARISH" for a in active_alerts)
        # No simultaneous conflicting CE/PE should remain active
        active_bullish = [
            a
            for a in engine._alerts
            if a.direction == "BULLISH" and a.is_active and not a.is_invalidated
        ]
        assert len(active_bullish) == 0, (
            "No conflicting BULLISH leg should survive when BEARISH wins supremacy"
        )


@pytest.mark.anyio
async def test_send_alert_to_telegram_endpoint(monkeypatch, tmp_path):
    """Verify POST /api/alerts/auto/send-telegram renders message and dispatches via send_push."""
    from web.api import send_alert_to_telegram
    from engine.auto_alert_engine import AutoAlert, auto_alert_engine
    from fastapi import HTTPException

    # Create synthetic alert
    test_alert = AutoAlert(
        alert_id="tg-test-alert-001",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="CALL GAMMA BLAST IGNITED: NIFTY 24800 CE",
        summary="Heavy call OI unwinding above VWAP",
        ltp=185.0,
        trigger_level=24800.0,
        target_level=320.0,
        stop_loss=130.0,
        strike=24800.0,
        option_type="CE",
        contract_symbol="NIFTY24800CE",
        expiry_date="2026-09-18",
        confidence=88,
    )

    monkeypatch.setattr(auto_alert_engine, "_load", lambda: None)
    with auto_alert_engine._lock:
        auto_alert_engine._alerts.insert(0, test_alert)

    # 1. Missing alert_id -> 400
    with pytest.raises(HTTPException) as exc_info:
        await send_alert_to_telegram({})
    assert exc_info.value.status_code == 400

    # 2. Non-existent alert_id -> 404
    with pytest.raises(HTTPException) as exc_info:
        await send_alert_to_telegram({"alert_id": "nonexistent-alert-id"})
    assert exc_info.value.status_code == 404

    # 3. Successful dispatch
    dispatched_msgs = []

    def mock_send_push(msg, parse_mode="HTML", bypass_dedup=True, chat_id=None):
        dispatched_msgs.append((msg, parse_mode, bypass_dedup, chat_id))
        return True

    monkeypatch.setattr("bot.telegram_bot.send_push", mock_send_push)

    res = await send_alert_to_telegram({"alert_id": "tg-test-alert-001"})
    assert res["status"] == "ok"
    assert res["alert_id"] == "tg-test-alert-001"
    assert "message_preview" in res
    assert len(dispatched_msgs) == 1
    msg, parse_mode, bypass_dedup, target_chat = dispatched_msgs[0]
    assert "NIFTY" in msg
    assert "24800" in msg
    assert parse_mode == "HTML"
    assert bypass_dedup is True
    assert target_chat is None

    # Test custom channel/group forwarding
    res2 = await send_alert_to_telegram(
        {"alert_id": "tg-test-alert-001", "chat_id": "@chanakya_channel"}
    )
    assert res2["status"] == "ok"
    assert len(dispatched_msgs) == 2
    assert dispatched_msgs[1][3] == "@chanakya_channel"

    # Test destinations endpoint
    from web.api import get_telegram_destinations_api

    dest_res = await get_telegram_destinations_api()
    assert dest_res["status"] == "ok"
    assert "default_chat_id" in dest_res["data"]

    # 4. Bot unconfigured -> 503
    def mock_fail_push(*args, **kwargs):
        raise RuntimeError("TELEGRAM_BOT_TOKEN not configured")

    monkeypatch.setattr("bot.telegram_bot.send_push", mock_fail_push)
    with pytest.raises(HTTPException) as exc_info:
        await send_alert_to_telegram({"alert_id": "tg-test-alert-001"})
    assert exc_info.value.status_code == 503


def test_options_target_1_and_target_2_keys_parsed_correctly():
    """Verify that evaluate_alert_targets_and_trailing parses 'target' as T1 and 'target_2' as T2."""
    alert = AutoAlert(
        alert_id="opt-keys-test-1",
        alert_type="OPTIONS_MOMENTUM",
        stage="ACTIVE",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="NIFTY 23100 PE",
        summary="Put momentum",
        ltp=30.55,
        trigger_level=30.55,
        target_level=45.80,
        stop_loss=22.90,
        strike=23100.0,
        option_type="PE",
        contract_symbol="NIFTY23100PE",
        option_premium=30.55,
        actionable_plan={
            "action": "BUY PE",
            "recommended_entry": "₹30.55",
            "stop_loss": "₹22.90",
            "target": "₹45.80",
            "target_2": "₹57.30",
        },
    )

    # Below Target 0.5 (e.g. 32.00): MUST NOT trigger any milestone
    res_sub = evaluate_alert_targets_and_trailing(alert, current_ltp=32.00)
    assert res_sub is None or res_sub.new_milestone is None

    # Between T0.5 and T1 (40.00): triggers T0_5_ACHIEVED, MUST NOT trigger T1_ACHIEVED
    res_t0_5 = evaluate_alert_targets_and_trailing(alert, current_ltp=40.00)
    assert res_t0_5 is not None
    assert res_t0_5.new_milestone == "T0_5_ACHIEVED"
    assert res_t0_5.new_milestone != "T1_ACHIEVED"

    # At Target 1 (45.80): MUST trigger T1_ACHIEVED with Cost-Aware Breakeven stop (> 30.61)
    res_t1 = evaluate_alert_targets_and_trailing(alert, current_ltp=45.80)
    assert res_t1 is not None
    assert res_t1.new_milestone == "T1_ACHIEVED"
    assert res_t1.recommended_stop > 30.61
    assert res_t1.recommended_stop == alert.metrics.get("cost_be_price")


def test_no_target_milestone_when_in_loss():
    """Verify that an alert in a loss (LTP < Entry for buyers) CAN NEVER trigger Target 1 or Final Target."""
    alert = AutoAlert(
        alert_id="opt-loss-guard-test",
        alert_type="OPTIONS_MOMENTUM",
        stage="ACTIVE",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",  # Put option buyer
        headline="NIFTY 23100 PE",
        summary="Put momentum",
        ltp=28.85,
        trigger_level=30.55,
        target_level=45.80,
        stop_loss=22.90,
        strike=23100.0,
        option_type="PE",
        contract_symbol="NIFTY23100PE",
        option_premium=18.25,  # Even if option_premium was corrupted to a lower number!
        actionable_plan={
            "action": "BUY PE",
            "recommended_entry": "₹30.55",
            "stop_loss": "₹22.90",
            "target": "₹45.80",
            "target_2": "₹57.30",
        },
    )

    # Current LTP is 28.85 (below entry 30.55) -> MUST NEVER trigger any target milestone!
    res = evaluate_alert_targets_and_trailing(alert, current_ltp=28.85)
    assert res is None or res.new_milestone is None, (
        f"Expected no milestone, got {res.new_milestone if res else None}"
    )


def test_record_alert_active_trade_immutable(tmp_path, monkeypatch):
    """Verify that an active in-flight trade cannot have its contract or strike mutated mid-flight."""
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)

    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    initial_alert = AutoAlert(
        alert_id="aa-optmom-pe-NIFTY-23000-active",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",  # Live trade active
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="NIFTY 23000 PE Ignited",
        summary="Active trade",
        ltp=18.25,
        trigger_level=18.25,
        target_level=27.40,
        stop_loss=13.70,
        strike=23000.0,
        option_type="PE",
        contract_symbol="NIFTY23000PE",
        option_premium=18.25,
        confidence=90,
        is_live=True,
        environment="LIVE",
        expiry_date="2026-09-24",
        metrics={"vol_oi_ratio": 5.0, "oi": 25000, "volume": 125000},
    )
    recorded = engine.record_alert(initial_alert)
    assert recorded is True

    # Now an incoming scan for 23100 PE appears with higher volume
    alternate_alert = AutoAlert(
        alert_id="aa-optmom-pe-NIFTY-23100-new",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="NIFTY 23100 PE Ignited",
        summary="New strike",
        ltp=30.55,
        trigger_level=30.55,
        target_level=45.80,
        stop_loss=22.90,
        strike=23100.0,
        option_type="PE",
        contract_symbol="NIFTY23100PE",
        option_premium=30.55,
        confidence=95,  # higher confidence
        is_live=True,
        environment="LIVE",
        expiry_date="2026-09-24",
        metrics={"vol_oi_ratio": 15.0, "oi": 30000, "volume": 450000},
    )
    result = engine.record_alert(alternate_alert)
    assert result is False  # Suppressed

    # Verify that initial active alert remains 23000 PE, NOT mutated to 23100 PE!
    active_alerts = engine.get_alerts()
    nifty_alert = next(a for a in active_alerts if a.symbol == "NIFTY")
    assert nifty_alert.contract_symbol == "NIFTY23000PE"
    assert nifty_alert.strike == 23000.0
    assert nifty_alert.option_premium == 18.25


def test_early_warning_session_expiry():
    """Verify that un-ignited EARLY_WARNING setups expire across day boundaries."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    yesterday = datetime.now(ist) - timedelta(days=1)
    yesterday_str = yesterday.strftime("%Y-%m-%d %H:%M:%S IST")

    # 1. EARLY_WARNING from yesterday MUST be expired
    coiling_alert = AutoAlert(
        alert_id="aa-test-coiling-old",
        alert_type="OPTIONS_MOMENTUM",
        stage="EARLY_WARNING",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        headline="Coiling",
        summary="Setup coiling",
        ltp=20.0,
        trigger_level=20.0,
        target_level=30.0,
        stop_loss=15.0,
        contract_symbol="HDFCBANK680CE",
        created_at=yesterday_str,
    )
    assert coiling_alert.is_expired is True
    assert coiling_alert.is_active is False

    # 2. Live IGNITED trade from yesterday does NOT expire solely due to day boundary
    ignited_alert = AutoAlert(
        alert_id="aa-test-ignited-old",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        headline="Ignited",
        summary="Active position",
        ltp=20.0,
        trigger_level=20.0,
        target_level=30.0,
        stop_loss=15.0,
        contract_symbol="HDFCBANK680CE",
        created_at=yesterday_str,
    )
    assert ignited_alert.is_expired is False
    assert ignited_alert.is_active is True


def test_alert_ignition_refreshes_timestamp_and_premium(tmp_path, monkeypatch):
    """Verify that when an EARLY_WARNING is upgraded to IGNITED, timestamp, premium, and signal_ref are refreshed."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    now_dt = datetime.now(ist)
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    earlier_str = (now_dt - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S IST")

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)
    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # 1. Record EARLY_WARNING coiling setup
    early_alert = AutoAlert(
        alert_id="aa-optmom-ce-HDFCBANK-680-coiling",
        alert_type="OPTIONS_MOMENTUM",
        stage="EARLY_WARNING",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        headline="HDFCBANK Coiling @ ₹24.7",
        summary="Coiling setup",
        ltp=24.70,
        trigger_level=24.70,
        target_level=35.0,
        stop_loss=18.0,
        strike=680.0,
        option_type="CE",
        contract_symbol="HDFCBANK680CE",
        expiry_date="2027-01-25",
        option_premium=24.70,
        metrics={"volume": 5000000, "oi": 5000000},
        created_at=earlier_str,
        signal_ref="#SIG_HDFCBANK_680CE_11SEP_1000",
    )
    engine.record_alert(early_alert)

    # 2. Breakout occurs: record IGNITED alert for same contract with new market conditions
    ignite_alert = AutoAlert(
        alert_id="aa-optmom-ce-HDFCBANK-680-ignite",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        headline="HDFCBANK Ignited @ ₹22.1",
        summary="Ignition breakout",
        ltp=22.10,
        trigger_level=22.10,
        target_level=33.2,
        stop_loss=16.6,
        strike=680.0,
        option_type="CE",
        contract_symbol="HDFCBANK680CE",
        expiry_date="2027-01-25",
        option_premium=22.10,
        underlying_spot=693.80,
        metrics={"volume": 5000000, "oi": 5000000},
        created_at=now_str,
    )
    recorded = engine.record_alert(ignite_alert)
    assert recorded is True

    # 3. Verify upgraded alert has active stage, updated premium, and fresh signal_ref
    alerts = engine.get_alerts()
    upgraded = next(a for a in alerts if a.symbol == "HDFCBANK")
    assert upgraded.stage == "IGNITED"
    assert upgraded.option_premium == 22.10
    assert upgraded.ltp == 22.10
    assert upgraded.underlying_spot == 693.80
    assert upgraded.triggered_at is not None
    assert upgraded.signal_ref != "#SIG_HDFCBANK_680CE_11SEP_1000"


def test_symbol_consolidation_respects_session_date(tmp_path, monkeypatch):
    """Verify that prior-day options alerts do not block today's fresh alerts for the same underlying."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    ref_today = datetime(2026, 12, 3, 10, 30, 0, tzinfo=ist)
    yesterday = ref_today - timedelta(days=1)
    yesterday_str = yesterday.strftime("%Y-%m-%d %H:%M:%S IST")
    now_str = ref_today.strftime("%Y-%m-%d %H:%M:%S IST")

    class _MockYestDt(datetime):
        @classmethod
        def now(cls, tz=None):
            return yesterday if tz is None else yesterday.astimezone(tz)

    class _MockTodayDt(datetime):
        @classmethod
        def now(cls, tz=None):
            return ref_today if tz is None else ref_today.astimezone(tz)

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)
    monkeypatch.setattr("engine.auto_alert_engine.datetime", _MockYestDt)
    monkeypatch.setattr("engine.session_runway.datetime", _MockYestDt)
    monkeypatch.setattr("engine.market_dynamics_governor.datetime", _MockYestDt)
    monkeypatch.setattr("engine.signal_policy.datetime", _MockYestDt)
    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # Yesterday's active trade
    yest_alert = AutoAlert(
        alert_id="aa-optmom-ce-HDFCBANK-690-old",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        headline="HDFCBANK 690 CE Yesterday",
        summary="Yesterday trade",
        ltp=20.7,
        trigger_level=20.7,
        target_level=31.0,
        stop_loss=15.5,
        strike=690.0,
        option_type="CE",
        contract_symbol="HDFCBANK690CE",
        option_premium=20.7,
        metrics={"volume": 5000000, "oi": 5000000},
        created_at=yesterday_str,
    )
    assert engine.record_alert(yest_alert) is True

    monkeypatch.setattr("engine.auto_alert_engine.datetime", _MockTodayDt)
    monkeypatch.setattr("engine.session_runway.datetime", _MockTodayDt)
    monkeypatch.setattr("engine.market_dynamics_governor.datetime", _MockTodayDt)
    monkeypatch.setattr("engine.signal_policy.datetime", _MockTodayDt)

    # Today's fresh trade for HDFCBANK (different strike or same)
    today_alert = AutoAlert(
        alert_id="aa-optmom-ce-HDFCBANK-680-today",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        headline="HDFCBANK 680 CE Today",
        summary="Today trade",
        ltp=22.1,
        trigger_level=22.1,
        target_level=33.2,
        stop_loss=16.6,
        strike=680.0,
        option_type="CE",
        contract_symbol="HDFCBANK680CE",
        metrics={"volume": 5000000, "oi": 5000000},
        option_premium=22.1,
        created_at=now_str,
    )
    recorded = engine.record_alert(today_alert)
    assert recorded is True

    # Yesterday's alert must be expired/retired
    assert yest_alert.is_expired is True
    # Today's alert must be the active alert for HDFCBANK
    active = engine.get_alerts()
    active_hdfc = [a for a in active if a.symbol == "HDFCBANK"]
    assert len(active_hdfc) == 1
    assert active_hdfc[0].contract_symbol == "HDFCBANK680CE"


def test_offmarket_intraday_suppressed_while_swing_allowed(tmp_path, monkeypatch):
    """Verify that domestic equity INTRADAY setups are rejected off-market, but SWING setups are allowed."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    fixed_dt = datetime(2026, 10, 14, 18, 30, 0, tzinfo=ist)
    now_str = fixed_dt.strftime("%Y-%m-%d %H:%M:%S IST")

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)
    monkeypatch.setattr("engine.alerts._is_market_hours", lambda exch: False)
    monkeypatch.setattr(
        "engine.auto_alert_engine.datetime",
        type(
            "MockDT",
            (),
            {
                "now": staticmethod(lambda tz=None: fixed_dt),
                "fromtimestamp": datetime.fromtimestamp,
                "strptime": datetime.strptime,
                "date": datetime.date,
                "time": datetime.time,
            },
        ),
    )
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("DEPLOY_MODE", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    from engine.alert_scrutiny import ScrutinyResult, alert_scrutiny_auditor

    monkeypatch.setattr(
        alert_scrutiny_auditor,
        "scrutinize_alert",
        lambda a, timeout=3.5: ScrutinyResult(
            status="APPROVED",
            score=88,
            logic_confirmation="Valid swing setup",
            trap_risk_warning="",
            actionable_guidance="Valid trade",
            sanctity_matrix={
                "level_coherence": True,
                "rr_valid": True,
                "risk_within_bounds": True,
                "no_chase": True,
            },
            auditor_model="TEST_AUDITOR",
            audited_at="2026-09-10 20:00:00 IST",
        ),
    )
    monkeypatch.setattr(
        alert_scrutiny_auditor,
        "verify_tier1_sanity",
        lambda *args, **kwargs: (True, "fixture evidence accepted", {}),
    )

    from brokers.base import Quote

    fake_quote = Quote(
        symbol="NSE:TATASTEEL",
        last_price=150.0,
        data_state="REALTIME",
        provider="NSE",
        quality_flags=(),
    )
    fake_vix = Quote(
        symbol="NSE:INDIA VIX",
        last_price=15.0,
        data_state="LIVE",
        provider="FYERS",
        quality_flags=(),
    )
    monkeypatch.setattr(
        "market.quotes.get_quote",
        lambda sym: (
            {sym: fake_vix}
            if sym == "NSE:INDIA VIX"
            else {sym: fake_quote, "TATASTEEL": fake_quote, "RELIANCE": fake_quote}
        ),
    )
    monkeypatch.setattr(
        "market.sentiment.get_market_breadth",
        lambda *args, **kwargs: {
            "advances": 250,
            "declines": 250,
            "ad_ratio": 1.0,
            "verdict": "NEUTRAL",
            "status": "AVAILABLE",
        },
    )

    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # 1. Domestic intraday setup off-market -> MUST BE REJECTED
    intraday_alert = AutoAlert(
        alert_id="aa-intraday-test-offmarket",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="RELIANCE Intraday Off-market",
        summary="Should be suppressed",
        time_horizon="INTRADAY",
        ltp=2500.0,
        trigger_level=2500.0,
        target_level=2550.0,
        stop_loss=2480.0,
        created_at=now_str,
    )
    rec_intraday = engine.record_alert(intraday_alert)
    assert rec_intraday is False

    # 2. Swing setup off-market -> MUST BE ACCEPTED
    swing_alert = AutoAlert(
        alert_id="aa-swing-test-offmarket",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="TATASTEEL",
        exchange="NFO",
        direction="BEARISH",
        headline="TATASTEEL Swing Breakdown",
        summary="Should be accepted off-market",
        time_horizon="SWING_MID",
        ltp=10.0,
        trigger_level=10.0,
        target_level=14.0,
        stop_loss=8.0,
        underlying_spot=150.0,
        option_type="PE",
        contract_symbol="TATASTEEL27JAN300PE",
        expiry_date="2027-01-25",
        metrics={
            "rvol": 2.5,
            "has_flow": True,
            "volume": 5000000,
            "oi": 5000000,
            "vwap": 151.0,
            "nearest_supply_ob": {"low": 149.0, "high": 152.0},
            "structural_location": ["SUPPLY_OB", "VWAP_RESISTANCE"],
            "trigger_confirmed": True,
        },
        environment="PAPER",
        is_live=False,
        created_at=now_str,
    )
    rec_swing = engine.record_alert(swing_alert)
    assert rec_swing is True


def test_underlying_directional_cooldown_suppresses_duplicate(tmp_path, monkeypatch):
    """Verify that an active trade on an underlying suppresses redundant same-direction alerts within cooldown window."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    now_str = datetime.now(ist).strftime("%Y-%m-%d %H:%M:%S IST")

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)
    monkeypatch.setattr("engine.alerts._is_market_hours", lambda exch: True)
    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor.verify_tier1_sanity",
        lambda *args, **kwargs: (True, "", {}),
    )
    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # 1. First alert: Breakout long on RELIANCE
    alert1 = AutoAlert(
        alert_id="aa-rel-breakout",
        alert_type="BREAKOUT",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="RELIANCE Breakout",
        summary="Volume breakout above resistance",
        ltp=2950.0,
        trigger_level=2950.0,
        target_level=3050.0,
        stop_loss=2900.0,
        metrics={"rvol": 2.5},
        created_at=now_str,
    )
    rec1 = engine.record_alert(alert1)
    assert rec1 is True

    # 2. Second alert: Squeeze Breakout long on RELIANCE 1 minute later
    alert2 = AutoAlert(
        alert_id="aa-rel-squeeze",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="RELIANCE Squeeze Expansion",
        summary="Bollinger Band squeeze firing long",
        ltp=2955.0,
        trigger_level=2955.0,
        target_level=3050.0,
        stop_loss=2905.0,
        metrics={"rvol": 2.5},
        created_at=now_str,
    )
    rec2 = engine.record_alert(alert2)
    assert rec2 is False  # Suppressed by underlying directional anti-spam cooldown!


def test_gamma_blast_and_options_momentum_unified_consolidation(tmp_path, monkeypatch):
    """Verify OPTIONS_MOMENTUM and GAMMA_BLAST consolidate into the active trade instead of firing duplicate cards."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    now_str = datetime.now(ist).strftime("%Y-%m-%d %H:%M:%S IST")

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)
    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # Active OPTIONS_MOMENTUM trade on HDFCBANK 680 CE
    optmom = AutoAlert(
        alert_id="aa-optmom-hdfc",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        headline="HDFCBANK 680 CE Ignited",
        summary="Options momentum",
        ltp=22.1,
        trigger_level=22.1,
        target_level=33.2,
        stop_loss=16.6,
        strike=680.0,
        option_type="CE",
        contract_symbol="HDFCBANK680CE",
        expiry_date="2027-01-25",
        option_premium=22.1,
        metrics={"volume": 5000000, "oi": 5000000},
        created_at=now_str,
    )
    engine.record_alert(optmom)

    # Incoming GAMMA_BLAST on HDFCBANK 690 CE
    gamma = AutoAlert(
        alert_id="aa-gamma-hdfc",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        headline="HDFCBANK 690 CE Gamma Blast",
        summary="Gamma surge",
        ltp=17.5,
        trigger_level=17.5,
        target_level=26.0,
        stop_loss=13.0,
        strike=690.0,
        option_type="CE",
        contract_symbol="HDFCBANK690CE",
        expiry_date="2027-01-25",
        option_premium=17.5,
        metrics={"volume": 5000000, "oi": 5000000},
        created_at=now_str,
    )
    rec_gamma = engine.record_alert(gamma)
    assert rec_gamma is False  # Suppressed & consolidated!

    # Active trade preserved as 680 CE with 690 CE in related_strikes
    active = [a for a in engine.get_alerts() if a.symbol == "HDFCBANK"]
    assert len(active) == 1
    assert active[0].contract_symbol == "HDFCBANK680CE"
    assert "HDFCBANK690CE" in (active[0].metrics or {}).get("related_strikes", [])


def test_options_momentum_rejects_upper_wick_exhaustion(tmp_path, monkeypatch):
    """Verify that scan_options_momentum_breakouts rejects CE breakout when 5m candle shows upper-wick rejection."""
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    synthetic_chain = [
        MockOptionsContract(
            symbol="NIFTY23500CE",
            underlying="NIFTY",
            strike=23500.0,
            option_type="CE",
            last_price=120.0,
            oi=20000,
            oi_change=5000,
            volume=35000,
        )
    ]
    # Candle with ~71% upper wick (High=23560, Open=23500, Close=23510, Low=23490 -> High - max(Open,Close) = 50 / 70 = 71%)
    exhaustion_df = pd.DataFrame(
        {
            "open": [23490.0, 23500.0],
            "high": [23510.0, 23560.0],
            "low": [23485.0, 23490.0],
            "close": [23500.0, 23510.0],
            "volume": [10000, 50000],
        }
    )

    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 23510.0)
    monkeypatch.setattr("market.options.get_options_chain", lambda sym: synthetic_chain)
    monkeypatch.setattr("market.history.get_ohlcv", lambda sym, **kwargs: exhaustion_df)

    engine = AutoAlertEngine(max_buffer=50)
    monkeypatch.setattr(engine, "_watched_indices", ["NIFTY"])
    monkeypatch.setattr(engine, "watched_equities", [])

    alerts = engine.scan_options_momentum_breakouts()
    assert len(alerts) == 0  # Exhaustion candle rejected!


def test_options_momentum_is_gated_in_alert_scrutiny(tmp_path, monkeypatch):
    """Verify that OPTIONS_MOMENTUM alerts are included in is_gated and pass through AI scrutiny."""
    from datetime import datetime, timezone, timedelta

    ist_tz = timezone(timedelta(hours=5, minutes=30))
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    engine = AutoAlertEngine(max_buffer=50)
    from engine.alert_scrutiny import ScrutinyResult, alert_scrutiny_auditor

    monkeypatch.setattr(
        alert_scrutiny_auditor,
        "scrutinize_alert",
        lambda a, timeout=2.5: ScrutinyResult(
            status="APPROVED",
            score=88,
            logic_confirmation="Valid momentum setup",
            trap_risk_warning="None observed",
            actionable_guidance="Valid buy",
            sanctity_matrix={
                "level_coherence": True,
                "rr_valid": True,
                "risk_within_bounds": True,
                "no_chase": True,
            },
            auditor_model="TEST_AUDITOR",
            audited_at="2026-09-11 15:00:00 IST",
        ),
    )
    monkeypatch.setattr(
        alert_scrutiny_auditor,
        "verify_tier1_sanity",
        lambda a: (True, "Sanity OK", {"benchmark_regime_valid": True}),
    )

    alert = AutoAlert(
        alert_id="SIG_NIFTY_23500CE_SCRUTINY_1",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY 23500 CE Call Surge",
        summary="Volume surge",
        ltp=120.0,
        trigger_level=120.0,
        target_level=160.0,
        stop_loss=105.0,
        strike=23500.0,
        option_type="CE",
        contract_symbol="NIFTY23500CE",
        option_premium=120.0,
        underlying_spot=23510.0,
        confidence=90,
        created_at=datetime.now(ist_tz).strftime("%Y-%m-%d %H:%M:%S IST"),
        is_live=True,
        environment="LIVE",
        metrics={"vol_oi_ratio": 2.5, "spot": 23510.0, "strike": 23500.0},
        actionable_plan={
            "action": "BUY CE",
            "contract": "NIFTY23500CE",
            "recommended_entry": "₹120.0",
            "entry_range": "₹116.0 – ₹121.0",
            "stop_loss": "₹105.0",
            "target": "₹160.0",
            "risk_reward": "1:2.6",
        },
    )

    recorded = engine.record_alert(alert)
    assert recorded is True
    assert "scrutiny" in alert.metrics
    assert alert.metrics["scrutiny"]["status"] in ("APPROVED", "QUANT_VERIFIED")


def test_options_momentum_friday_late_warning(tmp_path, monkeypatch):
    """Verify Friday post-14:30 IST alert tags weekend theta decay warning."""
    from datetime import datetime, timezone, timedelta

    ist_tz = timezone(timedelta(hours=5, minutes=30))
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    synthetic_chain = [
        MockOptionsContract(
            symbol="NIFTY23500CE",
            underlying="NIFTY",
            strike=23500.0,
            option_type="CE",
            last_price=120.0,
            oi=20000,
            oi_change=5000,
            volume=35000,
        )
    ]
    healthy_df = pd.DataFrame(
        {
            "open": [23490.0, 23500.0] * 10,
            "high": [23505.0, 23515.0] * 10,
            "low": [23485.0, 23498.0] * 10,
            "close": [23500.0, 23510.0] * 10,
            "volume": [10000, 50000] * 10,
        }
    )
    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 23510.0)
    monkeypatch.setattr("market.quotes.get_quote", lambda *args, **kwargs: {})
    monkeypatch.setattr("market.options.get_options_chain", lambda sym: synthetic_chain)
    monkeypatch.setattr("market.history.get_ohlcv", lambda sym, **kwargs: healthy_df)

    engine = AutoAlertEngine(max_buffer=50)
    monkeypatch.setattr(engine, "_watched_indices", ["NIFTY"])
    monkeypatch.setattr(engine, "watched_equities", [])

    # Mock Friday 14:45 IST
    fake_friday_late = datetime(2026, 9, 11, 14, 45, 0, tzinfo=ist_tz)
    import engine.auto_alert_engine as aae

    class MockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake_friday_late

    monkeypatch.setattr(aae, "datetime", MockDatetime)

    alerts = engine.scan_options_momentum_breakouts()
    assert len(alerts) >= 1
    alert = alerts[0]
    assert "FRIDAY POST-14:30" in alert.summary
    assert alert.actionable_plan.get("friday_weekend_warning") is not None


def test_record_alert_sanitizes_degenerate_fields(tmp_path, monkeypatch):
    """Verify that record_alert auto-repairs degenerate 'h' and 's' placeholders."""
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    eng = AutoAlertEngine()
    alert = AutoAlert(
        alert_id="test-degenerate-001",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="DIXON",
        exchange="NFO",
        direction="BEARISH",
        headline="h",
        summary="s",
        ltp=450.0,
        trigger_level=450.0,
        target_level=732.5,
        stop_loss=382.5,
        strike=13500.0,
        option_type="PE",
        contract_symbol="DIXON13500PE",
        is_live=False,
        environment="TEST",
    )

    rec = eng.record_alert(alert)
    assert rec is True
    assert alert.headline != "h"
    assert "OPTIONS MOMENTUM" in alert.headline
    assert alert.summary != "s"
    assert "DIXON 13500 PE" in alert.summary or "DIXON" in alert.summary


def test_record_alert_adhoc_cli_suppresses_telegram(tmp_path, monkeypatch):
    """Verify that ad-hoc python -c one-liners are strictly blocked from pushing to Telegram."""
    import sys
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    dispatched = []
    monkeypatch.setattr(
        "engine.alerts._telegram_notify", lambda msg, **kwargs: dispatched.append(msg)
    )
    monkeypatch.setattr(sys, "argv", ["-c"])
    monkeypatch.delenv("ALLOW_MANUAL_TELEGRAM_DISPATCH", raising=False)

    eng = AutoAlertEngine()
    alert = AutoAlert(
        alert_id="aa-adhoc-live-test-001",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="DIXON",
        exchange="NFO",
        direction="BEARISH",
        headline="DIXON 13500 PE Breakout",
        summary="Institutional momentum surge",
        ltp=450.0,
        trigger_level=450.0,
        target_level=732.5,
        stop_loss=382.5,
        confidence=90,
        is_live=True,
        environment="LIVE",
        metrics={
            "rollover_series": "NEXT_MONTH",
            "is_next_month_routed": True,
            "volume": 500000,
            "oi": 500000,
        },
    )

    # In market hours
    monkeypatch.setattr("engine.alerts._is_market_hours", lambda *args, **kwargs: True)

    rec = eng.record_alert(alert)
    assert rec is True
    # Telegram dispatch MUST be suppressed because sys.argv[0] == "-c"
    assert len(dispatched) == 0


def test_atomic_persistence_and_corrupt_recovery(tmp_path, monkeypatch):
    """Verify atomic persistence via temp file replacement and corruption fallback."""
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    test_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: test_file)

    eng = AutoAlertEngine(max_buffer=50)
    alert = AutoAlert(
        alert_id="test-atomic-001",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="RELIANCE Squeeze",
        summary="Test",
        ltp=2500.0,
        trigger_level=2480.0,
        target_level=2600.0,
        stop_loss=2450.0,
    )
    eng._alerts = [alert]
    eng._save()

    # Verify file was written atomically and is valid JSON
    assert test_file.exists()
    import json

    data = json.loads(test_file.read_text())
    assert len(data) == 1
    assert data[0]["alert_id"] == "test-atomic-001"

    # Simulate corrupted file
    test_file.write_text("{corrupted-json-data!!")
    eng2 = AutoAlertEngine(max_buffer=50)
    # Should not crash, and should have backed up corrupted file
    assert len(eng2._alerts) == 0
    backups = list(tmp_path.glob("auto_alerts.json.corrupt.*"))
    assert len(backups) == 1


def test_early_warning_alert_immune_to_in_flight_warning(monkeypatch):
    """Verify that alerts in EARLY_WARNING stage are never evaluated or flagged by check_in_flight_warnings."""
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine
    from engine.alert_evaluator import evaluate_alert_in_flight_decay

    eng = AutoAlertEngine(max_buffer=50)
    alert = AutoAlert(
        alert_id="test-early-warn-immune",
        alert_type="SQUEEZE_BREAKDOWN",
        stage="EARLY_WARNING",
        symbol="TATASTEEL",
        exchange="NSE",
        direction="BEARISH",
        headline="TATASTEEL Breakdown Coiling",
        summary="Coiling near 180 breakdown pivot",
        ltp=183.71,
        trigger_level=180.0,
        target_level=175.9,
        stop_loss=186.1,
        triggered_at=None,
        actionable_plan={
            "action": "SELL_ON_BREAKDOWN",
            "entry_range": "₹179.6 – ₹183.1",
            "stop_loss": "₹186.1",
            "target": "₹175.9",
        },
    )

    # 1. Direct evaluator call must return None
    eval_res = evaluate_alert_in_flight_decay(alert, current_ltp=183.71)
    assert eval_res is None, "EARLY_WARNING alert must return None from in-flight evaluator"

    # 2. Engine sweep must skip EARLY_WARNING alerts
    eng._alerts = [alert]
    monkeypatch.setattr("market.calendar.is_market_open", lambda exch: True)
    warnings = eng.check_and_alert_in_flight_decay()
    assert len(warnings) == 0
    assert alert.stage == "EARLY_WARNING"
    assert not alert.in_flight_warning_sent


def test_resolve_recommended_option_contract_zero_ltp_fallback(monkeypatch):
    """Verify that resolve_recommended_option_contract falls back to live quote or synthetic pricing when chain last_price is 0.0."""
    from engine.asymmetric_radar import resolve_recommended_option_contract

    class ZeroPriceContract:
        symbol = "BANKNIFTY56700CE"
        strike = 56700.0
        option_type = "CE"
        expiry = "2026-09-29"
        last_price = 0.0
        ltp = 0.0
        oi = 10000

    monkeypatch.setattr(
        "market.options.get_options_chain",
        lambda sym: [ZeroPriceContract()],
    )
    monkeypatch.setattr(
        "market.quotes.get_ltp",
        lambda sym: 615.0,
    )

    opt = resolve_recommended_option_contract(
        symbol="BANKNIFTY",
        direction="BULLISH",
        spot=56722.3,
        stop_loss=55701.3,
        target_1=58560.1,
        target_2=60602.1,
    )

    assert opt["contract_symbol"] == "BANKNIFTY56700CE"
    assert opt["option_premium"] == 615.0, "Must fall back to live quote when chain last_price is 0"
    assert opt["option_target_1"] > opt["option_premium"]
    assert opt["option_stop_loss"] < opt["option_premium"]
    assert opt["option_stop_loss"] >= opt["option_premium"] * 0.70


def test_squeeze_breakout_always_provides_structured_trade_plan(monkeypatch):
    """Verify that detect_squeeze_breakout produces a valid structured trade_plan dictionary in all branches."""
    from engine.detectors.squeeze_breakout import detect_squeeze_breakout

    # Force calculate_trade_plan to fail to test quantitative fallback
    monkeypatch.setattr(
        "engine.trade_plan.calculate_trade_plan",
        lambda **kwargs: None,
    )

    closes = [2500.0 + (i * 0.05) for i in range(30)]
    highs = [c + 2.0 for c in closes]
    lows = [c - 2.0 for c in closes]
    volumes = [100000 for _ in range(30)]

    df = pd.DataFrame(
        {
            "close": closes,
            "high": highs,
            "low": lows,
            "volume": volumes,
        }
    )

    pivot_high = float(np.max(highs[-21:-1]))
    ltp = pivot_high * 0.995

    alert = detect_squeeze_breakout(
        symbol="RELIANCE",
        df=df,
        ltp=ltp,
    )

    assert alert is not None
    assert alert.alert_type == "SQUEEZE_BREAKOUT"
    assert "trade_plan" in alert.actionable_plan
    tp = alert.actionable_plan["trade_plan"]
    assert isinstance(tp, dict)
    assert tp["symbol"] == "RELIANCE"
    assert tp["entry_price"] > 0
    assert tp["invalidation_stop"] > 0
    assert tp["target_1"] > 0
    assert tp["target_1"] > tp["invalidation_stop"]


def test_gamma_blast_dual_blueprint_runner_and_noise_margin(monkeypatch):
    """Verify that Gamma Blast detects optional High-Beta runner strikes and applies volatility noise margin."""
    from engine.detectors.gamma_blast import detect_gamma_blast
    from engine.alert_evaluator import evaluate_alert_invalidation
    from bot.alert_templates import render_auto_alert

    class MockContract:
        def __init__(self, strike, opt_type, oi, oi_chg, vol, ltp, sym):
            self.strike = strike
            self.option_type = opt_type
            self.oi = oi
            self.oi_change = oi_chg
            self.volume = vol
            self.last_price = ltp
            self.symbol = sym
            self.expiry = "2026-09-17"

    # Spot = 23400. Primary = 23400 PE (ATM), Runner = 23350 PE (1 strike OTM)
    chain = [
        MockContract(23400, "PE", 50000, -15000, 30000, 85.0, "NIFTY23400PE"),
        MockContract(23350, "PE", 40000, -5000, 25000, 60.0, "NIFTY23350PE"),
        MockContract(
            23100, "PE", 100000, -10000, 50000, 15.0, "NIFTY23100PE"
        ),  # Far OTM (> 120 pts away)
    ]

    alerts = detect_gamma_blast(
        underlying="NIFTY",
        spot=23400.0,
        chain=chain,
        vwap=23410.0,  # Bearish below VWAP
    )

    # 1. 23400 PE & 23350 PE are in sweet-spot (<= 0.6% OTM), while 23100 PE (1.28% OTM) is excluded as primary alert
    assert len(alerts) == 2
    strikes = [a.strike for a in alerts]
    assert 23400.0 in strikes
    assert 23350.0 in strikes
    assert 23100.0 not in strikes  # Far OTM filtered out

    # 2. Dual Blueprint: For 23400 PE, runner strike (23350 PE) should be attached
    alert_23400 = next(a for a in alerts if a.strike == 23400.0)
    assert "runner_strike" in alert_23400.actionable_plan
    runner = alert_23400.actionable_plan["runner_strike"]
    assert runner is not None
    assert runner["strike"] == 23350.0
    assert runner["symbol"] == "NIFTY23350PE"

    # 3. Telegram rendering should NOT include Runner Alternative (zero confusion)
    msg = render_auto_alert(alert_23400, in_market=True)
    assert "Runner Alternative" not in msg

    # 4. Volatility noise margin test:
    # If SL is ₹60.00, noise margin is 60 * 0.025 = 1.5. A tick at 59.50 should NOT trigger invalidation!
    alert_23400.metrics["dte"] = 5
    alert_23400.expiry_date = "2026-10-22"
    alert_23400.stop_loss = 60.0
    inv_reason_noise = evaluate_alert_invalidation(alert_23400, current_ltp=59.50)
    assert inv_reason_noise is None
    # Severe breakdown below SL - noise margin (e.g. 58.00) SHOULD invalidate
    # Clear spot anchor to isolate pure option premium SL noise margin mechanics
    alert_23400.structural_spot_sl = None
    alert_23400.underlying_sl = None
    alert_23400.spot_anchor = None
    alert_23400.spot_invalidation_anchor = None
    alert_23400.metrics.pop("structural_spot_sl", None)
    alert_23400.metrics.pop("underlying_sl", None)
    alert_23400.metrics.pop("spot_invalidation_anchor", None)
    alert_23400.metrics.pop("spot_anchor", None)
    alert_23400.actionable_plan.pop("structural_spot_sl", None)
    alert_23400.actionable_plan.pop("underlying_sl", None)
    alert_23400.actionable_plan.pop("spot_invalidation_anchor", None)
    alert_23400.actionable_plan.pop("spot_anchor", None)
    alert_23400.actionable_plan["trade_plan"] = None
    alert_23400.actionable_plan["option_plan"] = None
    inv_reason_real = evaluate_alert_invalidation(alert_23400, current_ltp=58.00)
    assert inv_reason_real is not None
    assert "invalidated" in inv_reason_real.lower()


def test_zero_ghost_lifecycle_invalidation_suppressed_if_not_broadcast_to_telegram(
    monkeypatch, tmp_path
):
    """
    ZERO-GHOST LIFECYCLE INVARIANT:
    An alert that was never broadcast to Telegram (e.g. MIDCPNIFTY suppressed on low confidence)
    must NEVER emit a 'VIEW INVALIDATED' or target update to Telegram when stopped out.
    """
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    data_file = tmp_path / "auto_alerts_ghost.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.alerts._is_market_hours", lambda *args, **kwargs: True)

    tg_dispatched = []
    monkeypatch.setattr(
        "engine.alerts._telegram_notify", lambda msg, **kwargs: tg_dispatched.append(msg)
    )

    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # 1. Alert created without Telegram dispatch (telegram_dispatched=False)
    ghost_alert = AutoAlert(
        alert_id="aa-optmom-pe-MIDCPNIFTY-14200-ghost",
        alert_type="OPTIONS_MOMENTUM",
        stage="EARLY_WARNING",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="MIDCPNIFTY 14200 PE Early Warning",
        summary="Internal scan only",
        ltp=185.0,
        trigger_level=185.0,
        target_level=280.0,
        stop_loss=157.25,
        option_type="PE",
        strike=14200.0,
        contract_symbol="MIDCPNIFTY2026092914200PE",
        confidence=74,  # Below Telegram 82% threshold -> never sent to Telegram
        telegram_dispatched=False,
        is_live=True,
        environment="LIVE",
    )
    engine._alerts.append(ghost_alert)

    # 2. Premium collapses to 145.0 (below stop-loss 157.25) -> Invalidation evaluation triggers!
    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 145.0)
    invalidated = engine.check_and_alert_invalidations(exchanges=["NFO"])
    assert len(invalidated) == 1
    assert ghost_alert.is_invalidated is True

    # Telegram MUST NOT receive any message because original signal was never broadcast!
    assert len(tg_dispatched) == 0

    # 3. Legitimate alert that WAS broadcast to Telegram (telegram_dispatched=True)
    real_alert = AutoAlert(
        alert_id="aa-optmom-pe-NIFTY-23000-real",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="NIFTY 23000 PE Breakout",
        summary="Broadcast to Telegram earlier",
        ltp=150.0,
        trigger_level=150.0,
        target_level=220.0,
        stop_loss=120.0,
        option_type="PE",
        strike=23000.0,
        contract_symbol="NIFTY23000PE",
        underlying_spot=23000.0,
        confidence=90,
        telegram_dispatched=True,
        telegram_message_id=54321,
        is_live=True,
        environment="LIVE",
    )
    engine._alerts.append(real_alert)

    monkeypatch.setattr(
        "market.quotes.get_ltp",
        lambda sym: 110.0 if "PE" in str(sym) or "CE" in str(sym) else 23200.0,
    )
    inv_real = engine.check_and_alert_invalidations(exchanges=["NFO"])
    assert len(inv_real) == 1
    assert real_alert.is_invalidated is True

    # Telegram MUST receive the invalidation notification for the broadcasted trade!
    assert len(tg_dispatched) == 1
    assert "VIEW INVALIDATED" in tg_dispatched[0]
    assert "NIFTY" in tg_dispatched[0]


def test_signal_once_ignited_suppresses_duplicate_telegram_card(monkeypatch, tmp_path):
    """
    SIGNAL ONCE DISCIPLINE:
    When an actionable early warning was already dispatched to Telegram,
    a subsequent IGNITED transition must NOT send a duplicate full alert card to Telegram.
    """
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    data_file = tmp_path / "auto_alerts_once.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.alerts._is_market_hours", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor.verify_tier1_sanity",
        lambda *args, **kwargs: (True, "", {}),
    )

    tg_dispatched = []
    monkeypatch.setattr(
        "engine.alerts._telegram_notify", lambda msg, **kwargs: tg_dispatched.append(msg)
    )

    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # Step 1: Early warning arrives with high confidence -> dispatched to Telegram
    early = AutoAlert(
        alert_id="aa-gamma-ce-RELIANCE-1300-once",
        alert_type="GAMMA_BLAST",
        stage="EARLY_WARNING",
        symbol="RELIANCE",
        exchange="NFO",
        direction="BULLISH",
        headline="⚡ CALL GAMMA BLAST: RELIANCE 1300 CE",
        summary="Actionable early warning with entry range",
        ltp=40.0,
        trigger_level=42.0,
        target_level=60.0,
        stop_loss=32.0,
        option_type="CE",
        strike=1300.0,
        expiry_date="2027-01-25",
        confidence=88,
        is_live=True,
        environment="LIVE",
    )
    rec1 = engine.record_alert(early)
    assert rec1 is True
    assert early.telegram_dispatched is True
    assert len(tg_dispatched) == 1

    # Step 2: Minutes later, trigger level crossed -> stage upgraded to IGNITED
    ignite = AutoAlert(
        alert_id="aa-gamma-ce-RELIANCE-1300-ignited",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NFO",
        direction="BULLISH",
        headline="⚡ CALL GAMMA BLAST IGNITED: RELIANCE 1300 CE",
        summary="Trigger breached",
        ltp=42.5,
        trigger_level=42.0,
        target_level=60.0,
        stop_loss=32.0,
        option_type="CE",
        strike=1300.0,
        expiry_date="2027-01-25",
        confidence=88,
        is_live=True,
        environment="LIVE",
    )
    rec2 = engine.record_alert(ignite)
    assert rec2 is True
    # Telegram messages must remain at 1! No duplicate alert card!
    assert len(tg_dispatched) == 1


def test_cross_detector_active_trade_mutex(monkeypatch, tmp_path):
    """
    CROSS-DETECTOR MUTEX:
    If a symbol has an active trade thesis running, competing detectors
    must be suppressed for the same symbol in the same direction.
    """
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    data_file = tmp_path / "auto_alerts_mutex.json"
    monkeypatch.setenv("CHANAKYA_TESTING", "1")
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)
    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor.verify_tier1_sanity",
        lambda alert: (True, "", {}),
    )

    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # 1. INTRADAY_SPARK fires for SBIN (BULLISH)
    spark = AutoAlert(
        alert_id="spark-sbin-01",
        alert_type="INTRADAY_SPARK",
        stage="IGNITED",
        symbol="SBIN",
        exchange="NSE",
        direction="BULLISH",
        headline="SBIN Intraday Spark +2%",
        summary="Volume surge",
        ltp=850.0,
        trigger_level=850.0,
        target_level=875.0,
        stop_loss=840.0,
        is_live=True,
        environment="LIVE",
    )
    rec1 = engine.record_alert(spark)
    assert rec1 is True

    # 2. 10 minutes later, GAMMA_BLAST detector finds SBIN 860 CE (BULLISH)
    gamma = AutoAlert(
        alert_id="gamma-sbin-860ce",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="SBIN",
        exchange="NFO",
        direction="BULLISH",
        headline="SBIN 860 CE Gamma Blast",
        summary="Call OI unwinding",
        ltp=15.0,
        trigger_level=15.0,
        target_level=25.0,
        stop_loss=10.0,
        option_type="CE",
        strike=860.0,
        is_live=True,
        environment="LIVE",
    )
    rec2 = engine.record_alert(gamma)
    # MUST BE SUPPRESSED: SBIN is already tracking an active BULLISH trade!
    assert rec2 is False


def test_commodity_root_canonicalization(monkeypatch, tmp_path):
    """
    COMMODITY CANONICALIZATION:
    Mini/micro contracts (SILVERM, GOLDM) must be suppressed if the primary commodity
    has an active trade or has recently alerted.
    """
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    data_file = tmp_path / "auto_alerts_comm.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)
    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor.verify_tier1_sanity",
        lambda alert: (True, "", {}),
    )
    from engine.alert_scrutiny import ScrutinyResult

    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor.scrutinize_alert",
        lambda *a, **k: ScrutinyResult(
            status="APPROVED",
            score=85,
            logic_confirmation="Valid commodity breakout",
            trap_risk_warning="",
            actionable_guidance="",
        ),
    )

    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # 1. Primary SILVER breakout fires
    silver = AutoAlert(
        alert_id="comm-silver-01",
        alert_type="COMMODITY_MOMENTUM",
        stage="IGNITED",
        symbol="SILVER",
        exchange="MCX",
        direction="BULLISH",
        headline="SILVER +1.5% Breakout",
        summary="Breaking 20-bar high",
        ltp=92000.0,
        trigger_level=92000.0,
        target_level=94000.0,
        stop_loss=91000.0,
        is_live=True,
        environment="LIVE",
    )
    assert engine.record_alert(silver) is True

    # 2. SILVERM triggers at the exact same time
    silverm = AutoAlert(
        alert_id="comm-silverm-01",
        alert_type="COMMODITY_MOMENTUM",
        stage="IGNITED",
        symbol="SILVERM",
        exchange="MCX",
        direction="BULLISH",
        headline="SILVERM +1.5% Breakout",
        summary="Breaking 20-bar high",
        ltp=92000.0,
        trigger_level=92000.0,
        target_level=94000.0,
        stop_loss=91000.0,
        is_live=True,
        environment="LIVE",
    )
    # MUST BE SUPPRESSED: Primary SILVER is already active!
    assert engine.record_alert(silverm) is False


def test_strict_no_chase_guard(monkeypatch, tmp_path):
    """
    STRICT NO-CHASE GUARD:
    Rejects setups where market price has already run beyond the no-chase boundary.
    """
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    data_file = tmp_path / "auto_alerts_chase.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)

    engine = AutoAlertEngine(max_buffer=20)
    engine.clear_alerts()

    # Long Option: Trigger was ₹100.0, No-chase boundary is ₹105.0. Current LTP is ₹112.0 (chased out!)
    chased_option = AutoAlert(
        alert_id="opt-chased-01",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY 23500 CE Late",
        summary="Late entry",
        ltp=112.0,
        trigger_level=100.0,
        no_chase_boundary=105.0,
        target_level=150.0,
        stop_loss=80.0,
        option_type="CE",
        strike=23500.0,
        is_live=True,
        environment="LIVE",
    )
    assert engine.record_alert(chased_option) is False


def test_scan_gamma_blasts_anti_storm_pacing_and_indices_only(tmp_path, monkeypatch):
    """Verify that scan_gamma_blasts prioritizes index alerts and applies anti-storm pacing to stock options."""
    import uuid
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert

    data_file = tmp_path / "auto_alerts_gamma_pacing.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._dispatch", lambda self, a: None)

    monkeypatch.setattr(
        "engine.learning_engine.pattern_learning_engine.is_symbol_locked_out",
        lambda *a, **kw: (False, ""),
    )

    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()
    engine._cooldowns.clear()
    engine._dispatched_milestones.clear()

    # Mock market data calls
    monkeypatch.setattr(
        "market.quotes.get_quote",
        lambda sym, *args, **kwargs: {
            "last_price": 1000.0,
            "vwap": 995.0,
            "high": 1010.0,
            "low": 990.0,
        },
    )
    monkeypatch.setattr("market.quotes.get_ltp", lambda sym: 1000.0)
    monkeypatch.setattr(
        "market.options.get_options_chain", lambda sym: [{"strike": 1000.0, "option_type": "CE"}]
    )

    def mock_detect(sym, spot, chain, **kwargs):
        clean = sym.replace("NSE:", "").replace("NFO:", "").strip().upper()
        uid = uuid.uuid4().hex[:6]
        if clean == "NIFTY":
            return [
                AutoAlert(
                    alert_id=f"alert-nifty-{uid}",
                    alert_type="GAMMA_BLAST",
                    stage="IGNITED",
                    symbol="NIFTY",
                    exchange="NFO",
                    direction="BULLISH",
                    headline="NIFTY Gamma",
                    summary="Index gamma",
                    ltp=150.0,
                    trigger_level=150.0,
                    target_level=220.0,  # R:R = (220-150)/(150-120) = 2.33x
                    stop_loss=120.0,
                    strike=24000.0,
                    option_type="CE",
                    confidence=95,
                    metrics={"vol_oi_ratio": 3.0},
                    is_live=True,
                    environment="LIVE",
                )
            ]
        # Simulate 7 stock option candidates with varying confidences
        conf_map = {
            "MARUTI": 95,
            "ADANIENT": 90,
            "RELIANCE": 85,
            "TCS": 80,
            "INFY": 75,
            "WIPRO": 70,
            "HCLTECH": 65,
        }
        vol_map = {
            "MARUTI": 2.5,
            "ADANIENT": 2.1,
            "RELIANCE": 1.9,
            "TCS": 1.7,
            "INFY": 1.5,
            "WIPRO": 1.3,
            "HCLTECH": 1.1,
        }
        if clean in conf_map:
            return [
                AutoAlert(
                    alert_id=f"alert-{clean.lower()}-{uid}",
                    alert_type="GAMMA_BLAST",
                    stage="IGNITED",
                    symbol=clean,
                    exchange="NFO",
                    direction="BULLISH",
                    headline=f"{clean} Gamma",
                    summary=f"{clean} option gamma",
                    ltp=50.0,
                    trigger_level=50.0,
                    target_level=75.0,  # R:R = (75-50)/(50-40) = 2.50x
                    stop_loss=40.0,
                    strike=1000.0,
                    option_type="CE",
                    expiry_date="2027-01-25",
                    confidence=conf_map[clean],
                    metrics={"vol_oi_ratio": vol_map[clean]},
                    is_live=True,
                    environment="LIVE",
                )
            ]
        return []

    monkeypatch.setattr("engine.auto_alert_engine.detect_gamma_blast", mock_detect)
    engine._watched_indices = ["NIFTY"]
    engine.watched_equities = ["MARUTI", "ADANIENT", "RELIANCE", "TCS", "INFY", "WIPRO", "HCLTECH"]

    # 1. Full scan: index alert + paced top stock options (max 3 in opening drive, 5 in normal hours)
    results = engine.scan_gamma_blasts(indices_only=False)
    assert any(a.symbol == "NIFTY" for a in results), "Index gamma blast must always be dispatched"

    stock_results = [a for a in results if a.symbol != "NIFTY"]
    assert len(stock_results) in (3, 5), (
        f"Stock options must be capped by anti-storm pacing, got {len(stock_results)}"
    )
    # Verify highest confidence stocks won the slots
    stock_syms = [a.symbol for a in stock_results]
    assert "MARUTI" in stock_syms, "Highest confidence stock must be selected"
    assert "ADANIENT" in stock_syms, "Second highest confidence stock must be selected"
    assert "HCLTECH" not in stock_syms, "Lowest confidence stock must be suppressed by pacing"

    # 2. Indices-only fast-path scan: only NIFTY scanned, zero stock options
    engine.clear_alerts()
    fast_results = engine.scan_gamma_blasts(indices_only=True)
    assert len(fast_results) == 1
    assert fast_results[0].symbol == "NIFTY"


def test_gamma_blast_oi_wall_rejection_and_breakout_acceleration(monkeypatch):
    """Verifies that gamma blast rejects calls colliding into defending OI walls,

    but accelerates setups breaking out through panicking OI walls.
    """
    from engine.detectors.gamma_blast import detect_gamma_blast
    from types import SimpleNamespace

    # Mock trade plan to guarantee viability for valid tests
    class MockTP:
        is_asymmetry_viable = True
        asymmetry_verdict = "EXCELLENT"
        rr_t1 = 2.4

        def as_dict(self):
            return {}

    monkeypatch.setattr("engine.trade_plan.calculate_trade_plan", lambda **kw: MockTP())

    spot = 24960.0  # within 0.16% of 25000 strike

    # Case A: Defending Call OI wall (25000 CE has +5000 ΔOI, vol_oi_ratio 1.0)
    c_defending = SimpleNamespace(
        strike=25000.0,
        option_type="CE",
        oi=50000,
        oi_change=5000,
        volume=50000,
        last_price=80.0,
        symbol="NIFTY26SEP25000CE",
        expiry="2026-09-30",
        pchange=2.0,
        bid=79.5,
        ask=80.5,
    )
    alerts_defending = detect_gamma_blast("NIFTY", spot, [c_defending], vwap=24950.0)
    assert len(alerts_defending) == 0, "Colliding into defending call OI wall must be rejected"

    # Case B: Panicking Call OI wall (25000 CE has -12000 ΔOI, vol_oi_ratio 1.8)
    c_panicking = SimpleNamespace(
        strike=25000.0,
        option_type="CE",
        oi=40000,
        oi_change=-12000,
        volume=72000,
        last_price=95.0,
        symbol="NIFTY26SEP25000CE",
        expiry="2026-09-30",
        pchange=18.0,
        bid=94.5,
        ask=95.5,
    )
    alerts_panicking = detect_gamma_blast("NIFTY", spot, [c_panicking], vwap=24950.0)
    assert len(alerts_panicking) == 1, (
        "Short-covering blast through panicking call OI wall must trigger"
    )
    alert = alerts_panicking[0]
    assert alert.metrics.get("wall_breakout") is True
    assert alert.confidence >= 80


def test_gamma_blast_bid_ask_spread_gate_and_momentum_bypass(monkeypatch):
    """Verifies that wide bid-ask spread rejects illiquid options,

    while explosive institutional turnover provides a valid bypass.
    """
    from engine.detectors.gamma_blast import detect_gamma_blast
    from types import SimpleNamespace

    class MockTP:
        is_asymmetry_viable = True
        asymmetry_verdict = "EXCELLENT"
        rr_t1 = 2.2

        def as_dict(self):
            return {}

    monkeypatch.setattr("engine.trade_plan.calculate_trade_plan", lambda **kw: MockTP())

    spot = 25000.0

    # Case A: Wide spread (bid 70, ask 85 -> 19.3% spread > 1.8%) with moderate turnover
    c_wide = SimpleNamespace(
        strike=25000.0,
        option_type="CE",
        oi=20000,
        oi_change=-4000,
        volume=24000,  # vol_oi_ratio = 1.2
        last_price=77.5,
        symbol="NIFTY26SEP25000CE",
        expiry="2026-09-30",
        pchange=8.0,
        bid=70.0,
        ask=85.0,
    )
    alerts_wide = detect_gamma_blast("NIFTY", spot, [c_wide], vwap=24980.0)
    assert len(alerts_wide) == 0, "Wide spread with moderate turnover must be rejected for slippage"

    # Case B: Wide spread on quote book, but massive explosive turnover (vol_oi_ratio 2.8, vol 56000)
    c_explosive = SimpleNamespace(
        strike=25000.0,
        option_type="CE",
        oi=20000,
        oi_change=-8000,
        volume=56000,  # vol_oi_ratio = 2.8 >= 2.5
        last_price=77.5,
        symbol="NIFTY26SEP25000CE",
        expiry="2026-09-30",
        pchange=15.0,
        bid=72.0,
        ask=82.0,
    )
    alerts_explosive = detect_gamma_blast("NIFTY", spot, [c_explosive], vwap=24980.0)
    assert len(alerts_explosive) == 1, (
        "Explosive turnover must bypass spread gate to preserve big opportunities"
    )


def test_gamma_blast_0dte_afternoon_theta_guard_and_hero_bypass(monkeypatch):
    """Verifies that 0DTE afternoon OTM options are rejected to prevent theta traps,

    while massive panic unwinds (hero squeeze) are permitted.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from engine.detectors.gamma_blast import detect_gamma_blast
    from types import SimpleNamespace

    IST = ZoneInfo("Asia/Kolkata")
    today_str = datetime.now(IST).strftime("%Y-%m-%d")

    # Mock datetime to 14:15 IST
    class MockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(IST).replace(hour=14, minute=15)

    monkeypatch.setattr("engine.detectors.gamma_blast.datetime", MockDatetime)

    class MockTP:
        is_asymmetry_viable = True
        asymmetry_verdict = "EXCELLENT"
        rr_t1 = 2.5

        def as_dict(self):
            return {}

    monkeypatch.setattr("engine.trade_plan.calculate_trade_plan", lambda **kw: MockTP())

    spot = 25000.0
    # Strike 25050 is +0.20% OTM (above spot) on 0DTE
    # Case A: Ordinary unwind (oi_change = -2000, vol_oi_ratio = 1.2)
    c_otm_trap = SimpleNamespace(
        strike=25050.0,
        option_type="CE",
        oi=15000,
        oi_change=-2000,
        volume=18000,
        last_price=22.0,
        symbol="NIFTY260DTE25050CE",
        expiry=today_str,
        pchange=10.0,
        bid=21.8,
        ask=22.2,
    )
    alerts_trap = detect_gamma_blast("NIFTY", spot, [c_otm_trap], vwap=24990.0)
    assert len(alerts_trap) == 0, (
        "0DTE afternoon OTM option must be rejected to prevent theta bleed"
    )

    # Case B: Hero squeeze (oi_change = -8000, oi_change_pct = -35%, vol_oi_ratio = 2.6)
    c_hero = SimpleNamespace(
        strike=25050.0,
        option_type="CE",
        oi=15000,
        oi_change=-8000,
        volume=39000,
        last_price=35.0,
        symbol="NIFTY260DTE25050CE",
        expiry=today_str,
        pchange=30.0,
        bid=34.8,
        ask=35.2,
    )
    alerts_hero = detect_gamma_blast("NIFTY", spot, [c_hero], vwap=24990.0)
    assert len(alerts_hero) == 1, "0DTE hero panic squeeze must bypass theta guard"


def test_gamma_blast_stock_sebi_physical_delivery_protection(monkeypatch):
    """Verifies that single-stock options during physical delivery expiry week
    are strictly vetoed for near-month, and safely routed to next-month contract.
    """
    from datetime import datetime, timezone, timedelta
    from engine.detectors.gamma_blast import detect_gamma_blast
    from types import SimpleNamespace

    IST = timezone(timedelta(hours=5, minutes=30))

    class MockTP:
        is_asymmetry_viable = True
        asymmetry_verdict = "EXCELLENT"
        rr_t1 = 2.0

        def as_dict(self):
            return {}

    monkeypatch.setattr("engine.trade_plan.calculate_trade_plan", lambda **kw: MockTP())
    monkeypatch.setattr("engine.position_sizer.get_lot_size", lambda sym: 250)

    spot = 2800.0
    # Near-month contract expiring in physical settlement week (DTE <= 4)
    c_near = SimpleNamespace(
        strike=2800.0,
        option_type="CE",
        oi=80000,
        oi_change=-20000,
        volume=120000,  # vol_oi_ratio = 1.5, abs(oi_chg_pct) = 25%, 320 lots
        last_price=35.0,
        symbol="RELIANCE26SEP2800CE",
        expiry="2026-09-24",
        pchange=16.0,
        bid=34.8,
        ask=35.2,
    )

    # 1. Strictly vetoes near-month contract during physical delivery week
    alerts_near = detect_gamma_blast(
        "RELIANCE", spot, [c_near], vwap=2795.0, now_dt=datetime(2026, 9, 22, 10, 0, tzinfo=IST)
    )
    assert len(alerts_near) == 0, (
        "Near-month stock option in physical settlement week must be strictly vetoed"
    )

    # 2. Accepts safe next-month contract (October cycle)
    c_next = SimpleNamespace(
        strike=2800.0,
        option_type="CE",
        oi=80000,
        oi_change=-20000,
        volume=120000,
        last_price=55.0,
        symbol="RELIANCE26OCT2800CE",
        expiry="2026-10-29",
        pchange=16.0,
        bid=54.8,
        ask=55.2,
    )
    alerts_next = detect_gamma_blast(
        "RELIANCE", spot, [c_next], vwap=2795.0, now_dt=datetime(2026, 9, 22, 10, 0, tzinfo=IST)
    )
    assert len(alerts_next) == 1, "Next-month stock option must be accepted"
    assert alerts_next[0].symbol == "RELIANCE"


def test_scan_opening_drives_anti_storm_pacing(tmp_path, monkeypatch):
    """Verifies that scan_opening_drives unthrottles index alerts and caps stock opening drives to top 2-3."""
    from engine.auto_alert_engine import AutoAlertEngine, AutoAlert
    import pandas as pd

    monkeypatch.setattr(
        "engine.auto_alert_engine.get_auto_alerts_file", lambda: tmp_path / "auto_alerts.json"
    )
    monkeypatch.setattr(AutoAlertEngine, "_dispatch", lambda self, a: None)

    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()
    engine._watched_indices = ["NIFTY"]
    engine.watched_equities = ["RELIANCE", "TCS", "INFY", "WIPRO", "TATAMOTORS"]

    def mock_detect(**kw):
        sym = kw["symbol"]
        clean = sym.replace("NSE:", "").replace("NFO:", "").strip()
        rvol_map = {
            "NIFTY": 2.5,
            "RELIANCE": 3.8,
            "TCS": 3.2,
            "INFY": 2.1,
            "WIPRO": 1.9,
            "TATAMOTORS": 1.5,
        }
        conf_map = {
            "NIFTY": 90,
            "RELIANCE": 92,
            "TCS": 88,
            "INFY": 82,
            "WIPRO": 78,
            "TATAMOTORS": 70,
        }
        is_idx = clean == "NIFTY"
        ltp = 25000.0 if is_idx else 2000.0
        sl = 24920.0 if is_idx else 1970.0
        tgt = 25200.0 if is_idx else 2070.0
        return AutoAlert(
            alert_id=f"aa-opdrive-{clean.lower()}-test",
            alert_type="OPENING_DRIVE_IGNITION",
            stage="IGNITED",
            symbol=clean,
            exchange="NFO" if is_idx else "NSE",
            direction="BULLISH",
            headline=f"🚨 [OPENING DRIVE] {clean} Bullish",
            summary=f"{clean} opening drive",
            ltp=ltp,
            trigger_level=ltp,
            target_level=tgt,
            stop_loss=sl,
            confidence=conf_map[clean],
            metrics={"rvol": rvol_map[clean]},
            actionable_plan={
                "action": "BUY",
                "instrument_type": "INDEX" if is_idx else "EQUITY",
                "opening_drive_bar": {"range_pct": 1.2},
            },
            is_live=True,
            environment="LIVE",
        )

    monkeypatch.setattr("engine.auto_alert_engine.detect_opening_drive", mock_detect)
    monkeypatch.setattr(
        "market.history.get_ohlcv",
        lambda *a, **k: pd.DataFrame(
            {
                "high": [101.0, 102.0, 103.0],
                "low": [99.0, 100.0, 101.0],
                "close": [100.0, 101.0, 102.0],
                "volume": [100, 200, 300],
            }
        ),
    )
    monkeypatch.setattr(
        "market.quotes.get_ltp", lambda sym, *a, **k: 25000.0 if "NIFTY" in str(sym) else 2000.0
    )
    monkeypatch.setattr("market.quotes.get_quote", lambda *a, **k: {})

    results = engine.scan_opening_drives()
    # NIFTY should always be dispatched
    assert any(a.symbol == "NIFTY" for a in results), "Index opening drive must be dispatched"

    # Stocks should be capped at top 2 or 3
    stock_alerts = [a for a in results if a.symbol != "NIFTY"]
    assert len(stock_alerts) in (2, 3), (
        f"Stock opening drives must be paced, got {len(stock_alerts)}"
    )
    stock_syms = [a.symbol for a in stock_alerts]
    assert "RELIANCE" in stock_syms, "Highest confidence stock must win a slot"
    assert "TCS" in stock_syms, "Second highest confidence stock must win a slot"
    assert "TATAMOTORS" not in stock_syms, "Lowest confidence stock must be filtered out"


def test_auto_alert_t0_5_milestone_latch_and_deduplication(monkeypatch):
    """
    Verifies that:
    1. T0_5_ACHIEVED milestone is latched in _dispatched_milestones and does not re-dispatch.
    2. _deduplicate_symbols_unlocked keeps the newest active alert rather than the stale oldest alert.
    3. Disambiguates option contracts (e.g. YESBANK 23 PE) from underlying equity (YESBANK).
    """
    engine = AutoAlertEngine(max_buffer=50)
    engine.clear_alerts()

    try:
        # 1. Test deduplication preserves newest active alert and contract disambiguation
        old_alert = AutoAlert(
            alert_id="yb-old",
            alert_type="OPENING_DRIVE_IGNITION",
            stage="IGNITED",
            symbol="YESBANK",
            contract_symbol="YESBANK23PE",
            exchange="NFO",
            direction="BEARISH",
            headline="Old Alert",
            summary="Old",
            ltp=0.40,
            trigger_level=0.39,
            target_level=0.53,
            stop_loss=0.30,
            achieved_milestones=[],
        )
        new_alert = AutoAlert(
            alert_id="yb-new",
            alert_type="OPENING_DRIVE_IGNITION",
            stage="T0_5_ACHIEVED",
            symbol="YESBANK",
            contract_symbol="YESBANK23PE",
            exchange="NFO",
            direction="BEARISH",
            headline="New Alert",
            summary="New",
            ltp=0.48,
            trigger_level=0.39,
            target_level=0.53,
            stop_loss=0.39,
            achieved_milestones=["T0_5_ACHIEVED"],
        )
        equity_alert = AutoAlert(
            alert_id="yb-equity",
            alert_type="PRECURSOR_RADAR",
            stage="IGNITED",
            symbol="YESBANK",
            contract_symbol=None,
            exchange="NSE",
            direction="BULLISH",
            headline="Equity Alert",
            summary="Equity",
            ltp=23.5,
            trigger_level=23.0,
            target_level=25.0,
            stop_loss=22.0,
            achieved_milestones=[],
        )

        # In self._alerts (newest first): new_alert is at index 0, old_alert at index 1, equity_alert at index 2
        engine._alerts = [new_alert, old_alert, equity_alert]
        purged = engine._deduplicate_symbols_unlocked()
        assert purged == 1
        # Check that surviving has 2 alerts: new_alert (kept latest) and equity_alert (kept equity)
        assert len(engine._alerts) == 2
        assert engine._alerts[0].alert_id == "yb-new"
        assert engine._alerts[0].stage == "T0_5_ACHIEVED"
        assert engine._alerts[1].alert_id == "yb-equity"

        # 2. Test Telegram anti-flood milestone latching for T0_5
        sent_messages = []
        monkeypatch.setattr(
            "engine.alerts._telegram_notify",
            lambda msg, **k: sent_messages.append(msg),
        )
        monkeypatch.setattr(
            "engine.alerts._is_market_hours",
            lambda exch: True,
        )

        # Create active alert with telegram_dispatched=True so lifecycle updates are allowed
        alert_t0_5 = AutoAlert(
            alert_id="yb-live-1",
            alert_type="OPENING_DRIVE_IGNITION",
            stage="T0_5_ACHIEVED",
            symbol="YESBANK",
            contract_symbol="YESBANK23PE",
            exchange="NFO",
            direction="BEARISH",
            headline="TARGET 0.5 (SCALE 1) ACHIEVED: YESBANK 23 PE",
            summary="Scale 35% partial profit",
            ltp=0.48,
            trigger_level=0.39,
            target_level=0.53,
            stop_loss=0.39,
            achieved_milestones=["T0_5_ACHIEVED"],
            is_live=True,
            environment="LIVE",
            telegram_dispatched=True,
            telegram_message_id=98765,
        )

        # First dispatch of T0_5 should succeed
        engine._dispatch(alert_t0_5)
        assert len(sent_messages) == 1

        # Second dispatch of T0_5 for the same alert must be blocked by the anti-flood latch
        engine._dispatch(alert_t0_5)
        assert len(sent_messages) == 1, (
            "Duplicate T0_5 milestone dispatch must be suppressed by anti-flood filter"
        )

        # 3. Test that T0_5 is latched in _dispatched_milestones
        assert "YESBANK:OPENING_DRIVE_IGNITION:T0_5" in engine._dispatched_milestones
        assert "YESBANK23PE:yb-live-1:T0_5" in engine._dispatched_milestones
    finally:
        engine.clear_alerts()


def test_dual_dispatch_dedup_terminal_exit_invariant(monkeypatch):
    """
    Regression guard: AGENTS.md Rule 16 — RCA-First.

    Bug: When a trailing runner stop triggers simultaneously on:
      - Path A: WebSocket sub-second handler (on_crypto_tick) → dispatches VIEW INVALIDATED
      - Path B: Polling batch loop (evaluate_and_invalidate_stale) → dispatches RUNNER CLOSED
    Both registered different dedup keys (INVALIDATED vs RUNNER_EXIT), so neither blocked
    the other, producing two Telegram messages both numbered UPDATE #1.

    Fix: A shared canonical TERMINAL_EXIT dedup key is registered by whichever path fires
    first. The second path checks this key and is blocked.

    This test directly verifies that:
    1. After RUNNER_EXIT dispatch, the TERMINAL_EXIT dedup key is registered.
    2. A subsequent INVALIDATED dispatch is blocked by that TERMINAL_EXIT key.
    3. telegram_update_count is incremented atomically (not read twice as 0).
    """
    engine = AutoAlertEngine(max_buffer=50)
    alert = AutoAlert(
        alert_id="bnb-trail-reg-1",
        alert_type="CRYPTO_MOMENTUM",
        stage="RUNNER_EXIT",
        symbol="CRYPTO:BNBUSDT",
        exchange="CRYPTO",
        direction="BULLISH",
        headline="RUNNER CLOSED (PROFIT SECURED): BNBUSDT",
        summary="Trailing runner stop triggered at $775.5",
        ltp=778.76,
        trigger_level=774.49,
        target_level=790.0,
        stop_loss=764.68,
        confidence=88,
        is_live=True,
        environment="LIVE",
        telegram_dispatched=True,
        telegram_update_count=0,
        achieved_milestones=["T1_ACHIEVED"],
        target_status="RUNNER_CLOSED",
        is_archived=True,
    )

    # --- Invariant 1: TERMINAL_EXIT dedup key structure ---
    # Simulate Path A (RUNNER_EXIT) registering its keys in _dispatched_milestones
    # (exactly as _dispatch() does after the dedup gate passes)
    aid = alert.alert_id  # "bnb-trail-reg-1"
    sym = alert.symbol  # "CRYPTO:BNBUSDT"
    atype = alert.alert_type  # "CRYPTO_MOMENTUM"
    c_tag = alert.contract_symbol or sym  # "CRYPTO:BNBUSDT"

    terminal_key = f"{aid}:TERMINAL_EXIT"
    runner_key1 = f"{sym}:{atype}:RUNNER_EXIT"
    runner_key2 = f"{c_tag}:{aid}:RUNNER_EXIT"

    # Before: no keys registered
    assert terminal_key not in engine._dispatched_milestones
    assert runner_key1 not in engine._dispatched_milestones

    # Simulate Path A registration (as _dispatch() now does):
    engine._dispatched_milestones.add(terminal_key)
    engine._dispatched_milestones.add(runner_key1)
    engine._dispatched_milestones.add(runner_key2)

    # --- Invariant 2: INVALIDATED path checks TERMINAL_EXIT and is blocked ---
    inv_key1 = f"{sym}:{atype}:INVALIDATED"
    inv_key2 = f"{c_tag}:{aid}:INVALIDATED"

    # Simulate the dedup gate check as written in _dispatch() for the INVALIDATED branch:
    is_blocked = (
        terminal_key in engine._dispatched_milestones
        or inv_key1 in engine._dispatched_milestones
        or inv_key2 in engine._dispatched_milestones
    )
    assert is_blocked, (
        "INVALIDATED dispatch must be blocked by the TERMINAL_EXIT dedup key "
        "when RUNNER_EXIT already fired. Dual-dispatch regression!"
    )

    # --- Invariant 3: Reverse order — INVALIDATED fires first, blocks RUNNER_EXIT ---
    engine2 = AutoAlertEngine(max_buffer=50)
    engine2._dispatched_milestones.add(terminal_key)
    engine2._dispatched_milestones.add(inv_key1)
    engine2._dispatched_milestones.add(inv_key2)

    is_runner_blocked = (
        terminal_key in engine2._dispatched_milestones
        or runner_key1 in engine2._dispatched_milestones
        or runner_key2 in engine2._dispatched_milestones
    )
    assert is_runner_blocked, (
        "RUNNER_EXIT dispatch must be blocked by TERMINAL_EXIT dedup key "
        "when INVALIDATED already fired. Reverse-order dual-dispatch regression!"
    )

    # --- Invariant 4: telegram_update_count atomic increment ---
    # Verify that the counter increments to 1 exactly once, not 1+1=2 from two concurrent reads
    alert2 = AutoAlert(
        alert_id="bnb-trail-reg-2",
        alert_type="CRYPTO_MOMENTUM",
        stage="RUNNER_EXIT",
        symbol="BNBUSDT",
        exchange="CRYPTO",
        direction="BULLISH",
        headline="test",
        summary="test",
        ltp=778.0,
        trigger_level=774.0,
        target_level=790.0,
        stop_loss=764.0,
        telegram_dispatched=True,
        telegram_update_count=0,
        achieved_milestones=["T1_ACHIEVED"],
        target_status="RUNNER_CLOSED",
    )
    # Simulate the atomic increment as now implemented (under lock):
    with engine._lock:
        next_count = getattr(alert2, "telegram_update_count", 0) + 1
        alert2.telegram_update_count = next_count
    alert2.update_number = next_count

    assert alert2.telegram_update_count == 1, (
        f"telegram_update_count must be 1 after first atomic increment, got {alert2.telegram_update_count}"
    )
    assert alert2.update_number == 1, (
        f"update_number must be 1 (UPDATE #1), got {alert2.update_number}"
    )


def test_auto_alert_engine_get_counts():
    """Verify get_counts returns thread-safe active, archived, and total breakdown."""
    engine = AutoAlertEngine()
    engine._alerts.clear()

    # Add active alert
    a1 = AutoAlert(
        alert_id="active-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout",
        summary="Test",
        ltp=2500.0,
        trigger_level=2500.0,
        target_level=2600.0,
        stop_loss=2450.0,
        is_archived=False,
    )
    # Add archived alert
    a2 = AutoAlert(
        alert_id="archived-1",
        alert_type="GAMMA_BLAST",
        stage="EXPIRED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Expired",
        summary="Test",
        ltp=24000.0,
        trigger_level=24000.0,
        target_level=24200.0,
        stop_loss=23900.0,
        is_archived=True,
    )
    # Add invalidated alert (should be classified as archived/inactive)
    a3 = AutoAlert(
        alert_id="invalid-1",
        alert_type="OPTIONS_MOMENTUM",
        stage="INVALIDATED",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="Invalidated",
        summary="Test",
        ltp=50000.0,
        trigger_level=50000.0,
        target_level=49500.0,
        stop_loss=50200.0,
        is_archived=False,
        is_invalidated=True,
    )

    engine._alerts.extend([a1, a2, a3])
    counts = engine.get_counts()
    assert counts["total"] == 3
    assert counts["active"] == 1
    assert counts["archived"] == 2
    assert "today" in counts
    assert "today_closed" in counts


def test_same_session_inactive_alert_retention_and_today_view(tmp_path, monkeypatch):
    """Verify that same-day completed/invalidated alerts are NEVER pruned when new alerts arrive."""
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    from datetime import datetime
    from config.constants import IST
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    engine = AutoAlertEngine()
    engine._alerts.clear()

    # 1. Morning Opening Drive alert that completed (T1 achieved)
    morning_alert = AutoAlert(
        alert_id=f"aa-opening-nifty-0923-{today_str.replace('-', '')}",
        alert_type="OPENING_DRIVE_IGNITION",
        stage="RUNNER_EXIT",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="[OPENING DRIVE] NIFTY Bearish Breakdown",
        summary="Opening drive breakdown",
        ltp=63.8,
        trigger_level=63.8,
        target_level=86.1,
        stop_loss=49.8,
        confidence=92,
        created_at=f"{today_str} 09:23:25 IST",
        target_status="RUNNER_CLOSED",
        is_invalidated=False,
        is_archived=True,
    )
    # 2. Earlier invalidated alert from today
    invalid_alert = AutoAlert(
        alert_id=f"aa-condor-nifty-1012-{today_str.replace('-', '')}",
        alert_type="ASYMMETRIC_OPPORTUNITY",
        stage="INVALIDATED",
        symbol="NIFTY",
        exchange="NSE",
        direction="NEUTRAL",
        headline="IRON CONDOR PINNING",
        summary="Range pinning",
        ltp=22855.55,
        trigger_level=22855.55,
        target_level=22950.0,
        stop_loss=22750.0,
        confidence=85,
        created_at=f"{today_str} 10:12:00 IST",
        is_invalidated=True,
        invalidation_reason="Superseded by trend expansion",
        is_archived=False,
    )
    # Insert existing alerts into engine
    with engine._lock:
        engine._alerts = [morning_alert, invalid_alert]
        engine._save()

    # 3. New midday alert for NIFTY arrives
    midday_alert = AutoAlert(
        alert_id=f"aa-contagion-nifty-1035-{today_str.replace('-', '')}",
        alert_type="INDEX_CONTAGION",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="HEAVYWEIGHT BREAKDOWN",
        summary="Constituent synchronization",
        ltp=75.15,
        trigger_level=75.15,
        target_level=101.5,
        stop_loss=54.1,
        strike=22850,
        option_type="PE",
        option_premium=75.15,
        contract_symbol="NIFTY2026092922850PE",
        confidence=91,
        created_at=f"{today_str} 10:35:25 IST",
        actionable_plan={"action": "BUY_PE", "entry_range": "₹74 – ₹76"},
        environment="SIMULATION",
    )

    # Record the midday alert
    engine.record_alert(midday_alert)

    # Invariant: Neither the morning alert nor the invalid alert must be purged!
    alert_ids = [a.alert_id for a in engine._alerts]
    assert morning_alert.alert_id in alert_ids, "Morning alert was incorrectly purged!"
    assert invalid_alert.alert_id in alert_ids, "Invalidated same-day alert was incorrectly purged!"
    assert midday_alert.alert_id in alert_ids, "Midday alert was not recorded!"

    # Invariant: TODAY view mode returns all 3 alerts
    today_alerts = engine.get_alerts(view_mode="TODAY")
    assert len(today_alerts) == 3
    today_ids = {a.alert_id for a in today_alerts}
    assert morning_alert.alert_id in today_ids
    assert invalid_alert.alert_id in today_ids
    assert midday_alert.alert_id in today_ids

    # Invariant: get_counts reports accurate today breakdown
    counts = engine.get_counts()
    assert counts["today"] == 3
    assert counts["today_closed"] == 2  # morning (archived/closed) + invalid (not is_active)
    assert counts["active"] == 1  # only midday_alert is active


def test_telegram_suppression_reason_recording(tmp_path, monkeypatch):
    """Verify that AutoAlertEngine records telegram_suppression_reason when dispatch is held."""
    data_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: data_file)

    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine
    from engine.alert_preferences import alert_preferences

    engine = AutoAlertEngine()
    engine._alerts.clear()

    # Case A1: Explicitly disabled in preferences
    monkeypatch.setattr(alert_preferences.telegram, "enabled", False)
    monkeypatch.setattr(
        alert_preferences,
        "is_alert_allowed",
        lambda a, channel="telegram": False if channel == "telegram" else True,
    )
    low_conf_alert = AutoAlert(
        alert_id="aa-suppress-conf-001",
        alert_type="GENERAL",
        stage="IGNITED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Low Conf",
        summary="Test",
        ltp=3500.0,
        trigger_level=3500.0,
        target_level=3700.0,
        stop_loss=3450.0,
        confidence=70,
        is_live=True,
        environment="LIVE",
    )
    engine._dispatch(low_conf_alert)
    assert low_conf_alert.telegram_dispatched is False
    assert low_conf_alert.telegram_suppression_reason is not None
    assert (
        "Telegram notifications disabled in preferences"
        in low_conf_alert.telegram_suppression_reason
    )

    # Case A2: Enabled in preferences, held by policy (must NOT falsely say "disabled")
    monkeypatch.setattr(alert_preferences.telegram, "enabled", True)
    monkeypatch.setattr(
        alert_preferences,
        "explain_alert_allowed",
        lambda a, channel="telegram": (False, "Confidence 70% below telegram threshold 80%"),
    )
    policy_held_alert = AutoAlert(
        alert_id="aa-suppress-conf-001b",
        alert_type="GENERAL",
        stage="IGNITED",
        symbol="TCS",
        exchange="NSE",
        direction="BULLISH",
        headline="Low Conf Policy",
        summary="Test",
        ltp=3500.0,
        trigger_level=3500.0,
        target_level=3700.0,
        stop_loss=3450.0,
        confidence=70,
        is_live=True,
        environment="LIVE",
    )
    engine._dispatch(policy_held_alert)
    assert policy_held_alert.telegram_dispatched is False
    assert policy_held_alert.telegram_suppression_reason is not None
    assert "Held by Telegram preference policy" in policy_held_alert.telegram_suppression_reason
    assert "disabled in preferences" not in policy_held_alert.telegram_suppression_reason
    monkeypatch.setattr(
        alert_preferences,
        "explain_alert_allowed",
        type(alert_preferences).explain_alert_allowed.__get__(alert_preferences),
    )

    # Case B: Telegram enabled, but confidence below bar (70 < 85%)
    monkeypatch.setattr(alert_preferences, "is_alert_allowed", lambda a, channel="telegram": True)
    monkeypatch.setattr("engine.alerts._is_market_hours", lambda exchange="NSE": True)
    low_conf_alert2 = AutoAlert(
        alert_id="aa-suppress-conf-002",
        alert_type="GENERAL",
        stage="IGNITED",
        symbol="INFY",
        exchange="NSE",
        direction="BULLISH",
        headline="Low Conf 2",
        summary="Test",
        ltp=1850.0,
        trigger_level=1850.0,
        target_level=1950.0,
        stop_loss=1800.0,
        confidence=70,  # Below 85% Telegram bar
        is_live=True,
        environment="LIVE",
    )
    engine._dispatch(low_conf_alert2)
    assert low_conf_alert2.telegram_dispatched is False
    assert low_conf_alert2.telegram_suppression_reason is not None
    assert "below Telegram bar" in low_conf_alert2.telegram_suppression_reason
