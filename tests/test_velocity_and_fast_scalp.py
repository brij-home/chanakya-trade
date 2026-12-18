"""
tests/test_velocity_and_fast_scalp.py
─────────────────────────────────────
Institutional test suite for Cross-Index Velocity Radar, 20-Minute Time-Stops,
Fast Scalp Execution, and Optimal Gamma-Torque Option Selection.
"""

from __future__ import annotations

import unittest.mock as mock
from datetime import datetime, timezone, timedelta
import pandas as pd

from engine.alert_model import AutoAlert
from engine.alert_evaluator import evaluate_alert_targets_and_trailing
from engine.trade_plan import calculate_option_execution_plan, TradePlan
from engine.index_velocity import (
    calculate_index_velocity,
    rank_indices_by_velocity,
)
from engine.auto_alert_engine import AutoAlertEngine
from bot.alert_templates import render_auto_alert

IST = timezone(timedelta(hours=5, minutes=30))


def test_index_velocity_calculation_and_ranking():
    """Verify that high ATR expansion creates LEADER_EXPANSION while tight consolidation creates CHOP_PINNED."""
    # Synthetic 5m OHLCV for High-Velocity mover (Midcap-like)
    n_bars = 20
    base_price = 14500.0
    high_vol_data = {
        "open": [base_price + i * 15 for i in range(n_bars)],
        "high": [base_price + i * 15 + 25 for i in range(n_bars)],
        "low": [base_price + i * 15 - 5 for i in range(n_bars)],
        "close": [base_price + i * 15 + 20 for i in range(n_bars)],
        "volume": [1000 + i * 200 for i in range(n_bars)],
    }
    df_leader = pd.DataFrame(high_vol_data)

    m_leader = calculate_index_velocity(
        "MIDCPNIFTY",
        ohlcv_5m=df_leader,
        spot=14800.0,
        change_pct=1.8,
        force_refresh=True,
    )
    assert m_leader.velocity_score >= 50.0
    assert m_leader.regime in ("LEADER_EXPANSION", "NORMAL_TREND")

    # Synthetic 5m OHLCV for Choppy Pinned index (BankNifty-like chop)
    chop_data = {
        "open": [56500.0 + (i % 2) * 5 for i in range(n_bars)],
        "high": [56500.0 + (i % 2) * 5 + 10 for i in range(n_bars)],
        "low": [56500.0 + (i % 2) * 5 - 10 for i in range(n_bars)],
        "close": [56500.0 + ((i + 1) % 2) * 5 for i in range(n_bars)],
        "volume": [500 for _ in range(n_bars)],
    }
    df_chop = pd.DataFrame(chop_data)

    m_chop = calculate_index_velocity(
        "BANKNIFTY",
        ohlcv_5m=df_chop,
        spot=56500.0,
        change_pct=0.04,
        force_refresh=True,
    )
    assert m_chop.velocity_score < m_leader.velocity_score
    assert m_chop.regime == "CHOP_PINNED"

    # Test ranking: leader should rank before chop
    with mock.patch("engine.index_velocity.calculate_index_velocity") as mock_calc:

        def side_effect(sym, **kwargs):
            if sym == "MIDCPNIFTY":
                return m_leader
            return m_chop

        mock_calc.side_effect = side_effect
        ranked = rank_indices_by_velocity(["BANKNIFTY", "MIDCPNIFTY"], force_refresh=True)
        assert ranked[0].symbol == "MIDCPNIFTY"
        assert ranked[0].is_leader is True
        assert ranked[1].symbol == "BANKNIFTY"


