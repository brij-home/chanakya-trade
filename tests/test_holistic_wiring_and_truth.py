"""Regression tests for data truth, wiring completeness, synthetic isolation, and BE-trail replay."""

from __future__ import annotations

from datetime import datetime
from unittest import mock

import numpy as np
import pandas as pd

from analysis.delivery_accumulation import compute_cfai
from analysis.institutional_catalysts import get_institutional_catalysts
from config.constants import IST
from engine.alert_model import AutoAlert
from engine.alert_outcomes import (
    calculate_terminal_forward_outcome,
    record_terminal_forward_outcome,
)
from engine.auto_alert_engine import AutoAlertEngine
from engine.detector_tournament import get_tournament_governance_status
from engine.meta_labeler import StageTelemetryStore
from engine.options_replay import evaluate_triple_barrier_outcomes
from engine.pipeline.gate_evaluator import evaluate_unified_candidate_gates


def test_delivery_accumulation_returns_unavailable_without_synthetic_defaults():
    rep = compute_cfai("UNKNOWNXYZ", df=None, ltp=None)
    assert rep.data_status == "UNAVAILABLE"
    assert rep.verdict == "UNAVAILABLE"
    assert rep.accumulation_score == 0
    assert rep.ltp == 0.0
    assert rep.estimated_total_shares == 0
    assert rep.current_delivery_pct == 0.0


def test_institutional_catalysts_unlisted_returns_unrated_and_unavailable():
    rep_none = get_institutional_catalysts("UNKNOWNXYZ")
    assert rep_none.data_status == "UNAVAILABLE"
    assert rep_none.credit_rating is None
    assert rep_none.credit_status == "UNRATED"
    assert rep_none.de_pledging_status == "UNAVAILABLE"
    assert rep_none.institutional_footprint == "UNAVAILABLE"
    assert rep_none.catalyst_score == 0

    rep_partial = get_institutional_catalysts(
        "UNKNOWNXYZ", promoter_holding=62.0, institutional_holding=28.0, pledged_pct=0.0
    )
    assert rep_partial.data_status == "AVAILABLE"
    assert rep_partial.credit_rating is None
    assert rep_partial.credit_status == "UNRATED"
    assert rep_partial.de_pledging_status == "ZERO_PLEDGE_CLEAN"


def test_record_terminal_forward_outcome_skips_synthetic_and_writes_stage_telemetry(tmp_path):
    tel_file = tmp_path / "stage_tel.jsonl"
    tel_store = StageTelemetryStore(path=tel_file)

    alert = AutoAlert(
        alert_id="aa-options_momentum-nifty-25000ce-20261128",
        alert_type="OPTIONS_MOMENTUM",
        stage="INVALIDATED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY 25000 CE",
        summary="Test",
        ltp=80.0,
        trigger_level=100.0,
        initial_entry_premium=100.0,
        stop_loss=80.0,
        initial_stop_loss=80.0,
        target_level=150.0,
        strike=25000.0,
        option_type="CE",
        contract_symbol="NSE:NIFTY26NOV25000CE",
        triggered_at="2026-11-28 10:15:00 IST",
        is_live=True,
        environment="LIVE",
        created_at="2026-11-28 10:15:00 IST",
        details={
            "feature_bus": {
                "status": "AVAILABLE",
                "vwap_slope_atr": 0.08,
                "ema20_slope_atr": 0.14,
                "move_3b_atr": 1.1,
                "normalized_roc": 0.9,
            }
        },
    )
    out = calculate_terminal_forward_outcome(alert, exit_price=80.0)
    assert out is not None and out.realized_r == -1.0

    # Synthetic proxy tick provenance must be ignored cleanly
    alert._last_price_provenance = "SYNTHETIC_BS_PROXY"
    with mock.patch("engine.detector_circuit_breaker.detector_circuit_breaker") as mock_cb:
        with mock.patch("engine.meta_labeler.stage_telemetry_store", tel_store):
            record_terminal_forward_outcome(alert, out, event="SL_HIT")
            mock_cb.record_outcome.assert_not_called()
            assert tel_store.summary()["total_events"] == 0

    # Real quote provenance records both circuit breaker outcome and stage telemetry
    alert._last_price_provenance = "REAL"
    with mock.patch("engine.detector_circuit_breaker.detector_circuit_breaker") as mock_cb:
        with mock.patch("engine.meta_labeler.stage_telemetry_store", tel_store):
            record_terminal_forward_outcome(alert, out, event="SL_HIT")
            mock_cb.record_outcome.assert_called_once()
            summary = tel_store.summary()
            assert summary["total_events"] == 1
            assert summary["forward_path_observations"] == 1


