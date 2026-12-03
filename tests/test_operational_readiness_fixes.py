"""Regression tests for operational readiness, MCP/Skills, TBT, screener, and safety fixes."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest


def test_screener_funnel_fno_only_blocks_mcx_and_bucket_fallback(monkeypatch):
    from market import fyers_screener_funnel as funnel

    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_ONLY")
    with funnel._CACHE_LOCK:
        funnel._SNAPSHOT_CACHE.clear()
        funnel._EOD_CACHE = (0.0, {})

    called = []

    class FakeBroker:
        _is_mock = False

        def get_screener_config(self):
            return {
                "s": "ok",
                "data": {
                    "universes": {
                        "fw002": [{"exp_flag": "fw002", "epoch": 1798705800, "display": "29 Dec"}],
                    }
                },
            }

        def get_screener_standard(self, screener_id, universe="", **kwargs):
            called.append((screener_id, universe))
            if universe == "cw001":
                return {"s": "ok", "data": {"body": [["GOLDM26DECFUT", 76000.0, 2.0, 9e9]]}}
            if screener_id == "top_gainers":
                return {
                    "s": "ok",
                    "data": {
                        "header": [{"unique_key": "symbolticker"}, {"unique_key": "t0_per_change"}],
                        "body": [["INFY", 2.1]],
                    },
                }
            return {"s": "ok", "data": {"body": []}}

        def get_screener_technical(self, sid):
            return {"s": "ok", "data": {"body": []}}

        def get_screener_candlestick(self, pat):
            return {"s": "ok", "data": {"body": []}}

    monkeypatch.setattr("brokers.session.get_data_broker", lambda: FakeBroker())
    snap = funnel.get_fyers_screener_focus_snapshot(force_refresh=True, include_eod=True)
    assert not any(u == "cw001" for (_, u) in called)
    assert snap.commodity_movers == []

    # Empty mission buckets must not silently return intraday_movers
    assert funnel.get_fyers_focus_targets("opening_drive_candidates", top_n=10) == []
    assert funnel.get_fyers_focus_targets("coiling_near_pivot", top_n=10) == []
    assert "INFY" in funnel.get_fyers_focus_targets("intraday_movers", top_n=10)

    # include_eod=False reuses cached full snapshot cleanly without extra screener calls
    before = len(called)
    _ = funnel.get_fyers_screener_focus_snapshot(force_refresh=False, include_eod=False)
    assert len(called) == before


def test_tbt_status_reports_disconnected_when_zero_workers_active():
    from market.fyers_tbt_manager import FyersTbtManager, TbtSocketWorker

    mgr = FyersTbtManager()
    w = TbtSocketWorker(
        worker_id=0,
        auth_token_getter=lambda: "tok",
        on_depth=lambda s, d: None,
        on_status=lambda i, st: None,
    )
    w.connected = False
    w.status = "DISCONNECTED"
    mgr._workers = [w]
    mgr._current_session = "EQUITY_NFO"
    mgr._subscribed = {"NSE:NIFTY26DECFUT"}

    status = mgr.get_active_slots_status()
    assert status["workers_active"] == 0
    assert status["session_state"] == "DISCONNECTED"
    assert status["active_total"] == 0


def test_mcp_blocks_mutating_and_telegram_tools_and_registry_bugs(monkeypatch):
    from agent.tools import build_registry
    from web.mcp import MCPServer

    reg = build_registry()
    srv = MCPServer(registry=reg)

    for forbidden in (
        "set_price_alert",
        "remove_alert",
        "scan_and_alert_execution_candidates",
        "evaluate_execution_gate",
    ):
        resp = srv.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": forbidden, "arguments": {}},
            }
        )
        assert "error" in resp
        assert resp["error"]["code"] == -32003

    # get_portfolio_greeks calls get_position_greeks only once
    calls = 0

    def _fake_greeks():
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            net_delta=1.0,
            net_theta=-2.0,
            net_vega=3.0,
            net_gamma=0.1,
            by_underlying={},
            positions_with_greeks=[1],
        )

    monkeypatch.setattr("engine.portfolio.get_position_greeks", _fake_greeks)
    res_g = reg.execute("get_portfolio_greeks", {})
    assert calls == 1
    assert res_g["positions"] == 1

    # get_iv_rank reflects AVAILABLE when >=20 historical sessions exist
    monkeypatch.setattr("analysis.options.compute_iv_rank_from_history", lambda sym: 64.25)
    iv_res = reg.execute("get_iv_rank", {"symbol": "NIFTY"})
    assert iv_res["iv_status"] == "AVAILABLE"
    assert iv_res["iv_rank"] == 64.25

    # get_incubation_radar forwards horizon_filter and cycle_state_filter cleanly
    captured = {}
    monkeypatch.setattr(
        "engine.incubation_radar.get_incubated_candidates",
        lambda *, horizon_filter=None, cycle_state_filter=None: (
            captured.update({"h": horizon_filter, "c": cycle_state_filter}) or []
        ),
    )
    assert (
        reg.execute("get_incubation_radar", {"horizon": "SWING", "cycle_state": "COILING_PIVOT"})
        == []
    )
    assert captured == {"h": "SWING", "c": "COILING_PIVOT"}


def test_quick_scan_and_dag_orchestrator_wiring(monkeypatch):
    from agent.quick_scan import QuickScanner

    qs = QuickScanner()
    reg = qs._get_registry()
    assert reg is not None
    assert "fundamental_analyse" in reg._tools

    monkeypatch.setattr(reg, "execute", lambda name, args: {"tool": name, **args})
    assert qs._gather_fundamental("INFY")["tool"] == "fundamental_analyse"


def test_tool_limiter_thread_safe():
    from engine.tool_limiter import ToolLimiter

    limiter = ToolLimiter(soft_limit_per_tool=500, hard_limit_total=2000)

    def _worker():
        for _ in range(50):
            limiter.check_and_record("technical_analyse")

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert limiter.get_summary()["total_calls"] == 400


def test_order_lifecycle_and_telegram_safety_guards(monkeypatch):
    from bot.telegram_bot import handle_alert_callback
    from engine.observability import ObservabilityRegistry
    from engine.order_lifecycle import execute_wing_lock_hedge

    # Cross-mode modify blocked cleanly
    monkeypatch.setattr(
        "engine.order_lifecycle.get_trading_mode",
        lambda: SimpleNamespace(
            mode=SimpleNamespace(name="EXECUTE"), is_observe=False, is_execute=True
        ),
    )
    with pytest.raises(PermissionError, match="disabled in LIVE/EXECUTE"):
        execute_wing_lock_hedge("dummy-alert")

    # Telegram [Paper Trade] must refuse in EXECUTE mode
    replies = []

    class FakeMsg:
        async def reply_text(self, text, parse_mode=None, reply_markup=None):
            replies.append(text)

    class FakeQuery:
        data = "exec_paper:aa-test-1"
        message = FakeMsg()

        async def answer(self):
            return None

    monkeypatch.setattr(
        "engine.modes.get_trading_mode",
        lambda: SimpleNamespace(
            mode=SimpleNamespace(name="EXECUTE"), is_observe=False, is_execute=True
        ),
    )
    asyncio.run(handle_alert_callback(SimpleNamespace(callback_query=FakeQuery())))
    assert any("Blocked in EXECUTE Mode" in r for r in replies)

    # Observability readiness detects lockout even without unhealthy providers
    obs = ObservabilityRegistry()
    monkeypatch.setattr("engine.order_lifecycle.is_emergency_lockout_active", lambda: (True, 60.0))
    r_lock = obs.get_readiness()
    assert r_lock["status"] == "not_ready"
    assert r_lock["checks"]["emergency_lockout"] is True

    # Normal cold-start with no lockout stays ready
    monkeypatch.setattr("engine.order_lifecycle.is_emergency_lockout_active", lambda: (False, 0.0))
    r_ok = obs.get_readiness()
    assert r_ok["status"] == "ready"


def test_skills_routing_has_no_double_prefix_and_openclaw_targets_live(monkeypatch):
    from fastapi.testclient import TestClient
    from web.api import app

    openapi_paths = set((app.openapi() or {}).get("paths", {}).keys())
    assert "/skills/persona" in openapi_paths
    assert "/skills/debate" in openapi_paths
    assert "/skills/skills/persona/analyze" not in openapi_paths
    assert "/skills/skills/whale_flows" not in openapi_paths

    client = TestClient(app)
    r_neg = client.post("/api/alerts/auto/cleanup", json={"max_age_days": -1})
    assert r_neg.status_code == 400
    assert "/api/maintenance/reconcile-subscriptions" in openapi_paths


def test_tick_warehouse_compact_all_partitions_merges_segments(tmp_path, monkeypatch):
    from engine.tick_warehouse import TickRecord, TickWarehouse

    wh = TickWarehouse(base_dir=tmp_path)
    ts1 = 1796111400000
    ts2 = 1796197800000

    monkeypatch.setattr(wh, "_get_current_date_partition", lambda: "20261201")
    wh.record_ticks_batch([TickRecord(timestamp=ts1, symbol="NIFTY", ltp=25000.0)])
    wh.flush()
    wh.record_ticks_batch([TickRecord(timestamp=ts1 + 1000, symbol="NIFTY", ltp=25005.0)])
    wh.flush()

    monkeypatch.setattr(wh, "_get_current_date_partition", lambda: "20261202")
    wh.record_ticks_batch([TickRecord(timestamp=ts2, symbol="BANKNIFTY", ltp=52000.0)])
    wh.flush()
    wh.record_ticks_batch([TickRecord(timestamp=ts2 + 1000, symbol="BANKNIFTY", ltp=52010.0)])
    wh.flush()

    before = wh.get_storage_stats()
    assert before["segment_files"] == 4
    absorbed = wh.compact_all_partitions()
    assert absorbed == 4
    after = wh.get_storage_stats()
    assert after["segment_files"] == 2
    assert len(list(tmp_path.rglob("part-*.parquet"))) == 0
    assert len(list(tmp_path.rglob("merged-*.parquet"))) == 2


def test_debate_snapshot_sync_resolves_canonical_index_and_never_hangs_on_stalled_thread(
    monkeypatch,
):
    import pandas as pd
    from web.skills import DebateSnapshotRequest, _debate_snapshot_sync

    seen_quotes = []
    release_event = threading.Event()

    monkeypatch.setattr("engine.analysis_cache.analysis_cache.get_macro", lambda *a, **k: None)
    monkeypatch.setattr("engine.analysis_cache.analysis_cache.save_macro", lambda *a, **k: None)

    def _fake_quote(sym):
        seen_quotes.append(sym)
        return {sym: SimpleNamespace(ltp=24850.5, last_price=24850.5)}

    monkeypatch.setattr("market.quotes.get_quote", _fake_quote)
    monkeypatch.setattr("market.quotes.get_ltp", lambda *a, **k: 24850.5)
    monkeypatch.setattr(
        "market.history.get_ohlcv",
        lambda *a, **k: pd.DataFrame(
            {
                "close": [24800.0 + i for i in range(20)],
                "high": [24820.0 + i for i in range(20)],
                "low": [24780.0 + i for i in range(20)],
            }
        ),
    )
    monkeypatch.setattr(
        "analysis.forensic.audit_forensics",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("equity forensics ran on index")),
    )
    monkeypatch.setattr(
        "analysis.multibagger.scan_multibagger_opportunity",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("equity multibagger ran on index")),
    )

    def _stalled_ms(*args, **kwargs):
        release_event.wait(timeout=9.0)
        return None

    monkeypatch.setattr("analysis.market_structure.analyze_market_structure", _stalled_ms)
    monkeypatch.setattr(
        "analysis.volume_profile.analyze_volume_profile",
        lambda *a, **k: SimpleNamespace(vah_price=25100.0),
    )
    monkeypatch.setattr(
        "market.sentiment.get_fii_dii_data",
        lambda *a, **k: [SimpleNamespace(verdict="Balanced flows")],
    )

    import time as _time

    t0 = _time.perf_counter()
    try:
        res = _debate_snapshot_sync(DebateSnapshotRequest(symbol="NIFTY", exchange="NSE"))
        elapsed = _time.perf_counter() - t0
    finally:
        release_event.set()

    from market.indices import INDEX_INSTRUMENTS

    assert seen_quotes == [INDEX_INSTRUMENTS["NIFTY"]]
    assert elapsed < 7.5
    payload = res["data"] if isinstance(res, dict) and "data" in res else res
    assert payload["symbol"] == "NIFTY"
    assert payload["ltp"] == 24850.5


def test_market_overview_self_heals_cached_empty_sectors(monkeypatch):
    from web.routers import macro_telemetry_api as mta

    saved_calls = []
    partial_cached = {
        "_status": "cached_fresh",
        "vix": 15.2,
        "sectors": [],
    }
    monkeypatch.setattr(
        "engine.analysis_cache.analysis_cache.get_macro", lambda *a, **k: dict(partial_cached)
    )
    monkeypatch.setattr(
        "engine.analysis_cache.analysis_cache.save_macro",
        lambda key, val, **k: saved_calls.append((key, val, k)),
    )
    monkeypatch.setattr(
        "analysis.sector_rotation.get_sector_rrg_matrix",
        lambda use_cache=True: [
            SimpleNamespace(sector="BANK", quadrant="LEADING", change_pct=1.4),
            SimpleNamespace(sector="IT", quadrant="IMPROVING", change_pct=0.8),
        ],
    )

    out = mta._compute_market_overview_sync()
    assert len(out["sectors"]) == 2
    assert out["sectors"][0]["name"] == "BANK"
    assert saved_calls and saved_calls[-1][1]["sectors"] == out["sectors"]


def test_health_hub_exposes_structured_status_diagnostics_when_degraded(monkeypatch):
    from web.api import get_system_health_hub

    fake_reg = SimpleNamespace(
        get_provider_health=lambda: {
            "overall_health": "DEGRADED",
            "providers": {
                "fyers": {
                    "health": "DEGRADED",
                    "consecutive_errors": 2,
                    "age_seconds": 150.0,
                    "stale_count": 1,
                }
            },
        },
        get_slo_report=lambda: {
            "overall_status": "BREACHED",
            "journeys": {
                "quote_fetch": {
                    "slo_breach": True,
                    "availability_pct": 91.5,
                    "p95_latency_ms": 1400,
                }
            },
        },
    )
    monkeypatch.setattr("engine.observability.get_registry", lambda: fake_reg)
    monkeypatch.setattr(
        "engine.telemetry.get_incident_counts",
        lambda *a, **k: {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
    )
    monkeypatch.setattr("engine.telemetry.get_prioritized_incidents", lambda *a, **k: [])

    res = asyncio.run(get_system_health_hub(limit=10, since_boot=False))
    body = json.loads(res.body)
    assert body["overall_status"] == "DEGRADED"
    diags = body["status_diagnostics"]
    codes = {d["code"]: d for d in diags}
    assert "PROVIDER_DEGRADED" in codes
    assert codes["PROVIDER_DEGRADED"]["target_tab"] == "feeds"
    assert "2 consecutive errors" in codes["PROVIDER_DEGRADED"]["detail"]
    assert "SLO_BREACHED" in codes
    assert "quote_fetch" in codes["SLO_BREACHED"]["title"]
    assert body["overall_status_reasons"] == [d["title"] for d in diags]
