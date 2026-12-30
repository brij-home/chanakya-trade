"""Regression tests for 30 Dec 2026 operational readiness & logic-unification fixes."""

from __future__ import annotations

from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from config.constants import IST
from config.quant_policy import classify_vix_regime_with_hysteresis
from market.compliance import SegmentOpsRateLimiter, assert_segment_ops_budget
from market.contract_selection import parse_flattrade_option_tsym, resolve_active_contract
from market.instruments import is_derivative_eligible


def test_inoxwind_and_godfryphlp_ssot_exclusions():
    """market.instruments derives effective exclusions from rule_schedule SSOT."""
    assert is_derivative_eligible("INOXWIND", as_of=date(2026, 12, 29)) is True
    assert is_derivative_eligible("INOXWIND", as_of=date(2026, 12, 30)) is False
    assert is_derivative_eligible("INOXWIND", as_of=date(2026, 12, 31)) is False

    assert is_derivative_eligible("GODFRYPHLP", as_of=date(2027, 1, 26)) is True
    assert is_derivative_eligible("GODFRYPHLP", as_of=date(2027, 1, 27)) is False


def test_flattrade_tsym_parse_and_canonical_master_resolution():
    """Flattrade option tsym strings resolve strictly to authoritative master symTicker."""
    p_idx = parse_flattrade_option_tsym("BANKNIFTY25JAN27C63500")
    assert p_idx == {
        "underlying": "BANKNIFTY",
        "expiry": date(2027, 1, 25),
        "option_type": "CE",
        "strike": 63500.0,
    }
    p_stk = parse_flattrade_option_tsym("HDFCBANK25JAN27P860")
    assert p_stk == {
        "underlying": "HDFCBANK",
        "expiry": date(2027, 1, 25),
        "option_type": "PE",
        "strike": 860.0,
    }
    assert parse_flattrade_option_tsym("NOT_AN_OPTION") is None
    assert parse_flattrade_option_tsym("BANKNIFTY99JAN27C63500") is None

    exp_epoch = int(datetime(2027, 1, 25, 15, 30, tzinfo=IST).timestamp())
    mock_master = {
        "NSE:BANKNIFTY27JAN63500CE": {
            "symTicker": "NSE:BANKNIFTY27JAN63500CE",
            "underSym": "BANKNIFTY",
            "exSymbol": "BANKNIFTY",
            "optType": "CE",
            "strikePrice": 63500.0,
            "expiryDate": exp_epoch,
            "minLotSize": 30,
            "tickSize": 0.05,
            "fyToken": "101127012599999",
            "tradeStatus": 1,
        }
    }
    as_of = datetime(2026, 12, 30, 9, 30, tzinfo=IST)
    with (
        patch("market.symbol_master.get_symbol_info", return_value=None),
        patch("market.symbol_master._try_sqlite_underlying_records", return_value=None),
        patch("market.symbol_master.load_master", return_value=mock_master),
    ):
        res = resolve_active_contract(
            "NSE:BANKNIFTY25JAN27C63500",
            as_of=as_of,
            expected_underlying="BANKNIFTY",
            require_fresh=True,
        )
        assert res.is_valid is True
        assert res.contract is not None
        assert res.contract.symbol == "NSE:BANKNIFTY27JAN63500CE"
        assert res.contract.lot_size == 30

        res_bad_und = resolve_active_contract(
            "NSE:BANKNIFTY25JAN27C63500",
            as_of=as_of,
            expected_underlying="NIFTY",
            require_fresh=True,
        )
        assert res_bad_und.is_valid is False

        res_miss = resolve_active_contract(
            "NSE:BANKNIFTY25JAN27C99900",
            as_of=as_of,
            expected_underlying="BANKNIFTY",
            require_fresh=True,
        )
        assert res_miss.is_valid is False