def test_check_and_alert_invalidation_ignores_synthetic_bs_quotes():
    engine = AutoAlertEngine()
    contract_sym = "NSE:NIFTY26DEC25000CE"
    alert = AutoAlert(
        alert_id="aa-index_call_setup-nifty-synth-20261128",
        alert_type="INDEX_CALL_SETUP",
        stage="TRIGGERED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY 25000 CE",
        summary="Test",
        ltp=120.0,
        trigger_level=120.0,
        stop_loss=90.0,
        initial_stop_loss=90.0,
        target_level=190.0,
        strike=25000.0,
        option_type="CE",
        contract_symbol=contract_sym,
        triggered_at=datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        is_live=True,
        environment="LIVE",
        created_at=datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
    )
    engine._alerts.append(alert)
    engine._synthetic_quote_symbols = {contract_sym, "NIFTY26DEC25000CE"}

    inv = engine.check_and_alert_invalidations(
        quotes_map={contract_sym: 50.0}  # Below stop_loss=90.0, but marked synthetic!
    )
    assert inv == []
    assert alert.is_invalidated is False
    assert getattr(alert, "_last_price_provenance", None) == "SYNTHETIC_BS_PROXY"


def test_options_replay_breakeven_trail_locks_gain_symmetrically():
    idx = pd.date_range("2026-11-27 09:15", periods=10, freq="5min")
    # Bar 0 entry=100, risk=10 -> TP=120, SL=90. Bar 1 hits +1.3R (locks BE+0.2R=102), Bar 2 drops to 89
    df_bull = pd.DataFrame(
        {
            "open": [100.0, 102.0, 108.0, 95.0, 94.0, 93.0, 93.0, 93.0, 93.0, 93.0],
            "high": [101.0, 113.0, 109.0, 96.0, 95.0, 94.0, 94.0, 94.0, 94.0, 94.0],
            "low": [99.0, 101.5, 89.0, 89.0, 89.0, 89.0, 89.0, 89.0, 89.0, 89.0],
            "close": [100.0, 110.0, 90.0, 90.0, 90.0, 90.0, 90.0, 90.0, 90.0, 90.0],
        },
        index=idx,
    )
    risk_s = pd.Series(np.full(10, 10.0), index=idx)

    no_be = evaluate_triple_barrier_outcomes(
        df_bull, [0], direction="BULLISH", horizon_bars=8, risk_series=risk_s, slippage_bps=0.0
    )
    with_be = evaluate_triple_barrier_outcomes(
        df_bull,
        [0],
        direction="BULLISH",
        horizon_bars=8,
        risk_series=risk_s,
        slippage_bps=0.0,
        breakeven_trigger_r=1.0,
        trail_lock_r=0.20,
    )
    assert no_be["outcomes"][0]["barrier"] == "SL_HIT"
    assert with_be["outcomes"][0]["barrier"] == "BE_TRAIL_HIT"
    assert with_be["outcomes"][0]["net_r"] > no_be["outcomes"][0]["net_r"]

    # Symmetrical BEARISH check
    df_bear = pd.DataFrame(
        {
            "open": [100.0, 98.0, 92.0, 105.0, 106.0, 106.0, 106.0, 106.0, 106.0, 106.0],
            "high": [101.0, 98.5, 111.0, 111.0, 111.0, 111.0, 111.0, 111.0, 111.0, 111.0],
            "low": [99.0, 87.0, 91.0, 103.0, 103.0, 103.0, 103.0, 103.0, 103.0, 103.0],
            "close": [100.0, 90.0, 110.0, 110.0, 110.0, 110.0, 110.0, 110.0, 110.0, 110.0],
        },
        index=idx,
    )
    bear_no_be = evaluate_triple_barrier_outcomes(
        df_bear, [0], direction="BEARISH", horizon_bars=8, risk_series=risk_s, slippage_bps=0.0
    )
    bear_with_be = evaluate_triple_barrier_outcomes(
        df_bear,
        [0],
        direction="BEARISH",
        horizon_bars=8,
        risk_series=risk_s,
        slippage_bps=0.0,
        breakeven_trigger_r=1.0,
        trail_lock_r=0.20,
    )
    assert bear_no_be["outcomes"][0]["barrier"] == "SL_HIT"
    assert bear_with_be["outcomes"][0]["barrier"] == "BE_TRAIL_HIT"
    assert bear_with_be["outcomes"][0]["net_r"] > bear_no_be["outcomes"][0]["net_r"]


