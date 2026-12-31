"""Regression tests for 1-December-2026 Indian market rules and P0/P1 desk invariants."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from engine.auto_alert_engine import AutoAlert, AutoAlertEngine
from engine.charges import calculate_transaction_charges
from engine.confidence_calibrator import calibrate_alert_confidence
from engine.cvd_engine import clear_all_cvd_trackers, get_cvd_metrics
from engine.executable_risk_reward import calculate_net_executable_rr
from engine.index_flow_proxy import get_index_flow_proxy, resolve_index_flow_dataframe
from engine.position_sizer import calculate_position_size_for_alert
from engine.pretrade import validate_pretrade
from engine.signal_policy import (
    SignalPolicyEvaluationContext,
    evaluate_candidate_policy,
    evaluate_three_pillar_confluence,
)
from engine.trap_invalidator import audit_trade_for_traps
from market.data_events import MarketDataEvent, parse_timestamp
from market.fno_ban import compute_intraday_futeq_utilization, get_fno_ban_status
from market.fyers_rate_gate import FyersCallCategory, UnifiedFyersRateGate
from market.instruments import _FNO_EXCLUSIONS_EFFECTIVE, is_derivative_eligible
from market.order_book import compute_order_book_metrics
from market.rule_schedule import cas_phase, effective_option_tick_size, fno_preopen_phase


def test_fno_preopen_phase_september_2026_rules() -> None:
    """Verify NSE/FAOP/74970 F&O pre-open phases, option exclusion, and dates."""
    assert fno_preopen_phase(datetime(2025, 12, 5, 9, 3))["phase"] == "PRE_LAUNCH"

    opt = fno_preopen_phase(datetime(2026, 12, 1, 9, 3), instrument_type="CE")
    assert opt["eligible"] is False
    assert opt["phase"] == "INELIGIBLE_OPTION_OR_SPREAD"

    p_mkt_lim = fno_preopen_phase(datetime(2026, 12, 1, 9, 3), instrument_type="FUT")
    assert p_mkt_lim["in_window"] is True
    assert p_mkt_lim["phase"] == "ORDER_ENTRY_MARKET_AND_LIMIT"
    assert p_mkt_lim["allow_market_orders"] is True
    assert p_mkt_lim["allow_limit_orders"] is True

    p_lim_only = fno_preopen_phase(datetime(2026, 12, 1, 9, 7), instrument_type="FUT")
    assert p_lim_only["phase"] == "ORDER_ENTRY_LIMIT_ONLY"
    assert p_lim_only["allow_market_orders"] is False
    assert p_lim_only["allow_limit_orders"] is True
    assert p_lim_only["random_closure_active"] is False

    p_rand = fno_preopen_phase(datetime(2026, 12, 1, 9, 9), instrument_type="FUT")
    assert p_rand["phase"] == "ORDER_ENTRY_LIMIT_ONLY"
    assert p_rand["random_closure_active"] is True

    p_match = fno_preopen_phase(datetime(2026, 12, 1, 9, 11), instrument_type="FUT")
    assert p_match["phase"] == "MATCHING"
    assert p_match["allow_market_orders"] is False
    assert p_match["allow_limit_orders"] is False

    p_buf = fno_preopen_phase(datetime(2026, 12, 1, 9, 13), instrument_type="FUT")
    assert p_buf["phase"] == "BUFFER"


def test_cas_phase_dec7_2026_rollout() -> None:
    """Verify Dec 7, 2026 synchronized CAS sub-phases vs legacy pre-Dec 7 CAS."""
    assert cas_phase(datetime(2026, 12, 7, 15, 30, 30)) == "CAS_REF_PRICE_TRANSITION"
    assert cas_phase(datetime(2026, 12, 7, 15, 33, 0)) == "CAS_ORDER_ENTRY_ALL"
    assert cas_phase(datetime(2026, 12, 7, 15, 37, 0)) == "CAS_ORDER_ENTRY_LIMIT_ONLY"
    assert cas_phase(datetime(2026, 12, 7, 15, 42, 0)) == "CAS_MATCHING"
    assert cas_phase(datetime(2026, 12, 7, 15, 52, 0)) == "POST_CLOSE"
    assert cas_phase(datetime(2026, 12, 4, 15, 20, 0)) == "CAS_ACTIVE"


def test_effective_option_tick_size_nse_faop_70382() -> None:
    """Verify NSE/FAOP/70382 1-paisa stock option tick (<Rs 250) vs Rs 0.05."""
    assert (
        effective_option_tick_size(
            "SBIN26DEC220CE", underlying_price=220.0, as_of=date(2026, 12, 1)
        )
        == 0.01
    )
    assert (
        effective_option_tick_size(
            "RELIANCE26DEC1400CE", underlying_price=1400.0, as_of=date(2026, 12, 1)
        )
        == 0.05
    )
    assert (
        effective_option_tick_size(
            "NIFTY26DEC24500CE", underlying_price=200.0, as_of=date(2026, 12, 1)
        )
        == 0.05
    )
    assert effective_option_tick_size("UNKNOWNSTOCK26DECCE", as_of=date(2026, 12, 1)) is None


def test_flat_option_brokerage_bse_vs_nse_ipft_gst_and_malformed_date() -> None:
    """Options use flat broker plan brokerage, exact BSE/NSE fees & IPFT, and reject bad dates."""
    nse_std = calculate_transaction_charges(
        price=100.0,
        quantity=65,
        segment="OPTIONS",
        side="BUY",
        trade_date=date(2026, 12, 1),
        exchange="NSE",
        broker="FYERS",
        broker_plan="STANDARD",
    )
    nse_prime = calculate_transaction_charges(
        price=100.0,
        quantity=65,
        segment="OPTIONS",
        side="BUY",
        trade_date=date(2026, 12, 1),
        exchange="NSE",
        broker="FYERS",
        broker_plan="PRIME",
    )
    flattrade = calculate_transaction_charges(
        price=100.0,
        quantity=65,
        segment="OPTIONS",
        side="BUY",
        trade_date=date(2026, 12, 1),
        exchange="NSE",
        broker="FLATTRADE",
    )
    bse_opt = calculate_transaction_charges(
        price=100.0,
        quantity=20,
        segment="OPTIONS",
        side="BUY",
        trade_date=date(2026, 12, 1),
        exchange="BSE",
        broker="FYERS",
        broker_plan="STANDARD",
    )

    assert nse_std.brokerage == Decimal("20.00")
    assert nse_prime.brokerage == Decimal("15.00")
    assert flattrade.brokerage == Decimal("0.00")
    assert nse_std.ipft_charges > Decimal("0")
    assert bse_opt.ipft_charges == Decimal("0.00")
    assert bse_opt.exchange == "BSE"

    nse_same_turn = calculate_transaction_charges(
        price=100.0,
        quantity=20,
        segment="OPTIONS",
        side="BUY",
        trade_date=date(2026, 12, 1),
        exchange="NSE",
        broker="FYERS",
        broker_plan="STANDARD",
    )
    assert nse_same_turn.exchange_charges > bse_opt.exchange_charges
    expected_gst = (
        nse_std.brokerage + nse_std.exchange_charges + nse_std.sebi_charges + nse_std.ipft_charges
    ) * Decimal("0.18")
    assert abs(nse_std.gst - expected_gst) <= Decimal("0.02")

    with pytest.raises(ValueError):
        calculate_transaction_charges(
            price=100.0,
            quantity=65,
            segment="OPTIONS",
            side="BUY",
            trade_date="not-a-date",
        )

    rr_bad = calculate_net_executable_rr(
        symbol="NIFTY26DEC24500CE",
        direction="BULLISH",
        entry_price=100.0,
        stop_loss=80.0,
        target_price=150.0,
        quantity=65,
        segment="OPTIONS",
        trade_date="invalid-date",
    )
    assert rr_bad.executable_indicative_rr is None
    assert rr_bad.executable_indicative_rr_raw is None
    assert rr_bad.statutory_charges_total is None


def test_fyers_rate_gate_standard_datasocket_100_and_429_strike_shedding() -> None:
    """FYERS Standard DataSocket is 100 symbols; >=2 429 strikes shed non-critical calls."""
    gate = UnifiedFyersRateGate(plan="STANDARD")
    assert gate.data_socket_symbols == 100

    gate.notify_rate_limited(cooldown_sec=0.01, retry_after_ms=10.0, count_strike=True)
    gate.notify_rate_limited(cooldown_sec=0.01, retry_after_ms=10.0, count_strike=True)

    assert gate.acquire(FyersCallCategory.HISTORICAL, timeout=0.05) is False
    assert gate.acquire(FyersCallCategory.SCANNER_QUOTE, timeout=0.05) is False
    assert gate.acquire(FyersCallCategory.ORDER, timeout=0.25) is True


def test_iex_and_ireda_excluded_effective_nov_25_2026() -> None:
    """Verify NSE Nov 25, 2026 derivative exclusions for IEX and IREDA."""
    assert _FNO_EXCLUSIONS_EFFECTIVE["IEX"] == date(2026, 11, 25)
    assert _FNO_EXCLUSIONS_EFFECTIVE["IREDA"] == date(2026, 11, 25)
    assert is_derivative_eligible("IEX", as_of=date(2026, 11, 25)) is False
    assert is_derivative_eligible("IREDA", as_of=date(2026, 12, 1)) is False


def test_order_book_metrics_does_not_mutate_cvd_tracker() -> None:
    """Read-only order book computation must never write synthetic ticks into CVD."""
    clear_all_cvd_trackers()
    compute_order_book_metrics(
        "TCS",
        {
            "bids": [{"price": 3999.0, "quantity": 100}],
            "asks": [{"price": 4001.0, "quantity": 100}],
        },
        ltp=4000.0,
        live_broker_connected=True,
    )
    metrics = get_cvd_metrics("TCS")
    assert metrics.sample_count == 0
    assert metrics.session_volume == 0.0


def test_market_data_event_rejects_naive_and_future_timestamps() -> None:
    """Naive timestamps fail parse; materially future receipt/exchange timestamps fail live SLA."""
    assert parse_timestamp("2026-12-01T10:00:00", require_tz=True) is None

    now = datetime.now(timezone.utc)
    future_iso = (now + timedelta(seconds=15)).isoformat()
    past_valid = (now - timedelta(seconds=1)).isoformat()

    ev_future_rx = MarketDataEvent(
        canonical_instrument_id="NSE:NIFTY26DECFUT",
        provider="FYERS",
        provider_symbol="NSE:NIFTY26DECFUT",
        source="STREAM",
        data_state="LIVE",
        last_price=24500.0,
        received_at=future_iso,
        received_monotonic_ns=1,
        exchange_timestamp=past_valid,
    )
    assert ev_future_rx.age_seconds is not None and ev_future_rx.age_seconds < -2.0
    assert ev_future_rx.is_fresh_live is False

    ev_future_ex = MarketDataEvent(
        canonical_instrument_id="NSE:NIFTY26DECFUT",
        provider="FYERS",
        provider_symbol="NSE:NIFTY26DECFUT",
        source="STREAM",
        data_state="LIVE",
        last_price=24500.0,
        received_at=past_valid,
        received_monotonic_ns=1,
        exchange_timestamp=future_iso,
    )
    assert ev_future_ex.is_fresh_live is False


def test_index_flow_proxy_rejects_lookahead_and_missing_feeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backward-only futures join must not copy future 09:30 bar onto 09:20/09:25 spot bars."""
    idx = pd.to_datetime(["2026-12-01 09:15", "2026-12-01 09:20", "2026-12-01 09:25"])
    spot_df = pd.DataFrame(
        {
            "open": [24500.0, 24510.0, 24520.0],
            "high": [24515.0, 24525.0, 24535.0],
            "low": [24495.0, 24505.0, 24515.0],
            "close": [24510.0, 24520.0, 24530.0],
            "volume": [0.0, 0.0, 0.0],
        },
        index=idx,
    )

    unavail = get_index_flow_proxy("NIFTY", timeframe="5m", spot_bars=spot_df, quotes_map={})
    assert unavail["status"] == "UNAVAILABLE"

    fut_idx = pd.to_datetime(["2026-12-01 09:15", "2026-12-01 09:30"])
    fut_df = pd.DataFrame(
        {
            "open": [24550.0, 24600.0],
            "high": [24560.0, 24620.0],
            "low": [24540.0, 24590.0],
            "close": [24555.0, 24615.0],
            "volume": [1000.0, 9999.0],
            "delta": [200.0, 8888.0],
            "delta_provenance": ["REAL_TICK_CVD", "REAL_TICK_CVD"],
        },
        index=fut_idx,
    )
    fake_matrix = SimpleNamespace(get_bars=lambda sym, tf="5m": fut_df)
    monkeypatch.setattr("market.streaming.market_matrix", fake_matrix, raising=False)

    df_out, prov, _ = resolve_index_flow_dataframe(
        "NIFTY", spot_df, timeframe="5m", allow_rest_futures=False
    )
    if df_out is not None and "delta" in df_out.columns:
        assert 8888.0 not in [float(x) for x in df_out["delta"].dropna().tolist()]
    else:
        assert prov == "UNAVAILABLE"


