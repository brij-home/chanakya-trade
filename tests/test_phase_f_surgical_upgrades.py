# -*- coding: utf-8 -*-
"""
tests/test_phase_f_surgical_upgrades.py
─────────────────────────────────────────
Deterministic Phase F exit-gate tests covering all 5 zero-duplication surgical upgrades:
  1. True intraday modal POC vs daily proxy + IST session isolation (zero cross-day bleed)
     + AMT Value Area relationship / dPOC migration / Virgin POC wiring.
  2. O(1) recursive self-exciting Hawkes kernel, stationarity guard (alpha/beta < 1),
     passive decay, ignition & exhaustion divergence across order flow & thrust detector.
  3. Stateful 4-stage Anti-FOMO pullback lifecycle + bounded TTL + stop invalidation
     + Unified Net-After-TCO Obstruction R:R veto gate.
  4. GEX missing-spot UNAVAILABLE, NULL Greek skipping, gex_assumption tag, and
     alpha/meta_model.py conformal calibration band + abstention parity.
  5. Sequential two-sided tabular CUSUM watchdog (4 streams, n>=15 warmup, state machine,
     SHADOW demotion + protective-exit preservation, drift/ops/telemetry-red wiring).
"""

from __future__ import annotations

import math
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from config.constants import IST


# ─────────────────────────────────────────────────────────────────────────────
# 1. AMT Modal POC, Session Isolation & Value Migration
# ─────────────────────────────────────────────────────────────────────────────


def test_vpoc_speedway_intraday_modal_poc_vs_daily_proxy():
    from analysis.vpoc_speedway import find_virgin_pocs

    daily_idx = pd.date_range("2026-11-10", periods=4, freq="D")
    df_daily = pd.DataFrame(
        {
            "high": [24200.0, 24350.0, 24450.0, 24500.0],
            "low": [24000.0, 24220.0, 24300.0, 24350.0],
            "close": [24100.0, 24290.0, 24380.0, 24420.0],
            "volume": [1_000_000.0, 1_100_000.0, 1_200_000.0, 1_300_000.0],
        },
        index=daily_idx,
    )

    # Fallback without intraday bars -> explicit DAILY_PROXY tag
    proxy_vpocs = find_virgin_pocs(df_daily, current_ltp=24450.0)
    assert proxy_vpocs
    assert all(v["poc_source"] == "DAILY_PROXY" for v in proxy_vpocs)
    day0_proxy = next(v for v in proxy_vpocs if v["date"] == "2026-11-10")
    assert day0_proxy["price"] == pytest.approx(24100.0, abs=0.05)

    # Supply heavy intraday volume cluster near 24030 on Day 0 (well below (H+L+C)/3=24100)
    intra_ts = pd.date_range("2026-11-10 09:15", periods=10, freq="5min", tz="Asia/Kolkata")
    df_intraday = pd.DataFrame(
        {
            "open": [24030.0] * 7 + [24160.0, 24180.0, 24100.0],
            "high": [24038.0] * 7 + [24200.0, 24195.0, 24115.0],
            "low": [24022.0] * 7 + [24150.0, 24170.0, 24090.0],
            "close": [24032.0] * 7 + [24190.0, 24180.0, 24100.0],
            "volume": [50_000.0] * 7 + [1_000.0, 1_000.0, 1_000.0],
        },
        index=intra_ts,
    )
    modal_vpocs = find_virgin_pocs(df_daily, current_ltp=24450.0, intraday_df=df_intraday)
    day0_modal = next(v for v in modal_vpocs if v["date"] == "2026-11-10")
    assert day0_modal["poc_source"] == "INTRADAY_MODAL_POC"
    assert abs(day0_modal["price"] - 24032.0) < 25.0
    assert day0_modal["price"] < 24075.0


def test_amt_session_isolation_across_multiday_gap():
    from analysis.auction_market_profile import (
        analyze_market_profile,
        classify_opening_auction_type,
        evaluate_dalton_80_percent_rule,
    )
    from engine.detectors.initial_balance import detect_initial_balance_setups

    # Yesterday session at ~23000 (wide), today session gaps up to ~24100
    d1_idx = pd.date_range("2026-11-18 09:15", periods=20, freq="5min", tz="Asia/Kolkata")
    d2_idx = pd.date_range("2026-11-19 09:15", periods=20, freq="5min", tz="Asia/Kolkata")
    d1 = pd.DataFrame(
        {
            "open": [23000.0 + i * 2.0 for i in range(20)],
            "high": [23020.0 + i * 2.0 for i in range(20)],
            "low": [22980.0 + i * 2.0 for i in range(20)],
            "close": [23010.0 + i * 2.0 for i in range(20)],
            "volume": [2000.0] * 20,
        },
        index=d1_idx,
    )
    # Today IB (first 12 bars): 24000..24100, then breaks out cleanly above IBH toward 24125
    d2_opens = [24050.0] * 12 + [24102.0 + i * 3.0 for i in range(8)]
    d2_highs = [24100.0 if i == 4 else 24070.0 for i in range(12)] + [
        24106.0 + i * 3.0 for i in range(8)
    ]
    d2_lows = [24000.0 if i == 2 else 24020.0 for i in range(12)] + [
        24098.0 + i * 3.0 for i in range(8)
    ]
    d2_closes = [24055.0] * 12 + [24104.0 + i * 3.0 for i in range(8)]
    d2_vols = [1200.0] * 12 + [3200.0] * 8
    d2 = pd.DataFrame(
        {
            "open": d2_opens,
            "high": d2_highs,
            "low": d2_lows,
            "close": d2_closes,
            "volume": d2_vols,
        },
        index=d2_idx,
    )
    multi_df = pd.concat([d1, d2])

    snap = analyze_market_profile(multi_df, symbol="NIFTY", daily_atr=150.0)
    assert snap is not None
    # Strictly isolated to day 2 (24000..24100), never bleeding day 1 (~23000)
    assert snap.ib_low == pytest.approx(24000.0, abs=0.1)
    assert snap.ib_high == pytest.approx(24100.0, abs=0.1)

    open_cls = classify_opening_auction_type(
        multi_df, pdh=23060.0, pdl=22980.0, pdc=23048.0, vah=23050.0, val=22990.0
    )
    assert open_cls["open_value_context"] == "OPEN_OUT_VALUE"

    # Dalton 80% rule must evaluate Day 2 open (24050 > prior_vah 24020), never Day 1 open (23000)
    d2_reentry = d2.copy()
    d2_reentry.iloc[-2, d2_reentry.columns.get_loc("close")] = 24010.0
    d2_reentry.iloc[-1, d2_reentry.columns.get_loc("close")] = 24005.0
    multi_reentry = pd.concat([d1, d2_reentry])
    dalton_80 = evaluate_dalton_80_percent_rule(
        multi_reentry, prior_vah=24020.0, prior_val=23920.0, prior_poc=23970.0
    )
    assert dalton_80 is not None
    assert dalton_80["direction"] == "BEARISH"

    # InitialBalance detector exposes VA relationship + dPOC migration
    alerts = detect_initial_balance_setups(
        "NIFTY",
        spot=24125.0,
        df_5m=multi_df,
        atr_14=200.0,
        ref_time=datetime(2026, 11, 19, 10, 55, tzinfo=IST),
        ignore_time_gate=True,
    )
    assert alerts
    m = alerts[0].metrics
    assert m["value_area_relationship"] == "HIGHER_VALUE"
    assert m["poc_migration"] is not None