def test_unified_gate_evaluator_includes_tournament_governance():
    fake_rep = {
        "detectors": {
            "ORB_BREAKOUT": {
                "status": "CALIBRATED",
                "governance": "SHADOW_QUARANTINE",
                "trades": 120,
                "win_rate_pct": 31.0,
                "net_expectancy_r": -0.22,
            }
        }
    }
    gov = get_tournament_governance_status("ORB_BREAKOUT", report=fake_rep)
    assert gov["governance"] == "SHADOW_QUARANTINE"
    assert gov["trades"] == 120

    alert = AutoAlert(
        alert_id="aa-orb-nifty-gov-20261128",
        alert_type="ORB_BREAKOUT",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NSE",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY ORB",
        summary="Test",
        ltp=25100.0,
        trigger_level=25100.0,
        stop_loss=25040.0,
        target_level=25280.0,
        confidence=84,
        is_live=True,
        environment="LIVE",
        metrics={"rvol": 2.0, "signals": ["ORB_BREAKOUT"]},
    )
    with mock.patch("engine.detector_tournament.load_tournament_report", return_value=fake_rep):
        res = evaluate_unified_candidate_gates(alert)
    assert res.tournament_governance == "SHADOW_QUARANTINE"
    assert res.to_dict()["tournament_governance"] == "SHADOW_QUARANTINE"


def _make_trend_candles_25(direction: str = "BULLISH", base: float = 24500.0) -> pd.DataFrame:
    """Builds 25 clean 5m candles starting 09:15 IST for detector gate tests."""
    start = datetime(2026, 9, 17, 9, 15, tzinfo=IST)
    rows = []
    for i in range(25):
        if i < 3:
            # First 15m ORB box: high=base+40, low=base-40
            h, l, c = base + 40.0, base - 40.0, base + (5.0 if direction == "BULLISH" else -5.0)
            o = base
        elif direction == "BULLISH":
            o = base + i * 2.0
            c = base + (i + 1) * 3.0
            h = c + 5.0
            l = o - 4.0
        else:
            o = base - i * 2.0
            c = base - (i + 1) * 3.0
            h = o + 4.0
            l = c - 5.0
        rows.append(
            {
                "timestamp": start + pd.Timedelta(minutes=5 * i),
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 10000 + (35000 if i == 24 else i * 500),
            }
        )
    return pd.DataFrame(rows).set_index("timestamp")


def test_defined_risk_neutral_fails_closed_without_real_vix_and_vetoes_squeeze():
    from engine.detection_context import DetectionContext
    from engine.detectors.defined_risk_neutral import detect_defined_risk_neutral

    candles = pd.DataFrame(
        [
            {
                "open": 24500.0 + (10 if i % 2 == 0 else -10),
                "high": 24520.0,
                "low": 24480.0,
                "close": 24500.0 + (-10 if i % 2 == 0 else 10),
                "volume": 5000,
            }
            for i in range(35)
        ]
    )
    chain = [
        {"option_type": "PE", "strike": 24300, "oi": 500000},
        {"option_type": "CE", "strike": 24700, "oi": 600000},
    ]

    for bad_vix in (None, 0.0, -1.0):
        ctx_missing_vix = DetectionContext(
            symbol="NIFTY",
            canonical_symbol="NIFTY",
            exchange="NSE",
            segment="FNO_INDEX",
            ltp=24500.0,
            prev_close=24495.0,
            vix=bad_vix,
            candles_15m=candles,
            option_chain=chain,
        )
        assert detect_defined_risk_neutral(ctx_missing_vix) is None

    ctx_valid = DetectionContext(
        symbol="NIFTY",
        canonical_symbol="NIFTY",
        exchange="NSE",
        segment="FNO_INDEX",
        ltp=24500.0,
        prev_close=24495.0,
        vix=13.0,
        candles_15m=candles,
        option_chain=chain,
    )

    squeeze_coil_feats = {
        "symbol": "NIFTY",
        "status": "AVAILABLE",
        "ema20_slope_atr": 0.12,
        "kc_squeeze_on": True,
        "bb_width_slope_pct": 0.05,
        "normalized_roc": 0.4,
    }
    with mock.patch("engine.feature_bus.compute_shared_features", return_value=squeeze_coil_feats):
        assert detect_defined_risk_neutral(ctx_valid) is None

    expansion_burst_feats = {
        "symbol": "NIFTY",
        "status": "AVAILABLE",
        "ema20_slope_atr": -0.05,
        "kc_squeeze_on": False,
        "bb_width_slope_pct": 0.35,
        "normalized_roc": -1.5,
    }
    with mock.patch(
        "engine.feature_bus.compute_shared_features", return_value=expansion_burst_feats
    ):
        assert detect_defined_risk_neutral(ctx_valid) is None


