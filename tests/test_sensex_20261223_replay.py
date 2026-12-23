"""
tests/test_sensex_20261223_replay.py
────────────────────────────────────
Real-tape regression suite locking in the 2026-12-23 12:00-12:50 IST SENSEX
move (sweep 82,466.7 below 82,500 -> reclaim -> rally to 82,899.2, +432.5 pts).
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dtime
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from bot.cards.watch_primed import format_compact_watch_card
from config.constants import IST
from engine.alert_model import AutoAlert
from engine.detectors.index_directional_gates import check_tbt_obi_directional_gate
from engine.detectors.round_strike_sweep_reclaim import detect_round_strike_sweep_reclaim
from engine.detectors.smt_sweep import detect_smt_sweep
from engine.pipeline.gates.benchmark_macro_index import run_benchmark_macro_index_gates
from engine.pipeline.gates.context import Tier1Context


def test_sensex_round_strike_sweep_reclaim_emits_bullish_watch():
    """Actual 2026-12-23 12:00-12:30 IST SENSEX 5m bars must emit a BULLISH PRIMED WATCH alert."""
    idx = pd.date_range("2026-12-23 12:00", periods=7, freq="5min")
    df_5m = pd.DataFrame(
        {
            "open": [82589.8, 82563.0, 82504.6, 82528.4, 82575.1, 82718.1, 82744.6],
            "high": [82599.9, 82563.0, 82546.8, 82577.9, 82738.4, 82747.8, 82773.0],
            "low": [82558.4, 82497.0, 82466.7, 82479.5, 82566.5, 82677.9, 82707.0],
            "close": [82564.9, 82504.0, 82528.3, 82574.7, 82717.8, 82746.5, 82764.4],
        },
        index=idx,
    )
    chain = [
        SimpleNamespace(
            strike=82700.0,
            option_type="CE",
            last_price=343.0,
            symbol="BSE:SENSEX26D2482700CE",
        ),
        SimpleNamespace(
            strike=82700.0,
            option_type="PE",
            last_price=280.0,
            symbol="BSE:SENSEX26D2482700PE",
        ),
    ]
    alerts = detect_round_strike_sweep_reclaim(
        underlying="SENSEX",
        spot=82764.4,
        vwap=82649.5,
        ohlcv_5m=df_5m,
        chain=chain,
        ref_time=datetime(2026, 12, 23, 12, 31, tzinfo=IST),
    )
    assert len(alerts) == 1
    a = alerts[0]
    assert a.alert_type == "ROUND_STRIKE_SWEEP_RECLAIM"
    assert a.direction == "BULLISH"
    assert a.stage == "PRIMED"
    assert a.option_type == "CE"
    assert a.strike == 82700.0
    assert a.trigger_level > a.option_premium
    assert a.stop_loss < a.trigger_level
    assert a.structural_spot_sl <= 82649.5


def test_smt_sweep_respects_dynamic_sl_floor():
    """SMT_SWEEP must never emit a 4-pt sub-noise spot stop on NIFTY."""
    chain = [
        SimpleNamespace(
            strike=25400.0,
            option_type="CE",
            last_price=185.6,
            symbol="NSE:NIFTY26DEC25400CE",
            oi=50000,
            volume=40000,
        )
    ]
    fake_smt = SimpleNamespace(
        is_trap=True,
        divergence_type="BULLISH_DIVERGENCE_BEAR_TRAP",
        rationale="BANKNIFTY holding VWAP",
        sibling_symbol="BANKNIFTY",
        sibling_spot=62750.0,
        sibling_vwap=62568.0,
    )
    df_5m = pd.DataFrame(
        {"open": [25440.0], "high": [25455.0], "low": [25438.0], "close": [25448.0]}
    )
    with (
        patch("engine.detectors.smt_sweep.evaluate_smt_divergence", return_value=fake_smt),
        patch("engine.daily_levels.evaluate_cpr_gate") as mock_cpr,
        patch("engine.alert_scrutiny.get_dynamic_index_min_sl_floor", return_value=20.0),
    ):
        mock_cpr.return_value = SimpleNamespace(
            is_vetoed=False,
            has_confluence=False,
            confluence_tag=None,
            cpr_data={},
            cpr_type="AVERAGE",
            is_narrow=False,
            is_wide=False,
        )
        alerts = detect_smt_sweep(
            underlying="NIFTY",
            spot=25441.5,
            chain=chain,
            vwap=25410.0,
            day_high=25500.0,
            day_low=25441.5,
            ohlcv_5m=df_5m,
            ref_time=datetime(2026, 12, 23, 12, 50, tzinfo=IST),
            ignore_time_gate=True,
        )
    assert len(alerts) == 1
    sl_dist = alerts[0].underlying_spot - alerts[0].metrics["invalidation_spot"]
    assert sl_dist >= 16.0  # >= 0.85 * 20.0 = 17.0 pts (above 0.70 * 20 = 14.0 floor)


def test_tbt_fortress_ask_wall_requires_negative_obi_corroboration():
    """A single resting ask wall without negative OBI must not hard-kill bullish calls."""
    log = logging.getLogger("test_tbt")
    fake_tbt = SimpleNamespace(
        is_connected=True,
        get_50_depth=lambda _s: {
            "status": "OK",
            "obi_50": 0.05,
            "density_score": 0.5,
            "fortress_ask_wall_confirmed": True,
            "fortress_bid_wall_confirmed": False,
        },
    )
    with (
        patch("market.fyers_tbt_manager.fyers_tbt_manager", fake_tbt),
        patch(
            "market.fyers_tbt_manager.resolve_tradable_tbt_symbol", return_value="NSE:NIFTY26DECFUT"
        ),
    ):
        _, ok = check_tbt_obi_directional_gate(clean_sym="NIFTY", direction="BULLISH", logger=log)
        assert ok is True

    fake_tbt_neg = SimpleNamespace(
        is_connected=True,
        get_50_depth=lambda _s: {
            "status": "OK",
            "obi_50": -0.15,
            "density_score": 0.5,
            "fortress_ask_wall_confirmed": True,
            "fortress_bid_wall_confirmed": False,
        },
    )
    with (
        patch("market.fyers_tbt_manager.fyers_tbt_manager", fake_tbt_neg),
        patch(
            "market.fyers_tbt_manager.resolve_tradable_tbt_symbol", return_value="NSE:NIFTY26DECFUT"
        ),
    ):
        _, ok2 = check_tbt_obi_directional_gate(clean_sym="NIFTY", direction="BULLISH", logger=log)
        assert ok2 is False


def test_hbcm_leader_led_vwap_acceptance_allows_reduced_size_breakout():
    """2/5 leaders aligned + <=1 opposing + spot >=0.15% above VWAP must override hard HBCM kill."""
    alert = AutoAlert(
        alert_id="aa-hbcm-sensex-ce-20261223",
        alert_type="OPTIONS_MOMENTUM",
        symbol="SENSEX",
        stage="IGNITED",
        exchange="BFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="SENSEX CE",
        summary="Breakout",
        ltp=390.0,
        trigger_level=350.0,
        target_level=430.0,
        stop_loss=320.0,
        underlying_spot=82825.0,
        option_type="CE",
        strike=82700.0,
        metrics={
            "spot": 82825.0,
            "vwap": 82649.5,
            "signals": ["DAY_HIGH_BREAKOUT"],
            "hbcm": {
                "total_heavyweights": 5,
                "bullish_count": 2,
                "bearish_count": 1,
                "confluence_pass": False,
                "rejection_reason": "only 2/5 aligned",
            },
        },
    )
    ctx = Tier1Context(
        auditor=SimpleNamespace(),
        alert=alert,
        act_plan={},
        alert_time=dtime(12, 50),
        atype="OPTIONS_MOMENTUM",
        clean_sym="SENSEX",
        clean_ts="2026-12-23 12:50:00",
        direction="BULLISH",
        flags={},
        is_breakout_type=True,
        is_index=True,
        is_index_sym=True,
        is_non_equity_desk=False,
        is_test_runner=True,
        is_thrust=False,
        metrics_dict=alert.metrics,
        n_chg=0.0,
        n_chg_f=0.0,
        n_ltp=25440.0,
        n_vwap=25410.0,
        s=82825.0,
        sig="DAY_HIGH_BREAKOUT",
        sym="SENSEX",
        time_horizon="INTRADAY",
    )
    ok, msg, flags = run_benchmark_macro_index_gates(ctx)
    assert ok is True, msg
    assert flags.get("hbcm_leader_reduced_size") is True


def test_compact_watch_card_is_4_lines():
    """Advance conditional WATCH card renders crisply in 4 lines."""
    card = format_compact_watch_card(
        contract_display="SENSEX 82700 CE",
        trigger_price=350.0,
        stop_loss=320.0,
        targets=[370.0, 390.0, 430.0],
        lot_size=20,
        dte=1,
        context="82,500 sweep reclaimed • Above VWAP ₹82,650",
    )
    lines = card.splitlines()
    assert len(lines) == 4
    assert "[WATCH] SENSEX 82700 CE" in lines[0]
    assert "BUY ABOVE:" in lines[1] and "₹600/lot" in lines[1]
    assert "370.0 / 390.0 / 430.0" in lines[2]


def test_render_auto_alert_routes_round_strike_watch_to_compact_4_line_card():
    """render_auto_alert must render PRIMED ROUND_STRIKE_SWEEP_RECLAIM using the 4-line WATCH card."""
    from bot.alert_templates import render_auto_alert

    alert = AutoAlert(
        alert_id="aa-round-sweep-reclaim-sensex-ce-20261223",
        symbol="SENSEX",
        exchange="BFO",
        alert_type="ROUND_STRIKE_SWEEP_RECLAIM",
        direction="BULLISH",
        stage="PRIMED",
        headline="[WATCH] SENSEX 82700 CE",
        summary="Reclaimed 82,500 above VWAP",
        ltp=343.0,
        trigger_level=350.0,
        stop_loss=320.0,
        target_level=390.0,
        lot_size=20,
        strike=82700.0,
        option_type="CE",
        actionable_plan={
            "target_1": "₹370.0",
            "target_2": "₹390.0",
            "target_3": "₹430.0",
        },
        metrics={
            "dte": 1,
            "round_strike": 82500.0,
            "sweep_extreme": 82466.7,
            "vwap": 82649.5,
            "invalidation_spot": 82466.7,
        },
    )
    out = render_auto_alert(alert)
    lines = out.splitlines()
    assert len(lines) == 4
    assert "[WATCH] SENSEX 82700 CE" in lines[0]
    assert "BUY ABOVE:" in lines[1] and "₹600/lot" in lines[1]
    assert "370.0 / 390.0 / 430.0" in lines[2]


def test_tbt_depth_gate_spoof_direction_and_fortress_obi_corroboration():
    """Opposite-side spoof warnings must not veto setups; fortress walls require OBI corroboration."""
    from engine.pipeline.scrutiny_validators import validate_tbt_and_l2_depth_gate

    def _make_tbt(depth: dict):
        return SimpleNamespace(
            is_connected=True,
            get_50_depth=lambda _s: depth,
            promote_jit_scout=lambda *_a, **_k: None,
        )

    base_alert = AutoAlert(
        alert_id="aa-tbt-dir-test",
        symbol="NIFTY",
        exchange="NFO",
        alert_type="INDEX_CALL_SETUP",
        direction="BULLISH",
        option_type="CE",
        stage="IGNITED",
        headline="NIFTY CE",
        summary="Test",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=210.0,
        contract_symbol="NIFTY26DEC25400CE",
    )

    # 1. Bullish call with ASK_SPOOF_BEARTRAP_RISK (opposite side!) must NOT veto
    tbt_ask_spoof = _make_tbt(
        {
            "status": "ACTIVE",
            "obi_50": 0.05,
            "ltp": 25400.0,
            "fleeing_bid_wall_detected": False,
            "fleeing_ask_wall_detected": True,
            "spoof_trap_warning": "ASK_SPOOF_BEARTRAP_RISK: Resting ask wall fled",
        }
    )
    with (
        patch("market.fyers_tbt_manager.fyers_tbt_manager", tbt_ask_spoof),
        patch(
            "market.fyers_tbt_manager.resolve_tradable_tbt_symbol", return_value="NSE:NIFTY26DECFUT"
        ),
    ):
        ok, msg, flags = validate_tbt_and_l2_depth_gate(
            alert=base_alert,
            clean_sym="NIFTY",
            is_index_sym=True,
            is_bull_setup=True,
            is_bear_setup=False,
            flags={},
        )
        assert ok is True, msg
        assert not flags.get("spoof_rugpull_detected")

    # 2. Bullish call with fortress_ask_wall + neutral OBI (+0.05) passes with advisory flag
    tbt_wall_neutral = _make_tbt(
        {
            "status": "ACTIVE",
            "obi_50": 0.05,
            "ltp": 25400.0,
            "fortress_ask_wall_confirmed": True,
        }
    )
    with (
        patch("market.fyers_tbt_manager.fyers_tbt_manager", tbt_wall_neutral),
        patch(
            "market.fyers_tbt_manager.resolve_tradable_tbt_symbol", return_value="NSE:NIFTY26DECFUT"
        ),
    ):
        ok2, msg2, flags2 = validate_tbt_and_l2_depth_gate(
            alert=base_alert,
            clean_sym="NIFTY",
            is_index_sym=True,
            is_bull_setup=True,
            is_bear_setup=False,
            flags={},
        )
        assert ok2 is True, msg2
        assert flags2.get("fortress_ask_wall_advisory") is True

    # 3. Bullish call with fortress_ask_wall + negative OBI (-0.18) MUST hard-veto
    tbt_wall_neg = _make_tbt(
        {
            "status": "ACTIVE",
            "obi_50": -0.18,
            "ltp": 25400.0,
            "fortress_ask_wall_confirmed": True,
        }
    )
    with (
        patch("market.fyers_tbt_manager.fyers_tbt_manager", tbt_wall_neg),
        patch(
            "market.fyers_tbt_manager.resolve_tradable_tbt_symbol", return_value="NSE:NIFTY26DECFUT"
        ),
    ):
        ok3, msg3, flags3 = validate_tbt_and_l2_depth_gate(
            alert=base_alert,
            clean_sym="NIFTY",
            is_index_sym=True,
            is_bull_setup=True,
            is_bear_setup=False,
            flags={},
        )
        assert ok3 is False
        assert "Fortress Ask Wall Veto" in msg3
        assert flags3.get("fortress_ask_wall") is True


def test_market_breadth_liquidation_allows_leader_vwap_override():
    """Index Call into A/D=0.25 passes with spread flag only when leader+VWAP override is active."""
    from engine.pipeline.scrutiny_validators import validate_market_breadth_alignment_gate
    from market.sentiment import MarketBreadth

    mb = MarketBreadth(
        advances=71, declines=282, unchanged=0, ad_ratio=0.25, verdict="BROAD_DECLINE"
    )
    alert = AutoAlert(
        alert_id="aa-mb-override",
        symbol="SENSEX",
        exchange="BFO",
        segment="FNO_INDEX",
        alert_type="OPTIONS_MOMENTUM",
        direction="BULLISH",
        option_type="CE",
        stage="IGNITED",
        headline="SENSEX CE",
        summary="Test",
        ltp=390.0,
        trigger_level=350.0,
        stop_loss=320.0,
        target_level=450.0,
        underlying_spot=82825.0,
        metrics={"enforce_breadth": True, "spot": 82825.0, "vwap": 82649.5},
    )
    with patch("market.sentiment.get_market_breadth", return_value=mb):
        ok_no, msg_no, _ = validate_market_breadth_alignment_gate(
            alert=alert,
            metrics_dict=alert.metrics,
            sym="SENSEX",
            direction="BULLISH",
            ltp=390.0,
            is_non_equity_desk=False,
            flags={},
        )
        assert ok_no is False
        assert "Market Breadth Liquidation Veto" in msg_no

        ok_yes, msg_yes, flags_yes = validate_market_breadth_alignment_gate(
            alert=alert,
            metrics_dict=alert.metrics,
            sym="SENSEX",
            direction="BULLISH",
            ltp=390.0,
            is_non_equity_desk=False,
            flags={"hbcm_leader_reduced_size": True},
        )
        assert ok_yes is True, msg_yes
        assert flags_yes.get("breadth_countertrend_spread_required") is True


def test_locomotive_tug_of_war_allows_spread_only_vehicle():
    """SPREAD_ONLY BANKNIFTY call bypasses Locomotive Tug-of-War chop veto."""
    from types import SimpleNamespace as _NS

    mock_pol = _NS(
        index="BANKNIFTY",
        is_polarized=True,
        regime="TUG_OF_WAR_CHOP",
        summary="HDFCBANK (-0.4%) vs ICICIBANK (+0.4%) conflict",
    )
    alert = AutoAlert(
        alert_id="aa-bnf-spread-only",
        symbol="BANKNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        alert_type="INDEX_CALL_SETUP",
        direction="BULLISH",
        option_type="CE",
        stage="IGNITED",
        headline="BNF Call Spread",
        summary="Defined risk",
        ltp=250.0,
        trigger_level=250.0,
        stop_loss=190.0,
        target_level=390.0,
        preferred_vehicle="SPREAD_ONLY",
        actionable_plan={"action": "BUY_CALL"},
        metrics={"vix": 13.1},
    )
    ctx = Tier1Context(
        auditor=SimpleNamespace(),
        alert=alert,
        act_plan=alert.actionable_plan,
        alert_time=dtime(13, 15),
        atype="INDEX_CALL_SETUP",
        clean_sym="BANKNIFTY",
        clean_ts="2026-12-23 13:15:00",
        direction="BULLISH",
        flags={},
        is_breakout_type=False,
        is_index=True,
        is_index_sym=True,
        is_non_equity_desk=False,
        is_test_runner=True,
        is_thrust=False,
        metrics_dict=alert.metrics,
        n_chg=0.0,
        n_chg_f=0.0,
        n_ltp=25400.0,
        n_vwap=25400.0,
        s=62700.0,
        sig="",
        sym="BANKNIFTY",
        time_horizon="INTRADAY",
    )
    with patch("market.indices.get_index_polarization", return_value=mock_pol):
        ok, msg, _ = run_benchmark_macro_index_gates(ctx)
        assert ok is True, msg


def test_option_dead_money_ratchet_ignores_small_noise_and_rule4a_waits_for_1_15r():
    """Options must not ratchet to BE on +0.30R/+3% noise at 50m or at +1.05R in Rule 4A."""
    from datetime import timedelta
    from engine.alert_evaluator import evaluate_alert_targets_and_trailing

    now_dt = datetime.now(IST)
    trig_str = (now_dt - timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S IST")
    opt_alert = AutoAlert(
        alert_id="aa-opt-noise-be",
        symbol="SENSEX",
        exchange="BFO",
        alert_type="INDEX_CALL_SETUP",
        direction="BULLISH",
        option_type="CE",
        strike=82700.0,
        contract_symbol="BSE:SENSEX26D2482700CE",
        stage="IGNITED",
        headline="SENSEX 82700 CE",
        summary="Test",
        ltp=350.0,
        trigger_level=350.0,
        option_premium=350.0,
        stop_loss=315.0,  # 35 pts risk (10%)
        target_level=420.0,  # +2.0R
        created_at=trig_str,
        triggered_at=trig_str,
        actionable_plan={"target_1": 420.0, "entry_price": 350.0},
    )

    # +10.5 pts (+0.30R, +3.0%) at 50m -> must NOT trigger DEAD_MONEY_BREAKEVEN
    res_noise = evaluate_alert_targets_and_trailing(opt_alert, current_ltp=360.5)
    assert res_noise is None or res_noise.new_milestone != "DEAD_MONEY_BREAKEVEN"

    # +21 pts (+0.60R, +6.0%) -> still under 8.0% option floor; +28 pts (+0.80R, +8.0%) triggers
    res_real = evaluate_alert_targets_and_trailing(opt_alert, current_ltp=378.0)
    assert res_real is not None
    assert res_real.new_milestone == "DEAD_MONEY_BREAKEVEN"

    # Fresh option at +1.05R (386.75) must NOT trigger BREAKEVEN_LOCKED (Rule 4A waits until +1.15R)
    fresh_str = (now_dt - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S IST")
    opt_fresh = AutoAlert(
        alert_id="aa-opt-rule4a-wait",
        symbol="SENSEX",
        exchange="BFO",
        alert_type="INDEX_CALL_SETUP",
        direction="BULLISH",
        option_type="CE",
        strike=82700.0,
        contract_symbol="BSE:SENSEX26D2482700CE",
        stage="IGNITED",
        headline="SENSEX 82700 CE",
        summary="Test",
        ltp=350.0,
        trigger_level=350.0,
        option_premium=350.0,
        stop_loss=300.0,  # 50 pts risk
        target_level=450.0,  # +2.0R
        created_at=fresh_str,
        triggered_at=fresh_str,
        achieved_milestones=["T0_5_ACHIEVED"],  # isolate Rule 4A from T0.5 check
        actionable_plan={"target_1": 450.0, "entry_price": 350.0},
    )
    res_105 = evaluate_alert_targets_and_trailing(opt_fresh, current_ltp=402.5)
    assert res_105 is None or res_105.new_milestone != "BREAKEVEN_LOCKED"
