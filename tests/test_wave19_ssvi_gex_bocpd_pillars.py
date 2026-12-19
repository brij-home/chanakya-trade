"""Wave 19 SSVI, Black-76 higher-order Greeks, spot-shifted GEX, BOCPD & orthogonal symmetry tests."""

from __future__ import annotations

import math

import numpy as np


def test_ssvi_calibration_and_static_no_arbitrage():
    """Calibrated SSVI preserves butterfly and calendar no-arbitrage bounds and computes parity/fwd vol."""
    from analysis.ssvi_surface import (
        calibrate_ssvi,
        compute_25d_risk_reversal_and_butterfly,
        compute_forward_volatility,
        compute_parity_forward,
        ssvi_total_variance,
    )

    fwd = compute_parity_forward(
        call_mid=250.0, put_mid=150.0, strike=24500.0, t_years=0.05, risk_free_rate=0.06
    )
    assert fwd is not None and fwd > 24600.0

    # Generate synthetic clean observations from a known arbitrage-free SSVI surface
    obs = []
    for t_y, atm_iv in ((7.0 / 365.0, 0.14), (30.0 / 365.0, 0.16)):
        theta = (atm_iv**2) * t_y
        for k in (-0.08, -0.04, 0.0, 0.04, 0.08):
            w = float(ssvi_total_variance(k, theta, rho=-0.35, eta=0.90, gamma=0.35))
            obs.append((k, t_y, theta, w))

    fit = calibrate_ssvi(obs)
    assert fit is not None
    assert fit.butterfly_arbitrage_free is True
    assert fit.calendar_arbitrage_free is True
    assert fit.rmse_total_var < 1e-4

    fwd_vol = compute_forward_volatility(7.0 / 365.0, 0.14, 30.0 / 365.0, 0.16)
    assert fwd_vol is not None and fwd_vol > 0.16
    # Calendar inversion returns None honestly
    assert compute_forward_volatility(7.0 / 365.0, 0.30, 30.0 / 365.0, 0.12) is None

    skew = compute_25d_risk_reversal_and_butterfly(iv_25c=13.0, iv_25p=17.0, iv_atm=14.0)
    assert skew["rr_25d"] == 4.0
    assert skew["bf_25d"] == 1.0


def test_black76_higher_order_greeks_match_finite_differences():
    """Analytical Black-76 vanna, charm, vomma, and zomma match central finite differences."""
    from market.option_pricing_kernel import black76_greeks_raw, black76_higher_order_greeks

    F, K, T, sig, r = 24500.0, 24800.0, 15.0 / 365.0, 0.16, 0.06
    g = black76_higher_order_greeks(F, K, T, sig, rate=r, option_type="CE")

    ds = 1e-4
    g_up = black76_greeks_raw(F, K, T, sig + ds, rate=r, option_type="CE")
    g_dn = black76_greeks_raw(F, K, T, sig - ds, rate=r, option_type="CE")
    fd_vanna = (g_up["delta"] - g_dn["delta"]) / (2.0 * ds)
    fd_vomma = ((g_up["vega"] * 100.0) - (g_dn["vega"] * 100.0)) / (2.0 * ds)
    fd_zomma = (g_up["gamma"] - g_dn["gamma"]) / (2.0 * ds)

    dt = 1e-5
    d_t_up = black76_greeks_raw(F, K, T + dt, sig, rate=r, option_type="CE")["delta"]
    d_t_dn = black76_greeks_raw(F, K, T - dt, sig, rate=r, option_type="CE")["delta"]
    fd_charm_daily = -((d_t_up - d_t_dn) / (2.0 * dt)) / 365.0

    assert abs(g["vanna"] - fd_vanna) < 1e-3
    assert abs(g["vomma"] - fd_vomma) < 1.0
    assert abs(g["zomma"] - fd_zomma) < 1e-4
    assert abs(g["charm_daily"] - fd_charm_daily) < 1e-4