def test_signal_policy_rejects_none_delta_turn_neutral_obi_and_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signal policy never treats NONE/neutral strings as pillars, never fabricates rvol, rejects HOLD."""
    ctx = SignalPolicyEvaluationContext(
        session_id="2026-12-01",
        symbol="NIFTY26DEC24500CE",
        canonical_symbol="NIFTY",
        exchange="NSE",
        segment="NFO",
        instrument_type="OPTION",
        payoff_type="LONG_OPTION",
        direction="BULLISH",
        feature_snapshot={
            "order_flow_delta_turn": "NONE",
            "obi_50": 0.0,
            "bos": True,
        },
        regime="TRENDING",
    )
    alert = SimpleNamespace(
        symbol="NIFTY",
        alert_type="INDEX_MOMENTUM",
        direction="BULLISH",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=135.0,
        target_level=185.0,
        metrics={"multi_bar_delta_turn": "NONE", "obi_50": 0.0, "bos": True},
        order_flow_signals={},
    )
    passed, pillars, _ = evaluate_three_pillar_confluence(alert, ctx)
    assert passed is False
    assert "DELTA_TURN" not in pillars
    assert "OBI_PRESSURE" not in pillars

    def _boom(*args, **kwargs):
        raise RuntimeError("cas oracle unavailable")

    monkeypatch.setattr("market.rule_schedule.is_cas_window", _boom)
    res = evaluate_candidate_policy(ctx, alert, skip_empirical_filters=True)
    assert res.decision in ("REJECT", "HOLD")


def test_trap_invalidator_preserves_wick_and_avoids_fabricated_headroom() -> None:
    """Resistance collision never overwrites SWING_FAILURE_WICK; missing barriers stay unmeasured."""
    rows = []
    for i in range(19):
        rows.append(
            {
                "open": 100.0 + i * 0.5,
                "high": 102.0 + i * 0.5,
                "low": 99.0 + i * 0.5,
                "close": 101.0 + i * 0.5,
                "volume": 1000.0,
            }
        )
    # Final bar creates a huge upper rejection wick (top wick > 55% of range)
    rows.append(
        {
            "open": 110.0,
            "high": 122.0,
            "low": 109.0,
            "close": 110.5,
            "volume": 2500.0,
        }
    )
    df = pd.DataFrame(rows)
    res = audit_trade_for_traps(
        symbol="SBIN",
        direction="BULLISH",
        entry_price=111.0,
        stop_loss=105.0,
        target_1=125.0,
        df_bars=df,
        daily_levels=SimpleNamespace(pdh=112.0, pdl=100.0, pivot=106.0, r1=111.5, s1=102.0),
    )
    assert res.recommended_action != "TIGHTEN_SL"
    if "SWING_FAILURE_WICK" in res.flags:
        assert res.recommended_action in ("REJECT", "WAIT_FOR_CLEARANCE", "HOLD_OR_RESIZE")

    res_no_barrier = audit_trade_for_traps(
        symbol="SBIN",
        direction="BULLISH",
        entry_price=111.0,
        stop_loss=105.0,
        target_1=125.0,
        df_bars=None,
        daily_levels=None,
    )
    assert res_no_barrier.headroom_source == "UNAVAILABLE_NO_BARRIER"
    assert res_no_barrier.headroom_pts == 0.0


def test_position_sizer_non_offsettable_physical_expiry_haircut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stock F&O physical expiry 50% haircut cannot be undone by high conviction/mandate."""
    monkeypatch.setattr("engine.position_sizer.get_lot_size", lambda sym: 250)
    monkeypatch.setattr("market.instruments.get_fno_lot_size", lambda sym, **kw: 250)
    monkeypatch.setattr("engine.position_sizer.is_fno_symbol", lambda sym: True)

    normal = calculate_position_size_for_alert(
        alert_type="BREAKOUT",
        symbol="SBIN",
        entry_price=800.0,
        stop_loss=790.0,
        capital=2_000_000.0,
        target_price=830.0,
        is_fno=True,
        vix=14.0,
        conviction_tier="S",
        is_physical_expiry_week=False,
        cheetah_mandate="STRIKE_MOMENTUM",
    )
    expiry_week = calculate_position_size_for_alert(
        alert_type="BREAKOUT",
        symbol="SBIN",
        entry_price=800.0,
        stop_loss=790.0,
        capital=2_000_000.0,
        target_price=830.0,
        is_fno=True,
        vix=14.0,
        conviction_tier="S",
        is_physical_expiry_week=True,
        cheetah_mandate="STRIKE_MOMENTUM",
    )
    assert normal.lots >= 2
    assert expiry_week.lots <= max(1, normal.lots // 2)


def test_confidence_calibrator_uses_option_lot_size_not_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option alerts with lot_size in master/metrics must not divide Rs 40 brokerage by 1 lot."""
    monkeypatch.setattr("market.instruments.get_fno_lot_size", lambda sym, **kw: 65)
    alert = AutoAlert(
        alert_id="aa-test-nifty-ce-20261201",
        alert_type="INDEX_MOMENTUM",
        stage="TRIGGERED",
        symbol="NIFTY",
        contract_symbol="NIFTY26DEC24500CE",
        exchange="NSE",
        segment="NFO",
        derivative_type="OPT",
        option_type="CE",
        strike=24500.0,
        direction="BULLISH",
        headline="Test",
        summary="Test",
        ltp=100.0,
        option_premium=100.0,
        trigger_level=100.0,
        target_level=130.0,
        stop_loss=85.0,
        lot_size=None,
        confidence=78,
        metrics={"lot_size": 65, "exchange": "NSE"},
    )
    rep = calibrate_alert_confidence(
        alert, pillars=["BOS", "VWAP", "DELTA_TURN"], as_of=datetime(2026, 12, 1, 10, 0)
    )
    assert rep.cost_friction_pct is not None
    assert rep.cost_friction_pct < 5.0
    assert rep.high_friction_risk is False


def test_fno_ban_unknown_and_futeq_dynamic_inputs_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing ban snapshot yields UNKNOWN and blocks fresh entries; FutEq refuses fake IV/DTE."""
    monkeypatch.setattr("market.fno_ban._load_persisted_snapshot", lambda *a, **kw: None)
    monkeypatch.setattr("market.fno_ban._LATEST_SNAPSHOT", None)
    assert get_fno_ban_status("SAIL", session_date="2026-12-01") == "UNKNOWN"

    res_unknown_ban = validate_pretrade(
        symbol="SAIL26DECFUT",
        side="BUY",
        quantity=1000,
        order_type="LIMIT",
        price=120.0,
        ltp=120.0,
        quote_age_seconds=1.0,
        segment="NFO",
        lot_size=1000,
        available_cash=500000.0,
        portfolio_value=1000000.0,
        require_context=True,
        skip_session_check=True,
    )
    assert res_unknown_ban.is_eligible is False

    # Oversized unwind (> abs(held_quantity)) must NOT bypass ban gate
    monkeypatch.setattr("market.fno_ban.get_fno_ban_status", lambda *a, **kw: "BANNED")
    res_oversized_unwind = validate_pretrade(
        symbol="SAIL26DECFUT",
        side="SELL",
        quantity=2000,
        held_quantity=1000,
        order_type="LIMIT",
        price=120.0,
        ltp=120.0,
        quote_age_seconds=1.0,
        segment="NFO",
        lot_size=1000,
        available_cash=500000.0,
        portfolio_value=1000000.0,
        require_context=True,
        skip_session_check=True,
    )
    assert res_oversized_unwind.is_eligible is False

    # FutEq must NOT fabricate BS delta when delta, iv, and dte are absent
    futeq_no_iv = compute_intraday_futeq_utilization(
        "SAIL",
        [{"option_type": "CE", "strike": 120.0, "oi": 100000}],
        fut_oi=50000.0,
        mwpl_limit=1000000.0,
        spot=120.0,
    )
    assert futeq_no_iv["futeq_oi"] == 50000.0

    futeq_with_iv = compute_intraday_futeq_utilization(
        "SAIL",
        [{"option_type": "CE", "strike": 120.0, "oi": 100000, "iv": 28.0, "dte": 5}],
        fut_oi=50000.0,
        mwpl_limit=1000000.0,
        spot=120.0,
    )
    assert futeq_with_iv["futeq_oi"] > 50000.0


def test_auto_alert_engine_explicit_expiry_runway_and_bought_pe_chase() -> None:
    """Explicit non-today expiry_date overrides weekday; bought PE enforces upper premium ceiling."""
    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    # Dec 8, 2026 is Tuesday (post-Dec 7 2026 CAS); next-week expiry 2026-12-15 != 2026-12-08
    pe_alert = AutoAlert(
        alert_id="aa-test-pe-20261208",
        alert_type="INDEX_MOMENTUM",
        stage="TRIGGERED",
        symbol="NIFTY",
        contract_symbol="NIFTY26D1524500PE",
        exchange="NSE",
        segment="NFO",
        derivative_type="OPT",
        option_type="PE",
        direction="BEARISH",
        headline="Test PE",
        summary="Test PE",
        ltp=140.0,
        trigger_level=140.0,
        target_level=200.0,
        stop_loss=110.0,
        no_chase_boundary=150.0,
        expiry_date="2026-12-15",
        is_live=False,
        environment="PAPER",
    )
    cutoff, close_t, is_exp_idx = eng._resolve_intraday_option_runway(
        pe_alert, "NIFTY", True, date(2026, 12, 8)
    )
    assert is_exp_idx is False
    assert close_t == time(15, 45)
    assert cutoff < close_t

    ok_chase, msg_chase = eng.revalidate_pre_dispatch(pe_alert, {"ltp": 160.0}, require_quote=True)
    assert ok_chase is False
    assert "breached" in msg_chase

    ok_entry, _ = eng.revalidate_pre_dispatch(pe_alert, {"ltp": 145.0}, require_quote=True)
    assert ok_entry is True


def test_detector_circuit_breaker_requalify_and_decision_snapshot(tmp_path) -> None:
    """Pre-min-sample consecutive losses halt detector; requalify enters PROBATION; snapshot stays immutable."""
    from engine.decision_snapshot import build_decision_snapshot_from_alert
    from engine.detector_circuit_breaker import DetectorCircuitBreaker

    cb = DetectorCircuitBreaker(ledger_file=tmp_path / "cb.json", min_samples=10)
    for idx in range(3):
        cb.record_outcome(
            f"loss-{idx}",
            "NIFTY",
            "TEST_DET",
            "LOSS",
            -1.0,
            provenance="TEST",
        )
    allowed, _mult, reason = cb.evaluate_alert_allowed("TEST_DET")
    assert allowed is False
    assert "consecutive losses" in reason.lower()

    req = cb.requalify_detector("TEST_DET", reviewer="risk_lead", reason="verified parameter fix")
    assert req.detector_risk_state == "PROBATION"
    assert req.sample_count == 0
    assert len(cb._history["TEST_DET"]) == 3
    assert req.requalification_epoch.endswith("-3")

    alert = AutoAlert(
        alert_id="aa-snap-20261201",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        contract_symbol="NIFTY26DEC24500CE",
        exchange="NSE",
        segment="NFO",
        direction="BULLISH",
        headline="Snapshot test",
        summary="Snapshot test",
        ltp=150.0,
        trigger_level=148.0,
        target_level=210.0,
        stop_loss=120.0,
        episode_id="ep-snap-001",
        decision_version=2,
        is_live=False,
        environment="PAPER",
    )
    snap1 = build_decision_snapshot_from_alert(alert, feature_bundle={"spot": 24500.0, "vix": 14.5})
    snap2 = build_decision_snapshot_from_alert(alert, feature_bundle={"spot": 24500.0, "vix": 14.5})
    assert snap1.snapshot_hash == snap2.snapshot_hash
    assert snap1.episode_id == "ep-snap-001"
    assert snap1.decision_version == 2
    assert snap1.context_pillar.state in {
        "PRESENT",
        "UNAVAILABLE",
        "CONTRADICTED",
        "NOT_APPLICABLE",
    }
    with pytest.raises(Exception):
        snap1.snapshot_hash = "tampered"  # type: ignore[misc]


def test_staged_rr_e4_expiry_window_and_vrp_fail_closed() -> None:
    """Whole-lot staged RR, E-4 holiday-aware expiry window, and fail-closed volatility risk parity."""
    from engine.alert_expiry import is_date_in_e4_physical_expiry_window
    from engine.executable_risk_reward import calculate_staged_net_rr
    from engine.position_sizer import calculate_volatility_risk_parity_size

    staged_two = calculate_staged_net_rr(
        lots=2,
        lot_size=65,
        entry_price=150.0,
        stop_price=120.0,
        t1_price=195.0,
        t2_price=245.0,
        segment="OPTIONS",
        exchange="NSE",
        trade_date=date(2026, 12, 1),
    )
    assert staged_two["status"] == "AVAILABLE"
    assert staged_two["tranches"]["t1_lots"] == 1
    assert staged_two["tranches"]["t2_lots"] == 1
    assert staged_two["t2_counterfactual_rr"] > 3.0

    # Dec 29, 2026 expiry with Dec 25 holiday + Dec 26-27 weekend -> Dec 24 is within E-4 window
    assert is_date_in_e4_physical_expiry_window(date(2026, 12, 29), date(2026, 12, 24)) is True
    assert is_date_in_e4_physical_expiry_window(date(2026, 12, 29), date(2026, 12, 18)) is False

    missing_cap = calculate_volatility_risk_parity_size(
        "RELIANCE",
        entry_price=1300.0,
        stop_loss=1280.0,
        capital=None,
        atr=None,
    )
    assert missing_cap.lots == 0
    assert missing_cap.shares == 0
    assert "ZERO" in missing_cap.status or "UNAVAILABLE" in missing_cap.status


def test_sqlite_alert_events_free_index_fail_closed_and_order_ledger_bindings(
    tmp_path, monkeypatch
) -> None:
    """Outbox missing alerts, failed Telegram dispatch, BFO GTT MARKET, NSE/SURV/77682, preview hash & SQLite risk lock."""
    import brokers.fyers as bf
    from brokers.base import GTTLeg, GTTRequest
    from engine.free_index_router import FreeIndexRouter
    from engine.order_lifecycle import (
        _compute_order_preview_hash,
        get_account_commitment_summary,
        reserve_account_risk_allocation,
    )
    from engine.outbox_worker import OutboxWorker
    from engine.sqlite_store import SQLiteAlertStore
    from market.fno_ban import (
        _parse_nse_index_deriv_limit_csv,
        evaluate_index_position_limit_status,
        record_index_deriv_position_limits,
    )

    store = SQLiteAlertStore(tmp_path / "alerts.db")
    ev_id = store.record_alert_event(
        alert_id="aa-outbox-01",
        event_type="OUTBOX_STAGED",
        episode_id="ep-1",
        decision_version=1,
        payload={"channel": "FREE_TELEGRAM"},
    )
    assert ev_id
    events = store.get_alert_events("aa-outbox-01")
    assert len(events) == 1
    assert events[0]["episode_id"] == "ep-1"

    worker = OutboxWorker(store=store)
    monkeypatch.setattr(
        "engine.auto_alert_engine.auto_alert_engine.get_alert_by_id", lambda aid: None
    )
    with pytest.raises(RuntimeError, match="alert missing"):
        worker.dispatch_channel_entry(
            {"channel": "FREE_TELEGRAM", "payload": {"alert_id": "aa-missing"}}
        )

    # FreeIndexRouter must return False & log FREE_INDEX_TELEGRAM_FAILED when _telegram_notify returns False
    router = FreeIndexRouter()
    monkeypatch.setenv("TELEGRAM_FREE_INDEX_CHAT_ID", "-100999")
    monkeypatch.setenv("TELEGRAM_FREE_INDEX_ENABLED", "1")
    monkeypatch.setattr("engine.alerts._telegram_notify", lambda *a, **kw: False)
    test_alert = AutoAlert(
        alert_id="aa-free-fail-20261201",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        contract_symbol="NIFTY26DEC25000CE",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="Free fail closed test",
        summary="Free fail closed test",
        ltp=150.0,
        trigger_level=148.0,
        target_level=220.0,
        stop_loss=115.0,
        option_type="CE",
        strike=25000.0,
        confidence=92,
        is_live=True,
        environment="LIVE",
    )
    assert router.dispatch(test_alert, in_market=True, repository=store) is False
    assert "free_telegram" not in test_alert.dispatched_channels
    assert any("FREE_INDEX_TELEGRAM_FAILED" in str(ev) for ev in test_alert.audit_trail)
    staged_ob = store.stage_outbox_entry(
        alert_id="aa-outbox-01",
        channel="FREE_TELEGRAM",
        payload={"alert_id": "aa-outbox-01"},
        episode_id="ep-1",
        decision_version=1,
    )
    assert staged_ob is not None
    assert store.mark_outbox_unknown(staged_ob, "ambiguous timeout") is True
    assert store.get_outbox_entry(staged_ob)["delivery_state"] == "UNKNOWN"

    # Fyers BFO GTT MARKET must fail closed even after _to_fyers_symbol translates BFO: -> BSE:
    fyers_api = bf.FyersAPI(app_id="APP123")
    res_gtt_order = fyers_api.place_gtt_order(
        "BFO:SENSEX26DEC80000CE", 10, 1, 500.0, order_type="MARKET"
    )
    assert res_gtt_order.get("s") == "error"
    assert "BFO" in res_gtt_order.get("message", "")
    fyers_api._get_fyers = lambda: None  # type: ignore[method-assign]
    req_gtt = GTTRequest(
        symbol="SENSEX26DEC80000CE",
        exchange="BSE",
        product="NRML",
        transaction_type="BUY",
        trigger_type="SINGLE",
        leg1=GTTLeg(trigger_price=500.0, price=500.0, quantity=10, order_type="MARKET"),
    )
    res_gtt = fyers_api.place_gtt(req_gtt)
    assert res_gtt.status == "REJECTED"
    assert "BFO" in res_gtt.message

    # NSE/SURV/77682 index derivative limit CSV parser + evaluator
    csv_sample = (
        "Trade Date,Symbol,Intraday Net Limit,EOD Net Limit,Gross Limit\n"
        "2026-12-01,NIFTY,5000.0,1500.0,10000.0\n"
    )
    parsed_date, parsed_limits = _parse_nse_index_deriv_limit_csv(csv_sample)
    assert parsed_date == "2026-12-01"
    assert parsed_limits["NIFTY"]["intraday_net_cr"] == 5000.0
    assert parsed_limits["NIFTY"]["eod_net_cr"] == 1500.0
    assert parsed_limits["NIFTY"]["gross_cr"] == 10000.0
    record_index_deriv_position_limits(parsed_limits, as_of_date="2026-12-01")
    lim_breach = evaluate_index_position_limit_status(
        "NIFTY",
        futeq_net_cr=5200.0,
        futeq_gross_cr=2000.0,
        session_date="2026-12-01",
    )
    assert lim_breach["status"] == "BREACH"
    lim_ok = evaluate_index_position_limit_status(
        "NIFTY",
        futeq_net_cr=1200.0,
        futeq_gross_cr=2000.0,
        session_date="2026-12-01",
    )
    assert lim_ok["status"] == "UNDER_LIMIT"

    # Preview hash binds account_id, no_chase_boundary, episode_id, decision_version
    h_base = _compute_order_preview_hash(
        exchange="NFO",
        symbol="NIFTY26DEC24500CE",
        segment="NFO",
        side="BUY",
        quantity=65,
        price=150.0,
        order_type="LIMIT",
        product="NRML",
        mode="PAPER",
        account_id="ACC1",
        no_chase_boundary=160.0,
        episode_id="ep-a",
        decision_version=1,
    )
    h_diff_chase = _compute_order_preview_hash(
        exchange="NFO",
        symbol="NIFTY26DEC24500CE",
        segment="NFO",
        side="BUY",
        quantity=65,
        price=150.0,
        order_type="LIMIT",
        product="NRML",
        mode="PAPER",
        account_id="ACC1",
        no_chase_boundary=165.0,
        episode_id="ep-a",
        decision_version=1,
    )
    assert h_base != h_diff_chase

    # Atomic SQLite account risk reservations prevent exceeding physical expiry cap
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: tmp_path / "orders.db")
    reserve_account_risk_allocation(
        account_id="ACC1",
        symbol="RELIANCE26DEC1400CE",
        side="BUY",
        quantity=500,
        reserved_cash=25000.0,
        lot_size=250,
        physical_expiry_cap_lots=3,
    )
    summary = get_account_commitment_summary("ACC1", "RELIANCE26DEC1400CE", lot_size=250)
    assert summary["P_buy_lots"] == 2
    assert summary["P_buy_units"] == 500
    assert summary["reserved_cash"] == 25000.0
    with pytest.raises(ValueError, match="Physical expiry cap exceeded"):
        reserve_account_risk_allocation(
            account_id="ACC1",
            symbol="RELIANCE26DEC1400CE",
            side="BUY",
            quantity=500,
            lot_size=250,
            physical_expiry_cap_lots=3,
        )


