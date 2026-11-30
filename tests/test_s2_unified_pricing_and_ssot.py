"""Phase S2 tests: Unified Black-Scholes / Black-76 pricing kernel and symbol SSOT."""

from __future__ import annotations

import numpy as np
import pytest

from analysis.gex import _bs_charm, _bs_delta, _bs_gamma, _bs_vanna
from analysis.options import _bs_greeks_manual, black_scholes_price
from config.constants import RISK_FREE_RATE
from engine.eod_store import _clean_eod_symbol
from engine.greeks_manager import black_76_price_and_greeks, black_scholes_price_and_greeks
from engine.historical_warehouse import _clean_symbol as _clean_hist_symbol
from engine.iv_history_backfill import black76_option_price, implied_volatility_black76
from engine.options_backtest import (
    bs_charm,
    bs_delta,
    bs_gamma,
    bs_iv,
    bs_premium,
    bs_theta,
    bs_vanna,
    bs_vega,
)
from engine.options_optimizer import calculate_black_scholes_greeks
from market.instruments import strip_exchange_prefix
from market.option_pricing_kernel import (
    black76_greeks_raw,
    black_scholes_greeks_raw,
    solve_implied_vol_black76,
    solve_implied_vol_spot,
)
from market.vectorized_greeks import vectorized_black_scholes_greeks


def test_scalar_and_vectorized_pricing_kernel_parity():
    spot, strike, dte_days, sigma = 24500.0, 24600.0, 4, 0.16
    t_years = dte_days / 365.0

    for opt_type in ("CE", "PE"):
        raw = black_scholes_greeks_raw(
            spot, strike, t_years, sigma, rate=RISK_FREE_RATE, option_type=opt_type
        )
        assert black_scholes_price(
            spot, strike, t_years, RISK_FREE_RATE, sigma, opt_type
        ) == pytest.approx(raw["price"], rel=1e-9)
        assert bs_premium(spot, strike, dte_days, sigma, opt_type) == pytest.approx(
            raw["price"], rel=1e-9
        )
        assert bs_delta(spot, strike, dte_days, sigma, opt_type) == pytest.approx(
            round(raw["delta"], 4), abs=1e-4
        )
        assert bs_gamma(spot, strike, dte_days, sigma) == pytest.approx(
            round(raw["gamma"], 6), abs=1e-6
        )
        assert bs_vega(spot, strike, dte_days, sigma) == pytest.approx(
            round(raw["vega"], 4), abs=1e-4
        )
        assert bs_theta(spot, strike, dte_days, sigma, opt_type) == pytest.approx(
            round(raw["theta"], 4), abs=1e-4
        )
        assert bs_vanna(spot, strike, dte_days, sigma) == pytest.approx(
            round(raw["vanna"], 6), abs=1e-6
        )
        assert bs_charm(spot, strike, dte_days, sigma, opt_type) == pytest.approx(
            round(raw["charm"], 6), abs=1e-6
        )

        gm = black_scholes_price_and_greeks(spot, strike, t_years, RISK_FREE_RATE, sigma, opt_type)
        assert gm["delta"] == pytest.approx(round(raw["delta"], 4), abs=1e-4)
        assert gm["charm"] == pytest.approx(round(raw["charm"], 6), abs=1e-6)

        opt_g = calculate_black_scholes_greeks(spot, strike, dte_days, sigma, option_type=opt_type)
        assert opt_g.delta == pytest.approx(round(raw["delta"], 4), abs=1e-4)
        assert opt_g.rho == pytest.approx(round(raw["rho"], 4), abs=1e-4)

        vec = vectorized_black_scholes_greeks(
            spots=np.array([spot]),
            strikes=np.array([strike]),
            t_years=np.array([t_years]),
            sigmas=np.array([sigma]),
            r=RISK_FREE_RATE,
            is_call=np.array([opt_type == "CE"]),
        )
        assert float(vec["delta"][0]) == pytest.approx(raw["delta"], abs=1e-6)
        assert float(vec["gamma"][0]) == pytest.approx(raw["gamma"], abs=1e-9)
        assert float(vec["vega"][0]) == pytest.approx(raw["vega"], abs=1e-6)
        assert float(vec["vanna"][0]) == pytest.approx(raw["vanna"], abs=1e-8)


def test_gex_and_black76_adapters_delegate_consistently():
    spot, strike, dte_days, iv_pct = 24500.0, 24500.0, 3, 15.0
    sigma = iv_pct / 100.0
    t_years = dte_days / 365.0

    raw = black_scholes_greeks_raw(spot, strike, t_years, sigma, option_type="CE")
    assert _bs_gamma(spot, strike, dte_days, iv_pct) == pytest.approx(raw["gamma"], rel=1e-9)
    assert _bs_vanna(spot, strike, dte_days, iv_pct) == pytest.approx(
        raw["vanna"] * 100.0, rel=1e-9
    )
    assert _bs_delta(spot, strike, dte_days, iv_pct, True) == pytest.approx(raw["delta"], rel=1e-9)
    assert _bs_charm(spot, strike, dte_days, iv_pct, False) == pytest.approx(
        _bs_charm(spot, strike, dte_days, iv_pct, True), rel=1e-9
    )

    fwd = 24600.0
    b76_raw = black76_greeks_raw(fwd, strike, 7.0 / 365.0, 0.18, option_type="PE")
    b76_gm = black_76_price_and_greeks(fwd, strike, 7.0 / 365.0, volatility=0.18, option_type="PE")
    assert b76_gm["price"] == pytest.approx(max(0.05, round(b76_raw["price"], 2)), abs=1e-6)
    assert b76_gm["delta"] == pytest.approx(round(b76_raw["delta"], 4), abs=1e-6)

    px76 = black76_option_price(fwd, strike, 7.0, 0.18, option_type="PE")
    inv76 = solve_implied_vol_black76(px76, fwd, strike, 7.0, option_type="PE")
    assert inv76 == pytest.approx(0.18, abs=1e-4)
    assert implied_volatility_black76(px76, fwd, strike, 7.0, option_type="PE") == pytest.approx(
        inv76, abs=1e-6
    )

    spot_px = black_scholes_price(spot, 24600.0, 5.0 / 365.0, RISK_FREE_RATE, 0.17, "CE")
    inv_spot = solve_implied_vol_spot(spot_px, spot, 24600.0, 5.0, option_type="CE")
    assert inv_spot == pytest.approx(0.17, abs=1e-3)
    assert bs_iv(spot_px, spot, 24600.0, 5, "CE") == pytest.approx(inv_spot, abs=1e-4)
    g_man = _bs_greeks_manual(spot, 24600.0, 5.0 / 365.0, RISK_FREE_RATE, spot_px, "CE")
    assert g_man.iv == pytest.approx(0.17, abs=1e-3)


def test_unified_strip_exchange_prefix_matches_storage_stores():
    assert strip_exchange_prefix("NSE:RELIANCE-EQ") == "RELIANCE-EQ"
    assert _clean_eod_symbol("NSE:INFY.NS") == "INFY"
    assert _clean_eod_symbol("^NSEI") == "NSEI"
    assert _clean_hist_symbol("MCX:GOLD/MINI") == "GOLD_MINI"
