"""
tests/test_incident_mitigation_invariants.py
─────────────────────────────────────────────
Institutional regression test suite for system incidents, data integrity,
5W dimensional attribution, scale resolution, and orderbook wall shields.
"""

from unittest.mock import MagicMock, patch

from analysis.universe import CORPORATE_ALIASES
from engine.alert_model import AutoAlert
from engine.alert_postmortem_runner import extract_5w_dimensions, generate_session_scorecard


def test_corporate_aliases_does_not_contain_awl():
    """Pillar 1: Ensure Adani Wilmar (AWL) is never aliased to ADANIENT."""
    assert "AWL" not in CORPORATE_ALIASES, (
        "AWL must not be aliased to ADANIENT in CORPORATE_ALIASES"
    )


def test_alert_postmortem_5w_extraction_from_level2_setup():
    """Pillar 2: Verify that extract_5w_dimensions correctly reads from level2_setup."""
    mock_alert = MagicMock()
    mock_alert.alert_type = "OPTIONS_MOMENTUM"
    mock_alert.metrics = {
        "hierarchical_pipeline": {
            "level2_setup": {
                "alpha_thesis": "GAMMA_UNPIN",
                "session_window": "AFTERNOON_EXPANSION",
                "location_anchors": ["INTRADAY_VWAP", "CENTRAL_PIVOT_RANGE"],
                "trapped_counterparty": "TRAPPED_OPTION_WRITERS",
            }
        }
    }

    why, when, where, who = extract_5w_dimensions(mock_alert)
    assert why == "GAMMA_UNPIN"
    assert when == "AFTERNOON_EXPANSION"
    assert where == "INTRADAY_VWAP"
    assert who == "TRAPPED_OPTION_WRITERS"


def test_scorecard_populates_5w_dimensions():
    """Pillar 2: Verify generate_session_scorecard populates 5W breakdown accurately."""
    mock_alert = MagicMock()
    mock_alert.symbol = "NIFTY"
    mock_alert.alert_type = "GAMMA_BLAST"
    mock_alert.has_triggered = True
    mock_alert.is_invalidated = False
    mock_alert.is_disqualified = False
    mock_alert.target_status = "TARGET_HIT"
    mock_alert.achieved_milestones = ["T1"]
    mock_alert.r_multiple = 2.4
    mock_alert.stage = "T1_ACHIEVED"
    mock_alert.metrics = {
        "hierarchical_pipeline": {
            "level2_setup": {
                "alpha_thesis": "GAMMA_BLAST",
                "session_window": "OPENING_DRIVE",
                "location_anchors": ["INTRADAY_VWAP"],
                "trapped_counterparty": "RETAIL_BEAR_TRAP",
            }
        }
    }

    scorecard = generate_session_scorecard([mock_alert], session_date="2026-11-17")
    dim_5ws = scorecard.get("dimensional_attribution_5ws", {})

    assert "OPENING_DRIVE" in dim_5ws["when_session_window"]
    assert dim_5ws["when_session_window"]["OPENING_DRIVE"]["wins"] == 1
    assert "INTRADAY_VWAP" in dim_5ws["where_structural_anchor"]
    assert "RETAIL_BEAR_TRAP" in dim_5ws["who_trapped_counterparty"]


def test_alert_model_sub_1500_spot_sl_isolation():
    """Pillar 4: Verify that stocks trading under ₹1500 do not have spot SL assigned to option SL."""
    alert = AutoAlert(
        alert_id="aa-predator-sweep-irfc-spring-20261117",
        alert_type="PREDATOR_SWEEP",
        stage="IGNITED",
        symbol="IRFC",
        exchange="NSE",
        direction="BULLISH",
        headline="Test IRFC",
        summary="Test IRFC summary",
        ltp=82.05,
        trigger_level=82.53,
        target_level=84.45,
        underlying_spot=82.05,
        stop_loss=81.57,  # Spot stop loss
        option_premium=1.17,
        contract_symbol="NSE:IRFC26NOV83CE",
        option_type="CE",
        strike=83.0,
    )

    # Spot SL must be preserved in structural_spot_sl
    assert alert.structural_spot_sl == 81.57
    assert alert.effective_spot_sl == 81.57

    # Tactical SL must NOT inherit 81.57
    assert alert.tactical_sl is None
    assert alert.effective_option_sl == 0.0

    # If tactical option SL is explicitly specified, effective_option_sl returns it
    alert.tactical_sl = 0.95
    assert alert.effective_option_sl == 0.95
    assert alert.effective_spot_sl == 81.57


def test_alert_model_high_priced_spot_sl():
    """Pillar 4: Verify Maruti at ₹11,000 preserves spot SL cleanly."""
    alert = AutoAlert(
        alert_id="aa-options-momentum-maruti-call-20261117",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="MARUTI",
        exchange="NSE",
        direction="BULLISH",
        headline="Test Maruti",
        summary="Test Maruti summary",
        ltp=11000.0,
        trigger_level=11000.0,
        target_level=11200.0,
        underlying_spot=11000.0,
        stop_loss=10850.0,
        option_premium=220.0,
        contract_symbol="NSE:MARUTI26NOV11000CE",
        option_type="CE",
        strike=11000.0,
    )

    assert alert.structural_spot_sl == 10850.0
    assert alert.effective_spot_sl == 10850.0
    assert alert.effective_option_sl == 0.0