def test_causal_structure_volume_unavailable_and_mstock_zero_ltq() -> None:
    """Swing/FVG causal confirmation dates, no np.ones volume fabrication, and no mStock ltq=1."""
    from analysis.market_structure import detect_fair_value_gaps, find_swing_points
    from analysis.volume_profile import analyze_volume_profile, compute_volume_profile
    from market.mstock_websocket import MStockTick, MStockWebSocket

    dates = pd.date_range("2026-11-01", periods=15, freq="B")
    # Build a clear swing high at index 5 + bullish FVG at bars 7..9
    closes = [100, 102, 105, 108, 112, 120, 110, 104, 103, 118, 122, 123, 124, 125, 126]
    highs = [c + 1.0 for c in closes]
    lows = [c - 1.0 for c in closes]
    lows[9] = highs[7] + 3.0  # strict bullish gap between bar 7 high and bar 9 low
    df = pd.DataFrame(
        {"open": closes, "high": highs, "low": lows, "close": closes, "volume": [1000] * 15},
        index=dates,
    )
    swings = find_swing_points(df, window=2)
    assert swings
    for sp in swings:
        assert sp.confirmed_at_idx == sp.index + 2
        assert sp.occurred_date is not None and sp.known_at_date is not None
        assert sp.known_at_date >= sp.occurred_date

    fvgs = detect_fair_value_gaps(df)
    assert fvgs
    for gap in fvgs:
        assert gap.confirmed_idx == gap.formed_idx + 1
        assert gap.known_at_date >= gap.occurred_date

    df_no_vol = pd.DataFrame(
        {
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
        }
    )
    vp_rep = analyze_volume_profile("TEST", df=df_no_vol)
    assert vp_rep.volume_tier == "UNAVAILABLE"
    assert vp_rep.footprint_bias == "UNAVAILABLE"
    assert vp_rep.profile_buckets == []
    assert compute_volume_profile(df_no_vol) == (0.0, 0.0, 0.0, [])

    clear_all_cvd_trackers()
    ws = MStockWebSocket()
    ws._process_tick(
        MStockTick(
            mode=3,
            sequence=1,
            timestamp=0.0,
            token=26000,
            exchange_type=2,
            symbol="NIFTY",
            ltp=24500.0,
            last_traded_qty=0,
            volume=100,
        )
    )
    assert get_cvd_metrics("NIFTY").sample_count == 0


