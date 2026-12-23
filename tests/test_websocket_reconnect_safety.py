import threading
import time
from unittest.mock import MagicMock, patch

from market.websocket import WebSocketManager
from market.fyers_tbt_manager import FyersTbtManager


def test_websocket_reconnect_single_flight():
    """Verify multiple rapid _on_close calls trigger at most one reconnect thread."""
    mgr = WebSocketManager()
    mgr._running = True
    mgr._access_token = "mock_token"

    with (
        patch.object(mgr, "_connect") as mock_connect,
        patch("market.calendar.is_market_open", return_value=True),
    ):
        # Fire _on_close rapidly 50 times
        for _ in range(50):
            mgr._on_close()

        # Exactly one reconnect thread should be running or active
        assert mgr._is_reconnecting is True
        assert mgr._reconnect_thread is not None
        assert mgr._reconnect_thread.is_alive()

        # Let the worker finish
        mgr._reconnect_thread.join(timeout=4.0)
        assert mgr._is_reconnecting is False
        assert mock_connect.call_count == 1


def test_websocket_token_refresh_single_flight():
    """Verify multiple rapid token expiry errors trigger at most one refresh thread."""
    mgr = WebSocketManager()

    mock_broker = MagicMock()
    mock_broker._access_token = "fresh_token_123"
    mock_broker._app_id = "app_123"

    with (
        patch("brokers.session.get_data_broker", return_value=mock_broker),
        patch.object(mgr, "start", side_effect=lambda **kw: time.sleep(0.2)) as mock_start,
    ):
        # Fire _on_error rapidly 20 times with token expired
        for _ in range(20):
            mgr._on_error({"code": -99, "message": "Token is expired"})

        assert mgr._refreshing_token is True
        assert mgr._token_refresh_thread is not None
        assert mgr._token_refresh_thread.is_alive()

        # Wait for thread to finish
        mgr._token_refresh_thread.join(timeout=3.0)
        assert mgr._refreshing_token is False
        assert mock_start.call_count == 1


def test_tbt_scout_promotion_no_thread_leak():
    """Verify promoting scouts updates _scout_ttl without spawning background threads."""
    threads_before = threading.active_count()

    tbt = FyersTbtManager()
    with (
        patch(
            "market.fyers_tbt_manager.resolve_tradable_tbt_symbol", return_value="NSE:RELIANCE-EQ"
        ),
        patch("market.fyers_tbt_manager.is_tbt_eligible_symbol", return_value=True),
        patch.object(tbt, "sync_subscriptions"),
    ):
        # Promote 25 scouts using both sample_symbol and promote_jit_scout
        for i in range(25):
            tbt.sample_symbol(f"STOCK{i}", duration_sec=60.0)
            tbt.promote_jit_scout(f"STOCK{i}", duration_sec=60.0)

        # No new OS threads should have been spawned
        threads_after = threading.active_count()
        assert threads_after == threads_before

        # All 25 should have their custom TTL recorded
        assert "NSE:RELIANCE-EQ" in tbt._scout_ttl
        assert tbt._scout_ttl["NSE:RELIANCE-EQ"] == 60.0