def test_session_close_does_not_trigger_invalidation_lockout():
    """Pillar 3: Verify that SESSION_CLOSE_EXIT alerts are recorded without calling invalidation postmortem."""
    from engine.alert_postmortem_runner import run_eod_alert_postmortems

    mock_alert = MagicMock()
    mock_alert.alert_id = "aa-predator-sweep-irfc-spring-20261117"
    mock_alert.symbol = "IRFC"
    mock_alert.alert_type = "PREDATOR_SWEEP"
    mock_alert.stage = "SESSION_CLOSE_EXIT"
    mock_alert.target_status = "SESSION_CLOSE"
    mock_alert.is_invalidated = False
    mock_alert.is_expired = True
    mock_alert.is_disqualified = False
    mock_alert.has_triggered = True
    mock_alert.achieved_milestones = []
    mock_alert.r_multiple = -0.4
    mock_alert.entry_price = 82.53
    mock_alert.ltp = 82.05
    mock_alert.stop_loss = 81.57
    mock_alert.created_at = "2026-11-17 09:33:59 IST"
    mock_alert.metrics = {}

    mock_engine = MagicMock()
    mock_engine.get_alerts.return_value = [mock_alert]

    with (
        patch(
            "engine.learning_engine.pattern_learning_engine.conduct_invalidation_post_mortem"
        ) as mock_pm,
        patch("engine.learning_engine.pattern_learning_engine.record_trade_outcome") as mock_record,
    ):
        report = run_eod_alert_postmortems(
            auto_engine=mock_engine, force=True, session_date="2026-11-17", broadcast=False
        )

        # conduct_invalidation_post_mortem must NOT be called for clean session close
        mock_pm.assert_not_called()
        assert report["post_mortems_conducted"] == 0

        # record_trade_outcome must be called with SESSION_CLOSE
        mock_record.assert_called_once()
        assert mock_record.call_args.kwargs["outcome"] == "SESSION_CLOSE"


def test_intraday_spark_obi_wall_shield():
    """Pillar 5: Verify Gate 32 suppresses breakdown spark when severe bid wall (OBI50 >= +0.30) is present."""
    from engine.detectors.intraday_spark import detect_intraday_mover_sparks

    mock_quote = MagicMock()
    mock_quote.symbol = "NSE:MARUTI"
    mock_quote.ltp = 10800.0
    mock_quote.vwap = 11100.0
    mock_quote.change_pct = -2.5
    mock_quote.volume = 5000000
    mock_quote.day_high = 11150.0
    mock_quote.day_low = 10750.0
    mock_quote._is_mock = False
    mock_quote.provider = "live"

    mock_depth_wall = MagicMock()
    mock_depth_wall.best_bid = 10795.0
    mock_depth_wall.best_ask = 10800.0
    mock_depth_wall.obi.return_value = 0.40  # Massive BID wall (+0.40)

    with (
        patch("market.order_book.get_depth_book", return_value=mock_depth_wall),
        patch("engine.precursor_radar.get_scan_universe", return_value=["MARUTI"]),
        patch("engine.detectors.intraday_spark.get_cached_avg_volume_20", return_value=500000),
    ):
        quotes_map = {
            "NSE:MARUTI": mock_quote,
            "NSE:NIFTY": MagicMock(change_pct=-0.5, ltp=24000.0, vwap=24100.0),
        }
        alerts = detect_intraday_mover_sparks(quotes_map=quotes_map, universe=["MARUTI"])

        # Breakdown spark must be suppressed by Gate 32
        assert len(alerts) == 0, "Expected breakdown spark to be suppressed by Gate 32 OBI shield"


def test_auto_alert_engine_no_broken_imports_and_persistent_pool():
    """Verify scan_equity_nfo_now uses persistent main pool and valid batch EOD / internals imports."""
    from pathlib import Path

    aae_src = Path("engine/auto_alert_engine.py").read_text(encoding="utf-8")
    sched_src = Path("engine/pipeline/universe_scheduler.py").read_text(encoding="utf-8")
    combined_src = f"{aae_src}\n{sched_src}"
    assert "from engine.eod_store import get_ohlcv_batch" not in combined_src
    assert "from engine.eod_store import get_cached_ohlcv_batch" in aae_src
    assert "from engine.market_internals import evaluate_market_internals" not in combined_src
    assert "from engine.market_internals import compute_index_internals" in combined_src
    assert '"equity_nfo_main_pool"' in aae_src


def test_detection_context_checks_ocm_even_with_empty_chains_map():
    """Verify resolve_detector_daily_and_chain falls back to zero-REST OCM cache when symbol missing in chains_map."""
    from engine.detection_context import resolve_detector_daily_and_chain

    sentinel_chain = [MagicMock(strike=25000.0, option_type="CE")]
    mock_ocm = MagicMock()
    mock_ocm.get_cached_chain.return_value = sentinel_chain
    with patch("market.oc_manager.get_oc_manager", return_value=mock_ocm):
        _, chain = resolve_detector_daily_and_chain(
            "NIFTY",
            "NIFTY",
            "NSE",
            is_idx=True,
            ohlcv_map={},
            chains_map={},
        )
    assert chain is sentinel_chain
    mock_ocm.get_cached_chain.assert_called_once_with("NIFTY")