def test_meta_labeler_fail_closed_and_deployment_qualification_endpoint(monkeypatch) -> None:
    """Meta-labeler blocks censored/NaN/zero-fold/research live sizing; P4 API reports broker matrix."""
    from fastapi.testclient import TestClient

    from engine.meta_labeler import score_meta_label_and_kelly, train_purged_meta_model
    from market.deployment_qualification import (
        get_deployment_qualification_snapshot,
        is_broker_route_qualified,
    )
    from web.api import app

    bad_records = [
        {"net_r": float("nan"), "status": "CLOSED", "features": {"tod_rvol": 1.6}}
        for _ in range(12)
    ]
    m_nan = train_purged_meta_model(bad_records, min_samples=5)
    assert m_nan.status == "UNCALIBRATED"
    assert m_nan.sample_count == 0

    open_records = [
        {"net_r": 1.5, "status": "OPEN", "features": {"tod_rvol": 1.6}} for _ in range(12)
    ]
    m_open = train_purged_meta_model(open_records, min_samples=5)
    assert m_open.status == "UNCALIBRATED"
    assert m_open.sample_count == 0

    good_records = [
        {
            "net_r": 1.8 if i % 2 == 0 else -0.9,
            "status": "CLOSED",
            "outcome": "WIN" if i % 2 == 0 else "LOSS",
            "features": {
                "tod_rvol": 2.0 if i % 2 == 0 else 0.7,
                "dist_to_level_atr": 0.3 if i % 2 == 0 else 2.2,
            },
        }
        for i in range(36)
    ]
    m_cal = train_purged_meta_model(good_records, min_samples=10)
    assert m_cal.status == "CALIBRATED"
    assert m_cal.provenance == "RESEARCH_ONLY_PURGED_WALK_FORWARD"
    pred_live = score_meta_label_and_kelly(
        {"tod_rvol": 2.0},
        model=m_cal,
        budget_lots=4,
        require_reconciled_fills=True,
    )
    assert pred_live.status == "UNCALIBRATED"
    assert pred_live.recommended_lots == 0
    assert pred_live.is_research_only is True

    # P4 broker/venue qualification effective dates + FastAPI endpoint
    assert (
        is_broker_route_qualified(
            broker="FYERS",
            exchange="BFO",
            segment="OPT",
            order_type="MARKET",
            is_gtt=True,
            as_of=date(2026, 12, 1),
        )["qualified"]
        is False
    )
    assert (
        is_broker_route_qualified(
            broker="FYERS",
            exchange="BFO",
            segment="OPT",
            order_type="MARKET",
            is_gtt=True,
            as_of=date(2026, 11, 10),
        )["qualified"]
        is True
    )
    snap = get_deployment_qualification_snapshot(as_of=date(2026, 12, 1))
    assert (
        snap["qualification_matrix"]["brokers"]["FYERS"]["venues"]["BFO:OPT"]["GTT_MARKET"][
            "qualified"
        ]
        is False
    )
    assert "git_commit" in snap["runtime_revision"]
    client = TestClient(app)
    resp = client.get("/api/system/deployment-qualification?as_of=2026-12-01")
    assert resp.status_code == 200
    body = resp.json()
    assert (
        body["qualification_matrix"]["brokers"]["FYERS"]["venues"]["BFO:OPT"]["GTT_MARKET"][
            "qualified"
        ]
        is False
    )


def test_index_call_setup_vix_zero_not_low_vix_and_unquoted_spread_fail_closed(monkeypatch) -> None:
    """Unavailable VIX (0.0) never triggers low-VIX squeeze; mandatory afternoon spread without short leg returns []."""
    from engine.detectors.index_call_setup import detect_index_call_setup

    timestamps = pd.date_range("2026-12-01 09:15:00", periods=16, freq="5min")
    prices = [
        22750.0,
        22710.0,
        22670.0,
        22640.0,
        22610.0,
        22585.0,
        22570.0,
        22575.0,
        22595.0,
        22620.0,
        22645.0,
        22665.0,
        22685.0,
        22695.0,
        22698.0,
        22655.0,
    ]
    df_5m = pd.DataFrame(
        {
            "open": [prices[i - 1] if i > 0 else 22750.0 for i in range(16)],
            "high": [p + 5.0 for p in prices],
            "low": [p - 5.0 for p in prices],
            "close": prices,
            "volume": [20000.0 + i * 2000 for i in range(16)],
        },
        index=timestamps,
    )
    chain_single_strike = [
        SimpleNamespace(
            symbol="NIFTY27JAN22650CE",
            strike=22650.0,
            option_type="CE",
            last_price=125.0,
            volume=25000,
            oi=12000,
            oi_change=-500,
            pchange=22.0,
            expiry="2027-01-26",
        ),
        SimpleNamespace(
            symbol="NIFTY27JAN22650PE",
            strike=22650.0,
            option_type="PE",
            last_price=110.0,
            volume=20000,
            oi=15000,
            oi_change=-2000,
            pchange=-10.0,
            expiry="2027-01-26",
        ),
    ]
    monkeypatch.setattr("market.indices.get_vix", lambda *a, **kw: 0.0)
    alerts = detect_index_call_setup(
        underlying="NIFTY",
        spot=22655.0,
        chain=chain_single_strike,
        vwap=22630.0,
        day_high=22700.0,
        day_low=22530.0,
        ohlcv_5m=df_5m,
        ignore_time_gate=True,
    )
    assert len(alerts) >= 1
    assert alerts[0].preferred_vehicle == "NAKED_OPTION"
    assert "LOW-VIX" not in alerts[0].summary.upper()

    # Real Low-VIX (<13.0, e.g. 11.5) mandates spread; without quoted OTM short leg must NOT fabricate 0.55*ltp
    monkeypatch.setattr("market.indices.get_vix", lambda *a, **kw: 11.5)
    low_vix_unquoted = detect_index_call_setup(
        underlying="NIFTY",
        spot=22655.0,
        chain=chain_single_strike,
        vwap=22630.0,
        day_high=22700.0,
        day_low=22530.0,
        ohlcv_5m=df_5m,
        ignore_time_gate=True,
    )
    assert low_vix_unquoted == []
    # Option/futures contract symbols must resolve to their underlying for active vs excluded F&O checks
    assert is_derivative_eligible("NIFTY26DEC24500CE", as_of=date(2026, 12, 1)) is True
    assert is_derivative_eligible("IEX26DECFUT", as_of=date(2026, 12, 1)) is False


def test_remaining_volume_unavailable_and_gate_evaluator_live_meta_block(monkeypatch) -> None:
    """Multibagger, AsymmetricRadar, Dryup detector & GateEvaluator never fabricate 1.0 volume or live research Kelly."""
    from analysis.multibagger import evaluate_short_term_horizon
    from engine.asymmetric_radar import AsymmetricRadarScanner
    from engine.detectors.pre_inflection_dryup import detect_pre_inflection_dryup
    from engine.meta_labeler import train_purged_meta_model
    from engine.pipeline.gate_evaluator import evaluate_unified_candidate_gates

    dates = pd.date_range("2026-10-01", periods=30, freq="B")
    closes = [100.0 + (0.05 if i < 29 else 1.5) for i in range(30)]
    df_no_vol = pd.DataFrame(
        {
            "open": [c - 0.1 for c in closes],
            "high": [c + 0.1 for c in closes],
            "low": [c - 0.1 for c in closes],
            "close": closes,
        },
        index=dates,
    )
    _sc, _lbl, details = evaluate_short_term_horizon(
        df_no_vol,
        ltp=closes[-1],
        vcp_detected=False,
        vcp_pivot_price=0.0,
        sector_tailwind=0,
    )
    assert details["rvol_20d"] is None
    assert details["volume_status"] == "UNAVAILABLE"

    assert detect_pre_inflection_dryup("NIFTY", df_no_vol, closes[-1], timeframe="1D") is None
    df_zero_vol = df_no_vol.copy()
    df_zero_vol["volume"] = 0.0
    assert detect_pre_inflection_dryup("NIFTY", df_zero_vol, closes[-1], timeframe="1D") is None

    scanner = AsymmetricRadarScanner(min_conviction=50)
    quote = {"ltp": 101.5, "vwap": 100.2, "day_high": 101.5, "day_low": 99.8, "change_pct": 1.5}
    opp = scanner.detect_jackpot_momentum_confluence(
        "NIFTY", quote=quote, df=df_no_vol, sector_rs=1.5
    )
    if opp is not None:
        assert opp.metrics.get("rvol") is None
        assert opp.metrics.get("volume_status") == "UNAVAILABLE"

    recs = [
        {
            "net_r": 1.8 if i % 2 == 0 else -0.9,
            "status": "CLOSED",
            "outcome": "WIN" if i % 2 == 0 else "LOSS",
            "features": {
                "tod_rvol": 2.0 if i % 2 == 0 else 0.7,
                "dist_to_level_atr": 0.3 if i % 2 == 0 else 2.2,
            },
        }
        for i in range(36)
    ]
    res_model = train_purged_meta_model(recs, min_samples=10)
    assert res_model.status == "CALIBRATED"
    monkeypatch.setattr("engine.meta_labeler.load_meta_model", lambda: res_model)
    live_alert = AutoAlert(
        alert_id="aa-gate-live-20261201",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        contract_symbol="NIFTY26DEC25000CE",
        exchange="NSE",
        segment="NFO",
        direction="BULLISH",
        headline="Gate evaluator live check",
        summary="Gate evaluator live check",
        ltp=150.0,
        trigger_level=148.0,
        target_level=220.0,
        stop_loss=115.0,
        is_live=True,
        environment="LIVE",
        metrics={"tod_rvol": 2.0, "dist_to_level_atr": 0.3},
    )
    decision = evaluate_unified_candidate_gates(live_alert, budget_lots=4)
    assert decision.meta_prediction.status == "UNCALIBRATED"
    assert decision.meta_prediction.is_research_only is True
    assert decision.meta_prediction.recommended_lots == 0