def test_orb_midday_chop_flat_slope_and_counter_slope_guards():
    from engine.detectors.orb import detect_opening_range_breakout

    bull_df = _make_trend_candles_25("BULLISH", base=6000.0)
    bear_df = _make_trend_candles_25("BEARISH", base=6000.0)
    morning_dt = datetime(2026, 9, 17, 9, 45, tzinfo=IST)
    midday_dt = datetime(2026, 9, 17, 12, 30, tzinfo=IST)

    # 1. Midday high CHOP (>= 61.8) suppresses ORB
    with (
        mock.patch(
            "engine.feature_bus.compute_shared_features",
            return_value={
                "symbol": "TRENT",
                "status": "AVAILABLE",
                "chop_14": 65.4,
                "ema20_slope_atr": 0.18,
                "normalized_roc": 1.2,
            },
        ),
        mock.patch("engine.position_sizer.get_lot_size", return_value=1),
    ):
        assert (
            detect_opening_range_breakout(
                symbol="TRENT",
                df=bull_df,
                ltp=6055.0,
                vwap=6010.0,
                rvol=2.6,
                ref_time=midday_dt,
            )
            is None
        )

    # 2. Midday flat EMA20 slope (< 0.04 ATR/bar) suppresses ORB even with CHOP < 61.8
    with (
        mock.patch(
            "engine.feature_bus.compute_shared_features",
            return_value={
                "symbol": "TRENT",
                "status": "AVAILABLE",
                "chop_14": 48.0,
                "ema20_slope_atr": 0.02,
                "normalized_roc": 0.2,
            },
        ),
        mock.patch("engine.position_sizer.get_lot_size", return_value=1),
    ):
        assert (
            detect_opening_range_breakout(
                symbol="TRENT",
                df=bull_df,
                ltp=6055.0,
                vwap=6010.0,
                rvol=2.6,
                ref_time=midday_dt,
            )
            is None
        )

    # 3. Symmetric counter-slope fakeout rejection (bullish & bearish)
    with (
        mock.patch(
            "engine.feature_bus.compute_shared_features",
            return_value={
                "symbol": "TRENT",
                "status": "AVAILABLE",
                "chop_14": 45.0,
                "ema20_slope_atr": -0.22,
                "normalized_roc": -1.1,
            },
        ),
        mock.patch("engine.position_sizer.get_lot_size", return_value=1),
    ):
        assert (
            detect_opening_range_breakout(
                symbol="TRENT",
                df=bull_df,
                ltp=6055.0,
                vwap=6010.0,
                rvol=2.0,
                ref_time=morning_dt,
            )
            is None
        )

    with (
        mock.patch(
            "engine.feature_bus.compute_shared_features",
            return_value={
                "symbol": "TRENT",
                "status": "AVAILABLE",
                "chop_14": 45.0,
                "ema20_slope_atr": 0.22,
                "normalized_roc": 1.1,
            },
        ),
        mock.patch("engine.position_sizer.get_lot_size", return_value=1),
    ):
        assert (
            detect_opening_range_breakout(
                symbol="TRENT",
                df=bear_df,
                ltp=5945.0,
                vwap=5990.0,
                rvol=2.0,
                ref_time=morning_dt,
            )
            is None
        )

    # 4. Aligned morning bullish breakout populates FeatureBus & CHOP telemetry
    with (
        mock.patch(
            "engine.feature_bus.compute_shared_features",
            return_value={
                "symbol": "TRENT",
                "status": "AVAILABLE",
                "chop_14": 42.5,
                "ema20_slope_atr": 0.19,
                "normalized_roc": 1.4,
            },
        ),
        mock.patch("engine.position_sizer.get_lot_size", return_value=1),
    ):
        ok = detect_opening_range_breakout(
            symbol="TRENT",
            df=bull_df,
            ltp=6055.0,
            vwap=6010.0,
            rvol=2.0,
            ref_time=morning_dt,
        )
        assert ok is not None
        assert ok.metrics["chop_14"] == 42.5
        assert ok.metrics["ema20_slope_atr"] == 0.19
        assert ok.metrics["normalized_roc"] == 1.4