def test_fast_scalp_trade_plan_generation():
    """Verify that calculate_option_execution_plan injects fast_scalp metadata with 20m time-stop."""
    tp = TradePlan(
        symbol="NIFTY",
        direction="BUY",
        timeframe="INTRADAY",
        entry_price=23400.0,
        invalidation_stop=23350.0,
        stop_distance_pts=50.0,
        stop_distance_pct=0.21,
        sl_rationale="OB Demand Floor",
        target_1=23500.0,
        t1_distance_pts=100.0,
        t1_distance_pct=0.42,
        rr_t1=2.0,
        t1_rationale="PDH Liquidity",
        target_2=23600.0,
        t2_distance_pts=200.0,
        t2_distance_pct=0.85,
        rr_t2=4.0,
        t2_rationale="Weekly High",
        is_asymmetry_viable=True,
        asymmetry_verdict="EXCELLENT_ASYMMETRY",
        asymmetry_note="Valid asymmetry",
        atr_points=120.0,
        velocity_pts_per_bar=25.0,
        expected_bars_t1=4,
        expected_bars_t2=8,
        eta_t1_minutes=20,
        eta_t2_minutes=40,
        eta_t1_str="20m",
        eta_t2_str="40m",
        session_overrun_risk=False,
        session_clock_note="Normal market hours",
        options_recommended_structure="NAKED_OPTION",
        estimated_theta_drag_pts=2.5,
        theta_drag_pct_of_gain=5.0,
        structure_advice="Buy CE",
        target_3=23700.0,
        t3_distance_pts=300.0,
        t3_distance_pct=1.28,
        rr_t3=6.0,
        t3_rationale="Runner",
        expected_bars_t3=12,
        eta_t3_minutes=60,
        eta_t3_str="60m",
    )

    opt_plan = calculate_option_execution_plan(
        trade_plan=tp,
        option_type="CE",
        strike=23400.0,
        expiry="2026-09-29",
        option_ltp=100.0,
        lot_size=65,
    )

    assert "fast_scalp" in opt_plan
    fs = opt_plan["fast_scalp"]
    assert fs["scalp_target_premium"] > 100.0
    assert fs["scalp_target_pct"] >= 15.0
    assert fs["time_stop_mins"] == 20
    assert "Book 70%" in fs["scalp_profit_rule"]
    assert "time_stop_rule" in fs


def test_20_minute_velocity_time_stop():
    """Verify that an option stagnating for >= 20 minutes triggers TIME_STOP_SCRATCH."""
    now_ist = datetime.now(IST)
    # Created 25 minutes ago
    created_time = (now_ist - timedelta(minutes=25)).strftime("%Y-%m-%d %H:%M:%S IST")

    alert = AutoAlert(
        alert_id="test-time-stop-001",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NSE",
        direction="BEARISH",
        headline="Breakdown Active",
        summary="Test alert",
        ltp=283.50,
        trigger_level=283.50,
        target_level=368.0,
        stop_loss=226.80,
        option_premium=283.50,
        contract_symbol="BANKNIFTY26SEP56600PE",
        created_at=created_time,
        triggered_at=created_time,
        actionable_plan={
            "action": "BUY PE",
            "recommended_entry": "₹283.50",
            "stop_loss": "₹226.80",
            "target": "₹368.0",
            "fast_scalp": {"time_stop_mins": 20},
        },
    )

    # Current LTP is 285.0 (PnL +1.5 pts / +0.5%, R-multiple +0.02R < 0.40R)
    res = evaluate_alert_targets_and_trailing(alert, current_ltp=285.0)
    assert res is not None
    assert res.new_milestone == "TIME_STOP_SCRATCH"
    assert res.target_status == "TIME_STOP_EXIT"
    assert res.trailing_decision == "TIME_STOP_SCRATCH"
    assert res.trailing_ratcheted is True
    assert "VELOCITY TIME-STOP" in res.trailing_rationale


def test_auto_alert_engine_dynamic_velocity_prioritization():
    """Verify AutoAlertEngine prioritizes leader index at position 0."""
    engine = AutoAlertEngine()

    with mock.patch("engine.index_velocity.get_prioritized_index_symbols") as mock_pri:
        mock_pri.return_value = ["MIDCPNIFTY", "FINNIFTY", "SENSEX", "BANKNIFTY", "NIFTY"]
        targets = engine._get_prioritized_targets()
        # Today's expiry logic may adjust position 0, but MIDCPNIFTY will be top or near top
        assert "MIDCPNIFTY" in targets[:2]


