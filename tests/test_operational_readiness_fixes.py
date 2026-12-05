"""Regression tests for operational readiness, provenance, and anti-over-veto fixes."""

from __future__ import annotations

import time
from datetime import datetime

import numpy as np
import pandas as pd

from config.constants import IST
from engine.alert_model import AutoAlert
from engine.alert_scrutiny import AlertScrutinyAuditor
from engine.level_state_machine import evaluate_symbol_stage
from engine.market_dynamics_governor import MarketDynamicsGovernor
from engine.quality_gate import evaluate_institutional_quality_gate
from market.fyers_rate_gate import UnifiedFyersRateGate


def test_rate_gate_single_429_recovers_from_orange_after_cooldown_and_aimd() -> None:
    """One historical 429 strike must trigger ORANGE during cooldown, then recover cleanly."""
    gate = UnifiedFyersRateGate(max_per_sec=10.0, max_per_min=360.0)
    gate.notify_rate_limited(cooldown_sec=0.5, count_strike=True, bucket="DATA")

    diag_during_cd = gate.get_diagnostics()
    assert diag_during_cd["daily_429_strikes_data"] == 1
    assert diag_during_cd["congestion_tier"] == "ORANGE"
    assert diag_during_cd["rest_of_day_block_risk"] == "ELEVATED"

    # Once cooldown clears while AIMD scale is still suppressed (< 1.0), tier softens to YELLOW.
    gate._cooldown_until = 0.0
    diag_after_cd = gate.get_diagnostics()
    assert diag_after_cd["congestion_tier"] == "YELLOW"

    # Once AIMD recovers to 1.0 under healthy utilization, tier returns to GREEN without erasing daily strike telemetry.
    gate._aimd_scale_data = 1.0
    diag_recovered = gate.get_diagnostics()
    assert diag_recovered["congestion_tier"] == "GREEN"
    assert diag_recovered["daily_429_strikes_data"] == 1


def test_market_dynamics_governor_diagnostics_flags_stale_vix_as_degraded() -> None:
    """Stale or reset VIX cache (> max_age) must report india_vix=None and DEGRADED."""
    gov = MarketDynamicsGovernor()
    gov._vix_cache = (time.time() - 3600.0, 14.5)
    diag = gov.get_diagnostics()
    assert diag["india_vix"] is None
    assert diag["status"] == "DEGRADED"
    assert diag["volatility_regime"] == "UNKNOWN"

    gov._vix_cache = (time.time(), 15.2)
    fresh_diag = gov.get_diagnostics()
    assert fresh_diag["india_vix"] == 15.2
    assert fresh_diag["status"] == "HEALTHY"


def test_level_state_machine_stop_clears_scrutiny_sub_atr_floor() -> None:
    """Structural stop computed by level_state_machine must clear scrutiny Sub-ATR Equity floor."""
    n = 40
    idx = pd.date_range("2026-12-03 09:15", periods=n, freq="5min")
    # Quiet low-ATR equity (5m ATR ~0.12% of spot) so spot*0.0026 floor is exercised.
    closes = np.full(n, 2000.0)
    closes[-2] = 2004.0
    closes[-1] = 2006.0
    bars = pd.DataFrame(
        {
            "open": closes - 0.5,
            "high": closes + 1.0,
            "low": closes - 1.0,
            "close": closes,
            "volume": np.full(n, 50000.0),
        },
        index=idx,
    )
    bars.iloc[-1, bars.columns.get_loc("volume")] = 180000.0

    stage_state = evaluate_symbol_stage(
        "RELIANCE",
        bars,
        daily_levels={"pdh": 2003.0, "pdl": 1990.0},
        as_of=datetime(2026, 12, 3, 12, 30, tzinfo=IST),
    )
    assert stage_state is not None
    assert abs(stage_state.anchor_price - stage_state.stop_loss) >= 2006.0 * 0.0025 * 0.99

    alert = AutoAlert(
        alert_id="aa-level-armed-trigger-reliance-20261203",
        alert_type="LEVEL_ARMED_TRIGGER",
        stage="ARMED",
        symbol="RELIANCE",
        exchange="NSE",
        direction=stage_state.direction,
        headline="RELIANCE PDH Breakout",
        summary="Level armed trigger test",
        ltp=float(stage_state.spot),
        trigger_level=float(stage_state.anchor_price),
        stop_loss=float(stage_state.stop_loss),
        target_level=float(stage_state.target_1),
        confidence=82,
        metrics={
            "atr_5m": float(stage_state.atr_14),
            "atr": float(stage_state.atr_14 * 4.0),
            "rvol": 2.4,
        },
        created_at="2026-12-03 12:30:00 IST",
    )
    auditor = AlertScrutinyAuditor()
    passed, reason, flags = auditor.verify_tier1_sanity(alert)
    assert "Sub-ATR Equity Noise Trap" not in reason
    assert flags.get("risk_within_bounds", True) is True


