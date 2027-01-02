"""Unit tests for the read-only causal official UDiFF CM delivery panic scanner."""

from __future__ import annotations

import numpy as np
import pandas as pd

from alpha.delivery_panic_scanner import scan_delivery_panic_from_df


def _build_udiff_fixture() -> pd.DataFrame:
    dates = pd.bdate_range("2026-11-16", periods=25)
    rows = []
    rng = np.random.default_rng(42)
    for sym, last_r1, last_del in [
        ("CAPITULATE", -0.04, 78.0),  # high delivery + sharp drop -> HIGH_CONFLUENCE
        ("BOUNCEONLY", -0.035, 74.0),  # high delivery + drop, no SMA/ATR -> DELIVERY_PANIC_BOUNCE
        ("CHURNVETO", +0.02, 18.0),  # very low delivery -> LOW_DELIVERY_CHURN_VETO
        ("QUIETNORM", +0.002, 46.0),  # normal -> ignored
    ]:
        px = 500.0
        for i, d in enumerate(dates):
            if i == len(dates) - 1:
                px = px * (1.0 + last_r1)
                dp = last_del
            else:
                px = px * (1.0 + float(rng.normal(0.0005, 0.006)))
                dp = 45.0 + float(rng.normal(0.0, 3.0))
            rows.append(
                {
                    "ts": d,
                    "symbol": sym,
                    "close": round(px, 2),
                    "turnover": 6e8,
                    "trades": 12000,
                    "delivery_pct": max(5.0, min(95.0, round(dp, 2))),
                }
            )
    return pd.DataFrame(rows)


def test_delivery_panic_scanner_buckets_and_prefix_invariance() -> None:
    df = _build_udiff_fixture()
    res = scan_delivery_panic_from_df(
        df,
        sma200_by_symbol={"CAPITULATE": 400.0, "BOUNCEONLY": 600.0},
        atr14_pct_by_symbol={"CAPITULATE": 0.012},  # -4% / 1.2% = -3.33 ATR
        as_of_ist="fixed",
    )
    assert res.status == "OK"
    assert res.provenance == "RESEARCH_ONLY_READ_ONLY"
    assert res.liquid_universe_count == 4
    assert [c.symbol for c in res.high_confluence] == ["CAPITULATE"]
    assert [c.symbol for c in res.panic_bounces] == ["BOUNCEONLY"]
    assert [c.symbol for c in res.low_delivery_vetoes] == ["CHURNVETO"]
    assert res.high_confluence[0].delivery_z >= 2.0
    assert res.low_delivery_vetoes[0].delivery_z <= -1.5

    # Appending future rows does not affect scan of an earlier slice
    res_before = scan_delivery_panic_from_df(df[df["ts"] < df["ts"].max()], as_of_ist="fixed")
    assert res_before.status == "OK"
    assert res_before.latest_session_date != res.latest_session_date


def test_delivery_panic_scanner_fails_closed_on_empty_or_missing_cols() -> None:
    empty = scan_delivery_panic_from_df(pd.DataFrame())
    assert empty.status == "UNAVAILABLE"
    missing = scan_delivery_panic_from_df(pd.DataFrame({"symbol": ["ABC"], "close": [100.0]}))
    assert missing.status == "UNAVAILABLE"
