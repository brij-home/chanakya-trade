from __future__ import annotations

from datetime import datetime
import time

import pytest

from config.constants import IST


def test_ws_subscription_manager_rejects_index_eq_symbols(tmp_path):
    """Ensure NSE:NIFTY-EQ / BSE:SENSEX-EQ are pruned while valid indices & equities survive."""
    from market.ws_subscription_manager import is_valid_ws_symbol

    assert is_valid_ws_symbol("NSE:NIFTY-EQ") is False
    assert is_valid_ws_symbol("NSE:BANKNIFTY-EQ") is False
    assert is_valid_ws_symbol("NSE:MIDCPNIFTY-EQ") is False
    assert is_valid_ws_symbol("BSE:SENSEX-EQ") is False
    assert is_valid_ws_symbol("NSE:FINNIFTY-BE") is False

    assert is_valid_ws_symbol("NSE:NIFTY50-INDEX") is True
    assert is_valid_ws_symbol("NSE:RELIANCE-EQ") is True
    assert is_valid_ws_symbol("NSE:NIFTY26DEC24500CE") is True


def test_tbt_multi_index_scout_balance_prevents_single_index_starvation():
    """Verify 10+ NIFTY options in _scout do not starve BANKNIFTY & MIDCPNIFTY ATM TBT slots."""
    from market.fyers_tbt_manager import FyersTbtManager, MAX_TBT_SYMBOLS

    mgr = FyersTbtManager()
    with mgr._slots_lock:
        mgr._primary_focus_index = None
        mgr._in_flight.clear()
        mgr._core_grid = [
            "NSE:NIFTY26DECFUT",
            "NSE:BANKNIFTY26DECFUT",
            "NSE:MIDCPNIFTY26DECFUT",
        ]
        mgr._todays_expiry.clear()
        mgr._scout.clear()
        mgr._evicted_cooldowns.clear()

        now = time.time()
        # Subscribe 10 NIFTY options + 2 BANKNIFTY options + 2 MIDCPNIFTY options
        for i in range(5):
            strike = 24400 + i * 50
            mgr._scout[f"NSE:NIFTY26DEC{strike}CE"] = now + i
            mgr._scout[f"NSE:NIFTY26DEC{strike}PE"] = now + i + 0.1
        mgr._scout["NSE:BANKNIFTY26DEC52000CE"] = now
        mgr._scout["NSE:BANKNIFTY26DEC52000PE"] = now + 0.1
        mgr._scout["NSE:MIDCPNIFTY26DEC12500CE"] = now
        mgr._scout["NSE:MIDCPNIFTY26DEC12500PE"] = now + 0.1

    desired = mgr.compute_desired_subscriptions(fill_sector_leaders=False)
    assert len(desired) == MAX_TBT_SYMBOLS  # 3 core futures + 12 scouts
    assert any("BANKNIFTY26DEC52000" in s for s in desired)
    assert any("MIDCPNIFTY26DEC12500" in s for s in desired)
    nifty_opts = [s for s in desired if s.startswith("NSE:NIFTY26DEC") and s.endswith(("CE", "PE"))]
    assert len(nifty_opts) == 8  # Pass 1 capped at 4, Pass 2 filled remaining 4 spare slots