def test_quality_gate_symmetric_reversals_and_swing_floor() -> None:
    """Quality gate must allow structural bull/bear reversals and swing/positional 65-69 scores."""
    bear_top_rev = AutoAlert(
        alert_id="aa-top-reversal-nifty-20261203",
        alert_type="TOP_REVERSAL",
        stage="IGNITED",
        exchange="NFO",
        segment="OPTIONS",
        option_type="PE",
        symbol="NFO:NIFTY26DEC24500PE",
        underlying_spot=24650.0,
        direction="BEARISH",
        headline="NIFTY V-Top Supply Sweep Reversal",
        summary="Symmetric bearish reversal above VWAP",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=225.0,
        confidence=84,
        environment="LIVE",
        is_live=True,
    )
    verdict_bear = evaluate_institutional_quality_gate(
        bear_top_rev, current_ltp=150.0, current_vwap=24450.0
    )
    assert verdict_bear.is_vetoed is False

    swing_alert = AutoAlert(
        alert_id="aa-swing-inflection-tcs-20261203",
        alert_type="SWING_INFLECTION",
        stage="IGNITED",
        exchange="NSE",
        time_horizon="SWING",
        symbol="TCS",
        underlying_spot=4100.0,
        direction="BULLISH",
        headline="TCS Swing Stage 2 Inflection",
        summary="Daily swing inflection",
        ltp=4100.0,
        trigger_level=4100.0,
        stop_loss=3980.0,
        target_level=4450.0,
        confidence=67,
        environment="LIVE",
        is_live=True,
    )
    verdict_swing = evaluate_institutional_quality_gate(
        swing_alert, current_ltp=4100.0, current_vwap=4200.0
    )
    assert verdict_swing.is_vetoed is False


def test_opening_auction_scrutiny_exempts_spot_index_zero_volume_and_swing(monkeypatch) -> None:
    """Opening auction filter must not false-veto spot indices (0 cash volume) or daily swings."""
    from analysis import regime_governor

    monkeypatch.setenv("ENFORCE_OPENING_AUCTION_GATE", "1")
    _orig_classify = regime_governor.classify_market_regime
    monkeypatch.setattr(
        "analysis.regime_governor.classify_market_regime",
        lambda **_kw: _orig_classify(
            vix=15.0, nifty_spot=25000.0, orb_high=24900.0, orb_low=24800.0, nifty_chg_pct=0.5
        ),
    )
    auditor = AlertScrutinyAuditor()

    idx_alert = AutoAlert(
        alert_id="aa-index-call-setup-nifty-20261204",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        exchange="NFO",
        segment="OPTIONS",
        option_type="CE",
        symbol="NFO:NIFTY26DEC24500CE",
        direction="BULLISH",
        headline="NIFTY Opening Displacement",
        summary="Spot index has zero cash volume feed",
        ltp=150.0,
        underlying_spot=24500.0,
        trigger_level=150.0,
        stop_loss=115.0,
        target_level=240.0,
        confidence=84,
        metrics={
            "rvol": 0.0,
            "atr": 20.0,
            "spot": 24500.0,
            "vix": 15.0,
            "is_institutional_thrust": False,
        },
        created_at="2026-12-04 09:18:00 IST",
    )
    _, reason_idx, flags_idx = auditor.verify_tier1_sanity(idx_alert)
    assert "Opening Auction Discovery Veto" not in reason_idx
    assert flags_idx.get("opening_auction_safe") is True

    swing_alert = AutoAlert(
        alert_id="aa-swing-inflection-infy-20261204",
        alert_type="SWING_INFLECTION",
        stage="STALK",
        exchange="NSE",
        time_horizon="SWING",
        symbol="INFY",
        direction="BULLISH",
        headline="INFY Daily Swing",
        summary="Daily swing alert scanned during market open",
        ltp=1900.0,
        trigger_level=1900.0,
        stop_loss=1840.0,
        target_level=2080.0,
        confidence=80,
        metrics={"rvol": 0.9, "vix": 15.0},
        created_at="2026-12-04 09:18:00 IST",
    )
    _, reason_sw, flags_sw = auditor.verify_tier1_sanity(swing_alert)
    assert "Opening Auction Discovery Veto" not in reason_sw
    assert flags_sw.get("opening_auction_safe") is True


