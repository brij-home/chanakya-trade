"""
engine/iv_surface_core.py
─────────────────────────
Core constant-tenor implied volatility surface, carry-adjusted forward extraction,
Yang-Zhang realized volatility, 25-Delta skew & authentic IV Rank computations.
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass
from datetime import date as dt_date, datetime, time as dtime
from typing import Any, Optional

import numpy as np
import pandas as pd

from config.constants import FNO_INDEX_ROOTS, IST, RISK_FREE_RATE

logger = logging.getLogger(__name__)


@dataclass
class IVSurfaceSnapshot:
    """Authentic constant-tenor implied volatility surface observation."""

    symbol: str
    as_of: str
    status: str  # "AVAILABLE" | "UNAVAILABLE" | "DEGRADED"
    atm_iv_30d: Optional[float] = None
    atm_iv_7d: Optional[float] = None
    skew_25d: Optional[float] = None
    term_structure_slope: Optional[float] = None
    realized_vol_20d: Optional[float] = None
    vrp: Optional[float] = None
    iv_rank: Optional[float] = None
    iv_percentile: Optional[float] = None
    iv_rank_depth_status: str = "UNAVAILABLE"
    sample_count: int = 0
    near_expiry: Optional[str] = None
    next_expiry: Optional[str] = None
    near_dte: Optional[int] = None
    next_dte: Optional[int] = None
    unavailability_reason: Optional[str] = None
    source_provenance: str = "LIVE_CHAIN"
    term_structure_status: str = (
        "UNAVAILABLE"  # "CONSTANT_TENOR_2EXP" | "SINGLE_EXPIRY_FALLBACK" | "UNAVAILABLE"
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_carry_adjusted_forward(
    spot: float,
    t_years: float,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Compute cost-of-carry forward anchor F = S * exp(r * T)."""
    if spot <= 0:
        return 0.0
    t_eff = max(0.0, float(t_years))
    return float(spot) * math.exp(float(rate) * t_eff)


def interpolate_constant_tenor_variance(
    sigma_1: float,
    dte_1: float,
    sigma_2: float,
    dte_2: float,
    *,
    target_dte: int = 30,
) -> float:
    """
    Interpolate constant-tenor annualized implied volatility across two tenors
    using calendar variance weighting around `target_dte`.
    """
    t_days = max(1, int(target_dte))
    d1 = max(0.25, float(dte_1)) if float(dte_1) == 0.0 else float(dte_1)
    d2 = max(0.25, float(dte_2)) if float(dte_2) == 0.0 else float(dte_2)
    if d1 <= 0 or d2 <= 0 or sigma_1 <= 0 or sigma_2 <= 0:
        return 0.0

    if abs(d1 - d2) < 1e-6:
        return float(sigma_1)

    if d1 > d2:
        sigma_1, sigma_2 = sigma_2, sigma_1
        d1, d2 = d2, d1

    if abs(d1 - t_days) < 1e-6:
        return float(sigma_1)
    if abs(d2 - t_days) < 1e-6:
        return float(sigma_2)

    if d1 < t_days < d2:
        weight_1 = (d2 - t_days) / (d2 - d1)
        weight_2 = (t_days - d1) / (d2 - d1)
        var_1 = (sigma_1**2) * (d1 / float(t_days))
        var_2 = (sigma_2**2) * (d2 / float(t_days))
        var_t = weight_1 * var_1 + weight_2 * var_2
        return math.sqrt(max(0.0, var_t))

    if d1 > t_days:
        return float(sigma_1)
    return float(sigma_2)


def interpolate_constant_30d_variance(
    sigma_1: float,
    dte_1: float,
    sigma_2: float,
    dte_2: float,
) -> float:
    """Interpolate constant 30-day annualized implied volatility across two tenors."""
    return interpolate_constant_tenor_variance(
        sigma_1,
        dte_1,
        sigma_2,
        dte_2,
        target_dte=30,
    )