# ─────────────────────────────────────────────────────────────────────────────
# 2. O(1) Formal Self-Exciting Hawkes Intensity & Exhaustion
# ─────────────────────────────────────────────────────────────────────────────


def test_hawkes_recursive_kernel_stationarity_decay_and_exhaustion():
    from market.order_book import BisectDepthBook, validate_hawkes_params

    # Stationarity guard eta = alpha / beta < 1
    with pytest.raises(ValueError, match="Non-stationary"):
        validate_hawkes_params(0.25, 1.20, 1.00, clamp=False)
    mu_c, alpha_c, beta_c = validate_hawkes_params(0.25, 1.50, 1.00, clamp=True)
    assert alpha_c / beta_c < 1.0

    with pytest.raises(ValueError, match="Non-stationary"):
        BisectDepthBook(hawkes_mu=0.25, hawkes_alpha=1.1, hawkes_beta=1.0, clamp_hawkes=False)

    book = BisectDepthBook(
        hawkes_mu=0.25, hawkes_alpha=0.60, hawkes_beta=1.00, hawkes_surge_threshold=2.0
    )
    # Initial baseline snapshot
    book.batch_update(
        bids=[{"price": 24000.0, "quantity": 100, "orders": 2}],
        asks=[{"price": 24001.0, "quantity": 100, "orders": 2}],
        timestamp=100.0,
    )
    # 3 rapid buy-side OFI events separated by 0.2s (volume-scaled Hawkes jump)
    ts_list = [100.2, 100.4, 100.6]
    top_depths = [100.0]
    p_bb, p_bq, p_ba, p_aq = 24000.0, 100.0, 24001.0, 100.0
    expected_r = 0.0
    for idx, ts in enumerate(ts_list, start=1):
        bb, bq = 24000.0 + idx * 0.5, float(120 + idx * 10)
        ba, aq = 24001.0 + idx * 0.5, 100.0
        top_depths.append(max(1.0, 0.5 * (bq + aq)))
        med_d = sorted(top_depths)[len(top_depths) // 2]
        delta_b = bq if bb > p_bb else (bq - p_bq if bb == p_bb else -p_bq)
        delta_a = -p_aq if ba > p_ba else (aq - p_aq if ba == p_ba else aq)
        ofi_r = delta_b - delta_a
        jump = max(0.5, min(3.0, math.log1p(abs(ofi_r) / max(1.0, med_d))))
        expected_r = expected_r * math.exp(-1.0 * 0.2) + jump
        p_bb, p_bq, p_ba, p_aq = bb, bq, ba, aq
        book.batch_update(
            bids=[{"price": bb, "quantity": int(bq), "orders": 2}],
            asks=[{"price": ba, "quantity": int(aq), "orders": 2}],
            timestamp=ts,
        )

    m_peak = book.compute_ofi_metrics(as_of=100.6)
    expected_lam_buy = 0.25 + 0.60 * expected_r
    assert m_peak["hawkes_lambda_buy"] == pytest.approx(expected_lam_buy, abs=1e-3)
    assert m_peak["hawkes_lambda_sell"] == pytest.approx(0.25, abs=1e-4)
    assert m_peak["hawkes_branching_ratio"] == pytest.approx(0.60, abs=1e-4)
    assert m_peak["hawkes_ignition"] is True
    assert m_peak["hawkes_surge_ratio"] > 2.0

    # Passive decay on read at t=103.6 (+3.0s elapsed with zero events)
    m_decayed = book.compute_ofi_metrics(as_of=103.6)
    decayed_r = expected_r * math.exp(-1.0 * 3.0)
    assert m_decayed["hawkes_lambda_buy"] == pytest.approx(0.25 + 0.60 * decayed_r, abs=1e-3)
    assert m_decayed["hawkes_surge_ratio"] < m_peak["hawkes_surge_ratio"]

    # Price presses new high while surge decays below 72% of peak -> exhaustion divergence
    book.batch_update(
        bids=[{"price": 24005.0, "quantity": 95, "orders": 2}],
        asks=[{"price": 24006.0, "quantity": 100, "orders": 2}],
        timestamp=105.0,
    )
    m_exh = book.compute_ofi_metrics(as_of=105.0)
    assert m_exh["hawkes_exhaustion_divergence"] is True


def test_hawkes_surfaced_across_order_flow_enrichment_and_thrust(monkeypatch):
    from analysis.order_flow import analyze_order_flow
    from engine.detection_context import DetectionContext
    from engine.detectors.order_book_thrust import detect_order_book_thrust
    from engine.signal_enrichment import enrich_alert_with_feature_bus
    from market.order_book import BisectDepthBook

    book = BisectDepthBook(
        hawkes_mu=0.25, hawkes_alpha=0.60, hawkes_beta=1.00, hawkes_surge_threshold=1.8
    )
    for k in range(5):
        book.batch_update(
            bids=[{"price": 100.0 + k * 0.2, "quantity": 500 + k * 50, "orders": 4}],
            asks=[{"price": 100.2 + k * 0.2, "quantity": 100, "orders": 2}],
            timestamp=1000.0 + k * 0.2,
        )

    # 1. analysis/order_flow.py
    with (
        patch("market.order_book.get_depth_book", return_value=book),
        patch("market.quotes.get_ltp", return_value=101.0),
        patch("market.history.get_historical_data", return_value=None),
    ):
        snap = analyze_order_flow("RELIANCE")
    assert snap.hawkes_lambda_buy > snap.hawkes_lambda_sell
    assert snap.hawkes_ignition is True
    assert snap.to_dict()["hawkes_surge_ratio"] > 1.8

    # 2. engine/signal_enrichment.py
    alert = SimpleNamespace(
        symbol="RELIANCE",
        contract_symbol="",
        exchange="NSE",
        segment="EQUITY",
        ltp=101.0,
        direction="BULLISH",
        metrics={},
    )
    enrich_df = _make_5m_series([100.0 + i * 0.05 for i in range(20)])
    with patch("market.order_book.get_depth_book", return_value=book):
        enrich_alert_with_feature_bus(alert, df_5m=enrich_df)
    assert alert.metrics["hawkes_ignition"] is True
    assert alert.metrics["hawkes_lambda_buy"] > alert.metrics["hawkes_lambda_sell"]

    # 3. engine/detectors/order_book_thrust.py
    ctx = DetectionContext(
        symbol="NSE:RELIANCE-EQ",
        canonical_symbol="RELIANCE",
        exchange="NSE",
        segment="EQUITY",
        ltp=101.0,
        vwap=100.5,
        extra_metrics={
            "depth_50": {
                "bids": [{"price": 100.9, "quantity": 600}],
                "asks": [{"price": 101.0, "quantity": 100}],
                "tbq": 1500,
                "tsq": 300,
                "obi_50": 0.67,
                "density_score": 35.0,
                "bid_walls": [{"price": 100.8, "strength": "STRONG"}],
                "ask_walls": [],
                "strongest_bid_wall": {"price": 100.8, "strength": "STRONG"},
            }
        },
    )
    with patch("market.order_book.get_depth_book", return_value=book):
        thrust_alerts = detect_order_book_thrust(ctx)
    assert thrust_alerts
    assert thrust_alerts[0].metrics["hawkes_ignition"] is True
    assert thrust_alerts[0].metrics["hawkes_branching_ratio"] == pytest.approx(0.60, abs=1e-4)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Stateful 4-Stage Anti-FOMO Pullback & Unified Obstruction R:R Gate
# ─────────────────────────────────────────────────────────────────────────────


def _make_5m_series(closes: list[float], vols: list[float] | None = None) -> pd.DataFrame:
    n = len(closes)
    idx = pd.date_range("2026-11-19 09:15", periods=n, freq="5min", tz="Asia/Kolkata")
    v = vols if vols is not None else [1000.0] * n
    opens = [closes[0]] + closes[:-1]
    highs = [max(o, c) + 6.0 for o, c in zip(opens, closes)]
    lows = [min(o, c) - 6.0 for o, c in zip(opens, closes)]
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": v},
        index=idx,
    )


