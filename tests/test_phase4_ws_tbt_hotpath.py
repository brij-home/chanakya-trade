"""
tests/test_phase4_ws_tbt_hotpath.py
───────────────────────────────────
Deterministic concurrency, self-join, lock-safety, hot-path deduplication,
and HTTP pooling tests covering Phase 4 hardening fixes:

  - F-10: TbtSocketWorker releases arbiter slot on 429; FyersTbtManager never
          mutates/reads `_depth_cache` when `_depth_lock` is contended;
          BisectDepthBook snapshots stay atomic under concurrent `batch_update`;
          WebSocketManager.stop() / FyersOrderStreamManager.stop() skip
          self-join; WsSubscriptionManager invalid-symbol async persistence runs
          outside `self._lock`.
  - F-11: MarketMatrix weaves `"1h"` once and aliases `"60m"` cleanly; Telegram
          `_telegram_post()` reuses pooled client and records per-chat 429 retry_after.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time


def test_phase4_f10_tbt_429_slot_release_and_strict_depth_lock(monkeypatch):
    """F-10: TbtSocketWorker releases arbiter slot on 429; _purge_stale_depth_cache never fails open."""
    from market.fyers_tbt_manager import FyersTbtManager, TbtSocketWorker
    from market.fyers_ws_arbiter import get_fyers_ws_arbiter

    released: list[str] = []
    arbiter = get_fyers_ws_arbiter()
    monkeypatch.setattr(arbiter, "release_slot", lambda name: released.append(name))

    worker = TbtSocketWorker(
        worker_id=0,
        auth_token_getter=lambda: "tok",
        on_depth=lambda s, d: None,
        on_status=lambda wid, st: None,
    )
    worker._on_error("HTTP 429 Too Many Requests")
    assert worker.status == "DEGRADED_429"
    assert "TBT_0" in released

    # While _depth_lock is held by another thread, _purge_stale_depth_cache must skip cleanly
    mgr = FyersTbtManager()
    mgr._depth_cache["NIFTY"] = {"timestamp": 0.0}
    held = threading.Event()
    release_lock = threading.Event()

    def _hold():
        with mgr._depth_lock:
            held.set()
            release_lock.wait(timeout=3.0)

    t = threading.Thread(target=_hold, daemon=True)
    t.start()
    assert held.wait(timeout=2.0)
    try:
        mgr._purge_stale_depth_cache(["NIFTY"], time.time())
        # Must NOT have popped "NIFTY" unlocked while _depth_lock was held
        assert "NIFTY" in mgr._depth_cache
    finally:
        release_lock.set()
        t.join(timeout=2.0)


def test_phase4_f10_bisect_depth_book_atomic_under_concurrent_batch_update():
    """F-10: BisectDepthBook readers never see cleared/crossed mid-update state during batch_update."""
    from market.order_book import BisectDepthBook

    book = BisectDepthBook(max_depth=10)
    stop_flag = threading.Event()
    anomalies: list[str] = []

    band_a_bids = [{"price": 100.0 - i, "quantity": 10, "orders": 1} for i in range(5)]
    band_a_asks = [{"price": 101.0 + i, "quantity": 10, "orders": 1} for i in range(5)]
    band_b_bids = [{"price": 200.0 - i, "quantity": 20, "orders": 2} for i in range(5)]
    band_b_asks = [{"price": 201.0 + i, "quantity": 20, "orders": 2} for i in range(5)]

    book.batch_update(band_a_bids, band_a_asks)

    def _writer():
        for i in range(80):
            if i % 2 == 0:
                book.batch_update(band_a_bids, band_a_asks)
            else:
                book.batch_update(band_b_bids, band_b_asks)

    def _reader():
        while not stop_flag.is_set():
            with book._lock:
                bb = book.best_bid
                ba = book.best_ask
            sp = book.spread
            mp = book.mid_price
            if bb <= 0 or ba <= 0 or sp <= 0 or bb >= ba or mp <= 0:
                anomalies.append(f"torn: bb={bb} ba={ba} sp={sp} mp={mp}")
                break

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        readers = [pool.submit(_reader) for _ in range(4)]
        writer = pool.submit(_writer)
        writer.result(timeout=5.0)
        stop_flag.set()
        for r in readers:
            r.result(timeout=5.0)

    assert not anomalies


def test_phase4_f10_ws_stop_self_join_safe_and_sub_async_persist(tmp_path, monkeypatch):
    """F-10: WS & OrderStream stop() avoid self-join; async invalid-symbol purge writes outside _lock."""
    from market.fyers_order_stream import FyersOrderStreamManager
    from market.websocket import WebSocketManager
    from market import ws_subscription_manager
    from market.ws_subscription_manager import WsSubscriptionManager

    ws_mgr = WebSocketManager(lite_mode=True)
    ws_mgr._dispatch_thread = threading.current_thread()
    ws_mgr._depth_thread = threading.current_thread()
    ws_mgr._thread = threading.current_thread()
    ws_mgr.stop(timeout=0.1)  # Must not raise RuntimeError("cannot join current thread")

    os_mgr = FyersOrderStreamManager()
    os_mgr._thread = threading.current_thread()
    os_mgr._reconnect_thread = threading.current_thread()
    os_mgr.stop(timeout=0.1)  # Must not raise RuntimeError("cannot join current thread")

    sub_file = tmp_path / "phase4_sub.json"
    monkeypatch.setattr(
        ws_subscription_manager,
        "_WS_SYMBOL_BLACKLIST",
        set(ws_subscription_manager._WS_SYMBOL_BLACKLIST),
    )
    monkeypatch.setattr(ws_subscription_manager, "_get_cache_path", lambda: sub_file)

    mgr = WsSubscriptionManager(max_subscriptions=5000)
    bad_sym = "MCX:NATURALGAS26DECFUT"
    mgr.add_subscriptions(["NSE:TCS-EQ", bad_sym])
    assert bad_sym in mgr.get_all_desired_subscriptions()

    lock_held_during_write: list[bool] = []
    orig_save = mgr._save_to_disk
    wrote_done = threading.Event()

    def _spy_save(target_path=None):
        acq = mgr._lock.acquire(blocking=False)
        try:
            lock_held_during_write.append(not acq)
        finally:
            if acq:
                mgr._lock.release()
        try:
            return orig_save(target_path=target_path)
        finally:
            wrote_done.set()

    monkeypatch.setattr(mgr, "_save_to_disk", _spy_save)
    mgr.remove_invalid_symbols([bad_sym], async_persist=True)
    assert wrote_done.wait(timeout=3.0)
    assert lock_held_during_write == [False]
    assert bad_sym not in mgr.get_all_desired_subscriptions()


def test_phase4_f11_market_matrix_dedupes_1h_and_aliases_60m():
    """F-11: MarketMatrix weaves '1h' once and serves '60m' via canonical timeframe alias."""
    from engine.market_matrix import MarketMatrix, _TIMEFRAME_SECONDS

    assert "1h" in _TIMEFRAME_SECONDS
    assert "60m" not in _TIMEFRAME_SECONDS

    mm = MarketMatrix()
    now_ts = time.time()
    mm.on_tick({"symbol": "NSE:RELIANCE-EQ", "ltp": 1350.0, "volume": 100, "timestamp": now_ts})
    mm.on_tick(
        {"symbol": "NSE:RELIANCE-EQ", "ltp": 1355.0, "volume": 150, "timestamp": now_ts + 5.0}
    )

    assert ("RELIANCE", "1h") in mm.candle_weaver._active_bars
    assert ("RELIANCE", "60m") not in mm.candle_weaver._active_bars
    bars_1h = mm.candle_weaver.get_candles("RELIANCE", timeframe="1h")
    bars_60m = mm.candle_weaver.get_candles("RELIANCE", timeframe="60m")
    assert len(bars_1h) == 1
    assert bars_60m == bars_1h


def test_phase4_f11_telegram_pooled_client_and_shared_retry_after(monkeypatch):
    """F-11: _telegram_post reuses pooled httpx.Client and enforces per-chat 429 retry_after."""
    from bot import telegram_bot

    telegram_bot._TG_CHAT_RETRY_UNTIL.clear()

    post_calls: list[str] = []

    class _FakeResp:
        status_code = 429
        is_success = False
        text = "Too Many Requests"

        def json(self):
            return {"ok": False, "parameters": {"retry_after": 1}}

    class _FakeClient:
        is_closed = False

        def post(self, url, json=None, timeout=12.0):
            post_calls.append(url)
            return _FakeResp()

    fake_client = _FakeClient()
    monkeypatch.setattr(telegram_bot, "_get_telegram_http_client", lambda: fake_client)

    sleeps: list[float] = []
    monkeypatch.setattr(telegram_bot.time, "sleep", lambda sec: sleeps.append(sec))

    resp1 = telegram_bot._telegram_post(
        "https://api.telegram.org/botTEST/sendMessage",
        json={"chat_id": "CHAT-P4", "text": "hello"},
        timeout=5.0,
        chat_id="CHAT-P4",
    )
    assert resp1.status_code == 429
    assert telegram_bot._TG_CHAT_RETRY_UNTIL.get("CHAT-P4", 0.0) > time.monotonic()

    # Sibling send to the same chat observes active retry_after and sleeps before posting
    telegram_bot._telegram_post(
        "https://api.telegram.org/botTEST/sendMessage",
        json={"chat_id": "CHAT-P4", "text": "second"},
        timeout=5.0,
        chat_id="CHAT-P4",
    )
    assert len(post_calls) == 2
    assert sleeps and 0.0 < sleeps[0] <= 1.0
    telegram_bot._TG_CHAT_RETRY_UNTIL.clear()
