"""Wave 18 microstructure, RV suite, TOD U-curve, expiry VWAP & GG4 constituent tests."""

from __future__ import annotations

import math
from datetime import datetime

import numpy as np

from config.constants import IST


def test_volatility_estimators_suite_and_empirical_tod_curve():
    """RV estimators return finite positive decimals and TOD baseline refuses noisy small samples."""
    from analysis.volatility_estimators import compute_empirical_tod_baseline, compute_rv_suite

    rng = np.random.default_rng(42)
    closes = 24500.0 * np.exp(np.cumsum(rng.normal(0.0, 0.008, 40)))
    opens = closes * np.exp(rng.normal(0.0, 0.002, 40))
    highs = np.maximum(opens, closes) * (1.0 + np.abs(rng.normal(0.0, 0.004, 40)))
    lows = np.minimum(opens, closes) * (1.0 - np.abs(rng.normal(0.0, 0.004, 40)))

    suite = compute_rv_suite(opens, highs, lows, closes)
    for k in ("parkinson", "garman_klass", "rogers_satchell", "yang_zhang"):
        assert suite[k] is not None
        assert 0.05 < suite[k] < 1.0
        assert math.isfinite(suite[k])

    # Insufficient data returns None (no synthetic baseline)
    assert compute_rv_suite([100.0], [101.0], [99.0], [100.0])["yang_zhang"] is None
    assert compute_empirical_tod_baseline([1000.0, 1200.0], min_sessions=5) is None

    ewm_b = compute_empirical_tod_baseline(
        [100, 100, 100, 100, 500], min_sessions=5, ewm_half_life=2.0
    )
    trim_b = compute_empirical_tod_baseline(
        [100, 100, 100, 100, 500], min_sessions=5, trim_frac=0.20, ewm_half_life=None
    )
    assert ewm_b is not None and trim_b is not None
    assert ewm_b > 100.0
    assert abs(trim_b - 100.0) < 1e-6


def test_indicative_expiry_vwap_tracker_post_dec7():
    """Post-Dec-7 expiry VWAP locks in variance proportionally to (T_rem/30)^3 and fails closed without samples."""
    from engine.expiry_vwap_tracker import compute_indicative_expiry_vwap

    # 15:15 IST on Dec 15, 2026 (expiry day): half locked, effective variance scale = (0.5)^3 = 0.125
    dt_mid = datetime(2026, 12, 15, 15, 15, tzinfo=IST)
    snap = compute_indicative_expiry_vwap(
        "NIFTY",
        samples=[(24500.0, 100.0), (24520.0, 300.0)],
        live_spot=24530.0,
        as_of_dt=dt_mid,
        is_expiry=True,
    )
    assert snap.status == "ACTIVE"
    assert snap.indicative_30m_vwap == 24515.0
    assert snap.spot_minus_vwap_pts == 15.0
    assert abs(snap.locked_fraction - 0.5) < 0.01
    assert abs(snap.effective_variance_scale - 0.125) < 0.005
    assert snap.cas_phase2_iceberg_carryover is False

    # Missing samples fail closed UNAVAILABLE
    snap_empty = compute_indicative_expiry_vwap(
        "NIFTY", samples=[], live_spot=24530.0, as_of_dt=dt_mid
    )
    assert snap_empty.status == "UNAVAILABLE"
    assert snap_empty.indicative_30m_vwap is None

    # Zero-volume samples explicitly tag TWAP_INDEX_PROXY
    snap_twap = compute_indicative_expiry_vwap(
        "NIFTY", samples=[(24500.0, 0.0), (24520.0, 0.0)], live_spot=24510.0, as_of_dt=dt_mid
    )
    assert snap_twap.provenance == "TWAP_INDEX_PROXY"
    assert snap_twap.indicative_30m_vwap == 24510.0

    # Feb 8, 2027 activates Phase 2 CAS flag
    dt_p2 = datetime(2027, 2, 9, 15, 35, tzinfo=IST)
    snap_p2 = compute_indicative_expiry_vwap("NIFTY", samples=[], as_of_dt=dt_p2, is_expiry=True)
    assert snap_p2.cas_phase2_iceberg_carryover is True
    assert snap_p2.cas_window_active is True