def test_squeeze_breakout_midday_chop_and_counter_slope_guards(monkeypatch):
    from engine.detectors import squeeze_breakout as sq_mod

    bull_df = _make_trend_candles_25("BULLISH", base=1000.0)
    bear_df = _make_trend_candles_25("BEARISH", base=1000.0)
    pivot_hi = float(bull_df["high"].iloc[:-1].max())
    pivot_lo = float(bear_df["low"].iloc[:-1].min())

    # 1. Simulate non-test midday session to verify CHOP >= 61.8 gate
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.setenv("DEPLOY_MODE", "prod")

    class _FakeMiddayDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 9, 17, 12, 30, tzinfo=tz or IST)

    with (
        mock.patch.object(sq_mod, "datetime", _FakeMiddayDatetime),
        mock.patch(
            "engine.feature_bus.compute_shared_features",
            return_value={
                "symbol": "INFY",
                "status": "AVAILABLE",
                "chop_14": 66.0,
                "ema20_slope_atr": 0.12,
                "normalized_roc": 0.9,
            },
        ),
    ):
        assert (
            sq_mod.detect_squeeze_breakout(
                symbol="INFY",
                df=bull_df,
                ltp=pivot_hi * 1.004,
                timeframe="5m",
            )
            is None
        )

    # 2. Symmetric counter-slope fakeout rejection on both BULLISH & BEARISH squeeze breakouts
    with mock.patch(
        "engine.feature_bus.compute_shared_features",
        return_value={
            "symbol": "INFY",
            "status": "AVAILABLE",
            "chop_14": 44.0,
            "ema20_slope_atr": -0.20,
            "normalized_roc": -1.0,
        },
    ):
        assert (
            sq_mod.detect_squeeze_breakout(
                symbol="INFY",
                df=bull_df,
                ltp=pivot_hi * 1.004,
                timeframe="5m",
            )
            is None
        )

    with mock.patch(
        "engine.feature_bus.compute_shared_features",
        return_value={
            "symbol": "INFY",
            "status": "AVAILABLE",
            "chop_14": 44.0,
            "ema20_slope_atr": 0.20,
            "normalized_roc": 1.0,
        },
    ):
        assert (
            sq_mod.detect_squeeze_breakout(
                symbol="INFY",
                df=bear_df,
                ltp=pivot_lo * 0.996,
                timeframe="5m",
            )
            is None
        )