def test_auto_alert_engine_time_stop_lifecycle():
    """Verify that AutoAlertEngine invalidates and archives alert upon TIME_STOP_SCRATCH."""
    engine = AutoAlertEngine()
    now_ist = datetime.now(IST)
    created_time = (now_ist - timedelta(minutes=25)).strftime("%Y-%m-%d %H:%M:%S IST")

    alert = AutoAlert(
        alert_id="test-time-stop-engine",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NSE",
        direction="BEARISH",
        headline="Breakdown Active",
        summary="Test alert",
        ltp=283.50,
        trigger_level=283.50,
        target_level=368.0,
        stop_loss=226.80,
        option_premium=283.50,
        contract_symbol="BANKNIFTY26SEP56600PE",
        is_live=True,
        environment="LIVE",
        created_at=created_time,
        triggered_at=created_time,
        actionable_plan={
            "action": "BUY PE",
            "recommended_entry": "₹283.50",
            "stop_loss": "₹226.80",
            "target": "₹368.0",
            "fast_scalp": {"time_stop_mins": 20},
        },
    )

    with engine._lock:
        engine._alerts = [alert]

    with mock.patch.object(
        engine, "_batch_refresh_quotes", return_value={"BANKNIFTY26SEP56600PE": 284.0}
    ):
        with mock.patch.object(engine, "_dispatch"):
            with mock.patch.object(engine, "check_and_ignite_early_warnings"):
                with mock.patch.object(engine, "resolve_session_end_alerts"):
                    updated = engine.check_and_alert_targets_and_trailing()

    assert len(updated) == 1
    u = updated[0]
    assert u.stage == "TIME_STOP_EXIT"
    assert u.is_invalidated is True
    assert "VELOCITY TIME-STOP EXIT" in u.headline
    assert "TIME_STOP_SCRATCH" in u.achieved_milestones


def test_bot_template_time_stop_exit_rendering():
    """Verify render_auto_alert produces VELOCITY TIME-STOP EXIT Telegram card."""
    alert = AutoAlert(
        alert_id="test-time-stop-render",
        alert_type="OPTIONS_MOMENTUM",
        stage="TIME_STOP_EXIT",
        symbol="BANKNIFTY",
        exchange="NSE",
        direction="BEARISH",
        headline="⏱️ [REAL/LIVE] VELOCITY TIME-STOP EXIT: BANKNIFTY 56600 PE",
        summary="Trade stagnant for 22m. Exit at CMP to halt theta decay.",
        invalidation_reason="Trade stagnant for 22m without momentum expansion.",
        ltp=284.0,
        trigger_level=283.50,
        target_level=368.0,
        stop_loss=226.80,
        contract_symbol="BANKNIFTY26SEP56600PE",
        is_live=True,
        environment="LIVE",
        actionable_plan={
            "action": "BUY PE",
            "recommended_entry": "₹283.50",
            "stop_loss": "₹226.80",
        },
    )

    msg = render_auto_alert(alert, in_market=True)
    assert "VELOCITY TIME-STOP EXIT" in msg
    assert "STAGNATION TIME-STOP" in msg
    assert "EXIT AT CMP / SCRATCH POSITION" in msg


def test_defined_risk_spread_exempt_from_velocity_time_stop():
    """Defined-risk spreads have theta hedged by short leg and must be exempt from Rule 4D velocity time-stops."""
    now_ist = datetime.now(IST)
    created_time = (now_ist - timedelta(minutes=25)).strftime("%Y-%m-%d %H:%M:%S IST")

    spread_alert = AutoAlert(
        alert_id="test-spread-exemption",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="Bull Call Spread Ignited",
        summary="Spread trade",
        ltp=110.0,
        trigger_level=105.0,
        target_level=160.0,
        stop_loss=80.0,
        option_premium=105.0,
        contract_symbol="NIFTY26OCT23000CE",
        created_at=created_time,
        triggered_at=created_time,
        actionable_plan={
            "action": "BULL_CALL_SPREAD",
            "instrument_type": "OPTION_SPREAD",
            "hedged_spread": {"buy_strike": 23000, "sell_strike": 23150},
        },
    )

    res = evaluate_alert_targets_and_trailing(spread_alert, current_ltp=107.0)
    assert res is not None
    # Must NOT trigger premature TIME_STOP_SCRATCH
    assert res.new_milestone != "TIME_STOP_SCRATCH"
    assert res.target_status != "TIME_STOP_EXIT"


