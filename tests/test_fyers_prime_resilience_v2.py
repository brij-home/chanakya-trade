"""Comprehensive regression tests for Fyers Prime resilience, arbiter, screener funnel, buffers, and OMS recovery."""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from config.constants import IST


def test_scoped_circuit_planes_and_strict_limit_classification():
    from market.fyers_circuit_breaker import CircuitPlane, CircuitState, FyersCircuitBreaker

    cb = FyersCircuitBreaker(failure_threshold=2, cooldown_sec=30.0)

    # Validation text mentioning "limit" must NOT trip daily quota or circuit breaker
    cb.record_failure(
        status_code=400,
        error_message="Price exceeds upper circuit limit band",
        plane=CircuitPlane.EXECUTION,
    )
    assert cb.is_daily_quota_exhausted is False
    assert cb.is_tripped(CircuitPlane.EXECUTION) is False

    # Tripping DATA_HISTORICAL isolates EXECUTION and DATA_QUOTES
    cb.record_failure(
        status_code=429,
        error_message="429 Too many requests",
        plane=CircuitPlane.DATA_HISTORICAL,
        retry_after_sec=75.0,
    )
    assert cb.is_tripped(CircuitPlane.DATA_HISTORICAL) is True
    assert cb.is_tripped(CircuitPlane.EXECUTION) is False
    assert cb.is_tripped(CircuitPlane.DATA_QUOTES) is False
    assert cb.is_tripped() is True
    diag = cb.get_diagnostics()
    assert diag["state"] == CircuitState.OPEN.value
    assert diag["cooldown_seconds"] >= 75.0


def test_dual_bucket_rate_gate_tx_aux_and_aimd(tmp_path, monkeypatch):
    from market.fyers_rate_gate import FyersCallCategory, UnifiedFyersRateGate

    monkeypatch.setattr("market.fyers_rate_gate._QUOTA_FILE", tmp_path / "fyers_daily_quota.json")
    gate = UnifiedFyersRateGate(plan="PRIME", max_per_sec=10, max_per_min=500, max_per_day=100)
    assert gate.acquire(FyersCallCategory.TX_AUX, timeout=1.0) is True
    diag = gate.get_diagnostics()
    assert diag["daily_tx_requests"] == 1
    assert diag["daily_data_requests"] == 0
    assert diag["daily_budget_remaining"] == 99

    gate.notify_rate_limited(cooldown_sec=0.5, bucket="DATA")
    diag_after = gate.get_diagnostics()
    assert diag_after["aimd_scale_data"] < 1.0
    assert diag_after["aimd_scale_tx"] == 1.0


def test_quote_dispatcher_dynamic_v2_chunk_and_honest_capabilities():
    from brokers.fyers import FyersAPI
    from market.quote_dispatcher import QuoteDispatcher

    mock_brk = MagicMock()
    mock_brk.is_quotes_v2_active.return_value = True
    with patch("brokers.session.get_data_broker", return_value=mock_brk):
        disp = QuoteDispatcher()
        eff_chunk, eff_delay = disp._resolve_active_batch_limits()
        assert eff_chunk == 1000
        assert eff_delay > 0

    api = FyersAPI(app_id="TEST-100", secret_key="sec")
    api._access_token = ""
    api._fyers = None
    cap = api.get_fyers_capability_status()
    assert cap["quotes_v2_ready"] is False
    assert cap["screeners_v3_ready"] is False
    assert cap["futures_chain_ready"] is False
    assert cap["order_socket_paused"] is True


def test_order_socket_paused_in_data_mode_and_5ws_arbiter(monkeypatch):
    from brokers.fyers import FyersAPI
    from market.fyers_ws_arbiter import (
        FyersWebSocketArbiter,
        MAX_FYERS_WS_CONNECTIONS,
        should_run_fyers_order_socket,
    )

    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "0")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "0")
    monkeypatch.delenv("FYERS_ORDER_SOCKET_ENABLED", raising=False)
    assert should_run_fyers_order_socket() is False

    # Unqualified EXECUTE mode still pauses OrderSocket by safety policy
    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "0")
    assert should_run_fyers_order_socket() is False

    # Qualified EXECUTE enables OrderSocket
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "1")
    assert should_run_fyers_order_socket() is True
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "0")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "0")

    api = FyersAPI(app_id="app-100", secret_key="sec")
    with (
        patch("market.websocket.ws_manager") as mock_ws,
        patch("market.fyers_order_stream.fyers_order_stream") as mock_ord,
        patch("market.fyers_tbt_manager.fyers_tbt_manager") as mock_tbt,
    ):
        mock_ord.is_connected = False
        mock_ord._running = False
        api._notify_sockets_token_updated("tok-123")
        mock_ws.update_token.assert_called_once()
        mock_tbt.update_token.assert_called_once()
        mock_ord.update_token.assert_not_called()

    # Arbiter enforces synchronous old socket close + 5-connection ceiling
    arb = FyersWebSocketArbiter(max_connections=MAX_FYERS_WS_CONNECTIONS)
    closed = []
    assert arb.acquire_slot("L1_DATA", close_prev_fn=lambda: closed.append("old")) is True
    assert closed == ["old"]
    assert arb.acquire_slot("TBT_0") is True
    assert arb.acquire_slot("TBT_1") is True
    assert arb.acquire_slot("TBT_2") is True
    assert arb.acquire_slot("ORDER") is True
    assert arb.acquire_slot("L2_DEPTH") is False  # Hard 5/5 ceiling enforced
    arb.release_slot("ORDER")
    assert arb.acquire_slot("L2_DEPTH") is True