def test_websocket_dedupes_bloated_sdk_channel_and_frees_capacity_on_unsubscribe():
    """
    Regression test for FyersDataSocket -99 (5254 > 5000):
    When SDK `scrips_per_channel[11]` contains duplicate HSM tokens for fewer than 5000
    unique `symbol_token` entries, `subscribe()` must deduplicate against `symbol_token`
    instead of falsely capping new symbols to 0, skip symbols already in `symbol_token`,
    and `unsubscribe()` must reclaim capacity immediately.
    """
    mgr = WebSocketManager()
    mgr._connected = True

    class FakeFyersWs:
        def __init__(self):
            self.symbol_token = {f"101000{i}": f"NSE:EXTRA_{i}-EQ" for i in range(100)}
            # Simulate FyersDataSocket += duplicate bloat (e.g. 52x duplicated > 5000)
            self.scrips_per_channel = {11: list(self.symbol_token.keys()) * 53}
            self.scrips_count = {11: list(self.symbol_token.keys())[-10:]}
            self.sub_calls = []
            self.unsub_calls = []

        def subscribe(self, batch):
            self.sub_calls.append(list(batch))
            for idx, s in enumerate(batch):
                tok = f"202000{len(self.symbol_token) + idx}"
                self.symbol_token[tok] = s
                self.scrips_per_channel[11].append(tok)
            self.scrips_count[11] = [f"202000{i}" for i in range(len(batch))]

        def unsubscribe(self, batch):
            self.unsub_calls.append((list(batch), list(self.scrips_count[11])))

    fake_ws = FakeFyersWs()
    mgr._ws = fake_ws
    mgr._subscribed = {f"NSE:EXTRA_{i}-EQ" for i in range(50)}  # out-of-sync local set

    with patch("market.ws_subscription_manager.get_ws_subscription_manager") as mock_get_mgr:
        mock_get_mgr.return_value = MagicMock()
        # Subscribe 1 already-in-SDK symbol + 2 genuinely new symbols
        mgr.subscribe(
            ["NSE:EXTRA_75-EQ", "NSE:PERSIST_NEW1-EQ", "NSE:PERSIST_NEW2-EQ"],
            record_in_manager=False,
        )

    assert len(fake_ws.sub_calls) == 1
    assert fake_ws.sub_calls[0] == ["NSE:PERSIST_NEW1-EQ", "NSE:PERSIST_NEW2-EQ"]
    assert len(fake_ws.scrips_per_channel[11]) == 102
    assert "NSE:EXTRA_75-EQ" in mgr._subscribed
    assert "NSE:PERSIST_NEW1-EQ" in mgr._subscribed

    # Unsubscribe an earlier symbol (not in final batch) and ensure scrips_count was seeded
    mgr.unsubscribe(["NSE:EXTRA_0-EQ"])
    assert len(fake_ws.unsub_calls) == 1
    assert "1010000" in fake_ws.unsub_calls[0][1]
    assert "1010000" not in fake_ws.symbol_token
    assert "1010000" not in fake_ws.scrips_per_channel[11]
    assert "NSE:EXTRA_0-EQ" not in mgr._subscribed


def test_tbt_get_active_slots_status_does_not_stall_on_busy_lock():
    """HealthHub diagnostics must return fast cached snapshot instead of blocking 2.0s when _slots_lock is held."""
    tbt = FyersTbtManager()
    tbt._last_slots_status_cache = {"max_slots": 15, "active_total": 3, "cached": True}

    holder_ready = threading.Event()
    release_holder = threading.Event()

    def _hold_lock():
        with tbt._slots_lock:
            holder_ready.set()
            release_holder.wait(timeout=1.5)

    t = threading.Thread(target=_hold_lock, daemon=True)
    t.start()
    assert holder_ready.wait(timeout=1.0)
    try:
        t0 = time.perf_counter()
        status = tbt.get_active_slots_status()
        elapsed = time.perf_counter() - t0
        assert status["cached"] is True
        assert elapsed < 0.5
    finally:
        release_holder.set()
        t.join(timeout=2.0)


def test_index_setup_effective_dated_cutoff_transition():
    """Verify 15:05 IST pre-Dec-7 vs 15:20 IST post-Dec-7 non-expiry option cutoff via rule_schedule."""
    from datetime import date, datetime, time as dtime, timedelta
    from market.rule_schedule import expiry_weekday, intraday_squareoff_cutoff

    pre_dec7 = date(2026, 11, 25)
    post_dec7_non_exp = date(2026, 12, 9)  # Wednesday (neither NSE Tue nor BSE Thu expiry)
    assert expiry_weekday("NSE", post_dec7_non_exp) != post_dec7_non_exp.weekday()

    sq_pre = intraday_squareoff_cutoff(pre_dec7, is_derivative=True, expiring_index=False)
    sq_post = intraday_squareoff_cutoff(post_dec7_non_exp, is_derivative=True, expiring_index=False)
    assert (datetime.combine(pre_dec7, sq_pre) - timedelta(minutes=10)).time() == dtime(15, 5)
    assert (datetime.combine(post_dec7_non_exp, sq_post) - timedelta(minutes=10)).time() == dtime(
        15, 20
    )


