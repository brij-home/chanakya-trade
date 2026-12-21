"""
Regression tests for the 2026-12-21 BANKNIFTY LEVEL_ARMED_TRIGGER RCA:
1. Index spot alerts must NOT be widened by the equity 0.60% -> 1.2% SL floor in record_stages.py.
2. Sub-noise index spot stops (< 0.15%) widen only to max(0.25% * ltp, 1.2 * atr_5m) and sync actionable_plan.
3. APEX_ARBITRATOR confidence boost obeys confidence_calibrator caps (UNCALIBRATED <3 pillars -> 84).
4. Live TBT obi_50 is preferred over stale/conflicting depth_book.obi(5) for order_book_depth_imbalance.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from engine.alert_model import AutoAlert
from engine.pipeline.record_stages import (
    cap_apex_confluence_confidence,
    capture_quant_snapshot_and_noise_floor,
)


def _make_banknifty_armed_alert(**overrides) -> AutoAlert:
    defaults = dict(
        alert_id="aa-level-armed-trigger-banknifty-cam-l4-bear-20261221",
        alert_type="LEVEL_ARMED_TRIGGER",
        stage="PRIMED",
        symbol="BANKNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="BANKNIFTY ARMED Pre-Breakout @ CAM_L4 ₹63,130.8",
        summary="Causal BEARISH level setup near CAM_L4 (dist=0.31 ATR).",
        ltp=63113.5,
        underlying_spot=63113.5,
        trigger_level=63130.84,
        stop_loss=63294.94,
        initial_stop_loss=63294.94,
        structural_spot_sl=63294.94,
        target_level=62769.82,
        no_chase_boundary=63105.39,
        confidence=76,
        created_at="2026-12-21 13:30:17 IST",
        is_live=True,
        environment="LIVE",
        metrics={
            "atr_5m": 48.96,
            "confluence_pillars": ["LOCATION", "TRIGGER"],
            "tbt_depth_audit": {"obi_50": -0.1732, "tbt_status": "LIVE"},
        },
    )
    defaults.update(overrides)
    return AutoAlert(**defaults)


def test_index_spot_sl_not_widened_to_equity_1_2_pct_floor() -> None:
    """0.29% BANKNIFTY structural SL (164 pts) must NOT be widened to 1.2% (757 pts)."""
    alert = _make_banknifty_armed_alert()
    with patch("market.indices.get_vix", return_value=13.71):
        capture_quant_snapshot_and_noise_floor(alert)

    assert alert.stop_loss == 63294.94
    assert alert.target_level == 62769.82
    assert alert.tactical_sl is None  # untouched — no recalibration ran


def test_sub_noise_index_spot_sl_uses_atr_floor_and_initializes_actionable_plan() -> None:
    """Sub-noise index stop (< 0.15%) widens to max(0.25% spot, 1.2 * atr_5m), never 1.2%."""
    alert = _make_banknifty_armed_alert(
        stop_loss=63140.0,  # ~26.5 pts = 0.04%
        target_level=63050.0,
        actionable_plan=None,
    )
    with patch("market.indices.get_vix", return_value=13.71):
        capture_quant_snapshot_and_noise_floor(alert)

    risk_pts = alert.stop_loss - alert.ltp
    risk_pct = (risk_pts / alert.ltp) * 100.0
    assert 0.24 <= risk_pct <= 0.30
    assert alert.target_level < alert.ltp
    assert isinstance(alert.actionable_plan, dict)
    assert alert.actionable_plan.get("target_1")
    assert alert.actionable_plan.get("target_2")
    assert alert.actionable_plan.get("target_3")
    assert alert.actionable_plan.get("stop_loss")


def test_equity_stock_sl_floor_preserved() -> None:
    """Non-index equity spot alerts still enforce the 0.60% -> 1.2% noise floor."""
    alert = AutoAlert(
        alert_id="aa-squeeze-breakout-reliance-20261221",
        alert_type="SQUEEZE_BREAKOUT",
        stage="PRIMED",
        symbol="RELIANCE",
        exchange="NSE",
        segment="EQUITY",
        direction="BULLISH",
        headline="RELIANCE breakout",
        summary="Test equity alert",
        ltp=1500.0,
        trigger_level=1500.0,
        stop_loss=1497.0,  # 0.20% < 0.60%
        target_level=1530.0,
        confidence=78,
        created_at="2026-12-21 13:30:17 IST",
    )
    with patch("market.indices.get_vix", return_value=13.71):
        capture_quant_snapshot_and_noise_floor(alert)

    assert alert.stop_loss == round(1500.0 * 0.988, 1)


def test_cap_apex_confluence_confidence_respects_uncalibrated_pillar_cap() -> None:
    """Uncalibrated <3-pillar detectors cannot be boosted past 84 by APEX_ARBITRATOR."""
    alert = _make_banknifty_armed_alert(confidence=76)
    fake_dm = SimpleNamespace(status="UNCALIBRATED")
    with patch(
        "engine.detector_circuit_breaker.detector_circuit_breaker.get_metrics",
        return_value=fake_dm,
    ):
        assert cap_apex_confluence_confidence(alert, 92) == 84
        assert cap_apex_confluence_confidence(alert, 98) == 84

    # 3+ pillars may exceed 84
    alert_3p = _make_banknifty_armed_alert(
        confidence=76,
        metrics={"confluence_pillars": ["LOCATION", "TRIGGER", "FLOW"]},
    )
    with patch(
        "engine.detector_circuit_breaker.detector_circuit_breaker.get_metrics",
        return_value=fake_dm,
    ):
        assert cap_apex_confluence_confidence(alert_3p, 92) == 92

    # HALTED/PROBATION hard caps respected
    with patch(
        "engine.detector_circuit_breaker.detector_circuit_breaker.get_metrics",
        return_value=SimpleNamespace(status="PROBATION"),
    ):
        assert cap_apex_confluence_confidence(alert_3p, 92) == 74
    with patch(
        "engine.detector_circuit_breaker.detector_circuit_breaker.get_metrics",
        return_value=SimpleNamespace(status="HALTED"),
    ):
        assert cap_apex_confluence_confidence(alert_3p, 92) == 40


def test_alert_model_prefers_live_tbt_obi50_over_obi5() -> None:
    """When live TBT obi_50 is present, order_book_depth_imbalance must use it instead of obi_5."""
    alert = _make_banknifty_armed_alert(
        order_book_depth_imbalance=None,
        metrics={
            "obi_5": 0.2308,
            "tbt_depth_audit": {"obi_50": -0.1732, "tbt_status": "LIVE"},
        },
    )
    assert alert.order_book_depth_imbalance == -0.1732


def test_populate_position_sizing_does_not_treat_uncontracted_nfo_spot_as_option() -> None:
    """Uncontracted NFO spot alert stays UNAVAILABLE_EXACT_CONTRACT and never gets option sizing."""
    from engine.pipeline.record_stages import populate_position_sizing_and_no_chase

    alert = _make_banknifty_armed_alert(
        contract_symbol=None,
        strike=None,
        option_type=None,
        actionable_plan={},
    )
    populate_position_sizing_and_no_chase(alert, clean_target="BANKNIFTY")
    assert alert.actionable_plan.get("sizing_status") == "UNAVAILABLE_EXACT_CONTRACT"
    assert alert.actionable_plan.get("lot_size") == 0
    assert alert.actionable_plan.get("recommended_lots") == 0