def test_options_chain_sheds_nse_scraper_inside_bounded_scanner_thread():
    """Verify bounded scanner threads do not fall through to 60s+ NSE web scraper when primary Fyers is healthy."""
    import time
    from market.fyers_rate_gate import set_thread_rate_deadline
    from market.options import clear_options_caches, get_options_chain

    clear_options_caches()
    mock_broker = MagicMock()
    mock_broker._is_mock = False
    mock_broker.get_options_chain.return_value = []

    prev_dl = set_thread_rate_deadline(time.monotonic() + 25.0)
    try:
        with (
            patch("market.options._is_test_runner", return_value=False),
            patch("market.options.get_data_broker", return_value=mock_broker),
            patch("market.fyers_circuit_breaker.is_fyers_prime_healthy", return_value=True),
            patch("market.options.nse_get_options_chain") as mock_nse,
        ):
            res = get_options_chain("BEL", bypass_cache=True)
            assert res == []
            mock_nse.assert_not_called()
    finally:
        set_thread_rate_deadline(prev_dl)


def test_resolve_cycle_option_chain_prefers_ocm_and_subscribes_live_non_index_misses():
    """Live non-index chain misses subscribe to OCM instead of firing bursty REST; OCM hits skip REST."""
    from unittest.mock import MagicMock, patch
    from engine.detection_context import resolve_cycle_option_chain

    mock_ocm = MagicMock()
    mock_ocm.get_cached_chain.return_value = [{"strike": 1500.0, "option_type": "CE"}]
    rest_calls = []

    def _fake_market_options(sym: str):
        rest_calls.append(sym)
        return [{"strike": 1550.0, "option_type": "CE"}]

    _fake_market_options.__module__ = "market.options"

    with patch("market.oc_manager.get_oc_manager", return_value=mock_ocm):
        res_hit = resolve_cycle_option_chain(
            "HDFCAMC",
            get_options_chain_fn=_fake_market_options,
            is_idx=False,
            allow_rest_on_miss=False,
            is_test_runner=False,
        )
        assert len(res_hit) == 1 and res_hit[0]["strike"] == 1500.0
        assert rest_calls == []

        mock_ocm.get_cached_chain.return_value = []
        res_miss = resolve_cycle_option_chain(
            "POLYCAB",
            get_options_chain_fn=_fake_market_options,
            is_idx=False,
            allow_rest_on_miss=False,
            is_test_runner=False,
        )
        assert res_miss == []
        mock_ocm.subscribe.assert_called_once_with("POLYCAB")
        assert rest_calls == []

    # Test mock/monkeypatched callable is still invoked cleanly
    test_mock = MagicMock(return_value=[{"strike": 25000.0}])
    res_mock = resolve_cycle_option_chain(
        "NIFTY",
        get_options_chain_fn=test_mock,
        is_idx=True,
        allow_rest_on_miss=True,
        is_test_runner=True,
    )
    assert len(res_mock) == 1
    test_mock.assert_called_once_with("NIFTY")


def test_resolve_active_scan_indices_respects_screener_desk_excludes_finnifty(monkeypatch):
    """INDEX_SCREENER_DESK restricts detectors to INDEX_SCREENER_DESK_ROOTS (no un-warmed FINNIFTY)."""
    from config.constants import INDEX_SCREENER_DESK_ROOTS
    from config.discovery_policy import DiscoveryPolicy
    from engine.pipeline.universe_scheduler import resolve_active_scan_indices

    monkeypatch.setattr(
        "config.discovery_policy.get_discovery_policy",
        lambda: DiscoveryPolicy(profile="INDEX_SCREENER_DESK"),
    )
    roots = resolve_active_scan_indices()
    assert tuple(roots) == tuple(INDEX_SCREENER_DESK_ROOTS)
    assert "FINNIFTY" not in roots


def test_seed_historical_candles_cascades_multi_tf_warmup():
    """Seeding 5m candles into MarketMatrix cascades resampled 15m bars into RAM."""
    import pandas as pd
    from engine.market_matrix import MarketMatrix

    mm = MarketMatrix()
    idx = pd.date_range("2026-12-09 09:15:00", periods=30, freq="5min")
    df_5m = pd.DataFrame(
        {
            "open": [25000.0 + i for i in range(30)],
            "high": [25010.0 + i for i in range(30)],
            "low": [24990.0 + i for i in range(30)],
            "close": [25005.0 + i for i in range(30)],
            "volume": [1000 + i * 10 for i in range(30)],
        },
        index=idx,
    )
    added = mm.seed_historical_candles("NIFTY", "5m", df_5m)
    assert added == 30
    df_15m = mm.get_candles_df("NIFTY", timeframe="15m")
    assert df_15m is not None and len(df_15m) == 10


