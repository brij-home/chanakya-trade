"""
tests/test_universe_depth_radar.py
──────────────────────────────────
Unit tests for Institutional L2 Universe Depth Radar & decision intelligence.
"""

import pytest

from market.universe_depth_radar import (
    get_universe_depth_radar,
    _build_l2_decision_intel,
)


def test_build_l2_decision_intel_scenarios():
    # 1. Resting Bid Wall
    bid_wall = _build_l2_decision_intel(
        symbol="RELIANCE",
        ltp=2950.0,
        obi=0.45,
        spread_bps=1.2,
        micro_skew_bps=2.1,
        has_resting_wall=True,
        wall_side="BID",
        wall_price=2940.0,
        wall_ratio=3.5,
        iceberg_detected=False,
        iceberg_side=None,
    )
    assert bid_wall["bias"] == "BULLISH"
    assert "DEMAND FLOOR" in bid_wall["badge"]
    assert "FAVOR CALLS / LONGS" in bid_wall["decision"]

    # 2. Resting Ask Wall
    ask_wall = _build_l2_decision_intel(
        symbol="INFY",
        ltp=1850.0,
        obi=-0.50,
        spread_bps=1.5,
        micro_skew_bps=-3.0,
        has_resting_wall=True,
        wall_side="ASK",
        wall_price=1860.0,
        wall_ratio=4.0,
        iceberg_detected=False,
        iceberg_side=None,
    )
    assert ask_wall["bias"] == "BEARISH"
    assert "SUPPLY CEILING" in ask_wall["badge"]
    assert "FAVOR PUTS / SHORTS" in ask_wall["decision"]

    # 3. Iceberg Buy
    iceberg = _build_l2_decision_intel(
        symbol="HDFCBANK",
        ltp=1680.0,
        obi=0.20,
        spread_bps=1.0,
        micro_skew_bps=1.0,
        has_resting_wall=False,
        wall_side=None,
        wall_price=None,
        wall_ratio=1.0,
        iceberg_detected=True,
        iceberg_side="BUY",
    )
    assert iceberg["bias"] == "BULLISH"
    assert "STEALTH BUY" in iceberg["badge"]

    # 4. Spread Shock
    spread_shock = _build_l2_decision_intel(
        symbol="MIDCPNIFTY",
        ltp=12500.0,
        obi=0.05,
        spread_bps=8.5,
        micro_skew_bps=0.2,
        has_resting_wall=False,
        wall_side=None,
        wall_price=None,
        wall_ratio=1.0,
        iceberg_detected=False,
        iceberg_side=None,
    )
    assert spread_shock["bias"] == "CAUTION"
    assert "SPREAD FRICTION" in spread_shock["badge"]
    assert "AVOID MARKET ORDERS" in spread_shock["decision"]

    # 5. Balanced Auction
    balanced = _build_l2_decision_intel(
        symbol="TCS",
        ltp=4100.0,
        obi=0.02,
        spread_bps=1.1,
        micro_skew_bps=0.1,
        has_resting_wall=False,
        wall_side=None,
        wall_price=None,
        wall_ratio=1.0,
        iceberg_detected=False,
        iceberg_side=None,
    )
    assert balanced["bias"] == "NEUTRAL"
    assert "BALANCED AUCTION" in balanced["badge"]


def test_get_universe_depth_radar_structure():
    rows = get_universe_depth_radar(segment="INDICES", limit=10)
    assert isinstance(rows, list)
    assert len(rows) > 0

    first = rows[0]
    required_keys = [
        "symbol",
        "segment",
        "ltp",
        "spread",
        "spread_bps",
        "spread_status",
        "total_bid_qty",
        "total_ask_qty",
        "bid_notional_cr",
        "ask_notional_cr",
        "obi",
        "obi_pct",
        "micro_price",
        "micro_skew_bps",
        "decision_intel",
        "bids",
        "asks",
        "provenance",
    ]
    for k in required_keys:
        assert k in first, f"Missing key: {k}"

    assert first["decision_intel"]["bias"] in ("BULLISH", "BEARISH", "CAUTION", "NEUTRAL")


def test_api_depth_radar_endpoint():
    from fastapi.testclient import TestClient
    from web.api import app

    client = TestClient(app)
    res = client.get("/api/market/depth-radar?segment=INDICES&limit=5")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert "discovery_profile" in data
    assert "fno_only" in data
    assert "data" in data
    assert isinstance(data["data"], list)
    assert len(data["data"]) > 0


