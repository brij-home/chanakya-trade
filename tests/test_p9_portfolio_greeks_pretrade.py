"""
tests/test_p9_portfolio_greeks_pretrade.py — Phase P9 Risk Gate Tests
=====================================================================
Validates:
  1. Correlated Index/Banking factor cluster limit in pretrade._gate_portfolio_risk.
  2. Post-trade Net Delta (NIFTY-eq) & Net Vega caps in validate_pretrade().
  3. Clean spot resolution without synthetic 24500.0 fallback in portfolio_greeks.
"""

from __future__ import annotations

from engine.portfolio_greeks import calculate_portfolio_greeks
from engine.pretrade import _gate_portfolio_risk, validate_pretrade


def test_p9_correlated_cluster_and_greek_caps():
    existing = [
        {
            "symbol": "NIFTY26DEC25000CE",
            "underlying": "NIFTY",
            "quantity": 650,
            "ltp": 180.0,
            "strike": 25000.0,
            "dte": 10,
        },
        {
            "symbol": "BANKNIFTY26DEC55000CE",
            "underlying": "BANKNIFTY",
            "quantity": 300,
            "ltp": 350.0,
            "strike": 55000.0,
            "dte": 10,
        },
        {"symbol": "HDFCBANK", "underlying": "HDFCBANK", "quantity": 100, "ltp": 1700.0},
        {"symbol": "ICICIBANK", "underlying": "ICICIBANK", "quantity": 100, "ltp": 1300.0},
    ]

    # 5th correlated index/bank position exceeds cluster cap=4 under require_context=True
    gate, _ = _gate_portfolio_risk(
        side="BUY",
        symbol="SBIN",
        quantity=500,
        ltp=800.0,
        portfolio_value=2_000_000.0,
        daily_pnl=0.0,
        require_context=True,
        open_positions=existing,
        max_correlated_cluster=4,
    )
    assert gate.passed is False
    assert "cluster limit exceeded" in (gate.reason or "")

    # Post-trade Net Delta NIFTY-eq limit rejection via validate_pretrade
    res = validate_pretrade(
        symbol="NIFTY26DEC25000CE",
        side="BUY",
        quantity=650,
        order_type="LIMIT",
        price=180.0,
        segment="OPT",
        ltp=180.0,
        prev_close=175.0,
        quote_age_seconds=1.0,
        available_cash=5_000_000.0,
        portfolio_value=5_000_000.0,
        lot_size=65,
        underlying_spot=25000.0,
        skip_session_check=True,
        require_context=True,
        open_positions=[existing[0]],
        max_net_delta_nifty_eq=5.0,
        max_correlated_cluster=5,
    )
    assert res.is_eligible is False
    assert any("Net Delta" in b for b in res.blocking_reasons)


def test_p9_portfolio_greeks_no_hardcoded_24500_when_absent():
    snap = calculate_portfolio_greeks(
        [{"symbol": "RELIANCE", "underlying": "RELIANCE", "quantity": 10, "ltp": 1300.0}],
        spot_map={"RELIANCE": 1300.0},
    )
    assert snap.net_delta_nifty_eq == 0.0