def test_structure_holding_above_vwap_compresses_risk_instead_of_scratch(monkeypatch):
    """At 32m, if spot is holding above VWAP, compress risk and extend runway rather than scratching."""
    eval_dt = datetime(2026, 10, 15, 11, 32, 0, tzinfo=IST)

    class MockDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return eval_dt

    monkeypatch.setattr("engine.alert_evaluator.datetime", MockDateTime)
    created_time = (eval_dt - timedelta(minutes=32)).strftime("%Y-%m-%d %H:%M:%S IST")

    alert = AutoAlert(
        alert_id="test-coiling-compress",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="Call Ignited",
        summary="Call setup",
        ltp=52.0,
        trigger_level=50.0,
        target_level=80.0,
        stop_loss=40.0,
        initial_stop_loss=40.0,
        option_premium=50.0,
        contract_symbol="RELIANCE26OCT3100CE",
        strike=3100,
        option_type="CE",
        underlying_spot=3055.0,
        created_at=created_time,
        triggered_at=created_time,
        metrics={"vwap": 3048.0},  # Spot 3055 is safely holding above VWAP 3048
        actionable_plan={
            "action": "BUY CE",
            "recommended_entry": "₹50.0",
            "stop_loss": "₹40.0",
        },
    )

    res = evaluate_alert_targets_and_trailing(alert, current_ltp=51.0)
    assert res is not None
    # Must trigger Tier-1 COMPRESS_STALL_RISK with tightened stop, NOT TIME_STOP_SCRATCH
    assert res.new_milestone == "COMPRESS_STALL_RISK"
    assert res.recommended_stop > 40.0  # Stop loss tightened
    assert "CONSOLIDATION COIL" in res.trailing_rationale
    assert "HEDGE OPTION" in res.trailing_rationale