def test_screener_focus_snapshot_bucket_filter_and_total_count():
    """ScreenerFocusSnapshot.to_dict exposes total_candidates and supports bucket filtering."""
    from market.fyers_screener_funnel import ScreenerFocusCandidate, ScreenerFocusSnapshot

    snap = ScreenerFocusSnapshot(
        provenance="TEST_MOCK",
        intraday_movers=["RELIANCE"],
        coiling_near_pivot=["TCS"],
        candidates={
            "RELIANCE": ScreenerFocusCandidate(symbol="RELIANCE", score=25.0, direction="BULLISH"),
            "TCS": ScreenerFocusCandidate(symbol="TCS", score=12.0, direction="NEUTRAL"),
        },
    )
    all_payload = snap.to_dict(top_candidates=120)
    assert all_payload["total_candidates"] == 2
    assert [c["symbol"] for c in all_payload["top_candidates"]] == ["RELIANCE", "TCS"]

    coil_payload = snap.to_dict(top_candidates=120, bucket="coiling_near_pivot")
    assert [c["symbol"] for c in coil_payload["top_candidates"]] == ["TCS"]


def test_l2_l3_wall_correlation_and_trap_avoidance():
    """
    Verifies that L2/L3 wall correlation eliminates false signals:
    1. Bid wall + negative OBI is classified as FRAGILE BID WALL / TRAP, not DEMAND FLOOR.
    2. Bid wall + L3 TBT spoof is classified as BULL TRAP / RUGPULL RISK.
    3. Ask wall + L3 TBT spoof is classified as BEAR TRAP / SHORT SQUEEZE.
    4. Ask wall + positive OBI is classified as FRAGILE ASK WALL / SQUEEZE.
    """
    # 1. Bid wall with negative OBI (-27% like MIDCPNIFTY) -> Fragile Bid Wall
    fragile_bid = _build_l2_decision_intel(
        symbol="NSE:MIDCPNIFTY26OCTFUT",
        ltp=13287.0,
        obi=-0.27,
        spread_bps=5.3,
        micro_skew_bps=2.0,
        has_resting_wall=True,
        wall_side="BID",
        wall_price=13287.0,
        wall_ratio=3.8,
        iceberg_detected=False,
        iceberg_side=None,
    )
    assert fragile_bid["bias"] == "CAUTION_BEAR"
    assert "FRAGILE BID WALL" in fragile_bid["badge"]
    assert "AVOID CALLS" in fragile_bid["decision"]

    # 2. Bid wall with active L3 TBT Spoof (Fake Bids Pulled like NIFTY) -> Bull Trap
    tbt_spoof_bid = {
        "status": "LIVE_STREAM_TBT_50",
        "obi_50": -0.42,
        "fleeing_bid_wall_detected": True,
        "recent_fleeing_event": {"price": 22740.0, "qty": 4500},
    }
    bull_trap = _build_l2_decision_intel(
        symbol="NSE:NIFTY26OCTFUT",
        ltp=22744.8,
        obi=-0.42,
        spread_bps=6.2,
        micro_skew_bps=2.1,
        has_resting_wall=True,
        wall_side="BID",
        wall_price=22744.7,
        wall_ratio=3.5,
        iceberg_detected=False,
        iceberg_side=None,
        tbt_depth=tbt_spoof_bid,
    )
    assert bull_trap["bias"] == "CAUTION_BEAR"
    assert "BULL TRAP / RUGPULL RISK" in bull_trap["badge"]
    assert "Fake Bids Pulled" in bull_trap["headline"]
    assert "DO NOT CHASE LONGS" in bull_trap["decision"]

    # 3. Ask wall with active L3 TBT Spoof (Fake Asks Pulled) -> Short Squeeze
    tbt_spoof_ask = {
        "status": "LIVE_STREAM_TBT_50",
        "obi_50": 0.35,
        "fleeing_ask_wall_detected": True,
        "recent_fleeing_event": {"price": 22850.0, "qty": 3800},
    }
    bear_trap = _build_l2_decision_intel(
        symbol="NSE:NIFTY26OCTFUT",
        ltp=22840.0,
        obi=0.35,
        spread_bps=4.0,
        micro_skew_bps=-1.0,
        has_resting_wall=True,
        wall_side="ASK",
        wall_price=22850.0,
        wall_ratio=3.0,
        iceberg_detected=False,
        iceberg_side=None,
        tbt_depth=tbt_spoof_ask,
    )
    assert bear_trap["bias"] == "BULLISH"
    assert "BEAR TRAP / SHORT SQUEEZE" in bear_trap["badge"]
    assert "Fake Asks Pulled" in bear_trap["headline"]

    # 4. Ask wall with positive OBI (+25%) -> Fragile Ask Wall
    fragile_ask = _build_l2_decision_intel(
        symbol="NSE:BANKNIFTY26OCTFUT",
        ltp=55000.0,
        obi=0.25,
        spread_bps=2.0,
        micro_skew_bps=-1.0,
        has_resting_wall=True,
        wall_side="ASK",
        wall_price=55020.0,
        wall_ratio=3.2,
        iceberg_detected=False,
        iceberg_side=None,
    )
    assert fragile_ask["bias"] == "BULLISH"
    assert "FRAGILE ASK WALL" in fragile_ask["badge"]
    assert "DO NOT SHORT" in fragile_ask["decision"]


