"""Wave 22 tests: SSVI live wiring, unified sweep mirror symmetry, MicroAcceptance,
reconciled OMS fill-ledger CB writer, correlated cluster headroom, ACI sync, and drift env hygiene.
"""

from __future__ import annotations

import os
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest


def _make_ohlcv(prices: list[float], *, vol: float = 2500.0) -> pd.DataFrame:
    idx = pd.date_range("2026-12-18 09:15", periods=len(prices), freq="5min")
    rows = []
    for p in prices:
        rows.append(
            {
                "open": p - 2.0,
                "high": p + 6.0,
                "low": p - 6.0,
                "close": p,
                "volume": vol,
            }
        )
    return pd.DataFrame(rows, index=idx)


def test_fit_ssvi_surface_for_chain_and_shadow_v2_hydration(monkeypatch):
    """quant_shadow_v2 attaches SSVI surface & RAM bars/chain when caller passes bare alert."""
    from engine.quant_shadow_telemetry import attach_quant_shadow_telemetry

    spot = 24000.0
    chain = [
        SimpleNamespace(
            strike=23600.0,
            option_type="PE",
            iv=15.4,
            ltp=110.0,
            bid=109.0,
            ask=111.0,
            dte=4,
            oi=50000,
        ),
        SimpleNamespace(
            strike=23800.0,
            option_type="PE",
            iv=14.5,
            ltp=165.0,
            bid=164.0,
            ask=166.0,
            dte=4,
            oi=60000,
        ),
        SimpleNamespace(
            strike=24000.0,
            option_type="CE",
            iv=13.5,
            ltp=220.0,
            bid=219.0,
            ask=221.0,
            dte=4,
            oi=80000,
        ),
        SimpleNamespace(
            strike=24000.0,
            option_type="PE",
            iv=13.6,
            ltp=195.0,
            bid=194.0,
            ask=196.0,
            dte=4,
            oi=82000,
        ),
        SimpleNamespace(
            strike=24200.0,
            option_type="CE",
            iv=13.1,
            ltp=125.0,
            bid=124.0,
            ask=126.0,
            dte=4,
            oi=70000,
        ),
        SimpleNamespace(
            strike=24400.0, option_type="CE", iv=13.3, ltp=65.0, bid=64.0, ask=66.0, dte=4, oi=65000
        ),
    ]
    bars = _make_ohlcv([23950 + i * 3.0 for i in range(25)])
    monkeypatch.setattr("engine.market_data_bus.get_ohlcv_cached_first", lambda *a, **k: bars)
    monkeypatch.setattr(
        "market.oc_manager.get_oc_manager",
        lambda: SimpleNamespace(get_cached_chain=lambda sym: chain),
    )

    alert = SimpleNamespace(
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        underlying_spot=spot,
        ltp=spot,
        dte=4,
        confidence=84,
        details={},
        metrics={"tod_rvol": 1.9, "vix": 13.8, "vrp": -1.2},
    )
    snap = attach_quant_shadow_telemetry(alert)
    assert snap is not None
    assert snap["ssvi"] is not None
    assert snap["ssvi"]["status"] == "AVAILABLE"
    assert snap["ssvi"]["butterfly_arbitrage_free"] is True
    assert snap["bocpd"] is not None
    assert snap["spot_shifted_gex"] is not None


def test_unified_sweep_bull_bear_mirror_symmetry():
    """Unified sweep produces symmetric Bull/Bear setups on exact mirror OHLCV data."""
    from engine.detectors.unified_sweep import detect_unified_liquidity_sweep

    base = [1000.0] * 18
    # Bullish spring below 994.0 -> wick down to 989.5, closes at 998.0
    bull_df = _make_ohlcv(base + [1000.0, 998.0])
    bull_df.iloc[-1, bull_df.columns.get_loc("open")] = 995.0
    bull_df.iloc[-1, bull_df.columns.get_loc("low")] = 989.5
    bull_df.iloc[-1, bull_df.columns.get_loc("high")] = 999.0
    bull_df.iloc[-1, bull_df.columns.get_loc("close")] = 998.0

    # Exact Bearish mirror across spot=1000 -> sweeps above 1006.0 to 1010.5, closes 1002.0
    bear_df = _make_ohlcv(base + [1000.0, 1002.0])
    bear_df.iloc[-1, bear_df.columns.get_loc("open")] = 1005.0
    bear_df.iloc[-1, bear_df.columns.get_loc("high")] = 1010.5
    bear_df.iloc[-1, bear_df.columns.get_loc("low")] = 1001.0
    bear_df.iloc[-1, bear_df.columns.get_loc("close")] = 1002.0

    bull_a = detect_unified_liquidity_sweep(
        "TESTEQ", bull_df, mode="TURTLE_SOUP_SWEEP", ltp=998.0, option_resolver_fn=lambda **k: None
    )
    bear_a = detect_unified_liquidity_sweep(
        "TESTEQ", bear_df, mode="TURTLE_SOUP_SWEEP", ltp=1002.0, option_resolver_fn=lambda **k: None
    )
    assert bull_a is not None and bear_a is not None
    assert bull_a.direction == "BULLISH"
    assert bear_a.direction == "BEARISH"
    assert abs(bull_a.trigger_level - bull_a.stop_loss) == pytest.approx(
        abs(bear_a.stop_loss - bear_a.trigger_level), rel=1e-4
    )


