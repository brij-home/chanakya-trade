"""
tests/test_regime_governor.py
─────────────────────────────
Unit tests for the Dynamic Market Regime Governor.
Verifies regime classification, detector eligibility, and scrutiny integration.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from analysis.regime_governor import (
    classify_market_regime,
    is_detector_eligible_for_regime,
)

IST = ZoneInfo("Asia/Kolkata")


def test_classify_market_regime_trend_expansion():
    """Verify classification of standard trend expansion regime."""
    dt = datetime(2026, 10, 1, 10, 0, tzinfo=IST)  # Thursday 10:00 IST
    regime = classify_market_regime(vix=15.0, nifty_spot=25000.0, ref_dt=dt)
    assert regime.regime == "TREND_EXPANSION"
    assert regime.min_scrutiny_score == 70
    assert regime.dominant_bias == "TREND_FRIENDLY"


def test_classify_market_regime_balanced_chop_compressed_vix():
    """Verify that low VIX (<12.5) classifies as BALANCED_CHOP with raised scrutiny threshold."""
    dt = datetime(2026, 10, 1, 10, 0, tzinfo=IST)
    regime = classify_market_regime(vix=11.2, nifty_spot=25000.0, ref_dt=dt)
    assert regime.regime == "BALANCED_CHOP"
    assert regime.min_scrutiny_score == 80
    assert regime.dominant_bias == "MEAN_REVERSION"


def test_classify_market_regime_orb_trapped():
    """Verify that tight ORB containment during midday classifies as BALANCED_CHOP."""
    dt = datetime(2026, 10, 1, 11, 45, tzinfo=IST)  # Midday 11:45 IST
    # Nifty trapped between 24980 and 25020 (range = 40 pts = 0.16% of spot)
    regime = classify_market_regime(
        vix=13.0,
        nifty_spot=25000.0,
        orb_high=25020.0,
        orb_low=24980.0,
        ref_dt=dt,
    )
    assert regime.regime == "BALANCED_CHOP"
    assert regime.min_scrutiny_score == 80


def test_classify_market_regime_macro_shock():
    """Verify that VIX >= 19.0 or macro_score <= -50 classifies as MACRO_SHOCK."""
    dt = datetime(2026, 10, 1, 10, 0, tzinfo=IST)
    regime = classify_market_regime(vix=21.5, nifty_spot=24500.0, ref_dt=dt)
    assert regime.regime == "MACRO_SHOCK"
    assert regime.min_scrutiny_score == 85
    assert regime.dominant_bias == "CAPITAL_PRESERVATION"


def test_classify_market_regime_expiry_afternoon():
    """Verify that expiry afternoon session classifies as VOLATILITY_EXPANSION_EXPIRY."""
    dt = datetime(2026, 10, 1, 14, 0, tzinfo=IST)  # Thursday (Sensex Expiry / BSE) 14:00 IST
    regime = classify_market_regime(vix=14.0, nifty_spot=25000.0, ref_dt=dt)
    assert regime.regime == "VOLATILITY_EXPANSION_EXPIRY"
    assert regime.min_scrutiny_score == 75
    assert regime.is_expiry_session is True


def test_detector_eligibility_in_chop():
    """Verify that breakouts in BALANCED_CHOP require RVOL >= 2.0x."""
    dt = datetime(2026, 10, 1, 10, 0, tzinfo=IST)
    regime = classify_market_regime(vix=11.5, ref_dt=dt)

    # Low RVOL breakout -> suppressed
    is_elig, reason = is_detector_eligible_for_regime("SQUEEZE_BREAKOUT", regime, rvol=1.3)
    assert is_elig is False
    assert "BALANCED_CHOP" in reason

    # High institutional RVOL breakout -> approved
    is_elig_high, _ = is_detector_eligible_for_regime("SQUEEZE_BREAKOUT", regime, rvol=2.4)
    assert is_elig_high is True

    # Mean reversion setup (Turtle Soup) -> always approved in chop
    is_elig_ts, _ = is_detector_eligible_for_regime("TURTLE_SOUP_SWEEP", regime, rvol=1.1)
    assert is_elig_ts is True


def test_classify_market_regime_gap_down_with_orb_breakout():
    """Verify that if Nifty opened down but spot breaks above ORB high, regime is TREND_EXPANSION."""
    dt = datetime(2026, 10, 1, 10, 30, tzinfo=IST)
    # Nifty broke out above ORB high (25150 > 25100) even if yesterday was higher
    regime = classify_market_regime(
        vix=14.5,
        nifty_spot=25150.0,
        orb_high=25100.0,
        orb_low=24900.0,
        ref_dt=dt,
    )
    assert regime.regime == "TREND_EXPANSION"
    assert regime.dominant_bias == "TREND_FRIENDLY"


def test_production_missing_vix_is_unavailable_and_blocks_regime_eligibility(monkeypatch):
    import analysis.regime_governor as governor

    monkeypatch.setattr(governor, "_is_test_environment", lambda: False)
    monkeypatch.setattr(governor, "_fresh_live_vix", lambda: None)
    ref_dt = datetime(2026, 11, 2, 10, 0, tzinfo=IST)

    regime = governor.classify_market_regime(ref_dt=ref_dt)
    eligible, reason = governor.is_detector_eligible_for_regime(
        "SQUEEZE_BREAKOUT", regime, rvol=5.0
    )

    assert regime.regime == "UNAVAILABLE"
    assert regime.vix is None
    assert regime.data_status == "UNAVAILABLE"
    assert regime.unavailable_reasons == ["FRESH_LIVE_INDIA_VIX_MISSING"]
    assert eligible is False
    assert "fresh verified volatility data is unavailable" in reason


def test_fresh_vix_accepts_only_live_recent_provider_quote(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    import market.quotes
    import analysis.regime_governor as governor

    quote = SimpleNamespace(
        last_price=14.2,
        provider="FYERS",
        data_state="LIVE",
        received_at=datetime.now(timezone.utc).isoformat(),
    )
    monkeypatch.setattr(market.quotes, "get_quote", lambda symbol: {symbol: quote})
    assert governor._fresh_live_vix() == 14.2

    quote.received_at = (datetime.now(timezone.utc) - timedelta(seconds=31)).isoformat()
    assert governor._fresh_live_vix() is None

    quote.received_at = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    assert governor._fresh_live_vix() is None

    quote.received_at = datetime.now(timezone.utc).isoformat()
    quote.data_state = "DEGRADED"
    assert governor._fresh_live_vix() is None


def test_detector_eligibility_call_setup_structural_sweep_in_distribution():
    """Verify that INDEX_CALL_SETUP with verified SMC structural sweep is allowed in distribution."""
    from analysis.regime_governor import MarketRegimeClassification

    regime = MarketRegimeClassification(
        regime="INSTITUTIONAL_DISTRIBUTION",
        vix=15.0,
        is_orb_trapped=False,
        is_expiry_session=False,
        min_scrutiny_score=75,
        dominant_bias="BEARISH_EXPANSION",
        guidance="Distribution active",
        active_detectors=["INDEX_PUT_SETUP"],
        suppressed_detectors=["OPENING_DRIVE"],
    )

    # Without structural sweep and low RVOL -> suppressed
    is_elig_nosweep, _ = is_detector_eligible_for_regime(
        "INDEX_CALL_SETUP", regime, rvol=1.1, has_structural_sweep=False, direction="BULLISH"
    )
    assert is_elig_nosweep is False

    # With verified SMC structural sweep (PDL sweep / Day Low bounce) -> approved!
    is_elig_sweep, _ = is_detector_eligible_for_regime(
        "INDEX_CALL_SETUP", regime, rvol=1.1, has_structural_sweep=True, direction="BULLISH"
    )
    assert is_elig_sweep is True


def test_fresh_vix_falls_back_to_rest_when_ws_only_is_stale(monkeypatch):
    """If ws_only=True returns a stale quote (>30s), _fresh_live_vix must still fall back to live REST."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    import market.quotes
    import analysis.regime_governor as governor

    stale_ws = SimpleNamespace(
        last_price=16.8,
        provider="FYERS",
        data_state="LIVE",
        received_at=(datetime.now(timezone.utc) - timedelta(seconds=45)).isoformat(),
    )
    fresh_rest = SimpleNamespace(
        last_price=17.56,
        provider="FYERS",
        data_state="LIVE",
        received_at=datetime.now(timezone.utc).isoformat(),
    )

    seen_calls = []

    def _fake_get_quote(symbol, ws_only=False, bypass_cache=False):
        seen_calls.append((ws_only, bypass_cache))
        return {symbol: stale_ws if ws_only else fresh_rest}

    monkeypatch.setattr(market.quotes, "get_quote", _fake_get_quote)
    assert governor._fresh_live_vix() == 17.56
    assert (True, False) in seen_calls
    assert (False, True) in seen_calls


def test_fresh_vix_rest_fallback_uses_urgent_priority(monkeypatch):
    """REST fallback for India VIX must request URGENT priority to survive Strike-2 scanner shedding."""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import market.quotes
    import analysis.regime_governor as governor

    fresh_rest = SimpleNamespace(
        last_price=14.81,
        provider="FYERS",
        data_state="LIVE",
        received_at=datetime.now(timezone.utc).isoformat(),
    )
    calls = []

    def _fake_urgent_quote(symbol, ws_only=False, bypass_cache=False, priority="NORMAL"):
        calls.append((ws_only, bypass_cache, priority))
        if ws_only:
            return {}
        return {"NSE:INDIAVIX-INDEX": fresh_rest}

    monkeypatch.setattr(market.quotes, "get_quote", _fake_urgent_quote)
    assert governor._fresh_live_vix() == 14.81
    assert (False, True, "URGENT") in calls
