"""Holistic tests for canonical asset-class x execution-vehicle taxonomy, routing, and segregation."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from bot.alert_templates import render_auto_alert
from config.taxonomy import (
    DEFAULT_TELEGRAM_CHAT_IDS,
    TELEGRAM_CHANNEL_CATALOG,
    classify_alert_segment,
    classify_execution_vehicle,
    classify_instrument_profile,
    is_crypto_alert,
    normalize_vehicle_list,
)
from engine.alert_model import AutoAlert
from engine.alert_preferences import AlertPreferences, ChannelPreferences


def test_taxonomy_classifies_all_asset_classes_and_vehicles():
    nifty_call = AutoAlert(
        alert_id="aa-idx-call-20261216",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY 25800 CE",
        summary="Breakout",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=220.0,
        strike=25800.0,
        option_type="CE",
        contract_symbol="NIFTY 25800 CE",
        actionable_plan={"action": "BUY_CALL", "preferred_vehicle": "NAKED_OPTION"},
    )
    nifty_spread = AutoAlert(
        alert_id="aa-idx-spread-20261216",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="SENSEX",
        exchange="BFO",
        direction="BEARISH",
        headline="SENSEX 84100 PE",
        summary="Spread",
        ltp=233.7,
        trigger_level=233.7,
        stop_loss=116.8,
        target_level=420.1,
        strike=84100.0,
        option_type="PE",
        contract_symbol="BSE:SENSEX26D1784100PE",
        actionable_plan={
            "action": "EXECUTE HEDGED SPREAD",
            "preferred_vehicle": "SPREAD_ONLY",
            "hedge_plan": {"strategy": "BEAR_PUT_SPREAD", "preferred_vehicle": "SPREAD_ONLY"},
        },
    )
    ratio_opt = AutoAlert(
        alert_id="aa-stk-ratio-20261216",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NFO",
        direction="BULLISH",
        headline="RELIANCE 1300 CE",
        summary="Ratio",
        ltp=32.0,
        trigger_level=32.0,
        stop_loss=20.0,
        target_level=64.0,
        strike=1300.0,
        option_type="CE",
        contract_symbol="RELIANCE 1300 CE",
        actionable_plan={
            "action": "BUY_CALL",
            "preferred_vehicle": "RATIO_SPREAD_1X2",
            "hedge_plan": {
                "strategy": "CALL_RATIO_BACKSPREAD",
                "preferred_vehicle": "RATIO_SPREAD_1X2",
            },
        },
    )
    cash_eq = AutoAlert(
        alert_id="aa-eq-cash-20261216",
        alert_type="STAGE_1_TO_2_EXPANSION",
        stage="IGNITED",
        symbol="TRENT",
        exchange="NSE",
        segment="EQUITY",
        direction="BULLISH",
        headline="TRENT Pocket Pivot",
        summary="Cash delivery accumulation",
        ltp=6200.0,
        trigger_level=6200.0,
        stop_loss=5900.0,
        target_level=6800.0,
        time_horizon="SWING_SHORT",
    )
    mcx_fut = AutoAlert(
        alert_id="aa-mcx-fut-20261216",
        alert_type="COMMODITY_MOMENTUM",
        stage="IGNITED",
        symbol="CRUDEOIL",
        exchange="MCX",
        direction="BULLISH",
        headline="CRUDEOIL +1.8% Reclaiming VWAP",
        summary="MCX momentum",
        ltp=6520.0,
        trigger_level=6520.0,
        stop_loss=6420.0,
        target_level=6720.0,
        actionable_plan={"action": "BUY_FUTURES", "contract": "MCX:CRUDEOIL"},
    )
    mcx_opt = AutoAlert(
        alert_id="aa-mcx-opt-20261216",
        alert_type="COMMODITY_MOMENTUM",
        stage="IGNITED",
        symbol="CRUDEOIL",
        exchange="MCX",
        direction="BULLISH",
        headline="CRUDEOIL 6500 CE",
        summary="MCX defined risk call",
        ltp=145.0,
        trigger_level=145.0,
        stop_loss=110.0,
        target_level=220.0,
        strike=6500.0,
        option_type="CE",
        contract_symbol="MCX:CRUDEOIL26DEC6500CE",
        actionable_plan={"action": "BUY_CALL", "preferred_vehicle": "DEFINED_RISK_OPTION"},
    )
    cds_fut = AutoAlert(
        alert_id="aa-cds-fut-20261216",
        alert_type="CURRENCY_BREAKOUT",
        stage="IGNITED",
        symbol="USDINR",
        exchange="CDS",
        direction="BULLISH",
        headline="USDINR +0.14%",
        summary="CDS breakout",
        ltp=83.925,
        trigger_level=83.925,
        stop_loss=83.825,
        target_level=84.125,
        actionable_plan={"action": "BUY_FUTURES", "contract": "CDS:USDINR"},
    )
    crypto_spot = AutoAlert(
        alert_id="aa-crypto-20261216",
        alert_type="CRYPTO_MOMENTUM",
        stage="IGNITED",
        symbol="BTCUSDT",
        exchange="CRYPTO",
        direction="BULLISH",
        headline="BTCUSDT Reclaim",
        summary="Crypto SMC",
        ltp=85000.0,
        trigger_level=85000.0,
        stop_loss=83000.0,
        target_level=89000.0,
    )

    p_call = classify_instrument_profile(nifty_call)
    assert (p_call.segment, p_call.vehicle, p_call.asset_badge) == (
        "FNO_INDEX",
        "NAKED_CALL",
        "INDEX",
    )
    assert (classify_alert_segment(nifty_spread), classify_execution_vehicle(nifty_spread)) == (
        "FNO_INDEX",
        "HEDGED_SPREAD",
    )
    assert (classify_alert_segment(ratio_opt), classify_execution_vehicle(ratio_opt)) == (
        "FNO_STOCK",
        "RATIO_SPREAD",
    )
    assert (classify_alert_segment(cash_eq), classify_execution_vehicle(cash_eq)) == (
        "EQUITY",
        "SPOT_CASH",
    )
    assert (classify_alert_segment(mcx_fut), classify_execution_vehicle(mcx_fut)) == (
        "COMMODITY",
        "FUTURES",
    )
    assert (classify_alert_segment(mcx_opt), classify_execution_vehicle(mcx_opt)) == (
        "COMMODITY",
        "NAKED_CALL",
    )
    assert (classify_alert_segment(cds_fut), classify_execution_vehicle(cds_fut)) == (
        "CURRENCY",
        "FUTURES",
    )
    assert (classify_alert_segment(crypto_spot), classify_execution_vehicle(crypto_spot)) == (
        "CRYPTO",
        "CRYPTO_SPOT",
    )
    assert is_crypto_alert(crypto_spot) is True
    assert is_crypto_alert(cash_eq) is False

    # Non-breaking additive serialization fields on AutoAlert.to_dict()
    d = nifty_spread.to_dict()
    assert d["execution_vehicle"] == "HEDGED_SPREAD"
    assert d["vehicle_badge"] == "HEDGED SPREAD"
    assert d["asset_badge"] == "INDEX"
    assert d["segment"] == "FNO_INDEX"


def test_headers_distinguish_mcx_option_vs_futures_and_equity_vs_fno():
    mcx_opt = AutoAlert(
        alert_id="aa-mcx-opt-hdr-20261216",
        alert_type="COMMODITY_MOMENTUM",
        symbol="CRUDEOIL",
        exchange="MCX",
        stage="IGNITED",
        direction="BULLISH",
        headline="CRUDEOIL 6500 CE",
        summary="Defined risk option",
        ltp=145.0,
        trigger_level=145.0,
        strike=6500.0,
        option_type="CE",
        contract_symbol="CRUDEOIL 6500 CE",
        stop_loss=110.0,
        target_level=220.0,
        actionable_plan={
            "action": "BUY_CALL",
            "preferred_vehicle": "DEFINED_RISK_OPTION",
            "entry_range": "₹145.0",
            "stop_loss": "₹110.0",
            "target": "₹220.0",
        },
    )
    eq_swing = AutoAlert(
        alert_id="aa-eq-hdr-20261216",
        alert_type="STAGE_1_TO_2_EXPANSION",
        symbol="TRENT",
        exchange="NSE",
        segment="EQUITY",
        stage="IGNITED",
        direction="BULLISH",
        headline="TRENT Pocket Pivot",
        summary="Institutional accumulation",
        ltp=6200.0,
        trigger_level=6200.0,
        stop_loss=5900.0,
        target_level=6800.0,
        time_horizon="SWING_SHORT",
    )
    msg_mcx = render_auto_alert(mcx_opt, in_market=True)
    msg_eq = render_auto_alert(eq_swing, in_market=True)
    assert "[MCX CALL OPT]" in msg_mcx
    assert "[EQUITY · SPOT]" in msg_eq


def test_channel_preferences_vehicle_filtering_and_currency_routing():
    assert normalize_vehicle_list("spread,call") == ["HEDGED_SPREAD", "RATIO_SPREAD", "NAKED_CALL"]

    ch = ChannelPreferences(allowed_vehicles=["HEDGED_SPREAD", "RATIO_SPREAD"])
    assert ch.is_vehicle_allowed("HEDGED_SPREAD") is True
    assert ch.is_vehicle_allowed("NAKED_CALL") is False

    prefs = AlertPreferences(currency_chat_id="-100999888777")
    assert prefs.get_telegram_chat_id("CURRENCY") == "-100999888777"
    assert prefs.get_telegram_chat_id("COMMODITY") == DEFAULT_TELEGRAM_CHAT_IDS["COMMODITY"]
    assert len(TELEGRAM_CHANNEL_CATALOG) == 6


def test_engine_get_alerts_and_api_filter_by_vehicle_and_legacy_fno():
    from engine.auto_alert_engine import auto_alert_engine as eng

    legacy_fno = AutoAlert(
        alert_id="aa-legacy-fno-20261216",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        created_at="2099-12-31 15:00:00 IST",
        segment="FNO",  # Legacy un-normalized segment string
        direction="BULLISH",
        headline="NIFTY 25800 CE",
        summary="Legacy segment alert",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=220.0,
        strike=25800.0,
        option_type="CE",
        contract_symbol="NIFTY 25800 CE",
        actionable_plan={"action": "BUY_CALL"},
    )
    spread_a = AutoAlert(
        alert_id="aa-api-spread-20261216",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NFO",
        created_at="2099-12-31 15:00:00 IST",
        direction="BEARISH",
        headline="BANKNIFTY Spread",
        summary="Spread alert",
        ltp=240.0,
        trigger_level=240.0,
        stop_loss=150.0,
        target_level=420.0,
        strike=52000.0,
        option_type="PE",
        contract_symbol="BANKNIFTY 52000 PE",
        actionable_plan={
            "action": "EXECUTE HEDGED SPREAD",
            "preferred_vehicle": "SPREAD_ONLY",
            "hedge_plan": {"strategy": "BEAR_PUT_SPREAD", "preferred_vehicle": "SPREAD_ONLY"},
        },
    )
    with eng._lock:
        eng._alerts.append(legacy_fno)
        eng._alerts.append(spread_a)
    try:
        idx_res = eng.get_alerts(limit=50, segment="FNO_INDEX", view_mode="ALL")
        idx_ids = {a.alert_id for a in idx_res}
        assert "aa-legacy-fno-20261216" in idx_ids

        spread_res = eng.get_alerts(limit=50, vehicle="HEDGED_SPREAD", view_mode="ALL")
        sp_ids = {a.alert_id for a in spread_res}
        assert "aa-api-spread-20261216" in sp_ids
        assert "aa-legacy-fno-20261216" not in sp_ids

        from web.api import app

        client = TestClient(app)
        resp = client.get("/api/alerts/auto?view_mode=ALL&vehicle=HEDGED_SPREAD&limit=50")
        assert resp.status_code == 200
        api_ids = {item["alert_id"] for item in resp.json().get("data", [])}
        assert "aa-api-spread-20261216" in api_ids
        assert "aa-legacy-fno-20261216" not in api_ids

        skill_resp = client.post(
            "/skills/alerts/auto/list",
            json={"view_mode": "ALL", "vehicle": "HEDGED_SPREAD", "limit": 50},
        )
        assert skill_resp.status_code == 200
        skill_ids = {item["alert_id"] for item in skill_resp.json().get("data", [])}
        assert "aa-api-spread-20261216" in skill_ids
        assert "aa-legacy-fno-20261216" not in skill_ids
    finally:
        with eng._lock:
            eng._alerts = [
                a
                for a in eng._alerts
                if a.alert_id not in ("aa-legacy-fno-20261216", "aa-api-spread-20261216")
            ]


def test_zero_locals_hacks_remain_in_bot_cards():
    card_files = list(Path("bot/cards").glob("*.py"))
    assert card_files
    offenders = [str(p) for p in card_files if "locals()" in p.read_text(encoding="utf-8")]
    assert offenders == [], f"Unexpected locals() state hacks found in: {offenders}"