def test_tbt_sdk_hardening_interruptible_ping_isolated_datastore_and_dedup_on_open(tmp_path):
    """
    Verify SDK hardening on FyersTbtSocket:
    1. Instances are NOT singletons and own separate DataStore.depth dicts.
    2. close_connection() wakes __ping() immediately (<0.4s) via _chanakya_ping_stop.
    3. on_open() skips duplicate switchChannel/subscribe when onopen() populated channels freshly.
    """
    import pytest
    import market.fyers_sdk_hardening  # noqa: F401

    tbt_ws = pytest.importorskip("fyers_apiv3.FyersWebsocket.tbt_ws")

    ws1 = tbt_ws.FyersTbtSocket(
        access_token="APP:TOK",
        write_to_file=False,
        log_path=str(tmp_path),
        on_depth_update=lambda *_a: None,
        on_error=lambda *_a: None,
        on_open=lambda *_a: None,
        on_close=lambda *_a: None,
    )
    ws2 = tbt_ws.FyersTbtSocket(
        access_token="APP:TOK",
        write_to_file=False,
        log_path=str(tmp_path),
        on_depth_update=lambda *_a: None,
        on_error=lambda *_a: None,
        on_open=lambda *_a: None,
        on_close=lambda *_a: None,
    )
    assert ws1 is not ws2
    assert ws1._datastore is not ws2._datastore
    assert ws1._datastore.depth is not ws2._datastore.depth

    # Fake connected websocket for __ping() loop and verify close_connection() wakes it rapidly
    class _FakeWsObj:
        def __init__(self):
            self.sock = type("_Sock", (), {"connected": True})()
            self.sent = []
            self.closed = False

        def send(self, msg):
            self.sent.append(msg)

        def close(self):
            self.closed = True
            self.sock.connected = False

    fake_ws_obj = _FakeWsObj()
    ws1._FyersTbtSocket__ws_object = fake_ws_obj
    ping_t = threading.Thread(target=ws1._FyersTbtSocket__ping, daemon=True)
    ws1.ping_thread = ping_t
    ping_t.start()
    # Wait briefly for first ping send
    deadline = time.monotonic() + 1.0
    while not fake_ws_obj.sent and time.monotonic() < deadline:
        time.sleep(0.01)
    assert fake_ws_obj.sent == ["ping"]

    t0 = time.monotonic()
    ws1.close_connection()
    elapsed = time.monotonic() - t0
    assert not ping_t.is_alive()
    assert elapsed < 0.6

    # Verify dedup on_open skips replay when onopen newly adds channel
    subs_calls = {"switch": [], "sub": []}

    class _FakeSubs:
        def __init__(self):
            self.chans = set()

        def getChannelInfo(self):
            return set(self.chans)

        def getSymbolsInfo(self, ch):
            return ["NSE:NIFTY26DECFUT"]

        def getModeInfo(self, ch):
            return "full"

    fake_subs = _FakeSubs()
    ws2._subsinfo = fake_subs
    ws2.switchChannel = lambda resume, pause: subs_calls["switch"].append((set(resume), set(pause)))
    ws2.subscribe = lambda syms, ch, mode: subs_calls["sub"].append((list(syms), ch, mode))
    ws2.onopen = lambda: fake_subs.chans.add(1)
    ws2.on_open()
    assert subs_calls["switch"] == []
    assert subs_calls["sub"] == []

    # Reconnect path: pre-existing channel before onopen should replay once if user_cb is None
    ws2.onopen = None
    ws2.on_open()
    assert len(subs_calls["switch"]) == 1
    assert subs_calls["switch"][0] == ({1}, set())
    assert len(subs_calls["sub"]) == 1