def test_level_armed_trigger_resolves_listed_fno_contract():
    from datetime import timezone
    from types import SimpleNamespace

    engine = AutoAlertEngine.__new__(AutoAlertEngine)
    arm_alert = AutoAlert(
        alert_id="aa-level-armed-trigger-nifty-pdh-bull-20261128",
        alert_type="LEVEL_ARMED_TRIGGER",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY TRIGGERED @ PDH",
        summary="Causal BULLISH level setup",
        ltp=25040.0,
        underlying_spot=25040.0,
        trigger_level=25020.0,
        stop_loss=24960.0,
        initial_stop_loss=24960.0,
        structural_spot_sl=24960.0,
        target_level=25220.0,
        confidence=84,
        is_live=True,
        environment="LIVE",
        metrics={"anchor_name": "PDH", "anchor_price": 25020.0},
    )

    fake_option_snap = {
        "contract_symbol": "NIFTY26D0325000CE",
        "strike": 25000.0,
        "option_type": "CE",
        "expiry": "2026-12-03",
        "expiry_date": "2026-12-03",
        "lot_size": 75,
        "ltp": 185.0,
        "entry_premium": 185.0,
        "sl_premium": 140.0,
        "t1_premium": 275.0,
        "t2_premium": 360.0,
        "iv": 13.4,
        "delta": 0.54,
        "gamma": 0.0012,
        "theta": -14.0,
        "is_estimated": False,
        "fetched_at": datetime.now(IST).timestamp(),
    }
    fresh_src = {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "is_market_open": True,
        "is_realtime": True,
        "provider": "FYERS",
    }

    with (
        mock.patch("engine.position_sizer.get_lot_size", return_value=75),
        mock.patch(
            "market.options.get_options_snapshot",
            return_value=([fake_option_snap], 25040.0, 25000.0, fresh_src),
        ),
        mock.patch(
            "market.contract_selection.resolve_active_contract",
            return_value=SimpleNamespace(is_valid=True, rejection_reason=None),
        ),
        mock.patch(
            "engine.option_resolver.resolve_option_contract",
            return_value=SimpleNamespace(**fake_option_snap),
        ),
    ):
        engine._enrich_fno_contract_if_applicable(arm_alert)

    assert arm_alert.contract_symbol == "NIFTY26D0325000CE"
    assert arm_alert.strike == 25000.0
    assert arm_alert.option_type == "CE"
    assert arm_alert.structural_spot_sl == 24960.0
    assert arm_alert.underlying_spot == 25040.0
    assert arm_alert.actionable_plan["option_entry"] == "₹185.00"
    assert arm_alert.actionable_plan["option_sl"] == "₹140.00"
    assert arm_alert.actionable_plan["option_target_1"] == "₹275.00"


def test_tick_warehouse_compact_option_chains_preserves_all_rows(tmp_path):
    from engine.tick_warehouse import TickWarehouse

    wh = TickWarehouse(base_dir=tmp_path)
    base_dt = datetime(2026, 11, 28, 10, 0, tzinfo=IST)
    d_str = base_dt.strftime("%Y%m%d")
    base_ms = int(base_dt.timestamp() * 1000)

    for i in range(3):
        written = wh.record_option_chain_snapshot(
            "NIFTY",
            [
                {
                    "symbol": "NIFTY26D0325000CE",
                    "strike": 25000.0,
                    "option_type": "CE",
                    "last_price": 100.0 + i,
                    "expiry": "2026-12-03",
                    "oi": 50000 + i * 100,
                    "volume": 1000 + i * 50,
                }
            ],
            spot=25000.0 + i,
            vix=13.5,
            timestamp_ms=base_ms + i * 60_000,
        )
        assert written == 1

    oc_dir = tmp_path / f"date={d_str}" / "option_chains" / "NIFTY"
    assert len(list(oc_dir.glob("part-*.parquet"))) == 3

    absorbed = wh.compact_option_chains("NIFTY", date_str=d_str)
    assert absorbed == 3
    assert len(list(oc_dir.glob("merged-*.parquet"))) == 1
    assert len(list(oc_dir.glob("part-*.parquet"))) == 0

    wh.record_option_chain_snapshot(
        "NIFTY",
        [
            {
                "symbol": "NIFTY26D0325000CE",
                "strike": 25000.0,
                "option_type": "CE",
                "last_price": 103.0,
                "expiry": "2026-12-03",
                "oi": 50300,
                "volume": 1150,
            }
        ],
        spot=25003.0,
        vix=13.5,
        timestamp_ms=base_ms + 3 * 60_000,
    )
    df = wh.query_option_chain_snapshots("NIFTY", date_str=d_str)
    assert len(df) == 4
    assert list(df["ltp"]) == [100.0, 101.0, 102.0, 103.0]