def test_stateful_4stage_antifomo_lifecycle_and_ttl_and_invalidation():
    from engine.level_state_machine import evaluate_symbol_stage

    dl = {"pdh": 25100.0, "pdl": 24800.0, "pdc": 24950.0}
    base = [25050.0 + i * 1.5 for i in range(19)]

    # 1. WATCH -> ARMED
    st_watch = evaluate_symbol_stage(
        "NIFTY", _make_5m_series(base + [25088.0, 25090.5]), daily_levels=dl
    )
    assert st_watch is not None and st_watch.stage == "WATCH"
    st_armed = evaluate_symbol_stage(
        "NIFTY",
        _make_5m_series(base + [25094.0, 25097.5]),
        daily_levels=dl,
        previous_state=st_watch,
    )
    assert st_armed is not None and st_armed.stage == "ARMED"

    # 2. Stretch beyond no_chase_atr -> EXTENDED_NO_CHASE -> PULLBACK_STALKING
    st_ext = evaluate_symbol_stage(
        "NIFTY",
        _make_5m_series(base + [25097.5, 25114.0]),
        daily_levels=dl,
        previous_state=st_armed,
    )
    assert st_ext is not None and st_ext.stage == "EXTENDED_NO_CHASE"

    st_stalk = evaluate_symbol_stage(
        "NIFTY", _make_5m_series(base + [25114.0, 25116.0]), daily_levels=dl, previous_state=st_ext
    )
    assert st_stalk is not None and st_stalk.stage == "PULLBACK_STALKING"
    assert st_stalk.stalk_bars == 1

    # 3. Low-volume retest into pullback band with Hawkes confirmation -> RETEST_CONFIRMED
    retest_vols = [1500.0] * 19 + [600.0, 500.0]
    st_retest = evaluate_symbol_stage(
        "NIFTY",
        _make_5m_series(base + [25101.0, 25100.2], vols=retest_vols),
        daily_levels=dl,
        depth_metrics={"status": "LIVE", "hawkes_imbalance": 0.45, "obi_50": 0.35},
        previous_state=st_stalk,
    )
    assert st_retest is not None and st_retest.stage == "RETEST_CONFIRMED"

    # 4. Follow-through -> TRIGGERED (open air)
    trig_vols = [1200.0] * 19 + [600.0, 2400.0]
    st_trig = evaluate_symbol_stage(
        "NIFTY",
        _make_5m_series(base + [25099.5, 25103.0], vols=trig_vols),
        daily_levels=dl,
        depth_metrics={"status": "LIVE", "hawkes_imbalance": 0.55, "obi_50": 0.40},
        previous_state=st_retest,
    )
    assert st_trig is not None and st_trig.stage == "TRIGGERED"

    # 5. Bounded TTL expiry from PULLBACK_STALKING
    st_ttl = st_stalk
    for step in range(5):
        st_ttl = evaluate_symbol_stage(
            "NIFTY",
            _make_5m_series(base + [25114.0, 25115.0 + step * 0.5]),
            daily_levels=dl,
            previous_state=st_ttl,
            max_stalk_bars=3,
        )
        assert st_ttl is not None
        if st_ttl.stage == "EXPIRED_STALK":
            break
    assert st_ttl.stage == "EXPIRED_STALK"

    # 6. Structural stop violation while stalking -> immediate INVALIDATED
    st_inv = evaluate_symbol_stage(
        "NIFTY",
        _make_5m_series(base + [25085.0, float(st_stalk.stop_loss) - 2.0]),
        daily_levels=dl,
        previous_state=st_stalk,
    )
    assert st_inv is not None and st_inv.stage == "INVALIDATED"