def test_cross_asset_lead_lag_usdinr_short_symmetry():
    """USDINR depreciation on positive-beta IT exporter vetoes short entries symmetrically."""
    from market.cross_asset_lead_lag import CrossAssetLeadLagSentinel

    sentinel = CrossAssetLeadLagSentinel()
    sentinel.update_pulses(usdinr_delta_pct=0.30, crude_delta_pct=0.0)
    res = sentinel.evaluate_lead_lag_shock("TCS", "BEARISH")
    assert res.status == "HEADWIND_VETO"
    assert res.veto_recommended is True


def test_compute_spread_mandate_spot_limit_scales_with_vix_and_spot():
    """Volatility-normalized spread limit scales smoothly across NIFTY/SENSEX and VIX."""
    from config.quant_policy import compute_spread_mandate_spot_limit

    lim_nifty_calm = compute_spread_mandate_spot_limit(24000.0, live_vix=12.0)
    lim_nifty_high = compute_spread_mandate_spot_limit(24000.0, live_vix=24.0)
    lim_sensex_calm = compute_spread_mandate_spot_limit(80000.0, live_vix=12.0)
    assert lim_nifty_calm is not None and lim_nifty_high is not None and lim_sensex_calm is not None
    assert lim_nifty_high == pytest.approx(2.0 * lim_nifty_calm, rel=0.02)
    assert lim_sensex_calm > 2.5 * lim_nifty_calm


def test_micro_acceptance_feed_promotes_and_blocks_toxic_vpin(monkeypatch):
    """PRIMED setup promotes on 15S+MLOFI acceptance and blocks on toxic VPIN or chase."""
    from engine.micro_acceptance_feed import evaluate_primed_micro_acceptance

    monkeypatch.setattr(
        "engine.streaming_screener.verify_finalist_seconds_acceptance",
        lambda *a, **k: {"status": "AVAILABLE", "accepted": True},
    )
    fake_book = SimpleNamespace(compute_mlofi_bands=lambda: {"mlofi_composite": 0.25})
    alert_ok = SimpleNamespace(
        symbol="NIFTY",
        direction="BULLISH",
        stage="PRIMED",
        trigger_level=24000.0,
        no_chase_boundary=24050.0,
        metrics={"vpin": 0.35},
    )
    res_ok = evaluate_primed_micro_acceptance(alert_ok, spot=24015.0, depth_book=fake_book)
    assert res_ok.promoted is True
    assert res_ok.status == "PROMOTED"

    alert_toxic = SimpleNamespace(
        symbol="NIFTY",
        direction="BULLISH",
        stage="PRIMED",
        trigger_level=24000.0,
        no_chase_boundary=24050.0,
        metrics={"vpin": 0.78},
    )
    res_tox = evaluate_primed_micro_acceptance(alert_toxic, spot=24015.0, depth_book=fake_book)
    assert res_tox.promoted is False
    assert res_tox.status == "BLOCKED"