def test_shadow_evaluator_regime_attribution_identifies_over_vetoed_gates(tmp_path):
    """Verify closed-loop shadow attribution breaks down (gate, directional_regime) precision and net R."""
    from engine.shadow_evaluator import ShadowCandidateEvaluator

    ev = ShadowCandidateEvaluator(storage_path=tmp_path / "shadow_eval.json")
    base_dt = datetime(2026, 12, 4, 10, 15, tzinfo=IST)

    # 3 false-vetoed bullish reversal winners blocked by QUALITY_GATE (over-vetoed)
    for idx, sym in enumerate(("HDFCBANK", "ICICIBANK", "SBIN")):
        cand = ev.record_shadow_candidate(
            symbol=sym,
            direction="BULLISH",
            alert_type="SQUEEZE_BREAKOUT",
            entry_level=100.0,
            stop_loss=98.0,
            target_level=106.0,
            underlying_spot=100.0,
            suppressed_by_gate="QUALITY_GATE",
            suppression_reason="VWAP extension test",
            session_id=f"20261204_{idx}",
            feature_snapshot={"directional_regime": "BULLISH_REVERSAL"},
            ref_dt=base_dt,
        )
        cand.evaluated = True
        cand.missed_favorable_move = True
        cand.avoided_adverse_move = False
        cand.net_outcome_r = 2.0

    # 2 valid vetoes during CHOPPY_MEAN_REVERSION
    for idx, sym in enumerate(("TCS", "WIPRO")):
        cand = ev.record_shadow_candidate(
            symbol=sym,
            direction="BULLISH",
            alert_type="ORB_BREAKOUT",
            entry_level=200.0,
            stop_loss=196.0,
            target_level=210.0,
            underlying_spot=200.0,
            suppressed_by_gate="SCRUTINY",
            suppression_reason="Choppy chase veto",
            session_id=f"20261204_c_{idx}",
            feature_snapshot={"directional_regime": "CHOPPY_MEAN_REVERSION"},
            ref_dt=base_dt,
        )
        cand.evaluated = True
        cand.avoided_adverse_move = True
        cand.missed_favorable_move = False
        cand.net_outcome_r = -1.0

    report = ev.get_shadow_regime_attribution()
    q_rev = report["by_veto_gate_and_regime"]["QUALITY_GATE"]["BULLISH_REVERSAL"]
    assert q_rev["evaluated_count"] == 3
    assert q_rev["missed_favorable_moves"] == 3
    assert q_rev["gate_precision_pct"] == 0.0
    assert q_rev["net_r_saved"] == -6.0
    assert any(
        p["gate"] == "QUALITY_GATE" and p["regime"] == "BULLISH_REVERSAL"
        for p in report["over_vetoed_pairs"]
    )

    choppy_summary = report["by_directional_regime"]["CHOPPY_MEAN_REVERSION"]
    assert choppy_summary["avoided_adverse_moves"] == 2
    assert choppy_summary["gate_precision_pct"] == 100.0
    assert choppy_summary["net_r_saved"] == 2.0


def test_sebi_feb2027_cas_entry_and_modification_controls():
    """Verify Feb 8, 2027 CAS sub-phase gating on both order entry and order modification."""
    from engine.order_lifecycle import (
        confirm_order_intent,
        modify_order_intent,
        preview_order_intent,
        _get_orders_db,
    )
    from engine.pretrade import _gate_cas_window_transition

    # 1. Ref-price transition (15:30-15:31 IST): blocks BOTH LIMIT & MARKET equity entries
    dt_ref_px = datetime(2027, 2, 8, 15, 30, 30, tzinfo=IST)
    assert _gate_cas_window_transition("RELIANCE", "EQ", "LIMIT", ref_dt=dt_ref_px).passed is False
    assert _gate_cas_window_transition("RELIANCE", "EQ", "MARKET", ref_dt=dt_ref_px).passed is False

    # 2. Early CAS (15:31-15:36 IST): allows both with phase warning
    dt_all = datetime(2027, 2, 8, 15, 34, 0, tzinfo=IST)
    assert _gate_cas_window_transition("RELIANCE", "EQ", "MARKET", ref_dt=dt_all).passed is True
    assert _gate_cas_window_transition("RELIANCE", "EQ", "LIMIT", ref_dt=dt_all).passed is True

    # 3. Late CAS (15:36-15:40 IST): LIMIT allowed, MARKET/SL-M blocked
    dt_lim = datetime(2027, 2, 8, 15, 38, 0, tzinfo=IST)
    assert _gate_cas_window_transition("RELIANCE", "EQ", "LIMIT", ref_dt=dt_lim).passed is True
    assert _gate_cas_window_transition("RELIANCE", "EQ", "MARKET", ref_dt=dt_lim).passed is False
    assert _gate_cas_window_transition("RELIANCE", "EQ", "SL-M", ref_dt=dt_lim).passed is False

    # 4. CAS matching window (15:40-15:45 IST): blocks equity, keeps NFO derivatives unrestricted
    dt_match = datetime(2027, 2, 8, 15, 42, 0, tzinfo=IST)
    assert _gate_cas_window_transition("RELIANCE", "EQ", "LIMIT", ref_dt=dt_match).passed is False
    assert (
        _gate_cas_window_transition("NSE:NIFTY27FEB25000CE", "EQ", "LIMIT", ref_dt=dt_match).passed
        is True
    )

    # 5. End-to-end modify_order_intent obeys CAS modification freeze
    intent = preview_order_intent(
        symbol="RELIANCE",
        side="BUY",
        quantity=5,
        price=2800.0,
        order_type="LIMIT",
        exchange="NSE",
    )
    confirm_order_intent(intent.order_id, preview_hash=intent.preview_hash)
    with _get_orders_db() as conn:
        conn.execute(
            "UPDATE orders_ledger SET status = 'OPEN' WHERE order_id = ?",
            (intent.order_id,),
        )
        conn.commit()

    # Modifying LIMIT order during 15:38 IST (CAS_ORDER_ENTRY_LIMIT_ONLY) succeeds
    modified = modify_order_intent(
        order_id=intent.order_id,
        new_price=2805.0,
        ref_dt=dt_lim,
    )
    assert modified.price == 2805.0

    # Modifying during 15:42 IST (CAS_MATCHING) fails closed
    with pytest.raises(ValueError, match="CAS_MATCHING"):
        modify_order_intent(
            order_id=intent.order_id,
            new_price=2810.0,
            ref_dt=dt_match,
        )