def test_unified_obstruction_gate_vetoes_low_net_rr_after_tco_and_spread():
    from engine.level_state_machine import evaluate_symbol_stage

    # GEX Call Wall right overhead (25115 vs PDH breakout at 25103) chokes Net R:R well below 1.8
    dl = {"pdh": 25100.0, "pdl": 24800.0, "pdc": 24950.0}
    base = [25050.0 + i * 1.5 for i in range(19)]
    vols = [1200.0] * 19 + [1200.0, 2500.0]
    df_trig = _make_5m_series(base + [25097.5, 25103.0], vols=vols)
    gex_wall = {"regime": "POSITIVE", "call_wall": 25115.0, "put_wall": 24700.0}

    st_blocked = evaluate_symbol_stage(
        "NIFTY",
        df_trig,
        daily_levels=dl,
        gex_snapshot=gex_wall,
        depth_metrics={"status": "LIVE", "spread": 2.5, "hawkes_imbalance": 0.4, "obi_50": 0.35},
        min_net_rr_after_tco=1.8,
    )
    assert st_blocked is not None
    assert st_blocked.stage == "VETOED"
    assert (
        st_blocked.veto_reason is not None and "OBSTRUCTION_NET_RR_VETO" in st_blocked.veto_reason
    )
    assert st_blocked.net_rr_after_tco is not None and st_blocked.net_rr_after_tco < 1.8


# ─────────────────────────────────────────────────────────────────────────────
# 4. GEX Hardening & alpha/meta_model Conformal Parity
# ─────────────────────────────────────────────────────────────────────────────


def test_gex_rejects_missing_spot_skips_null_greeks_and_tags_assumption():
    from analysis.gex import get_gex_analysis

    null_contract = SimpleNamespace(strike=24000.0, option_type="CE", oi=10000, iv=None, gamma=None)
    valid_ce = SimpleNamespace(strike=24200.0, option_type="CE", oi=50000, iv=14.5, last_price=95.0)
    valid_pe = SimpleNamespace(
        strike=24200.0, option_type="PE", oi=45000, iv=15.0, last_price=110.0
    )

    # Missing live spot MUST return UNAVAILABLE (no strike-average fallback!)
    with (
        patch("market.quotes.get_ltp", return_value=0.0),
        patch("market.quotes.get_quote", return_value={}),
        patch("market.options.get_options_chain", return_value=[valid_ce, valid_pe]),
    ):
        missing = get_gex_analysis("NIFTY")
    assert missing["status"] == "UNAVAILABLE"
    assert missing["gex_assumption"] == "DEALER_LONG_CALL_SHORT_PUT_PROXY"

    # With spot present: NULL-Greek strike (24000) skipped without zero-fill, valid strike retained
    with (
        patch("market.quotes.get_ltp", return_value=24200.0),
        patch("market.options.get_options_chain", return_value=[null_contract, valid_ce, valid_pe]),
    ):
        res = get_gex_analysis("NIFTY")
    assert res["status"] == "ok"
    assert res["gex_assumption"] == "DEALER_LONG_CALL_SHORT_PUT_PROXY"
    assert res["skipped_null_greek_strikes"] == 1
    assert [s["strike"] for s in res["strikes"]] == [24200.0]