def compute_realized_volatility_yang_zhang(
    ohlcv_df: Optional[pd.DataFrame],
    window: int = 20,
    *,
    in_percent: bool = True,
) -> Optional[float]:
    """Compute annualized Yang-Zhang realized volatility from OHLC bars (never IV Rank)."""
    if ohlcv_df is None or not isinstance(ohlcv_df, pd.DataFrame) or len(ohlcv_df) < window + 1:
        return None

    col_map = {str(c).lower(): c for c in ohlcv_df.columns}
    if not {"open", "high", "low", "close"}.issubset(col_map):
        return None

    o = pd.to_numeric(ohlcv_df[col_map["open"]], errors="coerce").astype(float)
    h = pd.to_numeric(ohlcv_df[col_map["high"]], errors="coerce").astype(float)
    low_s = pd.to_numeric(ohlcv_df[col_map["low"]], errors="coerce").astype(float)
    c = pd.to_numeric(ohlcv_df[col_map["close"]], errors="coerce").astype(float)
    prev_c = c.shift(1)

    valid = (o > 0) & (h > 0) & (low_s > 0) & (c > 0) & (prev_c > 0) & (h >= low_s)
    if int(valid.sum()) < window:
        return None

    o = o[valid].tail(window)
    h = h[valid].tail(window)
    low_s = low_s[valid].tail(window)
    c = c[valid].tail(window)
    prev_c = prev_c[valid].tail(window)

    n = len(c)
    if n < 5:
        return None

    log_ho = np.log(h / o)
    log_lo = np.log(low_s / o)
    log_co = np.log(c / o)
    log_oc = np.log(o / prev_c)
    log_hc = np.log(h / c)
    log_lc = np.log(low_s / c)

    rs_var = float(np.mean(log_ho * log_hc + log_lo * log_lc))
    oc_var = float(np.var(log_oc, ddof=1)) if n > 1 else 0.0
    cc_var = float(np.var(log_co, ddof=1)) if n > 1 else 0.0
    k = 0.34 / (1.34 + (n + 1.0) / max(1.0, n - 1.0))
    yz_var = max(0.0, oc_var + k * cc_var + (1.0 - k) * rs_var)
    ann_rv = math.sqrt(yz_var * 252.0)
    if not math.isfinite(ann_rv) or ann_rv <= 0:
        return None
    return round(ann_rv * 100.0 if in_percent else ann_rv, 4)


def compute_symbol_realized_vol_20d(
    symbol: str,
    ohlcv_daily: Optional[pd.DataFrame] = None,
) -> Optional[float]:
    """Compute 20-day Yang-Zhang realized volatility (%) from daily or resampled warehouse bars."""
    if ohlcv_daily is not None and not ohlcv_daily.empty:
        rv = compute_realized_volatility_yang_zhang(ohlcv_daily, window=20, in_percent=True)
        if rv is not None:
            return rv
    try:
        from engine.alert_identity import canonical_alert_symbol
        from engine.historical_warehouse import historical_warehouse

        clean = canonical_alert_symbol(symbol).upper()
        day_df = historical_warehouse.load_bars(clean, interval="day")
        if day_df is None or len(day_df) < 21:
            bars_5m = historical_warehouse.load_bars(clean, interval="5m")
            if (
                bars_5m is not None
                and not bars_5m.empty
                and isinstance(bars_5m.index, pd.DatetimeIndex)
            ):
                day_df = (
                    bars_5m.resample("D")
                    .agg(
                        {
                            "open": "first",
                            "high": "max",
                            "low": "min",
                            "close": "last",
                            "volume": "sum",
                        }
                    )
                    .dropna()
                )
        if day_df is not None and len(day_df) >= 21:
            return compute_realized_volatility_yang_zhang(day_df, window=20, in_percent=True)
    except Exception as e_rv:
        logger.debug(f"[iv_surface] Warehouse RV20 lookup skipped for {symbol}: {e_rv}")
    return None


MAX_ABS_SKEW_25D: float = 2.0
MAX_ABS_TERM_SLOPE: float = 40.0


def sanitize_skew_and_slope(
    skew_25d: Optional[float],
    term_structure_slope: Optional[float],
) -> tuple[Optional[float], Optional[float]]:
    """Null non-finite or extreme wing/term-structure anomalies beyond SSOT bounds."""
    skew_out = float(skew_25d) if skew_25d is not None else None
    if skew_out is not None and (not math.isfinite(skew_out) or abs(skew_out) > MAX_ABS_SKEW_25D):
        skew_out = None
    slope_out = float(term_structure_slope) if term_structure_slope is not None else None
    if slope_out is not None and (
        not math.isfinite(slope_out) or abs(slope_out) > MAX_ABS_TERM_SLOPE
    ):
        slope_out = None
    return skew_out, slope_out