def test_tbt_passive_jit_anti_thrash_and_market_matrix_global_cooldown(monkeypatch):
    """
    Verify passive ATP_TEST_PROXIMITY promotions do not thrash live TBT sockets:
    - With live workers and full young scouts, promote_jit_scout(..., reason='ATP_TEST_PROXIMITY') returns False.
    - When promoted passively, a 5s passive cooldown blocks immediate cross-symbol thrash and schedules async sync.
    - Outside pytest/test bypass flags, MarketMatrix enforces an 8s global JIT promote gap across symbols.
    """
    import os
    from market.fyers_tbt_manager import MAX_SCOUT_SLOTS

    tbt = FyersTbtManager()
    tbt.reset_for_testing()
    dummy_worker = MagicMock()
    dummy_worker.connected = True
    tbt._workers = [dummy_worker]
    now = time.time()
    for i in range(MAX_SCOUT_SLOTS):
        tbt._scout[f"NSE:YOUNG{i}26DECFUT"] = now

    with (
        patch(
            "market.fyers_tbt_manager.resolve_tradable_tbt_symbol",
            return_value="NSE:RELIANCE26DECFUT",
        ),
        patch("market.fyers_tbt_manager.is_tbt_eligible_symbol", return_value=True),
        patch.object(tbt, "_schedule_async_sync") as mock_async_sync,
        patch.object(tbt, "sync_subscriptions") as mock_sync,
    ):
        assert (
            tbt.promote_jit_scout(
                "NSE:RELIANCE26DECFUT", duration_sec=60.0, reason="ATP_TEST_PROXIMITY"
            )
            is False
        )
        mock_sync.assert_not_called()
        mock_async_sync.assert_not_called()

        # Clear scouts: first passive promotion succeeds via async sync; immediate second is throttled (<5s)
        tbt._scout.clear()
        assert (
            tbt.promote_jit_scout(
                "NSE:RELIANCE26DECFUT", duration_sec=60.0, reason="ATP_TEST_PROXIMITY"
            )
            is True
        )
        assert mock_async_sync.call_count == 1
        mock_sync.assert_not_called()

    with (
        patch(
            "market.fyers_tbt_manager.resolve_tradable_tbt_symbol", return_value="NSE:INFY26DECFUT"
        ),
        patch("market.fyers_tbt_manager.is_tbt_eligible_symbol", return_value=True),
        patch.object(tbt, "_schedule_async_sync") as mock_async_sync2,
    ):
        assert (
            tbt.promote_jit_scout(
                "NSE:INFY26DECFUT", duration_sec=60.0, reason="ATP_TEST_PROXIMITY"
            )
            is False
        )
        mock_async_sync2.assert_not_called()

    # Verify MarketMatrix global cooldown when not in pytest test bypass
    from engine.market_matrix import MarketMatrix

    mm = MarketMatrix()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    assert os.environ.get("PYTEST_CURRENT_TEST") is None

    with patch("market.fyers_tbt_manager.promote_jit_tbt_scout") as mock_prom:
        mm.on_tick({"symbol": "NSE:RELIANCE-EQ", "ltp": 2500.0, "atp": 2500.0, "volume": 100})
        mm.on_tick({"symbol": "NSE:INFY-EQ", "ltp": 1500.0, "atp": 1500.0, "volume": 100})
        assert mock_prom.call_count == 1


def test_tbt_get_active_slots_status_releases_slots_lock_before_depth_lock():
    """
    Verify get_active_slots_status() does not hold _slots_lock while waiting on _depth_lock,
    keeping HealthHub diagnostics lock-free even when depth stream updates contend.
    """
    tbt = FyersTbtManager()
    tbt.reset_for_testing()
    tbt._subscribed.add("NSE:NIFTY26DECFUT")
    tbt._core_grid.append("NSE:NIFTY26DECFUT")

    depth_held = threading.Event()
    release_depth = threading.Event()
    slots_free_during_depth_wait = {"ok": False}

    def _hold_depth():
        with tbt._depth_lock:
            depth_held.set()
            # Probe _slots_lock while holding _depth_lock after get_active_slots_status enters _depth_lock
            release_depth.wait(timeout=1.0)

    def _probe_slots():
        assert depth_held.wait(timeout=1.0)
        time.sleep(0.05)
        acq = tbt._slots_lock.acquire(timeout=0.05)
        slots_free_during_depth_wait["ok"] = acq
        if acq:
            tbt._slots_lock.release()
        release_depth.set()

    td = threading.Thread(target=_hold_depth, daemon=True)
    tp = threading.Thread(target=_probe_slots, daemon=True)
    td.start()
    tp.start()
    try:
        res = tbt.get_active_slots_status()
        assert res["active_total"] == 1
        assert slots_free_during_depth_wait["ok"] is True
    finally:
        release_depth.set()
        td.join(timeout=1.0)
        tp.join(timeout=1.0)


