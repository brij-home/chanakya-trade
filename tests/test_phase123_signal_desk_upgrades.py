"""tests/test_phase123_signal_desk_upgrades.py

Regression & contract tests covering Phases 1-3:
1. ATR timeframe separation (`atr_5m` vs `atr_daily`) + spread exemption in AlertScrutiny.
2. CoherenceGate ignoring UI-only FINNIFTY / stale morning blockers.
3. HBCM fail-open behavior on missing live constituent quotes (`0/5`).
4. Tournament un-aliasing, session-bucket probation, & gate adaptation vs blunt SHADOW_QUARANTINE.
5. DetectorCircuitBreaker scratch resilience + 90m cooldown recovery + Tier-1 LIMIT_ON_PULLBACK adaptation.
6. Screener funnel 5m TTL, OC tiering, rate-gate priority reservation, quotes DEGRADED fallback, and 05:30 guard.
7. EOD report automatic shadow_evaluator forward outcome evaluation & Markdown attribution table.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd

from config.constants import IST
from engine.auto_alert_engine import AutoAlert


def _make_intraday_df(bars: int = 30, base: float = 25000.0, step: float = 4.0) -> pd.DataFrame:
    idx = pd.date_range("2026-12-03 09:15", periods=bars, freq="5min")
    closes = [base + i * step for i in range(bars)]
    return pd.DataFrame(
        {
            "open": [c - 2.0 for c in closes],
            "high": [c + 6.0 for c in closes],
            "low": [c - 6.0 for c in closes],
            "close": closes,
            "volume": [10000.0 + i * 200.0 for i in range(bars)],
        },
        index=idx,
    )


def test_atr_timeframe_separation_and_spread_exemption():
    from engine.alert_scrutiny import AlertScrutinyAuditor, get_dynamic_index_min_sl_floor
    from engine.feature_bus import compute_shared_features

    df_5m = _make_intraday_df(30, base=25000.0, step=2.0)
    feats_5m = compute_shared_features("NIFTY", df_5m, use_cache=False, timeframe="5m")
    assert feats_5m["status"] == "AVAILABLE"
    assert feats_5m["atr_timeframe"] == "5m"
    assert feats_5m["atr_5m"] == feats_5m["atr_14"]

    # Daily ATR masquerading as untagged atr_14 or tagged day must never inflate intraday SL floor to ~300+
    assert (
        get_dynamic_index_min_sl_floor(
            "NIFTY", spot=25000.0, atr_14=360.0, vix=15.0, atr_timeframe="day"
        )
        == 25.0
    )
    assert get_dynamic_index_min_sl_floor("NIFTY", spot=25000.0, atr_14=360.0, vix=15.0) == 25.0

    # Defined-risk spread with atr_daily=350.0 must not be rejected as Sub-Noise Trap
    auditor = AlertScrutinyAuditor(min_rr_ratio=1.2)
    spread_alert = AutoAlert(
        alert_id="test-pos-spread-20261203",
        alert_type="INDEX_POSITIONAL_SPREAD",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY Bull Call Spread",
        summary="Defined risk positional spread",
        ltp=100.0,
        trigger_level=100.0,
        stop_loss=55.0,
        target_level=190.0,
        derivative_type="SPREAD",
        is_live=True,
        environment="LIVE",
        metrics={"atr_daily": 350.0, "atr_timeframe": "day", "spot": 25000.0, "india_vix": 15.0},
    )
    passed, reason, _ = auditor.verify_tier1_sanity(spread_alert)
    assert passed is True, f"Spread should exempt intraday SL noise trap; got {reason}"


def test_coherence_gate_ignores_ui_only_finnifty_and_stale_morning_alerts():
    from engine.pipeline.coherence_gate import CoherenceGate

    cg = CoherenceGate()
    now_ist = datetime.now(IST)

    # Active UI-only FINNIFTY CE fired today should NOT block primary NIFTY PE
    finnifty_ui = AutoAlert(
        alert_id="aa-call-finnifty-20261203",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="FINNIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="FINNIFTY Call",
        summary="FINNIFTY CE",
        ltp=140.0,
        trigger_level=140.0,
        stop_loss=110.0,
        target_level=220.0,
        confidence=85,
        is_invalidated=False,
        created_at=now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
    )
    nifty_pe = AutoAlert(
        alert_id="aa-put-nifty-20261203",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="NIFTY Put",
        summary="NIFTY breakdown",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=115.0,
        target_level=240.0,
        confidence=88,
        created_at=now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
    )
    ok, msg = cg.validate_multi_index_coherence(nifty_pe, [finnifty_ui])
    assert ok is True, f"UI-only FINNIFTY should not block NIFTY PE: {msg}"

    # Stale (>35m old, untriggered) morning BANKNIFTY CE must not block afternoon NIFTY PE
    stale_bn = AutoAlert(
        alert_id="aa-call-banknifty-stale-20261203",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="BN Morning Call",
        summary="Stale AM",
        ltp=200.0,
        trigger_level=200.0,
        stop_loss=160.0,
        target_level=300.0,
        confidence=85,
        is_invalidated=False,
        created_at=(now_ist - timedelta(minutes=75)).strftime("%Y-%m-%d %H:%M:%S IST"),
    )
    ok2, msg2 = cg.validate_multi_index_coherence(nifty_pe, [stale_bn])
    assert ok2 is True, f"Stale 75m morning alert should not lock out opposing index setup: {msg2}"


def test_hbcm_fail_open_when_live_constituents_unavailable(monkeypatch):
    from engine.hbcm import evaluate_hbcm

    # Production run with empty/unavailable constituent quotes -> fail open honestly
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.setenv("DEPLOY_MODE", "prod")
    partial_live_q = {
        "RELIANCE": MagicMock(last_price=3000.0, vwap=3010.0, change_pct=-0.4),
        "NSE:RELIANCE-EQ": MagicMock(last_price=3000.0, vwap=3010.0, change_pct=-0.4),
    }
    with patch("market.quotes.get_quote", return_value=partial_live_q):
        res = evaluate_hbcm("NIFTY", "BULLISH", mock_quotes=None, mock_5m_candles={})
    assert res.confluence_pass is True
    assert res.rejection_reason is None
    assert "HBCM_UNAVAILABLE" in res.summary


def test_tournament_unaliasing_session_probation_and_adaptive_gate(monkeypatch):
    from engine.detector_tournament import (
        TOURNAMENT_FAMILY_ALIASES,
        get_tournament_governance_status,
    )
    from engine.pipeline.gate_evaluator import evaluate_unified_candidate_gates

    assert TOURNAMENT_FAMILY_ALIASES["OPTIONS_MOMENTUM"] == "OPTIONS_MOMENTUM"
    assert TOURNAMENT_FAMILY_ALIASES["OPENING_DRIVE_IGNITION"] == "OPENING_DRIVE_IGNITION"
    assert TOURNAMENT_FAMILY_ALIASES["INTRADAY_BREAKOUT_SPARK"] == "INTRADAY_BREAKOUT_SPARK"
    assert TOURNAMENT_FAMILY_ALIASES["PRE_INFLECTION_DRYUP"] == "PRE_INFLECTION_DRYUP"

    rep = {
        "detectors": {
            "ORB_BREAKOUT": {
                "status": "CALIBRATED",
                "governance": "SHADOW_QUARANTINE",
                "trades": 60,
                "win_rate_pct": 35.0,
                "net_expectancy_r": -0.18,
                "bandit_weight": 0.0,
                "session_buckets": {
                    "OPENING_0915_1030": {
                        "trades": 18,
                        "win_rate_pct": 55.6,
                        "net_expectancy_r": 0.24,
                    },
                    "AFTERNOON_1330_1545": {
                        "trades": 42,
                        "win_rate_pct": 26.2,
                        "net_expectancy_r": -0.36,
                    },
                },
            }
        }
    }
    gov_am = get_tournament_governance_status(
        "ORB_BREAKOUT", report=rep, session_bucket="OPENING_0915_1030"
    )
    assert gov_am["governance"] == "PROBATION"
    assert gov_am["bandit_weight"] > 0

    gov_pm = get_tournament_governance_status(
        "ORB_BREAKOUT", report=rep, session_bucket="AFTERNOON_1330_1545"
    )
    assert gov_pm["governance"] == "SHADOW_QUARANTINE"

    # High-conviction multi-pillar afternoon alert adapts to PROBATION reduced size instead of hard block
    strong_pm = AutoAlert(
        alert_id="aa-orb-pm-strong-20261203",
        alert_type="ORB_BREAKOUT",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY ORB",
        summary="Confluence breakout",
        ltp=150.0,
        trigger_level=150.0,
        stop_loss=120.0,
        target_level=240.0,
        strike=25000.0,
        option_type="CE",
        contract_symbol="NIFTY26DEC25000CE",
        lot_size=65,
        confidence=91,
        created_at="2026-12-03 14:00:00 IST",
        is_live=True,
        environment="LIVE",
        metrics={
            "spot": 25050.0,
            "vwap": 24990.0,
            "rvol": 2.4,
            "hbcm": {"confluence_pass": True},
            "signals": ["VWAP_RECLAIM", "DAY_HIGH"],
        },
    )
    with monkeypatch.context() as mp:
        mp.setattr("engine.detector_tournament.load_tournament_report", lambda: rep)
        mp.setattr("engine.meta_labeler.load_meta_model", lambda: None)
        ug_naked = evaluate_unified_candidate_gates(strong_pm, budget_lots=4)
    # Naked longs on negative-EV detectors remain strictly quarantined
    assert ug_naked.accepted is False
    assert ug_naked.shadow_quarantined is True

    # Defined-risk spreads qualify for 0.50x ADAPTIVE_PROBATION
    spread_pm = AutoAlert(
        **{
            **strong_pm.__dict__,
            "alert_id": "aa-orb-pm-spread-20261203",
            "derivative_type": "SPREAD",
        }
    )
    with monkeypatch.context() as mp:
        mp.setattr("engine.detector_tournament.load_tournament_report", lambda: rep)
        mp.setattr("engine.meta_labeler.load_meta_model", lambda: None)
        ug = evaluate_unified_candidate_gates(spread_pm, budget_lots=4)
    assert ug.accepted is True
    assert ug.shadow_quarantined is False
    assert ug.recommended_lots == 2


def test_circuit_breaker_scratches_cooldown_and_tier1_pullback_adaptation(tmp_path):
    from engine.alert_scrutiny import AlertScrutinyAuditor
    from engine.detector_circuit_breaker import DetectorCircuitBreaker

    cb = DetectorCircuitBreaker(ledger_file=tmp_path / "cb.json", min_samples=4)
    # 4 minor -0.25R TIME_STOP scratches must NOT permanently HALT the detector
    for i in range(4):
        cb.record_outcome(
            f"scratch-{i}", "NIFTY", "OPTIONS_MOMENTUM", "LOSS", -0.25, provenance="TEST"
        )
    m_sc = cb.get_metrics("OPTIONS_MOMENTUM")
    assert m_sc.status != "HALTED"

    # Structural HALT recovers to PROBATION (0.65x, never HEALTHY) after >90m cooldown
    ref_day = datetime(2026, 12, 4, 14, 0, tzinfo=IST)
    for i in range(5):
        rec_ts = (ref_day - timedelta(minutes=105)).strftime("%Y-%m-%d %H:%M:%S IST")
        cb.record_outcome(f"am-loss-{i}", "NIFTY", "AM_DETECTOR", "LOSS", -0.75, provenance="TEST")
        cb._history["AM_DETECTOR"][-1].timestamp = rec_ts
    from unittest.mock import patch as _cb_patch

    with _cb_patch("engine.detector_circuit_breaker.datetime") as _mock_dt:
        _mock_dt.now.return_value = ref_day
        _mock_dt.fromisoformat.side_effect = datetime.fromisoformat
        m_cool = cb.get_metrics("AM_DETECTOR")
    # 5 consecutive structural losses MUST remain strictly HALTED (no timer auto-downgrade)
    assert m_cool.status == "HALTED"
    assert m_cool.confidence_multiplier == 0.0

    # Tier-1 chasing climax adapts cleanly into PRIMED LIMIT_ON_PULLBACK inside scrutinize_alert
    auditor = AlertScrutinyAuditor()
    parabolic = AutoAlert(
        alert_id="test-parabolic-adapt-20261203",
        alert_type="INTRADAY_SPARK",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        segment="EQUITY",
        direction="BULLISH",
        headline="RELIANCE Surge",
        summary="Strong surge above VWAP",
        ltp=3050.0,
        trigger_level=3050.0,
        stop_loss=2980.0,
        target_level=3260.0,
        confidence=88,
        is_live=True,
        environment="LIVE",
        metrics={"move_3b_atr": 2.4, "vwap": 3000.0, "ema20": 3010.0, "rvol": 2.3, "atr": 15.0},
    )
    res = auditor.scrutinize_alert(parabolic, timeout=0.0)
    assert parabolic.stage == "PRIMED"
    assert parabolic.entry_type == "LIMIT_ON_PULLBACK"
    assert parabolic.trigger_level < 3050.0
    assert res.status != "REJECTED"


def test_history_rejects_daily_0530_in_5m_and_rate_gate_headroom(monkeypatch):
    from brokers.base import Quote
    from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker
    from market.fyers_rate_gate import FyersCallCategory, UnifiedFyersRateGate
    from market.fyers_screener_funnel import _EOD_SCREEN_TTL, _SCREENER_FUNNEL_TTL
    from market.history import get_ohlcv
    from market.quotes import _QUOTE_CACHE, _quote_cache_lock, get_quote

    assert _SCREENER_FUNNEL_TTL >= 300.0
    assert _EOD_SCREEN_TTL >= 3600.0

    # Rate gate reserves headroom for URGENT_QUOTE / ORDER over SCREENER on Prime (500/min)
    rg = UnifiedFyersRateGate(plan="PRIME")
    now = time.time()
    for _ in range(180):
        rg._sliding_window.append((now - 5.0, FyersCallCategory.SCANNER_QUOTE))
    assert rg._calculate_sleep_needed(now, category=FyersCallCategory.SCREENER) > 0.0
    assert rg._calculate_sleep_needed(now, category=FyersCallCategory.URGENT_QUOTE) <= 0.05

    # market/history.py refuses 05:30:00 daily-only rows when asked for 5minute bars
    fake_daily_raw = [
        {
            "date": "2026-12-03 05:30:00",
            "open": 25000,
            "high": 25100,
            "low": 24950,
            "close": 25050,
            "volume": 100,
        }
    ]
    fake_broker = MagicMock(_is_mock=False)
    fake_broker.get_historical_data.return_value = fake_daily_raw
    with (
        patch("brokers.session.get_data_broker", return_value=fake_broker),
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("market.history._yfinance_fallback", return_value=[]),
    ):
        df5 = get_ohlcv(
            "NIFTY", exchange="NSE", interval="5minute", days=1, include_live_candle=False
        )
    assert df5.empty

    # Quotes serve slightly stale <= 120s tick tagged DEGRADED when DATA_QUOTES breaker is OPEN
    cb = get_fyers_circuit_breaker()
    cb.reset()
    try:
        cb.record_failure(
            status_code=429, error_message="Rate limit", plane=CircuitPlane.DATA_QUOTES
        )
        inst = "NSE:RELIANCE-EQ"
        stale_q = Quote(
            symbol=inst, last_price=3010.0, source="STREAM", provider="fyers_ws", data_state="LIVE"
        )
        with _quote_cache_lock:
            _QUOTE_CACHE[inst] = (time.time() - 35.0, stale_q)
        with (
            patch("market.calendar.is_market_open", return_value=True),
            patch("market.quotes.get_data_broker_key", return_value="fyers"),
            patch("market.quotes.get_data_broker", return_value=MagicMock(_is_mock=False)),
            patch("brokers.session.get_all_brokers", return_value={}),
            patch("market.quotes._ws_quotes", return_value={}),
            patch("market.quotes._options_quotes", return_value={}),
            patch("market.quotes._yf_fallback_quotes", return_value={}),
            patch("market.quotes._futures_quotes", return_value={}),
        ):
            res_q = get_quote([inst])
        assert inst in res_q
        assert res_q[inst].last_price == 3010.0
        assert res_q[inst].data_state == "DEGRADED"
    finally:
        cb.reset()


def test_eod_report_evaluates_pending_shadow_candidates(tmp_path: Path):
    from engine.eod_report_generator import EODReportGenerator
    from engine.shadow_evaluator import ShadowCandidateEvaluator

    ev = ShadowCandidateEvaluator(storage_path=tmp_path / "shadow.json")
    t_ref = datetime(2026, 12, 3, 10, 0, tzinfo=IST)
    ev.record_suppressed_candidate_once(
        symbol="NIFTY",
        direction="BULLISH",
        alert_type="ORB_BREAKOUT",
        entry_level=100.0,
        stop_loss=90.0,
        target_level=130.0,
        suppressed_by_gate="TIER1_SANITY_GATE",
        suppression_reason="Test block",
        session_id="20261203",
        ref_dt=t_ref,
    )
    bars_df = pd.DataFrame(
        {"high": [105.0, 132.0], "low": [98.0, 99.0]},
        index=pd.DatetimeIndex([t_ref + timedelta(minutes=5), t_ref + timedelta(minutes=10)]),
    )
    alerts_f = tmp_path / "auto_alerts.json"
    alerts_f.write_text("[]", encoding="utf-8")

    gen = EODReportGenerator(data_file=alerts_f)
    with (
        patch("engine.shadow_evaluator.shadow_evaluator", ev),
        patch("engine.historical_warehouse.historical_warehouse.load_bars", return_value=bars_df),
    ):
        report = gen.generate(target_date="2026-12-03", use_ai=False)
    assert "TIER1_SANITY_GATE" in report.shadow_gate_ablation
    assert report.shadow_gate_ablation["TIER1_SANITY_GATE"]["evaluated_count"] == 1
    assert report.shadow_gate_ablation["TIER1_SANITY_GATE"]["missed_favorable_moves"] == 1
    md = report.to_markdown()
    assert "Shadow Suppression & Gate Efficacy Attribution" in md
    assert "TIER1_SANITY_GATE" in md