def calculate_25delta_skew(
    iv_25d_put: float,
    iv_25d_call: float,
    atm_iv: float,
) -> Optional[float]:
    """
    Normalized 25-Delta Risk Reversal Skew: (IV_25P - IV_25C) / ATM_IV.
    Positive value indicates put demand / downside tail protection.
    Returns None for non-finite or extreme wing anomalies (|skew| > MAX_ABS_SKEW_25D).
    """
    if atm_iv <= 0 or iv_25d_put <= 0 or iv_25d_call <= 0:
        return None
    val = (iv_25d_put - iv_25d_call) / atm_iv
    if not math.isfinite(val) or abs(val) > MAX_ABS_SKEW_25D:
        return None
    return round(val, 4)


def compute_iv_rank_and_percentile(
    current_iv: float,
    historical_iv_series: list[float] | np.ndarray | pd.Series,
    min_samples: int = 20,
) -> tuple[Optional[float], Optional[float], int]:
    """
    Calculates authentic IV Rank and IV Percentile over an empirical time series.
    Returns (None, None, count) if historical samples < min_samples.
    """
    if not isinstance(historical_iv_series, (list, np.ndarray, pd.Series)):
        return None, None, 0

    clean_samples = [
        float(x)
        for x in historical_iv_series
        if isinstance(x, (int, float)) and math.isfinite(x) and x > 0
    ]
    count = len(clean_samples)
    if count < min_samples or current_iv <= 0:
        return None, None, count

    min_iv = min(clean_samples)
    max_iv = max(clean_samples)
    if max_iv <= min_iv:
        return None, None, count

    iv_rank = max(0.0, min(100.0, ((current_iv - min_iv) / (max_iv - min_iv)) * 100.0))
    less_count = sum(1 for x in clean_samples if x < current_iv)
    iv_percentile = (less_count / count) * 100.0
    return round(iv_rank, 1), round(iv_percentile, 1), count


def build_iv_surface_snapshot(
    symbol: str,
    near_atm_iv: Optional[float] = None,
    near_dte: Optional[int] = None,
    next_atm_iv: Optional[float] = None,
    next_dte: Optional[int] = None,
    iv_25d_put: Optional[float] = None,
    iv_25d_call: Optional[float] = None,
    historical_30d_ivs: Optional[list[float]] = None,
    now_dt: Optional[datetime] = None,
    *,
    near_expiry: Optional[str] = None,
    next_expiry: Optional[str] = None,
    realized_vol_20d: Optional[float] = None,
    source_provenance: str = "LIVE_CHAIN",
) -> IVSurfaceSnapshot:
    """
    Constructs an authentic IVSurfaceSnapshot for an underlying symbol.
    Fails closed with status='UNAVAILABLE' if essential IV inputs are missing.
    """
    as_of_str = (now_dt or datetime.now(IST)).isoformat()

    if near_atm_iv is None or near_atm_iv <= 0 or near_dte is None or near_dte < 0:
        return IVSurfaceSnapshot(
            symbol=symbol,
            as_of=as_of_str,
            status="UNAVAILABLE",
            unavailability_reason="Near-term ATM implied volatility or DTE is missing or negative.",
        )

    eff_near_dte = 0.25 if near_dte == 0 else float(near_dte)
    has_two_tenors = (
        next_atm_iv is not None and next_atm_iv > 0 and next_dte is not None and next_dte > near_dte
    )
    if has_two_tenors:
        atm_30d = interpolate_constant_tenor_variance(
            near_atm_iv, eff_near_dte, next_atm_iv, float(next_dte), target_dte=30
        )
        atm_7d = interpolate_constant_tenor_variance(
            near_atm_iv, eff_near_dte, next_atm_iv, float(next_dte), target_dte=7
        )
        term_slope = round(float(next_atm_iv) - float(near_atm_iv), 4)
    else:
        atm_30d = float(near_atm_iv)
        atm_7d = float(near_atm_iv)
        term_slope = None

    atm_30d = round(atm_30d, 4)
    atm_7d = round(atm_7d, 4)

    skew = None
    if iv_25d_put is not None and iv_25d_call is not None:
        skew = calculate_25delta_skew(iv_25d_put, iv_25d_call, atm_30d)

    rv_out = None
    vrp_out = None
    if realized_vol_20d is not None and math.isfinite(realized_vol_20d) and realized_vol_20d > 0:
        is_pct_unit = atm_30d > 1.0
        if is_pct_unit and realized_vol_20d <= 1.0:
            rv_matched = realized_vol_20d * 100.0
        elif (not is_pct_unit) and realized_vol_20d > 1.0:
            rv_matched = realized_vol_20d / 100.0
        else:
            rv_matched = float(realized_vol_20d)
        rv_out = round(rv_matched, 4)
        vrp_out = round(atm_30d - rv_out, 4)

    ivr, ivp, count = compute_iv_rank_and_percentile(
        atm_30d,
        historical_30d_ivs or [],
        min_samples=20,
    )
    if count >= 60:
        depth_status = "CALIBRATED (>=60)"
    elif count >= 20:
        depth_status = "WARMING (20-59)"
    else:
        depth_status = "INSUFFICIENT (<20)"

    return IVSurfaceSnapshot(
        symbol=symbol,
        as_of=as_of_str,
        status="AVAILABLE",
        atm_iv_30d=atm_30d,
        atm_iv_7d=atm_7d,
        skew_25d=skew,
        term_structure_slope=term_slope,
        realized_vol_20d=rv_out,
        vrp=vrp_out,
        iv_rank=ivr,
        iv_percentile=ivp,
        iv_rank_depth_status=depth_status,
        sample_count=count,
        near_expiry=near_expiry,
        next_expiry=next_expiry,
        near_dte=near_dte,
        next_dte=next_dte,
        source_provenance=source_provenance,
        term_structure_status="CONSTANT_TENOR_2EXP" if has_two_tenors else "SINGLE_EXPIRY_FALLBACK",
    )