def test_unified_vix_regime_ssot_and_hysteresis():
    """All three regime engines agree at VIX 12.8 (NORMAL) and 12.0 (LOW), with hysteresis."""
    from engine.market_dynamics_governor import get_volatility_regime_strict
    from engine.market_regime_gate import evaluate_market_regime
    from engine.option_resolver import resolve_option_contract

    # Fail-closed on invalid/missing VIX
    for bad in (None, 0.0, -3.0, float("nan")):
        cls, val, unavail = classify_vix_regime_with_hysteresis(bad)
        assert (cls, val, unavail) == ("VIX_UNAVAILABLE", None, True)

    # Hysteresis around VIX_COMPRESSED_MAX = 12.5 (+/- 0.30)
    assert (
        classify_vix_regime_with_hysteresis(12.6, prev_regime="LOW_VIX", hysteresis=0.30)[0]
        == "LOW_VIX"
    )
    assert (
        classify_vix_regime_with_hysteresis(12.9, prev_regime="LOW_VIX", hysteresis=0.30)[0]
        == "NORMAL_VIX"
    )
    assert (
        classify_vix_regime_with_hysteresis(12.3, prev_regime="NORMAL_VIX", hysteresis=0.30)[0]
        == "NORMAL_VIX"
    )
    assert (
        classify_vix_regime_with_hysteresis(12.1, prev_regime="NORMAL_VIX", hysteresis=0.30)[0]
        == "LOW_VIX"
    )

    # Cross-module consensus at live VIX 12.8
    assert get_volatility_regime_strict(12.8)[0] == "NORMAL_VIX"
    plan_128 = resolve_option_contract(
        symbol="NIFTY",
        spot=25000.0,
        direction="BULLISH",
        underlying_sl=24900.0,
        underlying_target=25250.0,
        india_vix=12.8,
    )
    assert plan_128 is not None
    assert plan_128.vix_regime == "NORMAL_MOMENTUM"
    assert plan_128.strategy_type == "NAKED_DIRECTIONAL"

    with (
        patch("engine.market_regime_gate._fetch_vix", return_value=12.8),
        patch("engine.market_regime_gate._fetch_ad_ratio", return_value=1.5),
        patch(
            "engine.market_regime_gate._fetch_locomotive_polarization", return_value=(False, "", "")
        ),
    ):
        snap_128 = evaluate_market_regime(force_refresh=True)
        assert snap_128.vix_status == "NORMAL"
        assert snap_128.prefer_spreads is False

    # Cross-module consensus at LOW VIX 12.0
    assert get_volatility_regime_strict(12.0)[0] == "LOW_VIX"
    with (
        patch("engine.market_regime_gate._fetch_vix", return_value=12.0),
        patch("engine.market_regime_gate._fetch_ad_ratio", return_value=1.5),
        patch(
            "engine.market_regime_gate._fetch_locomotive_polarization", return_value=(False, "", "")
        ),
    ):
        snap_120 = evaluate_market_regime(force_refresh=True)
        assert snap_120.vix_status == "LOW"
        assert snap_120.prefer_spreads is True


def test_health_summary_degrades_on_fyers_unauth_cb_or_tbt_disconnect():
    """Health summary must never report HEALTHY when primary broker or market-hours TBT is down."""
    from web.services.health_summary_service import build_health_summary_payload

    mock_cb = MagicMock()
    mock_cb.is_tripped.return_value = True

    with (
        patch("web.services.auth_oauth_service._has_fyers", return_value=True),
        patch("brokers.session.get_registered_brokers", return_value={}),
        patch("market.fyers_circuit_breaker.get_fyers_circuit_breaker", return_value=mock_cb),
        patch("config.runtime_profile.is_broker_ws_delegated_to_compute", return_value=False),
        patch("market.calendar.is_market_open", return_value=True),
        patch(
            "market.fyers_tbt_manager.fyers_tbt_manager.get_active_slots_status",
            return_value={"session_state": "DISCONNECTED", "workers_active": 0},
        ),
        patch(
            "engine.observability.get_registry",
            return_value=MagicMock(
                get_provider_health=lambda: {"overall_health": "HEALTHY", "providers": {}}
            ),
        ),
    ):
        payload = build_health_summary_payload()
        assert payload["status"] == "DEGRADED"
        assert "FYERS_UNAUTHENTICATED" in payload["degraded_reasons"]
        assert "FYERS_CIRCUIT_BREAKER_TRIPPED" in payload["degraded_reasons"]
        assert "TBT_DISCONNECTED" in payload["degraded_reasons"]
        assert payload["fyers_authenticated"] is False

    # Healthy path: authenticated Fyers, closed CB, STREAMING_LIVE TBT
    mock_cb.is_tripped.return_value = False
    mock_fyers = MagicMock()
    mock_fyers.is_authenticated.return_value = True
    with (
        patch("web.services.auth_oauth_service._has_fyers", return_value=True),
        patch("brokers.session.get_registered_brokers", return_value={"fyers": mock_fyers}),
        patch("market.fyers_circuit_breaker.get_fyers_circuit_breaker", return_value=mock_cb),
        patch("config.runtime_profile.is_broker_ws_delegated_to_compute", return_value=False),
        patch("market.calendar.is_market_open", return_value=True),
        patch(
            "market.fyers_tbt_manager.fyers_tbt_manager.get_active_slots_status",
            return_value={"session_state": "STREAMING_LIVE", "workers_active": 2},
        ),
        patch(
            "engine.observability.get_registry",
            return_value=MagicMock(
                get_provider_health=lambda: {"overall_health": "HEALTHY", "providers": {}}
            ),
        ),
    ):
        ok_payload = build_health_summary_payload()
        assert ok_payload["status"] == "HEALTHY"
        assert ok_payload["degraded_reasons"] == []
        assert ok_payload["tbt_session_state"] == "STREAMING_LIVE"
        assert ok_payload["tbt_workers_active"] == 2