def test_mlofi_5_band_and_micro_price_drift():
    """BisectDepthBook.compute_mlofi_bands computes bounded bands and micro-price drift bps."""
    from market.order_book_depth import BisectDepthBook

    book = BisectDepthBook(symbol="NIFTY")
    for lvl in range(10):
        book.update_level("BID", 24500.0 - lvl, 2000 + lvl * 100, 5, timestamp=10.0)
        book.update_level("ASK", 24501.0 + lvl, 500 + lvl * 50, 2, timestamp=10.0)
    res = book.compute_mlofi_bands()
    assert res["bands"]["L1"] > 0.5
    assert res["bands"]["L2_5"] > 0.5
    assert res["bands"]["L6_15"] > 0.5
    assert res["bands"]["L31_50"] is None
    assert res["mlofi_composite"] > 0.5
    assert res["micro_price_drift_bps"] > 0.0


def test_tbt_wall_durability_separates_fill_absorption_from_withdrawal():
    """A wall absorbed by executed volume is NOT appended as a fleeing/spoof wall."""
    from market.fyers_tbt_manager import FyersTbtManager

    mgr = FyersTbtManager.__new__(FyersTbtManager)
    mgr._wall_history = {}
    book_bg = [
        {
            "price": 24499.0 - i,
            "qty": 500,
            "orders": 2,
            "distance_pct": 0.05 + i * 0.01,
            "strength": "LOW",
        }
        for i in range(10)
    ]
    bids_init = [
        {"price": 24495.0, "qty": 10000, "orders": 10, "distance_pct": 0.06, "strength": "FORTRESS"}
    ]
    mgr._audit_wall_durability(
        "NFO:NIFTY26DECFUT",
        24505.0,
        bids_init,
        [],
        bids=book_bg[:4] + bids_init + book_bg[5:],
        asks=book_bg,
    )
    # Wall disappears, and 9,000 qty traded (90% filled -> ABSORBED_BY_FILL, NOT fleeing)
    mgr._audit_wall_durability(
        "NFO:NIFTY26DECFUT",
        24500.5,
        [],
        [],
        bids=book_bg,
        asks=book_bg,
        executed_qty_since_last=9000,
    )
    assert len(mgr._wall_history["NFO:NIFTY26DECFUT"]["recent_fleeing"]) == 0

    # New wall disappears with 0 executed qty (100% canceled -> LIQUIDITY_WITHDRAWN)
    mgr._audit_wall_durability(
        "NFO:NIFTY26DECFUT",
        24505.0,
        bids_init,
        [],
        bids=book_bg[:4] + bids_init + book_bg[5:],
        asks=book_bg,
    )
    mgr._audit_wall_durability(
        "NFO:NIFTY26DECFUT", 24505.0, [], [], bids=book_bg, asks=book_bg, executed_qty_since_last=0
    )
    fleeing = mgr._wall_history["NFO:NIFTY26DECFUT"]["recent_fleeing"]
    assert len(fleeing) == 1
    assert fleeing[0]["event_type"] == "LIQUIDITY_WITHDRAWN"
    assert fleeing[0]["cancel_ratio"] == 1.0


def test_index_gg4_desk_allows_read_only_constituent_context_without_cash_alerts(monkeypatch):
    """INDEX_GG4_DESK permits heavyweight constituent context on L1 while blocking CASH/FNO_STOCK alerts."""
    from config.discovery_policy import (
        allows_context_symbol,
        get_discovery_policy,
        get_index_gg4_constituents,
    )

    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_GG4_DESK")
    policy = get_discovery_policy()
    assert policy.allows("FNO_INDEX") is True
    assert policy.allows("CASH") is False
    assert policy.allows("FNO_STOCK") is False

    constituents = get_index_gg4_constituents()
    assert "HDFCBANK" in constituents
    assert "RELIANCE" in constituents
    assert len(constituents) <= 20  # tiny <0.5% slice of 5,000 Prime DataSocket slots
    # Strict default keeps INDEX_GG4_DESK index-only; opt-in flag unlocks read-only constituents
    monkeypatch.delenv("GG4_CONSTITUENT_CONTEXT", raising=False)
    assert allows_context_symbol("NSE:HDFCBANK-EQ") is False
    monkeypatch.setenv("GG4_CONSTITUENT_CONTEXT", "1")
    assert allows_context_symbol("NSE:HDFCBANK-EQ") is True
    assert allows_context_symbol("NSE:ZOMATO-EQ") is False
    assert allows_context_symbol("MCX:CRUDEOIL") is False
