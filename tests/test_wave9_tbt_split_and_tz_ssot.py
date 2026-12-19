"""
tests/test_wave9_tbt_split_and_tz_ssot.py
─────────────────────────────────────────
Wave 9 verification:
1. TbtSocketWorker, build_sentinel_decision_intel, and get_realtime_orderbook_greeks
   are extracted into < 800L modules and re-exported identically by market.fyers_tbt_manager.
2. Zero timezone-naive fallback calls in fyers_tbt_manager, crypto_options, disk_cache,
   risk_limits, or trade_plan.
3. Zero hardcoded dtime(15, 30) fallback in fyers_tbt_manager.get_market_session().
4. app/main.py routes fatal errors through logger.exception rather than stderr tracebacks.
"""

from __future__ import annotations

import pathlib
import re


def test_wave9_tbt_submodules_reexported_and_sized():
    import market.fyers_tbt_manager as tbt_mgr
    from market import tbt_intel, tbt_socket_worker

    assert tbt_mgr.TbtSocketWorker is tbt_socket_worker.TbtSocketWorker
    assert tbt_mgr.build_sentinel_decision_intel is tbt_intel.build_sentinel_decision_intel
    assert tbt_mgr.get_realtime_orderbook_greeks is tbt_intel.get_realtime_orderbook_greeks

    for rel in ("market/tbt_socket_worker.py", "market/tbt_intel.py"):
        n = len(pathlib.Path(rel).read_text(encoding="utf-8").splitlines())
        assert n < 800, f"{rel} exceeded 800 lines: {n}"


def test_wave9_tz_and_schedule_hygiene():
    naive_rx = re.compile(r"datetime\.now\(\s*\)")
    for rel in (
        "market/fyers_tbt_manager.py",
        "market/crypto_options.py",
        "market/disk_cache.py",
    ):
        src = pathlib.Path(rel).read_text(encoding="utf-8")
        assert not naive_rx.search(src), f"Timezone-naive clock call left in {rel}"

    tbt_src = pathlib.Path("market/fyers_tbt_manager.py").read_text(encoding="utf-8")
    assert "else dtime(15, 30)" not in tbt_src
    assert "else dtime(23, 55)" not in tbt_src

    main_src = pathlib.Path("app/main.py").read_text(encoding="utf-8")
    assert "traceback.print_exc" not in main_src
    assert "logger.exception" in main_src

    rl_src = pathlib.Path("engine/risk_limits.py").read_text(encoding="utf-8")
    assert "datetime.now(IST_ZONE).isoformat()" in rl_src

    tp_src = pathlib.Path("engine/trade_plan.py").read_text(encoding="utf-8")
    assert "ref_dt or datetime.now(IST)" in tp_src


def test_wave9_disk_cache_roundtrip_uses_utc_timestamp(tmp_path):
    from datetime import datetime

    from market.disk_cache import load_cache, save_cache

    save_cache("wave9_probe", [{"ok": True}], cache_dir=tmp_path)
    data, saved_at = load_cache("wave9_probe", cache_dir=tmp_path)
    assert data == [{"ok": True}]
    assert isinstance(saved_at, datetime)
    assert saved_at.tzinfo is not None