def test_standby_offload_deadline_and_history_red_only_gate():
    """Standby offload rejects <4s remaining deadline; history keeps Fyers primary on ORANGE."""
    import time
    from unittest.mock import MagicMock, patch
    import pandas as pd
    from market.feed_watchdog import is_standby_healthy_for_offload
    from market.fyers_rate_gate import set_thread_rate_deadline
    from market.history import get_ohlcv

    prev_dl = set_thread_rate_deadline(time.monotonic() + 1.5)
    try:
        with patch(
            "brokers.session.get_standby_data_brokers", return_value={"flattrade": MagicMock()}
        ):
            assert is_standby_healthy_for_offload("flattrade") is False
    finally:
        set_thread_rate_deadline(prev_dl)

    mock_pri = MagicMock(_is_mock=False)
    mock_pri.get_historical_data.return_value = [
        {
            "date": "2026-12-09 09:15:00",
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 500,
        }
    ]
    mock_sec = MagicMock(_is_mock=False)
    mock_gate = MagicMock()
    mock_gate.get_diagnostics.return_value = {"congestion_tier": "ORANGE"}

    with (
        patch(
            "engine.historical_warehouse.historical_warehouse.load_bars",
            return_value=pd.DataFrame(),
        ),
        patch("market.history._is_test_runner", return_value=False),
        patch("brokers.session.get_data_broker_key", return_value="fyers"),
        patch("brokers.session.get_data_broker", return_value=mock_pri),
        patch("brokers.session.get_standby_data_brokers", return_value={"flattrade": mock_sec}),
        patch("market.fyers_rate_gate.get_fyers_rate_gate", return_value=mock_gate),
    ):
        df = get_ohlcv("ORANGE_GATE_SYM", exchange="NSE", interval="5minute", days=1)
        assert not df.empty
        mock_pri.get_historical_data.assert_called_once()
        mock_sec.get_historical_data.assert_not_called()


def test_fyers_rate_gate_macro_caller_tracking_and_zero_suppression_telemetry():
    """FyersRateGate tracks macro callers cleanly; record_throttled_incident surfaces bugs loudly."""
    import pytest
    from engine.telemetry import get_recent_events, record_throttled_incident
    from market.fyers_rate_gate import FyersCallCategory, UnifiedFyersRateGate

    gate = UnifiedFyersRateGate(max_per_sec=50.0, max_per_min=500.0, max_per_day=100000.0)
    gate.reset_state()
    assert gate.acquire(timeout=1.0, category=FyersCallCategory.DEPTH_CHAIN) is True
    diag = gate.get_diagnostics()
    assert any(k.startswith("DEPTH_CHAIN:") for k in diag.get("top_callers", {})), diag

    with pytest.raises(ImportError):
        record_throttled_incident("test.comp", ImportError("broken_symbol_import"))

    out = record_throttled_incident(
        "test.comp",
        RuntimeError("transient socket reset"),
        action_taken="Test fallback",
        reason_prefix="unit_op",
        dedup_key="test_comp_unit_op_rt",
    )
    assert out is not None and "unit_op" in out["reason"]
    events = [e for e in get_recent_events(limit=25) if e.get("component") == "test.comp"]
    assert len(events) >= 1

    # Fresh container/VM uptime (< cooldown_sec) must still emit the first incident
    with patch("engine.telemetry.time.monotonic", return_value=15.0):
        fresh_out = record_throttled_incident(
            "test.comp",
            RuntimeError("fresh boot socket reset"),
            action_taken="Test fallback",
            reason_prefix="fresh_boot",
            dedup_key="test_comp_fresh_boot_rt",
        )
    assert fresh_out is not None and "fresh_boot" in fresh_out["reason"]


def test_terminal_alert_skips_active_lot_lookup_and_fyers_retries_transient_error():
    """
    RCA Verification:
    1. Hydrating terminal (EXPIRED/INVALIDATED) historical alerts must not invoke get_lot_size().
    2. _call_sdk_read_with_transient_retry recovers on single -99/'Bad request' socket drop.
    """
    from brokers.fyers import _call_sdk_read_with_transient_retry

    with patch("engine.position_sizer.get_lot_size") as mock_lot:
        alert = AutoAlert(
            alert_id="aa-index-put-setup-nifty-pe-22600-20261005",
            alert_type="INDEX_PUT_SETUP",
            stage="EXPIRED",
            target_status="INVALIDATED",
            is_invalidated=True,
            symbol="NIFTY",
            exchange="NFO",
            direction="BEARISH",
            headline="Expired Setup",
            summary="Expired historical alert",
            ltp=158.0,
            trigger_level=155.0,
            target_level=210.0,
            stop_loss=118.0,
            contract_symbol="NIFTY2026100822600PE",
            option_type="PE",
            strike=22600.0,
            lot_size=None,
            actionable_plan={"lot_size": 0, "hedged_spread": {"lot_size": 65}},
        )
        mock_lot.assert_not_called()
        assert alert.lot_size == 65

    calls = 0

    def _flaky_read():
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"s": "error", "code": -99, "message": "Bad request"}
        return {"s": "ok", "data": {"optionsChain": []}}

    res = _call_sdk_read_with_transient_retry(_flaky_read, delay_sec=0.0)
    assert res["s"] == "ok"
    assert calls == 2


