"""Wave 21 non-invasive quant_shadow_v2 telemetry integration tests."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd

from config.constants import IST


def test_quant_shadow_telemetry_non_invasive_and_complete():
    """attach_quant_shadow_telemetry populates quant_shadow_v2 without mutating live confidence."""
    from engine.quant_shadow_telemetry import attach_quant_shadow_telemetry
    from market.order_book_depth import BisectDepthBook

    rng = np.random.default_rng(11)
    closes = 24500.0 * np.exp(np.cumsum(rng.normal(0.0, 0.005, 30)))
    opens = closes * 0.999
    highs = np.maximum(opens, closes) * 1.002
    lows = np.minimum(opens, closes) * 0.998
    df = pd.DataFrame({"open": opens, "high": highs, "low": lows, "close": closes})

    chain = [
        {
            "strike": 24000.0,
            "option_type": "PE",
            "oi": 150000,
            "iv_decimal": 0.16,
            "t_years": 5.0 / 365.0,
            "lot_size": 65,
        },
        {
            "strike": 25000.0,
            "option_type": "CE",
            "oi": 150000,
            "iv_decimal": 0.14,
            "t_years": 5.0 / 365.0,
            "lot_size": 65,
        },
    ]
    book = BisectDepthBook(symbol="NIFTY")
    for i in range(6):
        book.update_level("BID", 24500.0 - i, 1500, 4, timestamp=1.0)
        book.update_level("ASK", 24501.0 + i, 500, 2, timestamp=1.0)

    alert = SimpleNamespace(
        symbol="NIFTY",
        direction="BULLISH",
        ltp=24500.0,
        underlying_spot=24500.0,
        confidence=77,
        metrics={"tod_rvol": 1.8, "india_vix": 14.0, "dte": 0, "vrp": -1.5},
        details={"_cb_multiplier": 0.75},
    )

    snap = attach_quant_shadow_telemetry(
        alert,
        df_bars=df,
        chain=chain,
        depth_book=book,
        expiry_samples=[(24490.0, 100.0), (24510.0, 100.0)],
        as_of_dt=datetime(2026, 12, 15, 15, 15, tzinfo=IST),
    )
    assert snap is not None
    assert snap["mode"] == "SHADOW_ONLY"
    assert alert.confidence == 77  # Live confidence NEVER mutated
    assert alert.metrics["quant_shadow_v2"] is snap
    assert snap["rv_suite"]["yang_zhang"] is not None
    assert snap["bocpd"]["status"] == "OK"
    assert snap["spot_shifted_gex"]["zero_gamma_long_call_short_put"] is not None
    assert snap["expiry_vwap"]["status"] == "ACTIVE"
    assert snap["mlofi"]["mlofi_composite"] > 0.3
    assert snap["orthogonal_shadow"]["cb_multiplier"] == 0.75
    assert snap["orthogonal_shadow"]["recommended_structure"] == "DEBIT_SPREAD"


def test_quant_shadow_telemetry_respects_kill_switch_and_missing_data(monkeypatch):
    """CHANAKYA_QUANT_SHADOW_V2=0 disables attachment cleanly; missing inputs stay None."""
    from engine.quant_shadow_telemetry import attach_quant_shadow_telemetry

    alert = SimpleNamespace(
        symbol="NIFTY",
        direction="BULLISH",
        ltp=24500.0,
        confidence=70,
        metrics={},
        details={},
    )
    monkeypatch.setenv("CHANAKYA_QUANT_SHADOW_V2", "0")
    assert attach_quant_shadow_telemetry(alert) is None
    assert "quant_shadow_v2" not in alert.metrics

    monkeypatch.setenv("CHANAKYA_QUANT_SHADOW_V2", "1")
    snap = attach_quant_shadow_telemetry(alert)
    assert snap is not None
    assert snap["rv_suite"] is None
    assert snap["bocpd"] is None
    assert snap["spot_shifted_gex"] is None
    assert snap["mlofi"] is None
    assert snap["orthogonal_shadow"]["available_pillars"] == 0
    assert snap["orthogonal_shadow"]["final_confidence"] is None