def test_sdk_hardening_channel_nonpause_deque_and_local_hsm(monkeypatch, tmp_path):
    from market.fyers_sdk_hardening import _O1MessageDeque, install_fyers_sdk_hardening

    q = _O1MessageDeque(["a", "b", "c"])
    assert q.pop(0) == "a"
    assert list(q) == ["b", "c"]

    pytest.importorskip("fyers_apiv3", reason="fyers_apiv3 is an optional broker SDK")
    import market.fyers_socket_patch  # noqa: F401
    from fyers_apiv3.FyersWebsocket import data_ws

    assert install_fyers_sdk_hardening() is True

    # Channel 11 + Channel 12 simultaneous non-pause
    from market.fyers_ws_arbiter import get_fyers_ws_arbiter

    get_fyers_ws_arbiter().reset_multiplex_depth_support()
    sock = data_ws.FyersDataSocket(
        access_token="APP:TOK", log_path=str(tmp_path), litemode=False, write_to_file=False
    )
    sent_msgs = []
    sock.add_message = lambda m: sent_msgs.append(m)
    sock._FyersDataSocket__channel_pause_msg = lambda *_a: b"PAUSE"
    sock._FyersDataSocket__channel_resume_msg = lambda ch: f"RESUME-{ch}".encode()
    sock.active_channel = 11
    sock.channel_num = 12
    sock._FyersDataSocket__channel_resume_pause()
    assert sock.active_channel == 12
    assert b"PAUSE" not in sent_msgs
    assert b"RESUME-12" in sent_msgs

    # Local SymbolConversion via symbol_master fyToken without network POST
    sc = data_ws.SymbolConversion("APP:TOK", "SymbolUpdate", str(tmp_path))
    fake_info = {"fyToken": "101126031900012345"}
    with patch("market.symbol_master.get_symbol_info", return_value=fake_info):
        res_map, wrong, idx_dp, err = sc.symbol_to_hsmtoken(["NFO:NIFTY26DECFUT"])
    assert res_map == {"sf|nse_fo|00012345": "NFO:NIFTY26DECFUT"}
    assert wrong == []
    assert idx_dp is False
    assert err == ""

    # -INDEX spots resolve locally (if|...) without acquiring rate gate (immune to Strike-2 SCANNER_QUOTE shedding)
    def _idx_info(sym):
        if sym == "BSE:SENSEX-INDEX":
            return {"fyToken": "12100000001"}
        return {"fyToken": "101000000026000"}

    with (
        patch("market.symbol_master.get_symbol_info", side_effect=_idx_info),
        patch(
            "market.fyers_rate_gate.get_fyers_rate_gate",
            side_effect=AssertionError("rate gate must not be called for local -INDEX"),
        ),
    ):
        idx_map, idx_wrong, idx_dp2, idx_err = sc.symbol_to_hsmtoken(
            ["NSE:NIFTY50-INDEX", "BSE:SENSEX-INDEX"]
        )
    assert idx_map == {
        "if|nse_cm|Nifty 50": "NSE:NIFTY50-INDEX",
        "if|bse_cm|SENSEX": "BSE:SENSEX-INDEX",
    }
    assert idx_wrong == []
    assert idx_dp2 is False
    assert idx_err == ""


def test_depth_book_preserves_tick_buffer_across_batch_update():
    from market.order_book import BisectDepthBook

    book = BisectDepthBook(max_depth=5)
    book.record_tick(
        price=24500.0, volume=150, timestamp=time.time(), best_bid=24499.0, best_ask=24501.0
    )
    book.record_tick(
        price=24510.0, volume=150, timestamp=time.time(), best_bid=24509.0, best_ask=24511.0
    )
    vwap_before = book.rolling_tick_vwap
    assert vwap_before > 24500.0

    book.batch_update(
        bids=[{"price": 24505.0, "qty": 100, "orders": 2}],
        asks=[{"price": 24506.0, "qty": 80, "orders": 1}],
    )
    assert book.best_bid == 24505.0
    assert book.best_ask == 24506.0
    assert book.rolling_tick_vwap == vwap_before  # Never wiped on batch depth packet!


def test_tick_warehouse_async_recording_flushes_cleanly(tmp_path: Path):
    from engine.tick_warehouse import TickWarehouse

    wh = TickWarehouse(base_dir=tmp_path / "tw", auto_flush_threshold=100)
    try:
        wh.record_tick_async("NFO:NIFTY26DECFUT", ltp=24500.0, volume=50)
        wh.stop_async_flusher(timeout=1.5, flush_remaining=True)
        stats = wh.get_storage_stats()
        assert stats["counters"]["segments_written"] >= 1
    finally:
        wh.stop_async_flusher(timeout=0.5, flush_remaining=False)


def test_screener_funnel_fno_filtering_and_tbt_rotation():
    from market.fyers_screener_funnel import (
        clear_screener_funnel_cache,
        get_fyers_screener_fno_movers,
    )
    from market.fyers_tbt_manager import FyersTbtManager

    clear_screener_funnel_cache()
    fake_broker = MagicMock()
    fake_broker._is_mock = False
    fake_broker.get_screener_config.return_value = {"data": [{"id": "momentum_gainers"}]}
    fake_broker.get_screener_standard.return_value = {
        "data": [
            {"symbol": "NSE:RELIANCE-EQ", "chp": 3.4},
            {"symbol": "NSE:SMALLCAPCASH-EQ", "chp": 12.0},
        ]
    }
    fake_broker.get_screener_technical.return_value = {
        "data": [{"symbol": "NSE:INFY-EQ", "chp": 2.1}]
    }

    def _allow_only_fno(sym: str) -> bool:
        s = str(sym).upper()
        return "RELIANCE" in s or "INFY" in s

    with (
        patch("brokers.session.get_data_broker", return_value=fake_broker),
        patch("market.fyers_screener_funnel.allows_context_symbol", side_effect=_allow_only_fno),
        patch(
            "market.fyers_screener_funnel.get_discovery_policy",
            return_value=SimpleNamespace(fno_only=True, profile="FNO_ONLY"),
        ),
    ):
        movers = get_fyers_screener_fno_movers(top_n=10, force_refresh=True)
    assert "RELIANCE" in movers
    assert "INFY" in movers
    assert "SMALLCAPCASH" not in movers

    tbt = FyersTbtManager()
    with (
        patch(
            "market.fyers_screener_funnel.get_fyers_screener_fno_movers", return_value=["RELIANCE"]
        ),
        patch.object(tbt, "promote_jit_scout", return_value=True) as mock_promote,
    ):
        tbt.auto_rotate_dynamic_grid()
    mock_promote.assert_called_once()