def test_spot_shifted_zero_gamma_finds_true_flip_and_sensitivity_band():
    """Vectorized spot-shifted GEX locates flip across hypothetical spot grid S'."""
    from analysis.spot_shifted_gex import compute_spot_shifted_zero_gamma

    contracts = [
        {
            "strike": 24000.0,
            "option_type": "PE",
            "oi": 200000,
            "iv_decimal": 0.16,
            "t_years": 7.0 / 365.0,
            "lot_size": 65,
        },
        {
            "strike": 25000.0,
            "option_type": "CE",
            "oi": 200000,
            "iv_decimal": 0.14,
            "t_years": 7.0 / 365.0,
            "lot_size": 65,
        },
        # Invalid zero-IV contract must be skipped honestly (no 0.15 fallback)
        {
            "strike": 24500.0,
            "option_type": "CE",
            "oi": 100000,
            "iv_decimal": 0.0,
            "t_years": 7.0 / 365.0,
            "lot_size": 65,
        },
    ]
    res = compute_spot_shifted_zero_gamma(contracts, spot=24500.0)
    assert res is not None
    assert res.zero_gamma_long_call_short_put is not None
    assert 24000.0 < res.zero_gamma_long_call_short_put < 25000.0
    assert res.net_gex_cr_at_spot_short_both < 0.0
    assert "Public OI cannot identify true dealer inventory" in res.assumption_note


def test_bocpd_detects_synthetic_regime_shift_causally():
    """BOCPD flags a mean/variance regime break cleanly when distribution shifts."""
    from analysis.bocpd import run_bocpd

    rng = np.random.default_rng(7)
    calm = rng.normal(0.0, 0.2, 40).tolist()
    shock = rng.normal(4.0, 0.3, 12).tolist()

    calm_state = run_bocpd(calm)
    break_state = run_bocpd(calm + shock[:3])
    assert calm_state.status == "OK"
    assert break_state.changepoint_prob_recent > calm_state.changepoint_prob_recent
    assert break_state.regime_break_detected is True


def test_orthogonal_scoring_exact_mirror_symmetry_cb_last_and_router():
    """Exact Bull/Bear mirror symmetry, UNAVAILABLE masking, CB-last, and cost-aware routing."""
    from engine.orthogonal_scoring import compute_orthogonal_score

    bull = compute_orthogonal_score(
        direction="BULLISH",
        structure_location=0.8,
        participation_momentum=0.6,
        microstructure_flow=0.7,
        options_surface=None,  # UNAVAILABLE -> excluded, NOT imputed 0.50
        cross_asset_breadth=0.5,
        event_execution_risk=0.4,
        spot=24500.0,
        spot_sl_distance=40.0,
        live_vix=13.0,
        dte=5,
        cb_multiplier=0.75,
    )
    bear = compute_orthogonal_score(
        direction="BEARISH",
        structure_location=-0.8,
        participation_momentum=-0.6,
        microstructure_flow=-0.7,
        options_surface=None,
        cross_asset_breadth=-0.5,
        event_execution_risk=-0.4,
        spot=24500.0,
        spot_sl_distance=40.0,
        live_vix=13.0,
        dte=5,
        cb_multiplier=0.75,
    )
    assert bull.available_pillars == 5
    assert math.isclose(bull.composite_alignment, -bear.composite_alignment, abs_tol=1e-6)
    assert bull.conviction_score == bear.conviction_score
    assert bull.final_confidence == bear.final_confidence
    assert bull.final_confidence == int(round(bull.conviction_score * 0.75))
    assert bull.recommended_structure == "LONG_OPTION"

    # Elevated VIX or wide SL mandates DEBIT_SPREAD
    elev = compute_orthogonal_score(
        direction="BULLISH",
        structure_location=0.6,
        spot=24500.0,
        spot_sl_distance=40.0,
        live_vix=20.0,
        dte=5,
    )
    assert elev.recommended_structure == "DEBIT_SPREAD"

    # Toxic VPIN vetoes directional trade to NO_TRADE
    toxic = compute_orthogonal_score(
        direction="BULLISH",
        structure_location=0.9,
        vpin=0.78,
        spot=24500.0,
        live_vix=13.0,
        dte=5,
    )
    assert toxic.recommended_structure == "NO_TRADE"
    assert toxic.hard_veto_reason == "TOXIC_VPIN_0.78"

    # Positive GEX neutral maps to DEFINED_RISK_NEUTRAL
    neut = compute_orthogonal_score(
        direction="NEUTRAL",
        net_gex_regime="POSITIVE",
        bocpd_break=False,
    )
    assert neut.recommended_structure == "DEFINED_RISK_NEUTRAL"