def test_alpha_meta_model_conformal_band_and_abstain_parity():
    from alpha.meta_model import score_sleeve_with_lgbm, train_lgbm_purged_meta_model

    rng = np.random.default_rng(7)
    base_ts = pd.date_range("2026-01-01 09:30", periods=140, freq="1D")
    records = []
    for i in range(140):
        rvol = float(rng.uniform(0.6, 2.8))
        vrp = float(rng.uniform(-4.0, 8.0))
        lead = float(rng.uniform(-1.5, 1.5))
        is_win = rng.random() < (0.85 if (rvol > 1.6 and lead > 0.2) else 0.22)
        records.append(
            {
                "timestamp": base_ts[i].isoformat(),
                "features": {"tod_rvol": rvol, "vrp": vrp, "constituent_lead_impulse": lead},
                "net_r": float(rng.uniform(1.1, 2.2)) if is_win else -float(rng.uniform(0.8, 1.1)),
            }
        )
    art = train_lgbm_purged_meta_model(records, n_splits=4, purge_bars=5, embargo_bars=5)
    assert art.status == "CALIBRATED"

    # Borderline/ambiguous feature setup triggers conformal uncertainty abstention
    ambig = score_sleeve_with_lgbm(
        {"tod_rvol": 1.0, "vrp": 0.0, "constituent_lead_impulse": -0.2, "rv_20": 28.0},
        artifact=art,
        entry_price=150.0,
        lot_size=65,
        risk_inr_per_lot=2500.0,
    )
    assert ambig.conformal_p_lower is not None
    assert ambig.conformal_p_upper is not None
    assert ambig.conformal_p_lower <= ambig.calibrated_win_probability <= ambig.conformal_p_upper
    assert ambig.conformal_uncertainty == pytest.approx(
        ambig.conformal_p_upper - ambig.conformal_p_lower, abs=1e-4
    )
    if ambig.abstain_recommended:
        assert ambig.recommended_lots == 0
        assert ambig.cost_gate_passed is False
        assert "CONFORMAL_ABSTAIN" in ambig.reason


# ─────────────────────────────────────────────────────────────────────────────
# 5. Sequential Tabular CUSUM Watchdog & Telemetry Wiring
# ─────────────────────────────────────────────────────────────────────────────


def test_cusum_watchdog_state_machine_warmup_and_protective_exit_safety(monkeypatch):
    from engine.cusum_watchdog import (
        STREAM_EXECUTION_SLIPPAGE_DRAG,
        STREAM_HIT_RATE_REGIME_MISMATCH,
        STREAM_META_BRIER_ERROR,
        STREAM_REALIZED_NET_R,
        CusumWatchdog,
        apply_cusum_to_candidate_alert,
    )

    wd = CusumWatchdog(auto_persist=False, default_min_warmup=15)
    wd.configure_stream(
        "ORB_BREAKOUT",
        STREAM_REALIZED_NET_R,
        mu_0=0.40,
        sigma_0=0.50,
        k=0.5,
        h=4.5,
        min_warmup=15,
        tail="LOWER",
    )

    # Warmup guard: extreme negative Net-R for first 14 ticks stays NORMAL (n < 15)
    for i in range(14):
        st = wd.update("ORB_BREAKOUT", STREAM_REALIZED_NET_R, -1.2, record_id=f"w-{i}")
        assert st.state == "NORMAL"
    assert st.sample_count == 14

    # 15th sample unlocks alarm -> ALARM_THROTTLED on lower-tail S_neg >= h
    st_alarm = wd.update("ORB_BREAKOUT", STREAM_REALIZED_NET_R, -1.2, record_id="w-14")
    assert st_alarm.state == "ALARM_THROTTLED"
    assert st_alarm.s_neg >= 4.5

    # Entry candidate alert gets downweighted + SHADOW-demoted
    entry_alert = SimpleNamespace(
        alert_id="aa-orb-nifty-20261207",
        alert_type="ORB_BREAKOUT",
        stage="IGNITED",
        confidence=84,
        environment="PAPER",
        metrics={"sleeve": "MOMENTUM"},
    )
    gov_res = apply_cusum_to_candidate_alert(entry_alert, watchdog=wd)
    assert gov_res["demoted_to_shadow"] is True
    assert entry_alert.metrics["shadow_only"] is True
    assert entry_alert.environment == "SHADOW"
    assert entry_alert.confidence < 84

    # Protective exit alerts are NEVER suppressed or demoted to SHADOW
    exit_alert = SimpleNamespace(
        alert_id="aa-exit-nifty-20261207",
        alert_type="STOP_LOSS",
        stage="INVALIDATED",
        confidence=100,
        environment="PAPER",
        is_invalidated=True,
        metrics={"is_exit": True},
    )
    exit_res = apply_cusum_to_candidate_alert(exit_alert, watchdog=wd)
    assert exit_res["protective_exit_preserved"] is True
    assert exit_res["demoted_to_shadow"] is False
    assert "shadow_only" not in exit_alert.metrics

    # Cooldown recovery path: ALARM_THROTTLED -> COOLDOWN -> NORMAL
    st_cd = wd.step_cooldown("ORB_BREAKOUT", STREAM_REALIZED_NET_R, decay_factor=0.3)
    assert st_cd.state == "COOLDOWN"
    for _ in range(6):
        st_cd = wd.step_cooldown("ORB_BREAKOUT", STREAM_REALIZED_NET_R, decay_factor=0.3)
    assert st_cd.state == "NORMAL"

    # Upper-tail Brier & TCO slippage ingestion & two-sided regime mismatch stream
    for i in range(18):
        wd.update("META", STREAM_META_BRIER_ERROR, 0.35, record_id=f"b-{i}")
        wd.update("REGIME", STREAM_HIT_RATE_REGIME_MISMATCH, 0.75, record_id=f"r-{i}")
    assert wd.get_detector_governance("META")["state"] == "ALARM_THROTTLED"
    assert wd.get_detector_governance("REGIME")["state"] == "ALARM_THROTTLED"

    fake_tco = {
        "records": [
            {
                "tco_id": f"tco-{i}",
                "symbol": "NIFTY",
                "arrival_price": 100.0,
                "quantity": 65,
                "slippage_inr": 200.0,  # ~30.8 bps vs 8 bps baseline
                "total_tco_bps": 40.0,
            }
            for i in range(18)
        ]
    }
    with patch("engine.order_lifecycle.summarize_execution_tco", return_value=fake_tco):
        ingested_n = wd.ingest_execution_tco_logs(limit=50)
    assert ingested_n == 18
    slip_gov = wd.get_detector_governance("NIFTY")
    assert slip_gov["state"] == "ALARM_THROTTLED"

    rep = wd.get_status_report()
    assert rep["overall_state"] == "ALARM_THROTTLED"
    assert STREAM_EXECUTION_SLIPPAGE_DRAG in rep["canonical_streams"]