def test_graduation_tco_breakdown_and_prime_nse_shed_invariant(tmp_path, monkeypatch):
    """
    RCA Verification:
    1. Graduation gate preserves strict GG4_INDEX live/paper TCO filtering while exposing
       REPLAY/LEGACY_NON_GG4/NON_GG4 breakdown & Auto-Shadow config transparently.
    2. market.options.get_options_chain sheds slow NSE public scraping when Fyers Prime
       is healthy even if caller has no thread rate deadline set.
    """
    from types import SimpleNamespace
    import engine.order_lifecycle as ol
    from engine.graduation_gate import evaluate_live_graduation_scorecard
    from storage.state_db import get_execution_tco_breakdown, record_execution_tco

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "tco_break"))
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_SCREENER_DESK")
    ol.close_orders_db()
    try:
        ol._init_orders_db()
        # 1 REPLAY GG4 row, 1 LEGACY_NON_GG4 PAPER row, 1 live GG4 PAPER row
        record_execution_tco(
            order_id="RPL-1",
            account_id="ACC-T",
            symbol="NFO:NIFTY26D1525800CE",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=100.0,
            fill_price=100.1,
            mode="REPLAY",
            sleeve_group="GG4_INDEX",
        )
        record_execution_tco(
            order_id="LEG-1",
            account_id="ACC-T",
            symbol="NFO:RELIANCE26DEC1300CE",
            segment="OPTIONS",
            side="BUY",
            quantity=500,
            arrival_price=20.0,
            fill_price=20.1,
            mode="PAPER",
            sleeve_group="LEGACY_NON_GG4",
        )
        record_execution_tco(
            order_id="LIVEP-1",
            account_id="ACC-T",
            symbol="BFO:SENSEX26D1084300PE",
            segment="OPTIONS",
            side="BUY",
            quantity=20,
            arrival_price=150.0,
            fill_price=150.1,
            mode="PAPER",
            sleeve_group="GG4_INDEX",
        )

        bd = get_execution_tco_breakdown(account_id="ACC-T")
        assert bd["gg4_live_paper"] == 1
        assert bd["gg4_replay"] == 1
        assert bd["legacy_non_gg4"] == 1

        card = evaluate_live_graduation_scorecard(account_id="ACC-T", min_shadow_trades=30)
        tco_chk = next(c for c in card.checks if c.check_id == "execution_tco_slippage_parity")
        assert tco_chk.details["trade_count"] == 1
        assert tco_chk.details["replay_gg4_trade_count"] == 1
        assert tco_chk.details["legacy_non_gg4_trade_count"] == 1
        assert tco_chk.details["auto_paper_shadow_enabled"] is True
        assert tco_chk.details["sleeve_scope"] == "GG4_INDEX"
        assert tco_chk.details["focus_profile"] == "INDEX_SCREENER_DESK"

        # Verify NSE scrape shedding when Fyers Prime is healthy & caller has no rate deadline
        import market.options as m_opt
        from market.fyers_rate_gate import set_thread_rate_deadline

        prev_dl = set_thread_rate_deadline(None)
        try:
            with (
                patch("market.options._is_test_runner", return_value=False),
                patch(
                    "market.options.get_data_broker",
                    return_value=SimpleNamespace(
                        _is_mock=False, get_options_chain=lambda *a, **k: []
                    ),
                ),
                patch("market.fyers_circuit_breaker.is_fyers_prime_healthy", return_value=True),
                patch("market.options.nse_get_options_chain") as mock_nse_shed,
            ):
                m_opt._CHAIN_CACHE.clear()
                res_chain = m_opt.get_options_chain("HDFCBANK")
                assert res_chain == []
                mock_nse_shed.assert_not_called()
        finally:
            set_thread_rate_deadline(prev_dl)
    finally:
        ol.close_orders_db()


def test_auto_alert_engine_resolve_quote_ltp_and_index_first_ib(monkeypatch):
    """AutoAlertEngine resolves '-INDEX' keys cleanly and evaluates GG4 indices before equities."""
    from types import SimpleNamespace
    import pandas as pd
    from engine.auto_alert_engine import AutoAlertEngine

    monkeypatch.setenv("CHANAKYA_TESTING", "1")
    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_SCREENER_DESK")

    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    eng._lock = __import__("threading").RLock()
    eng._alerts = []
    eng._watched_indices = ["NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"]
    eng._override_watched_equities = True
    eng._watched_equities = ["RELIANCE", "HDFCBANK"]

    qmap = {
        "BSE:SENSEX-INDEX": SimpleNamespace(last_price=84290.5),
        "NSE:NIFTY50-INDEX": SimpleNamespace(last_price=25845.0),
    }
    assert eng.resolve_quote_ltp("SENSEX", quotes_map=qmap) == 84290.5
    assert eng.resolve_quote_ltp("NIFTY", quotes_map=qmap) == 25845.0

    # Verify scan_initial_balance_setups evaluates index lane cleanly before equities
    seen_order: list[str] = []
    df_dummy = pd.DataFrame(
        {
            "open": [100.0] * 8,
            "high": [101.0] * 8,
            "low": [99.0] * 8,
            "close": [100.5] * 8,
            "volume": [10.0] * 8,
        }
    )
    eng._get_cycle_ohlcv = lambda *a, **k: df_dummy
    eng._map_nonblocking = lambda items, fn, **kw: [fn(x) for x in items]
    eng._select_staggered_focused = lambda idxs, *a, **k: list(idxs) + ["RELIANCE"]

    with (
        patch(
            "engine.detection_context.resolve_detector_daily_and_chain", return_value=(None, None)
        ),
        patch(
            "engine.detectors.initial_balance.detect_initial_balance_setups",
            side_effect=lambda **kw: seen_order.append(kw["symbol"]) or [],
        ),
    ):
        eng.scan_initial_balance_setups(quotes_map=qmap)

    assert "RELIANCE" in seen_order
    # All indices must be evaluated BEFORE any equity symbol
    assert seen_order.index("SENSEX") < seen_order.index("RELIANCE")
    assert seen_order.index("NIFTY") < seen_order.index("RELIANCE")