def test_memory_guard_trim_tolerates_none_callback(monkeypatch):
    """Verify trim_memory_if_needed never raises TypeError if a registered callback returns None."""
    from engine import memory_guard

    monkeypatch.setattr(memory_guard, "_trim_callbacks", [lambda: None, lambda: 4])
    monkeypatch.setattr("market.single_flight_cache.trim_registered_caches", lambda **_kw: 0)
    res = memory_guard.trim_memory_if_needed(force=True)
    assert res["triggered"] is True
    assert res["items_evicted"] == 4


def test_system_shadow_attribution_and_regime_endpoints(monkeypatch):
    """Verify /api/system/shadow-attribution and /api/system/regime return grounded payloads."""
    from fastapi.testclient import TestClient
    from analysis.regime_governor import classify_market_regime
    from web.api import app

    monkeypatch.setattr(
        "analysis.regime_governor.classify_market_regime",
        lambda **_kw: classify_market_regime(vix=14.2, nifty_chg_pct=0.9, adx_14=28.0),
    )

    client = TestClient(app)
    r_attr = client.get("/api/system/shadow-attribution")
    assert r_attr.status_code == 200
    d_attr = r_attr.json()
    assert d_attr["status"] == "AVAILABLE"
    assert "by_veto_gate_and_regime" in d_attr
    assert "over_vetoed_pairs" in d_attr

    r_reg = client.get("/api/system/regime")
    assert r_reg.status_code == 200
    d_reg = r_reg.json()
    assert d_reg["status"] == "AVAILABLE"
    assert "directional_regime" in d_reg
    assert len(d_reg["directional_posteriors"]) == 6


def test_neutral_trend_expansion_does_not_misclassify_as_reversal():
    """Verify ambiguous VIX=15.46 without divergence/RSI extreme stays aligned with TREND_EXPANSION."""
    from analysis.regime_governor import classify_market_regime

    reg = classify_market_regime(
        vix=15.46,
        nifty_spot=25000.0,
        orb_high=24900.0,
        orb_low=24800.0,
        nifty_chg_pct=0.25,
        ref_dt=datetime(2026, 12, 4, 11, 15, tzinfo=IST),
    )
    assert reg.regime == "TREND_EXPANSION"
    assert reg.directional_regime == "BULL_TREND"
    assert reg.adaptive_size_multiplier == 1.0

    # Strong rally on non-expiry low VIX must also stay BULL_TREND (never fat-tail VOL_SHOCK_EXPIRY)
    reg_rally = classify_market_regime(
        vix=15.39,
        nifty_spot=25200.0,
        orb_high=24900.0,
        orb_low=24800.0,
        nifty_chg_pct=1.40,
        ref_dt=datetime(2026, 12, 4, 11, 30, tzinfo=IST),
    )
    assert reg_rally.directional_regime == "BULL_TREND"