def test_afternoon_thrust_no_fake_rvol_and_feature_bus_guards():
    from engine.detectors.afternoon_thrust import detect_afternoon_thrust

    start = datetime(2026, 9, 17, 11, 30, tzinfo=IST)
    rows_no_vol = []
    for i in range(25):
        px = 1000.0 + i * 2.5
        rows_no_vol.append(
            {
                "timestamp": start + pd.Timedelta(minutes=5 * i),
                "open": px - 1.0,
                "high": px + 1.5,
                "low": px - 2.0,
                "close": px + 1.0,
                "volume": 0,
            }
        )
    df_no_vol = pd.DataFrame(rows_no_vol).set_index("timestamp")
    # Missing/zero volume and rvol=None must fail closed instead of fabricating 1.2x RVOL
    assert (
        detect_afternoon_thrust(
            symbol="RELIANCE",
            df_5m=df_no_vol,
            ltp=1062.0,
            vwap=1020.0,
            rvol=None,
            ref_time=datetime(2026, 9, 17, 13, 35, tzinfo=IST),
        )
        is None
    )

    df_wide_mid = df_no_vol.copy()
    df_wide_mid["volume"] = [10000 + (20000 if i == 24 else 0) for i in range(25)]
    # Make midday range > 1.5% so it's NOT a tight coil
    df_wide_mid.iloc[2, df_wide_mid.columns.get_loc("low")] = 960.0

    with mock.patch(
        "engine.feature_bus.compute_shared_features",
        return_value={
            "symbol": "RELIANCE",
            "status": "AVAILABLE",
            "chop_14": 66.5,
            "ema20_slope_atr": 0.10,
            "normalized_roc": 0.6,
        },
    ):
        assert (
            detect_afternoon_thrust(
                symbol="RELIANCE",
                df_5m=df_wide_mid,
                ltp=1062.0,
                vwap=1020.0,
                rvol=2.0,
                ref_time=datetime(2026, 9, 17, 13, 35, tzinfo=IST),
            )
            is None
        )

    # Symmetric counter-slope suppression (bull & bear)
    with mock.patch(
        "engine.feature_bus.compute_shared_features",
        return_value={
            "symbol": "RELIANCE",
            "status": "AVAILABLE",
            "chop_14": 44.0,
            "ema20_slope_atr": -0.22,
            "normalized_roc": -1.1,
        },
    ):
        assert (
            detect_afternoon_thrust(
                symbol="RELIANCE",
                df_5m=df_wide_mid,
                ltp=1062.0,
                vwap=1020.0,
                rvol=2.0,
                ref_time=datetime(2026, 9, 17, 13, 35, tzinfo=IST),
            )
            is None
        )


def test_breakout_retest_no_fake_volume_and_feature_bus_guards():
    from engine.detectors.breakout_retest import detect_breakout_retest_setups

    start = datetime(2026, 9, 17, 9, 15, tzinfo=IST)
    rows = []
    for i in range(20):
        px = 1000.0 + (i if i < 15 else 20 - i)
        rows.append(
            {
                "timestamp": start + pd.Timedelta(minutes=5 * i),
                "open": px - 1.0,
                "high": px + (8.0 if i == 14 else 2.0),
                "low": px - (3.0 if i == 19 else 1.5),
                "close": px + (2.0 if i == 19 else 0.5),
            }
        )
    df_no_vol = pd.DataFrame(rows).set_index("timestamp")  # Intentionally omits 'volume'
    anchors = [
        {"level": 1004.0, "bias": "BULLISH", "source": "PDH", "type": "RESISTANCE", "score": 80}
    ]

    with (
        mock.patch(
            "engine.detectors.breakout_retest._extract_breakout_anchors", return_value=anchors
        ),
        mock.patch("engine.position_sizer.get_lot_size", return_value=1),
        mock.patch(
            "engine.feature_bus.compute_shared_features",
            return_value={
                "symbol": "TCS",
                "status": "AVAILABLE",
                "chop_14": 45.0,
                "ema20_slope_atr": 0.14,
                "normalized_roc": 0.7,
            },
        ),
    ):
        alerts = detect_breakout_retest_setups(
            symbol="TCS", df=df_no_vol, ltp=1004.5, timeframe="5m"
        )
        assert len(alerts) == 1
        assert alerts[0].metrics["rvol"] is None
        assert alerts[0].metrics["is_volume_dryup"] is False
        assert alerts[0].metrics["chop_14"] == 45.0

    # Sideways CHOP >= 65.0 suppresses without CVD absorption
    with (
        mock.patch(
            "engine.detectors.breakout_retest._extract_breakout_anchors", return_value=anchors
        ),
        mock.patch(
            "engine.feature_bus.compute_shared_features",
            return_value={
                "symbol": "TCS",
                "status": "AVAILABLE",
                "chop_14": 67.5,
                "ema20_slope_atr": 0.02,
                "normalized_roc": 0.1,
            },
        ),
    ):
        assert (
            detect_breakout_retest_setups(symbol="TCS", df=df_no_vol, ltp=1004.5, timeframe="5m")
            == []
        )