def extract_surface_inputs_from_chain(
    chain: list[Any],
    spot: float,
    as_of_date: Optional[Any] = None,
    *,
    underlying: str = "",
) -> dict[str, Any]:
    """Extract near/next carry-adjusted ATM IVs (including 0DTE), DTEs, and 25-delta skew IVs."""
    if not chain or spot <= 0:
        return {}

    if isinstance(as_of_date, datetime):
        ref_dt = as_of_date.astimezone(IST) if as_of_date.tzinfo else as_of_date.replace(tzinfo=IST)
        ref_date = ref_dt.date()
    elif isinstance(as_of_date, dt_date):
        ref_date = as_of_date
        ref_dt = datetime.combine(ref_date, dtime(9, 15), tzinfo=IST)
    else:
        ref_dt = datetime.now(IST)
        ref_date = ref_dt.date()

    by_exp: dict[dt_date, list[dict[str, Any]]] = {}
    for c in chain:
        is_d = isinstance(c, dict)
        exp_raw = c.get("expiry") if is_d else getattr(c, "expiry", None)
        iv_raw = c.get("iv", 0.0) if is_d else getattr(c, "iv", 0.0)
        strike_raw = c.get("strike", 0.0) if is_d else getattr(c, "strike", 0.0)
        opt_raw = c.get("option_type", "") if is_d else getattr(c, "option_type", "")
        delta_raw = c.get("delta", None) if is_d else getattr(c, "delta", None)

        try:
            iv_val = float(iv_raw or 0.0)
            strike_val = float(strike_raw or 0.0)
        except (TypeError, ValueError):
            continue
        if iv_val <= 0 or strike_val <= 0 or not exp_raw:
            continue

        try:
            exp_d = (
                exp_raw
                if isinstance(exp_raw, dt_date) and not isinstance(exp_raw, datetime)
                else dt_date.fromisoformat(str(exp_raw).strip()[:10])
            )
        except ValueError:
            continue

        dte = (exp_d - ref_date).days
        if dte < 0:
            continue
        by_exp.setdefault(exp_d, []).append(
            {
                "strike": strike_val,
                "iv": iv_val,
                "option_type": str(opt_raw or "").upper(),
                "delta": delta_raw,
                "dte": dte,
            }
        )

    if not by_exp:
        return {}

    clean_u = str(underlying or "").upper().strip()
    is_idx = clean_u in FNO_INDEX_ROOTS

    def _is_expired_0dte(exp_d: dt_date, dte_int: int) -> bool:
        if dte_int != 0:
            return False
        try:
            from market.rule_schedule import derivative_close

            close_t = derivative_close(exp_d, expiring_index=is_idx)
            close_dt = datetime.combine(exp_d, close_t, tzinfo=IST)
            return ref_dt > close_dt
        except Exception:
            return False

    sorted_exps = [
        exp_d
        for exp_d in sorted(by_exp.keys())
        if not _is_expired_0dte(exp_d, by_exp[exp_d][0]["dte"])
    ]
    if not sorted_exps:
        return {}

    def _effective_dte_days(exp_d: dt_date, dte_int: int) -> float:
        if dte_int > 0:
            return float(dte_int)
        try:
            from market.rule_schedule import derivative_close

            close_t = derivative_close(exp_d, expiring_index=is_idx)
            close_dt = datetime.combine(exp_d, close_t, tzinfo=IST)
            rem_days = (close_dt - ref_dt).total_seconds() / 86400.0
            return max(0.05, rem_days)
        except Exception:
            return 0.25

    def _atm_iv(rows: list[dict[str, Any]], fwd_anchor: float) -> Optional[float]:
        closest_strike = min(rows, key=lambda r: abs(r["strike"] - fwd_anchor))["strike"]
        atm_ivs = [r["iv"] for r in rows if r["strike"] == closest_strike and r["iv"] > 0]
        return round(sum(atm_ivs) / len(atm_ivs), 4) if atm_ivs else None

    near_exp = sorted_exps[0]
    near_rows = by_exp[near_exp]
    near_dte = near_rows[0]["dte"]
    near_eff_dte = _effective_dte_days(near_exp, near_dte)
    near_fwd = compute_carry_adjusted_forward(spot, near_eff_dte / 365.25)
    near_atm = _atm_iv(near_rows, near_fwd)

    next_atm = None
    next_dte = None
    next_fwd = None
    if len(sorted_exps) >= 2:
        next_exp = sorted_exps[1]
        next_rows = by_exp[next_exp]
        next_dte = next_rows[0]["dte"]
        next_eff_dte = _effective_dte_days(next_exp, next_dte)
        next_fwd = compute_carry_adjusted_forward(spot, next_eff_dte / 365.25)
        next_atm = _atm_iv(next_rows, next_fwd)

    iv_25p = None
    iv_25c = None
    puts_with_d = [r for r in near_rows if r["option_type"] == "PE" and r["delta"] is not None]
    calls_with_d = [r for r in near_rows if r["option_type"] == "CE" and r["delta"] is not None]
    if puts_with_d:
        iv_25p = min(puts_with_d, key=lambda r: abs(abs(float(r["delta"])) - 0.25))["iv"]
    if calls_with_d:
        iv_25c = min(calls_with_d, key=lambda r: abs(abs(float(r["delta"])) - 0.25))["iv"]

    if (iv_25p is None or iv_25c is None) and near_atm and near_atm > 0:
        try:
            from market.option_pricing_kernel import black_scholes_greeks_raw

            t_y = near_eff_dte / 365.25
            for r in near_rows:
                sigma_r = (r["iv"] / 100.0) if r["iv"] > 1.5 else r["iv"]
                if sigma_r <= 0:
                    continue
                if r["delta"] is None and r["option_type"] in ("CE", "PE"):
                    g = black_scholes_greeks_raw(
                        spot,
                        r["strike"],
                        t_y,
                        sigma_r,
                        rate=RISK_FREE_RATE,
                        option_type=r["option_type"],
                    )
                    r["delta"] = g["delta"]
            if iv_25p is None:
                pe_cand = [
                    r for r in near_rows if r["option_type"] == "PE" and r["delta"] is not None
                ]
                if pe_cand:
                    iv_25p = min(pe_cand, key=lambda r: abs(abs(float(r["delta"])) - 0.25))["iv"]
            if iv_25c is None:
                ce_cand = [
                    r for r in near_rows if r["option_type"] == "CE" and r["delta"] is not None
                ]
                if ce_cand:
                    iv_25c = min(ce_cand, key=lambda r: abs(abs(float(r["delta"])) - 0.25))["iv"]
        except Exception as exc_d:
            logger.debug(f"[iv_surface] Carry-adjusted 25D delta fallback skipped: {exc_d}")

    return {
        "near_atm_iv": near_atm,
        "near_dte": near_dte,
        "next_atm_iv": next_atm,
        "next_dte": next_dte,
        "forward_near": round(near_fwd, 2),
        "forward_next": round(next_fwd, 2) if next_fwd is not None else None,
        "iv_25d_put": iv_25p,
        "iv_25d_call": iv_25c,
        "near_expiry": near_exp.isoformat(),
        "next_expiry": sorted_exps[1].isoformat() if len(sorted_exps) >= 2 else None,
    }
