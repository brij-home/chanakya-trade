"""
Regression tests for 2026-12-01 alert lifecycle, synthetic SL, and scorecard RCA fixes.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from config.constants import IST
from engine.alert_evaluator import (
    TargetTrailingEvaluation,
    evaluate_alert_targets_and_trailing,
)
from engine.alert_model import AutoAlert
from engine.alert_postmortem_runner import (
    generate_session_scorecard,
    is_target_or_profit_achieved,
)
from engine.auto_alert_engine import AutoAlertEngine
from engine.lifecycle.trade_lifecycle_manager import trade_lifecycle_manager
from engine.synthetic_sl import evaluate_synthetic_spot_sl


def test_sensex_rvol_none_does_not_crash_target_evaluation():
    """Explicit rvol=None in metrics must not raise TypeError and block T0.5 milestones."""
    alert = AutoAlert(
        alert_id="aa-opening-drive-ignition-sensex-bear-20261201",
        alert_type="OPENING_DRIVE_IGNITION",
        stage="IGNITED",
        symbol="SENSEX",
        exchange="BFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="SENSEX 84600 PE",
        summary="Opening drive breakdown",
        ltp=603.95,
        trigger_level=486.60,
        initial_entry_premium=486.60,
        option_premium=603.95,
        stop_loss=399.01,
        initial_stop_loss=399.01,
        target_level=720.20,
        strike=84600.0,
        option_type="PE",
        contract_symbol="BSE:SENSEX26D0384600PE",
        underlying_spot=84421.87,
        metrics={"rvol": None, "cpr_type": "NARROW"},
        is_live=True,
        environment="LIVE",
    )

    res = evaluate_alert_targets_and_trailing(alert, current_ltp=603.95)
    assert res is not None
    assert res.new_milestone in ("T0_5_ACHIEVED", "BREAKEVEN_LOCKED")
    assert res.r_multiple >= 1.2


def test_index_micro_scalp_empty_fast_scalp_time_stop_no_none_crash():
    """INDEX_MICRO_SCALP with empty fast_scalp dict must not crash float(None) in Rule 4D."""
    now_ist = datetime.now(IST)
    created_str = (now_ist - timedelta(minutes=25)).strftime("%Y-%m-%d %H:%M:%S IST")
    future_exp = (now_ist + timedelta(days=5)).strftime("%Y-%m-%d")

    alert = AutoAlert(
        alert_id="aa-index-micro-scalp-nifty-pe-26050-20261201",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="NIFTY 26050 PE",
        summary="Micro scalp",
        ltp=150.0,
        trigger_level=152.70,
        initial_entry_premium=152.70,
        option_premium=150.0,
        stop_loss=139.00,
        initial_stop_loss=139.00,
        target_level=180.10,
        strike=26050.0,
        option_type="PE",
        contract_symbol="NSE:NIFTY26D0726050PE",
        expiry_date=future_exp,
        created_at=created_str,
        triggered_at=created_str,
        actionable_plan={"action": "BUY", "fast_scalp": {}},
        metrics={"rvol": None, "dte": 5},
        is_live=True,
        environment="LIVE",
    )

    res = evaluate_alert_targets_and_trailing(alert, current_ltp=150.0)
    assert res is not None
    assert res.new_milestone == "TIME_STOP_SCRATCH"


def test_option_entry_uses_immutable_trigger_over_pullback_recommended_entry():
    """CE & PE option buyers must not fire false DE_RISK_0_5R on pullbacks due to lower OTE recommended_entry."""
    for direction, opt_type, contract in (
        ("BEARISH", "PE", "NSE:RADICO26DEC4600PE"),
        ("BULLISH", "CE", "MCX:CRUDEOIL26DEC7850CE"),
    ):
        alert = AutoAlert(
            alert_id=f"test-pullback-{opt_type}",
            alert_type="OPTIONS_MOMENTUM",
            stage="IGNITED",
            symbol="RADICO" if opt_type == "PE" else "CRUDEOIL",
            exchange="NFO" if opt_type == "PE" else "MCX",
            direction=direction,
            headline=f"Test {opt_type}",
            summary="Test",
            ltp=170.0,
            trigger_level=175.0,
            initial_entry_premium=175.0,
            option_premium=170.0,
            stop_loss=154.0,
            initial_stop_loss=154.0,
            target_level=221.2,
            option_type=opt_type,
            contract_symbol=contract,
            underlying_spot=4592.4,
            actionable_plan={
                "action": "BUY",
                "recommended_entry": "₹164.5 (Pullback Limit)",
                "option_plan": {"entry_premium": 175.0},
            },
        )
        res = evaluate_alert_targets_and_trailing(alert, current_ltp=170.0)
        assert res is not None
        assert res.new_milestone is None
        assert res.r_multiple < 0


def test_lifecycle_breakeven_floor_uses_immutable_entry_and_preserves_triggered_at():
    """apply_milestone_state must anchor breakeven to entry (not peak live option_premium) and preserve triggered_at."""
    orig_trig = "2026-12-01 09:29:28 IST"
    later_now = "2026-12-01 09:31:37 IST"

    alert = AutoAlert(
        alert_id="aa-index-call-setup-midcpnifty-ce-14625-0915-20261201",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="MIDCPNIFTY 14625 CE",
        summary="Test",
        ltp=357.10,
        trigger_level=339.50,
        initial_entry_premium=339.50,
        option_premium=357.10,  # Mutated to live peak LTP prior to milestone application
        stop_loss=321.50,
        initial_stop_loss=321.50,
        target_level=375.50,
        strike=14625.0,
        option_type="CE",
        contract_symbol="NSE:MIDCPNIFTY26DEC14625CE",
        created_at="2026-12-01 09:29:18 IST",
        triggered_at=orig_trig,
        actionable_plan={"option_plan": {"entry_premium": 339.50}},
        is_live=True,
        environment="LIVE",
    )

    eval_res = TargetTrailingEvaluation(
        new_milestone="T0_5_ACHIEVED",
        target_status="T0_5_ACHIEVED",
        should_trail=True,
        trailing_decision="SCALE_35_TRAIL_BREAKEVEN",
        recommended_stop=340.18,
        trailing_rationale="T0.5 hit",
        locked_profit_pts=0.68,
        locked_profit_pct=0.2,
        r_multiple=0.98,
        pnl_pct=5.18,
    )

    trade_lifecycle_manager.apply_milestone_state(
        alert, eval_res, cur_quote_ltp=357.10, now_ts=1796100000.0, now_str=later_now
    )

    assert alert.triggered_at == orig_trig
    assert alert.stop_loss == 340.18
    assert alert.stop_loss < 357.10


def test_synthetic_sl_does_not_kill_de_risk_or_trailing_at_2pct_and_caps_stock_drawdown():
    """DE_RISK_0_5R and COMPRESS_STALL_RISK must not trigger 2% BE exit; stock option drawdown capped <=25%."""
    future_exp = (datetime.now(IST) + timedelta(days=20)).strftime("%Y-%m-%d")

    # 1. DE_RISK_0_5R at -2.8% pullback with spot intact must NOT trigger Breakeven Protection Exit
    radico_alert = AutoAlert(
        alert_id="test-radico-derisk",
        alert_type="OPTIONS_MOMENTUM",
        stage="DE_RISK_0_5R",
        symbol="RADICO",
        exchange="NFO",
        direction="BEARISH",
        headline="RADICO 4600 PE",
        summary="Test",
        ltp=170.0,
        trigger_level=175.0,
        initial_entry_premium=175.0,
        option_premium=170.0,
        stop_loss=160.82,
        initial_stop_loss=154.0,
        target_level=221.2,
        strike=4600.0,
        option_type="PE",
        contract_symbol="NSE:RADICO26DEC4600PE",
        expiry_date=future_exp,
        underlying_spot=4592.4,
        structural_spot_sl=4655.1,
        achieved_milestones=["DE_RISK_0_5R"],
        is_live=True,
    )
    res_radico = evaluate_synthetic_spot_sl(
        radico_alert, current_option_ltp=170.0, current_spot_override=4595.0
    )
    assert res_radico.is_invalidated is False

    # 2. TRAILING_UPDATE from COMPRESS_STALL_RISK at -4.6% pullback must NOT trigger Breakeven Protection Exit
    adani_alert = AutoAlert(
        alert_id="test-adani-stall",
        alert_type="ORB_BREAKDOWN",
        stage="TRAILING_UPDATE",
        symbol="ADANIENSOL",
        exchange="NFO",
        direction="BEARISH",
        headline="ADANIENSOL 1300 PE",
        summary="Test",
        ltp=57.0,
        trigger_level=59.75,
        initial_entry_premium=59.75,
        option_premium=57.0,
        stop_loss=52.34,
        initial_stop_loss=47.41,
        target_level=92.6,
        strike=1300.0,
        option_type="PE",
        contract_symbol="NSE:ADANIENSOL26DEC1300PE",
        expiry_date=future_exp,
        underlying_spot=1285.4,
        structural_spot_sl=1313.0,
        achieved_milestones=["COMPRESS_STALL_RISK"],
        is_live=True,
    )
    res_adani = evaluate_synthetic_spot_sl(
        adani_alert, current_option_ltp=57.0, current_spot_override=1286.0
    )
    assert res_adani.is_invalidated is False

    # 3. Stock option intraday catastrophic bleed cap (ADANIPOWER pattern: -25% must invalidate even if spot holds)
    stock_opt = AutoAlert(
        alert_id="test-adanipower-cap",
        alert_type="ORB_BREAKDOWN",
        stage="IGNITED",
        symbol="ADANIPOWER",
        exchange="NFO",
        direction="BEARISH",
        headline="ADANIPOWER 202.5 PE",
        summary="Test",
        ltp=6.70,
        trigger_level=8.99,
        initial_entry_premium=8.99,
        option_premium=6.70,
        stop_loss=7.61,
        initial_stop_loss=7.61,
        target_level=13.90,
        strike=202.5,
        option_type="PE",
        contract_symbol="NSE:ADANIPOWER26DEC202.5PE",
        expiry_date=future_exp,
        underlying_spot=201.05,
        structural_spot_sl=202.5,
        is_live=True,
    )
    res_stock = evaluate_synthetic_spot_sl(
        stock_opt, current_option_ltp=6.70, current_spot_override=201.20
    )
    assert res_stock.is_invalidated is True
    assert "catastrophic drawdown" in (res_stock.rejection_reason or "").lower()


def test_eod_resolution_and_scorecard_option_buyer_pe_sign_and_win_truthfulness(
    tmp_path, monkeypatch
):
    """Losing PE option buyer must record negative MTM and LOSS in scorecard; winning PE & short equity record WIN."""
    db_file = tmp_path / "auto_alerts.json"
    monkeypatch.setattr("engine.auto_alert_engine.get_auto_alerts_file", lambda: db_file)

    engine = AutoAlertEngine()
    monkeypatch.setattr(engine, "_save", lambda *a, **kw: None)

    maruti_pe = AutoAlert(
        alert_id="aa-options-momentum-maruti-pe-13600-20261201",
        alert_type="OPTIONS_MOMENTUM",
        stage="COMPRESS_STALL_RISK",
        symbol="MARUTI",
        exchange="NFO",
        segment="FNO_STOCK",
        direction="BEARISH",
        headline="MARUTI 13600 PE",
        summary="Put setup",
        ltp=365.95,
        trigger_level=376.90,
        initial_entry_premium=376.90,
        option_premium=365.95,
        stop_loss=342.98,
        initial_stop_loss=331.67,
        target_level=471.10,
        strike=13600.0,
        option_type="PE",
        contract_symbol="NSE:MARUTI26DEC13600PE",
        achieved_milestones=["COMPRESS_STALL_RISK"],
        created_at="2026-12-01 13:04:24 IST",
        is_live=True,
        environment="LIVE",
    )
    winning_pe = AutoAlert(
        alert_id="aa-options-momentum-hero-pe-5500-20261201",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="HEROMOTOCO",
        exchange="NFO",
        segment="FNO_STOCK",
        direction="BEARISH",
        headline="HEROMOTOCO 5500 PE",
        summary="Put winner",
        ltp=192.95,
        trigger_level=162.75,
        initial_entry_premium=162.75,
        option_premium=192.95,
        stop_loss=143.22,
        initial_stop_loss=143.22,
        target_level=188.30,
        strike=5500.0,
        option_type="PE",
        contract_symbol="NSE:HEROMOTOCO26DEC5500PE",
        achieved_milestones=["T1_ACHIEVED"],
        created_at="2026-12-01 12:48:07 IST",
        is_live=True,
        environment="LIVE",
    )
    short_eq = AutoAlert(
        alert_id="aa-orb-breakdown-eq-20261201",
        alert_type="ORB",
        stage="IGNITED",
        symbol="TATASTEEL",
        exchange="NSE",
        segment="CASH_EQUITY",
        direction="BEARISH",
        headline="TATASTEEL Short",
        summary="Equity short",
        ltp=145.0,
        trigger_level=150.0,
        stop_loss=153.0,
        initial_stop_loss=153.0,
        target_level=144.0,
        created_at="2026-12-01 10:00:00 IST",
        is_live=True,
        environment="LIVE",
    )

    engine._alerts = [maruti_pe, winning_pe, short_eq]
    resolved = engine.resolve_session_end_alerts()
    assert len(resolved) == 3

    # Losing Put buyer must have NEGATIVE P&L and NEGATIVE R
    assert maruti_pe.pnl_pct == -2.91
    assert maruti_pe.r_multiple < 0
    assert is_target_or_profit_achieved(maruti_pe, r_val=maruti_pe.r_multiple) is False

    # Winning Put buyer & short equity must have POSITIVE P&L
    assert winning_pe.pnl_pct > 15.0
    assert winning_pe.r_multiple > 1.0
    assert short_eq.pnl_pct > 3.0
    assert short_eq.r_multiple > 1.0

    # BREAKEVEN_CLOSED without T0.5/T1 must NOT be classified as a target win
    be_loss = AutoAlert(
        alert_id="aa-be-loss-20261201",
        alert_type="ORB_BREAKDOWN",
        stage="RUNNER_EXIT",
        target_status="BREAKEVEN_CLOSED",
        symbol="ADANIENSOL",
        exchange="NFO",
        direction="BEARISH",
        headline="BE exit",
        summary="BE exit",
        ltp=57.0,
        trigger_level=59.75,
        stop_loss=57.34,
        target_level=92.6,
        option_type="PE",
        contract_symbol="NSE:ADANIENSOL26DEC1300PE",
        achieved_milestones=["COMPRESS_STALL_RISK", "BREAKEVEN_EXIT"],
        r_multiple=-0.04,
    )
    assert is_target_or_profit_achieved(be_loss, r_val=-0.04) is False

    # Scorecard must count maruti_pe as unfulfilled/flat or loss (never a win), and winning_pe + short_eq as wins
    maruti_pe.r_multiple = -0.59
    scorecard = generate_session_scorecard(
        [maruti_pe, winning_pe, short_eq], session_date="2026-12-01"
    )
    assert scorecard["wins"] == 2
    assert scorecard["losses"] == 1


def test_opening_drive_overextended_stages_primed_symmetrically(monkeypatch):
    """Over-extended opening drives (Bull & Bear) stage as PRIMED pullback limits, not climax IGNITED."""
    import pandas as pd
    from engine.detectors.opening_drive import detect_opening_drive
    from engine.option_resolver import ResolvedOptionPlan

    monkeypatch.setattr(
        "market.indices.get_heavyweights_posture",
        lambda *args, **kwargs: {
            "heavyweights": [{"symbol": "HDFCBANK", "change_pct": -1.2}],
            "bull_count": 0,
            "bear_count": 4,
        },
    )
    monkeypatch.setattr("engine.daily_levels.get_daily_levels", lambda *args, **kwargs: None)

    # Mock a wide-SL Sensex-like option resolution with spread details
    def _mock_resolve_opt(
        symbol, spot, direction, underlying_sl, underlying_target, prefer_options=True, **kwargs
    ):
        is_bull = direction == "BULLISH"
        return ResolvedOptionPlan(
            contract_symbol=f"BSE:SENSEX26DEC{'85300CE' if is_bull else '84600PE'}",
            underlying_spot=spot,
            underlying_sl=underlying_sl,
            underlying_target=underlying_target,
            strike=85300.0 if is_bull else 84600.0,
            option_type="CE" if is_bull else "PE",
            expiry="2026-12-03",
            entry_premium=486.60,
            sl_premium=399.01,
            t1_premium=661.78,
            t2_premium=836.96,
            t3_premium=1012.14,
            lot_size=20,
            delta=0.52 if is_bull else -0.52,
            iv=15.0,
            vix_regime="ELEVATED_VOL_SPREAD",
            vix_value=19.5,
            strategy_type="BEAR_PUT_SPREAD" if not is_bull else "BULL_CALL_SPREAD",
            execution_style_mandate="HEDGED_SPREAD_MANDATORY",
            spread_details={
                "strategy_name": "BEAR_PUT_SPREAD",
                "legs": [{"side": "BUY"}, {"side": "SELL"}],
            },
        )

    monkeypatch.setattr("engine.option_resolver.resolve_option_contract", _mock_resolve_opt)

    # 1. Bearish over-extended opening flush (Dec 1 SENSEX pattern: -475 pts below open, below pullback zone)
    bear_df = pd.DataFrame(
        [
            {
                "open": 84897.32,
                "high": 84910.0,
                "low": 84410.0,
                "close": 84421.87,
                "volume": 250000.0,
            },
        ],
        index=pd.to_datetime([datetime(2026, 12, 1, 9, 20, tzinfo=IST)]),
    )
    bear_alert = detect_opening_drive(
        symbol="SENSEX",
        df_5m=bear_df,
        ltp=84421.87,
        vwap=84730.65,
        prev_close=84900.0,
        prev_high=85150.0,
        prev_low=84500.0,
        ref_time=datetime(2026, 12, 1, 9, 25, tzinfo=IST),
        ignore_time_gate=True,
    )
    assert bear_alert is not None
    assert bear_alert.stage == "PRIMED"
    assert bear_alert.metrics.get("pullback_staged") is True
    # Trigger must stay option-premium scale and below climax CMP (do not chase 486.60)
    assert 350.0 <= float(bear_alert.trigger_level) < 486.60
    assert float(bear_alert.stop_loss) < float(bear_alert.trigger_level)
    # Must honor mandatory spread rather than hardcoding NAKED_OPTION
    assert bear_alert.preferred_vehicle == "SPREAD_ONLY"
    assert bear_alert.actionable_plan.get("preferred_vehicle") == "SPREAD_ONLY"

    # 2. Bullish symmetric mirror: +475 pts above open, well above pullback zone
    monkeypatch.setattr(
        "market.indices.get_heavyweights_posture",
        lambda *args, **kwargs: {
            "heavyweights": [{"symbol": "HDFCBANK", "change_pct": 1.2}],
            "bull_count": 4,
            "bear_count": 0,
        },
    )
    bull_df = pd.DataFrame(
        [
            {
                "open": 84897.32,
                "high": 85385.0,
                "low": 84890.0,
                "close": 85372.77,
                "volume": 250000.0,
            },
        ],
        index=pd.to_datetime([datetime(2026, 12, 1, 9, 20, tzinfo=IST)]),
    )
    bull_alert = detect_opening_drive(
        symbol="SENSEX",
        df_5m=bull_df,
        ltp=85372.77,
        vwap=85064.0,
        prev_close=84890.0,
        prev_high=85100.0,
        prev_low=84500.0,
        ref_time=datetime(2026, 12, 1, 9, 25, tzinfo=IST),
        ignore_time_gate=True,
    )
    assert bull_alert is not None
    assert bull_alert.stage == "PRIMED"
    assert bull_alert.metrics.get("pullback_staged") is True
    assert 350.0 <= float(bull_alert.trigger_level) < 486.60
    assert bull_alert.preferred_vehicle == "SPREAD_ONLY"


def test_opening_drive_wide_spot_sl_forces_spread_only_even_under_standard_vix(monkeypatch):
    """If |Spot - Spot_SL| * |Delta| exceeds 28% of option premium, preferred_vehicle must upgrade to SPREAD_ONLY."""
    import pandas as pd
    from engine.detectors.opening_drive import detect_opening_drive
    from engine.option_resolver import ResolvedOptionPlan

    monkeypatch.setattr(
        "market.indices.get_heavyweights_posture",
        lambda *args, **kwargs: {
            "heavyweights": [{"symbol": "HDFCBANK", "change_pct": 1.0}],
            "bull_count": 4,
            "bear_count": 0,
        },
    )
    monkeypatch.setattr("engine.daily_levels.get_daily_levels", lambda *args, **kwargs: None)

    def _wide_risk_opt(
        symbol, spot, direction, underlying_sl, underlying_target, prefer_options=True, **kwargs
    ):
        # spot ~ 25150, open/sl ~ 25000 -> |Spot - SL| * |0.55| ~ 82.5 pts vs 28% of 200 (56 pts)
        return ResolvedOptionPlan(
            contract_symbol="NSE:NIFTY26DEC25150CE",
            underlying_spot=spot,
            underlying_sl=underlying_sl,
            underlying_target=underlying_target,
            strike=25150.0,
            option_type="CE",
            expiry="2026-12-03",
            entry_premium=200.0,
            sl_premium=164.0,
            t1_premium=272.0,
            t2_premium=344.0,
            t3_premium=416.0,
            lot_size=75,
            delta=0.55,
            iv=13.0,
            vix_regime="NORMAL_MOMENTUM",
            vix_value=13.5,
            strategy_type="NAKED_DIRECTIONAL",
            execution_style_mandate="STANDARD",
            spread_details=None,
        )

    monkeypatch.setattr("engine.option_resolver.resolve_option_contract", _wide_risk_opt)

    df = pd.DataFrame(
        [{"open": 25000.0, "high": 25155.0, "low": 25000.0, "close": 25150.0, "volume": 200000.0}],
        index=pd.to_datetime([datetime(2026, 12, 1, 9, 20, tzinfo=IST)]),
    )
    alert = detect_opening_drive(
        symbol="NIFTY",
        df_5m=df,
        ltp=25150.0,
        prev_close=24960.0,
        ref_time=datetime(2026, 12, 1, 9, 20, tzinfo=IST),
        ignore_time_gate=True,
    )
    assert alert is not None
    assert alert.preferred_vehicle == "SPREAD_ONLY"
    assert alert.actionable_plan.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY"