def test_cusum_drift_ops_brief_and_telemetry_red_integration(monkeypatch):
    from engine.cusum_watchdog import STREAM_REALIZED_NET_R, CusumWatchdog
    from engine.drift import DriftReport
    from engine.ops_telemetry_brief import collect_readonly_fyers_ops_snapshot

    wd = CusumWatchdog(auto_persist=False, default_min_warmup=15)
    wd.configure_stream(
        "GLOBAL",
        STREAM_REALIZED_NET_R,
        mu_0=0.4,
        sigma_0=0.5,
        k=0.5,
        h=4.5,
        min_warmup=15,
        tail="LOWER",
    )
    for i in range(15):
        wd.update("GLOBAL", STREAM_REALIZED_NET_R, -1.0, record_id=f"g-{i}")

    monkeypatch.setenv("CHANAKYA_MIN_RR_OVERRIDE", "1.3")
    with (
        patch("engine.cusum_watchdog.get_cusum_watchdog", return_value=wd),
        patch("engine.drift._persist_drift_calibration"),
    ):
        corr = DriftReport(trades_with_outcome=2, win_rate_trend="STABLE").apply_drift_corrections()
    assert corr["correction_applied"] is True
    assert corr["cusum_drift"]["overall_state"] == "ALARM_THROTTLED"

    with (
        patch("engine.cusum_watchdog.get_cusum_watchdog", return_value=wd),
        patch("engine.order_lifecycle.summarize_execution_tco", return_value={"records": []}),
    ):
        ops_snap = collect_readonly_fyers_ops_snapshot()
    assert ops_snap["cusum_drift"]["overall_state"] == "ALARM_THROTTLED"

    import asyncio
    from web.api import get_system_telemetry_red

    with (
        patch("engine.cusum_watchdog.get_cusum_watchdog", return_value=wd),
        patch("engine.order_lifecycle.summarize_execution_tco", return_value={"records": []}),
    ):
        red_payload = asyncio.run(get_system_telemetry_red(window_seconds=60.0))
    assert red_payload["cusum_drift"]["overall_state"] == "ALARM_THROTTLED"


def test_ops_telemetry_snapshot_persists_options_chain_p99_and_slo_report():
    from engine.observability import get_registry
    from engine.ops_telemetry_brief import (
        collect_readonly_fyers_ops_snapshot,
        format_eod_ops_appendix,
    )

    reg = get_registry()
    reg.clear_metrics()
    try:
        for lat in (120.0, 240.0, 380.0, 910.0):
            reg.record_metric(
                "options_chain",
                latency_ms=lat,
                success=True,
                provider="fyers",
                metadata={"symbol": "NIFTY"},
            )
        snap = collect_readonly_fyers_ops_snapshot()
        assert snap["red_status"] in ("HEALTHY", "DEGRADED")
        assert "options_chain" in snap["red_session_by_journey"]
        assert snap["options_chain_p99_ms"] is not None
        assert float(snap["options_chain_p99_ms"]) >= 380.0
        assert "options_chain" in (snap["slo_report"].get("journeys") or {})
        footer = format_eod_ops_appendix(snap)
        assert "OC p99" in footer
    finally:
        reg.clear_metrics()


# ─────────────────────────────────────────────────────────────────────────────
# 5B. Fyers Dec 7, 2026 CAS Operational Parity Audit Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_fyers_dec7_cas_mis_auto_squareoff_and_bot_buffer():
    from datetime import date, time as dtime
    from market.rule_schedule import (
        bot_mis_squareoff_buffer_cutoff,
        fyers_mis_auto_squareoff,
    )

    pre = date(2026, 12, 6)
    post = date(2026, 12, 7)

    # Pre-Dec 7 equity / F&O stock reference was 15:05 IST
    assert fyers_mis_auto_squareoff(pre, is_derivative=False) == dtime(15, 5)
    assert fyers_mis_auto_squareoff(pre, is_derivative=True, is_fno_stock=True) == dtime(15, 5)

    # From Dec 7, 2026 onward: 15:20 IST for BOTH Equity/F&O stocks and F&O
    assert fyers_mis_auto_squareoff(post, is_derivative=False) == dtime(15, 20)
    assert fyers_mis_auto_squareoff(post, is_derivative=True, is_fno_stock=True) == dtime(15, 20)
    assert fyers_mis_auto_squareoff(post, is_derivative=True, is_fno_stock=False) == dtime(15, 20)

    # Internal bot square-off buffer sits strictly ahead of 15:20 IST (15:15 IST default)
    bot_t = bot_mis_squareoff_buffer_cutoff(post, is_derivative=False)
    assert bot_t < dtime(15, 20)
    assert bot_t == dtime(15, 15)