def test_tbt_handle_depth_update_uses_nonblocking_tick_warehouse_async(monkeypatch):
    """
    RCA regression test: _handle_depth_update runs on the TBT WebSocket recv thread and MUST use
    record_tick_async() rather than synchronous record_tick(), so Parquet flush()/fsync never
    stalls TBT packet ingestion.
    """
    tbt = FyersTbtManager()
    tbt.reset_for_testing()
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    mock_wh = MagicMock()
    depth_obj = MagicMock()
    depth_obj.bidprice = [25800.0]
    depth_obj.askprice = [25801.0]
    depth_obj.bidqty = [500]
    depth_obj.askqty = [400]
    depth_obj.bidordn = [3]
    depth_obj.askordn = [2]
    depth_obj.tbq = 500
    depth_obj.tsq = 400
    depth_obj.ltp = 25800.5
    depth_obj.volume = 0

    with (
        patch("engine.tick_warehouse.get_tick_warehouse", return_value=mock_wh),
        patch("market.order_book.get_depth_book", return_value=MagicMock()),
    ):
        tbt._handle_depth_update("NSE:NIFTY26DECFUT", depth_obj)

    mock_wh.record_tick.assert_not_called()
    assert mock_wh.record_tick_async.call_count == 1


def test_tbt_worker_sync_does_not_mark_subscribed_when_wire_subscribe_fails():
    """Verify TbtSocketWorker.sync() leaves _channel_symbols/subscribed clean if ws.subscribe() throws."""
    from market.fyers_tbt_manager import TbtSocketWorker

    w = TbtSocketWorker(0, lambda: "APP:TOK", lambda *a: None, lambda *a: None)
    w.connected = True
    w.desired = ["NSE:NIFTY26DECFUT"]
    fake_ws = MagicMock()
    fake_ws.subscribe.side_effect = RuntimeError("socket closed")
    w.ws = fake_ws

    w.sync()

    assert w.subscribed == set()
    assert w._channel_symbols.get("1") == set()


