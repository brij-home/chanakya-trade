"""Unit tests for strictly causal alpha.uptrend_panic_scanner."""

from __future__ import annotations

import pandas as pd

from alpha.uptrend_panic_scanner import scan_uptrend_panic_from_bars


def _make_uptrend_bars(last_3d_drop_pct: float = 0.0, *, start: float = 100.0) -> pd.DataFrame:
    dates = pd.bdate_range("2026-01-01", periods=220)
    closes = [start + 0.25 * i for i in range(220)]
    if last_3d_drop_pct != 0.0:
        closes[-1] = closes[-4] * (1.0 + last_3d_drop_pct / 100.0)
    highs = [c * 1.01 for c in closes]
    lows = [c * 0.99 for c in closes]
    return pd.DataFrame(
        {
            "date": [d.strftime("%Y-%m-%d") for d in dates],
            "high": highs,
            "low": lows,
            "close": closes,
        }
    )


def _ok_compliance(symbol: str, session_date: str) -> dict:
    return {
        "fno_eligible": True,
        "lot_size": 250,
        "ban_status": "NOT_BANNED",
        "mwpl_tier": "NORMAL",
        "mwpl_utilization_pct": 42.0,
        "event_shield_blocked": False,
        "event_shield_reasons": [],
    }


def test_uptrend_panic_triggers_high_confluence_and_blocks_banned():
    bars = {
        "AAA": _make_uptrend_bars(-6.5),  # High confluence with delivery spike
        "BBB": _make_uptrend_bars(-6.5),  # Trigger with churn caution
        "CCC": _make_uptrend_bars(-6.5),  # Blocked by F&O ban
        "DDD": _make_uptrend_bars(-1.0),  # Below watch threshold
    }

    def _comp(sym: str, _d: str) -> dict:
        out = _ok_compliance(sym, _d)
        if sym == "CCC":
            out["ban_status"] = "BANNED"
            out["event_shield_blocked"] = True
            out["event_shield_reasons"] = ["NSE_FNO_BAN_ACTIVE"]
        return out

    res = scan_uptrend_panic_from_bars(
        bars,
        delivery_by_symbol={"AAA": (68.0, 2.6), "BBB": (28.0, -2.1), "CCC": (70.0, 3.0)},
        compliance_fn=_comp,
    )
    assert res.status == "OK"
    assert res.fno_universe_scanned == 4
    assert [c.symbol for c in res.high_confluence] == ["AAA"]
    assert [c.symbol for c in res.triggers] == ["BBB"]
    assert res.triggers[0].low_delivery_churn_caution is True
    assert [c.symbol for c in res.blocked_compliance] == ["CCC"]
    c = res.high_confluence[0]
    assert c.sl_ref < c.entry_ref < c.no_chase_boundary < c.t1_ref < c.t2_ref < c.runner_ref
    assert c.lot_size == 250


def test_downtrend_never_triggers_even_on_huge_flush():
    dates = pd.bdate_range("2026-01-01", periods=220)
    closes = [300.0 - 0.5 * i for i in range(220)]
    closes[-1] = closes[-4] * 0.90
    df = pd.DataFrame(
        {
            "date": [d.strftime("%Y-%m-%d") for d in dates],
            "high": [c * 1.01 for c in closes],
            "low": [c * 0.99 for c in closes],
            "close": closes,
        }
    )
    res = scan_uptrend_panic_from_bars({"DOWN": df}, compliance_fn=_ok_compliance)
    assert res.status == "OK"
    assert res.high_confluence == []
    assert res.triggers == []
    assert res.watch_list == []