def test_tbt_revolve_does_not_fabricate_1000_spot(monkeypatch) -> None:
    """Focused symbol without live quote must be skipped rather than assuming 1000.0 spot."""
    from market.fyers_tbt_manager import FyersTbtManager

    mgr = FyersTbtManager()
    mgr.reset_for_testing()
    mgr._primary_focus_index = "RELIANCE"
    mgr._current_session = "EQUITY_NFO"

    seen_spots: list[float] = []

    def _fake_step(sym: str, spot: float = 0.0) -> int:
        seen_spots.append(float(spot))
        return 20

    monkeypatch.setattr("market.quotes.get_ltp", lambda s: None)
    monkeypatch.setattr("engine.strike_revolver.get_strike_step_for_symbol", _fake_step)

    mgr.revolve_atm_strikes(force=False)
    assert 1000.0 not in seen_spots


def test_data_sync_scheduler_includes_bse_fo(monkeypatch) -> None:
    """Weekly symbol master sync must fetch BSE_FO alongside NSE_FO for SENSEX/BANKEX."""
    from pathlib import Path

    from engine.data_sync_scheduler import DataSyncScheduler

    synced: list[str] = []
    monkeypatch.setattr(
        "market.symbol_master.load_master",
        lambda market, force=False, offline_fallback=True: synced.append(market) or {"DUMMY": {}},
    )
    monkeypatch.setattr(
        "market.symbol_master._cache_path",
        lambda market: Path(f"/tmp/{market}.json"),
    )
    sched = DataSyncScheduler()
    res = sched.sync_weekly_symbol_master(force=True)
    assert res["status"] == "SUCCESS"
    assert {"NSE_CM", "NSE_FO", "BSE_CM", "BSE_FO"}.issubset(set(synced))


def test_liquidity_sweep_obi_uses_fyers_tbt_manager(monkeypatch) -> None:
    """liquidity_sweep._get_order_book_imbalance_hint must use valid fyers_tbt_manager API."""
    from engine.detectors.liquidity_sweep import _get_order_book_imbalance_hint
    from market.fyers_tbt_manager import fyers_tbt_manager

    monkeypatch.setattr(
        "market.fyers_tbt_manager.resolve_tradable_tbt_symbol", lambda s: "NSE:NIFTY26DECFUT"
    )
    monkeypatch.setattr(
        fyers_tbt_manager,
        "get_50_depth",
        lambda sym, allow_rest_fallback=False: {"status": "LIVE_TBT", "obi_50": 0.42},
    )
    assert _get_order_book_imbalance_hint("NIFTY") == 0.42

    monkeypatch.setattr(
        fyers_tbt_manager,
        "get_50_depth",
        lambda sym, allow_rest_fallback=False: {"status": "UNAVAILABLE", "obi_50": 0.0},
    )
    assert _get_order_book_imbalance_hint("NIFTY") is None


def test_indices_zero_vix_and_missing_high_low_do_not_fabricate(monkeypatch) -> None:
    """Zero VIX must never recommend selling premium, and missing quote high/low must not fabricate range."""
    from types import SimpleNamespace

    from market.indices import _market_posture, get_opening_range_battle_plan

    bias, reason = _market_posture(
        SimpleNamespace(ltp=24500.0, change_pct=0.1),
        SimpleNamespace(ltp=0.0, change_pct=0.0),
    )
    assert bias == "NEUTRAL"
    assert "sell premium" not in reason.lower()
    assert "UNAVAILABLE" in reason

    monkeypatch.setattr(
        "market.quotes.get_quote",
        lambda syms: {
            "NSE:NIFTY 50": SimpleNamespace(ltp=24500.0, close=24450.0, high=0.0, low=0.0)
        },
    )
    orb = get_opening_range_battle_plan(["NIFTY"])
    assert orb == {}