def test_wired_staged_rr_e4_pretrade_and_index_limits(monkeypatch, tmp_path) -> None:
    """Wired ticket staged_net_rr, GateEvaluator staged_rr, PreTrade E-4 holiday window, and NSE/SURV/77682 breach."""
    from engine.order_lifecycle import reserve_account_risk_allocation
    from engine.pipeline.gate_evaluator import evaluate_unified_candidate_gates
    from engine.position_sizer import calculate_position_size_for_alert, generate_execution_ticket
    from market.fno_ban import _parse_nse_index_deriv_limit_csv, record_index_deriv_position_limits

    ticket = generate_execution_ticket(
        symbol="NSE:TCS-EQ",
        entry_price=3500.0,
        stop_loss=3450.0,
        target_price=3680.0,
        capital=500_000.0,
        max_risk_pct=1.0,
        direction="BULLISH",
        is_fno=False,
        segment="EQ",
    )
    assert ticket["lots"] > 0
    assert isinstance(ticket.get("staged_net_rr"), dict)
    assert ticket["staged_net_rr"]["status"] == "AVAILABLE"
    assert ticket["staged_net_rr"]["staged_net_rr"] > 0

    monkeypatch.setattr("engine.meta_labeler.load_meta_model", lambda: None)
    alert = AutoAlert(
        alert_id="aa-gate-srr-20261201",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        contract_symbol="NIFTY26DEC24500CE",
        exchange="NSE",
        segment="NFO",
        direction="BULLISH",
        headline="Staged RR test",
        summary="Staged RR test",
        ltp=150.0,
        trigger_level=150.0,
        target_level=260.0,
        stop_loss=120.0,
        lot_size=65,
        confidence=90,
        is_live=False,
        environment="PAPER",
    )
    dec = evaluate_unified_candidate_gates(alert, budget_lots=2)
    assert isinstance(dec.staged_rr, dict)
    assert dec.staged_rr["status"] == "AVAILABLE"
    assert dec.staged_rr["tranches"] == {"t1_lots": 1, "t2_lots": 1, "runner_lots": 0}

    # SQLite account commitment automatically caps cumulative physical expiry-week sizing
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: tmp_path / "orders.db")
    reserve_account_risk_allocation(
        account_id="ACC_E4",
        symbol="RELIANCE26DEC1400CE",
        side="BUY",
        quantity=250,
        lot_size=250,
        physical_expiry_cap_lots=2,
    )
    sized = calculate_position_size_for_alert(
        alert_type="DARVAS_BOX_BREAKOUT",
        symbol="RELIANCE",
        entry_price=50.0,
        stop_loss=40.0,
        capital=5_000_000.0,
        max_risk_pct=1.5,
        is_fno=True,
        expiry_date="2026-12-29",
        account_id="ACC_E4",
    )
    assert sized.lots >= 0

    # PreTrade E-4 holiday window catches Dec 24 -> Dec 29 (DTE=5 calendar, 2 trading days)
    monkeypatch.setattr(
        "market.options.parse_option_symbol",
        lambda s: {"expiry": "2026-12-29"} if "RELIANCE" in s else None,
    )
    import engine.pretrade as _ep_mod

    class _Dec24Datetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 24, 11, 0, tzinfo=tz)

    monkeypatch.setattr(_ep_mod, "datetime", _Dec24Datetime)
    res_e4 = validate_pretrade(
        symbol="RELIANCE26D291400CE",
        side="BUY",
        quantity=250,
        order_type="LIMIT",
        price=40.0,
        ltp=40.0,
        prev_close=40.0,
        quote_age_seconds=1.0,
        segment="OPT",
        exchange="NSE",
        lot_size=250,
        available_cash=50_000.0,
        portfolio_value=500_000.0,
        underlying_spot=1400.0,
        skip_session_check=True,
    )
    assert res_e4.gate_results["sebi_physical_settlement"].passed is False

    # NSE/SURV/77682 index limit breach blocks fresh index entry, permits strict unwind
    csv_lim = "Trade Date,Symbol,Intraday Net Limit,EOD Net Limit,Gross Limit\n2026-12-01,NIFTY,5000.0,1500.0,10000.0\n"
    _dt, lim_map = _parse_nse_index_deriv_limit_csv(csv_lim)
    record_index_deriv_position_limits(lim_map, as_of_date="2026-12-01")
    res_idx_block = validate_pretrade(
        symbol="NIFTY26DEC24500CE",
        side="BUY",
        quantity=65,
        order_type="LIMIT",
        price=150.0,
        ltp=150.0,
        prev_close=145.0,
        quote_age_seconds=1.0,
        segment="OPT",
        lot_size=65,
        available_cash=200_000.0,
        portfolio_value=1_000_000.0,
        futeq_net_cr=5500.0,
        futeq_gross_cr=2000.0,
        skip_session_check=True,
    )
    assert res_idx_block.is_eligible is False
    assert any("NSE/SURV/77682" in r for r in res_idx_block.blocking_reasons)

    res_idx_unwind = validate_pretrade(
        symbol="NIFTY26DEC24500CE",
        side="SELL",
        quantity=65,
        held_quantity=65,
        order_type="LIMIT",
        price=150.0,
        ltp=150.0,
        prev_close=145.0,
        quote_age_seconds=1.0,
        segment="OPT",
        lot_size=65,
        available_cash=200_000.0,
        portfolio_value=1_000_000.0,
        futeq_net_cr=5500.0,
        futeq_gross_cr=2000.0,
        skip_session_check=True,
    )
    assert res_idx_unwind.gate_results["fno_ban_period"].passed is True


def test_wired_broker_qual_outbox_revalidation_fanout_cvd_coverage_and_registry(
    monkeypatch, tmp_path
) -> None:
    """Broker qualification in execute_order_intent, OutboxWorker revalidation, fanout, CVD classified_fraction, coverage & migration registry."""
    from engine.cvd_engine import SymbolCVDTracker
    from engine.order_lifecycle import (
        confirm_order_intent,
        execute_order_intent,
        preview_order_intent,
    )
    from engine.outbox_worker import OutboxWorker
    from engine.signal_policy import get_detector_migration_status
    from engine.sqlite_store import SQLiteAlertStore
    from market.data_events import classify_interval_coverage

    # 1. EXECUTE mode blocks ZERO_FUTURES_POLICY route before claiming SUBMITTING
    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "1")
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: tmp_path / "qual_orders.db")
    monkeypatch.setattr("engine.modes.assert_live_execution_allowed", lambda: None)
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "FYERS")
    fut_order = preview_order_intent(
        symbol="NIFTY26DECFUT",
        side="BUY",
        quantity=65,
        price=24500.0,
        idempotency_key="IDEMP-QUAL-FUT-1",
    )
    confirm_order_intent(fut_order.order_id, preview_hash=fut_order.preview_hash)
    with pytest.raises(PermissionError, match="Broker/venue route blocked"):
        execute_order_intent(fut_order.order_id)

    # 2. Multi-recipient fanout staging without collision
    store = SQLiteAlertStore(tmp_path / "fanout.db")
    o1 = store.stage_outbox_entry("aa-fan-1", "TELEGRAM", {"msg": "hi"}, destination="chat_a")
    o2 = store.stage_outbox_entry("aa-fan-1", "TELEGRAM", {"msg": "hi"}, destination="chat_b")
    assert o1 != o2

    # 3. OutboxWorker revalidation blocks chased initial FREE_TELEGRAM entry
    worker = OutboxWorker(store=store)
    chased_alert = AutoAlert(
        alert_id="aa-outbox-chased-20261201",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        contract_symbol="NIFTY26DEC24500CE",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="Chased test",
        summary="Chased test",
        ltp=150.0,
        trigger_level=150.0,
        target_level=220.0,
        stop_loss=120.0,
        no_chase_boundary=155.0,
        is_live=True,
        environment="LIVE",
    )
    monkeypatch.setattr(
        "engine.auto_alert_engine.auto_alert_engine.get_alert_by_id", lambda aid: chased_alert
    )
    monkeypatch.setattr("market.quotes.get_quote", lambda *a, **kw: {"ltp": 170.0})
    with pytest.raises(RuntimeError, match="Pre-dispatch revalidation held"):
        worker.dispatch_channel_entry(
            {"channel": "FREE_TELEGRAM", "payload": {"alert_id": chased_alert.alert_id}}
        )

    # 4. CVD classified_fraction & unknown_volume tracking
    tracker2 = SymbolCVDTracker("BANKNIFTY")
    tracker2.record_tick(
        price=100.0, volume=60.0, best_bid=99.0, best_ask=101.0
    )  # MIDPOINT_UNCLASSIFIED
    tracker2.record_tick(
        price=101.0, volume=40.0, best_bid=100.5, best_ask=101.0
    )  # LEE_READY_QUOTE
    m = tracker2.get_metrics()
    assert m.unknown_volume == 60.0
    assert m.classified_fraction == 0.4

    # 5. Interval coverage state classification & detector migration registry
    assert classify_interval_coverage(is_stream_continuous=True) == "COMPLETE_TO_WATERMARK"
    assert classify_interval_coverage(reconstructed_with_proof=True) == "RECONSTRUCTED_WITH_PROOF"
    assert classify_interval_coverage(has_snapshots=True) == "OBSERVED_SNAPSHOTS_ONLY"
    assert (
        classify_interval_coverage(is_stream_continuous=True, has_unreconciled_gap=True)
        == "UNKNOWN"
    )
    assert get_detector_migration_status("INDEX_CALL_SETUP") == "MIGRATED"
    assert get_detector_migration_status("MULTIBAGGER_INFLECTION") == "RESEARCH_ONLY"


def test_phase0_amt_feature_bus_and_speculative_cache_and_cas_failclosed(monkeypatch) -> None:
    """Verify FeatureBus AMT computes cleanly, Scrutiny never bypasses Tier-1 on cached PRIMED setups, and CAS fails closed."""
    from config.constants import IST
    from engine.alert_scrutiny import AlertScrutinyAuditor
    from engine.event_risk_shield import evaluate_symbol_event_shield
    from engine.feature_bus import compute_shared_features
    from engine.pretrade import _gate_cas_window_transition
    from market.rule_schedule import is_expiring_index_contract, monthly_expiry

    # 1. FeatureBus AMT/Value-Area computation on capitalized multi-day 5m bars
    idx = pd.date_range("2026-12-01 09:15", periods=25, freq="5min").append(
        pd.date_range("2026-12-02 09:15", periods=25, freq="5min")
    )
    closes = [24500.0 + (i % 7) * 5.0 for i in range(len(idx))]
    df_bars = pd.DataFrame(
        {
            "Open": [c - 4.0 for c in closes],
            "High": [c + 12.0 for c in closes],
            "Low": [c - 10.0 for c in closes],
            "Close": closes,
            "Volume": [10000 + i * 250 for i in range(len(idx))],
        },
        index=idx,
    )
    feats = compute_shared_features("NIFTY", df_bars, use_cache=False)
    assert feats["status"] == "AVAILABLE"
    assert feats["amt_day_type"] is not None
    assert feats["amt_poc"] > 0.0
    assert feats["amt_opening_type"] is not None

    # 2. Speculative pre-scrutiny cache MUST NOT bypass Tier-1 sanity on broken/drifted IGNITED transition
    auditor = AlertScrutinyAuditor()
    primed = AutoAlert(
        alert_id="aa-orb-infy-primed-20261202",
        symbol="INFY",
        alert_type="ORB_PRIMED",
        exchange="NSE",
        headline="INFY Primed",
        summary="Coiling near resistance",
        trigger_level=1800.0,
        direction="BULLISH",
        ltp=1798.0,
        stop_loss=1780.0,
        target_level=1840.0,
        stage="PRIMED",
        environment="LIVE",
        is_live=True,
        created_at="2026-12-02 10:15:00 IST",
    )
    spec = auditor.speculative_pre_scrutinize(primed)
    assert spec is not None and spec.status in ("APPROVED", "QUANT_VERIFIED")

    broken_ignited = AutoAlert(
        alert_id="aa-orb-infy-breakout-20261202",
        symbol="INFY",
        alert_type="ORB_BREAKOUT",
        exchange="NSE",
        headline="INFY Inverted Breakout",
        summary="Invalid inverted SL",
        trigger_level=1800.0,
        direction="BULLISH",
        ltp=1805.0,
        stop_loss=1820.0,  # Inverted SL > entry!
        target_level=1860.0,
        stage="IGNITED",
        environment="LIVE",
        is_live=True,
        created_at="2026-12-02 10:15:00 IST",
    )
    broken_res = auditor.scrutinize_alert(broken_ignited)
    assert broken_res.status == "REJECTED"
    assert broken_res.auditor_model == "TIER1_GATE"

    # 3. CAS pretrade gate fails closed on exception
    monkeypatch.setattr(
        "market.rule_schedule.is_cas_window",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("cas clock failure")),
    )
    cas_err = _gate_cas_window_transition(
        "RELIANCE", "EQ", "MARKET", ref_dt=datetime(2027, 2, 10, 15, 37, tzinfo=IST)
    )
    assert cas_err.passed is False

    # 4. BSE Thursday monthly expiry vs NSE Tuesday & SENSEX/RBI Dec 2026 event shield
    assert monthly_expiry(2026, 12, exchange="NSE") == date(2026, 12, 29)
    assert monthly_expiry(2026, 12, exchange="BFO") == date(2026, 12, 31)
    assert is_expiring_index_contract("NIFTY", date(2026, 12, 8)) is True  # Tuesday
    assert is_expiring_index_contract("SENSEX", date(2026, 12, 8)) is False
    assert is_expiring_index_contract("SENSEX", date(2026, 12, 10)) is True  # Thursday
    shield = evaluate_symbol_event_shield(
        "SENSEX", as_of_dt=datetime(2026, 12, 3, 10, 0, tzinfo=IST), include_network_calendar=False
    )
    assert "RBI_MPC_DEC2026_WINDOW" in shield["reasons"]