def test_shadow_candidate_auto_tags_directional_regime(tmp_path, monkeypatch):
    """Verify record_shadow_candidate populates directional_regime when caller omits it."""
    from analysis.regime_governor import classify_market_regime
    from engine.shadow_evaluator import ShadowCandidateEvaluator

    monkeypatch.setattr(
        "analysis.regime_governor.classify_market_regime",
        lambda **_kw: classify_market_regime(
            vix=14.2, adx_14=30.0, chop_14=38.0, nifty_chg_pct=0.9, rsi_14=64.0
        ),
    )
    ev = ShadowCandidateEvaluator(storage_path=tmp_path / "shadow_auto_tag.json")
    cand = ev.record_shadow_candidate(
        symbol="NIFTY",
        direction="BULLISH",
        alert_type="INDEX_CALL_SETUP",
        entry_level=100.0,
        stop_loss=85.0,
        target_level=130.0,
        suppressed_by_gate="META_CONFORMAL_ABSTAIN",
        feature_snapshot={},
        ref_dt=datetime(2026, 12, 4, 11, 15, tzinfo=IST),
    )
    assert cand.feature_snapshot.get("directional_regime") == "BULL_TREND"
    assert cand.feature_snapshot.get("market_regime") == "TREND_EXPANSION"


def test_banknifty_25dte_spread_widening_and_template_consistency(monkeypatch):
    """Ensure 25-DTE debit spreads widen past low-delta 1:0.7 traps and templates stay consistent."""
    from bot.alert_templates import render_auto_alert
    from engine.alert_model import AutoAlert
    from engine.defined_risk_spreads import _select_debit_spread_short_wing
    from engine.options_backtest import bs_delta
    from engine.options_hedging import build_defined_risk_hedge_plan

    monkeypatch.setattr("engine.defined_risk_spreads._lookup_chain_premium", lambda *a, **kw: None)

    # 1. 25 DTE BANKNIFTY ATM 63700 CE (~1380): must NOT lock onto 63900 CE (200pt, ~0.05 delta)
    sell_strike, sell_prem = _select_debit_spread_short_wing(
        sym="BANKNIFTY",
        spot=63790.0,
        dte=25,
        eff_iv=0.16,
        option_type="CE",
        buy_strike=63700.0,
        buy_prem=1380.0,
        step=100.0,
    )
    width = sell_strike - 63700.0
    net_debit = 1380.0 - sell_prem
    long_d = abs(float(bs_delta(63790.0, 63700.0, 25, 0.16, "CE")))
    short_d = abs(float(bs_delta(63790.0, sell_strike, 25, 0.16, "CE")))
    assert width >= 500.0
    assert (long_d - short_d) >= 0.14  # ~3x higher net delta than 200-pt trap (~0.05)
    assert net_debit < width * 0.85

    # 2. Explicit narrow 200pt 25-DTE spread flags poor R:R & low delta, avoids SPREAD_ONLY lock, accurate margin note
    hp = build_defined_risk_hedge_plan(
        symbol="BANKNIFTY",
        direction="BULLISH",
        spot=63790.0,
        strike=63700.0,
        opt_type="CE",
        opt_ltp=1380.0,
        expiry_date="2026-12-29",
        vix=15.0,  # normal/low IV selects DEBIT_SPREAD (BULL_CALL_SPREAD)
        spread_width=200.0,
        now_dt=datetime(2026, 12, 4, 10, 20, tzinfo=IST),
    )
    assert hp["is_poor_rr"] is True
    assert hp["preferred_vehicle"] != "SPREAD_ONLY"
    assert hp["debit_rr_warning"] is not None
    assert "SPAN margin reduction" not in hp["margin_benefit_note"]

    # 3. Alert renderer refuses DO NOT BUY NAKED on poor 1:0.7 hedged_spread and aligns [Risk: ₹2,040/lot]
    bad_hs_alert = AutoAlert(
        alert_id="aa-index-micro-scalp-banknifty-20261204",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="BANKNIFTY 63700 CE 1m Micro Breakout",
        summary="BANKNIFTY 63700 CE micro breakout.",
        ltp=1378.95,
        trigger_level=1381.8,
        stop_loss=1313.8,
        target_level=1517.8,
        strike=63700.0,
        option_type="CE",
        option_premium=1378.95,
        underlying_spot=63790.3,
        lot_size=30,
        preferred_vehicle="SPREAD_ONLY",
        actionable_plan={
            "action": "BUY CE",
            "instrument": "BANKNIFTY 63700 CE",
            "entry_range": "₹1,381.8 – ₹1,405.6",
            "trigger_level": 1381.8,
            "invalidation_stop": 1313.8,
            "target_1": 1517.8,
            "target_2": 1619.8,
            "runner_target": 1755.8,
            "risk_reward": "1:2.1",
            "lot_size": 30,
            "max_loss_rupees": 1955.0,
            "preferred_vehicle": "SPREAD_ONLY",
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "profit_rule": "Scale 35% at +1.15R -> compress risk; Book 40% at Target 1 -> Cost-BE; Book 25% at T2 [1 lot: trail SL to Cost-BE at +1.15R, exit at T1/T2].",
            "hedged_spread": {
                "strategy_name": "BULL_CALL_SPREAD",
                "lot_size": 30,
                "spot_price": 63790.3,
                "net_debit_per_unit": 120.0,
                "max_loss": 3600.0,
                "max_profit": 2400.0,
                "risk_reward_ratio": 0.67,
                "legs": [
                    {
                        "side": "BUY",
                        "strike": 63700.0,
                        "option_type": "CE",
                        "premium": 1379.0,
                        "dte": 25,
                    },
                    {
                        "side": "SELL",
                        "strike": 63900.0,
                        "option_type": "CE",
                        "premium": 1259.0,
                        "dte": 25,
                    },
                ],
                "thesis": "Moderately Bullish: Buy 63700 CE & Sell OTM 63900 CE.",
            },
        },
        metrics={
            "llm_critique": "Micro 1-min breakout above 1381.8 aligns with the VPOC_SPEEDWAY bullish bias and offers a >2:1 R:R on a tight structural base setup today."
        },
    )
    rendered = render_auto_alert(bad_hs_alert)
    assert "DO NOT BUY NAKED" not in rendered
    assert "HEDGED SPREAD MANDATED" not in rendered
    assert "Risk: ₹2,040/lot" in rendered
    assert "ILL-CONDITIONED SPREAD" in rendered
    assert "Net Delta" in rendered
    assert "SEBI Hedged Margin: ~70%" not in rendered
    assert "on a tight\n" not in rendered and not rendered.endswith("on a tight")


