"""
tests/test_hybrid_rate_federation_v3.py
───────────────────────────────────────
Deterministic regression tests covering Phases 1–4 of the Zero-429 Hybrid Data Plane:
  - Phase 1: GCRA monotonic pacing, bounded in-flight semaphore, Vegas RTT congestion control,
             and scoped -360 micro-burst graduation vs rolling -429 strikes.
  - Phase 2: Historical Parquet delta-tail sync & parameterized option-chain strikecount.
  - Phase 3: Vectorized live Greeks overlay & congestion-aware detector cadence dilation.
  - Phase 4: FeedWatchdog standby read-offload readiness & divergence veto.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock

import pandas as pd

from brokers.base import OptionsContract, Quote
from brokers.fyers import (
    FyersAPI,
    _extract_retry_after_seconds,
    _record_fyers_failure_if_applicable,
)
from config.constants import IST
from engine.scan_scheduler import (
    compute_effective_cadence,
    get_rate_pressure_multiplier,
    should_run_detector,
)
from market.fyers_circuit_breaker import CircuitPlane, FyersCircuitBreaker
from market.fyers_rate_gate import FyersCallCategory, UnifiedFyersRateGate


def test_gcra_rtt_congestion_dilation_and_inflight_lease(tmp_path, monkeypatch) -> None:
    """Slow RTT samples >= 2.5x baseline automatically narrow in-flight concurrency & dilate pacing."""
    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", tmp_path / "quota_rtt.json")
    gate = UnifiedFyersRateGate(plan="PRIME", max_per_sec=8.0, max_per_min=360.0)
    gate.reset_state()

    # Seed fast baseline (50ms)
    for _ in range(5):
        gate.record_completion(FyersCallCategory.SCANNER_QUOTE, rtt_ms=50.0, success=True)
    diag_fast = gate.get_diagnostics()
    assert diag_fast["congestion_tier"] == "GREEN"
    assert diag_fast["max_in_flight_data"] == 6
    assert diag_fast["recommended_cadence_multiplier"] == 1.0

    # Inject slow RTT burst (700ms spikes -> EWMA exceeds 2.5x baseline and > 180ms)
    for _ in range(8):
        gate.record_completion(FyersCallCategory.SCANNER_QUOTE, rtt_ms=700.0, success=True)
    diag_slow = gate.get_diagnostics()
    assert diag_slow["rtt_congestion_ratio"] >= 2.5
    assert diag_slow["max_in_flight_data"] <= 3
    assert diag_slow["congestion_tier"] in ("YELLOW", "ORANGE", "RED")
    assert diag_slow["recommended_cadence_multiplier"] >= 1.5

    # Context-managed lease() acquires, measures RTT, and cleans up in-flight counter
    with gate.lease(FyersCallCategory.SCANNER_QUOTE, timeout=1.0) as ok:
        assert ok is True
        assert gate.get_diagnostics()["in_flight_data"] >= 1
    assert gate.get_diagnostics()["in_flight_data"] == 0


def test_scoped_360_micro_burst_graduation_vs_429_strike(tmp_path, monkeypatch) -> None:
    """1st scoped -360 micro-burst cools only that plane briefly without burning a daily 429 strike."""
    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", tmp_path / "quota_cb.json")
    gate = UnifiedFyersRateGate(plan="PRIME")
    gate.reset_state()
    cb = FyersCircuitBreaker(cooldown_sec=60.0)

    monkeypatch.setattr("brokers.fyers.get_fyers_circuit_breaker", lambda: cb)
    monkeypatch.setattr("market.fyers_circuit_breaker.get_fyers_circuit_breaker", lambda: cb)
    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: gate)
    monkeypatch.setattr("brokers.fyers._fyers_rate_limiter", gate)

    # First transient -360 on SCREENERS: short scoped cooldown (~4.5s), 0 daily 429 strikes
    _record_fyers_failure_if_applicable(
        {"s": "error", "code": -360, "message": "Temporary micro-burst"},
        plane=CircuitPlane.SCREENERS,
    )
    assert cb.is_tripped(CircuitPlane.SCREENERS) is True
    assert cb.is_tripped(CircuitPlane.EXECUTION) is False
    diag1 = cb.get_diagnostics()
    assert diag1["planes"]["SCREENERS"]["cooldown_seconds"] <= 10.0
    assert gate.get_diagnostics()["daily_429_strikes_data"] == 0

    # Second -360 within 30s escalates to full 60s cooldown and records 1 strike
    cb.probe(CircuitPlane.SCREENERS)
    _record_fyers_failure_if_applicable(
        {"s": "error", "code": -360, "message": "Repeated micro-burst"},
        plane=CircuitPlane.SCREENERS,
    )
    assert cb.is_tripped(CircuitPlane.SCREENERS) is True
    assert cb.get_diagnostics()["planes"]["SCREENERS"]["cooldown_seconds"] == 60.0
    assert gate.get_diagnostics()["daily_429_strikes_data"] == 1


def test_extract_retry_after_from_headers_and_sdk_dict() -> None:
    assert _extract_retry_after_seconds({"X-Retry-After-Ms": "2500"}) == 2.5
    assert _extract_retry_after_seconds({"retry_after_ms": 1800}) == 1.8
    assert _extract_retry_after_seconds({"Retry-After": "4"}) == 4.0
    assert _extract_retry_after_seconds({}) is None


def test_fyers_options_chain_parameterized_strikecount(monkeypatch) -> None:
    """FyersAPI.get_options_chain forwards explicit strikecount while defaulting to 20."""
    api = FyersAPI(app_id="TEST-100", secret_key="sec")
    api._access_token = "tok"
    sdk = MagicMock()
    sdk.optionchain.return_value = {"s": "ok", "data": {"optionsChain": []}}
    monkeypatch.setattr(api, "_get_fyers", lambda: sdk)

    cb = FyersCircuitBreaker()
    monkeypatch.setattr("brokers.fyers.get_fyers_circuit_breaker", lambda: cb)
    gate = UnifiedFyersRateGate(plan="PRIME")
    monkeypatch.setattr("brokers.fyers._fyers_rate_limiter", gate)

    api.get_options_chain("NIFTY", strikecount=12)
    sdk.optionchain.assert_called_once()
    payload = sdk.optionchain.call_args[0][0]
    assert payload["strikecount"] == 12


def test_history_warehouse_delta_tail_sync_stitches_prefix(monkeypatch) -> None:
    """When Parquet warehouse covers start horizon but tail is stale, only delta tail is requested."""
    from market.history import clear_df_memory_cache, get_ohlcv

    clear_df_memory_cache()
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    today_d = datetime.now(IST).date()
    prefix_dates = pd.date_range(end=today_d - timedelta(days=5), periods=45, freq="B")
    wh_df = pd.DataFrame(
        {
            "open": [100.0 + i for i in range(45)],
            "high": [102.0 + i for i in range(45)],
            "low": [99.0 + i for i in range(45)],
            "close": [101.0 + i for i in range(45)],
            "volume": [1000.0] * 45,
        },
        index=prefix_dates,
    )

    recorded_from: list[datetime] = []

    def _fake_hist(*, symbol, exchange, interval, from_date, to_date):
        recorded_from.append(from_date)
        return [
            {
                "date": (today_d - timedelta(days=1)).strftime("%Y-%m-%d"),
                "open": 150.0,
                "high": 152.0,
                "low": 149.0,
                "close": 151.5,
                "volume": 2500.0,
            }
        ]

    broker_mock = MagicMock(_is_mock=False)
    broker_mock._last_history_partial = False
    broker_mock.get_historical_data.side_effect = _fake_hist

    fake_wh = MagicMock()
    fake_wh.has_bars.return_value = True
    fake_wh.load_bars.return_value = wh_df

    monkeypatch.setattr("engine.eod_store.get_ohlcv_batch", lambda *a, **k: {})
    monkeypatch.setattr(
        "market.calendar.get_latest_trading_day", lambda exchange="NSE": today_d - timedelta(days=1)
    )
    monkeypatch.setattr("engine.historical_warehouse.historical_warehouse", fake_wh)
    monkeypatch.setattr("brokers.session.get_data_broker", lambda: broker_mock)
    monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
    monkeypatch.setattr("brokers.session.get_all_brokers", lambda: {"fyers": broker_mock})

    df = get_ohlcv("DELTA_TEST_SYM", exchange="NSE", interval="day", days=60)
    assert len(recorded_from) == 1
    # Delta request starts near latest cached bar (~6 days ago), not 60 days ago!
    assert (datetime.now(IST).replace(tzinfo=None) - recorded_from[0]).days < 12
    assert df.attrs.get("provenance", {}).get("delta_sync") is True
    assert len(df) >= 41
    assert df.index[-1].date() == (today_d - timedelta(days=1))


def test_vectorized_greeks_live_overlay_updates_stale_chain(monkeypatch) -> None:
    """_overlay_live_quotes_on_chain recomputes Delta/Gamma when refresh_greeks=True."""
    from market.options import _overlay_live_quotes_on_chain
    from market.quotes import _QUOTE_CACHE, _quote_cache_lock

    future_exp = (date.today() + timedelta(days=14)).isoformat()
    c = OptionsContract(
        symbol="NFO:NIFTY26DEC25000CE",
        underlying="NIFTY",
        strike=25000.0,
        option_type="CE",
        expiry=future_exp,
        last_price=150.0,
        oi=50000,
        oi_change=1000,
        volume=10000,
        iv=14.0,
        delta=0.10,
        gamma=0.0,
    )
    spot_q = Quote(symbol="NSE:NIFTY 50", last_price=25050.0, source="STREAM", provider="fyers_ws")
    opt_q = Quote(symbol="NFO:NIFTY26DEC25000CE", last_price=220.0, volume=18000)

    with _quote_cache_lock:
        _QUOTE_CACHE["NSE:NIFTY 50"] = (time.time(), spot_q)
        _QUOTE_CACHE["NFO:NIFTY26DEC25000CE"] = (time.time(), opt_q)

    _overlay_live_quotes_on_chain([c], refresh_greeks=True)
    assert c.last_price == 220.0
    assert c.volume == 18000
    assert c.delta > 0.45
    assert c.gamma > 0.0


def test_scan_scheduler_congestion_dilation_exempts_guardian(monkeypatch) -> None:
    """Detector cadences stretch under pressure while guardian/exit monitors stay unthrottled."""
    assert compute_effective_cadence(45.0, "squeeze", congestion_multiplier=2.0) == 90.0

    fake_gate = MagicMock()
    fake_gate.get_diagnostics.return_value = {
        "congestion_tier": "ORANGE",
        "recommended_cadence_multiplier": 2.2,
    }
    monkeypatch.setattr("market.fyers_rate_gate.get_fyers_rate_gate", lambda: fake_gate)

    m_sq, tier_sq = get_rate_pressure_multiplier("squeeze")
    m_gd, tier_gd = get_rate_pressure_multiplier("sl_guardian_monitor")
    assert m_sq == 2.2 and tier_sq == "ORANGE"
    assert m_gd == 1.0 and tier_gd == "EXEMPT"

    last_map = {"squeeze": 1000.0}
    # At 1060s (60s elapsed < 99s effective under 2.2x), dilated cadence skips cleanly
    assert (
        should_run_detector(last_map, "squeeze", 45.0, now_epoch=1060.0, congestion_multiplier=2.2)
        is False
    )
    assert (
        should_run_detector(last_map, "squeeze", 45.0, now_epoch=1100.0, congestion_multiplier=2.2)
        is True
    )


def test_feed_watchdog_offload_readiness_and_divergence_veto(monkeypatch) -> None:
    """Standby broker offloading is allowed when healthy and vetoed after divergence > 25 bps."""
    import market.feed_watchdog as fw
    from market.flattrade_rate_gate import get_flattrade_rate_gate

    fw._LAST_WATCHDOG_REPORT = (0.0, {})
    pri = MagicMock(_is_mock=False)
    pri.is_authenticated.return_value = True
    pri.get_quote.return_value = {
        "NSE:NIFTY 50": {"last_price": 25000.0, "data_state": "LIVE", "source": "fyers"}
    }
    ft = MagicMock(_is_mock=False)
    ft.is_authenticated.return_value = True
    ft.get_quote.return_value = {
        "NSE:NIFTY 50": {"last_price": 25005.0, "data_state": "LIVE", "source": "flattrade"}
    }

    get_flattrade_rate_gate().reset_state()
    monkeypatch.setattr("brokers.session.get_data_broker", lambda: pri)
    monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")
    monkeypatch.setattr("brokers.session.get_all_brokers", lambda: {"fyers": pri, "flattrade": ft})

    res_ok = fw.check_feed_watchdog(["NSE:NIFTY 50"], divergence_bps_threshold=25.0)
    assert res_ok["status"] == "HEALTHY"
    assert fw.is_standby_healthy_for_offload("flattrade") is True

    # Simulate 80 bps divergence spike -> watchdog vetoes standby offload
    ft.get_quote.return_value = {
        "NSE:NIFTY 50": {"last_price": 25200.0, "data_state": "LIVE", "source": "flattrade"}
    }
    res_div = fw.check_feed_watchdog(["NSE:NIFTY 50"], divergence_bps_threshold=25.0)
    assert res_div["status"] == "DIVERGENCE_WARNING"
    assert fw.is_standby_healthy_for_offload("flattrade") is False