def test_circuit_breaker_reconciled_fill_ledger_writer(tmp_path):
    """Verified broker outcomes graduate ONLY via persisted DB fills (never bare string provenance)."""
    from engine.detector_circuit_breaker import DetectorCircuitBreaker

    db_p = tmp_path / "oms.db"
    with sqlite3.connect(str(db_p)) as conn:
        conn.execute(
            "CREATE TABLE orders_ledger (order_id TEXT PRIMARY KEY, symbol TEXT, status TEXT, filled_quantity REAL, account_id TEXT)"
        )
        conn.execute(
            "CREATE TABLE execution_fills (fill_id TEXT PRIMARY KEY, order_id TEXT, account_id TEXT)"
        )
        for i in range(6):
            oid = f"ORD-{i}"
            conn.execute(
                "INSERT INTO orders_ledger VALUES (?, 'NIFTY', 'FILLED_LIVE', 65, 'ACCT-1')",
                (oid,),
            )
            conn.execute("INSERT INTO execution_fills VALUES (?, ?, 'ACCT-1')", (f"F-{i}", oid))

    cb = DetectorCircuitBreaker(ledger_file=tmp_path / "cb.json", min_samples=5)
    # Direct VERIFIED_BROKER_FILL label stays blocked
    with pytest.raises(ValueError, match="reconciled fill-ledger"):
        cb.record_outcome(
            "AL-1", "NIFTY", "ORB_BREAKOUT", "WIN", 2.0, provenance="VERIFIED_BROKER_FILL"
        )
    # Missing DB order fails closed
    with pytest.raises(ValueError, match="not found"):
        cb.record_reconciled_fill_outcome(
            alert_id="AL-BAD",
            order_id="NOPE",
            realized_r=2.0,
            alert_type="ORB_BREAKOUT",
            db_path=db_p,
        )
    # Persisted reconciled fills calibrate cleanly -> HEALTHY
    for i in range(5):
        r_val = 2.0 if i < 4 else -1.0
        m = cb.record_reconciled_fill_outcome(
            alert_id=f"AL-{i}",
            order_id=f"ORD-{i}",
            realized_r=r_val,
            alert_type="ORB_BREAKOUT",
            db_path=db_p,
        )
    assert m.calibration_status == "CALIBRATED"
    assert m.status == "HEALTHY"
    assert m.half_kelly > 0.0


def test_correlated_cluster_headroom_and_aci_sync_idempotency(tmp_path):
    """Correlated beta cluster caps stacked risk; ACI nightly sync processes episodes once."""
    from engine.meta_labeler import load_aci_state
    from engine.portfolio_greeks import check_correlated_cluster_headroom
    from engine.statistical_governance import sync_aci_from_recent_outcomes

    open_pos = [
        {"symbol": "NIFTY", "direction": "BULLISH", "risk_pct": 0.9},
        {"symbol": "BANKNIFTY", "direction": "BULLISH", "risk_pct": 0.8},
    ]
    h = check_correlated_cluster_headroom(
        "HDFCBANK", "BULLISH", 0.6, open_pos, max_cluster_risk_pct=2.0
    )
    assert h["allowed"] is True
    assert h["adjusted_risk_pct"] == pytest.approx(0.3, abs=1e-4)

    h_full = check_correlated_cluster_headroom(
        "SENSEX",
        "BULLISH",
        0.5,
        open_pos + [{"symbol": "HDFCBANK", "direction": "BULLISH", "risk_pct": 0.3}],
        max_cluster_risk_pct=2.0,
    )
    assert h_full["allowed"] is False

    alerts_db = tmp_path / "alerts.db"
    with sqlite3.connect(str(alerts_db)) as conn:
        conn.execute(
            "CREATE TABLE conformal_predictions (obs_id TEXT PRIMARY KEY, y_obs REAL, p_lower REAL, p_upper REAL, regime TEXT, sleeve TEXT, recorded_at TEXT)"
        )
        conn.execute(
            "INSERT INTO conformal_predictions VALUES ('CP-1', 0.5, 0.2, 0.8, 'VOLATILE', NULL, '2026-12-20T15:35:00')"
        )
        conn.execute(
            "INSERT INTO conformal_predictions VALUES ('CP-2', 0.9, 0.1, 0.5, 'BALANCED', NULL, '2026-12-20T15:36:00')"
        )

    aci_p = tmp_path / "aci.json"
    cnt1 = sync_aci_from_recent_outcomes(alerts_db_path=alerts_db, aci_state_path=aci_p)
    cnt2 = sync_aci_from_recent_outcomes(alerts_db_path=alerts_db, aci_state_path=aci_p)
    assert cnt1 == 2
    assert cnt2 == 0
    st = load_aci_state(aci_p)
    assert st.updates_by_regime.get("GLOBAL", 0) >= 2


def test_drift_does_not_mutate_global_env(tmp_path, monkeypatch):
    """Drift calibration persists to JSON SSOT without mutating os.environ."""
    from engine.drift import DriftReport, get_persisted_min_rr_override

    cal_p = tmp_path / "drift_calibration.json"
    monkeypatch.setenv("CHANAKYA_MIN_RR_OVERRIDE", "")
    monkeypatch.setattr("engine.drift._drift_calibration_path", lambda: cal_p)

    rep = DriftReport(
        total_trades=12,
        trades_with_outcome=12,
        recent_win_rate=25.0,
        older_win_rate=55.0,
        win_rate_trend="DECLINING",
        win_rate_delta=-30.0,
    )
    rep.apply_drift_corrections()
    assert os.environ.get("CHANAKYA_MIN_RR_OVERRIDE", "") == ""
    assert get_persisted_min_rr_override() == pytest.approx(1.6, abs=1e-4)