def test_tbt_strict_whitelist_rejects_currency_usdinr_and_blacklisted_symbols():
    """
    Verify Versova TBT strict whitelist/blacklist gate:
    - Rejects NSE:USDINR26DECFUT, USDINR, CDS:USDINR, EURINR, NSE:NIFTY50-INDEX, BSE, MCX,
      NSE_CD master rows (fyToken '1012*'), _WS_SYMBOL_BLACKLIST, and runtime blacklisted symbols.
    - Admits whitelisted NSE CM & NFO symbols (e.g. NSE:NIFTY26DECFUT, NSE:MCX26DECFUT, NSE:RELIANCE-EQ).
    - Blocks admission across subscribe(), sample_symbol(), promote_jit_scout(), and compute_desired_subscriptions()
      in both EQUITY_NFO and COMMODITY_CDS sessions.
    - Auto-blacklists symbols rejected by Fyers Versova server error (-300 / Invalid symbol).
    """
    from market.fyers_tbt_manager import (
        TbtSocketWorker,
        blacklist_tbt_symbol,
        is_tbt_blacklisted,
        is_tbt_eligible_symbol,
        resolve_tradable_tbt_symbol,
    )

    tbt = FyersTbtManager()
    tbt.reset_for_testing()

    with patch("market.symbol_master.get_symbol_info", return_value=None):
        # Unsupported / Currency / Blacklisted inputs
        for bad in (
            "NSE:USDINR26DECFUT",
            "NSE:EURINR26DECFUT",
            "NSE:GBPINR26DECFUT",
            "NSE:JPYINR26DECFUT",
            "CDS:USDINR26DECFUT",
            "BSE:SENSEX26DECFUT",
            "MCX:CRUDEOIL26DECFUT",
            "NSE:NIFTY50-INDEX",
            "NSE:NIFTYFPI-INDEX",
            "NSE:SENSEX-EQ",
        ):
            assert is_tbt_eligible_symbol(bad) is False, f"{bad} should not be TBT eligible"

        for raw_bad in (
            "USDINR",
            "CDS:USDINR",
            "NSE:USDINR26DECFUT",
            "EURINR",
            "NSE:NIFTYFPI-INDEX",
        ):
            assert resolve_tradable_tbt_symbol(raw_bad) == "", f"{raw_bad} should resolve empty"

        # Whitelisted NSE NFO / CM symbols pass (including Multi Commodity Exchange equity future NSE:MCX26DECFUT)
        assert is_tbt_eligible_symbol("NSE:NIFTY26DECFUT") is True
        assert is_tbt_eligible_symbol("NSE:MCX26DECFUT") is True
        assert is_tbt_eligible_symbol("NSE:RELIANCE-EQ") is True

    # Master fyToken segment check: 1012* (NSE_CD) rejected even for non-hardcoded symbol, 1011* (NSE_FO) allowed
    with patch(
        "market.symbol_master.get_symbol_info",
        side_effect=lambda s: (
            {"fyToken": "10122612291255"} if "CUSTOMCURR" in s else {"fyToken": "101126122958875"}
        ),
    ):
        assert is_tbt_eligible_symbol("NSE:CUSTOMCURR26DECFUT") is False
        assert is_tbt_eligible_symbol("NSE:NIFTY26DECFUT") is True

    # Admission methods must drop USDINR / blacklisted across both EQUITY_NFO and COMMODITY_CDS
    for sess in ("EQUITY_NFO", "COMMODITY_CDS"):
        tbt._current_session = sess
        assert tbt.sample_symbol("NSE:USDINR26DECFUT") is False
        assert tbt.sample_symbol("USDINR") is False
        assert tbt.promote_jit_scout("NSE:USDINR26DECFUT", reason="ATP_TEST_PROXIMITY") is False
        tbt.subscribe(["NSE:USDINR26DECFUT", "USDINR", "NSE:NIFTYFPI-INDEX"])
        assert "NSE:USDINR26DECFUT" not in tbt._scout
        assert "NSE:NIFTYFPI-INDEX" not in tbt._scout

    # Even if forced directly into _scout or _todays_expiry, compute_desired_subscriptions excludes them
    with tbt._slots_lock:
        tbt._todays_expiry.append("NSE:USDINR26DECFUT")
        tbt._scout["NSE:USDINR26DECFUT"] = time.time()
    desired = tbt.compute_desired_subscriptions(fill_sector_leaders=False)
    assert "NSE:USDINR26DECFUT" not in desired

    # Runtime server error auto-blacklist
    w = TbtSocketWorker(0, lambda: "APP:TOK", lambda *a: None, lambda *a: None)
    w.subscribed = {"NSE:BADSYM26DECFUT"}
    w.desired = ["NSE:BADSYM26DECFUT"]
    w._channel_symbols["1"] = {"NSE:BADSYM26DECFUT"}
    w._on_server_error("Error -300: Invalid symbol NSE:BADSYM26DECFUT")
    assert is_tbt_blacklisted("NSE:BADSYM26DECFUT") is True
    assert is_tbt_eligible_symbol("NSE:BADSYM26DECFUT") is False
    assert "NSE:BADSYM26DECFUT" not in w.subscribed

    # Explicit blacklist helper works cleanly too
    blacklist_tbt_symbol("NSE:ILLIQUID26DECFUT", reason="MANUAL_TEST")
    assert is_tbt_eligible_symbol("NSE:ILLIQUID26DECFUT") is False
    tbt.reset_for_testing()