def test_fno_stocks_resolution_and_radar_depth():
    """Verify that F&O stocks resolve to valid near-month derivatives and return structured depth."""
    from market.universe_depth_radar import _get_active_fno_stock_symbols, get_universe_depth_radar
    from market.fyers_tbt_manager import resolve_stock_future

    # 1. Canonical F&O Stock Future resolution
    symbols = _get_active_fno_stock_symbols()
    assert len(symbols) >= 25
    assert any("RELIANCE" in s and s.endswith("FUT") for s in symbols)
    assert any("HDFCBANK" in s and s.endswith("FUT") for s in symbols)
    assert any("TMPV" in s and s.endswith("FUT") for s in symbols)

    # 2. Corporate demerger mapping
    assert resolve_stock_future("TATAMOTORS").startswith("NSE:TMPV")

    # 3. Depth radar query on STOCKS segment
    rows = get_universe_depth_radar(segment="STOCKS", limit=5, allow_rest_fallback=False)
    assert len(rows) > 0
    first = rows[0]
    assert first["segment"] == "STOCK_FNO"
    assert first["symbol"].startswith("NSE:")
    assert "FUT" in first["symbol"] or "-EQ" in first["symbol"]
    assert "decision_intel" in first
    assert "badge" in first["decision_intel"]


def test_fno_stock_futures_tbt_slot_allocation_and_cached_depth(monkeypatch):
    """Verify that FyersTbtManager allocates available slots up to 15 to liquid F&O stock futures during open market."""
    monkeypatch.setattr("market.calendar.is_market_open", lambda exch="NSE", ref_dt=None: True)
    monkeypatch.setattr("market.fyers_tbt_manager.get_market_session", lambda: "EQUITY_NFO")

    from market.fyers_tbt_manager import FyersTbtManager
    from market.order_book import get_depth_book, analyze_symbol_order_book

    tbt = FyersTbtManager()
    tbt.reset_for_testing()
    tbt.refresh_grid("EQUITY_NFO")
    # Query Depth Radar for STOCKS to dynamically subscribe top F&O stocks to TBT scout pool
    from market.universe_depth_radar import get_universe_depth_radar, clear_radar_cache

    clear_radar_cache()
    get_universe_depth_radar(segment="STOCKS", limit=15, allow_rest_fallback=False)
    desired = tbt.compute_desired_subscriptions()

    # Verify that desired slots are populated up to 15 with index + stock futures
    assert len(desired) == 15
    assert desired[0].startswith("NSE:") and "NIFTY" in desired[0]
    assert any("RELIANCE" in s for s in desired)
    assert any("HDFCBANK" in s for s in desired)
    assert any("ICICIBANK" in s for s in desired)

    # Seed depth book for RELIANCE future to simulate live streaming L2
    rel_fut = [s for s in desired if "RELIANCE" in s][0]
    clean_rel = rel_fut.replace("NSE:", "")
    book = get_depth_book(clean_rel)
    book.batch_update(
        [
            {"price": 1205.0, "quantity": 1000, "orders": 5},
            {"price": 1204.5, "quantity": 500, "orders": 2},
        ],
        [
            {"price": 1205.5, "quantity": 800, "orders": 4},
            {"price": 1206.0, "quantity": 600, "orders": 3},
        ],
    )

    snap = analyze_symbol_order_book(rel_fut, allow_rest_fallback=False)
    assert snap.total_bid_qty > 0
    assert snap.total_ask_qty > 0
    assert snap.spread > 0
    assert len(snap.bids) > 0
    assert len(snap.asks) > 0
    assert snap.provenance == "LIVE_STREAM_L2"


