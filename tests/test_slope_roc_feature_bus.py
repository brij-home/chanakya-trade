"""Deterministic tests for FeatureBus slope/ROC derivatives, MTSCM VWAP slope, Gate 15, LSM & OptionsMomentum."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd

from config.constants import IST
from engine.alert_model import AutoAlert
from engine.alert_scrutiny import AlertScrutinyAuditor
from engine.feature_bus import clear_feature_bus_cache, compute_shared_features
from engine.level_state_machine import evaluate_symbol_stage
from engine.mtscm import evaluate_mtscm
from engine.signal_enrichment import enrich_alert_with_feature_bus


def _make_trend_5m(
    closes: list[float],
    *,
    start: str = "2026-11-27 09:15",
    vol: float = 20_000.0,
) -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="5min")
    arr = np.array(closes, dtype=float)
    return pd.DataFrame(
        {
            "open": arr - 1.5,
            "high": arr + 4.0,
            "low": arr - 4.0,
            "close": arr,
            "volume": np.full(len(closes), vol),
        },
        index=idx,
    )


def test_feature_bus_computes_symmetric_slopes_roc_and_session_vwap_guard():
    clear_feature_bus_cache()

    # Bullish rising sequence within same session (>= 4 session bars -> vwap_slope_atr active)
    bull_closes = [25000.0 + i * 6.0 for i in range(25)]
    f_bull = compute_shared_features("NIFTY", _make_trend_5m(bull_closes), use_cache=False)
    assert f_bull["status"] == "AVAILABLE"
    assert f_bull["ema20_slope_atr"] > 0
    assert f_bull["vwap_slope_atr"] > 0
    assert f_bull["move_3b_signed_atr"] > 0
    assert f_bull["move_3b_atr"] == abs(f_bull["move_3b_signed_atr"])
    assert f_bull["roc_3bar"] > 0
    assert f_bull["normalized_roc"] > 0
    assert f_bull["session_bar_count"] == 25

    # Bearish falling sequence -> symmetric negative slopes & ROC, positive move_3b_atr magnitude
    bear_closes = [25000.0 - i * 6.0 for i in range(25)]
    f_bear = compute_shared_features("NIFTY", _make_trend_5m(bear_closes), use_cache=False)
    assert f_bear["status"] == "AVAILABLE"
    assert f_bear["ema20_slope_atr"] < 0
    assert f_bear["vwap_slope_atr"] < 0
    assert f_bear["move_3b_signed_atr"] < 0
    assert f_bear["move_3b_atr"] == abs(f_bear["move_3b_signed_atr"])
    assert f_bear["roc_3bar"] < 0
    assert f_bear["normalized_roc"] < 0

    # Multi-session frame where today has only 2 bars (< 4 bars -> vwap_slope_atr suppressed to 0.0)
    prev_idx = pd.date_range("2026-11-26 13:00", periods=20, freq="5min")
    today_idx = pd.date_range("2026-11-27 09:15", periods=2, freq="5min")
    idx = prev_idx.append(today_idx)
    c_arr = np.linspace(25000.0, 25200.0, 22)
    df_open = pd.DataFrame(
        {
            "open": c_arr - 1.0,
            "high": c_arr + 3.0,
            "low": c_arr - 3.0,
            "close": c_arr,
            "volume": np.full(22, 15_000.0),
        },
        index=idx,
    )
    f_open = compute_shared_features("NIFTY", df_open, use_cache=False)
    assert f_open["session_bar_count"] == 2
    assert f_open["vwap_slope_atr"] == 0.0


def test_signal_enrichment_and_gate15_feature_bus_integration():
    # Vertical 3-bar spike in low-ATR tape: move_3b_atr > 2.0 while staying < 1.4% from VWAP
    idx = pd.date_range("2026-11-27 09:15", periods=25, freq="5min")
    closes = np.array([1000.0 + (i % 2) * 0.2 for i in range(22)] + [1003.0, 1006.0, 1009.0])
    df_spike = pd.DataFrame(
        {
            "open": closes - 0.3,
            "high": closes + 0.6,
            "low": closes - 0.6,
            "close": closes,
            "volume": np.full(25, 20_000.0),
        },
        index=idx,
    )

    alert_mkt = AutoAlert(
        alert_id="aa-intraday_spark-reliance-test-20261128",
        alert_type="INTRADAY_SPARK",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        segment="EQUITY",
        direction="BULLISH",
        headline="RELIANCE Breakout",
        summary="Vertical spike",
        ltp=1009.0,
        trigger_level=1009.0,
        stop_loss=998.0,
        target_level=1035.0,
        is_live=True,
        environment="LIVE",
        metrics={"spot": 1009.0, "rvol": 2.4},
    )
    enr = enrich_alert_with_feature_bus(alert_mkt, df_5m=df_spike, quotes_map={})
    assert enr["feature_bus"]["move_3b_atr"] > 2.0
    assert alert_mkt.metrics["move_3b_atr"] == enr["feature_bus"]["move_3b_atr"]
    assert "vwap_slope_atr" in alert_mkt.metrics
    assert "ema20_slope_atr" in alert_mkt.metrics
    assert "normalized_roc" in alert_mkt.metrics

    auditor = AlertScrutinyAuditor()
    # Clear metrics["move_3b_atr"] to prove Gate 15 also reads details["feature_bus"] fallback
    alert_mkt.metrics.pop("move_3b_atr", None)
    passed, reason, flags = auditor.verify_tier1_sanity(alert_mkt)
    assert passed is False
    assert "Parabolic Velocity Climax" in reason
    assert flags["velocity_sustainable"] is False

    # Same spike with explicit pullback limit entry passes Gate 15
    alert_mkt.actionable_plan = {"entry_mode": "LIMIT_ON_PULLBACK"}
    passed_pb, _, flags_pb = auditor.verify_tier1_sanity(alert_mkt)
    assert passed_pb is True
    assert flags_pb["velocity_sustainable"] is True


def test_mtscm_penalizes_opposing_vwap_slope_symmetrically():
    base_metrics = {
        "daily_200_ema": 2800.0,
        "daily_50_ema": 2900.0,
        "htf_bos": True,
        "market_structure": "BULLISH_EXPANSION",
        "sector_rrg_phase": "LEADING",
        "order_block": True,
        "fvg": True,
        "d_poc": 2980.0,
        "poc_migration": "ASCENDING",
        "squeeze_state": "SQUEEZE_FIRED",
        "cvd_ratio": 2.4,
        "vwap": 2990.0,
        "total_buy_qty": 300000,
        "total_sell_qty": 120000,
        "session_bar_count": 10,
        "vwap_slope_atr": -0.12,
    }
    res_bull_trap = evaluate_mtscm(
        symbol="RELIANCE", ltp=3020.0, direction="BULLISH", metrics=base_metrics
    )
    assert any("VWAP slope opposing bullish" in hw for hw in res_bull_trap.headwinds)
    assert res_bull_trap.tier != "APEX_CONFLUENCE"

    bear_metrics = {
        "daily_200_ema": 3200.0,
        "daily_50_ema": 3100.0,
        "htf_bos": True,
        "market_structure": "BEARISH_LIQUIDATION",
        "sector_rrg_phase": "LAGGING",
        "order_block": True,
        "fvg": True,
        "d_poc": 3010.0,
        "poc_migration": "DESCENDING",
        "squeeze_state": "SQUEEZE_FIRED",
        "cvd_ratio": 2.4,
        "vwap": 2990.0,
        "total_buy_qty": 100000,
        "total_sell_qty": 260000,
        "session_bar_count": 10,
        "vwap_slope_atr": 0.14,
    }
    res_bear_trap = evaluate_mtscm(
        symbol="RELIANCE", ltp=2960.0, direction="BEARISH", metrics=bear_metrics
    )
    assert any("VWAP slope opposing bearish" in hw for hw in res_bear_trap.headwinds)
    assert res_bear_trap.tier != "APEX_CONFLUENCE"


def test_level_state_machine_slope_confirmations_and_counter_slope_fakeout_veto():
    dl = {"pdh": 25100.0, "pdl": 24800.0, "pdc": 24950.0}
    bull_df = _make_trend_5m([25030.0 + i * 3.5 for i in range(21)])  # ends at 25100 -> add cross
    bull_df = _make_trend_5m([25028.0 + i * 3.5 for i in range(19)] + [25097.0, 25103.0])
    # Boost last bar volume for 5m cross acceptance
    bull_df.iloc[-1, bull_df.columns.get_loc("volume")] = 40_000.0
    st_ok = evaluate_symbol_stage("NIFTY", bull_df, daily_levels=dl)
    assert st_ok is not None
    assert st_ok.stage == "TRIGGERED"
    assert any(r.startswith("EMA20_SLOPE_") for r in st_ok.confirmation_reasons)
    assert any(r.startswith("NORM_ROC_") for r in st_ok.confirmation_reasons)

    # Counter-slope fakeout (bullish cross on precomputed bearish slope + bearish norm ROC)
    fake_feats = {
        "status": "AVAILABLE",
        "last_close": 25103.0,
        "atr_14": 10.0,
        "kc_squeeze_on": False,
        "tod_rvol": 1.6,
        "ema20_slope_atr": -0.25,
        "vwap_slope_atr": -0.10,
        "normalized_roc": -1.1,
        "roc_acceleration": -0.1,
        "bb_width_slope_pct": 0.0,
        "session_bar_count": 15,
    }
    st_fake = evaluate_symbol_stage(
        "NIFTY", bull_df, daily_levels=dl, precomputed_features=fake_feats
    )
    assert st_fake is not None
    assert st_fake.stage == "VETOED"
    assert "COUNTER_SLOPE_FAKEOUT" in st_fake.veto_reasons

    # Symmetric reversal_mode=True bypasses COUNTER_SLOPE_FAKEOUT
    st_rev = evaluate_symbol_stage(
        "NIFTY",
        bull_df,
        daily_levels=dl,
        precomputed_features=fake_feats,
        reversal_mode=True,
    )
    assert st_rev is not None
    assert "COUNTER_SLOPE_FAKEOUT" not in st_rev.veto_reasons


def test_options_momentum_attaches_slope_roc_and_escalates_pullback_on_3b_climax():
    from engine.detectors.options_momentum import detect_options_momentum_breakouts

    now_dt = datetime(2026, 9, 23, 10, 30, tzinfo=IST)
    # Steady downtick drift then brisk 3-bar reclaim (> 2.0 ATR) so 5m RSI stays < 76 while move_3b_atr > 2.0
    idx_om = pd.date_range("2026-09-23 09:15", periods=25, freq="5min")
    closes_arr = np.array(
        [
            1502.0,
            1500.0,
            1503.0,
            1499.0,
            1501.0,
            1497.0,
            1500.0,
            1496.0,
            1498.0,
            1494.0,
            1497.0,
            1493.0,
            1496.0,
            1492.0,
            1495.0,
            1491.0,
            1494.0,
            1490.0,
            1493.0,
            1489.0,
            1492.0,
            1490.0,
            1495.0,
            1500.0,
            1506.0,
        ],
        dtype=float,
    )
    df_5m = pd.DataFrame(
        {
            "open": closes_arr - 0.5,
            "high": closes_arr + 0.8,
            "low": closes_arr - 0.8,
            "close": closes_arr,
            "volume": np.full(25, 20_000.0),
        },
        index=idx_om,
    )
    quote = SimpleNamespace(
        last_price=1506.0,
        ltp=1506.0,
        open=1502.0,
        high=1507.0,
        low=1489.0,
        vwap=1496.0,
        change_pct=0.9,
        volume=1000000,
    )
    contracts = [
        SimpleNamespace(
            symbol="NSE:INFY26SEP1500CE",
            strike=1500.0,
            option_type="CE",
            last_price=36.0,
            volume=9000,
            oi=3000,
            oi_change=-600,
            pchange=12.0,
            change_pct=12.0,
            expiry="2026-09-29",
            bid=35.8,
            ask=36.2,
            best_bid=35.8,
            best_ask=36.2,
            lot_size=400,
        )
    ]
    tailwind = SimpleNamespace(
        symbol="INFY",
        sector="IT",
        quadrant="LEADING",
        rs_ratio=103.0,
        rs_momentum=102.0,
        tailwind_score=85,
        alignment="STRONG_TAILWIND",
        analysis="Strong tailwind",
        intraday_rs=1.0,
        intraday_alignment="STRONG_INTRADAY_TAILWIND",
    )

    with (
        mock.patch(
            "market.quotes.get_quote",
            return_value={
                "NSE:INFY": quote,
                "NSE:NIFTY 50": SimpleNamespace(
                    last_price=24500.0, ltp=24500.0, open=24450.0, vwap=24480.0, change_pct=0.4
                ),
            },
        ),
        mock.patch("market.quotes.get_ltp", return_value=1506.0),
        mock.patch("market.options.get_options_chain", return_value=contracts),
        mock.patch("market.options.get_expiries", return_value=["2026-09-29"]),
        mock.patch("market.history.get_ohlcv", return_value=df_5m),
        mock.patch(
            "engine.daily_levels.get_daily_levels",
            return_value=SimpleNamespace(cpr={}, camarilla={}),
        ),
        mock.patch("analysis.sector_rotation.get_stock_tailwind", return_value=tailwind),
        mock.patch(
            "analysis.universe.get_stock_sector", return_value=("it", "IT, Software & Tech")
        ),
    ):
        alerts = detect_options_momentum_breakouts(
            targets=["INFY"],
            watched_indices=[],
            now_dt=now_dt,
        )

    assert len(alerts) == 1
    a = alerts[0]
    assert a.metrics["move_3b_atr"] > 2.0
    assert a.metrics["ema20_slope_atr"] is not None
    assert a.metrics["normalized_roc"] is not None
    assert a.metrics["roc_momentum"] is not None
    assert a.details["feature_bus"]["move_3b_atr"] == a.metrics["move_3b_atr"]
    assert a.actionable_plan["entry_mode"] == "LIMIT_ON_PULLBACK"
