"""
tests/test_bundles_abc_fixes.py
───────────────────────────────
Regression tests for Bundles A, B, and C (24 Dec 2026):
  - alert_evaluator missing-RVOL stagnation check no longer raises TypeError
  - alert_evaluator preserves non-0DTE intact structures from blind 45m/60m scratches
  - setup_tier="A+" wired end-to-end through risk_gate and orders_api RiskPreflightRequest
  - option_resolver / dynamic_risk / greeks_manager honor Jan 2027 SENSEX 20->25 lot size
  - cusum_watchdog tick-normalizes <₹15 penny-wing slippage while flagging real bad fills
  - spread_tco_gate enforces MIN_SPREAD_LONG_WING_PREMIUM (blocks ₹0.10-₹1.95 dust wings)
  - alpha.meta_model.is_sleeve_meta_qualified bypasses ML resizing on negative causal-BSS sleeves
  - alpha.vrp.recommend_vrp_vehicle routes cleanly and fails closed on missing VRP
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

from alpha.meta_model import LGBMPurgedMetaArtifact, is_sleeve_meta_qualified
from alpha.vrp import recommend_vrp_vehicle
from config.constants import IST
from engine.alert_evaluator import evaluate_alert_invalidation
from engine.alert_model import AutoAlert
from engine.cusum_watchdog import CusumWatchdog, STREAM_EXECUTION_SLIPPAGE_DRAG
from engine.dynamic_risk import resolve_segment_profile
from engine.risk_gate import compute_allowed_actions
from engine.spread_tco_gate import evaluate_credit_spread_tco_gate
from web.routers.orders_api import RiskPreflightRequest


def test_alert_evaluator_missing_rvol_no_crash_and_preserves_non_0dte_intact(monkeypatch):
    # Pin clock to 14:00 IST (active afternoon session) so Section 0b cutoff doesn't mask Section 0c
    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 24, 14, 0, 0, tzinfo=tz or IST)

    monkeypatch.setattr("engine.alert_evaluator.datetime", _FrozenDT)
    monkeypatch.setattr("engine.synthetic_sl.extract_dte", lambda _a: 4)
    created = "2026-12-24 12:55:00 IST"  # 65m prior to 14:00 IST
    alert = AutoAlert(
        alert_id="aa-stag-non0dte-test",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        contract_symbol="NSE:NIFTY27JAN25500CE",
        exchange="NFO",
        segment="FNO_INDEX",
        option_type="CE",
        direction="BULLISH",
        headline="NIFTY CE",
        summary="Test",
        ltp=98.0,
        option_premium=98.0,
        initial_entry_premium=100.0,
        trigger_level=100.0,
        stop_loss=80.0,
        target_level=140.0,
        created_at=created,
        triggered_at=created,
        metrics={},  # rvol intentionally absent (None)
        is_live=False,
        environment="TEST",
    )
    alert._force_test_expiry = True  # exercise stagnation path inside pytest
    # Missing RVOL on an INTRADAY option must NOT raise TypeError (exits cleanly via stagnation)
    res_intraday_none = evaluate_alert_invalidation(alert, current_ltp=98.0)
    assert isinstance(res_intraday_none, str) and "Velocity Stagnation" in res_intraday_none

    # Intact non-0DTE SWING option (or healthy-volume rvol>=1.15) at 65m is preserved
    alert.time_horizon = "SWING"
    assert evaluate_alert_invalidation(alert, current_ltp=98.0) is None
    alert.time_horizon = "INTRADAY"
    alert.metrics = {"rvol": 1.25}
    assert evaluate_alert_invalidation(alert, current_ltp=98.0) is None

    # 0DTE option with missing rvol also must NOT raise TypeError (triggers stagnation cleanly)
    alert.metrics = {}
    monkeypatch.setattr("engine.synthetic_sl.extract_dte", lambda _a: 0)
    res_0dte = evaluate_alert_invalidation(alert, current_ltp=98.0)
    assert isinstance(res_0dte, str) and "Velocity Stagnation" in res_0dte


def test_a_plus_setup_tier_wired_in_risk_gate_and_orders_api(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    monkeypatch.setenv("MAX_DAILY_TRADES", "1")
    req = RiskPreflightRequest(
        symbol="NIFTY", action="BUY", quantity=65, price=100.0, setup_tier="A+"
    )
    assert req.setup_tier == "A+"

    from engine.risk_limits import RiskLimits

    rl = RiskLimits()
    monkeypatch.setattr(rl, "_trades_today", lambda account_id=None, mode=None: 5)
    monkeypatch.setattr("engine.risk_gate._get_risk_limits", lambda: rl)

    normal = compute_allowed_actions("NIFTY", capital=200000.0, advisory_mode=True)
    assert "MAX_DAILY_TRADES" in normal.flags

    a_plus = compute_allowed_actions("NIFTY", capital=200000.0, advisory_mode=True, setup_tier="A+")
    assert "MAX_DAILY_TRADES" not in a_plus.flags


def test_jan_2027_sensex_lot_size_effective_dated():
    _, lot_dec, _ = resolve_segment_profile("SENSEX", expiry_date="2026-12-31")
    _, lot_jan, _ = resolve_segment_profile("SENSEX", expiry_date="2027-01-07")
    assert lot_dec == 20
    assert lot_jan == 25

    from engine.option_resolver import resolve_option_contract

    fake_ce = SimpleNamespace(
        symbol="BSE:SENSEX27JAN84000CE",
        strike=84000.0,
        option_type="CE",
        expiry="2027-01-07",
        last_price=500.0,
        ltp=500.0,
        bid=498.0,
        ask=502.0,
        iv=14.0,
        delta=0.50,
        gamma=0.001,
        theta=-25.0,
        vega=40.0,
        oi=50000,
        volume=100000,
    )
    plan = resolve_option_contract(
        "SENSEX",
        84000.0,
        "BULLISH",
        underlying_sl=83600.0,
        underlying_target=84800.0,
        india_vix=14.0,
        contracts_override=[fake_ce],
        expiry_date="2027-01-07",
    )
    assert plan is not None
    assert plan.lot_size == 25


def test_spread_tco_gate_blocks_dust_wings_and_allows_healthy_wings():
    ok_dust, reason_dust, _, _ = evaluate_credit_spread_tco_gate(
        [(0.15, 20, "BUY"), (25.0, 20, "SELL")],
        gross_credit_inr=500.0,
        exchange="BFO",
        trade_date=date(2026, 12, 24),
        min_ratio=1.0,
    )
    assert ok_dust is False
    assert reason_dust is not None and reason_dust.startswith("LONG_WING_BELOW_FLOOR:")

    ok_good, reason_good, _, _ = evaluate_credit_spread_tco_gate(
        [(4.5, 65, "BUY"), (25.0, 65, "SELL")],
        gross_credit_inr=1332.5,
        exchange="NFO",
        trade_date=date(2026, 12, 24),
        min_ratio=1.0,
    )
    assert ok_good is True
    assert reason_good is None


def test_cusum_tick_normalizes_low_premium_option_slippage(tmp_path: Path, monkeypatch):
    wd = CusumWatchdog(persist_path=tmp_path / "cusum.json", auto_persist=False)
    row_tick = {
        "tco_id": "t1",
        "symbol": "NSE:NIFTY26D2225600CE",
        "segment": "OPTIONS",
        "mode": "PAPER",
        "routing_mode": "L2_SHADOW_SPREAD_EXIT:SL_HIT",
        "sleeve_group": "GG4_INDEX",
        "arrival_price": 3.30,
        "quantity": 195,
        "slippage_inr": 0.05 * 195,
    }
    row_bad = {
        "tco_id": "t2",
        "symbol": "NSE:NIFTY26D2225600CE",
        "segment": "OPTIONS",
        "mode": "PAPER",
        "routing_mode": "L2_SHADOW_SPREAD_EXIT:SL_HIT",
        "sleeve_group": "GG4_INDEX",
        "arrival_price": 3.30,
        "quantity": 195,
        "slippage_inr": 1.00 * 195,
    }
    monkeypatch.setattr(
        "engine.order_lifecycle.summarize_execution_tco",
        lambda limit=200: {"records": [row_tick]},
    )
    assert wd.ingest_execution_tco_logs() == 1
    assert wd._states[("GG4_INDEX", STREAM_EXECUTION_SLIPPAGE_DRAG)].last_value == 0.0

    monkeypatch.setattr(
        "engine.order_lifecycle.summarize_execution_tco",
        lambda limit=200: {"records": [row_bad]},
    )
    assert wd.ingest_execution_tco_logs() == 1
    assert wd._states[("GG4_INDEX", STREAM_EXECUTION_SLIPPAGE_DRAG)].last_value > 100.0


def test_per_sleeve_meta_skill_gate_and_vrp_vehicle_routing():
    art = LGBMPurgedMetaArtifact(
        status="CALIBRATED",
        sample_count=355,
        win_count=195,
        loss_count=160,
        avg_win_r=1.38,
        avg_loss_r=-1.27,
        oos_folds_evaluated=5,
        oos_brier_lgbm=0.2528,
        oos_brier_baseline=0.2545,
        beats_baseline=True,
        sleeve_calibration={
            "S1_0DTE_BO_EMA": {"brier_skill_score_causal": 0.0446},
            "S2_PM_PB_CR": {"brier_skill_score_causal": 0.0076},
            "S3_0DTE_GEX_FLY": {"brier_skill_score_causal": -0.0029},
            "S4_0DTE_CONDOR_COMB": {"brier_skill_score_causal": -0.0285},
        },
    )
    ok_s1, _ = is_sleeve_meta_qualified(art, "S1_0DTE_BO_EMA")
    ok_s3, why_s3 = is_sleeve_meta_qualified(art, "S3_0DTE_GEX_FLY")
    ok_s4, _ = is_sleeve_meta_qualified(art, "S4_0DTE_CONDOR_COMB")
    assert ok_s1 is True
    assert ok_s3 is False and "bypass ML resizing" in why_s3
    assert ok_s4 is False

    assert recommend_vrp_vehicle(None)["bias"] == "UNAVAILABLE"
    assert recommend_vrp_vehicle(1.23)["bias"] == "CREDIT_OR_FLY_FAVORED"
    assert recommend_vrp_vehicle(-0.67)["bias"] == "DEBIT_OR_CONVEX_FAVORED"
    assert recommend_vrp_vehicle(-0.05)["bias"] == "NEUTRAL_BALANCED"
    assert recommend_vrp_vehicle(1.88, is_monthly_only=True)["limit_only_required"] is True


def test_score_sleeve_bypasses_ml_resizing_for_negative_causal_bss():
    from alpha.meta_model import score_sleeve_with_lgbm

    art = LGBMPurgedMetaArtifact(
        status="CALIBRATED",
        sample_count=355,
        win_count=195,
        loss_count=160,
        avg_win_r=1.38,
        avg_loss_r=-1.27,
        oos_folds_evaluated=5,
        oos_brier_lgbm=0.2528,
        oos_brier_baseline=0.2545,
        beats_baseline=True,
        sleeve_calibration={"S4_0DTE_CONDOR_COMB": {"brier_skill_score_causal": -0.0285}},
    )
    # Attach non-None dummy model sentinel so it passes UNCALIBRATED check into sleeve gate
    art._model = object()
    res = score_sleeve_with_lgbm(
        {"sleeve": "S4_0DTE_CONDOR_COMB"},
        artifact=art,
        budget_lots=3,
    )
    # Artifact with oos_brier_lgbm=0.2528 (>0.25 coin flip) fails skill qualification closed
    assert res.status == "UNQUALIFIED_NO_EDGE"
    assert res.recommended_lots == 0
    assert res.abstain_recommended is True
    assert "ML_RESIZING_BLOCKED_NO_SKILL" in res.reason


def test_router_tightens_entry_chase_cap_and_keeps_emergency_wide(monkeypatch):
    from engine.oms_core import router as oms_router

    captured: list[float] = []

    def _fake_chase(**kwargs):
        captured.append(float(kwargs["max_slippage_bps"]))
        return SimpleNamespace(
            initial_limit_price=100.0,
            final_limit_price=100.0,
            mpp_cap_price=100.2,
            steps_used=1,
            status="FILLED",
            order_ids=["O1"],
            filled_qty=65,
            avg_fill_price=100.0,
            reason="OK",
        )

    monkeypatch.setattr("engine.smart_order_router.execute_marketable_limit_chase", _fake_chase)
    fake_broker = SimpleNamespace(
        place_order=lambda req: SimpleNamespace(order_id="O1", filled_quantity=65)
    )

    oms_router._execute_via_marketable_limit_chase(
        broker_obj=fake_broker,
        symbol="NIFTY",
        exchange="NFO",
        side="BUY",
        product="MIS",
        quantity=65,
        ltp=100.0,
    )
    oms_router._execute_via_marketable_limit_chase(
        broker_obj=fake_broker,
        symbol="NIFTY",
        exchange="NFO",
        side="SELL",
        product="MIS",
        quantity=65,
        ltp=100.0,
        is_emergency_exit=True,
    )
    assert captured == [20.0, 35.0]


def test_telegram_gate_whitelists_symmetric_reversal_and_pullback_winners():
    from pathlib import Path as _P

    src = _P("engine/pipeline/telegram_gate.py").read_text(encoding="utf-8")
    for token in (
        '"INSTITUTIONAL_BOTTOM_REVERSAL"',
        '"INSTITUTIONAL_TOP_REVERSAL"',
        '"VWAP_PULLBACK"',
        '"GAME_THEORY_TRAP_FADE"',
    ):
        assert src.count(token) >= 2, f"Expected {token} in both early-warn & apex whitelists"