def test_evening_session_tbt_standby_and_radar_mcx_prioritization(monkeypatch):
    """Verify that during evening session (15:30-23:30 IST):
    1. TBT enters STANDBY_EOD with zero closed daytime dynamic subscriptions.
    2. Depth Radar with segment=ALL prioritizes active MCX Commodities and CDS Currencies.
    3. Closed daytime stocks return is_market_open=False and EOD_SETTLEMENT provenance.
    """
    monkeypatch.setattr(
        "market.calendar.is_market_open",
        lambda exch="NSE", ref_dt=None: False if exch in ("NSE", "NFO") else True,
    )
    monkeypatch.setattr("market.fyers_tbt_manager.get_market_session", lambda: "COMMODITY_CDS")

    from market.fyers_tbt_manager import FyersTbtManager
    from market.universe_depth_radar import get_universe_depth_radar

    tbt = FyersTbtManager()
    tbt.switch_session("COMMODITY_CDS")
    status = tbt.get_active_slots_status()

    # 1. TBT enters Standby EOD
    assert status["session_state"] == "STANDBY_EOD"
    assert "15:30 IST" in status["session_note"]
    assert len(status["scout"]) == 0
    assert len(status["in_flight"]) == 0

    # 2. Depth Radar with segment=ALL contains MCX and CDS
    rows_all = get_universe_depth_radar(segment="ALL", limit=20, allow_rest_fallback=False)
    symbols_all = [r["symbol"] for r in rows_all]
    assert any("MCX:" in s or "CRUDEOIL" in s or "GOLD" in s for s in symbols_all)
    assert any("CDS:" in s or "USDINR" in s for s in symbols_all)

    # 3. Explicit query on STOCKS segment returns EOD settlement
    rows_stocks = get_universe_depth_radar(segment="STOCKS", limit=5, allow_rest_fallback=False)
    assert len(rows_stocks) > 0
    for r in rows_stocks:
        assert r["is_market_open"] is False
        assert r["provenance"] == "EOD_SETTLEMENT"