def test_optionchain_injects_spot_and_vix_quotes_and_skips_duplicate_ltp():
    from brokers.fyers import FyersAPI
    from market.quotes import clear_quote_cache, get_quote

    clear_quote_cache()
    api = FyersAPI(app_id="TEST-100", secret_key="sec")
    api._access_token = "tok"
    mock_sdk = MagicMock()
    mock_sdk.optionchain.return_value = {
        "s": "ok",
        "data": {
            "callOi": 100000,
            "putOi": 120000,
            "indiavixData": {"ltp": 14.25, "prev_close_price": 14.0, "ch": 0.25, "chp": 1.79},
            "expiryData": [{"date": "24-12-2026", "expiry": "1798128000"}],
            "optionsChain": [
                {"strike_price": -1, "ltp": 24555.5, "symbol": "NSE:NIFTY50-INDEX", "chp": 0.65},
                {
                    "strike_price": 24550,
                    "option_type": "CE",
                    "symbol": "NFO:NIFTY26DEC24550CE",
                    "ltp": 145.0,
                    "oi": 50000,
                },
            ],
        },
    }
    api._fyers = mock_sdk

    with patch.object(api, "get_ltp") as mock_ltp:
        chain, spot, expiries, info = api.get_options_snapshot("NIFTY")
    assert len(chain) == 1
    assert spot == 24555.5
    mock_ltp.assert_not_called()
    assert info["indiavix"] == 14.25
    assert expiries == ["2026-12-29"]

    # L1 quote cache must now serve NIFTY50 and INDIAVIX instantly without broker call
    q_map = get_quote(["NSE:NIFTY50-INDEX", "NSE:INDIAVIX-INDEX"], ws_only=True)
    assert q_map["NSE:NIFTY50-INDEX"].last_price == 24555.5
    assert q_map["NSE:INDIAVIX-INDEX"].last_price == 14.25

    # Tier-0 SymbolMaster expiry lookup serves active expiries without optionchain REST calls
    api._expiries_dates_cache.clear()
    api._expiry_ts_cache.clear()
    api._fyers = None
    with (
        patch.object(api, "_get_fyers", return_value=None),
        patch.object(
            FyersAPI,
            "_resolve_expiries_from_symbol_master",
            return_value=(["2026-12-29"], {"2026-12-29": "1798560000"}),
        ),
    ):
        assert api.get_expiries("NIFTY") == ["2026-12-29"]
        assert api._resolve_expiry_timestamp("NSE:NIFTY50-INDEX", "2026-12-29") == "1798560000"


def test_cas_dispersion_surfaces_quote_imbalance():
    from brokers.base import Quote
    from engine.rule_schedule_signals import evaluate_cas_derivative_dispersion

    q = Quote(
        symbol="NSE:RELIANCE-EQ",
        last_price=1310.0,
        reference_price=1308.0,
        indicative_price=1312.5,
        imbalance=45000.0,
        mkt_imbalance=12000.0,
    )
    ref_dt = datetime(2026, 12, 7, 15, 35, tzinfo=IST)
    res = evaluate_cas_derivative_dispersion(
        "RELIANCE", fut_ltp=1315.0, spot_ltp=1310.0, ref_dt=ref_dt, quote=q
    )
    assert res["status"] == "AVAILABLE"
    assert res["cas_active"] is True
    assert res["cas_imbalance"] == 45000.0
    assert res["cas_indicative_price"] == 1312.5
    assert res["cas_pressure"] == "BUY_IMBALANCE"