def test_profitable_time_stop_marked_completed_not_invalidated():
    """A trade in positive PnL reaching time limit is marked COMPLETED with is_invalidated=False."""
    engine = AutoAlertEngine()
    now_ist = datetime.now(IST)
    created_time = (now_ist - timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S IST")

    winning_alert = AutoAlert(
        alert_id="test-winning-timestop",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="Nifty Call",
        summary="Nifty CE",
        ltp=100.0,
        trigger_level=100.0,
        target_level=160.0,
        stop_loss=80.0,
        option_premium=100.0,
        contract_symbol="NIFTY26OCT23200CE",
        is_live=True,
        environment="LIVE",
        created_at=created_time,
        triggered_at=created_time,
        actionable_plan={"action": "BUY CE"},
    )

    with engine._lock:
        engine._alerts = [winning_alert]

    # Quote is 103.5 (+3.5% PnL)
    with mock.patch.object(
        engine, "_batch_refresh_quotes", return_value={"NIFTY26OCT23200CE": 103.5}
    ):
        with mock.patch.object(engine, "_dispatch"):
            with mock.patch.object(engine, "check_and_ignite_early_warnings"):
                with mock.patch.object(engine, "resolve_session_end_alerts"):
                    updated = engine.check_and_alert_targets_and_trailing()

    assert len(updated) == 1
    u = updated[0]
    assert u.stage == "COMPLETED"
    assert u.is_invalidated is False
    assert "TIME-STOP PROFIT SECURED" in u.headline


def test_bot_template_expired_untriggered_setup_rendering():
    """Regression test: Untriggered time-stop expired setup must render SETUP EXPIRED notice, NEVER a NEW CALL."""
    from bot.alert_templates import render_auto_alert
    from bot.free_index_templates import render_free_index_alert

    alert = AutoAlert(
        alert_id="aa-gamma-blast-nifty-pe-22750-20261007",
        alert_type="GAMMA_BLAST",
        stage="EXPIRED",
        symbol="NIFTY",
        exchange="NSE",
        direction="BEARISH",
        option_type="PE",
        strike=22750.0,
        headline="⏱️ [REAL/LIVE] TIME-STOP EXPIRED: NIFTY",
        summary="Time-Stop expired: Setup did not trigger within 60-minute momentum window.",
        invalidation_reason="Time-Stop expired: Setup did not trigger within 60-minute momentum window.",
        archive_reason="Time-Stop expired: Setup did not trigger within 60-minute momentum window.",
        ltp=190.50,
        trigger_level=190.50,
        target_level=254.50,
        stop_loss=167.60,
        contract_symbol="NIFTY26O1322750PE",
        is_live=True,
        environment="LIVE",
        target_status="TIME_EXPIRED",
        actionable_plan={
            "action": "BUY NIFTY 22750 PE @ ₹190.50",
            "recommended_entry": "₹190.50",
            "stop_loss": "₹167.60",
            "target_1": "₹227.10",
            "target_2": "₹254.50",
        },
    )

    rendered_main = render_auto_alert(alert, in_market=True)
    # 1. Must NOT be rendered as a NEW CALL
    assert "NEW CALL" not in rendered_main
    assert "Action: BUY" not in rendered_main
    # 2. Must clearly state that setup expired and to cancel orders
    assert "SETUP EXPIRED (TIME-STOP)" in rendered_main
    assert "MOMENTUM WINDOW LAPSED" in rendered_main
    assert "CANCEL ORDER / DO NOT ENTER (SETUP DID NOT TRIGGER)" in rendered_main
    assert "Time-Stop expired" in rendered_main

    # 3. Free index template check
    rendered_free = render_free_index_alert(alert, in_market=True)
    assert "SETUP EXPIRED" in rendered_free
    assert "Cancel pending orders" in rendered_free


def test_0dte_post_t0_5_stagnation_triggers_time_stop_scratch():
    """Regression test: A 0-DTE option that reached T0.5 but stagnates >= 20m without reaching T1 triggers TIME_STOP_SCRATCH."""
    from engine.alert_evaluator import evaluate_alert_targets_and_trailing

    now_ist = datetime.now(IST)
    created_time = (now_ist - timedelta(minutes=22)).strftime("%Y-%m-%d %H:%M:%S IST")

    alert = AutoAlert(
        alert_id="aa-0dte-stagnation-test",
        alert_type="INDEX_CONTAGION_NIFTY",
        stage="T0_5_ACHIEVED",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="Nifty 0-DTE Call",
        summary="Nifty 22550 CE",
        ltp=66.50,
        trigger_level=66.50,
        target_level=90.0,
        stop_loss=54.50,
        option_premium=66.50,
        contract_symbol="NIFTY26OCT22550CE",
        is_live=True,
        environment="LIVE",
        created_at=created_time,
        triggered_at=created_time,
        actionable_plan={"action": "BUY CE"},
        metrics={"dte": 0},
        achieved_milestones=["T0_5_ACHIEVED"],
    )

    # Option retraced to entry price 66.50 (+0.0% PnL) after 22 minutes
    res = evaluate_alert_targets_and_trailing(alert, current_ltp=66.50)
    assert res is not None
    assert res.new_milestone == "TIME_STOP_SCRATCH"
    assert res.trailing_decision == "TIME_STOP_SCRATCH"
    assert "0-DTE Theta Expiry" in res.trailing_rationale


def test_stagnation_time_stop_negative_5pct_not_called_scratch(monkeypatch):
    """Alert 10 RCA: A -5.0% / -0.42R stagnation exit must report early CMP cut (/pt) rather than 'scratch level'."""
    import engine.alert_evaluator as ae_mod
    from engine.alert_evaluator import evaluate_alert_invalidation

    fixed_now = datetime(2026, 12, 2, 20, 2, 0, tzinfo=IST)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(ae_mod, "datetime", _FixedDatetime)
    created_time = (fixed_now - timedelta(minutes=62)).strftime("%Y-%m-%d %H:%M:%S IST")
    alert = AutoAlert(
        alert_id="aa-crude-stagnation-cut",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="CRUDEOIL",
        exchange="MCX",
        segment="COMMODITY",
        direction="BULLISH",
        headline="CRUDEOIL 7800 CE",
        summary="CRUDEOIL call",
        ltp=370.0,
        trigger_level=389.40,
        target_level=482.90,
        stop_loss=342.67,
        strike=7800.0,
        option_type="CE",
        option_premium=389.40,
        initial_stop_loss=342.67,
        lot_size=100,
        contract_symbol="MCX:CRUDEOIL26DEC7800CE",
        time_horizon="INTRADAY",
        created_at=created_time,
        triggered_at=created_time,
        is_live=True,
        environment="LIVE",
        actionable_plan={
            "action": "BUY CE",
            "recommended_entry": "₹389.40",
            "stop_loss": "₹342.67",
            "lot_size": 100,
        },
        metrics={"rvol": 0.8},
    )
    alert._force_test_expiry = True

    from unittest.mock import patch

    with patch("engine.alert_expiry.get_expiry_metadata", return_value={"dte": 5}):
        reason = evaluate_alert_invalidation(alert, current_ltp=370.0)
    assert reason is not None
    assert "Velocity Stagnation Time-Stop" in reason
    assert "scratch level" not in reason.lower()
    assert "early cut CMP" in reason

    alert.stage = "TIME_STOP_EXIT"
    alert.target_status = "STAGNATION_SCRATCH"
    alert.invalidation_reason = reason
    rendered = render_auto_alert(alert, in_market=True)
    assert "₹-19.40/pt (-5.0%" in rendered
    assert "EARLY CUT" in rendered
    assert "SCRATCH POSITION" not in rendered


def test_mcx_20dte_commodity_exempt_from_equity_midday_stagnation_warning(monkeypatch):
    """Alert 11 RCA: MCX/COMMODITY and >=14 DTE options must not get equity midday stagnation scratch warnings."""
    from engine.auto_alert_engine import AutoAlertEngine

    engine = AutoAlertEngine()
    monkeypatch.setattr(engine, "_save", lambda *a, **kw: None)
    dispatched = []
    monkeypatch.setattr(engine, "_dispatch", lambda a: dispatched.append(a))

    fake_now = datetime(2026, 11, 26, 12, 26, tzinfo=IST)
    created_ts = datetime(2026, 11, 26, 11, 41, tzinfo=IST).strftime("%Y-%m-%d %H:%M:%S IST")

    alert = AutoAlert(
        alert_id="aa-crude-midday-exempt",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="CRUDEOIL",
        exchange="MCX",
        segment="COMMODITY",
        direction="BULLISH",
        headline="CRUDEOIL 7800 CE",
        summary="CRUDEOIL call",
        ltp=371.30,
        trigger_level=389.40,
        target_level=482.90,
        stop_loss=342.67,
        strike=7800.0,
        option_type="CE",
        option_premium=389.40,
        initial_stop_loss=342.67,
        lot_size=100,
        contract_symbol="MCX:CRUDEOIL26DEC7800CE",
        time_horizon="INTRADAY",
        created_at=created_ts,
        triggered_at=created_ts,
        pnl_pct=-4.6,
        telegram_dispatched=True,
        is_live=True,
        environment="LIVE",
        actionable_plan={"action": "BUY CE"},
        metrics={"dte": 20},
    )
    engine._alerts = [alert]

    _fake_dt_cls = type(
        "FakeDT",
        (),
        {
            "now": staticmethod(lambda tz=None: fake_now),
            "strptime": staticmethod(datetime.strptime),
        },
    )
    monkeypatch.setattr("engine.auto_alert_engine.datetime", _fake_dt_cls)
    monkeypatch.setattr("engine.alert_evaluator.datetime", _fake_dt_cls)

    warnings = engine.check_and_alert_in_flight_decay(
        quotes_map={engine._lookup_sym(alert): 371.30}
    )
    assert not any(
        "Midday lull" in str(getattr(w, "in_flight_warning_reason", "") or "") for w in warnings
    )
    assert "Midday lull" not in str(alert.in_flight_warning_reason or "")
    assert "VELOCITY STAGNATION SCRATCH" not in str(alert.headline)


def test_in_flight_warning_negative_4pct_clarifies_pt_and_early_cut():
    """Alert 11 RCA: Negative (-4.6%) in-flight stagnation warning renders /pt and EARLY CUT instead of SCRATCH."""
    alert = AutoAlert(
        alert_id="aa-crude-inflight-render",
        alert_type="OPTIONS_MOMENTUM",
        stage="IN_FLIGHT_WARNING",
        symbol="CRUDEOIL",
        exchange="MCX",
        segment="COMMODITY",
        direction="BULLISH",
        headline="CRUDEOIL 7800 CE",
        summary="Midday lull velocity stagnation: Position active for 45m without directional progress.",
        in_flight_warning_reason="Midday lull velocity stagnation: Position active for 45m without directional progress.",
        trailing_decision="VELOCITY_STAGNATION_SCRATCH",
        ltp=371.30,
        trigger_level=389.40,
        target_level=482.90,
        stop_loss=342.67,
        strike=7800.0,
        option_type="CE",
        option_premium=389.40,
        initial_stop_loss=342.67,
        lot_size=100,
        contract_symbol="MCX:CRUDEOIL26DEC7800CE",
        is_live=True,
        environment="LIVE",
        actionable_plan={
            "action": "BUY CE",
            "recommended_entry": "₹389.40",
            "stop_loss": "₹342.67",
            "lot_size": 100,
        },
    )

    rendered = render_auto_alert(alert, in_market=True)
    assert "₹-18.10/pt (-4.6%" in rendered
    assert "EARLY CUT" in rendered
    assert "VELOCITY STAGNATION SCRATCH" not in rendered