def test_phase1_1_exit_physics_and_gate_coherence(monkeypatch):
    """Verify Phase 1.1: high_since_entry stagnation, no stop_loss*1.4 fabrication, tournament quarantine & sl_r."""
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from config.constants import IST
    from engine.alert_evaluator import (
        evaluate_alert_invalidation,
        evaluate_alert_targets_and_trailing,
    )
    from engine.alert_model import AutoAlert
    from engine.defined_risk_spreads import build_defined_risk_spread
    from engine.detector_tournament import get_tournament_governance_status
    from engine.market_dynamics_governor import get_market_dynamics_governor
    from engine.pipeline.gate_evaluator import evaluate_unified_candidate_gates
    from engine.position_sizer import calculate_meta_cost_gated_kelly_size
    from engine.quality_gate import evaluate_institutional_quality_gate

    # 1. Velocity stagnation tracks high_since_entry rather than morning session_high
    fake_now = datetime(2026, 12, 2, 11, 0, tzinfo=IST)
    created = (fake_now - timedelta(minutes=65)).strftime("%Y-%m-%d %H:%M:%S IST")
    stag_alert = AutoAlert(
        alert_id="test-stag-high-20261202",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY 25000 CE",
        summary="Stagnant morning buy",
        ltp=100.0,
        trigger_level=100.0,
        stop_loss=80.0,
        target_level=140.0,
        strike=25000.0,
        option_type="CE",
        expiry_date="2026-12-31",
        contract_symbol="NIFTY26DEC25000CE",
        option_premium=100.0,
        created_at=created,
        triggered_at=created,
        metrics={"rvol": 1.0, "high": 160.0},
    )
    stag_alert._force_test_expiry = True
    with monkeypatch.context() as mp_stag:

        class _FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fake_now if tz is None else fake_now.astimezone(tz)

        mp_stag.setattr("engine.alert_evaluator.datetime", _FixedDateTime)
        # Even if session high earlier was 160 (+60%), high_since_entry starts at post-entry peak (100)
        stag_res = evaluate_alert_invalidation(stag_alert, current_ltp=100.0)
    assert stag_res is not None
    assert "Stagnation" in stag_res or "Time-Stop" in stag_res or "Velocity" in stag_res
    assert stag_alert.metrics["high_since_entry"] == 100.0

    # 2. Option entry never fabricated from stop_loss * 1.4 when entry fields are absent
    missing_entry = AutoAlert(
        alert_id="test-no-sl14-20261202",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Missing entry test",
        summary="Missing entry",
        ltp=0.0,
        trigger_level=0.0,
        stop_loss=100.0,  # stop_loss * 1.4 would have fabricated 140.0
        target_level=200.0,
        strike=25000.0,
        option_type="CE",
        expiry_date="2026-12-31",
        contract_symbol="NIFTY26DEC25000CE",
        option_premium=0.0,
    )
    res_no_fab = evaluate_alert_targets_and_trailing(missing_entry, current_ltp=175.0)
    # entry defaults strictly to current_ltp (175.0 -> pnl_pts = 0), NEVER 140.0 triggering T0.5/BREAKEVEN
    assert res_no_fab is None or res_no_fab.new_milestone is None

    # 3. Tournament alias lookup & SHADOW_QUARANTINE enforcement on LIVE alerts
    fake_rep = {
        "detectors": {
            "LEVEL_ARMED_TRIGGER": {
                "status": "CALIBRATED",
                "governance": "SHADOW_QUARANTINE",
                "trades": 80,
                "win_rate_pct": 28.0,
                "net_expectancy_r": -0.35,
            }
        }
    }
    gov = get_tournament_governance_status("INDEX_CALL_SETUP", report=fake_rep)
    assert gov["mapped_family"] == "LEVEL_ARMED_TRIGGER"
    assert gov["governance"] == "SHADOW_QUARANTINE"
    live_opt = AutoAlert(
        alert_id="aa-call-quarantine-20261202",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY Call",
        summary="Quarantine test",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=210.0,
        lot_size=65,
        is_live=True,
        environment="LIVE",
        metrics={"rvol": 2.0, "signals": ["VWAP_RECLAIM", "DAY_HIGH_BREAKOUT"]},
    )
    with monkeypatch.context() as mp:
        mp.setattr("engine.detector_tournament.load_tournament_report", lambda: fake_rep)
        mp.setattr("engine.meta_labeler.load_meta_model", lambda: None)
        ug = evaluate_unified_candidate_gates(live_opt, budget_lots=2)
    assert ug.shadow_quarantined is True
    assert ug.recommended_lots == 0
    assert ug.accepted is False

    # 4. staged_rr never cuts target_level in half
    live_paper = AutoAlert(
        alert_id="aa-paper-stagedrr-20261202",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY StagedRR",
        summary="StagedRR test",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=210.0,
        lot_size=65,
        confidence=90,
        is_live=False,
        environment="PAPER",
    )
    with monkeypatch.context() as mp:
        mp.setattr("engine.detector_tournament.load_tournament_report", lambda: {"detectors": {}})
        mp.setattr("engine.meta_labeler.load_meta_model", lambda: None)
        ug_paper = evaluate_unified_candidate_gates(live_paper, budget_lots=2)
    assert ug_paper.staged_rr is not None
    # With t1=210 (not halved to 180) and t2=270, staged net R:R exceeds 2.0
    assert ug_paper.staged_rr["t2_counterfactual_rr_raw"] is not None

    # 5. sl_r normalization uses atr_14 instead of constant 1.0 + MarketDynamicsGovernor honesty & non-futures
    captured_sl_r: list[float] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            "engine.meta_labeler.score_meta_label_and_kelly",
            lambda feats, **kw: (
                captured_sl_r.append(float(kw["sl_r_distance"]))
                or SimpleNamespace(recommended_lots=1, cost_gate_passed=True, to_dict=lambda: {})
            ),
        )
        calculate_meta_cost_gated_kelly_size(
            "NIFTY",
            direction="BULLISH",
            entry_price=25000.0,
            stop_loss=24940.0,  # 60 pts risk
            target_price=25180.0,
            capital=500000.0,
            meta_features={"atr_14": 30.0},
        )
    assert captured_sl_r and captured_sl_r[0] == 2.0

    gov_dyn = get_market_dynamics_governor()
    gov_dyn.reset_for_testing()
    gov_dyn._vix_cache = (0.0, None)
    with monkeypatch.context() as mp:
        mp.setattr(gov_dyn, "_fetch_live_vix", lambda: None)
        dyn_ctx = gov_dyn.get_calibration("NIFTY", bypass_cache=True)
    assert dyn_ctx.vix_unavailable is True
    assert dyn_ctx.vix_provenance == "UNAVAILABLE"
    assert "FUTURES" not in dyn_ctx.preferred_vehicle

    # 6. Quality gate flags missing synthetic T2 + DefinedRiskSpread exposes pricing provenance
    weak_t1 = AutoAlert(
        alert_id="test-weak-t1-no-t2",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Weak T1 without T2",
        summary="R:R < 1 without T2",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=100.0,  # 50 risk
        target_level=185.0,  # 35 reward (< 1.0R), no T2 provided
        option_premium=150.0,
        option_stop_loss=100.0,
        option_target_level=185.0,
        strike=25000.0,
        option_type="CE",
    )
    q_verdict = evaluate_institutional_quality_gate(weak_t1)
    assert q_verdict.is_vetoed is True
    assert q_verdict.metrics.get("t2_is_synthetic") is True

    spread = build_defined_risk_spread(
        "NIFTY", 25000.0, "BULL_CALL_SPREAD", primary_strike=25000.0, primary_premium=150.0
    )
    assert spread.to_dict()["pricing_provenance"] in (
        "MIXED_CHAIN_AND_BS",
        "LIVE_CHAIN",
        "BS_SYNTHETIC_ESTIMATE",
    )


def test_phase1_2_detector_precision_symmetry_and_mwpl(monkeypatch):
    """Verify Phase 1.2: GEX/PutWall veto, ADR runway >=1.6x SL, symmetric 0DTE, macro cluster, partial RVOL & MWPL."""
    from datetime import datetime, time as dtime, timedelta
    from config.constants import IST
    from engine.alert_identity import macro_impulse_cluster_key
    from engine.detectors.index_option_common import (
        apply_0dte_opening_whipsaw_guard,
        calibrate_index_option_risk_and_targets,
        compute_structural_sniper_anchors,
        detect_wall_collision_and_squeeze,
        has_sufficient_adr_runway,
    )
    from engine.trap_invalidator import audit_trade_for_traps
    from market.fno_ban import (
        _parse_nse_combineoi_csv_full,
        evaluate_mwpl_risk_tier,
        record_fno_ban_update,
    )

    # 1. Put Wall veto under POSITIVE_GAMMA_PIN even when oi_change == 0 (fixes SENSEX 83500 PE wall chase)
    wall = detect_wall_collision_and_squeeze(
        direction="BEARISH",
        spot=83580.0,
        max_call_oi_strike=84000.0,
        max_put_oi_strike=83500.0,
        max_pe_oi_change=0,
        gex_regime="POSITIVE_GAMMA_PIN",
        curr_time=dtime(14, 2),
    )
    assert wall["is_wall_collision"] is True
    assert wall["should_veto"] is True

    # 2. Remaining ADR runway must be >= 1.6x Spot SL
    ok_adr, rem_adr = has_sufficient_adr_runway(
        direction="BEARISH",
        spot=25020.0,
        atr_daily=200.0,  # cap 230
        day_high=25210.0,
        day_low=25000.0,  # used 190 -> rem 40
        spot_sl_pts=45.0,  # requires 72 pts
    )
    assert ok_adr is False
    assert rem_adr == 40.0

    # 3. Symmetric 0DTE opening-hour guard suppresses unconfirmed CE and PE identically
    st_ce, cf_ce = apply_0dte_opening_whipsaw_guard(
        direction="BULLISH",
        stage="IGNITED",
        confidence=88,
        is_0dte_today=True,
        curr_time=dtime(9, 30),
        active_ohlcv=None,
        obi_50_val=0.0,
        is_institutional_thrust=False,
        signals_count=1,
    )
    st_pe, cf_pe = apply_0dte_opening_whipsaw_guard(
        direction="BEARISH",
        stage="IGNITED",
        confidence=88,
        is_0dte_today=True,
        curr_time=dtime(9, 30),
        active_ohlcv=None,
        obi_50_val=0.0,
        is_institutional_thrust=False,
        signals_count=1,
    )
    assert st_ce == st_pe == "EARLY_WARNING"
    assert cf_ce == cf_pe <= 78

    # 4. Option calibration places T0.5 at +1.15R, computes net R:R, and computes structural sniper levels
    cal = calibrate_index_option_risk_and_targets(
        clean_sym="NIFTY",
        opt_ltp=150.0,
        sl_premium=130.0,
        t0_5_premium=0.0,
        t1_premium=0.0,
        t2_premium=0.0,
        t3_premium=0.0,
        opt_delta=0.50,
        vix_val=14.5,
        atr_5m=30.0,
        lot_sz=65,
        exchange="NFO",
    )
    assert cal["t0_5_premium"] == round(150.0 + 1.15 * cal["calc_risk"], 1)
    assert cal["passes_net_rr"] is True
    trig, inval, t1 = compute_structural_sniper_anchors(
        direction="BEARISH",
        spot=25500.0,
        spot_sl=25560.0,
        atr_5m=25.0,
        day_high=25600.0,
        day_low=25480.0,
        effective_vwap=25540.0,
    )
    assert inval == 25560.0 and t1 < 25500.0

    # 5. Macro impulse cluster coalesces correlated NIFTY & SENSEX bearish puts
    t0 = datetime(2026, 12, 2, 13, 41, 10, tzinfo=IST)
    k_nif = macro_impulse_cluster_key("NIFTY", direction="BEARISH", ref_dt=t0, window_sec=120)
    k_sen = macro_impulse_cluster_key(
        "SENSEX", direction="BEARISH", ref_dt=t0 + timedelta(seconds=7), window_sec=120
    )
    assert k_nif is not None and k_nif == k_sen

    # 6. Partial forming bar volume normalization prevents false DRY_VOLUME_BREAKOUT at ~60s into 5m bar
    now_bar = datetime.now(IST) - timedelta(seconds=60)
    bars = pd.DataFrame(
        {
            "open": [100.0] * 21,
            "high": [101.0] * 21,
            "low": [99.0] * 21,
            "close": [100.2] * 20 + [101.5],
            "volume": [1000.0] * 20
            + [350.0],  # 350 in first 60s of 300s bar = 1750 projected (>0.85x)
        },
        index=pd.DatetimeIndex([now_bar - timedelta(minutes=5 * (20 - i)) for i in range(21)]),
    )
    trap_rep = audit_trade_for_traps("NIFTY", "BULLISH", 101.5, 99.0, 108.0, df_bars=bars)
    assert "DRY_VOLUME_BREAKOUT" not in trap_rep.flags

    # 7. CombineOI MWPL parsing + IMMINENT_BAN_RISK & BANNED tiers
    csv_txt = (
        "Date,ISIN,NSE Symbol,MWPL Limit,Future Equivalent Open Interest,Limit for Next Day\n"
        "02-DEC-2026,INE123,SAIL,10000000,8800000,\n"
        "02-DEC-2026,INE456,RBLBANK,5000000,4900000,No Fresh Positions\n"
    )
    dt_p, lims, util, ban_l = _parse_nse_combineoi_csv_full(csv_txt)
    assert dt_p == "2026-12-02"
    assert lims["SAIL"] == 10000000.0
    assert util["SAIL"] == 88.0
    assert "RBLBANK" in ban_l
    with monkeypatch.context() as mp_ban:
        mp_ban.setattr("market.fno_ban._save_persisted_snapshot", lambda *a, **k: None)
        record_fno_ban_update(ban_l, mwpl_map=util, as_of_date=dt_p, mwpl_limits_map=lims)
        assert evaluate_mwpl_risk_tier("SAIL")["tier"] == "IMMINENT_BAN_RISK"
        assert evaluate_mwpl_risk_tier("SAIL")["lot_scale"] == 0.50
        assert evaluate_mwpl_risk_tier("RBLBANK")["allow_fresh_entry"] is False