def test_depth_radar_non_blocking_screener_and_async_tbt_sync(monkeypatch):
    """Verify cold screener caches and connected TBT worker syncs never block /api/market/depth-radar."""
    import time
    from market import fyers_screener_funnel as sf
    from market import universe_depth_radar as udr
    from market.fyers_tbt_manager import FyersTbtManager

    sf.clear_screener_funnel_cache()
    udr.clear_radar_cache()
    with udr._ACTIVE_FNO_SYMBOLS_LOCK:
        udr._ACTIVE_FNO_SYMBOLS_CACHE = (0.0, [])

    def _slow_compute(*_args, **_kwargs):
        raise AssertionError("Blocking _compute_snapshot must not run on non-blocking radar path")

    monkeypatch.setattr(sf, "_compute_snapshot", _slow_compute)
    monkeypatch.setattr("market.calendar.is_market_open", lambda exch="NSE", ref_dt=None: True)
    monkeypatch.setattr("market.fyers_tbt_manager.get_market_session", lambda: "EQUITY_NFO")

    tbt = FyersTbtManager()
    tbt.reset_for_testing()
    tbt.refresh_grid("EQUITY_NFO")

    slot_lock_held_during_depth_sub = []

    def _check_ws_depth_sub(targets):
        # Verify _slots_lock is NOT held while calling ws_manager.subscribe_depth
        acquired = tbt._slots_lock.acquire(blocking=False)
        if acquired:
            tbt._slots_lock.release()
        slot_lock_held_during_depth_sub.append(not acquired)
        return list(targets)

    class _FakeWorker:
        connected = True
        desired = []
        subscribed = set()

        def sync(self):
            time.sleep(0.05)

    from market.websocket import ws_manager

    tbt._workers = [_FakeWorker()]
    try:
        monkeypatch.setattr(type(ws_manager), "connected", property(lambda self: True))
        monkeypatch.setattr(ws_manager, "subscribe", lambda *_a, **_k: None)
        monkeypatch.setattr(ws_manager, "subscribe_depth", _check_ws_depth_sub)

        t0 = time.perf_counter()
        rows = udr.get_universe_depth_radar(segment="STOCKS", limit=10, allow_rest_fallback=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 2500.0
        assert len(rows) > 0
        # Desired slots updated immediately in RAM even with async_sync=True
        desired = tbt.compute_desired_subscriptions()
        assert any("RELIANCE" in s for s in desired)

        # Wait for coalesced background sync thread to drain before deterministic direct sync check
        deadline = time.monotonic() + 2.0
        while getattr(tbt, "_bg_sync_running", False) and time.monotonic() < deadline:
            time.sleep(0.01)

        slot_lock_held_during_depth_sub.clear()
        # Synchronous sync_subscriptions() must release _slots_lock before ws_manager.subscribe_depth()
        tbt._in_flight = ["NSE:INFY26DECFUT"]
        tbt.sync_subscriptions()
        assert slot_lock_held_during_depth_sub and all(
            x is False for x in slot_lock_held_during_depth_sub
        )
    finally:
        tbt._workers = []


@pytest.mark.anyio
async def test_order_book_endpoint_uses_async_tbt_sampling(monkeypatch):
    """Verify /api/market/order-book/{symbol} uses non-blocking async_sync=True TBT sampling."""
    from web.routers.market_data import get_order_book_endpoint
    from market.fyers_tbt_manager import fyers_tbt_manager
    from market.order_book import OrderBookSnapshot

    calls = []

    def _spy_sample(symbol, duration_sec=120.0, **kwargs):
        calls.append((symbol, duration_sec, kwargs.get("async_sync")))
        return True

    monkeypatch.setattr(fyers_tbt_manager, "sample_symbol", _spy_sample)
    monkeypatch.setattr("market.calendar.is_market_open", lambda exch="NSE", ref_dt=None: True)
    monkeypatch.setattr(
        "market.order_book.analyze_symbol_order_book",
        lambda sym, allow_rest_fallback=True: OrderBookSnapshot(
            symbol=sym,
            ltp=1300.0,
            spread=0.5,
            spread_pct=0.04,
            total_bid_qty=100,
            total_ask_qty=100,
            obi_5=0.0,
            obi_weighted=0.0,
            bias="BALANCED",
        ),
    )

    res = await get_order_book_endpoint("NSE:RELIANCE26DECFUT")
    assert res["status"] == "ok"
    assert calls == [("NSE:RELIANCE26DECFUT", 120.0, True)]


def test_build_l2_decision_intel_neutralizes_eod_settlement_books():
    """Closed EOD_SETTLEMENT books must emit neutral frozen-book info instead of live trade calls."""
    eod = _build_l2_decision_intel(
        symbol="NSE:NIFTY26DECFUT",
        ltp=25823.5,
        obi=0.45,
        spread_bps=0.0,
        micro_skew_bps=-3.3,
        has_resting_wall=True,
        wall_side="BID",
        wall_price=25810.0,
        wall_ratio=13.0,
        iceberg_detected=False,
        iceberg_side=None,
        is_market_open=False,
        provenance="EOD_SETTLEMENT",
        bid_notional_cr=31.72,
        ask_notional_cr=27.70,
    )
    assert eod["bias"] == "NEUTRAL"
    assert "EOD SETTLEMENT" in eod["badge"]
    assert "MARKET CLOSED" in eod["decision"]


def test_sensex_resolves_bse_future_in_depth_radar(monkeypatch):
    """INDICES depth radar resolves SENSEX to its near-month BSE future rather than bare spot."""
    from market import order_book as ob

    monkeypatch.setattr(
        "market.fyers_tbt_manager.resolve_tradable_tbt_symbol",
        lambda sym: "" if sym == "SENSEX" else f"NSE:{sym}26DECFUT",
    )
    monkeypatch.setattr(
        "engine.index_flow_proxy.resolve_front_month_index_future",
        lambda sym: "BSE:SENSEX26DECFUT" if sym == "SENSEX" else "",
    )
    monkeypatch.setattr(
        ob,
        "analyze_symbol_order_book",
        lambda sym, allow_rest_fallback=False: ob.OrderBookSnapshot(
            symbol=sym,
            ltp=84300.0,
            spread=5.0,
            spread_pct=0.01,
            total_bid_qty=100,
            total_ask_qty=100,
            obi_5=0.0,
            obi_weighted=0.0,
            bias="BALANCED",
            bids=[{"price": 84297.0, "quantity": 100, "orders": 1}],
            asks=[{"price": 84302.0, "quantity": 100, "orders": 1}],
            provenance="LIVE_STREAM_L2",
        ),
    )
    rows = get_universe_depth_radar(segment="INDICES", limit=10)
    syms = [r["symbol"] for r in rows]
    assert "BSE:SENSEX26DECFUT" in syms
    assert "SENSEX" not in syms
    assert all("depth_tier" in r for r in rows)


def test_ipc_telemetry_cached_coalesces_concurrent_calls(monkeypatch):
    """fetch_telemetry_via_ipc_cached must coalesce bursts into one pipe round-trip per TTL."""
    import concurrent.futures
    import time
    from engine import telemetry_ipc

    telemetry_ipc.reset_ipc_cache()
    calls = [0]

    def _fake_fetch(*, timeout_sec=0.15, address=None, family=None):
        calls[0] += 1
        time.sleep(0.02)
        return {"ts": time.time(), "pid": 1234, "tbt_books": {}}

    monkeypatch.setattr(telemetry_ipc, "fetch_telemetry_via_ipc", _fake_fetch)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: telemetry_ipc.fetch_telemetry_via_ipc_cached(
                    ttl_sec=0.5, neg_ttl_sec=0.5, address="pipe_a", family="AF_PIPE"
                ),
                range(16),
            )
        )
    assert calls[0] == 1
    assert all(r and r["pid"] == 1234 for r in results)

    # Negative backoff: unreachable pipe must not hammer on every lookup inside neg_ttl_sec
    calls[0] = 0
    monkeypatch.setattr(
        telemetry_ipc,
        "fetch_telemetry_via_ipc",
        lambda **_: calls.__setitem__(0, calls[0] + 1) or None,
    )
    assert (
        telemetry_ipc.fetch_telemetry_via_ipc_cached(
            neg_ttl_sec=0.5, address="pipe_dead", family="AF_PIPE"
        )
        is None
    )
    assert (
        telemetry_ipc.fetch_telemetry_via_ipc_cached(
            neg_ttl_sec=0.5, address="pipe_dead", family="AF_PIPE"
        )
        is None
    )
    assert calls[0] == 1