def test_afternoon_thrust_s1_target_hierarchy_passes_integrity():
    """S1_0DTE_BO_EMA debit vertical must never emit target_2 <= target_1 and veto validate_data_integrity()."""
    from datetime import datetime
    import numpy as np
    import pandas as pd
    from config.constants import IST
    from engine.detectors.afternoon_thrust import detect_afternoon_thrust

    dates = pd.date_range("2026-12-08 09:15", "2026-12-08 13:05", freq="5min", tz="Asia/Kolkata")
    closes = np.linspace(25800.0, 25880.0, len(dates))
    closes[-1] = 25950.0
    df_5m = pd.DataFrame(
        {
            "open": closes - 5.0,
            "high": closes + 8.0,
            "low": closes - 8.0,
            "close": closes,
            "volume": [100000.0] * len(dates),
        },
        index=dates,
    )
    alert = detect_afternoon_thrust(
        "NIFTY", df_5m, ltp=25950.0, vwap=25840.0, ref_time=datetime(2026, 12, 8, 13, 5, tzinfo=IST)
    )
    assert alert is not None
    assert (alert.metrics or {}).get("golden_goose_sleeve") == "S1_0DTE_BO_EMA"
    t1_raw = float(str(alert.actionable_plan["target_1"]).replace("₹", "").replace(",", ""))
    t2_raw = float(str(alert.actionable_plan["target_2"]).replace("₹", "").replace(",", ""))
    assert t2_raw > t1_raw > float(alert.trigger_level)
    ok, reason = alert.validate_data_integrity()
    assert ok is True, reason


def test_midnight_tt_quote_placeholder_falls_back_to_received_at():
    """Midnight date-only broker exchange_timestamp placeholders must not trigger 28507s false quote age holds."""
    from datetime import datetime, timezone
    from engine.scan_scheduler import (
        is_midnight_placeholder_timestamp,
        select_fresh_quote_timestamp,
    )

    now_iso = datetime.now(timezone.utc).isoformat()
    assert is_midnight_placeholder_timestamp("2026-12-10T00:00:00+00:00") is True
    assert is_midnight_placeholder_timestamp("2026-12-09T18:30:00+00:00") is True  # 00:00 IST
    assert is_midnight_placeholder_timestamp("2026-12-10T07:55:00+00:00") is False

    # Midnight placeholder falls back to fresh received_at
    q_mid = {
        "exchange_timestamp": "2026-12-10T00:00:00+00:00",
        "received_at": now_iso,
        "last_price": 450.0,
    }
    assert select_fresh_quote_timestamp(q_mid) == now_iso

    # Genuine intraday stale timestamp must NOT be overridden
    stale_real = "2026-12-10T04:00:00+00:00"
    q_stale = {"exchange_timestamp": stale_real, "received_at": now_iso, "last_price": 450.0}
    assert select_fresh_quote_timestamp(q_stale) == stale_real


def test_fyers_resolve_expiries_prefers_sqlite_without_loading_80mb_json(monkeypatch):
    """_resolve_expiries_from_symbol_master must hit <1ms SQLite expiries before load_master()."""
    from brokers.fyers import FyersAPI

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)

    fb = FyersAPI.__new__(FyersAPI)
    with (
        patch("market.symbol_master._is_fresh", return_value=True),
        patch("market.symbol_master._IN_MEMORY_CACHE", {}),
        patch(
            "market.instrument_master.get_master_expiries_and_epochs",
            return_value=(["2026-12-31"], {"2026-12-31": "1798712100"}),
        ) as mock_sql,
        patch("market.symbol_master.load_master", side_effect=AssertionError("Must not load JSON")),
    ):
        dates, epochs = fb._resolve_expiries_from_symbol_master("RELIANCE")
    assert dates == ["2026-12-31"]
    assert epochs == {"2026-12-31": "1798712100"}
    mock_sql.assert_called_once()


def test_symbol_master_schedule_index_skips_when_sqlite_already_fresh(monkeypatch):
    """_schedule_sqlite_master_index must coalesce and skip 87k SQLite rewrites when already indexed."""
    import threading
    from market import symbol_master as sm

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    sample = {"NSE:NIFTY26DECFUT": {"symTicker": "NSE:NIFTY26DECFUT"}}
    sm._IN_MEMORY_CACHE["NSE_FO"] = sample

    created_threads: list[threading.Thread] = []
    orig_thread = threading.Thread

    def _capture_thread(*a, **kw):
        t = orig_thread(*a, **kw)
        created_threads.append(t)
        return t

    with (
        patch("market.instrument_master.has_fresh_master", return_value=True),
        patch("market.instrument_master.upsert_master_contracts") as mock_upsert,
        patch.object(sm.threading, "Thread", side_effect=_capture_thread),
    ):
        sm._schedule_sqlite_master_index("NSE_FO", sample, force_reindex=False)
        for t in created_threads:
            t.join(timeout=3.0)
    mock_upsert.assert_not_called()
    sm._IN_MEMORY_CACHE.pop("NSE_FO", None)


def test_memory_guard_respects_cooldown_against_thrash(monkeypatch):
    """trim_memory_if_needed must debounce MODERATE/soft_rss trims within cooldown unless force=True."""
    from engine import memory_guard as mg

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    mg._last_hygiene_trim_ts = 0.0
    st = mg.MemoryStatus(
        total_ram_mb=24280.0,
        available_ram_mb=4000.0,
        used_ram_pct=82.0,
        process_rss_mb=1600.0,
        pressure_level="MODERATE",
        recommendation="elevated",
    )
    with (
        patch("engine.memory_guard.get_memory_status", return_value=st),
        patch("engine.memory_guard.gc.collect"),
    ):
        r1 = mg.trim_memory_if_needed(force=False)
        r2 = mg.trim_memory_if_needed(force=False)
        assert r1["triggered"] is True
        assert r2["triggered"] is False
        r3 = mg.trim_memory_if_needed(force=True)
        assert r3["triggered"] is True


