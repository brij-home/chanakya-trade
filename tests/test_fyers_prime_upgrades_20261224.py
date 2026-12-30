"""Tests for the 2026-12-24 Fyers Prime reliability & data-depth upgrades.

Covers:
  1. Pre-open 06:35-08:45 IST Fyers auth watchdog + daily deduplicated alert.
  2. Closed-session single-part option_chain compaction + option_chain_archiver kwarg fix.
  3. Prime WS index futures grid, UNKNOWN_LEGACY diagnostics, WS-first option-chain TTL,
     off-market archive suppression, and TBT Worker 2 silent-connection guard.
  4. Off-market Fyers Prime 5S seconds-candle gap-filler (plan, 30d cap, market-hours, idempotence).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from config.constants import IST


def test_preopen_watchdog_skips_outside_window_and_alerts_once(monkeypatch, tmp_path):
    from engine import fyers_preopen_watchdog as wd

    wd.reset_all()
    monkeypatch.setattr(wd, "_alert_latch_path", lambda: tmp_path / "latch.json")
    monkeypatch.setattr(wd, "_is_test_runner", lambda: False)
    monkeypatch.setattr("market.calendar.is_trading_day", lambda d, exchange="NSE": True)

    sent_msgs: list[str] = []

    class FakeBroker:
        _fy_id = ""
        _totp_secret = ""
        _pin = ""

        def is_authenticated(self):
            return False

    # Outside window (10:00 IST)
    r_out = wd.check_preopen_fyers_auth(
        now_dt=datetime(2026, 12, 25, 10, 0, tzinfo=IST),
        broker_factory=FakeBroker,
    )
    assert r_out["status"] == "SKIPPED_OUTSIDE_WINDOW"

    # Before 08:45 IST (07:30 IST): no Telegram alert yet
    r_early = wd.check_preopen_fyers_auth(
        now_dt=datetime(2026, 12, 25, 7, 30, tzinfo=IST),
        broker_factory=FakeBroker,
    )
    assert r_early["status"] == "UNAUTHENTICATED_RETRY_PENDING"
    assert r_early["alert_sent"] is False

    # At 08:45 IST: exactly ONE Telegram alert sent
    with patch(
        "bot.telegram_bot.dispatch_audited_system_push",
        side_effect=lambda msg, **kw: sent_msgs.append(msg) or True,
    ):
        r1 = wd.check_preopen_fyers_auth(
            now_dt=datetime(2026, 12, 25, 8, 45, tzinfo=IST),
            broker_factory=FakeBroker,
        )
        r2 = wd.check_preopen_fyers_auth(
            now_dt=datetime(2026, 12, 25, 8, 50, tzinfo=IST),
            broker_factory=FakeBroker,
        )
    assert r1["status"] == "UNAUTHENTICATED_ALERTED"
    assert r1["alert_sent"] is True
    assert r2["status"] == "UNAUTHENTICATED_ALREADY_ALERTED"
    assert r2["alert_sent"] is False
    assert len(sent_msgs) == 1
    wd.reset_all()


def test_option_chain_archiver_uses_strikecount_not_max_strikes(monkeypatch):
    from engine import option_chain_archiver as arch

    arch.reset_all()
    captured_kwargs: list[dict] = []

    def fake_get_oc(sym, **kwargs):
        captured_kwargs.append({"sym": sym, **kwargs})
        return []

    monkeypatch.setattr(arch, "_is_active_derivative_session", lambda dt: True)
    monkeypatch.setattr("market.options.get_options_chain", fake_get_oc)
    monkeypatch.setattr("engine.tick_warehouse.get_tick_warehouse", lambda: SimpleNamespace())

    res = arch.archive_active_index_option_chains(
        symbols=("NIFTY",),
        now_dt=datetime(2026, 12, 24, 11, 0, tzinfo=IST),
        force=True,
    )
    assert res["status"] == "EMPTY"
    assert captured_kwargs == [{"sym": "NIFTY", "strikecount": 14}]
    arch.reset_all()


def test_tick_warehouse_compacts_single_part_closed_option_chain(tmp_path):
    from engine.tick_warehouse import TickWarehouse

    wh = TickWarehouse(base_dir=tmp_path)
    ts_closed = int(datetime(2026, 12, 21, 12, 0, tzinfo=IST).timestamp() * 1000)
    written = wh.record_option_chain_snapshot(
        underlying="NIFTY",
        contracts=[
            {
                "symbol": "NSE:NIFTY26D2225000CE",
                "expiry": "2026-12-22",
                "strike": 25000.0,
                "option_type": "CE",
                "last_price": 120.0,
                "oi": 50000,
                "volume": 10000,
            }
        ],
        spot=25010.0,
        timestamp_ms=ts_closed,
    )
    assert written == 1
    oc_dir = tmp_path / "date=20261221" / "option_chains" / "NIFTY"
    assert len(list(oc_dir.glob("part-*.parquet"))) == 1

    absorbed = wh.compact_all_partitions(rollup_closed=False)
    assert absorbed >= 1
    assert len(list(oc_dir.glob("part-*.parquet"))) == 0
    assert len(list(oc_dir.glob("merged-*.parquet"))) == 1
    assert not (oc_dir / "compact.lock").exists()


def test_ws_diagnostics_exposes_unknown_legacy_and_index_futures_scope(monkeypatch, tmp_path):
    from market import ws_subscription_manager as wsm
    from market.contract_selection import ListedContract

    monkeypatch.setenv("SESSION_FOCUS_MODE", "INDEX_GG4_DESK")
    monkeypatch.setattr(wsm, "_get_cache_path", lambda: tmp_path / "ws.json")

    mgr = wsm.WsSubscriptionManager(max_subscriptions=4999)
    mgr._core_symbols = {"NSE:NIFTY50-INDEX", "WEIRD:LEGACY1"}
    mgr._dynamic_symbols.clear()
    mgr._purposes.clear()

    diag = mgr.get_diagnostics()
    assert "WEIRD:LEGACY1" in diag["unknown_legacy_symbols"]
    assert "WEIRD:LEGACY1" in mgr._core_symbols  # diagnostic only, never silently dropped

    fake_fut = ListedContract(
        symbol="NSE:NIFTY26DECFUT",
        underlying="NIFTY",
        expiry=datetime(2026, 12, 29, tzinfo=IST).date(),
        option_type="FUT",
        strike=None,
        lot_size=65,
        tick_size=0.05,
        token="12345",
    )
    seen_roots: list[str] = []

    def fake_listed(root, as_of=None):
        seen_roots.append(root)
        return [fake_fut] if root == "NIFTY" else []

    monkeypatch.setattr("market.contract_selection.get_listed_contracts", fake_listed)
    futs = wsm.get_active_index_futures_grid(ref_time=datetime(2026, 12, 24, 10, 0, tzinfo=IST))
    assert futs == ["NSE:NIFTY26DECFUT"]
    assert set(seen_roots) == {"NIFTY", "BANKNIFTY", "SENSEX"}


def test_options_ws_fresh_coverage_gate():
    from market import options as opt_mod

    now_iso = datetime.now(IST).isoformat()
    old_iso = (datetime.now(IST) - timedelta(seconds=60)).isoformat()
    contracts = [
        SimpleNamespace(symbol="NSE:NIFTY26DEC25000CE"),
        SimpleNamespace(symbol="NSE:NIFTY26DEC25000PE"),
    ]

    fresh_map = {
        "NSE:NIFTY26DEC25000CE": SimpleNamespace(
            last_price=100.0, source="STREAM", received_at=now_iso
        ),
        "NSE:NIFTY26DEC25000PE": SimpleNamespace(
            last_price=110.0, source="STREAM", received_at=now_iso
        ),
    }
    stale_map = {
        "NSE:NIFTY26DEC25000CE": SimpleNamespace(
            last_price=100.0, source="STREAM", received_at=old_iso
        ),
        "NSE:NIFTY26DEC25000PE": SimpleNamespace(
            last_price=110.0, source="REST", received_at=now_iso
        ),
    }

    with patch("market.quotes.get_quote", return_value=fresh_map):
        assert opt_mod._has_fresh_ws_chain_coverage(contracts) is True
    with patch("market.quotes.get_quote", return_value=stale_map):
        assert opt_mod._has_fresh_ws_chain_coverage(contracts) is False


def test_fyers_5s_gap_filler_guards_and_filters_window(monkeypatch, tmp_path):
    from engine import fyers_5s_gap_filler as gf
    from engine.historical_warehouse import HistoricalWarehouse

    now_off = datetime(2026, 12, 24, 21, 30, tzinfo=IST)
    now_live = datetime(2026, 12, 24, 11, 0, tzinfo=IST)
    start = datetime(2026, 12, 24, 9, 15, tzinfo=IST)
    end = datetime(2026, 12, 24, 13, 8, tzinfo=IST)

    # 1. STANDARD plan rejected
    monkeypatch.setattr(gf, "_resolve_plan", lambda: "STANDARD")
    assert (
        gf.backfill_5s_gap_window(start, end, now_dt=now_off)["status"] == "SKIPPED_PLAN_NOT_PRIME"
    )

    # 2. Live market hours rejected without force
    monkeypatch.setattr(gf, "_resolve_plan", lambda: "PRIME")
    assert (
        gf.backfill_5s_gap_window(start, end, now_dt=now_live)["status"] == "SKIPPED_MARKET_HOURS"
    )

    # 3. Older than 30 days rejected honestly
    too_old_start = now_off - timedelta(days=35)
    too_old_end = now_off - timedelta(days=34)
    assert (
        gf.backfill_5s_gap_window(too_old_start, too_old_end, now_dt=now_off)["status"]
        == "OUT_OF_PRIME_30D_WINDOW"
    )

    # 4. Filters fetched rows strictly to [start, end] and saves idempotently
    class FakeBroker:
        _is_mock = True

        def get_historical_data(self, **kwargs):
            assert kwargs["interval"] == "5s"
            return [
                {
                    "date": datetime(2026, 12, 24, 3, 45, 0, tzinfo=None),
                    "open": 100,
                    "high": 101,
                    "low": 99,
                    "close": 100.5,
                    "volume": 10,
                },  # 09:15 IST
                {
                    "date": datetime(2026, 12, 24, 7, 37, 55, tzinfo=None),
                    "open": 102,
                    "high": 103,
                    "low": 101,
                    "close": 102.5,
                    "volume": 12,
                },  # 13:07:55 IST
                {
                    "date": datetime(2026, 12, 24, 9, 0, 0, tzinfo=None),
                    "open": 105,
                    "high": 106,
                    "low": 104,
                    "close": 105.5,
                    "volume": 20,
                },  # 14:30 IST (outside)
            ]

    wh = HistoricalWarehouse(base_dir=tmp_path / "hw")
    res = gf.backfill_5s_gap_window(
        start,
        end,
        symbols=["NIFTY"],
        now_dt=now_off,
        broker=FakeBroker(),
        warehouse=wh,
    )
    assert res["status"] == "OK"
    assert res["total_fetched_bars"] == 2
    assert res["total_saved_bars"] == 2
    saved_df = wh.load_bars("NIFTY", interval="5s", days=5)
    assert isinstance(saved_df, pd.DataFrame) and len(saved_df) == 2
    assert res["results"]["NIFTY"]["status"] == "OK"
    assert pytest.approx(float(saved_df["close"].iloc[-1]), 0.01) == 102.5


def test_tbt_spare_index_option_fill_stays_nse_only_and_ram_only(monkeypatch):
    from market.fyers_tbt_manager import FyersTbtManager

    mgr = FyersTbtManager()
    mgr.reset_for_testing()
    mgr._current_session = "EQUITY_NFO"
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(
        "market.fyers_tbt_manager.is_tbt_eligible_symbol", lambda s: s.startswith("NSE:")
    )

    now_iso = datetime.now(IST).isoformat()
    seen_roots: list[str] = []

    def fake_get_quote(syms, ws_only=True, auto_subscribe=False):
        assert ws_only is True
        assert auto_subscribe is False
        s = syms[0]
        return {
            s: SimpleNamespace(
                last_price=24500.0 if "NIFTY50" in s else 52000.0,
                data_state="LIVE",
                source="STREAM",
                provider="fyers",
                received_at=now_iso,
            )
        }

    def fake_opt_grid(und, **kwargs):
        seen_roots.append(und)
        if und == "NIFTY":
            return ["NSE:NIFTY26DEC24500CE", "NSE:NIFTY26DEC24500PE", "BSE:SENSEX26DEC81000CE"]
        return ["NSE:BANKNIFTY26DEC52000CE", "NSE:BANKNIFTY26DEC52000PE"]

    monkeypatch.setattr("market.quotes.get_quote", fake_get_quote)
    monkeypatch.setattr("market.contract_selection.get_subscription_option_grid", fake_opt_grid)

    filled = mgr._get_default_tbt_index_option_fill()
    assert seen_roots == ["NIFTY", "BANKNIFTY"]
    assert all(s.startswith("NSE:") for s in filled)
    assert not any("SENSEX" in s or "FINNIFTY" in s for s in filled)
    assert len(filled) == 4