def test_events_nse_403_falls_back_to_bse_and_applies_negative_backoff(
    monkeypatch, tmp_path, caplog
):
    """Verify NSE 403 falls back to BSE Forthcoming Results without single_flight_cache warning spam."""
    from datetime import timedelta
    import logging
    from types import SimpleNamespace
    import httpx
    from market import events

    events.clear_events_cache()
    monkeypatch.setattr(events, "_events_persist_enabled", lambda: True)
    monkeypatch.setattr(
        events, "_event_cache_file", lambda kind, session_date=None: tmp_path / f"{kind}.json"
    )

    upcoming_str = (datetime.now(IST).date() + timedelta(days=2)).strftime("%d %b %Y")

    class _MockNse403Client:
        def get(self, url, timeout=8.0, **kwargs):
            return SimpleNamespace(
                status_code=403,
                raise_for_status=lambda: (_ for _ in ()).throw(RuntimeError("403 Forbidden")),
            )

    bse_calls = 0

    class _MockBseClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            nonlocal bse_calls
            bse_calls += 1
            return SimpleNamespace(
                status_code=200,
                text=(
                    "Security Code,Security Name,Company name,Result Date\n"
                    f"500325,RELIANCE,Reliance Industries Ltd,{upcoming_str}\n"
                ),
                raise_for_status=lambda: None,
            )

    monkeypatch.setattr(events, "get_nse_client", lambda: _MockNse403Client())
    monkeypatch.setattr(httpx, "Client", _MockBseClient)
    monkeypatch.setattr("market.http_pool.get_shared_client", lambda: _MockBseClient())

    caplog.set_level(logging.WARNING, logger="market.single_flight_cache")
    ev_list = events.get_earnings_calendar(symbols=["RELIANCE"], days=7)
    assert len(ev_list) == 1
    assert ev_list[0].symbol == "RELIANCE"
    assert ev_list[0].source_entity == "BSE"
    assert bse_calls == 1
    assert events._NEGATIVE_BACKOFF_UNTIL.get("nse_earnings", 0.0) > time.time()
    assert not caplog.records

    # Subsequent failure path (when both NSE and BSE fail) throttles cleanly without WARNING spam
    events.clear_events_cache()
    (tmp_path / "earnings.json").unlink(missing_ok=True)
    fail_calls = 0

    class _MockFailBseClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            nonlocal fail_calls
            fail_calls += 1
            raise RuntimeError("BSE offline")

    monkeypatch.setattr(httpx, "Client", _MockFailBseClient)
    monkeypatch.setattr("market.http_pool.get_shared_client", lambda: _MockFailBseClient())
    events.get_earnings_calendar(days=7)
    events.get_earnings_calendar(days=7)
    assert fail_calls == 1
    assert not caplog.records
    events.clear_events_cache()