def test_cancel_and_retire_pending_futures_detaches_stalled_pool():
    """Stalled RUNNING futures past timeout must retire and replace the saturated persistent pool."""
    import concurrent.futures as cf
    from engine.scan_scheduler import cancel_and_retire_pending_futures

    fake_fut_1 = MagicMock()
    fake_fut_1.done.return_value = False
    fake_fut_1.cancel.return_value = False
    fake_fut_2 = MagicMock()
    fake_fut_2.done.return_value = False
    fake_fut_2.cancel.return_value = False

    fake_pool = MagicMock()
    fake_pool._threads = {object(), object(), object()}
    fake_pool._work_queue = MagicMock()
    fake_pool._work_queue.qsize.return_value = 0

    cf._persistent_scan_pools = {("equity_nfo_main_pool", 12): (fake_pool, cf.ThreadPoolExecutor)}
    cf._persistent_scan_pools_lock = __import__("threading").Lock()
    try:
        running = cancel_and_retire_pending_futures([fake_fut_1, fake_fut_2], retire_if_running=2)
        assert running == 2
        assert ("equity_nfo_main_pool", 12) not in cf._persistent_scan_pools
        fake_pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
    finally:
        cf._persistent_scan_pools.clear()


def test_get_depth_book_does_not_hold_depth_lock_across_future_resolution():
    """Concurrent get_depth_book calls must never deadlock behind external future resolution."""
    import threading
    from market import order_book as ob

    ob.clear_depth_books()
    entered = threading.Event()
    release = threading.Event()
    concurrent_ok = threading.Event()

    def _slow_resolve(_sym: str) -> str:
        entered.set()
        assert release.wait(timeout=2.0)
        return "NSE:NIFTY26DECFUT"

    with patch("market.fyers_tbt_manager.resolve_tradable_tbt_symbol", side_effect=_slow_resolve):
        t = threading.Thread(target=lambda: ob.get_depth_book("NIFTY"), daemon=True)
        t.start()
        assert entered.wait(timeout=1.5)
        # Another symbol's depth book lookup MUST proceed without blocking on _DEPTH_LOCK
        b2 = ob.get_depth_book("RELIANCE")
        assert b2 is not None
        concurrent_ok.set()
        release.set()
        t.join(timeout=2.0)
    assert concurrent_ok.is_set()
    ob.clear_depth_books()


def test_symbol_master_fast_probe_avoids_loading_heavy_json(monkeypatch, tmp_path):
    """is_master_snapshot_available returns True from fresh cache/SQLite without load_master."""
    from market import symbol_master as sm

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    sm._IN_MEMORY_CACHE.pop("NSE_FO", None)
    fake_file = tmp_path / "NSE_FO.json"
    fake_file.write_text("{}", encoding="utf-8")
    with (
        patch.object(sm, "_cache_path", return_value=fake_file),
        patch.object(sm, "_is_fresh", return_value=True),
        patch("market.instrument_master.has_fresh_master", return_value=True),
        patch.object(
            sm, "_load_master_snapshot", side_effect=AssertionError("should not parse JSON")
        ),
    ):
        assert sm.is_master_snapshot_available("NSE_FO") is True


def test_instrument_master_init_db_runs_once_per_path(tmp_path):
    """_init_db caches schema initialization per path and skips repeated DDL on lookups."""
    from market import instrument_master as im

    db_file = tmp_path / "inst.db"
    im.close_db()
    with patch.object(im, "_db_path", return_value=db_file):
        im._init_db()
        with patch.object(im, "_get_db", side_effect=AssertionError("should not re-run DDL")):
            im._init_db()
        im.close_db()


def test_get_listed_contracts_absent_symbol_skips_heavy_json_when_sqlite_fresh(monkeypatch):
    """If SQLite master is fresh+complete, absent underlyings return [] without load_master."""
    from market import contract_selection as cs
    from market import symbol_master as sm

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    with (
        patch.object(sm, "_try_sqlite_underlying_records", return_value=None),
        patch.object(sm, "_is_fresh", return_value=True),
        patch("market.instrument_master.has_fresh_master", return_value=True),
        patch.object(
            sm,
            "load_master",
            side_effect=AssertionError("should not parse 80MB JSON for absent symbol"),
        ),
    ):
        assert cs.get_listed_contracts("NONEXISTENT_SYM_XYZ") == []


