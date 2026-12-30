"""Tests for 2026-12-24 desk hygiene, warehouse normalization, 5S rollup, and TX audit."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pandas as pd
import pytest

from config.constants import IST


def test_historical_warehouse_interval_key_normalization_and_exchange_guard(tmp_path):
    from engine.historical_warehouse import HistoricalWarehouse

    wh = HistoricalWarehouse(base_dir=tmp_path)
    assert wh._interval_key("minute") == "1m"
    assert wh._interval_key("1minute") == "1m"
    assert wh._interval_key("m") == "1m"
    assert wh._interval_key("5minute") == "5m"
    assert wh._interval_key("5") == "5m"
    assert wh._interval_key("5S") == "5s"
    assert wh._interval_key("1D") == "day"

    for bad in ("NSE", "BSE", "nfo", ""):
        with pytest.raises(ValueError):
            wh._interval_key(bad)


def test_rollup_5s_to_intraday_exact_ohlcv_aggregation(tmp_path):
    from engine.fyers_5s_gap_filler import rollup_5s_to_intraday
    from engine.historical_warehouse import HistoricalWarehouse

    wh = HistoricalWarehouse(base_dir=tmp_path)
    idx = pd.date_range("2026-12-24 09:15:00", periods=12, freq="5s")
    df_5s = pd.DataFrame(
        {
            "open": [100.0 + i for i in range(12)],
            "high": [101.0 + i for i in range(12)],
            "low": [99.0 + i for i in range(12)],
            "close": [100.5 + i for i in range(12)],
            "volume": [10.0] * 12,
        },
        index=idx,
    )
    wh.save_bars("NIFTY", interval="5s", df=df_5s, provider="test")

    res = rollup_5s_to_intraday(symbols=["NIFTY"], timeframes=("1m", "5m"), warehouse=wh)
    assert res["status"] == "OK"
    df_1m = wh.load_bars("NIFTY", interval="1m", days=5)
    assert len(df_1m) == 1
    assert float(df_1m["open"].iloc[0]) == 100.0
    assert float(df_1m["high"].iloc[0]) == 112.0
    assert float(df_1m["low"].iloc[0]) == 99.0
    assert float(df_1m["close"].iloc[0]) == 111.5
    assert float(df_1m["volume"].iloc[0]) == 120.0
    assert len(wh.load_bars("NIFTY", interval="5m", days=5)) == 1


def test_sync_daily_eod_always_includes_indiavix_and_indices(monkeypatch):
    from engine.data_sync_scheduler import DataSyncScheduler

    sched = DataSyncScheduler()
    captured: list[str] = []

    monkeypatch.setattr(sched, "_resolve_universe_symbols", lambda u: ["RELIANCE", "TCS"])
    monkeypatch.setattr(sched, "_checkpoint_wal", lambda vacuum=False: None)
    monkeypatch.setattr(
        "engine.eod_store.sync_universe_eod",
        lambda syms, **kw: (
            captured.extend(syms) or {"updated_symbols": len(syms), "total_new_bars": 0}
        ),
    )
    monkeypatch.setattr("engine.eod_store.repair_eod_store_anomalies", lambda: {})
    monkeypatch.setattr(
        "engine.tick_warehouse.get_tick_warehouse",
        lambda: type(
            "W",
            (),
            {"purge_expired_partitions": lambda s: 0, "compact_all_partitions": lambda s: 0},
        )(),
    )

    res = sched.sync_daily_eod(force=True, universe="NIFTY500")
    assert res["status"] == "SUCCESS"
    for must in ("NIFTY", "BANKNIFTY", "SENSEX", "INDIAVIX"):
        assert must in captured


def test_fyers_tx_audit_snapshot_handles_unauthenticated_and_ok():
    from engine.fyers_tx_audit import fetch_fyers_tx_audit_snapshot

    class UnauthBroker:
        def is_authenticated(self):
            return False

    res_u = fetch_fyers_tx_audit_snapshot(broker=UnauthBroker())
    assert res_u["status"] == "UNAVAILABLE"
    assert res_u["order_count"] == 0

    class OkBroker:
        _is_mock = True

        def get_order_history(self, **kw):
            return {"s": "ok", "orderBook": [{"id": "O1"}]}

        def get_historical_trade_history(self, **kw):
            return {"s": "ok", "tradeBook": [{"id": "T1"}, {"id": "T2"}]}

    res_ok = fetch_fyers_tx_audit_snapshot(
        from_date="2026-12-01", to_date="2026-12-24", broker=OkBroker()
    )
    assert res_ok["status"] == "OK"
    assert res_ok["order_count"] == 1
    assert res_ok["trade_count"] == 2


def test_christmas_2026_holiday_skips_preopen_watchdog(tmp_path, monkeypatch):
    from engine import fyers_preopen_watchdog as wd

    wd.reset_all()
    monkeypatch.setattr(wd, "_alert_latch_path", lambda: tmp_path / "latch.json")
    sent = []
    with patch(
        "bot.telegram_bot.dispatch_audited_system_push",
        side_effect=lambda *a, **k: sent.append(a) or True,
    ):
        res = wd.check_preopen_fyers_auth(now_dt=datetime(2026, 12, 25, 8, 45, tzinfo=IST))
    assert res["status"] == "SKIPPED_NON_TRADING_DAY"
    assert sent == []
    wd.reset_all()


def test_fyers_tx_audit_mcp_openclaw_and_tool_parity():
    from pathlib import Path
    from agent.token_efficiency import EXECUTION_OMS_TOOLS
    from web.openclaw import MANIFEST

    assert "get_fyers_tx_audit" in EXECUTION_OMS_TOOLS
    mcp_src = Path("web/mcp.py").read_text(encoding="utf-8")
    assert "chanakya://fyers/tx-audit" in mcp_src
    assert 'self.registry.execute("get_fyers_tx_audit"' in mcp_src
    manifest_tools = {t["name"]: t["path"] for t in MANIFEST.get("skills", [])}
    assert manifest_tools.get("fyers_tx_audit") == "/skills/fyers_tx_audit"