def test_initial_balance_blocks_overextended_inverted_targets(monkeypatch):
    """Verify detect_initial_balance refuses or promotes when spot already passed 1.5x IB target."""
    from types import SimpleNamespace
    import pandas as pd
    from engine.detectors import initial_balance

    idx = pd.date_range("2026-12-04 09:15", periods=20, freq="5min")
    df_5m = pd.DataFrame(
        {
            "open": [100.0] * 20,
            "high": [105.0] * 12 + [112.0] * 8,
            "low": [99.0] * 12 + [101.0] * 8,
            "close": [102.0] * 12 + [111.0] * 8,
            "volume": [10000] * 20,
        },
        index=idx,
    )
    # IB High=105, IB Low=99, Range=6, Mid=102, ExtT1=108, ExtT2=111
    fake_ib = SimpleNamespace(
        ib_high=105.0,
        ib_low=99.0,
        ib_midpoint=102.0,
        ib_range_pts=6.0,
        extension_status="IBH_EXPANSION",
        day_archetype="TREND_DAY",
        extension_target_1=108.0,
        extension_target_2=111.0,
    )
    monkeypatch.setattr("engine.daily_levels.calculate_initial_balance", lambda *_a, **_kw: fake_ib)
    monkeypatch.setattr("market.options.get_options_chain", lambda *_a, **_kw: [])

    # 1. Spot=118 already beyond 3.0x TREND_DAY extension (105 + 2*6 = 117): must abort cleanly
    from datetime import datetime
    from config.constants import IST

    test_ref_dt = datetime(2026, 12, 4, 14, 0, tzinfo=IST)
    res_past_all = initial_balance.detect_initial_balance_setups(
        "BANKINDIA", df_5m=df_5m, spot=118.0, ref_time=test_ref_dt, ignore_time_gate=True
    )
    assert res_past_all == []

    # 2. Spot=108.5 already past ExtT1 (108) -> promotes cleanly to ExtT2 (111.0 > 108.5)
    res_mid = initial_balance.detect_initial_balance_setups(
        "BANKINDIA", df_5m=df_5m, spot=108.5, ref_time=test_ref_dt, ignore_time_gate=True
    )
    assert len(res_mid) == 1
    assert res_mid[0].target_level > res_mid[0].trigger_level


def test_tbt_silence_watchdog_exponential_backoff_and_depth_reset():
    """Verify TBT silence backoff escalates cleanly and resets on real L3 depth packets."""
    from types import SimpleNamespace
    from market.fyers_tbt_manager import FyersTbtManager

    mgr = FyersTbtManager()
    mgr.reset_for_testing()
    assert mgr._consecutive_silence_reconnects == 0

    mgr._consecutive_silence_reconnects = 2
    cooldown_2 = min(600.0, 90.0 * (2 ** min(mgr._consecutive_silence_reconnects, 3)))
    assert cooldown_2 == 360.0

    # Real L3 packet arrival resets consecutive silence reconnect counter cleanly
    fake_depth = SimpleNamespace(
        tbq=100,
        tsq=90,
        timestamp=int(time.time()),
        bidprice=[24500.0] + [0.0] * 49,
        askprice=[24501.0] + [0.0] * 49,
        bidqty=[50] + [0] * 49,
        askqty=[50] + [0] * 49,
        bidordn=[1] + [0] * 49,
        askordn=[1] + [0] * 49,
    )
    mgr._handle_depth_update("NSE:NIFTY26DECFUT", fake_depth)
    assert mgr._consecutive_silence_reconnects == 0
