"""Wave 24 tests: live wiring of smart exits/unified regime/credit safety/drawdown throttle,
bounded gamma_blast snapshot cache, single-pass AMT dPOC, and vectorized volume_profile."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd


def test_vectorized_volume_profile_matches_reference_loop():
    from analysis.volume_profile import compute_volume_profile

    rng = np.random.default_rng(42)
    n = 60
    base = 25000.0 + np.cumsum(rng.normal(0, 15, n))
    lows = base - rng.uniform(2, 20, n)
    highs = base + rng.uniform(2, 20, n)
    vols = rng.uniform(500, 50000, n)
    vols[5] = np.nan
    vols[9] = 0.0
    lows[12] = np.nan
    df = pd.DataFrame(
        {"open": base, "high": highs, "low": lows, "close": base + 1.0, "volume": vols}
    )

    num_bins = 12
    poc, vah, val, buckets = compute_volume_profile(df, num_bins=num_bins)
    assert len(buckets) == num_bins
    assert val <= poc <= vah

    # Reference O(N * B) loop verification
    min_p = float(np.nanmin(lows))
    max_p = float(np.nanmax(highs))
    bin_size = (max_p - min_p) / num_bins
    ref_bins = np.zeros(num_bins, dtype=np.float64)
    for i in range(n):
        if np.isnan(lows[i]) or np.isnan(highs[i]) or np.isnan(vols[i]) or vols[i] <= 0:
            continue
        sb = int(np.clip((lows[i] - min_p) / bin_size, 0, num_bins - 1))
        eb = int(np.clip((highs[i] - min_p) / bin_size, 0, num_bins - 1))
        vpb = vols[i] / max(1, eb - sb + 1)
        for b in range(sb, eb + 1):
            ref_bins[b] += vpb
    ref_poc_idx = int(np.argmax(ref_bins))
    ref_poc = round(min_p + (ref_poc_idx + 0.5) * bin_size, 2)
    assert abs(poc - ref_poc) < 1e-6
    got_vols = np.array([b.volume for b in buckets], dtype=np.float64)
    assert np.allclose(got_vols, ref_bins, rtol=1e-4, atol=0.02)


def test_gamma_blast_snapshot_cache_is_bounded_and_resets():
    from engine.detectors import gamma_blast as gb

    gb.reset_all()
    assert len(gb._STRIKE_OI_SNAPSHOTS) == 0
    for i in range(4150):
        gb._STRIKE_OI_SNAPSHOTS[f"TEST_{i}_CE"] = (float(1000 + i), 10000 + i, 500 + i)
    assert len(gb._STRIKE_OI_SNAPSHOTS) == 4096
    assert gb._STRIKE_OI_SNAPSHOTS.get("TEST_0_CE") is None
    assert gb._STRIKE_OI_SNAPSHOTS.get("TEST_4149_CE") == (5149.0, 14149, 4649)
    gb.reset_all()
    assert len(gb._STRIKE_OI_SNAPSHOTS) == 0


def test_level_state_machine_computes_dpoc_once_per_eval():
    from engine.level_state_machine import evaluate_symbol_stage

    idx = pd.date_range("2026-12-18 09:15", periods=40, freq="5min")
    c = 25000.0 + np.linspace(0, 80, 40)
    df = pd.DataFrame(
        {"open": c - 2, "high": c + 8, "low": c - 8, "close": c, "volume": np.full(40, 25000.0)},
        index=idx,
    )
    calls = {"n": 0}
    from analysis import volume_profile as vp

    orig = vp.compute_developing_poc_migration

    def _spy(*args, **kwargs):
        calls["n"] += 1
        return orig(*args, **kwargs)

    with patch("analysis.volume_profile.compute_developing_poc_migration", side_effect=_spy):
        st = evaluate_symbol_stage("NIFTY", df, skip_normalization=True)

    assert st is not None
    assert calls["n"] == 1


def test_trade_lifecycle_smart_exit_advisories_and_honesty():
    from engine.lifecycle.trade_lifecycle_manager import TradeLifecycleManager

    mgr = TradeLifecycleManager()
    audit_events: list[str] = []

    def _record_audit(evt, *_a, **_kw):
        audit_events.append(evt)

    # Case 1: missing optional inputs -> zero fabricated advisories
    bare_alert = SimpleNamespace(
        symbol="NIFTY",
        direction="BULLISH",
        contract_symbol="NSE:NIFTY26DEC25000CE",
        option_type="CE",
        strike=25000.0,
        underlying_spot=25000.0,
        metrics={},
        actionable_plan={},
        record_audit=_record_audit,
    )
    mgr._attach_smart_exit_advisories(
        bare_alert, cur_quote_ltp=120.0, eval_res=SimpleNamespace(pnl_pct=-2.0)
    )
    assert "smart_exit_advisory" not in bare_alert.metrics
    assert audit_events == []

    # Case 2: real wall + IV crush + 0DTE inputs -> attaches advisories & audits transitions
    opt_alert = SimpleNamespace(
        symbol="NIFTY",
        direction="BULLISH",
        contract_symbol="NSE:NIFTY26DEC25000CE",
        option_type="CE",
        strike=25000.0,
        underlying_spot=24995.0,
        metrics={
            "opposing_oi_wall": 25000.0,
            "atr_15m": 40.0,
            "net_gex_regime": "NEGATIVE",
            "opposing_wall_oi_change": -50000,
            "mlofi_aligned": True,
            "entry_iv": 20.0,
            "current_iv": 15.0,
            "is_0dte": True,
        },
        actionable_plan={"option_plan": {"iv": 20.0}},
        record_audit=_record_audit,
    )
    with patch(
        "engine.expiry_vwap_tracker.datetime",
        wraps=datetime,
    ):
        mgr._attach_smart_exit_advisories(
            opt_alert, cur_quote_ltp=110.0, eval_res=SimpleNamespace(pnl_pct=-8.0)
        )
    adv = opt_alert.metrics["smart_exit_advisory"]
    assert adv["wall_exit"]["action"] == "TRAIL_THROUGH_WALL"
    assert adv["iv_crush"]["status"] == "IV_CRUSH_EXIT"
    assert "SMART_EXIT_WALL_EXIT_TRAIL_THROUGH_WALL" in audit_events
    assert "SMART_EXIT_IV_CRUSH_IV_CRUSH_EXIT" in audit_events


def test_defined_risk_spread_attaches_credit_safety_check():
    from engine.defined_risk_spreads import build_defined_risk_spread

    # Missing live chain quotes on credit spread must fail closed credit_safety.approved=False
    sp = build_defined_risk_spread("NIFTY", 25000.0, "BULL_PUT_SPREAD", dte=3, iv=0.14)
    assert sp.credit_safety is not None
    assert sp.credit_safety["approved"] is False
    assert "missing live two-sided BBO" in sp.credit_safety["reason"]