def test_pretrade_dec7_cas_blocks_sl_ioc_iceberg_and_market_modify_cancel():
    from engine.pretrade import _gate_cas_window_transition

    dt_cas_early = datetime(2026, 12, 7, 15, 34, tzinfo=IST)
    dt_cas_late = datetime(2026, 12, 7, 15, 38, tzinfo=IST)

    # 15:30-15:40: SL, SL-M, IOC, and Iceberg strictly blocked during CAS
    for ot in ("SL", "SL-M"):
        res_sl = _gate_cas_window_transition("RELIANCE", "EQ", ot, ref_dt=dt_cas_early)
        assert res_sl.passed is False
        assert res_sl.details["rule"] == "DEC7_CAS_BLOCK_SL"

    res_ioc = _gate_cas_window_transition(
        "RELIANCE", "EQ", "LIMIT", ref_dt=dt_cas_early, validity="IOC"
    )
    assert res_ioc.passed is False
    assert res_ioc.details["rule"] == "DEC7_CAS_BLOCK_IOC"

    res_ice_flag = _gate_cas_window_transition(
        "RELIANCE", "EQ", "LIMIT", ref_dt=dt_cas_early, is_iceberg=True
    )
    assert res_ice_flag.passed is False
    assert res_ice_flag.details["rule"] == "DEC7_CAS_BLOCK_ICEBERG"

    res_ice_route = _gate_cas_window_transition(
        "RELIANCE", "EQ", "LIMIT", ref_dt=dt_cas_early, routing_mode="ICEBERG", disclosed_qty=5
    )
    assert res_ice_route.passed is False

    # Regular LIMIT allowed in CAS
    assert (
        _gate_cas_window_transition("RELIANCE", "EQ", "LIMIT", ref_dt=dt_cas_early).passed is True
    )

    # 15:36-15:40: Market-order modify and cancel blocked; LIMIT modify allowed
    res_mod_mkt = _gate_cas_window_transition(
        "RELIANCE", "EQ", "MARKET", ref_dt=dt_cas_late, is_modification=True
    )
    assert res_mod_mkt.passed is False
    assert res_mod_mkt.details["rule"] == "DEC7_CAS_BLOCK_MARKET_MOD_CANCEL"

    res_cxl_mkt = _gate_cas_window_transition(
        "RELIANCE", "EQ", "MARKET", ref_dt=dt_cas_late, is_cancellation=True
    )
    assert res_cxl_mkt.passed is False
    assert res_cxl_mkt.details["rule"] == "DEC7_CAS_BLOCK_MARKET_MOD_CANCEL"

    res_mod_lmt = _gate_cas_window_transition(
        "RELIANCE", "EQ", "LIMIT", ref_dt=dt_cas_late, is_modification=True
    )
    assert res_mod_lmt.passed is True


def test_sor_stock_futures_limit_chase_clamped_to_fixed_3pct_cas_band():
    from engine.smart_order_router import execute_marketable_limit_chase

    dt_cas_fut = datetime(2026, 12, 7, 15, 35, tzinfo=IST)
    dt_regular = datetime(2026, 12, 7, 14, 0, tzinfo=IST)

    # Stock Future during 15:30-15:45 with 800 bps slippage budget -> clamped strictly to +3% (1030.0)
    seen_prices: list[float] = []
    res_buy = execute_marketable_limit_chase(
        symbol="NSE:RELIANCE26DECFUT",
        side="BUY",
        quantity=250,
        ltp=1025.0,
        ask_price=1050.0,
        reference_price=1000.0,
        segment="FUT",
        tick_size=0.05,
        max_slippage_bps=800.0,
        step_ticks=100,
        max_steps=4,
        ref_dt=dt_cas_fut,
        place_fn=lambda px, q: (
            seen_prices.append(px),
            {"order_id": "FUT1", "status": "OPEN", "filled_quantity": 0},
        )[1],
        modify_fn=lambda oid, px, q: (
            seen_prices.append(px),
            {"order_id": oid, "status": "OPEN", "filled_quantity": 0},
        )[1],
        poll_fn=lambda oid: {"order_id": oid, "status": "OPEN", "filled_quantity": 0},
        cancel_fn=lambda oid: True,
        sleep_fn=lambda _: None,
    )
    assert res_buy.cas_band_clamped is True
    assert res_buy.mpp_cap_price <= 1030.0
    assert all(px <= 1030.0 for px in seen_prices)

    # SELL side clamped to >= 970.0 (-3%)
    res_sell = execute_marketable_limit_chase(
        symbol="NSE:RELIANCE26DECFUT",
        side="SELL",
        quantity=250,
        ltp=975.0,
        bid_price=950.0,
        reference_price=1000.0,
        segment="FUT",
        tick_size=0.05,
        max_slippage_bps=800.0,
        ref_dt=dt_cas_fut,
        place_fn=lambda px, q: {
            "order_id": "FUT2",
            "status": "FILLED",
            "filled_quantity": q,
            "average_price": px,
        },
        sleep_fn=lambda _: None,
    )
    assert res_sell.cas_band_clamped is True
    assert res_sell.mpp_cap_price >= 970.0
    assert res_sell.final_limit_price >= 970.0

    # Regular hours (14:00) OR Index Future (NIFTY26DECFUT) not clamped by Stock Future 3% CAS rule
    res_reg = execute_marketable_limit_chase(
        symbol="NSE:RELIANCE26DECFUT",
        side="BUY",
        quantity=250,
        ltp=1025.0,
        ask_price=1050.0,
        reference_price=1000.0,
        segment="FUT",
        tick_size=0.05,
        max_slippage_bps=800.0,
        ref_dt=dt_regular,
        place_fn=lambda px, q: {
            "order_id": "FUT3",
            "status": "FILLED",
            "filled_quantity": q,
            "average_price": px,
        },
        sleep_fn=lambda _: None,
    )
    assert res_reg.cas_band_clamped is False
    assert res_reg.mpp_cap_price > 1030.0