def test_sebi_segment_ops_rate_limiter_enforces_10_ops():
    """SEBI Apr 2026 retail algo cap blocks the 11th order in a rolling 1s segment window."""
    lim = SegmentOpsRateLimiter(max_ops_per_sec=10)
    for i in range(10):
        assert_segment_ops_budget(
            exchange="NSE",
            segment="FNO",
            account_id="ACCT1",
            now_mono=100.0 + i * 0.05,
            limiter=lim,
        )

    with pytest.raises(PermissionError, match="SEBI 10 OPS/segment ceiling"):
        assert_segment_ops_budget(
            exchange="NSE",
            segment="FNO",
            account_id="ACCT1",
            now_mono=100.55,
            limiter=lim,
        )

    # Orthogonal segment remains permitted
    assert_segment_ops_budget(
        exchange="BSE",
        segment="FNO",
        account_id="ACCT1",
        now_mono=100.55,
        limiter=lim,
    )

    # After rolling 1.0s expires from first order, slot frees up
    assert_segment_ops_budget(
        exchange="NSE",
        segment="FNO",
        account_id="ACCT1",
        now_mono=101.05,
        limiter=lim,
    )


def test_index_gg4_desk_blocks_stock_targets_in_opening_drives():
    """scan_opening_drives must filter out single-stock targets under INDEX_GG4_DESK."""
    from config.discovery_policy import DiscoveryPolicy
    from engine.auto_alert_engine import AutoAlertEngine

    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    eng._watched_indices = ["NIFTY", "BANKNIFTY", "SENSEX"]
    eng._clean_sym = lambda s: str(s).upper().replace("NSE:", "").replace("BSE:", "").strip()
    seen: list[str] = []

    def _fake_map(items, fn, **kwargs):
        for item in items:
            seen.append(item[0])
        return []

    eng._map_nonblocking = _fake_map
    eng._resolve_index_exchange = lambda s: "BSE" if s == "SENSEX" else "NSE"

    with (
        patch(
            "engine.auto_alert_engine.get_discovery_policy",
            return_value=DiscoveryPolicy("INDEX_GG4_DESK"),
        ),
        patch("market.quotes.get_ltp", return_value=25000.0),
    ):
        eng.scan_opening_drives(
            quotes_map={"NSE:NIFTY": MagicMock(last_price=25000.0, ltp=25000.0, vwap=24980.0)},
            indices_only=False,
            targets=["KOTAKBANK", "HDFCBANK", "NIFTY"],
        )

    assert seen == ["NIFTY"]


def test_fyers_auto_login_skips_same_window_wrong_totp_retry():
    """Avoid burning HTTP 429 by refusing immediate retry inside the same 30s TOTP window."""
    from brokers.fyers_parts.auth import FyersAuthMixin

    class _Dummy(FyersAuthMixin):
        _app_id = "APP-200"
        _secret_key = "SEC"
        _fy_id = "FY1"
        _totp_secret = "JBSWY3DPEHPK3PXP"
        _pin = "1234"
        _redirect_uri = "http://127.0.0.1:8765/fyers/callback"

    calls = {"otp": 0}

    def _fake_post(url, **kwargs):
        resp = MagicMock()
        if "send_login_otp" in url:
            calls["otp"] += 1
            resp.status_code = 200
            resp.json.return_value = {"request_key": "rk1"}
        else:
            resp.status_code = 400
            resp.text = '{"s": "error", "code": -1003, "message": "you have entered wrong totp"}'
        return resp

    d = _Dummy()
    # Second 5 of a 30s window -> 25s remaining (>8s) -> must NOT retry immediately
    with (
        patch("requests.post", side_effect=_fake_post),
        patch("brokers.fyers_parts.auth.time.time", return_value=1700000015.0),
    ):
        with pytest.raises(RuntimeError, match="wrong totp"):
            d._auto_login_totp()

    assert calls["otp"] == 1


