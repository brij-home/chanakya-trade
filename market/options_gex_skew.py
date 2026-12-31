"""
market/options_gex_skew.py
──────────────────────────
Institutional Dealer Gamma/Delta Exposure (GEX/DEX) and Options IV Skew
analytics extracted from `market/options.py` to shrink the module while
preserving all public facade imports.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any, Optional

logger = logging.getLogger("market.options")


def _field(c: Any, key: str, default: Any = None) -> Any:
    """Extract an attribute from an object or a key from a dictionary."""
    if c is None:
        return default
    if isinstance(c, dict):
        return c.get(key, default)
    return getattr(c, key, default)


def compute_chain_gex(
    chain: list[Any],
    spot: float,
    underlying: Optional[str] = None,
    lot_size: Optional[int] = None,
) -> dict[str, Any]:
    """
    Computes Institutional Dealer Gamma Exposure (GEX) and Dealer Delta Exposure (DEX)
    across an options surface, delegating to vectorized evaluation when available.
    """
    if spot <= 0 or not chain:
        return {
            "net_gex": 0.0,
            "call_gex": 0.0,
            "put_gex": 0.0,
            "gamma_regime": "NEUTRAL",
            "gex_flip_strike": 0.0,
            "is_acceleration_zone": False,
            "contracts_analyzed": 0,
        }

    resolved_lot = lot_size
    if not resolved_lot or resolved_lot <= 0:
        if underlying:
            try:
                from engine.position_sizer import get_lot_size

                _c0 = chain[0]
                _chain_exp = _field(_c0, "expiry_date") or _field(_c0, "expiry")
                resolved_lot = get_lot_size(underlying, expiry_date=_chain_exp) or 1
            except Exception as exc_lot:
                logger.debug("[market.options] GEX lot lookup fallback: %s", exc_lot)
                resolved_lot = 1
        else:
            resolved_lot = 1

    try:
        from market.vectorized_greeks import vectorized_compute_gex

        return vectorized_compute_gex(
            chain, spot=spot, lot_size=resolved_lot, underlying=underlying or ""
        )
    except Exception as e_vec:
        logger.debug("[market.options] Vectorized GEX fallback to scalar loop: %s", e_vec)

    strike_gex: dict[float, float] = defaultdict(float)
    strike_call_gex: dict[float, float] = defaultdict(float)
    strike_put_gex: dict[float, float] = defaultdict(float)
    strike_dex: dict[float, float] = defaultdict(float)
    total_call_gex = 0.0
    total_put_gex = 0.0
    total_call_dex = 0.0
    total_put_dex = 0.0
    analyzed_count = 0
    now = datetime.now(timezone.utc)

    from config.constants import IST, RISK_FREE_RATE
    from market.option_pricing_kernel import black_scholes_greeks_raw
    from market.rule_schedule import derivative_close

    _exp_clean_und = (
        str(underlying or "").upper().replace("NSE:", "").replace("BSE:", "").split(":")[0].strip()
    )
    _exp_is_idx = _exp_clean_und in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    )

    for c in chain:
        strike = float(_field(c, "strike", 0.0) or 0.0)
        opt_type = str(_field(c, "option_type", "") or "").upper()
        oi = int(_field(c, "oi", 0) or _field(c, "open_interest", 0) or 0)
        iv = float(_field(c, "iv", 0.0) or 0.0)
        gamma_val = float(_field(c, "gamma", 0.0) or 0.0)
        exp_str = str(_field(c, "expiry", "") or "")

        if strike <= 0 or oi <= 0 or opt_type not in ("CE", "PE"):
            continue

        t_years = 4.0 / 365.25
        if exp_str:
            now_ist = now.astimezone(IST)
            for fmt in ("%Y-%m-%d", "%d%b%y", "%d%b%Y", "%d-%b-%Y"):
                try:
                    exp_naive = datetime.strptime(exp_str.strip().upper(), fmt)
                    exp_close = derivative_close(exp_naive.date(), expiring_index=_exp_is_idx)
                    exp_dt = exp_naive.replace(
                        hour=exp_close.hour, minute=exp_close.minute, tzinfo=IST
                    )
                    t_days = max(0.05, (exp_dt - now_ist).total_seconds() / 86400.0)
                    t_years = t_days / 365.25
                    break
                except (ValueError, TypeError) as e:
                    logger.debug("[market.options] Exp parsing suppressed: %s", e)

        sigma = max(0.08, min(2.5, iv / 100.0)) if iv > 0 else 0.0
        kernel_g = None
        if spot > 0 and strike > 0 and sigma > 0:
            try:
                kernel_g = black_scholes_greeks_raw(
                    spot,
                    strike,
                    t_years,
                    sigma,
                    rate=RISK_FREE_RATE,
                    option_type=opt_type,
                    min_t=1e-6,
                    min_sigma=0.05,
                )
                if gamma_val <= 0:
                    gamma_val = kernel_g["gamma"]
            except (ValueError, ZeroDivisionError, OverflowError):
                kernel_g = None
                if gamma_val <= 0:
                    gamma_val = 0.0

        if gamma_val <= 0:
            continue

        notional_gamma = gamma_val * (spot**2) * 0.01 * oi * resolved_lot
        if kernel_g is not None:
            dex_cr = (-kernel_g["delta"] * spot * oi * resolved_lot) / 1e7
        else:
            dex_cr = 0.0

        if opt_type == "CE":
            total_call_gex += notional_gamma
            strike_gex[strike] += notional_gamma
            strike_call_gex[strike] += notional_gamma
            total_call_dex += dex_cr
            strike_dex[strike] += dex_cr
        else:
            total_put_gex += notional_gamma
            strike_gex[strike] -= notional_gamma
            strike_put_gex[strike] += notional_gamma
            total_put_dex += dex_cr
            strike_dex[strike] += dex_cr

        analyzed_count += 1

    net_gex = total_call_gex - total_put_gex
    call_wall = max(strike_call_gex.items(), key=lambda x: x[1])[0] if strike_call_gex else spot
    put_wall = max(strike_put_gex.items(), key=lambda x: x[1])[0] if strike_put_gex else spot

    cum_gex = 0.0
    flip_strike = spot
    for s in sorted(strike_gex.keys()):
        cum_gex += strike_gex[s]
        if cum_gex >= 0:
            flip_strike = s
            break
    gex_flip_method = "CUMULATIVE_STRIKE_FALLBACK"
    zero_gamma_short_both: Optional[float] = None
    spot_shifted_summary: Optional[dict[str, Any]] = None
    try:
        from analysis.spot_shifted_gex import compute_spot_shifted_zero_gamma

        ss_contracts = [
            {
                "strike": float(_field(c, "strike", 0.0) or 0.0),
                "option_type": str(_field(c, "option_type", "") or "").upper(),
                "oi": float(_field(c, "oi", 0) or _field(c, "open_interest", 0) or 0),
                "iv_decimal": (
                    float(_field(c, "iv", 0.0) or 0.0) / 100.0
                    if float(_field(c, "iv", 0.0) or 0.0) > 2.0
                    else float(_field(c, "iv", 0.0) or 0.0)
                ),
                "t_years": 4.0 / 365.25,
                "lot_size": float(resolved_lot),
            }
            for c in chain
        ]
        ss_res = compute_spot_shifted_zero_gamma(ss_contracts, spot, risk_free_rate=RISK_FREE_RATE)
        if ss_res is not None:
            spot_shifted_summary = ss_res.to_dict()
            zero_gamma_short_both = ss_res.zero_gamma_short_both
            if ss_res.zero_gamma_long_call_short_put is not None:
                flip_strike = float(ss_res.zero_gamma_long_call_short_put)
                gex_flip_method = "SPOT_SHIFTED_BS_GRID"
    except Exception as exc_ss:
        logger.debug("[market.options] Spot-shifted GEX delegation skipped: %s", exc_ss)

    is_acceleration = net_gex < 0 or (net_gex >= 0 and spot < flip_strike)
    regime = "NEGATIVE_GAMMA_ACCELERATION" if is_acceleration else "POSITIVE_GAMMA_PIN"

    net_dex = total_call_dex + total_put_dex
    dex_regime = (
        "DEALER_NET_LONG_DELTA"
        if net_dex > 25.0
        else ("DEALER_NET_SHORT_DELTA" if net_dex < -25.0 else "DEALER_DELTA_NEUTRAL")
    )

    cum_dex = 0.0
    dex_neutral_strike = spot
    for s in sorted(strike_dex.keys()):
        cum_dex += strike_dex[s]
        if cum_dex >= 0:
            dex_neutral_strike = s
            break

    return {
        "net_gex": round(net_gex, 2),
        "call_gex": round(total_call_gex, 2),
        "put_gex": round(total_put_gex, 2),
        "net_gex_cr": round(net_gex / 1e7, 4),
        "call_gex_cr": round(total_call_gex / 1e7, 4),
        "put_gex_cr": round(total_put_gex / 1e7, 4),
        "gex_unit": "INR_RAW_LEGACY_USE_CR_FIELDS",
        "gex_assumption": "DEALER_LONG_CALL_SHORT_PUT_PROXY",
        "dex_vanna_charm_assumption": "DEALER_SHORT_BOTH_SIDES_PROXY",
        "call_wall": round(call_wall, 2),
        "put_wall": round(put_wall, 2),
        "gamma_regime": regime,
        "gex_flip_strike": round(flip_strike, 2),
        "gex_flip_method": gex_flip_method,
        "zero_gamma_short_both": zero_gamma_short_both,
        "spot_shifted_gex": spot_shifted_summary,
        "is_acceleration_zone": bool(is_acceleration),
        "net_dex": round(net_dex, 2),
        "call_dex": round(total_call_dex, 2),
        "put_dex": round(total_put_dex, 2),
        "dex_regime": dex_regime,
        "dex_neutral_strike": round(dex_neutral_strike, 2),
        "contracts_analyzed": analyzed_count,
    }


def compute_options_iv_skew(
    chain: list[Any],
    spot: float,
    underlying: Optional[str] = None,
) -> dict[str, Any]:
    """
    Computes real-time Options IV Skew across Call vs Put surface.
    """
    if not chain or spot <= 0:
        return {
            "status": "UNAVAILABLE",
            "atm_strike": 0.0,
            "atm_call_iv": 0.0,
            "atm_put_iv": 0.0,
            "atm_skew": 0.0,
            "regime": "BALANCED_SYMMETRIC",
            "spread_pricing_edge": "Normal symmetric pricing",
        }

    clean_und = (
        (underlying or "")
        .replace("NSE:", "")
        .replace("NFO:", "")
        .replace("BSE:", "")
        .strip()
        .upper()
    )

    try:
        from market.symbol_master import get_strike_step

        step = float(get_strike_step(clean_und, spot=spot))
        if step <= 0:
            step = 50.0
    except Exception:
        if clean_und in ("BANKNIFTY", "SENSEX", "BANKEX"):
            step = 100.0
        elif clean_und in ("NIFTY", "FINNIFTY"):
            step = 50.0
        elif clean_und == "MIDCPNIFTY":
            step = 25.0
        else:
            step = 50.0 if spot >= 2500 else (20.0 if spot >= 1000 else 10.0)

    atm_strike = round(spot / step) * step

    calls = {
        float(_field(c, "strike", 0.0) or 0.0): c
        for c in chain
        if _field(c, "option_type", "") == "CE"
    }
    puts = {
        float(_field(c, "strike", 0.0) or 0.0): c
        for c in chain
        if _field(c, "option_type", "") == "PE"
    }

    atm_c = calls.get(atm_strike)
    atm_p = puts.get(atm_strike)
    atm_c_iv = float(_field(atm_c, "iv", 0.0) or 0.0)
    atm_p_iv = float(_field(atm_p, "iv", 0.0) or 0.0)

    dte_val = 7
    exp_str = _field(atm_c or atm_p, "expiry", None)
    if exp_str:
        try:
            from config.constants import IST

            exp_d = date.fromisoformat(str(exp_str)[:10])
            dte_val = max(1, (exp_d - datetime.now(IST).date()).days)
        except (ValueError, TypeError):
            dte_val = 7

    from engine.options_backtest import bs_iv

    if atm_c_iv <= 0:
        nearby_c = [
            c for c in chain if _field(c, "option_type", "") == "CE" and _field(c, "iv", 0.0)
        ]
        if nearby_c:
            nearby_c.sort(key=lambda c: abs(float(_field(c, "strike", 0.0) or 0.0) - spot))
            atm_c_iv = float(_field(nearby_c[0], "iv", 0.0) or 0.0)
        elif atm_c and float(_field(atm_c, "last_price", 0.0) or 0.0) > 0:
            c_px = float(_field(atm_c, "last_price", 0.0))
            solved_c = bs_iv(c_px, spot, atm_strike, dte_val, "CE")
            if solved_c:
                atm_c_iv = round(solved_c * 100.0, 2)

    if atm_p_iv <= 0:
        nearby_p = [
            c for c in chain if _field(c, "option_type", "") == "PE" and _field(c, "iv", 0.0)
        ]
        if nearby_p:
            nearby_p.sort(key=lambda c: abs(float(_field(c, "strike", 0.0) or 0.0) - spot))
            atm_p_iv = float(_field(nearby_p[0], "iv", 0.0) or 0.0)
        elif atm_p and float(_field(atm_p, "last_price", 0.0) or 0.0) > 0:
            p_px = float(_field(atm_p, "last_price", 0.0))
            solved_p = bs_iv(p_px, spot, atm_strike, dte_val, "PE")
            if solved_p:
                atm_p_iv = round(solved_p * 100.0, 2)

    if atm_c_iv <= 0 or atm_p_iv <= 0:
        return {
            "status": "UNAVAILABLE",
            "atm_strike": atm_strike,
            "atm_call_iv": atm_c_iv,
            "atm_put_iv": atm_p_iv,
            "atm_skew": None,
            "otm_call_iv": 0.0,
            "otm_put_iv": 0.0,
            "wing_skew": None,
            "skew_25d": None,
            "regime": "UNAVAILABLE",
            "spread_pricing_edge": "IV surface data unavailable for underlying",
            "is_call_skew_elevated": False,
            "is_put_skew_elevated": False,
        }

    atm_skew = round(atm_c_iv - atm_p_iv, 2)

    otm_c_strike = atm_strike + (step * 2)
    otm_p_strike = max(step, atm_strike - (step * 2))
    otm_c = calls.get(otm_c_strike)
    otm_p = puts.get(otm_p_strike)
    otm_c_iv = float(_field(otm_c, "iv", 0.0) or 0.0)
    otm_p_iv = float(_field(otm_p, "iv", 0.0) or 0.0)

    if otm_c_iv <= 0 and otm_c and float(_field(otm_c, "last_price", 0.0) or 0.0) > 0:
        otm_c_px = float(_field(otm_c, "last_price", 0.0))
        solved_otm_c = bs_iv(otm_c_px, spot, otm_c_strike, dte_val, "CE")
        if solved_otm_c:
            otm_c_iv = round(solved_otm_c * 100.0, 2)

    if otm_p_iv <= 0 and otm_p and float(_field(otm_p, "last_price", 0.0) or 0.0) > 0:
        otm_p_px = float(_field(otm_p, "last_price", 0.0))
        solved_otm_p = bs_iv(otm_p_px, spot, otm_p_strike, dte_val, "PE")
        if solved_otm_p:
            otm_p_iv = round(solved_otm_p * 100.0, 2)

    # Note: wing_skew is (OTM Call IV - OTM Put IV); negative = put wing richer (normal equity/index skew).
    # calculate_25delta_skew uses the institutional Put - Call convention (positive = put wing richer).
    wing_skew = round(otm_c_iv - otm_p_iv, 2) if (otm_c_iv > 0 and otm_p_iv > 0) else 0.0

    from engine.iv_surface import calculate_25delta_skew

    avg_atm_iv = (
        (atm_c_iv + atm_p_iv) / 2.0
        if (atm_c_iv > 0 and atm_p_iv > 0)
        else (atm_c_iv or atm_p_iv or 0.0)
    )
    skew_25d = calculate_25delta_skew(
        iv_25d_put=otm_p_iv,
        iv_25d_call=otm_c_iv,
        atm_iv=avg_atm_iv,
    )

    if atm_skew >= 1.8:
        regime = "INSTITUTIONAL_CALL_SQUEEZE"
        edge = "Bull Call Spreads underpriced: expensive OTM call leg funds cheap ATM call."
    elif atm_skew <= -3.5:
        regime = "DOWNSIDE_CRASH_PANIC"
        edge = (
            "Bear Put Spreads / 1x2 Ratio Spreads underpriced: expensive OTM put leg funds trade."
        )
    else:
        regime = "BALANCED_SYMMETRIC"
        edge = "Symmetric balanced pricing across options surface."

    return {
        "status": "ACTIVE",
        "atm_strike": atm_strike,
        "atm_call_iv": atm_c_iv,
        "atm_put_iv": atm_p_iv,
        "atm_skew": atm_skew,
        "otm_call_iv": otm_c_iv,
        "otm_put_iv": otm_p_iv,
        "wing_skew": wing_skew,
        "wing_skew_definition": "otm_call_iv_minus_otm_put_iv (negative = put wing richer)",
        "skew_25d": skew_25d,
        "regime": regime,
        "spread_pricing_edge": edge,
        "is_call_skew_elevated": atm_skew >= 1.8,
        "is_put_skew_elevated": atm_skew <= -3.5,
    }