def test_fyers_ordertag_and_early_ontrades_reconciliation(tmp_path: Path):
    from brokers.base import OrderRequest
    from brokers.fyers import FyersAPI
    from engine.order_lifecycle import (
        _get_orders_db,
        _init_orders_db,
        apply_fyers_stream_order_update,
        apply_fyers_stream_trade_fill,
        close_orders_db,
    )

    # 1. place_order emits strict alphanumeric <=16-char orderTag
    api = FyersAPI(app_id="TEST-100", secret_key="sec")
    api._access_token = "tok"
    api._token_ts = time.time()
    mock_sdk = MagicMock()
    mock_sdk.place_order.return_value = {"s": "ok", "id": "BRK-ORD-1"}
    api._fyers = mock_sdk
    resp = api.place_order(
        OrderRequest(
            symbol="NIFTY26DEC24500CE",
            exchange="NFO",
            transaction_type="BUY",
            quantity=75,
            order_type="MARKET",
            product="MIS",
            tag="ord-abc12345-xyz9",
        )
    )
    assert resp.status == "OPEN"
    sent_payload = mock_sdk.place_order.call_args.args[0]
    assert sent_payload["orderTag"].isalnum()
    assert len(sent_payload["orderTag"]) <= 16

    # 2. Early OnTrades arrival buffers until OnOrders / sync attaches broker_order_id
    close_orders_db()
    with patch("engine.order_lifecycle._get_db_path", return_value=tmp_path / "orders.db"):
        try:
            _init_orders_db()
            oid = "ord-tagtest-991"
            now_iso = datetime.now(timezone.utc).isoformat()
            with _get_orders_db() as conn:
                conn.execute(
                    """
                    INSERT INTO orders_ledger
                    (order_id, idempotency_key, symbol, exchange, segment, side, quantity, price,
                     order_type, product, status, mode, broker_order_id, account_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        oid,
                        f"idemp-{uuid.uuid4().hex[:8]}",
                        "NIFTY26DEC24500CE",
                        "NFO",
                        "FNO_INDEX",
                        "BUY",
                        75,
                        150.0,
                        "LIMIT",
                        "MIS",
                        "SUBMITTING",
                        "EXECUTE",
                        None,
                        "FYERS_ACC_X",
                        now_iso,
                        now_iso,
                    ),
                )
                conn.commit()

            early = apply_fyers_stream_trade_fill(
                {
                    "trades": {
                        "orderNumber": "BRK-EARLY-77",
                        "tradeNumber": f"TRD-{uuid.uuid4().hex[:8]}",
                        "tradedQty": 75,
                        "tradePrice": 149.0,
                        "side": 1,
                        "clientId": "FYERS_ACC_X",
                        "orderDateTime": "2026-12-07T10:05:00+05:30",
                    }
                }
            )
            assert early["recorded"] is False
            assert early["buffered"] is True

            upd = apply_fyers_stream_order_update(
                {
                    "orders": {
                        "id": "BRK-EARLY-77",
                        "orderTag": "ordtagtest991",
                        "status": 2,
                        "filledQty": 75,
                        "tradedPrice": 149.0,
                        "clientId": "FYERS_ACC_X",
                    }
                }
            )
            assert upd["updated"] is True
            assert upd["broker_order_id"] == "BRK-EARLY-77"
            with _get_orders_db() as conn:
                cnt = conn.execute(
                    "SELECT COUNT(*) FROM execution_fills WHERE broker_order_id = 'BRK-EARLY-77'"
                ).fetchone()[0]
                assert cnt == 1
        finally:
            close_orders_db()


def test_core_base_symbols_fno_only_aligned():
    from config.discovery_policy import allows_context_symbol, get_discovery_policy
    from market.ws_subscription_manager import CORE_BASE_SYMBOLS

    assert len(CORE_BASE_SYMBOLS) >= 40
    if get_discovery_policy().fno_only:
        assert all(allows_context_symbol(s) for s in CORE_BASE_SYMBOLS)


def test_secondary_broker_failover_when_fyers_data_quotes_tripped():
    from brokers.base import Quote
    from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker
    from market.quotes import clear_quote_cache, get_quote

    clear_quote_cache()
    cb = get_fyers_circuit_breaker()
    cb.reset()
    try:
        cb.record_failure(
            status_code=429,
            error_message="429 Too many requests",
            plane=CircuitPlane.DATA_QUOTES,
            retry_after_sec=30.0,
        )
        fyers_mock = MagicMock()
        flattrade_mock = MagicMock()
        flattrade_mock._is_mock = False
        flattrade_mock.get_quote.return_value = {
            "NSE:RELIANCE-EQ": Quote(symbol="NSE:RELIANCE-EQ", last_price=1305.0, source="REST")
        }
        with (
            patch("market.quotes.get_data_broker_key", return_value="fyers"),
            patch("market.quotes.get_data_broker", return_value=fyers_mock),
            patch(
                "brokers.session.get_all_brokers",
                return_value={"fyers": fyers_mock, "flattrade": flattrade_mock},
            ),
        ):
            res = get_quote(["NSE:RELIANCE-EQ"], bypass_cache=True)
        fyers_mock.get_quote.assert_not_called()
        flattrade_mock.get_quote.assert_called_once()
        assert res["NSE:RELIANCE-EQ"].last_price == 1305.0
    finally:
        cb.reset()


def test_flattrade_ws_502_exponential_backoff_and_healthy_reset():
    from brokers.flattrade import _compute_flattrade_ws_backoff

    # Repeated 502/521 gateway failures must escalate cleanly instead of resetting to 3s
    b1 = _compute_flattrade_ws_backoff(
        3.0, opened_at=0.0, now_ts=100.0, gateway_err=True, market_open=True
    )
    b2 = _compute_flattrade_ws_backoff(
        b1, opened_at=0.0, now_ts=115.0, gateway_err=True, market_open=True
    )
    b3 = _compute_flattrade_ws_backoff(
        b2, opened_at=0.0, now_ts=145.0, gateway_err=True, market_open=True
    )
    assert b1 >= 15.0
    assert b2 > b1
    assert b3 > b2
    assert (
        _compute_flattrade_ws_backoff(
            200.0, opened_at=0.0, now_ts=250.0, gateway_err=True, market_open=True
        )
        == 300.0
    )

    # Immediate drop (<5s) even after _on_open must NOT reset backoff to 3s
    b_flaky = _compute_flattrade_ws_backoff(
        20.0, opened_at=100.0, now_ts=102.0, gateway_err=False, market_open=True
    )
    assert b_flaky >= 30.0

    # Healthy open session >= 5s resets backoff to 3.0s
    assert (
        _compute_flattrade_ws_backoff(
            120.0, opened_at=100.0, now_ts=108.0, gateway_err=False, market_open=True
        )
        == 3.0
    )


def test_flattrade_options_chain_caches_search_scrip_and_caps_quotes(monkeypatch):
    from brokers.flattrade import FlattradeAPI, _CACHE_LOCK, _FLATTRADE_FUT_TSYM_CACHE

    with _CACHE_LOCK:
        _FLATTRADE_FUT_TSYM_CACHE.clear()

    api = FlattradeAPI.__new__(FlattradeAPI)
    api._token = "tok"
    calls: dict[str, int] = {"SearchScrip": 0, "GetOptionChain": 0, "GetQuotes": 0}
    rows_40 = [
        {
            "tsym": f"NIFTY26DEC{24000 + i * 50}{'CE' if i % 2 == 0 else 'PE'}",
            "token": str(10000 + i),
            "strprc": str(24000 + i * 50),
            "optt": "CE" if i % 2 == 0 else "PE",
            "exd": "31-DEC-2026",
            "ls": "65",
            "lp": "0",
            "oi": "0",
        }
        for i in range(40)
    ]

    def fake_post(endpoint: str, payload: dict):
        calls[endpoint] = calls.get(endpoint, 0) + 1
        if endpoint == "SearchScrip":
            return {"values": [{"tsym": "NIFTY29DEC26F"}]}
        if endpoint == "GetOptionChain":
            return {"values": rows_40}
        if endpoint == "GetQuotes":
            return {"lp": "120.0", "oi": "5000", "v": "1000"}
        return {}

    api._post = fake_post
    monkeypatch.setattr("market.websocket.ws_manager.get_tick", lambda sym: {"ltp": 24500.0})

    c1 = api.get_options_chain("NIFTY")
    c2 = api.get_options_chain("NIFTY")
    assert len(c1) == 40
    assert len(c2) == 40
    assert calls["SearchScrip"] == 1
    assert calls["GetOptionChain"] == 2
    assert calls["GetQuotes"] <= 32


def test_secondary_chain_canonicalization_maps_nse_scraper_contracts(monkeypatch):
    from datetime import date
    from brokers.base import OptionsContract
    from market.options import _canonicalize_secondary_chain

    listed = [
        SimpleNamespace(
            symbol="NFO:TIINDIA26DEC2300CE",
            expiry=date(2026, 12, 31),
            strike=2300.0,
            option_type="CE",
            lot_size=200,
            exchange="NFO",
        )
    ]
    monkeypatch.setattr("market.contract_selection.get_listed_contracts", lambda u: listed)

    contracts = [
        OptionsContract(
            symbol="TIINDIA2300CE",
            underlying="TIINDIA",
            expiry="31-Dec-26",
            strike=2300.0,
            option_type="CE",
            last_price=65.0,
            oi=1000,
            oi_change=100,
            volume=5000,
        ),
        OptionsContract(
            symbol="TIINDIA2300CE",
            underlying="TIINDIA",
            expiry="",
            strike=2300.0,
            option_type="CE",
            last_price=65.0,
            oi=1000,
            oi_change=100,
            volume=5000,
        ),
    ]
    _canonicalize_secondary_chain(contracts, "TIINDIA")
    for c in contracts:
        assert c.symbol == "NFO:TIINDIA26DEC2300CE"
        assert c.expiry == "2026-12-31"
        assert c.lot_size == 200
        assert c.exchange == "NFO"


def test_reasoning_model_max_tokens_floor_prevents_scrutiny_truncation():
    from agent.core import OpenAIProvider

    assert OpenAIProvider._effective_max_tokens("openai/gpt-oss-120b", 700) >= 1500
    assert OpenAIProvider._effective_max_tokens("o3-mini", 500) >= 1500
    assert OpenAIProvider._effective_max_tokens("meta-llama/llama-3.3-70b-instruct", 700) == 700


def test_get_fno_lot_size_resolves_contract_ticker_and_effective_expiry():
    from market.instruments import get_fno_lot_size

    assert get_fno_lot_size("NSE:NIFTY26OCT25000CE") == 65
    assert get_fno_lot_size("BSE:SENSEX27JAN85000CE") == 25


def test_oc_manager_scope_gating_and_warehouse_maintenance_cleanup(tmp_path, monkeypatch):
    import os
    from brokers.base import OptionsContract
    from engine.tick_warehouse import TickWarehouse
    from market.oc_manager import OptionsChainManager
    from market.vwap_session_cache import VwapSessionCache

    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_ONLY")
    mgr = OptionsChainManager()
    mgr.subscribe("INFY")
    mgr.subscribe("SMCGLOBAL")
    assert "INFY" in mgr.subscribed_symbols
    assert "SMCGLOBAL" not in mgr.subscribed_symbols
    ordered = mgr._prioritize_refresh_symbols(["INFY", "NIFTY"])
    assert ordered[0] == "NIFTY"

    wh = TickWarehouse(base_dir=tmp_path / "wh")
    c = [
        OptionsContract(
            symbol="NFO:NIFTY26DEC25000CE",
            underlying="NIFTY",
            expiry="2026-12-31",
            strike=25000.0,
            option_type="CE",
            last_price=125.0,
            oi=50000,
            oi_change=1000,
            volume=25000,
        )
    ]
    for idx in range(8):
        wh.record_option_chain_snapshot(
            "NIFTY", c, spot=25000.0, timestamp_ms=1_700_000_000_000 + idx * 1000
        )
    oc_dir = list((tmp_path / "wh").rglob("option_chains"))[0] / "NIFTY"
    merged_files = list(oc_dir.glob("merged-*.parquet"))
    part_files = list(oc_dir.glob("part-*.parquet"))
    assert len(merged_files) == 1
    assert len(part_files) <= 1

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    stale_tmp = cache_dir / "vwap_session_20261201.json.tmp.999"
    stale_tmp.write_text("{}", encoding="utf-8")
    old_t = time.time() - 300.0
    os.utime(stale_tmp, (old_t, old_t))
    monkeypatch.setattr("market.vwap_session_cache._get_cache_dir", lambda: cache_dir)
    VwapSessionCache()
    assert not stale_tmp.exists()


def test_fyers_screener_funnel_parses_v3_body_table_and_cs004_fno_universe():
    from market.fyers_screener_funnel import (
        clear_screener_funnel_cache,
        get_fyers_screener_fno_movers,
    )

    clear_screener_funnel_cache()
    captured_std_calls: list[tuple[str, str]] = []
    fake_brk = MagicMock()
    fake_brk._is_mock = False
    fake_brk.get_screener_config.return_value = {
        "s": "ok",
        "data": {
            "screeners_standard": [
                {"id": "top_gainers", "name": "Top Gainers"},
                {"id": "top_losers", "name": "Top Losers"},
            ]
        },
    }

    def _std(screener_id: str, universe: str = "", fields: str = ""):
        captured_std_calls.append((screener_id, universe))
        if screener_id == "top_gainers":
            return {
                "s": "ok",
                "data": {
                    "header": [
                        {"unique_key": "symbolticker"},
                        {"unique_key": "t0_per_change"},
                        {"unique_key": "t0_close_ltp"},
                    ],
                    "body": [
                        ["NSE:RELIANCE-EQ", 2.5, 1370.0],
                        ["NSE:SMCGLOBAL-EQ", 12.0, 140.0],
                    ],
                },
            }
        return {"s": "ok", "data": {"body": [["NSE:INFY-EQ", -1.8, 1510.0]]}}

    fake_brk.get_screener_standard.side_effect = _std
    fake_brk.get_screener_technical.return_value = {
        "s": "ok",
        "data": {"body": [["NSE:TCS-EQ", 3100.0, 1.2]]},
    }

    with patch("brokers.session.get_data_broker", return_value=fake_brk):
        movers = get_fyers_screener_fno_movers(top_n=10, strict_fno=True, force_refresh=True)

    assert ("top_gainers", "cs004") in captured_std_calls
    assert "RELIANCE" in movers
    assert "INFY" in movers
    assert "TCS" in movers
    assert "SMCGLOBAL" not in movers


def test_sync_broker_tokens_includes_flattrade_standby_refresh(monkeypatch):
    from engine.data_sync_scheduler import DataSyncScheduler

    monkeypatch.setenv("FLATTRADE_USER_ID", "FT_TEST")
    monkeypatch.setenv("FLATTRADE_TOTP_SECRET", "JBSWY3DPEHPK3PXP")
    monkeypatch.delenv("FYERS_FY_ID", raising=False)
    monkeypatch.delenv("SHOONYA_USER", raising=False)

    fake_ft = MagicMock()
    fake_ft.is_authenticated.return_value = False

    with (
        patch("brokers.flattrade.FlattradeAPI", return_value=fake_ft),
        patch("brokers.session._try_auto_restore_sessions"),
        patch("market.calendar.is_trading_day", return_value=True),
    ):
        sched = DataSyncScheduler()
        res = sched.sync_broker_tokens(force=True)

    fake_ft.complete_login.assert_called_once()
    assert "flattrade" in res["refreshed_brokers"]


def test_ws_subscription_manager_prunes_legacy_unpurposed_cash_core(tmp_path, monkeypatch):
    import json
    from market import ws_subscription_manager as module

    cache_file = tmp_path / "ws_active_subscriptions.json"
    cache_file.write_text(
        json.dumps(
            {
                "core": ["NSE:RELIANCE-EQ", "NSE:SMCGLOBAL-EQ", "NSE:EXPOSED_CASH-EQ"],
                "dynamic": ["MCX:GOLD26DECFUT"],
                "purposes": {"NSE:EXPOSED_CASH-EQ": "EXPOSURE"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "_get_cache_path", lambda: cache_file)
    monkeypatch.setattr(module, "CORE_BASE_SYMBOLS", ["NSE:RELIANCE-EQ"])
    mgr = module.WsSubscriptionManager()
    desired = mgr.get_all_desired_subscriptions()
    assert "NSE:RELIANCE-EQ" in desired
    assert "NSE:EXPOSED_CASH-EQ" in desired
    assert "MCX:GOLD26DECFUT" in desired
    assert "NSE:SMCGLOBAL-EQ" not in desired


def test_fyers_screener_technical_omits_universe_routes_cs004_and_normalizes_candlestick(
    monkeypatch,
):
    from brokers.fyers import FyersAPI

    api = FyersAPI(app_id="TEST-100", secret_key="secret")
    api._access_token = "tok"

    tech_payloads = []
    std_payloads = []
    cs_payloads = []

    class RealLikeScreenerSDK:
        def screeners_technical(self, payload):
            tech_payloads.append(dict(payload))
            if "universe" in payload:
                return {
                    "s": "error",
                    "code": -50,
                    "message": "unsupported query parameter: universe",
                }
            return {"s": "ok", "data": {"body": [["SYM", "LTP"], ["INFY", 1500.0]]}}

        def screeners_standard(self, payload):
            std_payloads.append(dict(payload))
            return {"s": "ok", "data": {"body": [["SYM", "TTV"], ["HDFCBANK", 1000.0]]}}

        def screeners_candlestick(self, payload):
            cs_payloads.append(dict(payload))
            if "universe" in payload:
                return {
                    "s": "error",
                    "code": -50,
                    "message": "unsupported query parameter: universe",
                }
            return {
                "s": "ok",
                "data": {"body": [["SYM", "PATTERN"], ["TCS", payload.get("pattern")]]},
            }

    monkeypatch.setattr(api, "_get_fyers", lambda: RealLikeScreenerSDK())
    monkeypatch.setattr("brokers.fyers._fyers_rate_limiter.acquire", lambda **kw: True)

    tech_res = api.get_screener_technical("macd_crossed_above_signal_line")
    assert tech_res.get("s") == "ok"
    assert len(tech_payloads) == 1
    assert "universe" not in tech_payloads[0]

    cs004_res = api.get_screener_technical("cs004")
    assert cs004_res.get("s") == "ok"
    assert len(std_payloads) == 1
    assert std_payloads[0]["screener_id"] == "most_active_by_value"
    assert std_payloads[0]["universe"] == "cs004"

    cs_res = api.get_screener_candlestick("doji")
    assert cs_res.get("s") == "ok"
    assert len(cs_payloads) == 1
    assert cs_payloads[0]["screener_id"] == "dragonfly_doji"
    assert "universe" not in cs_payloads[0]


def test_fyers_screener_candlestick_api_envelope_and_focus_endpoint():
    from fastapi.testclient import TestClient
    from web.api import app

    client = TestClient(app)

    fake_broker = MagicMock()
    fake_broker.get_screener_candlestick.return_value = {
        "s": "ok",
        "data": {"body": [["SYM"], ["INFY"]]},
    }
    with patch("brokers.session.get_data_broker", return_value=fake_broker):
        resp = client.get("/api/fyers/screeners/candlestick?pattern=hammer")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["s"] == "ok"
    assert "data" in body

    fake_snapshot_dict = {
        "provenance": "LIVE_FYERS_SCREENER_V3",
        "bullish_count": 12,
        "bearish_count": 10,
        "active_fno_count": 218,
        "near_expiries": {"fw002": "2026-12-31"},
        "buckets": {"intraday_movers": ["SWIGGY", "INFY"]},
        "top_candidates": [
            {
                "symbol": "SWIGGY",
                "day_chg_pct": 7.75,
                "fut_oi_bias": "LONG_BUILDUP",
                "matched_screens": ["TOP_GAINER"],
                "turnover_cr": 1261.6,
            }
        ],
    }
    fake_snap = MagicMock()
    fake_snap.to_dict.return_value = fake_snapshot_dict
    with patch(
        "market.fyers_screener_funnel.get_fyers_screener_focus_snapshot",
        return_value=fake_snap,
    ):
        focus_resp = client.get("/api/fyers/screeners/focus?top_n=15")
    assert focus_resp.status_code == 200
    focus_body = focus_resp.json()
    assert focus_body["status"] == "ok"
    assert focus_body["data"]["provenance"] == "LIVE_FYERS_SCREENER_V3"
    assert focus_body["data"]["active_fno_count"] == 218


def test_fyers_screener_focus_snapshot_multi_bucket_and_expiry_wiring(monkeypatch):
    from market import fyers_screener_funnel as funnel

    funnel.clear_screener_funnel_cache()
    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_ONLY")

    called_screens = []

    class FakeBroker:
        def get_screener_config(self):
            return {
                "s": "ok",
                "data": {
                    "screeners_standard": [{"screener_id": "top_gainers"}],
                    "expiries": {
                        "fw002": [{"epoch": 1798705800, "date": "2026-12-31", "display": "31 Dec"}],
                        "ow001": [{"epoch": 1798705800, "date": "2026-12-31", "display": "31 Dec"}],
                    },
                },
            }

        def get_screener_standard(self, screener_id, universe="", fields="", **kwargs):
            called_screens.append((screener_id, universe, kwargs.get("expiry")))
            eq_hdr = [
                {"unique_key": "symbolticker"},
                {"unique_key": "t0_close_ltp"},
                {"unique_key": "t0_per_change"},
                {"unique_key": "ttv"},
                {"unique_key": "t0_volume_change_per"},
            ]
            fut_hdr = [
                {"unique_key": "symbolticker"},
                {"unique_key": "t0_close_ltp"},
                {"unique_key": "t0_per_change"},
                {"unique_key": "oi_per_change"},
            ]
            if screener_id == "top_gainers":
                return {
                    "s": "ok",
                    "data": {
                        "header": eq_hdr,
                        "body": [
                            ["INFY", 1550.0, 3.2, 8.5e9, 240.0],
                            ["TCS", 4100.0, 1.8, 7.0e9, 190.0],
                        ],
                    },
                }
            if screener_id == "top_losers":
                return {
                    "s": "ok",
                    "data": {
                        "header": eq_hdr,
                        "body": [["WIPRO", 520.0, -2.9, 6.0e9, 210.0]],
                    },
                }
            if screener_id == "most_active_by_value":
                return {
                    "s": "ok",
                    "data": {
                        "header": eq_hdr[:4],
                        "body": [
                            ["INFY", 1550.0, 3.2, 8.5e9],
                            ["HDFCBANK", 1720.0, 0.5, 1.1e10],
                        ],
                    },
                }
            if screener_id == "fut_long_build_up":
                return {
                    "s": "ok",
                    "data": {
                        "header": fut_hdr,
                        "body": [["INFY26DECFUT", 1558.0, 3.3, 14.5]],
                    },
                }
            if screener_id == "fut_short_build_up":
                return {
                    "s": "ok",
                    "data": {
                        "header": fut_hdr,
                        "body": [["WIPRO26DECFUT", 518.0, -3.0, 11.2]],
                    },
                }
            if screener_id == "commodity_gainers":
                return {
                    "s": "ok",
                    "data": {
                        "header": eq_hdr[:4],
                        "body": [["GOLDM26DECFUT", 76000.0, 1.1, 9.0e9]],
                    },
                }
            return {"s": "ok", "data": {"body": []}}

        def get_screener_technical(self, screener_id):
            return {"s": "ok", "data": {"body": [["SYMBOL"], ["INFY"]]}}

        def get_screener_candlestick(self, pattern):
            return {"s": "ok", "data": {"body": [["SYMBOL"], ["TCS"]]}}

    monkeypatch.setattr("brokers.session.get_data_broker", lambda: FakeBroker())
    snap = funnel.get_fyers_screener_focus_snapshot(force_refresh=True)
    assert snap.bullish_count >= 1
    assert snap.bearish_count >= 1
    assert "WIPRO" in snap.intraday_movers
    assert "INFY" in snap.derivatives_oi_leaders
    assert any(exp == 1798705800 for (_, u, exp) in called_screens if u == "fw002")

    # Under FNO_PRIORITY (commodities permitted), cw001 MCX screens are included
    called_screens.clear()
    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_PRIORITY")
    snap_prio = funnel.get_fyers_screener_focus_snapshot(force_refresh=True)
    assert any(u == "cw001" for (_, u, _) in called_screens)
    assert "GOLD" in snap_prio.commodity_movers
    assert snap_prio.candidates["GOLD"].day_chg_pct == 1.1

    targets = funnel.get_fyers_focus_targets("intraday_movers", top_n=10)
    assert "INFY" in targets
    assert "WIPRO" in targets


def test_ws_options_grid_cap_and_active_stocks_fyers_first(monkeypatch):
    from config.market_universes import FNO_EQUITY_SYMBOLS
    from market import active_stocks
    from market import ws_subscription_manager as wsm

    fake_targets = sorted(FNO_EQUITY_SYMBOLS)[:60]
    monkeypatch.setattr(
        "market.fyers_screener_funnel.get_fyers_focus_targets",
        lambda *args, **kwargs: fake_targets[: kwargs.get("top_n", 25)],
    )
    grid = wsm.get_active_stock_options_grid(num_strikes_per_side=1, max_expiries=1)
    assert isinstance(grid, list)

    active_stocks._cache.clear() if hasattr(active_stocks, "_cache") else None
    fake_broker = MagicMock()
    fake_broker._is_mock = False
    fake_broker.get_screener_standard.return_value = {
        "s": "ok",
        "data": {
            "header": [
                {"unique_key": "symbolticker"},
                {"unique_key": "t0_close_ltp"},
                {"unique_key": "t0_per_change"},
                {"unique_key": "ttv"},
            ],
            "body": [
                ["INFY", 1500.0, 2.5, 9.5e9],
                ["HDFCBANK", 1700.0, 1.2, 8.8e9],
            ],
        },
    }
    with patch("brokers.session.get_data_broker", return_value=fake_broker):
        stocks = active_stocks.get_most_active(by="turnover", limit=5)
    assert [s.symbol for s in stocks] == ["INFY", "HDFCBANK"]


def test_mcp_focus_resource_and_universe_fno_focus(monkeypatch):
    from analysis.universe import resolve_universe
    from market.fyers_screener_funnel import ScreenerFocusSnapshot
    from web.mcp import MCPServer

    fake_snap = ScreenerFocusSnapshot(
        provenance="LIVE_FYERS_SCREENER_V3",
        as_of="2026-12-01 10:00:00 IST",
        bullish_count=5,
        bearish_count=4,
        intraday_movers=["INFY", "HDFCBANK"],
    )
    monkeypatch.setattr(
        "market.fyers_screener_funnel.get_fyers_screener_focus_snapshot",
        lambda **kwargs: fake_snap,
    )
    monkeypatch.setattr(
        "market.fyers_screener_funnel.get_fyers_focus_targets",
        lambda *args, **kwargs: ["INFY", "HDFCBANK"],
    )

    server = MCPServer()
    uris = {r["uri"] for r in server.get_resources_list()}
    assert "chanakya://fyers/focus" in uris
    res = server.read_resource("chanakya://fyers/focus")
    assert res["provenance"] == "LIVE_FYERS_SCREENER_V3"

    fno_focus, _desc = resolve_universe("fno_focus", max_stocks=10)
    assert fno_focus[:2] == ["INFY", "HDFCBANK"]


def test_screener_pacer_spaces_concurrent_bursts(monkeypatch):
    import concurrent.futures
    import brokers.fyers as bf

    sleeps: list[float] = []
    fake_now = [100.0]

    monkeypatch.setattr(bf, "_GLOBAL_SCREENER_NEXT_SLOT_MONO", 0.0)
    monkeypatch.setattr(bf.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(bf.time, "sleep", lambda sec: sleeps.append(round(float(sec), 6)))

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        waits = list(
            pool.map(
                lambda _: bf._pace_screener_call(is_mock_sdk=False, min_interval_sec=0.28),
                range(6),
            )
        )

    # First call takes 0.0 wait; remaining 5 burst calls are spaced 0.28s apart cleanly.
    assert sorted(round(w, 4) for w in waits) == [0.0, 0.28, 0.56, 0.84, 1.12, 1.4]
    assert len(sleeps) == 5


def test_get_screener_standard_retries_once_on_360_and_recovers(monkeypatch):
    import brokers.fyers as bf
    from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

    cb = get_fyers_circuit_breaker()
    cb.reset(CircuitPlane.SCREENERS)

    calls: list[dict] = []

    class _FakeRealSDK:
        def screeners_standard(self, payload: dict) -> dict:
            calls.append(dict(payload))
            if len(calls) == 1:
                return {
                    "s": "error",
                    "code": -360,
                    "message": "You've reached your API request limit.",
                }
            return {"s": "ok", "data": {"header": [], "body": [["INFY", 1.5]]}}

    api = bf.FyersAPI.__new__(bf.FyersAPI)
    api._screener_cache = {}
    api._screener_cache_lock = __import__("threading").Lock()
    monkeypatch.setattr(api, "_get_fyers", lambda: _FakeRealSDK())
    monkeypatch.setattr(bf._fyers_rate_limiter, "acquire", lambda **kwargs: True)
    monkeypatch.setattr(bf.time, "sleep", lambda sec: None)

    res = api.get_screener_standard(screener_id="top_gainers_1", universe="cs01")
    assert res["s"] == "ok"
    assert len(calls) == 2
    assert not cb.is_tripped(CircuitPlane.SCREENERS)


def test_headless_auth_429_does_not_burn_data_strikes_and_uses_long_backoff(monkeypatch):
    """Auth OTP 429 must apply >=300s backoff and never consume Fyers REST DATA 429 strikes."""
    import brokers.fyers as bf
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker
    from market.fyers_rate_gate import get_fyers_rate_gate

    cb = get_fyers_circuit_breaker()
    cb.reset()
    rg = get_fyers_rate_gate()
    strikes_before = rg.get_diagnostics()["daily_429_strikes_data"]
    bf._reset_auth_backoff()

    api = bf.FyersAPI.__new__(bf.FyersAPI)
    api._fy_id = "FY1234"
    api._totp_secret = "JBSWY3DPEHPK3PXP"
    api._pin = "1234"
    api._access_token = ""
    api._token_ts = 0.0
    api._profile = None
    api._fyers = None
    monkeypatch.setattr(api, "_load_token", lambda: False)
    monkeypatch.setattr(
        api,
        "_auto_login_totp",
        lambda: (_ for _ in ()).throw(RuntimeError("Fyers auto-login step 1 failed (HTTP 429)")),
    )

    try:
        try:
            api.complete_login()
        except RuntimeError:
            pass
        assert bf._get_auth_backoff_remaining() >= 295.0
        assert rg.get_diagnostics()["daily_429_strikes_data"] == strikes_before
        assert cb.is_tripped()
    finally:
        bf._reset_auth_backoff()
        cb.reset()


def test_secondary_chain_canonicalization_synthesizes_when_master_empty(monkeypatch):
    """When Fyers contract master is empty, Flattrade option rows still map to canonical Fyers symbols."""
    from brokers.base import OptionsContract
    from market.options import _canonicalize_secondary_chain

    monkeypatch.setattr("market.contract_selection.get_listed_contracts", lambda underlying: [])
    nifty_c = OptionsContract(
        symbol="NIFTY15DEC26C25750",
        underlying="NIFTY",
        expiry="2026-12-15",
        strike=25750.0,
        option_type="CE",
        last_price=195.0,
        oi=120000,
        oi_change=0,
        volume=50000,
        lot_size=65,
        exchange="NFO",
    )
    sensex_p = OptionsContract(
        symbol="SENSEX26D1783900PE",
        underlying="SENSEX",
        expiry="17-DEC-2026",
        strike=83900.0,
        option_type="PE",
        last_price=210.0,
        oi=85000,
        oi_change=0,
        volume=40000,
        lot_size=20,
        exchange="BFO",
    )
    _canonicalize_secondary_chain([nifty_c], "NIFTY")
    _canonicalize_secondary_chain([sensex_p], "SENSEX")
    assert nifty_c.symbol == "NSE:NIFTY26D1525750CE"
    assert nifty_c.expiry == "2026-12-15"
    assert sensex_p.symbol == "BSE:SENSEX26D1783900PE"
    assert sensex_p.expiry == "2026-12-17"
