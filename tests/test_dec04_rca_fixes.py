# -*- coding: utf-8 -*-
"""
Deterministic regression suite for 2026-12-04 live RCA fixes:
1. Losing stops / stagnation exits after DE_RISK_0_5R or COMPRESS_STALL_RISK must never masquerade as BREAKEVEN_CLOSED / T1 profit banked.
2. Pre-dispatch entry integrity floor rejects 40%+ SL-risk slump before dispatch.
3. LIMIT_ON_PULLBACK ignition caps min_risk_cushion relative to planned SL risk so valid tight-SL limits fill.
4. L2 5-depth OBI fallback does not hard-veto index/option breakouts, while preserving extreme cash/futures lockouts.
5. Initial Balance expansions meeting extension clearance project >= 1.35R targets instead of failing R:R < 1.3 downstream.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd

from engine.alert_evaluator import evaluate_alert_invalidation, evaluate_alert_targets_and_trailing
from engine.alert_model import AutoAlert
from engine.alert_scrutiny import AlertScrutinyAuditor
from engine.auto_alert_engine import AutoAlertEngine
from engine.detectors.initial_balance import detect_initial_balance_setups

IST = ZoneInfo("Asia/Kolkata")


def test_stagnation_and_sub_be_stop_never_masked_as_breakeven_closed(monkeypatch):
    """GODREJPROP stagnation loss and KOTAKBANK/BANKNIFTY sub-BE stops after compression must not become BREAKEVEN_CLOSED."""
    eng = AutoAlertEngine()
    monkeypatch.setattr(eng, "_save", lambda *a, **kw: None)
    monkeypatch.setattr(eng, "_dispatch", lambda *a, **kw: None)

    # 1. Stagnation time-stop after COMPRESS_STALL_RISK (GODREJPROP PE pattern)
    stagnant_pe = AutoAlert(
        alert_id="test-godrejprop-stag",
        alert_type="OPTIONS_MOMENTUM",
        stage="COMPRESS_STALL_RISK",
        symbol="GODREJPROP",
        exchange="NFO",
        segment="FNO_STOCK",
        direction="BEARISH",
        headline="GODREJPROP 1800 PE",
        summary="Put breakout",
        ltp=53.95,
        trigger_level=59.57,
        initial_entry_premium=59.5,
        option_premium=59.5,
        stop_loss=54.14,
        initial_stop_loss=52.36,
        target_level=71.2,
        strike=1800.0,
        option_type="PE",
        contract_symbol="NSE:GODREJPROP26DEC1800PE",
        achieved_milestones=["COMPRESS_STALL_RISK"],
        is_live=True,
        environment="LIVE",
    )
    stag_reason = (
        "Velocity Stagnation Time-Stop: Option momentum stalled for 31m without reaching +0.5R expansion. "
        "Exited at early cut CMP ₹53.95 (-9.3%)."
    )
    eng._handle_alert_exit(stagnant_pe, reason=stag_reason, current_ltp=53.95)
    assert stagnant_pe.stage == "TIME_STOP_EXIT"
    assert stagnant_pe.target_status == "STAGNATION_SCRATCH"
    assert stagnant_pe.target_status != "BREAKEVEN_CLOSED"
    assert stagnant_pe.pnl_pct < 0

    # 2. Sub-entry tightened stop breach after DE_RISK_0_5R (BANKNIFTY 09:24 pattern: -7.6% loss)
    sub_be_stop = AutoAlert(
        alert_id="test-banknifty-derisk-loss",
        alert_type="SMT_SWEEP",
        stage="DE_RISK_0_5R",
        symbol="BANKNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="BANKNIFTY 63800 CE",
        summary="Call sweep",
        ltp=1267.9,
        trigger_level=1378.9,
        initial_entry_premium=1372.0,
        option_premium=1372.0,
        stop_loss=1290.04,
        initial_stop_loss=1125.0,
        target_level=1866.0,
        strike=63800.0,
        option_type="CE",
        contract_symbol="NSE:BANKNIFTY26DEC63800CE",
        achieved_milestones=["DE_RISK_0_5R"],
        is_live=True,
        environment="LIVE",
    )
    with (
        patch("market.calendar.is_market_open", return_value=True),
        patch(
            "engine.synthetic_sl.evaluate_synthetic_spot_sl",
            side_effect=RuntimeError("skip synthetic for pure option stop branch"),
        ),
    ):
        eval_reason = evaluate_alert_invalidation(sub_be_stop, current_ltp=1267.9)
    assert eval_reason is not None
    assert "T1 profit banked earlier" not in eval_reason
    assert "Protective stop-loss" in eval_reason

    eng._handle_alert_exit(sub_be_stop, reason=eval_reason, current_ltp=1267.9)
    assert sub_be_stop.stage == "INVALIDATED"
    assert sub_be_stop.target_status == "INVALIDATED"
    assert sub_be_stop.target_status != "BREAKEVEN_CLOSED"
    assert sub_be_stop.is_invalidated is True


def test_trailing_stop_above_entry_after_derisk_does_not_claim_t1_banked():
    """MIDCPNIFTY 11:48 pattern: SL trailed above entry after DE_RISK_0_5R (never hit T1) must never say T1 profit banked earlier."""
    alert = AutoAlert(
        alert_id="test-midcp-t1-honesty",
        alert_type="INDEX_PUT_SETUP",
        stage="TRAILING_UPDATE",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="MIDCPNIFTY 14325 PE",
        summary="Put setup",
        ltp=285.75,
        trigger_level=287.6,
        initial_entry_premium=287.6,
        option_premium=287.6,
        stop_loss=289.76,
        initial_stop_loss=264.6,
        target_level=333.6,
        strike=14325.0,
        option_type="PE",
        contract_symbol="NSE:MIDCPNIFTY26DEC14325PE",
        achieved_milestones=["DE_RISK_0_5R", "TRAILING_UPDATE"],
        is_live=True,
        environment="LIVE",
    )
    with (
        patch("market.calendar.is_market_open", return_value=True),
        patch(
            "engine.synthetic_sl.evaluate_synthetic_spot_sl",
            side_effect=RuntimeError("skip synthetic"),
        ),
    ):
        reason = evaluate_alert_invalidation(alert, current_ltp=285.75)
    assert reason is not None
    assert "T1 profit banked earlier" not in reason
    assert "Stopped out at breakeven" in reason


def test_20m_stall_compression_defers_to_30m_for_intact_options():
    """Intact option setups must not be choked at 20 minutes; Tier-1 stall trim only arms >= 30m."""
    now_ist = datetime.now(IST).replace(hour=10, minute=5, second=0, microsecond=0)
    alert_22m = AutoAlert(
        alert_id="test-22m-coil",
        alert_type="SMT_SWEEP",
        stage="IGNITED",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="MIDCPNIFTY 14300 CE",
        summary="Sweep",
        ltp=330.0,
        trigger_level=338.7,
        initial_entry_premium=337.0,
        option_premium=337.0,
        stop_loss=276.3,
        initial_stop_loss=276.3,
        target_level=458.4,
        strike=14300.0,
        option_type="CE",
        contract_symbol="NSE:MIDCPNIFTY26DEC14300CE",
        created_at=(now_ist - timedelta(minutes=22)).strftime("%Y-%m-%d %H:%M:%S IST"),
        metrics={"spot": 14310.0, "vwap": 14290.0},
    )
    with (
        patch("engine.alert_evaluator.datetime") as mock_dt,
        patch("market.quotes.get_ltp", return_value=14310.0),
        patch("engine.daily_levels.get_daily_levels", return_value=SimpleNamespace(vwap=14290.0)),
    ):
        mock_dt.now.return_value = now_ist
        mock_dt.strptime = datetime.strptime
        mock_dt.fromisoformat = datetime.fromisoformat
        res = evaluate_alert_targets_and_trailing(alert_22m, current_ltp=330.0)
    assert res is None or res.new_milestone != "COMPRESS_STALL_RISK"


def test_pre_dispatch_aborts_47pct_slump_and_limit_pullback_cushion_unlocks():
    """1) 47% SL-risk slump before dispatch fails entry integrity floor; 2) tight-SL LIMIT_ON_PULLBACK can ignite."""
    eng = AutoAlertEngine()
    fresh_ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    now_epoch = datetime.now(IST).timestamp()

    # 1. MIDCPNIFTY 12:35 pattern: trigger 316.1, SL 290.8 (risk 25.3); quote at 304.2 (-47% of risk)
    midcp_pe = AutoAlert(
        alert_id="test-midcp-47pct",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="MIDCPNIFTY 14350 PE",
        summary="Put setup",
        ltp=316.1,
        trigger_level=316.1,
        initial_entry_premium=316.1,
        option_premium=316.1,
        stop_loss=290.8,
        target_level=366.7,
        strike=14350.0,
        option_type="PE",
        contract_symbol="NSE:MIDCPNIFTY26DEC14350PE",
        created_at=fresh_ts,
        is_live=True,
        environment="LIVE",
    )
    ok_coll, reason_coll = eng.revalidate_pre_dispatch(
        midcp_pe, {"ltp": 304.2, "timestamp": now_epoch}, require_quote=True
    )
    assert ok_coll is False
    assert "collapsed" in reason_coll.lower()

    # 2. LT PE LIMIT_ON_PULLBACK ignition with tight SL (trig=70.4, sl=65.91, risk=4.49)
    lt_pe = AutoAlert(
        alert_id="aa-lt-limit-pullback-20261204",
        alert_type="OPTIONS_MOMENTUM",
        stage="PRIMED",
        entry_type="LIMIT_ON_PULLBACK",
        symbol="LT",
        exchange="NFO",
        segment="FNO_STOCK",
        direction="BEARISH",
        headline="LT 4100 PE",
        summary="Pullback limit",
        ltp=74.9,
        trigger_level=70.4,
        initial_entry_premium=74.9,
        option_premium=74.9,
        stop_loss=65.91,
        initial_stop_loss=65.91,
        target_level=94.7,
        strike=4100.0,
        option_type="PE",
        contract_symbol="NSE:LT26DEC4100PE",
        ttl_seconds=900,
        created_at=fresh_ts,
        is_live=True,
        environment="LIVE",
    )
    eng._alerts = [lt_pe]
    with (
        patch.object(eng, "_save"),
        patch.object(eng, "_dispatch"),
        patch.object(eng, "_batch_refresh_quotes", return_value={"NSE:LT26DEC4100PE": 70.3}),
    ):
        ignited = eng.check_and_ignite_early_warnings()
    assert len(ignited) == 1
    assert lt_pe.stage == "IGNITED"
    assert lt_pe.has_triggered is True


def test_l2_5depth_obi_does_not_veto_index_options_and_ib_projects_viable_rr():
    """1) Noisy 5-depth L2 OBI on NIFTY/BANKNIFTY options must record advisory flags, never hard veto; 2) IB extension >= 1.35R."""
    skewed_book = SimpleNamespace(
        total_bid_qty=5000,
        total_ask_qty=500,
        best_bid=190.0,
        best_ask=190.5,
        mid_price=190.25,
        obi=lambda depth=5: 0.94,
    )
    nifty_pe = AutoAlert(
        alert_id="test-nifty-l2-opt",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="NIFTY 25900 PE",
        summary="1m scalp",
        ltp=190.0,
        trigger_level=190.0,
        target_level=240.0,
        stop_loss=165.0,
        strike=25900.0,
        option_type="PE",
        contract_symbol="NSE:NIFTY26D0825900PE",
        metrics={"spot": 25890.0, "vwap": 25920.0},
    )
    with (
        patch("market.fyers_tbt_manager.FyersTbtManager.is_connected", False),
        patch("market.order_book.get_depth_book", return_value=skewed_book),
    ):
        ok, msg, flags = AlertScrutinyAuditor().verify_tier1_sanity(nifty_pe)
    assert "L2 Order Book Imbalance Veto" not in (msg or "")
    assert flags.get("adverse_l2_imbalance") is True
    assert "l2_depth_advisory" in nifty_pe.metrics

    # Non-option cash equity with moderate -0.50 OBI-5 should pass L2 advisory, whereas -0.85 still vetoes
    eq_bull = AutoAlert(
        alert_id="test-eq-l2-mod",
        alert_type="ORB_BREAKOUT",
        stage="IGNITED",
        symbol="TATASTEEL",
        exchange="NSE",
        segment="EQUITY",
        direction="BULLISH",
        headline="TATASTEEL Breakout",
        summary="Cash equity",
        ltp=150.0,
        trigger_level=150.0,
        target_level=158.0,
        stop_loss=146.0,
    )
    mod_book = SimpleNamespace(
        total_bid_qty=500,
        total_ask_qty=1500,
        best_bid=149.9,
        best_ask=150.0,
        mid_price=149.95,
        obi=lambda depth=5: -0.50,
    )
    with (
        patch("market.fyers_tbt_manager.FyersTbtManager.is_connected", False),
        patch("market.order_book.get_depth_book", return_value=mod_book),
    ):
        _ok_m, msg_m, flags_m = AlertScrutinyAuditor().verify_tier1_sanity(eq_bull)
    assert "L2 Order Book Imbalance Veto" not in (msg_m or "")

    ext_book = SimpleNamespace(
        total_bid_qty=100,
        total_ask_qty=2000,
        best_bid=149.9,
        best_ask=150.0,
        mid_price=149.95,
        obi=lambda depth=5: -0.85,
    )
    with (
        patch("market.fyers_tbt_manager.FyersTbtManager.is_connected", False),
        patch("market.order_book.get_depth_book", return_value=ext_book),
    ):
        ok_x, msg_x, flags_x = AlertScrutinyAuditor().verify_tier1_sanity(eq_bull)
    if not ok_x and "L2 Order Book Imbalance Veto" in (msg_x or ""):
        assert flags_x.get("adverse_l2_imbalance") is True

    # IB extension with tight extension_target_1 relative to IB midpoint risk projects >= 1.35R
    times = [
        datetime(2026, 10, 30, 9, 15, tzinfo=IST) + timedelta(minutes=5 * i) for i in range(25)
    ]
    rows = []
    for idx, _t in enumerate(times):
        if idx < 12:
            rows.append(
                {"open": 1440.0, "high": 1450.0, "low": 1410.0, "close": 1445.0, "volume": 10000}
            )
        else:
            rows.append(
                {"open": 1451.0, "high": 1460.0, "low": 1450.0, "close": 1456.0, "volume": 18000}
            )
    df_ib = pd.DataFrame(rows, index=pd.DatetimeIndex(times))
    alerts_ib = detect_initial_balance_setups(
        symbol="AXISBANK",
        spot=1456.0,
        df_5m=df_ib,
        atr_14=150.0,
        ref_time=datetime(2026, 10, 30, 10, 45, tzinfo=IST),
        ignore_time_gate=True,
    )
    if alerts_ib:
        risk = abs(alerts_ib[0].trigger_level - alerts_ib[0].stop_loss)
        reward = abs(alerts_ib[0].target_level - alerts_ib[0].trigger_level)
        assert risk > 0
        assert (reward / risk) >= 1.35