def test_fyers_rest_endpoint_timeout_and_transient_sdk_log_deferral(caplog):
    """
    RCA Verification (/history/fno/expired/historical-data ReadTimeout incident):
    1. _patch_fyers_rest_service assigns 25s read timeout to /history/fno/expired/*,
       18s to /history, and keeps 8s for fast interactive endpoints (/quotes).
    2. _call_sdk_read_with_transient_retry buffers attempt-1 FyersAPI SDK ERROR logs
       when attempt 2 recovers from a transient -99/ReadTimeout, while preserving
       non-transport errors (e.g. HTTP 400/-300) and persistent two-strike failures.
    3. get_expired_fno_history records -99 failures on DATA_HISTORICAL circuit breaker.
    """
    import logging
    from types import SimpleNamespace
    from brokers.fyers import (
        FyersAPI,
        _call_sdk_read_with_transient_retry,
        _patch_fyers_rest_service,
        _resolve_fyers_rest_timeout,
    )
    from market.fyers_circuit_breaker import CircuitPlane, FyersCircuitBreaker

    assert _resolve_fyers_rest_timeout(
        "https://api-t1.fyers.in/data/history/fno/expired/historical-data?symbol=NSE:BANKNIFTY26NOV64200CE"
    ) == (3.05, 25.0)
    assert _resolve_fyers_rest_timeout(
        "https://api-t1.fyers.in/data/history?symbol=NSE:NIFTY50-INDEX"
    ) == (
        3.05,
        18.0,
    )
    assert _resolve_fyers_rest_timeout("https://api-t1.fyers.in/data/quotes") == (3.05, 8.0)

    seen_timeouts: list[tuple[str, object]] = []

    class _FakeSession:
        def __init__(self):
            self.headers = {}
            self.hooks = {}

        def mount(self, prefix, adapter):
            return None

        def request(self, method, url, **kwargs):
            seen_timeouts.append((url, kwargs.get("timeout")))
            return {"ok": True}

    fake_service = SimpleNamespace(
        session=_FakeSession(),
        error_resp={"s": "error", "code": -99, "message": "Bad request"},
        get_call=lambda *a, **kw: {},
        post_call=lambda *a, **kw: {},
        delete_call=lambda *a, **kw: {},
        patch_call=lambda *a, **kw: {},
    )
    _patch_fyers_rest_service(SimpleNamespace(service=fake_service))
    fake_service.session.request(
        "GET", "https://api-t1.fyers.in/data/history/fno/expired/historical-data"
    )
    fake_service.session.request("GET", "https://api-t1.fyers.in/data/quotes")
    assert seen_timeouts[0][1] == (3.05, 25.0)
    assert seen_timeouts[1][1] == (3.05, 8.0)

    sdk_logger = logging.getLogger("FyersAPI")
    prev_prop = sdk_logger.propagate
    sdk_logger.propagate = True
    try:
        # Case A: Attempt 1 ReadTimeout recovered on Attempt 2 -> zero ERROR log emitted
        with caplog.at_level(logging.ERROR, logger="FyersAPI"):
            caplog.clear()
            attempts = 0

            def _recovers():
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    sdk_logger.error(
                        "{'API': '/history/fno/expired/historical-data', 'error': 'ReadTimeout'}"
                    )
                    return {"s": "error", "code": -99, "message": "Bad request"}
                return {"s": "ok", "candles": []}

            res_ok = _call_sdk_read_with_transient_retry(_recovers, delay_sec=0.0)
            assert res_ok["s"] == "ok"
            assert attempts == 2
            assert [
                r for r in caplog.records if r.name == "FyersAPI" and r.levelno >= logging.ERROR
            ] == []

        # Case B: Non-transport business error (-300) -> NOT retried, ERROR log replayed immediately
        with caplog.at_level(logging.ERROR, logger="FyersAPI"):
            caplog.clear()

            def _bad_symbol():
                sdk_logger.error("{'API': '/history', 'Error': {'code': -300}}")
                return {"s": "error", "code": -300, "message": "Invalid symbol"}

            res_biz = _call_sdk_read_with_transient_retry(_bad_symbol, delay_sec=0.0)
            assert res_biz["code"] == -300
            assert (
                len(
                    [
                        r
                        for r in caplog.records
                        if r.name == "FyersAPI" and r.levelno >= logging.ERROR
                    ]
                )
                == 1
            )

        # Case C: Persistent two-strike failure -> Attempt 2 ERROR log preserved verbatim
        with caplog.at_level(logging.ERROR, logger="FyersAPI"):
            caplog.clear()

            def _still_fails():
                sdk_logger.error(
                    "{'API': '/history/fno/expired/historical-data', 'error': 'ReadTimeout'}"
                )
                return {"s": "error", "code": -99, "message": "Bad request"}

            res_fail = _call_sdk_read_with_transient_retry(_still_fails, delay_sec=0.0)
            assert res_fail["code"] == -99
            assert (
                len(
                    [
                        r
                        for r in caplog.records
                        if r.name == "FyersAPI" and r.levelno >= logging.ERROR
                    ]
                )
                == 1
            )
    finally:
        sdk_logger.propagate = prev_prop

    # Verify get_expired_fno_history records -99 failures onto CircuitPlane.DATA_HISTORICAL
    cb = FyersCircuitBreaker(failure_threshold=2, failure_window_sec=30.0, cooldown_sec=60.0)
    api = FyersAPI(app_id="TEST-100", secret_key="test_secret")
    api._access_token = "mock_token"
    fake_client = SimpleNamespace(
        fno_historical_data=lambda _payload: {"s": "error", "code": -99, "message": "Bad request"}
    )
    with (
        patch("brokers.fyers.get_fyers_circuit_breaker", return_value=cb),
        patch("brokers.fyers._fyers_rate_limiter.acquire", return_value=True),
        patch.object(api, "_get_fyers", return_value=fake_client),
    ):
        assert api.get_expired_fno_history("NSE:NIFTY25JAN22000CE") == []
        assert len(cb._planes[CircuitPlane.DATA_HISTORICAL]["failure_timestamps"]) == 1
