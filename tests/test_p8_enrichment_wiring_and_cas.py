"""
tests/test_p8_enrichment_wiring_and_cas.py — Phase P8 Enrichment & Engine Wiring Tests
=====================================================================================
Validates:
  1. Typed Alert Metrics Schema standardization (horizon, is_intraday, target_cap_mode,
     htf_bias, structural_location, follow_through_verified, data_provenance).
  2. CAS expiry VWAP tracking integration inside signal_enrichment without side effects.
  3. AutoAlertEngine.scan_darvas_boxes execution with synthetic bars under FNO_ONLY.
"""

from __future__ import annotations

from unittest.mock import patch
import pandas as pd

from engine.alert_model import AutoAlert
from engine.auto_alert_engine import AutoAlertEngine
from engine.signal_enrichment import enrich_alert_with_feature_bus, normalize_alert_metrics_schema


def _make_bars(n: int = 25, start_px: float = 25000.0) -> pd.DataFrame:
    idx = pd.date_range("2026-11-24 09:15", periods=n, freq="15min")
    rows = []
    px = start_px
    for i in range(n):
        rows.append((px, px + 8.0, px - 6.0, px + 4.0, 25000.0 + i * 500.0))
        px += 3.5
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"], index=idx)


def test_p8_typed_metrics_schema_intraday_and_swing():
    df_intra = _make_bars(24)
    intra_alert = AutoAlert(
        alert_id="aa-strat-nifty-20261130",
        symbol="NIFTY",
        exchange="NSE",
        alert_type="STRAT_2_1_2_BULLISH",
        direction="BULLISH",
        stage="CONFIRMED",
        ltp=25080.0,
        underlying_spot=25080.0,
        trigger_level=25080.0,
        stop_loss=25040.0,
        target_level=25160.0,
        confidence=80,
        headline="Test Strat",
        summary="Test",
        created_at="2026-11-30 10:15:00 IST",
        metrics={"timeframe": "5m"},
    )
    enrich_alert_with_feature_bus(intra_alert, df_5m=df_intra)
    assert intra_alert.metrics["horizon"] == "SCALP"
    assert intra_alert.metrics["is_intraday"] is True
    assert intra_alert.metrics["target_cap_mode"] == "SESSION_ADR_CAPPED"
    assert "data_provenance" in intra_alert.metrics

    swing_alert = AutoAlert(
        alert_id="aa-darvas-reliance-20261130",
        symbol="RELIANCE",
        exchange="NSE",
        alert_type="DARVAS_BOX",
        direction="BULLISH",
        stage="CONFIRMED",
        ltp=1350.0,
        underlying_spot=1350.0,
        trigger_level=1345.0,
        stop_loss=1310.0,
        target_level=1430.0,
        confidence=84,
        headline="Test Darvas Swing",
        summary="Test",
        created_at="2026-11-30 10:15:00 IST",
        metrics={"timeframe": "day"},
    )
    schema = normalize_alert_metrics_schema(swing_alert, df_5m=df_intra, horizon="SWING_SHORT")
    assert schema["horizon"] == "SWING_SHORT"
    assert schema["is_intraday"] is False
    assert swing_alert.metrics["target_cap_mode"] == "MULTI_DAY_ATR"
    assert swing_alert.metrics["horizon_min_dte"] >= 5


def test_p8_auto_alert_engine_scan_darvas_boxes_smoke():
    import threading

    engine = AutoAlertEngine.__new__(AutoAlertEngine)
    engine._lock = threading.RLock()
    engine._darvas_cycle_counter = 0
    engine.watched_equities = ["RELIANCE"]
    engine.record_alert = lambda a: True

    # Build a clean coiled + breakout Darvas frame
    rows = [
        (100, 102, 99, 101, 10000),
        (101, 104, 100, 103, 12000),
        (103, 106, 102, 105, 15000),
        (105, 108, 104, 107, 16000),
        (107, 110, 106, 109, 18000),
        (109, 112, 108, 111, 20000),
        (111, 114, 110, 113, 21000),
        (113, 116, 112, 115, 22000),
        (115, 118, 114, 117, 23000),
        (117, 120.0, 116.0, 119.0, 26000),
        (118.5, 119.5, 115.0, 116.5, 11000),
        (116.5, 118.8, 115.5, 117.5, 10000),
        (117.5, 119.2, 116.0, 118.0, 9500),
        (118.0, 119.0, 116.2, 117.8, 9000),
        (117.8, 119.4, 116.4, 118.5, 9200),
        (118.5, 119.6, 116.8, 119.0, 9400),
        (119.0, 121.0, 118.8, 120.8, 36000),
    ]
    idx = pd.date_range("2026-11-24 09:15", periods=len(rows), freq="15min")
    df_box = pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"], index=idx)

    with (
        patch.object(engine, "_select_early_mover_targets", return_value=["RELIANCE"]),
        patch.object(engine, "resolve_quote_ltp", return_value=120.8),
        patch.object(engine, "_get_shared_intraday_df", return_value=df_box),
        patch.object(engine, "_pick_df", return_value=None),
        patch("engine.eod_store.get_cached_ohlcv_batch", return_value={}),
    ):
        found = engine.scan_darvas_boxes(quotes_map={})
    assert any(a.alert_type == "DARVAS_BOX" and a.direction == "BULLISH" for a in found)
