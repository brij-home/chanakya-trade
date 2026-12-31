"""Option target ADR/Greek calibration and pre-creation friction viability gates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
import math
from typing import Any, Optional

from config.constants import IST
from engine.charges import SegmentType, calculate_net_expectancy
from engine.horizon_policy import resolve_horizon_spec
from engine.iv_history_backfill import black76_option_price
from engine.options_backtest import bs_delta, bs_gamma
from market.rule_schedule import derivative_close


@dataclass(frozen=True)
class OptionScenarioResult:
    """Black-76 option payoff scenarios accounting for holding theta decay & IV shift."""

    horizon: str
    holding_days_est: float
    scenario_sl_premium: float
    scenario_t1_premium: float
    scenario_t2_premium: float
    theta_drag_pct: float
    scenario_rr: float
    theta_viable: bool
    iv_used: float
    iv_assumed: bool


@dataclass(frozen=True)
class OptionTargetCalibrationResult:
    """Calibrated option levels bounded by horizon ATR/ADR headroom, Theta, and Greeks."""

    delta: float
    gamma: float
    remaining_spot_headroom: float
    max_adr_opt_gain: float
    max_adr_t1: float
    calibrated_t1: float
    calibrated_t2: float
    calibrated_t3: float
    calibrated_rr: float
    was_adr_capped: bool
    viable_rr: bool
    horizon: str = "INTRADAY"
    theta_drag_pct: Optional[float] = None
    theta_viable: bool = True


def price_option_scenario_grid(
    *,
    spot: float,
    strike: float,
    opt_ltp: float,
    underlying_sl: float,
    underlying_t1: float,
    option_type: str,
    dte_days: Optional[int] = None,
    iv: Optional[float] = None,
    horizon: Optional[str] = None,
    iv_crush_pct: float = 0.0,
    rate: Optional[float] = None,
) -> Optional[OptionScenarioResult]:
    """Evaluate Black-76 option premium across SL/T1/T2 with holding-period theta & IV shock.

    Fail-closed honesty: returns None when live IV is missing/non-positive (zero fabricated IV).
    """
    from config.constants import RISK_FREE_RATE

    if iv is None or float(iv) <= 0 or not math.isfinite(float(iv)):
        return None
    rate = RISK_FREE_RATE if rate is None else float(rate)
    spec = resolve_horizon_spec(horizon=horizon)
    clean_type = (
        "PE" if str(option_type).upper().strip() in ("PE", "PUT", "BEARISH", "BEAR") else "CE"
    )
    eff_dte = float(max(0.05, 1.0 if dte_days is None else float(max(0, int(dte_days)))))
    if dte_days == 0:
        # Compute real remaining trading-day fraction to expiry close (never hardcode 12h/0.50d!)
        try:
            from config.constants import IST as _IST
            from market.rule_schedule import derivative_close as _deriv_close

            _now_ist = datetime.now(_IST)
            _cls_t = _deriv_close(_now_ist.date(), expiring_index=True)
            _cls_dt = _now_ist.replace(
                hour=_cls_t.hour, minute=_cls_t.minute, second=0, microsecond=0
            )
            _rem_mins = (_cls_dt - _now_ist).total_seconds() / 60.0
            eff_dte = max(0.015, min(0.30, _rem_mins / (24.0 * 60.0))) if _rem_mins > 0 else 0.015
        except Exception:
            eff_dte = 0.12

    iv_assumed = False
    eff_iv = float(iv)
    if eff_iv > 3.0:
        eff_iv = eff_iv / 100.0
    eff_iv = max(0.05, min(2.5, eff_iv))

    hold_days = min(spec.holding_days_est, max(0.05, eff_dte * 0.65))
    rem_dte = max(0.05, eff_dte - hold_days)
    shocked_iv = max(0.05, eff_iv * (1.0 + float(iv_crush_pct)))

    carry_now = math.exp(rate * (eff_dte / 365.0))
    model_now = max(
        0.05,
        black76_option_price(
            spot * carry_now, strike, eff_dte, eff_iv, option_type=clean_type, risk_free_rate=rate
        ),
    )
    scale = opt_ltp / model_now if (opt_ltp > 0 and model_now > 0.05) else 1.0
    scale = max(0.4, min(2.5, scale))

    def _scaled(target_spot: float, dt: float, sig: float) -> float:
        c = math.exp(rate * (dt / 365.0))
        val = black76_option_price(
            target_spot * c, strike, dt, sig, option_type=clean_type, risk_free_rate=rate
        )
        return max(0.05, round(val * scale, 2))

    # Underlying T2 extrapolated as 1.75x distance of T1 from spot
    spot_t2 = spot + 1.75 * (underlying_t1 - spot) if underlying_t1 > 0 else spot
    scen_sl = _scaled(
        underlying_sl, max(0.05, eff_dte - min(hold_days * 0.5, eff_dte * 0.4)), eff_iv
    )
    scen_same = _scaled(spot, rem_dte, shocked_iv)
    scen_t1 = _scaled(underlying_t1, rem_dte, shocked_iv)
    scen_t2 = _scaled(spot_t2, rem_dte, shocked_iv)

    # Ensure sensible ordering vs current premium
    scen_sl = min(scen_sl, round(max(0.05, opt_ltp * 0.92), 2))
    theta_bleed = max(0.0, opt_ltp - scen_same)
    proj_gain = max(0.05, scen_t1 - opt_ltp)
    theta_drag_pct = round((theta_bleed / max(0.05, proj_gain + theta_bleed)) * 100.0, 2)
    risk = max(0.05, opt_ltp - scen_sl)
    scen_rr = round(max(0.0, scen_t1 - opt_ltp) / risk, 2)
    return OptionScenarioResult(
        horizon=spec.horizon,
        holding_days_est=hold_days,
        scenario_sl_premium=scen_sl,
        scenario_t1_premium=max(scen_t1, round(opt_ltp + 0.05, 2))
        if underlying_t1 != spot
        else opt_ltp,
        scenario_t2_premium=max(scen_t2, scen_t1),
        theta_drag_pct=theta_drag_pct,
        scenario_rr=scen_rr,
        theta_viable=theta_drag_pct <= spec.theta_decay_budget_pct,
        iv_used=round(eff_iv * 100.0, 2),
        iv_assumed=iv_assumed,
    )


def _compute_remaining_session_factor(
    now_dt: Optional[datetime],
    *,
    is_commodity: bool = False,
) -> float:
    """Return remaining diffusive expansion factor in [0.22, 1.0] using rule_schedule."""
    dt = now_dt or datetime.now(IST)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    else:
        dt = dt.astimezone(IST)

    session_date = dt.date()
    close_t = time(23, 30) if is_commodity else derivative_close(session_date, expiring_index=False)
    close_dt = dt.replace(
        hour=close_t.hour,
        minute=close_t.minute,
        second=0,
        microsecond=0,
    )
    mins_left = max(15.0, (close_dt - dt).total_seconds() / 60.0)
    open_t = time(9, 0) if is_commodity else time(9, 15)
    open_dt = dt.replace(hour=open_t.hour, minute=open_t.minute, second=0, microsecond=0)
    total_mins = max(60.0, (close_dt - open_dt).total_seconds() / 60.0)
    ratio = min(1.0, max(0.03, mins_left / total_mins))
    return min(1.0, max(0.22, math.sqrt(ratio) * 1.15))


def _resolve_option_greeks(
    spot: float,
    strike: float,
    dte_days: Optional[int],
    iv: Optional[float],
    option_type: str,
) -> tuple[float, float]:
    """Compute finite |delta| and gamma when IV is known; moneyness delta fallback otherwise."""
    clean_type = (
        "PE" if str(option_type).upper().strip() in ("PE", "PUT", "BEARISH", "BEAR") else "CE"
    )
    eff_dte = 1 if dte_days is None else max(0, int(dte_days))
    if iv is not None and float(iv) > 0 and math.isfinite(float(iv)):
        eff_iv = float(iv)
        if eff_iv > 3.0:
            eff_iv = eff_iv / 100.0
        eff_iv = max(0.05, min(2.5, eff_iv))
        if spot > 0 and strike > 0:
            delta = abs(float(bs_delta(spot, strike, eff_dte, eff_iv, clean_type)))
            gamma = max(0.0, float(bs_gamma(spot, strike, max(0.5, float(eff_dte or 0.5)), eff_iv)))
            if math.isfinite(delta) and delta > 0.01:
                return min(0.98, max(0.15, delta)), gamma if math.isfinite(gamma) else 0.0

    # Conservative moneyness fallback when IV/strike is missing
    if spot > 0 and strike > 0:
        dist = (spot - strike) / spot if clean_type == "CE" else (strike - spot) / spot
        approx = 1.0 / (1.0 + math.exp(-15.0 * dist))
        return min(0.92, max(0.18, approx)), 0.0
    return 0.50, 0.0


def compute_option_adr_headroom_targets(
    *,
    spot: float,
    opt_ltp: float,
    opt_sl: float,
    raw_t1: float,
    option_type: str,
    strike: float,
    dte_days: Optional[int] = None,
    iv: Optional[float] = None,
    spot_atr: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    segment: str = "FNO_STOCK",
    min_rr: float = 1.25,
    horizon: Optional[str] = None,
) -> OptionTargetCalibrationResult:
    """Scale and bound option T1/T2/T3 by horizon (intraday ADR vs swing multi-day ATR) & Theta.

    Prevents systemic 45m stagnation exits on intraday trades while allowing multi-day
    ATR expansion targets on SWING / POSITIONAL horizons.
    """
    spec = resolve_horizon_spec(horizon=horizon)
    risk_pts = max(0.05, opt_ltp - opt_sl)
    delta, gamma = _resolve_option_greeks(spot, strike, dte_days, iv, option_type)
    is_commodity = str(segment).upper().strip() == "COMMODITY"
    time_factor = (
        _compute_remaining_session_factor(now_dt, is_commodity=is_commodity)
        if spec.is_intraday
        else max(1.0, math.sqrt(spec.holding_days_est))
    )

    if spot_atr is not None and spot_atr > 0:
        base_adr = float(spot_atr)
    elif iv is not None and float(iv) > 0 and math.isfinite(float(iv)):
        eff_iv = float(iv)
        if eff_iv > 3.0:
            eff_iv = eff_iv / 100.0
        eff_iv = max(0.06, min(2.0, eff_iv))
        base_adr = max(1.0, spot * (eff_iv / math.sqrt(252.0)) * 1.15)
    else:
        base_adr = max(
            1.0, abs(spot - (spot * 0.99))
        )  # Minimal 1% structural envelope only when both ATR & IV absent

    used_range = 0.0
    if spec.is_intraday and day_high is not None and day_low is not None and day_high > day_low > 0:
        used_range = float(day_high - day_low)

    if spec.is_intraday:
        remaining_spot = max(base_adr * 0.35, (base_adr * 1.35) - (used_range * 0.65)) * time_factor
    else:
        remaining_spot = max(base_adr * 1.25, base_adr * 1.35 * time_factor)

    # Projected option gain for that horizon's realistic spot envelope
    linear_opt_gain = delta * remaining_spot
    gamma_bonus = 0.5 * gamma * (remaining_spot**2)
    capped_opt_gain = min(
        linear_opt_gain + min(gamma_bonus, linear_opt_gain * 0.45),
        remaining_spot * max(0.32, min(0.88, delta + 0.16)),
    )
    max_adr_opt_gain = round(max(risk_pts * 1.25, capped_opt_gain), 2)
    max_adr_t1 = round(opt_ltp + max_adr_opt_gain, 2)

    was_adr_capped = bool(spec.is_intraday and raw_t1 > max_adr_t1)
    cal_t1 = max_adr_t1 if was_adr_capped else round(raw_t1, 2)

    # Evaluate Black-76 holding-period theta drag cleanly
    is_bull_opt = str(option_type).upper().strip() in ("CE", "CALL", "C", "BULLISH", "BULL")
    est_spot_t1 = spot + (remaining_spot if is_bull_opt else -remaining_spot)
    est_spot_sl = spot - (base_adr if is_bull_opt else -base_adr)
    scen = price_option_scenario_grid(
        spot=spot,
        strike=strike,
        opt_ltp=opt_ltp,
        underlying_sl=est_spot_sl,
        underlying_t1=est_spot_t1,
        option_type=option_type,
        dte_days=dte_days,
        iv=iv,
        horizon=spec.horizon,
    )

    t1_gain = max(0.05, cal_t1 - opt_ltp)
    cal_t2 = round(max(cal_t1 + risk_pts * 0.75, opt_ltp + t1_gain * 1.55), 2)
    cal_t3 = round(max(cal_t2 + risk_pts * 0.95, opt_ltp + t1_gain * 2.25), 2)
    cal_rr = round(t1_gain / risk_pts, 2)

    return OptionTargetCalibrationResult(
        delta=round(delta, 4),
        gamma=round(gamma, 6),
        remaining_spot_headroom=round(remaining_spot, 2),
        max_adr_opt_gain=max_adr_opt_gain,
        max_adr_t1=max_adr_t1,
        calibrated_t1=cal_t1,
        calibrated_t2=cal_t2,
        calibrated_t3=cal_t3,
        calibrated_rr=cal_rr,
        was_adr_capped=was_adr_capped,
        viable_rr=cal_rr >= min_rr,
        horizon=spec.horizon,
        theta_drag_pct=scen.theta_drag_pct if scen is not None else None,
        theta_viable=scen.theta_viable if scen is not None else True,
    )


def evaluate_option_friction_viability(
    *,
    entry_price: float,
    target_1: float,
    stop_loss: float,
    quantity: int = 1,
    bid: float = 0.0,
    ask: float = 0.0,
    segment: SegmentType = "OPTIONS",
    max_spread_pct: float = 4.5,
    max_friction_drag_pct: float = 28.0,
    min_net_rr: float = 1.05,
    exchange: str = "NSE",
    broker: str | None = None,
    broker_plan: str | None = None,
    trade_date: Any = None,
) -> dict[str, Any]:
    """Verify option trade clears bid-ask spread and statutory round-trip friction before emission."""
    if entry_price <= 0 or target_1 <= entry_price or stop_loss <= 0 or stop_loss >= entry_price:
        return {
            "viable": False,
            "reason": "Invalid entry/target/stop price geometry for long option trade",
            "spread_pct": 0.0,
            "friction_drag_pct": 100.0,
            "net_rr": 0.0,
            "total_friction_target": 0.0,
        }

    spread_pct = 0.0
    if bid > 0 and ask > 0 and ask >= bid:
        mid = (bid + ask) / 2.0
        denom = max(entry_price, mid, 0.05)
        spread_pct = round(((ask - bid) / denom) * 100.0, 2)
        if spread_pct > max_spread_pct:
            return {
                "viable": False,
                "reason": (
                    f"Option bid-ask spread shock {spread_pct:.2f}% exceeds limit {max_spread_pct:.2f}%"
                ),
                "spread_pct": spread_pct,
                "friction_drag_pct": 100.0,
                "net_rr": 0.0,
                "total_friction_target": 0.0,
            }

    half_spread = (spread_pct / 200.0) if spread_pct > 0 else 0.001
    net_eval = calculate_net_expectancy(
        entry_price=entry_price,
        target_price=target_1,
        stop_price=stop_loss,
        quantity=max(1, int(quantity)),
        segment=segment,
        entry_side="BUY",
        half_spread_pct=half_spread,
        trade_date=trade_date,
        exchange=exchange,
        broker=broker,
        broker_plan=broker_plan,
    )
    drag_pct = float(net_eval.get("friction_drag_pct", 0.0) or 0.0)
    net_rr = float(net_eval.get("net_rr", 0.0) or 0.0)

    if drag_pct > max_friction_drag_pct:
        return {
            "viable": False,
            "reason": (
                f"Statutory + spread friction {drag_pct:.1f}% of T1 exceeds {max_friction_drag_pct:.1f}% threshold"
            ),
            "spread_pct": spread_pct,
            "friction_drag_pct": drag_pct,
            "net_rr": net_rr,
            "total_friction_target": float(net_eval.get("total_friction_target", 0.0) or 0.0),
        }

    if net_rr < min_net_rr or not net_eval.get("is_positive_expectancy", False):
        return {
            "viable": False,
            "reason": f"Net post-cost R:R ({net_rr:.2f}) below viable floor {min_net_rr:.2f}",
            "spread_pct": spread_pct,
            "friction_drag_pct": drag_pct,
            "net_rr": net_rr,
            "total_friction_target": float(net_eval.get("total_friction_target", 0.0) or 0.0),
        }

    return {
        "viable": True,
        "reason": None,
        "spread_pct": spread_pct,
        "friction_drag_pct": drag_pct,
        "net_rr": net_rr,
        "total_friction_target": float(net_eval.get("total_friction_target", 0.0) or 0.0),
    }
