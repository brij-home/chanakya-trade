"""Tests for Priority 2 (option-chain archiver), Priority 3 (proven edge lab), and Priority 4 (passive SOR)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace

import numpy as np
import pandas as pd

from config.constants import IST
from engine.option_chain_archiver import (
    archive_active_index_option_chains,
    reset_all as reset_oc_archiver,
)
from engine.smart_order_router import execute_marketable_limit_chase
from engine.tick_warehouse import TickWarehouse
from research.proven_edge_lab import run_orb_inplay_ablation, run_vol_targeted_tsmom


def test_option_chain_archiver_skips_off_market_and_throttles(monkeypatch):
    reset_oc_archiver()
    short_dir = Path(tempfile.mkdtemp(prefix="ct_oc_"))
    try:
        wh = TickWarehouse(base_dir=short_dir)
        monkeypatch.setattr("engine.tick_warehouse.get_tick_warehouse", lambda: wh)
        # Saturday off-market
        sat = datetime(2026, 12, 26, 11, 0, tzinfo=IST)
        res_off = archive_active_index_option_chains(now_dt=sat)
        assert res_off["status"] == "SKIPPED_OFF_MARKET"

        # Active weekday trading hour with mocked chain
        fake_chain = [
            SimpleNamespace(
                symbol="NSE:NIFTY26D2924500CE",
                strike=24500.0,
                option_type="CE",
                expiry="2026-12-29",
                last_price=120.5,
                bid=120.0,
                ask=121.0,
                oi=50000,
                oi_change=1200,
                volume=18000,
                iv=13.5,
                delta=0.52,
                gamma=0.0012,
                theta=-8.0,
                vega=11.0,
                spot=24510.0,
            )
        ]
        monkeypatch.setattr("market.options.get_options_chain", lambda sym, **kw: fake_chain)
        monkeypatch.setattr("analysis.regime_governor._fresh_live_vix", lambda **kw: 14.2)

        wed = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
        res_ok = archive_active_index_option_chains(symbols=("NIFTY",), now_dt=wed)
        assert res_ok["status"] == "SUCCESS"
        assert res_ok["captured"]["NIFTY"] == 1

        # Immediate repeat is throttled
        res_th = archive_active_index_option_chains(symbols=("NIFTY",), now_dt=wed)
        assert res_th["status"] == "THROTTLED"
    finally:
        reset_oc_archiver()
        shutil.rmtree(short_dir, ignore_errors=True)


def test_proven_edge_lab_tsmom_and_orb_smoke():
    rng = np.random.default_rng(7)
    idx_d = pd.date_range("2024-01-01", periods=400, freq="B")
    rets = 0.0005 + 0.01 * rng.standard_normal(len(idx_d))
    close = 1000.0 * np.cumprod(1.0 + rets)
    daily = {
        "TESTIDX": pd.DataFrame(
            {
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": 1e6,
            },
            index=idx_d,
        )
    }
    tsm = run_vol_targeted_tsmom(daily, lookback_days=63)
    assert "blind_oos" in tsm
    assert tsm["full"]["n_days"] > 200

    # Synthetic 5m intraday series across 12 days
    rows = []
    for d in pd.date_range("2026-11-02", periods=12, freq="B"):
        base = 24000.0 + (d.day * 20.0)
        for m in range(30):
            ts = pd.Timestamp(d.year, d.month, d.day, 9, 15) + pd.Timedelta(minutes=5 * m)
            p = base + m * 6.0
            rows.append((ts, p - 2.0, p + 8.0, p - 5.0, p + 4.0, 10000.0 + (m == 0) * 15000.0))
    df5 = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).set_index(
        "ts"
    )
    orb_n = run_orb_inplay_ablation({"NIFTY": df5}, inplay_only=False)
    orb_i = run_orb_inplay_ablation({"NIFTY": df5}, inplay_only=True)
    assert orb_n["trades"] >= orb_i["trades"]


def test_sor_passive_first_mid_peg_and_ofi_abort():
    placed: list[float] = []
    cancelled: list[str] = []

    def _place(px: float, qty: int):
        placed.append(px)
        return {"order_id": "OID-1", "status": "OPEN", "filled_quantity": 0}

    def _poll(oid: str):
        return {"order_id": oid, "status": "OPEN", "filled_quantity": 0}

    def _cancel(oid: str) -> bool:
        cancelled.append(oid)
        return True

    res = execute_marketable_limit_chase(
        symbol="NSE:NIFTY26D2924500CE",
        side="BUY",
        quantity=65,
        ltp=100.0,
        bid_price=99.0,
        ask_price=101.0,
        tick_size=0.05,
        max_steps=3,
        step_interval_ms=0.0,
        passive_first=True,
        ofi_abort_fn=lambda: True,
        place_fn=_place,
        poll_fn=_poll,
        cancel_fn=_cancel,
    )
    assert placed[0] == 100.0  # mid-peg inside [99, 101], NOT crossing ask 101
    assert res.status == "ABORTED"
    assert cancelled == ["OID-1"]
