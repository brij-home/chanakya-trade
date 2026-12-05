"""
tests/test_index_mastery_phases_abcd.py
─────────────────────────────────────────
Deterministic verification suite covering Phases A, B, C, and D for
NIFTY, BANKNIFTY, SENSEX, and MIDCPNIFTY mastery (intraday/non-intraday,
naked/hedged, fail-closed durable multi-leg OMS & recovery).
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from config.constants import IST


def _make_trend_ohlcv(
    n: int = 35, *, start: float = 24000.0, step: float = 18.0, break_last: float = 0.0
) -> pd.DataFrame:
    dates = pd.date_range("2026-10-15", periods=n, freq="B")
    closes = [start + i * step for i in range(n - 1)]
    closes.append(closes[-1] + (break_last if break_last != 0.0 else step * 2.5))
    opens = [c - step * 0.4 for c in closes]
    highs = [max(o, c) + abs(step) * 0.6 for o, c in zip(opens, closes)]
    lows = [min(o, c) - abs(step) * 0.5 for o, c in zip(opens, closes)]
    vols = [100000.0] * n
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols}, index=dates
    )


# ── Phase A: All-4-Index Symmetry, HBCM MIDCPNIFTY, Monthly 0DTE, Fractal Timing ──


def test_phase_a_four_index_symmetry_hbcm_monthly_0dte_and_fractal(monkeypatch):
    import logging
    from engine.detectors.gamma_unpin_squeezer import detect_0dte_gamma_unpin
    from engine.detectors.index_directional_core import (
        check_constituent_lead_alignment,
        refine_index_fractal_entry,
    )
    from engine.detection_context import DetectionContext
    from engine.hbcm import evaluate_hbcm, get_hbcm_constituents
    from engine.historical_warehouse import HistoricalWarehouse

    # 1. MIDCPNIFTY HBCM now covers 10 liquid constituents (~57.7% weight)
    mid_const = get_hbcm_constituents("MIDCPNIFTY")
    assert len(mid_const) == 10
    assert sum(c["weight_pct"] for c in mid_const) > 50.0

    quotes_pass = {
        c["symbol"]: MagicMock(last_price=1050.0, vwap=1000.0, change_pct=1.4)
        for c in mid_const[:7]
    }
    for c in mid_const[7:]:
        quotes_pass[c["symbol"]] = MagicMock(last_price=990.0, vwap=1000.0, change_pct=-0.6)
    candles_pass = {c["symbol"]: {"open": 1030.0, "close": 1050.0} for c in mid_const[:7]}
    res_pass = evaluate_hbcm(
        "MIDCPNIFTY", "BULLISH", mock_quotes=quotes_pass, mock_5m_candles=candles_pass
    )
    assert res_pass.confluence_pass is True
    assert res_pass.bullish_count == 7

    quotes_fail = {
        c["symbol"]: MagicMock(last_price=1050.0, vwap=1000.0, change_pct=1.4)
        for c in mid_const[:2]
    }
    for c in mid_const[2:]:
        quotes_fail[c["symbol"]] = MagicMock(last_price=980.0, vwap=1000.0, change_pct=-1.0)
    res_fail = evaluate_hbcm("MIDCPNIFTY", "BULLISH", mock_quotes=quotes_fail, mock_5m_candles={})
    assert res_fail.confluence_pass is False

    # 2. Constituent lead alignment runs cleanly for SENSEX and MIDCPNIFTY (no longer skipped)
    sensex_quotes = {
        "NSE:HDFCBANK": {"last_price": 1700.0, "vwap": 1680.0, "change_pct": 0.9},
        "NSE:RELIANCE": {"last_price": 1350.0, "vwap": 1330.0, "change_pct": 0.8},
        "NSE:ICICIBANK": {"last_price": 1300.0, "vwap": 1285.0, "change_pct": 0.7},
        "NSE:INFY": {"last_price": 1900.0, "vwap": 1880.0, "change_pct": 0.6},
    }
    lead_sensex, veto_msg = check_constituent_lead_alignment(
        clean_sym="SENSEX",
        direction="BULLISH",
        is_test_runner=True,
        quotes_map=sensex_quotes,
        logger=logging.getLogger("test"),
    )
    assert lead_sensex.get("status") == "AVAILABLE"
    assert lead_sensex.get("lead_bias") == "BULLISH_LEAD"
    assert veto_msg is None

    # 3. Monthly 0DTE Gamma Unpin accepts BANKNIFTY and MIDCPNIFTY when is_expiry_day=True
    monkeypatch.setattr("market.calendar.is_expiry_day", lambda sym, **kw: True)
    chain_bn = [
        SimpleNamespace(
            symbol="NSE:BANKNIFTY26DEC53000CE",
            option_type="CE",
            strike=53000.0,
            last_price=280.0,
            oi=500000,
            volume=200000,
            delta=0.45,
        ),
        SimpleNamespace(
            symbol="NSE:BANKNIFTY26DEC53200CE",
            option_type="CE",
            strike=53200.0,
            last_price=160.0,
            oi=450000,
            volume=180000,
            delta=0.35,
        ),
        SimpleNamespace(
            symbol="NSE:BANKNIFTY26DEC53000PE",
            option_type="PE",
            strike=53000.0,
            last_price=240.0,
            oi=400000,
            volume=150000,
            delta=-0.50,
        ),
        SimpleNamespace(
            symbol="NSE:BANKNIFTY26DEC52800PE",
            option_type="PE",
            strike=52800.0,
            last_price=140.0,
            oi=350000,
            volume=120000,
            delta=-0.35,
        ),
    ]
    ctx_bn = DetectionContext(
        symbol="NSE:BANKNIFTY",
        canonical_symbol="BANKNIFTY",
        exchange="NSE",
        segment="FNO_INDEX",
        ltp=53120.0,
        vwap=53000.0,
        option_chain=chain_bn,
        timestamp=datetime(2026, 12, 29, 14, 15, tzinfo=IST),
    )
    # Confirms BANKNIFTY reaches GEX evaluation rather than returning early on ("NIFTY", "SENSEX") whitelist
    monkeypatch.setattr(
        "market.options.compute_chain_gex",
        lambda chain, spot=0.0, underlying="": {
            "gex_flip_strike": 53050.0,
            "net_gex": -1.5e7,
            "call_wall": 53500.0,
            "put_wall": 52500.0,
            "gamma_regime": "NEGATIVE",
        },
    )
    unpin_res = detect_0dte_gamma_unpin(ctx_bn)
    assert isinstance(unpin_res, list)

    # 4. Off-peak historical backfill routes SENSEX to BSE/BFO
    sync_calls: list[tuple[str, str]] = []
    wh = HistoricalWarehouse()
    monkeypatch.setattr(
        wh,
        "sync_symbol_from_broker",
        lambda sym, exchange="NSE", **kw: sync_calls.append((sym, exchange)) or 10,
    )
    wh.sync_universe(["NIFTY", "SENSEX", "MIDCPNIFTY"], exchange=None, max_workers=1)
    assert ("SENSEX", "BSE") in sync_calls
    assert ("NIFTY", "NSE") in sync_calls
    assert ("MIDCPNIFTY", "NSE") in sync_calls

    # 5. Fractal Entry Coordinator tightens confirmed micro-CHoCH / sweep cleanly above floor
    ltf_df = pd.DataFrame(
        {
            "open": [24450.0, 24440.0, 24420.0, 24435.0, 24460.0],
            "high": [24465.0, 24450.0, 24445.0, 24465.0, 24520.0],
            "low": [24430.0, 24405.0, 24380.0, 24420.0, 24455.0],
            "close": [24445.0, 24425.0, 24435.0, 24460.0, 24515.0],
            "volume": [0.0, 0.0, 0.0, 0.0, 0.0],
        },
        index=pd.date_range("2026-12-03 10:00", periods=5, freq="5min"),
    )
    fr = refine_index_fractal_entry(
        clean_sym="NIFTY",
        direction="BULLISH",
        spot=24515.0,
        underlying_spot_sl=24310.0,
        htf_zone=(24460.0, 24400.0),
        htf_target=24750.0,
        df_ltf=ltf_df,
        atr_5m=35.0,
        dynamic_spot_sl_floor=35.0,
        opt_ltp=160.0,
        eff_delta=0.55,
    )
    assert fr["is_confirmed"] is True
    assert fr["fractal_blueprint"] is not None
    assert 24310.0 < fr["refined_spot_sl"] <= 24480.0


# ── Phase B: Live Chain Repricing, New Spread Structures & Payoff Switchboard ──


def test_phase_b_live_spread_pricing_new_structures_and_payoff_router(monkeypatch):
    from engine.defined_risk_spreads import build_defined_risk_spread
    from engine.index_payoff_router import select_optimal_index_payoff

    chain = [
        SimpleNamespace(
            symbol="NSE:NIFTY26DEC24800PE",
            option_type="PE",
            strike=24800.0,
            last_price=42.0,
            bid=41.5,
            ask=42.5,
            expiry="2026-12-15",
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26DEC24900PE",
            option_type="PE",
            strike=24900.0,
            last_price=82.0,
            bid=81.0,
            ask=83.0,
            expiry="2026-12-15",
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26DEC25000PE",
            option_type="PE",
            strike=25000.0,
            last_price=145.0,
            bid=144.0,
            ask=146.0,
            expiry="2026-12-15",
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26DEC25000CE",
            option_type="CE",
            strike=25000.0,
            last_price=155.0,
            bid=154.0,
            ask=156.0,
            expiry="2026-12-15",
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26DEC25100CE",
            option_type="CE",
            strike=25100.0,
            last_price=92.0,
            bid=91.0,
            ask=93.0,
            expiry="2026-12-15",
        ),
        SimpleNamespace(
            symbol="NSE:NIFTY26DEC25200CE",
            option_type="CE",
            strike=25200.0,
            last_price=48.0,
            bid=47.5,
            ask=48.5,
            expiry="2026-12-15",
        ),
        # Farther expiry anchor for Calendar Spread
        SimpleNamespace(
            symbol="NSE:NIFTY26DEC25000CE_FAR",
            option_type="CE",
            strike=25000.0,
            last_price=245.0,
            bid=243.0,
            ask=247.0,
            expiry="2026-12-29",
        ),
    ]
    monkeypatch.setattr("market.options.get_options_chain", lambda sym: chain)
    monkeypatch.setattr("market.symbol_master.get_strike_step", lambda sym, spot=0.0: 50.0)
    monkeypatch.setattr("engine.position_sizer.get_lot_size", lambda sym: 65)

    # 1. IRON_FLY uses live chain prices and sets LIVE_CHAIN provenance
    fly = build_defined_risk_spread("NIFTY", 25000.0, "IRON_FLY", dte=7, lot_size=65)
    assert fly.pricing_provenance == "LIVE_CHAIN"
    assert fly.quoted_legs_count == 4
    assert fly.max_profit > 0 and fly.max_loss >= 0

    # 2. CALENDAR_SPREAD distinguishes near vs far expiry contracts cleanly
    cal = build_defined_risk_spread(
        "NIFTY", 25000.0, "CALENDAR_SPREAD", dte=5, lot_size=65, direction="BULLISH"
    )
    assert cal.pricing_provenance == "LIVE_CHAIN"
    assert len(cal.legs) == 2
    assert cal.legs[0].side == "BUY" and cal.legs[0].symbol.endswith("_FAR")
    assert cal.legs[1].side == "SELL" and cal.legs[1].symbol == "NSE:NIFTY26DEC25000CE"
    assert cal.max_loss > 0

    # 3. RATIO_BACKSPREAD handles both BULLISH CE and BEARISH PE 1x2 convexity
    rb_bull = build_defined_risk_spread(
        "NIFTY", 25000.0, "RATIO_BACKSPREAD", dte=7, lot_size=65, direction="BULLISH"
    )
    assert (
        rb_bull.sentiment == "BULLISH"
        and rb_bull.legs[0].quantity == 130
        and rb_bull.legs[1].quantity == 65
    )
    rb_bear = build_defined_risk_spread(
        "NIFTY", 25000.0, "RATIO_BACKSPREAD", dte=7, lot_size=65, direction="BEARISH"
    )
    assert rb_bear.sentiment == "BEARISH" and rb_bear.legs[0].option_type == "PE"

    # 4. BS synthetic fallback holds when chain unavailable
    monkeypatch.setattr("market.options.get_options_chain", lambda sym: [])
    cal_bs = build_defined_risk_spread("NIFTY", 25000.0, "CALENDAR_SPREAD", dte=5, lot_size=65)
    assert cal_bs.pricing_provenance == "BS_SYNTHETIC_ESTIMATE"

    # 5. Payoff router switches cleanly across regimes
    assert (
        select_optimal_index_payoff(
            symbol="NIFTY",
            direction="NEUTRAL",
            spot=25000.0,
            gex_regime="POSITIVE",
            zero_gamma_level=25010.0,
            vrp=2.2,
            build_spread_preview=False,
        ).structure
        == "IRON_FLY"
    )
    assert (
        select_optimal_index_payoff(
            symbol="BANKNIFTY",
            direction="BULLISH",
            spot=53000.0,
            vrp=3.1,
            dte=7,
            gex_regime="POSITIVE",
            build_spread_preview=False,
        ).structure
        == "BULL_PUT_SPREAD"
    )
    assert (
        select_optimal_index_payoff(
            symbol="SENSEX",
            direction="BULLISH",
            spot=81000.0,
            term_structure_slope=2.4,
            dte=5,
            vix=13.5,
            is_compressed=True,
            build_spread_preview=False,
        ).structure
        == "CALENDAR_SPREAD"
    )
    assert (
        select_optimal_index_payoff(
            symbol="MIDCPNIFTY",
            direction="BEARISH",
            spot=12500.0,
            dte=4,
            vix=14.0,
            is_event_window=True,
            is_compressed=True,
            build_spread_preview=False,
        ).structure
        == "RATIO_BACKSPREAD"
    )
    rec_naked = select_optimal_index_payoff(
        symbol="NIFTY",
        direction="BULLISH",
        alert_type="INDEX_CALL_SETUP",
        spot=25000.0,
        vix=11.5,
        vrp=-1.0,
        gex_regime="NEGATIVE",
        build_spread_preview=False,
    )
    assert rec_naked.structure == "NAKED_OPTION" and rec_naked.free_roll_trigger_r == 1.0


# ── Phase C: Non-Intraday Positional Index Engine & CAS Dispersion Window ──


def test_phase_c_positional_index_scanner_and_cas_dispersion(monkeypatch):
    from config.discovery_policy import set_discovery_policy
    from engine.auto_alert_engine import AutoAlertEngine
    from engine.detectors.index_positional import detect_index_positional_setup

    monkeypatch.setattr("market.options.get_options_chain", lambda sym: [])
    monkeypatch.setattr(
        "market.symbol_master.get_strike_step",
        lambda sym, spot=0.0: 50.0 if sym == "NIFTY" else 100.0,
    )
    monkeypatch.setattr(
        "engine.position_sizer.get_lot_size", lambda sym: 65 if sym == "NIFTY" else 20
    )

    df_bull = _make_trend_ohlcv(35, start=24000.0, step=15.0, break_last=180.0)
    alert_nifty = detect_index_positional_setup(
        "NIFTY",
        df_bull,
        ltp=float(df_bull["close"].iloc[-1]),
        vix=14.5,
        as_of_dt=datetime(2026, 12, 8, 15, 35, tzinfo=IST),  # Post-Dec-7 CAS window
        participant_oi={"status": "AVAILABLE", "bias": "BULLISH"},
        iv_context={"status": "AVAILABLE", "vrp": 3.0, "term_structure_slope": 0.5},
    )
    assert alert_nifty is not None
    assert alert_nifty.alert_type == "INDEX_POSITIONAL_SPREAD"
    assert alert_nifty.segment == "FNO_INDEX"
    assert alert_nifty.derivative_type == "SPREAD"
    assert alert_nifty.time_horizon in ("SWING_SHORT", "SWING_MID")
    assert alert_nifty.metrics["product"] == "NRML"
    assert alert_nifty.metrics["dte"] >= 5
    assert alert_nifty.metrics["cas_dispersion"]["is_cas_dispersion_window"] is True
    assert alert_nifty.actionable_plan["entry_price"] > 0
    if alert_nifty.metrics["hedged_spread"]["flow_type"] == "NET_DEBIT":
        assert alert_nifty.actionable_plan["stop_loss"] < alert_nifty.actionable_plan["entry_price"]
        if "target_1" in alert_nifty.actionable_plan:
            assert (
                alert_nifty.actionable_plan["target_1"] > alert_nifty.actionable_plan["entry_price"]
            )
    else:
        assert alert_nifty.actionable_plan["target_1"] < alert_nifty.actionable_plan["entry_price"]
    # BS fallback must never claim LIVE
    assert alert_nifty.is_live is False

    # Bearish Darvas breakdown on SENSEX before Dec-7 CAS boundary
    df_bear = _make_trend_ohlcv(35, start=82000.0, step=-30.0, break_last=-450.0)
    alert_sensex = detect_index_positional_setup(
        "SENSEX",
        df_bear,
        ltp=float(df_bear["close"].iloc[-1]),
        vix=15.0,
        as_of_dt=datetime(2026, 12, 3, 15, 35, tzinfo=IST),
        participant_oi={"status": "AVAILABLE", "bias": "BEARISH"},
        iv_context={"status": "UNAVAILABLE", "vrp": None},
    )
    assert alert_sensex is not None
    assert alert_sensex.symbol == "SENSEX" and alert_sensex.exchange == "BFO"
    assert alert_sensex.direction == "BEARISH"
    assert alert_sensex.metrics["cas_dispersion"]["is_cas_dispersion_window"] is False

    # Permitted under strict FNO_ONLY discovery scope (restore prior profile afterward)
    from config.discovery_policy import get_discovery_policy

    prev_profile = get_discovery_policy().profile
    set_discovery_policy("FNO_ONLY")
    try:
        eng = AutoAlertEngine()
        monkeypatch.setattr(eng, "record_alert", lambda a: True)
        monkeypatch.setattr(
            "engine.eod_store.get_eod_df",
            lambda sym, days=90: (
                df_bull if sym in ("NIFTY", "BANKNIFTY", "MIDCPNIFTY") else df_bear
            ),
        )
        pos_alerts = eng.scan_index_positional_setups(
            targets=["NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"],
            use_local_cache=True,
        )
        assert {a.symbol for a in pos_alerts} == {"NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"}
    finally:
        set_discovery_policy(prev_profile)


# ── Phase D: Durable Multi-Leg Persistence, Crash Recovery & Fail-Closed Live ──


def test_phase_d_durable_multileg_persistence_recovery_and_live_block(tmp_path, monkeypatch):
    from brokers.base import OrderResponse
    from engine.defined_risk_spreads import DefinedRiskSpread, SpreadLeg
    from engine.multi_leg_executor import execute_defined_risk_spread
    from engine.order_lifecycle import (
        confirm_order_intent,
        create_spread_order_record,
        execute_order_intent,
        get_child_orders,
        get_spread_order,
        link_child_order_to_spread,
        preview_order_intent,
    )
    from fastapi import FastAPI
    from engine.recovery_worker import run_recovery_cycle
    from web.routers.orders_api import router as orders_router

    db_path = tmp_path / "orders_phase_d.db"
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: db_path)
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    monkeypatch.delenv("LIVE_EXECUTION_QUALIFIED", raising=False)
    monkeypatch.delenv("LIVE_MULTI_LEG_QUALIFIED", raising=False)
    monkeypatch.setattr("engine.pretrade.validate_pretrade", lambda *a, **k: (True, "", {}))
    monkeypatch.setattr(
        "engine.smart_order_router.slice_quantity_by_freeze_limit", lambda *a, **k: [65]
    )
    monkeypatch.setattr(
        "market.instrument_master.get_verified_contract",
        lambda sym, **kw: {
            "lookup_symbol": str(sym),
            "provider": "FYERS",
            "provider_symbol": str(sym),
            "provider_token": "99999",
            "exchange": "NFO",
            "segment": "OPTIONS",
            "lot_size": 65,
            "tick_size": 0.05,
            "expiry_date": "2026-12-29",
        },
    )

    class _HappyPaperBroker:
        def place_order(self, req):
            return OrderResponse(
                order_id=f"PB-{req.symbol}-{req.transaction_type}",
                status="COMPLETE",
                average_price=float(req.price),
                filled_quantity=int(req.quantity),
            )

    monkeypatch.setattr("engine.paper.PaperBroker", _HappyPaperBroker)

    spread = DefinedRiskSpread(
        strategy_name="BULL_CALL_SPREAD",
        underlying="NIFTY",
        spot_price=25000.0,
        lot_size=65,
        legs=[
            SpreadLeg("NSE:NIFTY26DEC25000CE", "CE", 25000.0, "BUY", 150.0, 65, 65, 7),
            SpreadLeg("NSE:NIFTY26DEC25200CE", "CE", 25200.0, "SELL", 55.0, 65, 65, 7),
        ],
        net_debit_or_credit=6175.0,
        max_profit=6825.0,
        max_loss=6175.0,
        risk_reward_ratio=1.11,
        breakeven_points=[25095.0],
        capital_required=6175.0,
        sentiment="BULLISH",
        thesis="Durable paper spread test",
    )

    # 1. Happy path persists spread parent + links both child intents + API serves them
    res_ok = execute_defined_risk_spread(spread, product="NRML")
    assert res_ok.status == "FILLED"
    sp_db = get_spread_order(res_ok.spread_id)
    assert sp_db is not None and sp_db["status"] == "FILLED"
    assert len(sp_db["child_orders"]) == 2
    assert sp_db["child_orders"][0]["side"] == "BUY"
    assert sp_db["child_orders"][1]["side"] == "SELL"

    mini_orders_app = FastAPI()
    mini_orders_app.include_router(orders_router)
    with TestClient(mini_orders_app) as client:
        r_list = client.get("/api/orders/spreads")
        assert r_list.status_code == 200
        assert any(s["spread_id"] == res_ok.spread_id for s in r_list.json()["spreads"])
        r_one = client.get(f"/api/orders/spreads/{res_ok.spread_id}")
        assert r_one.status_code == 200 and r_one.json()["status"] == "FILLED"

    # 2. Short leg failure triggers emergency hedge unwind and persists LEGGING_FAILED_UNWOUND
    class _ShortFailBroker:
        def place_order(self, req):
            if req.transaction_type == "SELL" and "25200" in req.symbol:
                return OrderResponse(
                    order_id="PB-FAIL-SELL", status="REJECTED", message="Short leg RMS reject"
                )
            return OrderResponse(
                order_id=f"PB-{req.symbol}-{req.transaction_type}",
                status="COMPLETE",
                average_price=float(req.price),
                filled_quantity=int(req.quantity),
            )

    monkeypatch.setattr("engine.paper.PaperBroker", _ShortFailBroker)
    res_unw = execute_defined_risk_spread(spread, product="NRML")
    assert res_unw.status == "LEGGING_FAILED_UNWOUND"
    assert res_unw.unwind_performed is True
    assert len(get_child_orders(res_unw.spread_id)) == 3
    sp_unw = get_spread_order(res_unw.spread_id)
    assert sp_unw["status"] == "LEGGING_FAILED_UNWOUND"

    # 3. Crash-restart recovery reconciles an incomplete SUBMITTING_SHORTS spread once child fills settle
    monkeypatch.setattr("engine.paper.PaperBroker", _HappyPaperBroker)
    crash_id = "spread-crash-rec-001"
    create_spread_order_record(
        crash_id,
        "BULL_CALL_SPREAD",
        "NIFTY",
        "NRML",
        [{"symbol": "NSE:NIFTY26DEC25000CE"}, {"symbol": "NSE:NIFTY26DEC25200CE"}],
    )
    from engine.order_lifecycle import update_spread_order_status

    update_spread_order_status(crash_id, "SUBMITTING_SHORTS")
    leg1 = preview_order_intent("NSE:NIFTY26DEC25000CE", "BUY", 65, 150.0, product="NRML")
    link_child_order_to_spread(leg1.order_id, crash_id, 0, 2)
    confirm_order_intent(leg1.order_id, leg1.preview_hash)
    execute_order_intent(leg1.order_id)

    leg2 = preview_order_intent("NSE:NIFTY26DEC25200CE", "SELL", 65, 55.0, product="NRML")
    link_child_order_to_spread(leg2.order_id, crash_id, 1, 2)
    confirm_order_intent(leg2.order_id, leg2.preview_hash)
    execute_order_intent(leg2.order_id)

    rec = run_recovery_cycle()
    assert rec["reconciled_spreads"] >= 1
    sp_rec = get_spread_order(crash_id)
    assert sp_rec["status"] == "FILLED"
    assert abs(sp_rec["net_fill_price"] - ((150.0 - 55.0) * 65)) < 1e-2

    # 4. EXECUTE mode fails closed without LIVE_EXECUTION_QUALIFIED and LIVE_MULTI_LEG_QUALIFIED
    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    with pytest.raises(PermissionError):
        execute_defined_risk_spread(spread, product="NRML")

    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "1")
    with pytest.raises(PermissionError, match="LIVE_MULTI_LEG_QUALIFIED"):
        execute_defined_risk_spread(spread, product="NRML")