def test_market_lake_distinguishes_fno_close_vs_expiry_settlement_vs_cash_cas():
    from storage.market_lake import (
        compute_expiry_settlement_vwap,
        compute_fno_daily_close_vwap,
        resolve_session_close_price,
    )

    # Build 46 x 1m bars spanning 15:00..15:45 IST on 2026-12-08
    idx = pd.date_range("2026-12-08 15:00", periods=46, freq="1min")
    # 15:00-15:14 = 100.0; 15:15-15:30 = 110.0; 15:31-15:45 = 130.0
    closes = [100.0] * 15 + [110.0] * 16 + [130.0] * 15
    df = pd.DataFrame(
        {"open": closes, "high": closes, "low": closes, "close": closes, "volume": [1000.0] * 46},
        index=idx,
    )

    # Expiry settlement VWAP strictly 15:00-15:30 (mean of 15 bars@100 + 16 bars@110 = 105.1613)
    exp_vwap = compute_expiry_settlement_vwap(df)
    assert exp_vwap == pytest.approx((15 * 100.0 + 16 * 110.0) / 31.0, abs=1e-3)

    # Non-expiring F&O daily close VWAP strictly 15:15-15:45 (16 bars@110 + 15 bars@130 = 119.6774)
    fno_vwap = compute_fno_daily_close_vwap(df)
    assert fno_vwap == pytest.approx((16 * 110.0 + 15 * 130.0) / 31.0, abs=1e-3)

    res_exp = resolve_session_close_price(df, is_derivative=True, is_expiry=True)
    assert res_exp["close_type"] == "EXPIRY_SETTLEMENT_VWAP"
    assert res_exp["window"] == "15:00-15:30"
    assert res_exp["expiry_settlement_price"] == exp_vwap

    res_fno = resolve_session_close_price(df, is_derivative=True, is_expiry=False)
    assert res_fno["close_type"] == "FNO_DAILY_CLOSE_VWAP"
    assert res_fno["window"] == "15:15-15:45"
    assert res_fno["official_close"] == fno_vwap
    assert res_fno["expiry_settlement_price"] is None

    res_cash = resolve_session_close_price(df, is_derivative=False, is_expiry=False)
    assert res_cash["close_type"] == "CASH_CAS_CLOSE"
    assert res_cash["window"] == "15:30-15:40"
    assert res_cash["expiry_settlement_price"] is None


def test_sor_plan_builders_and_mis_sweep_wire_dec7_cas_parity():
    from engine.alert_model import AutoAlert
    from engine.auto_alert_engine import AutoAlertEngine
    from engine.smart_order_router import (
        build_smart_execution_plan,
        build_twap_execution_plan,
        build_vwap_pov_execution_plan,
    )

    dt_cas_fut = datetime(2026, 12, 7, 15, 35, tzinfo=IST)
    with patch("engine.smart_order_router.get_exchange_freeze_limit", return_value=5000):
        twap_plan = build_twap_execution_plan(
            symbol="NSE:RELIANCE26DECFUT",
            side="BUY",
            total_quantity=250,
            ltp=1050.0,
            bid_price=1049.0,
            ask_price=1051.0,
            lot_size=250,
            segment="FUT",
            reference_price=1000.0,
            ref_dt=dt_cas_fut,
        )
        vwap_plan = build_vwap_pov_execution_plan(
            symbol="NSE:RELIANCE26DECFUT",
            side="BUY",
            total_quantity=250,
            ltp=1050.0,
            bid_price=1049.0,
            ask_price=1051.0,
            lot_size=250,
            segment="FUT",
            reference_price=1000.0,
            ref_dt=dt_cas_fut,
        )
        smart_plan = build_smart_execution_plan(
            symbol="NSE:RELIANCE26DECFUT",
            side="BUY",
            total_quantity=250,
            ltp=1050.0,
            bid_price=1049.0,
            ask_price=1051.0,
            lot_size=250,
            segment="FUT",
            reference_price=1000.0,
            ref_dt=dt_cas_fut,
        )
    assert twap_plan.peg_limit_price <= 1030.0
    assert vwap_plan.peg_limit_price <= 1030.0
    assert smart_plan.peg_limit_price <= 1030.0

    # AutoAlertEngine MIS square-off uses 15:15 buffer (ahead of Fyers 15:20) even for non-expiring F&O
    eng = AutoAlertEngine()
    mis_fno = AutoAlert(
        alert_id="aa-mis-fno-20261207",
        alert_type="ORB_BREAKOUT",
        symbol="RELIANCE",
        contract_symbol="NSE:RELIANCE26DECFUT",
        exchange="NFO",
        segment="FNO_STOCK",
        direction="BULLISH",
        headline="RELIANCE FUT ORB",
        summary="Intraday MIS test setup",
        time_horizon="INTRADAY",
        stage="IGNITED",
        is_live=True,
        environment="PAPER",
        ltp=1010.0,
        trigger_level=1010.0,
        stop_loss=995.0,
        target_level=1040.0,
        actionable_plan={"product": "MIS"},
    )
    eng._alerts = [mis_fno]
    with (
        patch.object(eng, "_save", return_value=None),
        patch.object(eng, "_dispatch", return_value=None),
        patch.object(eng, "_handle_alert_exit") as mock_exit,
        patch("engine.auto_alert_engine.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = datetime(2026, 12, 7, 15, 16, tzinfo=IST)
        closed = eng.sweep_intraday_eod_squareoffs()
    assert len(closed) == 1
    assert "15:15 IST cutoff reached" in mock_exit.call_args[0][1]