def test_opening_drive_no_fake_1_8_rvol_and_counter_slope_guard():
    from engine.detectors.opening_drive import detect_opening_drive

    df_1bar = pd.DataFrame(
        {"open": [1972.0], "high": [2013.7], "low": [1972.0], "close": [2008.0]},
        index=[datetime(2026, 10, 30, 9, 15, tzinfo=IST)],
    )
    alert = detect_opening_drive(
        symbol="COFORGE",
        df_5m=df_1bar,
        ltp=2008.0,
        vwap=2000.0,
        rvol=None,
        ref_time=datetime(2026, 10, 30, 9, 20, tzinfo=IST),
        prev_close=1962.0,
        prev_high=1975.0,
        ignore_time_gate=True,
    )
    assert alert is not None
    assert alert.metrics["rvol"] is None
    assert "decoupler_status" not in alert.metrics

    bull_16 = pd.DataFrame(
        [
            {
                "timestamp": datetime(2026, 10, 30, 9, 15, tzinfo=IST)
                + pd.Timedelta(minutes=5 * i),
                "open": 1972.0 if i == 0 else 2005.0 + i,
                "high": 2013.7 if i == 0 else 2010.0 + i,
                "low": 1972.0 if i == 0 else 2003.0 + i,
                "close": 2008.0 if i == 0 else 2007.0 + i,
                "volume": 20000,
            }
            for i in range(16)
        ]
    ).set_index("timestamp")
    with mock.patch(
        "engine.feature_bus.compute_shared_features",
        return_value={
            "symbol": "COFORGE",
            "status": "AVAILABLE",
            "chop_14": 48.0,
            "ema20_slope_atr": -0.22,
            "normalized_roc": -1.1,
        },
    ):
        assert (
            detect_opening_drive(
                symbol="COFORGE",
                df_5m=bull_16,
                ltp=2008.0,
                vwap=2000.0,
                rvol=2.0,
                ref_time=datetime(2026, 10, 30, 9, 20, tzinfo=IST),
                prev_close=1962.0,
                prev_high=1975.0,
                ignore_time_gate=True,
            )
            is None
        )


def test_auto_alert_engine_rule_schedule_late_session_cutoff():
    from datetime import date, time as dtime

    alert_nifty = AutoAlert(
        alert_id="aa-options_momentum-nifty-25000ce-20261208",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY 25000 CE",
        summary="Late session check",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=210.0,
        confidence=84,
        is_live=True,
        environment="LIVE",
    )

    # Tuesday 2026-12-08 is NSE index expiry day: 15:15 entry cutoff, 15:30 close
    cut_exp, close_exp, is_exp = AutoAlertEngine._resolve_intraday_option_runway(
        alert_nifty, "NIFTY", True, date(2026, 12, 8)
    )
    assert is_exp is True
    assert cut_exp == dtime(15, 15)
    assert close_exp == dtime(15, 30)

    # Wednesday 2026-12-09 is post-Dec 7 non-expiring day: 15:30 entry cutoff, 15:45 close
    cut_non_exp, close_non_exp, is_non_exp = AutoAlertEngine._resolve_intraday_option_runway(
        alert_nifty, "NIFTY", True, date(2026, 12, 9)
    )
    assert is_non_exp is False
    assert cut_non_exp == dtime(15, 30)
    assert close_non_exp == dtime(15, 45)


def test_operational_readiness_handles_missing_fyers_apiv3():
    import importlib.util
    from engine.operational_readiness import audit_operational_readiness

    orig_find_spec = importlib.util.find_spec

    def _fake_find_spec(name, package=None):
        if name.startswith("fyers_apiv3"):
            if "." in name:
                raise ModuleNotFoundError("No module named 'fyers_apiv3'")
            return None
        return orig_find_spec(name, package)

    with mock.patch("importlib.util.find_spec", side_effect=_fake_find_spec):
        rep = audit_operational_readiness(check_warehouse_bars=False)

    assert rep["broker_and_feed"]["fyers_apiv3_transport_ready"] is False