def test_tbt_policy_blocks_constituents_stocks_and_midcpnifty_under_gg4():
    """Under INDEX_GG4_DESK, TBT discovery admits only NIFTY/BANKNIFTY/SENSEX derivatives."""
    from config.discovery_policy import DiscoveryPolicy
    from market.fyers_tbt_eligibility import _is_allowed_tbt_scout_by_policy

    with patch(
        "market.fyers_tbt_eligibility.get_discovery_policy",
        return_value=DiscoveryPolicy("INDEX_GG4_DESK"),
    ):
        assert _is_allowed_tbt_scout_by_policy("NSE:HDFCBANK-EQ") is False
        assert _is_allowed_tbt_scout_by_policy("NSE:TCS27JANFUT") is False
        assert _is_allowed_tbt_scout_by_policy("NSE:LT27JANFUT") is False
        assert _is_allowed_tbt_scout_by_policy("NSE:MIDCPNIFTY27JANFUT") is False
        assert _is_allowed_tbt_scout_by_policy("NSE:NIFTY27JANFUT") is True
        assert _is_allowed_tbt_scout_by_policy("NSE:NIFTY2710525450CE") is True
        assert _is_allowed_tbt_scout_by_policy("NSE:BANKNIFTY27JANFUT") is True


def test_tbt_lock_busy_reports_busy_when_workers_exist():
    """Contended _slots_lock with live workers must report BUSY, not DISCONNECTED."""
    import threading
    from market.fyers_tbt_manager import FyersTbtManager

    mgr = object.__new__(FyersTbtManager)
    mgr._slots_lock = threading.RLock()
    mgr._last_slots_status_cache = None
    mgr._last_slots_status_ts = 0.0
    mgr._subscribed = {"NSE:NIFTY27JANFUT"}
    mgr._workers = [MagicMock()]
    mgr._current_session = "EQUITY_NFO"
    mgr._primary_focus_index = None
    mgr._in_flight = set()
    mgr._core_grid = {"NSE:NIFTY27JANFUT"}
    mgr._todays_expiry = set()
    mgr._scout = {}
    mgr._sector_scouts = []

    held = threading.Event()
    release = threading.Event()

    def _hold_lock() -> None:
        with mgr._slots_lock:
            held.set()
            release.wait(timeout=5.0)

    t = threading.Thread(target=_hold_lock, daemon=True)
    t.start()
    assert held.wait(timeout=2.0)
    try:
        st = mgr.get_active_slots_status()
        assert st["session_state"] == "BUSY"
        assert st["workers_total"] == 1
    finally:
        release.set()
        t.join(timeout=2.0)


def test_health_summary_merges_compute_provider_health_in_split_mode():
    """Control-plane must merge Compute provider health so idle Control never fakes PROVIDER_DEGRADED."""
    from web.services.health_summary_service import build_health_summary_payload

    mock_cb = MagicMock()
    mock_cb.is_tripped.return_value = False
    mock_fyers = MagicMock()
    mock_fyers.is_authenticated.return_value = True

    stale_ctrl_ph = {
        "overall_health": "DEGRADED",
        "providers": {
            "fyers": {
                "health": "DEGRADED",
                "age_seconds": 150.0,
                "total_requests": 1,
                "total_ticks": 0,
                "error_rate_pct": 0.0,
            }
        },
    }
    fresh_comp_snap = {
        "provider_health": {
            "overall_health": "HEALTHY",
            "providers": {
                "fyers": {
                    "health": "HEALTHY",
                    "age_seconds": 2.0,
                    "total_requests": 42,
                    "total_ticks": 1200,
                    "error_rate_pct": 0.0,
                }
            },
        }
    }

    with (
        patch("web.services.auth_oauth_service._has_fyers", return_value=True),
        patch("brokers.session.get_registered_brokers", return_value={"fyers": mock_fyers}),
        patch("market.fyers_circuit_breaker.get_fyers_circuit_breaker", return_value=mock_cb),
        patch("config.runtime_profile.is_broker_ws_delegated_to_compute", return_value=True),
        patch(
            "engine.compute_telemetry.read_fresh_compute_telemetry", return_value=fresh_comp_snap
        ),
        patch(
            "engine.compute_telemetry.get_bridged_tbt_status",
            return_value={"session_state": "STREAMING_LIVE", "workers_active": 2},
        ),
        patch("market.calendar.is_market_open", return_value=True),
        patch(
            "engine.observability.get_registry",
            return_value=MagicMock(get_provider_health=lambda: stale_ctrl_ph),
        ),
    ):
        payload = build_health_summary_payload()
        assert payload["status"] == "HEALTHY"
        assert payload["provider_overall"] == "HEALTHY"
        assert payload["degraded_reasons"] == []
        assert payload["providers"]["fyers"]["ws_ticks"] == 1200