def test_ws_dispatch_worker_burst_coalescing_preserves_delta_volume_and_clears_head_ts():
    """
    Verify WsTickDispatcher coalesces stacked duplicate symbol ticks above 256-item backlog,
    sums delta_volume into the latest tick, and clears _dispatch_head_ts once drained.
    """
    from market.websocket import Tick, WebSocketManager

    mgr = WebSocketManager()
    delivered = []
    mgr._callbacks.append(lambda t: delivered.append((t.symbol, t.ltp, t.delta_volume)))

    # Enqueue 300 ticks across 3 symbols cleanly before starting worker
    for i in range(300):
        sym = f"NSE:SYM{i % 3}-EQ"
        t = Tick(symbol=sym, ltp=100.0 + i, timestamp=time.time(), delta_volume=2)
        mgr._dispatch_queue.put_nowait((time.monotonic() - 1.0, t))

    mgr._running = True
    with (
        patch("engine.market_matrix.get_market_matrix", return_value=MagicMock()),
        patch("engine.tick_warehouse.get_tick_warehouse", return_value=MagicMock()),
    ):
        t_worker = threading.Thread(target=mgr._run_dispatch_worker, daemon=True)
        t_worker.start()
        deadline = time.monotonic() + 3.0
        while not mgr._dispatch_queue.empty() and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.05)
        mgr._running = False
        mgr._dispatch_queue.put_nowait(None)
        t_worker.join(timeout=2.0)

    assert mgr._dispatch_queue.empty()
    assert mgr._dispatch_head_ts is None
    # Total delta_volume across all delivered ticks equals 300 * 2 = 600
    assert sum(dv for _, _, dv in delivered) == 600
    # Burst coalescing reduced 300 queued frames significantly
    assert len(delivered) < 300


def test_ws_watchdog_reconnects_when_disconnected_during_active_or_preopen_market():
    """
    If a pre-market disconnect paused reconnect while off-market, _check_connection_health()
    must schedule a reconnect once any market or pre-open window becomes active.
    """
    from market.websocket import WebSocketManager

    mgr = WebSocketManager()
    mgr._running = True
    mgr._access_token = "APP:TOKEN"
    mgr._connected = False
    mgr._is_reconnecting = False

    with (
        patch.object(mgr, "_is_any_market_or_preopen_active", return_value=True),
        patch.object(mgr, "_schedule_proactive_reconnect") as mock_sched,
    ):
        healthy = mgr._check_connection_health()
        assert healthy is False
        mock_sched.assert_called_once_with(delay_sec=1.0)

    # Off-market: should remain paused without scheduling reconnect
    with (
        patch.object(mgr, "_is_any_market_or_preopen_active", return_value=False),
        patch.object(mgr, "_schedule_proactive_reconnect") as mock_sched,
    ):
        healthy = mgr._check_connection_health()
        assert healthy is True
        mock_sched.assert_not_called()


def test_ws_watchdog_skips_zombie_check_during_preopen_when_subscribed_exchange_closed():
    """
    RCA Verification: During 08:55-09:15 IST pre-open (or evening MCX with NSE-only subs),
    a connected socket with 0 packets must NOT be killed every 15s as a false zombie.
    """
    from market.websocket import WebSocketManager

    mgr = WebSocketManager()
    mgr._running = True
    mgr._access_token = "APP:TOKEN"
    mgr._connected = True
    mgr._is_reconnecting = False
    mgr._last_packet_at = time.time() - 45.0
    mgr._subscribed = {"NSE:NIFTY50-INDEX", "NFO:NIFTY26DECFUT", "BSE:SENSEX-INDEX"}

    def _fake_market_open(exch="NSE", **_kw):
        # Simulate 09:02 IST: MCX open, NSE/BSE not yet streaming continuous ticks
        return exch == "MCX"

    with (
        patch("market.calendar.is_market_open", side_effect=_fake_market_open),
        patch.object(mgr, "_is_any_market_or_preopen_active", return_value=True),
        patch.object(mgr, "_schedule_proactive_reconnect") as mock_sched,
    ):
        healthy = mgr._check_connection_health()
        assert healthy is True
        assert mgr._connected is True
        mock_sched.assert_not_called()

    # Once NSE continuous market opens (past transition grace window), 45s silence DOES trigger zombie reconnect
    mgr._last_streaming_inactive_at = 0.0
    with (
        patch("market.calendar.is_market_open", return_value=True),
        patch.object(mgr, "_is_any_market_or_preopen_active", return_value=True),
        patch.object(mgr, "_schedule_proactive_reconnect") as mock_sched,
    ):
        healthy = mgr._check_connection_health()
        assert healthy is False
        mock_sched.assert_called_once_with(delay_sec=1.0)