def test_fyers_margin_preflight_refuses_100_price_fallback(monkeypatch) -> None:
    """FyersAPI.check_order_margin must fail cleanly instead of substituting price=100.0."""
    from brokers.fyers import FyersAPI

    api = FyersAPI(app_id="TEST-100", secret_key="secret")
    api._access_token = "tok"
    monkeypatch.setattr(api, "get_ltp", lambda s: 0.0)
    monkeypatch.setattr(
        api,
        "get_funds",
        lambda: {"status": "ok", "available_cash": 100000.0},
    )
    res = api.check_order_margin(
        [{"symbol": "NSE:RELIANCE-EQ", "qty": 10, "side": "BUY", "price": 0.0}]
    )
    assert res["status"] == "error"
    assert res["preflight_verdict"] == "UNAVAILABLE"


def test_events_cache_does_not_poison_on_http_error(monkeypatch) -> None:
    """Transient HTTP failures in market.events must not poison _EVENTS_CACHE with empty lists."""
    from market.events import _EVENTS_CACHE, clear_events_cache, get_earnings_calendar

    clear_events_cache()
    monkeypatch.setattr("market.events._events_persist_enabled", lambda: True)
    monkeypatch.setattr("market.events._read_disk_event_cache", lambda *a, **k: None)

    class _BoomClient:
        def get(self, *a, **k):
            raise RuntimeError("transient timeout")

    monkeypatch.setattr("market.events.get_nse_client", lambda: _BoomClient())
    res = get_earnings_calendar()
    assert res == []
    assert "earnings" not in _EVENTS_CACHE._entries


def test_feature_pipeline_does_not_cache_zero_filled_error_features(monkeypatch) -> None:
    """Zero-filled fallback FeatureSet must not be stored in feature cache as fresh."""
    from analysis.feature_pipeline import FeatureSet, _FEATURE_SINGLE_FLIGHT, _cache, get_features

    _cache.clear()
    _FEATURE_SINGLE_FLIGHT.invalidate()
    monkeypatch.setattr(
        "analysis.feature_pipeline.compute_features",
        lambda symbol, exchange="NSE": FeatureSet(
            symbol=symbol, exchange=exchange, timestamp=time.time(), ltp=0.0
        ),
    )
    fs = get_features("RELIANCE", exchange="NSE", force_refresh=True)
    assert fs.ltp == 0.0
    assert _cache.get("RELIANCE", "NSE") is None


def test_index_positional_refuses_iron_condor_without_vrp() -> None:
    """Multi-day POSITIONAL_RANGE_INCOME must not fire when live VRP is unavailable (None)."""
    from engine.detectors.index_positional import detect_index_positional_setup

    n = 40
    idx = pd.date_range("2026-10-15", periods=n, freq="B")
    closes = np.full(n, 24500.0)
    df = pd.DataFrame(
        {
            "open": closes - 10.0,
            "high": closes + 20.0,
            "low": closes - 20.0,
            "close": closes,
            "volume": np.full(n, 100000.0),
        },
        index=idx,
    )
    alert = detect_index_positional_setup(
        "NIFTY",
        df_daily=df,
        iv_context={"vrp": None, "term_structure_slope": None},
        participant_oi={"status": "UNAVAILABLE"},
        as_of_dt=datetime(2026, 12, 4, 15, 0, tzinfo=IST),
    )
    assert alert is None


def test_trade_plan_preserves_naive_ist_clock_without_utc_shift(monkeypatch) -> None:
    """Naive IST ref_dt passed to calculate_trade_plan must not be shifted by +5h30m."""
    from engine.trade_plan import calculate_trade_plan

    monkeypatch.setattr("engine.trade_plan.is_market_open", lambda exch="NSE": True)
    n = 60
    idx = pd.date_range("2026-09-01", periods=n, freq="B")
    closes = np.linspace(24000.0, 24500.0, n)
    df = pd.DataFrame(
        {
            "open": closes - 25.0,
            "high": closes + 60.0,
            "low": closes - 50.0,
            "close": closes,
            "volume": np.full(n, 100000.0),
        },
        index=idx,
    )
    # Naive 10:00 IST must produce ample runway (>300m), not treat 10:00 as 15:30 IST (0m).
    plan = calculate_trade_plan(
        "NIFTY",
        direction="BULLISH",
        spot=24500.0,
        timeframe="INTRADAY",
        df=df,
        ref_dt=datetime(2026, 12, 8, 10, 0, 0),
    )
    assert plan is not None
    assert plan.as_of == "10:00:00 IST"
    assert "Ample Session Runway" in plan.session_clock_note
    assert plan.session_overrun_risk is False