def test_active_radar_symbols_uses_alert_repository_load_and_caches(monkeypatch):
    """_get_active_radar_symbols must call alert_repository.load() (not dead load_alerts) and cache 15s."""
    from types import SimpleNamespace
    from engine.storage import alert_repository as ar_mod
    from market import universe_depth_radar as udr

    udr.clear_radar_cache()
    calls = [0]

    def _fake_load():
        calls[0] += 1
        return [
            SimpleNamespace(
                status="VALID_UNTRIGGERED",
                canonical_symbol="NSE:RELIANCE26DECFUT",
                symbol="RELIANCE",
            ),
            SimpleNamespace(status="INVALIDATED", canonical_symbol="NSE:TCS26DECFUT", symbol="TCS"),
            SimpleNamespace(status="TRIGGERED", canonical_symbol="", symbol="INFY"),
        ]

    monkeypatch.setattr(ar_mod.alert_repository, "load", _fake_load)
    first = udr._get_active_radar_symbols()
    second = udr._get_active_radar_symbols()
    assert first == ["NSE:RELIANCE26DECFUT", "INFY"]
    assert second == first
    assert calls[0] == 1


def test_depth_radar_does_not_nest_scan_executor_map(monkeypatch):
    """Multi-symbol depth radar runs inline so _bg_refresh_radar cannot self-deadlock on CT-Scan."""
    from engine import shared_executors
    from market import universe_depth_radar as udr

    udr.clear_radar_cache()

    def _fail_scan_executor(*_args, **_kwargs):
        raise AssertionError("get_scan_executor() must not be called inside depth-radar fan-out")

    monkeypatch.setattr(shared_executors, "get_scan_executor", _fail_scan_executor)
    rows = udr.get_universe_depth_radar(
        segment="INDICES", limit=10, allow_rest_fallback=False, _skip_swr=True
    )
    assert len(rows) > 0