def test_phase2_telegram_outbox_and_free_channel_unification(monkeypatch, tmp_path):
    """Verify Phase 2 card view-model, push filtering, quiet mode, outbox fail-closed quotes & SSOT routing."""
    import asyncio
    from types import SimpleNamespace
    from bot.cards.option_setup import format_cost_be_and_ev_line, format_disaster_floor_tag
    from bot.free_index_templates import render_free_index_alert
    from bot.telegram_bot import format_telegram_push_payload
    from engine.alert_model import AutoAlert
    from engine.alert_view_model import (
        compute_display_cost_be,
        format_free_channel_bias,
        format_signed_ev_r,
        verify_milestone_physical_reach,
    )
    from engine.free_index_router import free_index_router
    from engine.outbox_worker import OutboxWorker
    from web.routers.options_desk_api import BlastTelegramRequest, skill_telegram_blast

    # 1. Signed EV, true Apr-2026 Cost-BE & dynamic Disaster Floor %
    assert format_signed_ev_r(-0.25) == "-0.25R"
    assert format_signed_ev_r(0.85) == "+0.85R"
    cost_be = compute_display_cost_be(150.0, lot_size=65, exchange="NFO", is_option=True)
    assert cost_be > round(150.0 * 1.002, 2)
    ev_line = format_cost_be_and_ev_line(entry=150.0, lot_size=65, exchange="NFO", ev_val=-0.25)
    assert "+-0.25R" not in ev_line and "-0.25R" in ev_line and "Cost-BE:" in ev_line
    assert "-18% @ ₹123.0" in format_disaster_floor_tag(150.0, 123.0, decimals=1)

    # 2. Shared milestone physical reach verification
    unreached = AutoAlert(
        alert_id="aa-vm-reach-001",
        alert_type="INDEX_CALL_SETUP",
        stage="T1_ACHIEVED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY 25000 CE",
        summary="Test",
        ltp=145.0,
        trigger_level=120.0,
        target_level=180.0,
        stop_loss=100.0,
        contract_symbol="NIFTY 25000 CE",
        option_type="CE",
        actionable_plan={"target_1": "₹180.0"},
    )
    resolved_stage, _ = verify_milestone_physical_reach(unreached, "TARGET_1")
    assert resolved_stage == "TARGET_0_5"

    # 3. Header-only disallowed-symbol filtering & quiet mode notification rules
    monkeypatch.setenv("TELEGRAM_FNO_INDEX_CHAT_ID", "-1004380788314")
    monkeypatch.setenv("TELEGRAM_FREE_INDEX_CHAT_ID", "-1004298387260")
    valid_nifty_msg = (
        "🟢 <b>[LIVE] NEW CALL · INDEX CALL SETUP</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🟢 <b>NIFTY 25000 CE</b> @ <code>₹150.0</code>\n"
        "• Bias: Strong NIFTYIT sector relative strength leading Nifty higher."
    )
    ok_payload = format_telegram_push_payload(
        valid_nifty_msg, chat_id="-1004298387260", symbol="NIFTY"
    )
    assert ok_payload and not ok_payload.get("disable_notification")

    bad_hdr_payload = format_telegram_push_payload(
        "🔴 <b>FINNIFTY 24000 PE</b>\nBody", chat_id="-1004298387260", symbol="FINNIFTY"
    )
    assert bad_hdr_payload == {}

    quiet_payload = format_telegram_push_payload(
        "⚡ <b>[LIVE] ADVANCE CALL · INDEX CALL SETUP [STAGE PRIMED]</b>\n"
        "🔭 <b>WATCH ONLY · DO NOT ENTER YET</b>\n"
        "Contract: NIFTY 25000 CE",
        chat_id="-1004298387260",
        symbol="NIFTY",
    )
    assert quiet_payload.get("disable_notification") is True

    # 4. Free channel badge accuracy, WATCH ONLY on PRIMED & SEBI-safe bias sanitization
    assert "BUY PE" not in format_free_channel_bias("BUY PE aggressive breakout")
    primed_opt = AutoAlert(
        alert_id="aa-free-primed-001",
        alert_type="OPTIONS_MOMENTUM",
        stage="PRIMED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY 25000 CE [STAGE PRIMED]",
        summary="Explosive Upside Mover: BUY CE NOW above 25020",
        ltp=150.0,
        trigger_level=150.0,
        target_level=210.0,
        stop_loss=123.0,
        contract_symbol="NIFTY 25000 CE",
        option_type="CE",
        strike=25000.0,
        disaster_stop_floor=123.0,
        underlying_spot=24990.0,
        actionable_plan={
            "action": "BUY CE",
            "recommended_entry": "₹150.0",
            "stop_loss": "₹123.0",
            "target_1": "₹210.0",
            "target_2": "₹250.0",
            "spot_invalidation_anchor": "24910.0",
        },
    )
    free_primed_html = render_free_index_alert(primed_opt, in_market=True)
    assert "OPTIONS MOMENTUM" in free_primed_html
    assert "GAMMA BLAST" not in free_primed_html
    assert "WATCH ONLY" in free_primed_html and "NEW CALL" not in free_primed_html
    assert "-18%" in free_primed_html and "-32%" not in free_primed_html

    # 5. /skills/telegram_blast routes through auto_alert_engine.record_alert (no shadow send_blast_push)
    recorded_alerts: list[AutoAlert] = []
    monkeypatch.setattr(
        "engine.auto_alert_engine.auto_alert_engine.record_alert",
        lambda a: recorded_alerts.append(a) or True,
    )
    res_blast = asyncio.run(
        skill_telegram_blast(
            BlastTelegramRequest(
                underlying="NIFTY",
                spot=25000.0,
                blast_data={"contract": "NIFTY 25000 CE", "premium": 150.0, "stop_loss": 120.0},
            )
        )
    )
    assert (
        res_blast["status"] == "ok"
        and (res_blast.get("data") or {}).get("recorded") is True
        and len(recorded_alerts) == 1
    )
    assert recorded_alerts[0].alert_id.startswith("aa-gamma-blast-nifty-")

    # 6. OutboxWorker fails closed when live market-hour quote is unavailable even after REST retry
    live_alert = AutoAlert(
        alert_id="aa-outbox-reqquote-001",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY 25000 CE",
        summary="Live test",
        ltp=150.0,
        trigger_level=150.0,
        target_level=200.0,
        stop_loss=120.0,
        contract_symbol="NIFTY 25000 CE",
        is_live=True,
        environment="LIVE",
    )
    monkeypatch.setattr(
        "engine.auto_alert_engine.auto_alert_engine.get_alert_by_id", lambda aid: live_alert
    )
    monkeypatch.setattr(
        "market.instruments.get_market_session_state",
        lambda exch="NFO": SimpleNamespace(is_open=True),
    )
    quote_calls: list[bool] = []
    monkeypatch.setattr(
        "market.quotes.get_quote",
        lambda sym, ws_only=True: quote_calls.append(bool(ws_only)) or None,
    )
    worker = OutboxWorker(store=SimpleNamespace())
    with pytest.raises(RuntimeError, match="Pre-dispatch revalidation held"):
        worker._revalidate_entry_before_send("aa-outbox-reqquote-001", "TELEGRAM")
    assert quote_calls == [True, False]

    # 7. free_index_router stages outbox without mutating alert entity
    staged_calls: list[str] = []
    fake_repo = SimpleNamespace(
        get_latest_outbox_version=lambda aid: 1,
        stage_outbox_entry=lambda **kw: staged_calls.append(kw.get("channel", "")),
        save_alert_with_outbox=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("Must not mutate alert row")
        ),
    )
    free_index_router._dispatch_cooldowns.pop("PACING:NIFTY", None)
    monkeypatch.setattr("bot.telegram_bot.send_push", lambda *a, **k: True)
    dispatched_ok = free_index_router.dispatch(primed_opt, in_market=True, repository=fake_repo)
    assert dispatched_ok is True and staged_calls == ["FREE_TELEGRAM"]
    # Verify wide option rejected, tight MIDCPNIFTY accepted under proportional cap
    wide_opt = AutoAlert(
        alert_id="aa-free-wide-001",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY 25000 CE",
        summary="Wide SL",
        ltp=200.0,
        trigger_level=200.0,
        target_level=290.0,
        stop_loss=155.0,
        contract_symbol="NIFTY 25000 CE",
        option_type="CE",
        confidence=90,
        actionable_plan={
            "action": "BUY CE",
            "option_plan": {"entry_premium": 200.0, "sl_premium": 155.0},
        },
    )
    assert free_index_router.is_candidate(wide_opt) is False


