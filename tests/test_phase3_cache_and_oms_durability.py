"""
tests/test_phase3_cache_and_oms_durability.py
────────────────────────────────────────────
Deterministic concurrency, re-entrancy, cache-immutability, and persistence
durability tests covering Phase 3 hardening fixes:

  - F-08: SingleFlightCache re-entrancy bypass, bounded waiter timeout,
          BaseException propagation, and SWR isolation from `force_refresh=True`;
          immutable OptionsContract cloning on live quote overlays;
          history follower timeout never poisons `_df_memory_cache` with empty_df;
          clear_* cache helpers wake stranded in-flight waiters.
  - F-09: Multi-threaded `atomic_write_json` and rotating `append_jsonl_record`
          stress safety on Windows; `OrderBook._persist()` fails visibly and rolls
          back in-memory state on disk failure.
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time

import pytest


class _AbortSignal(BaseException):
    pass


def test_phase3_f08_single_flight_reentrant_timeout_and_base_exception():
    """F-08: SingleFlightCache prevents self-deadlock, bounds waits, and propagates BaseException."""
    from market.single_flight_cache import SingleFlightCache

    cache = SingleFlightCache[int](soft_ttl=10.0, hard_ttl=20.0, flight_timeout=0.15, name="p3")

    # 1. Re-entrant same-thread call inside fetcher must NOT deadlock on evt.wait
    def _reentrant_fetcher():
        inner = cache.get_or_fetch_sync("reent_key", lambda: 77)
        return inner + 23

    assert cache.get_or_fetch_sync("reent_key", _reentrant_fetcher) == 100

    # 2. Follower bounds wait via flight_timeout -> raises TimeoutError instead of hanging
    entered = threading.Event()
    release = threading.Event()

    def _slow_leader():
        entered.set()
        release.wait(timeout=3.0)
        return 42

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_lead = pool.submit(cache.get_or_fetch_sync, "slow_key", _slow_leader)
        assert entered.wait(timeout=2.0)
        f_follow = pool.submit(cache.get_or_fetch_sync, "slow_key", lambda: 99)
        with pytest.raises(TimeoutError, match="Timed out"):
            f_follow.result(timeout=2.0)
        release.set()
        assert f_lead.result(timeout=2.0) == 42

    # 3. BaseException raised by leader wakes and propagates to waiting follower
    entered_be = threading.Event()
    release_be = threading.Event()

    def _abort_leader():
        entered_be.set()
        release_be.wait(timeout=3.0)
        raise _AbortSignal("cancelled")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_lead = pool.submit(cache.get_or_fetch_sync, "abort_key", _abort_leader)
        assert entered_be.wait(timeout=2.0)
        f_follow = pool.submit(cache.get_or_fetch_sync, "abort_key", lambda: 1)
        # Ensure follower entered wait on `_sync_flights`
        deadline = time.monotonic() + 2.0
        while cache.stats()["coalesced_waits"] < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        release_be.set()
        with pytest.raises(_AbortSignal):
            f_lead.result(timeout=2.0)
        with pytest.raises(_AbortSignal):
            f_follow.result(timeout=2.0)


def test_phase3_f08_single_flight_swr_does_not_block_force_refresh():
    """F-08: Background SWR stays separate from `_sync_flights` so force_refresh fetches fresh."""
    from market.single_flight_cache import SingleFlightCache

    cache = SingleFlightCache[int](soft_ttl=0.01, hard_ttl=60.0, flight_timeout=2.0, name="swr")
    cache.put("k1", 10)
    # Age entry past soft_ttl without blocking
    with cache._lock:
        cache._entries["k1"].created_at = time.time() - 5.0

    swr_started = threading.Event()
    swr_release = threading.Event()

    def _slow_swr():
        swr_started.set()
        swr_release.wait(timeout=3.0)
        return 20

    assert cache.get_or_fetch_sync("k1", _slow_swr) == 10
    assert swr_started.wait(timeout=2.0)

    # force_refresh must execute its own foreground fetch cleanly and return 30
    assert cache.get_or_fetch_sync("k1", lambda: 30, force_refresh=True) == 30
    swr_release.set()


def test_phase3_f08_options_overlay_clones_and_follower_timeout_no_reentry(monkeypatch):
    """F-08: Live quote overlay clones contracts; timed-out follower never enters leader body."""
    from brokers.base import OptionsContract, Quote
    from market import options as opts_mod
    from market.quotes import _QUOTE_CACHE, _quote_cache_lock

    opts_mod.clear_options_caches()
    base_contract = OptionsContract(
        symbol="NFO:NIFTY26DEC25000CE",
        underlying="NIFTY",
        strike=25000.0,
        option_type="CE",
        expiry="2026-12-31",
        last_price=100.0,
        oi=1000,
        oi_change=0,
        volume=500,
        iv=14.0,
    )
    opts_mod._store_in_chain_cache("NIFTY:2026-12-31", [base_contract])

    with _quote_cache_lock:
        _QUOTE_CACHE["NFO:NIFTY26DEC25000CE"] = (
            time.time(),
            Quote(symbol="NFO:NIFTY26DEC25000CE", last_price=128.5, volume=900, oi=2500),
        )

    out = opts_mod.get_options_chain("NIFTY", expiry="2026-12-31")
    assert len(out) == 1
    assert out[0].last_price == 128.5
    # Cached contract in _CHAIN_CACHE remains untouched
    with opts_mod._CHAIN_CACHE_LOCK:
        cached_ltp = opts_mod._CHAIN_CACHE["NIFTY:2026-12-31"][1][0].last_price
    assert cached_ltp == 100.0

    # Follower timing out on _IN_FLIGHT_CHAIN_EVENTS must return [] without calling broker
    opts_mod.clear_options_caches()
    fake_evt = threading.Event()
    monkeypatch.setattr(fake_evt, "wait", lambda timeout=None: False)
    with opts_mod._IN_FLIGHT_CHAIN_LOCK:
        opts_mod._IN_FLIGHT_CHAIN_EVENTS["BANKNIFTY:2026-12-31"] = (-1, fake_evt, [None])
    broker_called = {"n": 0}
    monkeypatch.setattr(
        opts_mod,
        "get_data_broker",
        lambda: broker_called.__setitem__("n", broker_called["n"] + 1) or None,
    )
    res = opts_mod.get_options_chain("BANKNIFTY", expiry="2026-12-31", bypass_cache=True)
    assert res == []
    assert broker_called["n"] == 0
    opts_mod.clear_options_caches()


def test_phase3_f08_history_follower_timeout_does_not_cache_empty_df(tmp_path, monkeypatch):
    """F-08: Follower timing out on in-flight history does NOT poison _df_memory_cache."""
    from market import history as hist_mod

    hist_mod.clear_df_memory_cache()
    monkeypatch.setattr("market.history._yfinance_fallback", lambda *a, **kw: [])
    monkeypatch.setattr("market.history.load_ohlcv_cache", lambda *a, **kw: ([], None))
    monkeypatch.setattr("brokers.session.get_data_broker_key", lambda: "fyers")

    fake_evt = threading.Event()
    monkeypatch.setattr(fake_evt, "wait", lambda timeout=None: False)
    flight_key = "fyers:ZTESTHYDR:NSE:5minute:None:None:5:None"
    with hist_mod._IN_FLIGHT_HISTORY_LOCK:
        hist_mod._IN_FLIGHT_HISTORY_EVENTS[flight_key] = (-1, fake_evt, [None, None])

    try:
        df = hist_mod.get_ohlcv("ZTESTHYDR", exchange="NSE", interval="5m", days=5, use_cache=True)
        assert df.empty
        with hist_mod._df_memory_cache_lock:
            keys = list(hist_mod._df_memory_cache.keys())
        assert not any("ZTESTHYDR" in k for k in keys), f"Timed-out empty_df cached: {keys}"
    finally:
        hist_mod.clear_df_memory_cache()


def test_phase3_f09_atomic_json_and_rotating_jsonl_multithread_stress(tmp_path):
    """F-09: Concurrent atomic_write_json and rotating append_jsonl_record stay valid."""
    from engine.storage.atomic_json import append_jsonl_record, atomic_read_json, atomic_write_json

    json_target = tmp_path / "stress_state.json"
    jsonl_target = tmp_path / "stress_events.jsonl"
    workers = 8
    barrier = threading.Barrier(workers)

    def _writer(tid: int):
        barrier.wait(timeout=5.0)
        for j in range(15):
            atomic_write_json(json_target, {"tid": tid, "seq": j}, compact=True, fsync=False)
            append_jsonl_record(
                jsonl_target,
                {"tid": tid, "seq": j, "payload": "X" * 32},
                max_bytes=400,
                max_backups=3,
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(_writer, i) for i in range(workers)]:
            f.result(timeout=15.0)

    final_state = atomic_read_json(json_target, expected_type=dict)
    assert isinstance(final_state, dict) and "tid" in final_state and "seq" in final_state

    # Verify active file + backups contain only well-formed JSON lines with zero truncation/interleaving
    parsed_lines = 0
    for candidate in sorted(tmp_path.glob("stress_events*.jsonl")):
        for line in candidate.read_text(encoding="utf-8").splitlines():
            if line.strip():
                obj = json.loads(line)
                assert "tid" in obj and "seq" in obj
                parsed_lines += 1
    assert parsed_lines > 0


def test_phase3_f09_orderbook_persist_failure_is_visible_and_atomic(tmp_path, monkeypatch):
    """F-09: OrderBook._persist raises visibly and rolls back in-memory mutations on disk error."""
    from engine.oms import OrderBook, OrderState

    book = OrderBook(data_dir=tmp_path)
    order = book.create(
        symbol="SBIN",
        exchange="NSE",
        side="BUY",
        order_type="LIMIT",
        quantity=10,
        price=800.0,
        actor="tester",
    )
    assert book.get(order.order_id).state == OrderState.DRAFT.value

    def _boom(*a, **kw):
        raise OSError("Simulated disk full")

    monkeypatch.setattr("engine.storage.atomic_json.atomic_write_json", _boom)

    # 1. Failed state transition must propagate error AND revert order state back to DRAFT
    with pytest.raises(RuntimeError, match="OMS persistence failed"):
        book.preview(order.order_id, actor="tester")
    reverted = book.get(order.order_id)
    assert reverted is not None
    assert reverted.state == OrderState.DRAFT.value
    assert len(reverted.events) == 1

    # 2. Failed create must not leave phantom order in _orders or _idempotency_index
    with pytest.raises(RuntimeError, match="OMS persistence failed"):
        book.create(
            symbol="INFY",
            exchange="NSE",
            side="BUY",
            order_type="MARKET",
            quantity=5,
            actor="tester",
            idempotency_key="IDEMP-FAIL-CREATE",
        )
    assert "IDEMP-FAIL-CREATE" not in book._idempotency_index
    assert len(book._orders) == 1