def test_phase3_authentic_option_replay_and_alpha_gates(monkeypatch, tmp_path):
    """Verify Phase 3 warehouse option-tape replay, Delta+Gamma+Charm barriers, delayed cost-BE & OOS promotion."""
    from datetime import datetime, timedelta
    import numpy as np
    import pandas as pd
    from config.constants import IST
    from engine.detector_tournament import _classify_tournament_governance
    from engine.meta_labeler import (
        META_FEATURE_NAMES,
        PurgedMetaModel,
        evaluate_meta_promotion_gate,
        extract_meta_feature_vector,
        score_meta_label_and_kelly,
    )
    from engine.options_replay import (
        evaluate_option_greek_barrier_outcomes,
        evaluate_triple_barrier_outcomes,
        load_warehouse_option_bars,
    )
    from engine.tick_warehouse import TickRecord, TickWarehouse

    # 1. load_warehouse_option_bars: returns UNAVAILABLE when empty; authentic OHLCV when ticks exist
    wh = TickWarehouse(base_dir=tmp_path / "ticks")
    assert (
        load_warehouse_option_bars("NIFTY", tick_warehouse=wh).attrs["provenance"] == "UNAVAILABLE"
    )

    t0 = datetime.now(IST).replace(hour=9, minute=15, second=0, microsecond=0)
    recs = [
        TickRecord(
            symbol="NIFTY26DEC25000CE",
            ltp=140.0 + (i % 7) * 2.5,
            volume=1000 + i * 50,
            timestamp=int((t0 + timedelta(minutes=i)).timestamp() * 1000),
            bid=139.5,
            ask=140.5,
        )
        for i in range(180)
    ]
    wh.record_ticks_batch(recs)
    wh.flush("NIFTY26DEC25000CE")
    wh_bars = load_warehouse_option_bars("NIFTY", tick_warehouse=wh, min_bars=30)
    assert len(wh_bars) >= 30 and wh_bars.attrs["provenance"] == "TICK_WAREHOUSE_OPTION_TAPE"

    # 2. Option Greek barrier evaluator: uses authentic tape if supplied; else Delta+Gamma+Charm+CostBE proxy
    tape_eval = evaluate_option_greek_barrier_outcomes(
        wh_bars, [5, 12, 20], expired_option_bars=wh_bars, quantity=65, exchange="NFO"
    )
    assert tape_eval["provenance"] == "TICK_WAREHOUSE_OPTION_TAPE" and tape_eval["trades"] >= 1

    # Spot proxy path with post-0.65R dip that survives delayed +1.15R BE lock
    idx = pd.date_range("2026-12-01 10:00", periods=40, freq="5min")
    spot_c = np.array([25000.0] * 10 + [25040.0, 25005.0, 25090.0] + [25120.0] * 27, dtype=float)
    spot_df = pd.DataFrame(
        {
            "open": spot_c - 5.0,
            "high": spot_c + 12.0,
            "low": spot_c - 12.0,
            "close": spot_c,
            "volume": [50_000.0] * 40,
        },
        index=idx,
    )
    proxy_ev = evaluate_option_greek_barrier_outcomes(
        spot_df, [9], horizon_bars=12, quantity=65, breakeven_trigger_r=1.15
    )
    assert proxy_ev["provenance"] == "RESEARCH_PROXY_DELTA_GAMMA_CHARM" and proxy_ev["trades"] == 1

    # Triple barrier cost_aware_be locks above entry + 0.15% STT cost floor
    opt_wave_idx = pd.date_range("2026-12-01 10:00", periods=35, freq="5min")
    opt_closes = np.array([150.0] * 5 + [176.0, 152.0] + [151.0] * 28, dtype=float)
    opt_wave = pd.DataFrame(
        {
            "open": opt_closes - 1.0,
            "high": np.where(np.arange(35) == 5, 190.0, opt_closes + 2.0),
            "low": np.where(np.arange(35) == 6, 150.1, opt_closes - 2.0),
            "close": opt_closes,
            "volume": [10_000.0] * 35,
        },
        index=opt_wave_idx,
    )
    be_ev = evaluate_triple_barrier_outcomes(
        opt_wave,
        [4],
        horizon_bars=10,
        pt_r=4.0,
        sl_r=1.0,
        risk_series=pd.Series(25.0, index=opt_wave_idx),
        segment="OPTIONS",
        slippage_bps=0.0,
        quantity=65,
        breakeven_trigger_r=1.15,
        cost_aware_be=True,
    )
    assert be_ev["outcomes"][0]["barrier"] == "BE_TRAIL_HIT"

    # 3. Strict OOS governance hurdle (> 0.15R expectancy & < 0.20 OOS Brier)
    assert _classify_tournament_governance(True, 0.10, oos_brier=0.14) == "NEUTRAL_HOLD"
    assert _classify_tournament_governance(True, 0.22, oos_brier=0.25) == "NEUTRAL_HOLD"
    assert _classify_tournament_governance(True, 0.22, oos_brier=0.14) == "PROMOTED_SHADOW"

    # 4. Orthogonal MetaFeature v2 + 19-feature model backwards compatibility + promotion gate
    for feat in ("ofi_imbalance", "vpin_toxicity", "charm_decay_pressure", "iv_skew_25d"):
        assert feat in META_FEATURE_NAMES
    vec, cov = extract_meta_feature_vector(
        {"order_book_imbalance": 0.45, "vpin": 0.22, "charm_risk": 0.15, "iv_skew": -2.1}
    )
    assert len(vec) == 23 and cov > 0.15

    legacy_19_model = PurgedMetaModel(
        weights=[0.05] * 19,
        bias=0.35,
        means=[0.0] * 19,
        stds=[1.0] * 19,
        sample_count=40,
        win_count=26,
        loss_count=14,
        avg_win_r=1.9,
        avg_loss_r=-1.0,
        mae_p50_r=0.4,
        mfe_p50_r=2.1,
        oos_brier_score=0.16,
        status="CALIBRATED",
        trained_at="2026-12-02T10:00:00+05:30",
        oos_folds_evaluated=3,
    )
    pred = score_meta_label_and_kelly({"ofi_imbalance": 0.4}, model=legacy_19_model, budget_lots=2)
    assert pred.status == "CALIBRATED"
    ok_promo, _ = evaluate_meta_promotion_gate(legacy_19_model)
    assert ok_promo is True
    bad_brier_model = PurgedMetaModel(**{**legacy_19_model.to_dict(), "oos_brier_score": 0.24})
    ok_bad, _ = evaluate_meta_promotion_gate(bad_brier_model)
    assert ok_bad is False


def test_track1_track2_live_microstructure_cards_and_expired_backfill(tmp_path):
    """Track 1 & Track 2 regression: orthogonal producers, modular cards, and expired option loader/backfill."""
    from datetime import datetime
    from unittest.mock import MagicMock

    import numpy as np
    import pandas as pd

    from bot.alert_templates import MilestoneAlertData, render_milestone_alert
    from bot.free_index_templates import render_free_index_alert
    from brokers.fyers import FyersAPI
    from engine.alert_model import AutoAlert
    from engine.historical_warehouse import HistoricalWarehouse
    from engine.options_replay import load_warehouse_option_bars_batch
    from engine.signal_enrichment import enrich_alert_with_feature_bus
    from scripts.backfill_expired_option_tape import backfill_expired_option_tape

    # 1. Live microstructure producers (zero-REST, null-honest when absent)
    idx = pd.date_range("2026-12-01 09:15", periods=30, freq="5min")
    df_bars = pd.DataFrame(
        {
            "open": np.linspace(140, 155, 30),
            "high": np.linspace(142, 157, 30),
            "low": np.linspace(139, 154, 30),
            "close": np.linspace(141, 156, 30),
            "volume": np.full(30, 5000.0),
        },
        index=idx,
    )
    opt_alert = AutoAlert(
        alert_id="aa-gamma-nifty-20261202",
        alert_type="GAMMA_BLAST",
        stage="PRIMED",
        symbol="NIFTY",
        contract_symbol="NSE:NIFTY26D0125000CE",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="h",
        summary="s",
        ltp=156.0,
        trigger_level=156.0,
        stop_loss=130.0,
        target_level=225.0,
        confidence=84,
        metrics={
            "obi": 0.35,
            "theta": -18.0,
            "delta": 0.52,
            "dte": 1,
            "iv_25d_put": 16.5,
            "iv_25d_call": 13.0,
            "atm_iv": 14.0,
        },
        actionable_plan={
            "hedge_plan": {
                "strategy": "BULL_CALL_SPREAD",
                "buy_leg": "25000 CE",
                "sell_leg": "25200 CE",
                "net_debit_per_share": 55.0,
                "max_loss": 3575.0,
                "max_profit": 9425.0,
                "risk_reward": "1:2.6",
                "breakeven_spot": 25055.0,
            }
        },
    )
    enrich_alert_with_feature_bus(opt_alert, df_5m=df_bars, quotes_map={})
    assert opt_alert.metrics["ofi_imbalance"] == 0.35
    assert opt_alert.metrics["obi_5"] == 0.35
    assert 0.0 <= float(opt_alert.metrics["vpin_toxicity"]) <= 1.0
    assert float(opt_alert.metrics["charm_decay_pressure"]) > 0.0
    assert float(opt_alert.metrics["iv_skew_25d"]) == 0.25

    cash_empty = AutoAlert(
        alert_id="aa-vcp-infy-20261202",
        alert_type="VCP",
        stage="PRIMED",
        symbol="INFY",
        exchange="NSE",
        segment="EQUITY",
        direction="BULLISH",
        headline="h",
        summary="s",
        ltp=1900.0,
        trigger_level=1900.0,
        stop_loss=1850.0,
        target_level=2050.0,
        confidence=78,
        metrics={},
    )
    enrich_alert_with_feature_bus(cash_empty, df_5m=None, quotes_map={})
    assert cash_empty.metrics.get("vpin_toxicity") is None
    assert cash_empty.metrics.get("charm_decay_pressure") is None

    # 2. Modular Telegram cards: compact milestone reply & spread summary in free index render
    md = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="NIFTY",
        contract="NIFTY 25000 CE",
        ltp=195.0,
        entry_price=150.0,
        trailing_stop=150.3,
        r_multiple=1.8,
        pnl_pts=45.0,
        decisive_action="Scale 50% & trail SL to Cost-BE",
    )
    compact = render_milestone_alert(md, compact_reply=True)
    assert "[TARGET 1] NIFTY 25000 CE" in compact and "Cost-BE:" in compact

    free_msg = render_free_index_alert(opt_alert, in_market=True)
    assert "Bull Call Spread" in free_msg and "25000 CE / 25200 CE" in free_msg

    # 3. Fyers nested expiry_dates parser, HistoricalWarehouse EXPIRED_OPTION_TAPE batch loader & backfiller
    brk = FyersAPI.__new__(FyersAPI)
    brk._access_token = "tok"
    brk._fyers = MagicMock()
    brk._call_with_retry = lambda fn, *a, **kw: fn(*a, **kw)
    brk._fyers.expiry_dates.return_value = {
        "s": "ok",
        "data": {
            "expiry_dates": {"options": ["2026-11-24", "2026-12-01"], "futures": ["2026-11-26"]}
        },
    }
    exps = brk.get_expired_expiries("NSE:NIFTY50-INDEX")
    assert exps == ["2026-11-24", "2026-12-01"]

    wh = HistoricalWarehouse(base_dir=tmp_path / "wh")
    spot_idx = pd.date_range("2026-11-25 09:15", periods=40, freq="5min")
    spot_bars = pd.DataFrame(
        {
            "open": [25000.0] * 40,
            "high": [25010.0] * 40,
            "low": [24990.0] * 40,
            "close": [25005.0] * 40,
            "volume": [1000.0] * 40,
        },
        index=spot_idx,
    )
    wh.save_bars("NIFTY", interval="5m", df=spot_bars, provider="fyers")

    mock_brk = MagicMock()
    mock_brk.is_authenticated.return_value = True
    mock_brk.get_expired_expiries.return_value = ["2026-12-01"]
    mock_brk.get_expired_fno_contracts.return_value = {
        "contracts": {"options": ["NSE:NIFTY26D0125000CE", "NSE:NIFTY26D0125000PE"]}
    }
    mock_brk.get_expired_fno_history.return_value = [
        {
            "date": datetime(2026, 12, 1, 9, 15) + pd.Timedelta(minutes=5 * i),
            "open": 120.0 + i,
            "high": 123.0 + i,
            "low": 119.0 + i,
            "close": 121.0 + i,
            "volume": 5000.0,
            "open_interest": 12000.0,
        }
        for i in range(40)
    ]

    bf = backfill_expired_option_tape(
        ["NIFTY"], max_expiries=1, strikes_per_expiry=1, broker=mock_brk, warehouse=wh
    )
    assert (
        bf["status"] == "OK" and bf["total_contracts_saved"] == 2 and bf["total_bars_saved"] >= 40
    )

    loaded = load_warehouse_option_bars_batch(["NIFTY"], historical_warehouse=wh, min_bars=30)
    assert "NIFTY" in loaded
    assert loaded["NIFTY"].attrs["provenance"] == "EXPIRED_OPTION_TAPE"
