"""
engine/options_hedging.py
─────────────────────────
Unified Institutional Defined-Risk Hedging & Spread Lifecycle Engine.

Provides:
  1. VIX & Regime Adaptive Spread Construction:
     - Normal/Low Volatility (VIX <= 16.0): Debit Spreads (Bull Call Spread, Bear Put Spread)
     - High Volatility (VIX > 16.0) or IV spike: Credit Spreads (Bull Put Credit, Bear Call Credit)
     - Midday Chop Defense (11:30 - 14:00 IST): Auto-switches to HEDGED_SPREAD preference
  2. Multi-Leg Basket Construction:
     - Exact strikes, premiums, net debit/credit, max loss (strictly capped), max gain, breakeven
     - Canonical `legs` structure with SEBI hedged margin reduction (~70% capital relief)
  3. Mathematical Booking & Exit Playbook:
     - 70%–80% Max Profit Target (never hold into expiry for the final 20% residual tail)
     - Short Strike Wall / Delta Inversion Boundary
     - 50% Net Debit Loss Mitigation Stop
  4. Composite In-Flight Spread Tracking:
     - `evaluate_spread_in_flight()` for real-time monitoring of composite spread value
"""

from __future__ import annotations
import logging
import re

logger = logging.getLogger("engine.options_hedging")


from dataclasses import asdict, dataclass
from datetime import datetime, time as dtime
from typing import Any, Optional

from config.constants import IST
from market.instruments import format_strike


@dataclass
class SpreadEvaluationResult:
    """Result of real-time in-flight spread evaluation."""

    triggered: bool
    milestone_type: str  # "SPREAD_PROFIT_70" | "SPREAD_SHORT_STRIKE_TOUCH" | "SPREAD_STOP_LOSS"
    headline: str
    summary: str
    coaching_decision: str
    current_net_value: float
    entry_net_debit: float
    pnl_pts: float
    pnl_pct: float
    spot_price: float
    short_strike: float
    roll_plan: Optional[dict[str, Any]] = None


def resolve_spread_only_plan(alert: Any) -> Optional[dict[str, Any]]:
    """
    SSOT extractor for defined-risk SPREAD_ONLY vertical spread metadata.
    Returns normalized spread parameters if and only if the alert mandates SPREAD_ONLY
    and carries a valid hedged spread definition; otherwise returns None.
    """
    if alert is None:
        return None
    if isinstance(alert, dict):
        plan = alert.get("actionable_plan") or {}
        metrics = alert.get("metrics") or {}
        pref = str(alert.get("preferred_vehicle") or "").upper()
    else:
        plan = getattr(alert, "actionable_plan", None) or {}
        metrics = getattr(alert, "metrics", None) or {}
        pref = str(getattr(alert, "preferred_vehicle", None) or "").upper()

    plan = plan if isinstance(plan, dict) else {}
    metrics = metrics if isinstance(metrics, dict) else {}
    hedge_plan = plan.get("hedge_plan") or metrics.get("hedge_plan") or plan.get("hedged_spread")
    if not isinstance(hedge_plan, dict) or not hedge_plan:
        return None

    hp_pref = str(
        hedge_plan.get("preferred_vehicle")
        or plan.get("preferred_vehicle")
        or metrics.get("preferred_vehicle")
        or pref
        or ""
    ).upper()
    if hp_pref != "SPREAD_ONLY":
        return None

    try:
        net_debit = float(
            hedge_plan.get("net_debit_per_share")
            or hedge_plan.get("net_debit")
            or hedge_plan.get("entry_net_debit")
            or 0.0
        )
    except (TypeError, ValueError):
        net_debit = 0.0
    try:
        spread_sl = float(hedge_plan.get("spread_stop_loss") or 0.0)
    except (TypeError, ValueError):
        spread_sl = 0.0
    try:
        width = float(hedge_plan.get("strike_width") or 0.0)
    except (TypeError, ValueError):
        width = 0.0
    if net_debit <= 0 and spread_sl <= 0 and width <= 0:
        return None

    max_loss_pts = (
        round(max(0.0, net_debit - spread_sl), 2)
        if net_debit > 0 and spread_sl > 0
        else round(net_debit * 0.50, 2)
        if net_debit > 0
        else 0.0
    )
    return {
        "preferred_vehicle": "SPREAD_ONLY",
        "net_debit_per_share": net_debit,
        "spread_stop_loss": spread_sl,
        "strike_width": width,
        "max_loss_pts": max_loss_pts,
        "hedge_plan": hedge_plan,
    }


def resolve_credit_spread_payoff(alert: Any) -> Optional[dict[str, float]]:
    """
    SSOT extractor for credit-spread / iron-condor payoff coordinates
    (e.g. DEFINED_RISK_NEUTRAL where trigger_level=spot and stop_loss=max loss/share).
    Never subtracts option spread premiums from underlying spot.
    """
    if alert is None:
        return None
    if isinstance(alert, dict):
        atype = str(alert.get("alert_type") or "").upper()
        dtype = str(alert.get("derivative_type") or "").upper()
        metrics = alert.get("metrics") or {}
        plan = alert.get("actionable_plan") or {}
        hedged = alert.get("hedged_spread") or {}
        lot_raw = alert.get("lot_size") or 0
        sl_raw = alert.get("stop_loss") or 0.0
        t1_raw = alert.get("target_level") or 0.0
    else:
        atype = str(getattr(alert, "alert_type", "") or "").upper()
        dtype = str(getattr(alert, "derivative_type", "") or "").upper()
        metrics = getattr(alert, "metrics", None) or {}
        plan = getattr(alert, "actionable_plan", None) or {}
        hedged = getattr(alert, "hedged_spread", None) or {}
        lot_raw = getattr(alert, "lot_size", 0) or 0
        sl_raw = getattr(alert, "stop_loss", 0.0) or 0.0
        t1_raw = getattr(alert, "target_level", 0.0) or 0.0

    metrics = metrics if isinstance(metrics, dict) else {}
    plan = plan if isinstance(plan, dict) else {}
    hedged = (
        hedged
        if isinstance(hedged, dict) and hedged
        else (
            plan.get("hedged_spread")
            if isinstance(plan.get("hedged_spread"), dict)
            else (
                metrics.get("hedged_spread")
                if isinstance(metrics.get("hedged_spread"), dict)
                else {}
            )
        )
    )
    is_credit_spread = bool(
        atype in ("DEFINED_RISK_NEUTRAL", "IRON_CONDOR", "CREDIT_SPREAD", "CREDIT_VERTICAL_SPREAD")
        or (dtype == "SPREAD" and (metrics.get("net_credit") or hedged.get("net_debit_or_credit")))
    )
    if not is_credit_spread:
        return None
    try:
        net_credit = float(
            metrics.get("net_credit") or abs(float(hedged.get("net_debit_or_credit") or 0.0)) or 0.0
        )
        max_loss = float(metrics.get("max_loss") or hedged.get("max_loss") or 0.0)
        max_profit = float(
            metrics.get("max_profit") or hedged.get("max_profit") or net_credit or 0.0
        )
    except (TypeError, ValueError):
        return None
    if net_credit <= 0.0 or max_loss <= 0.0:
        return None
    wing_width = net_credit + max_loss
    try:
        eff_lot = max(1, int(lot_raw or metrics.get("lot_size") or 1))
    except (TypeError, ValueError):
        eff_lot = 1
    try:
        per_share_sl = float(sl_raw or (max_loss / eff_lot))
        per_share_t1 = float(t1_raw or (max_profit * 0.5 / eff_lot))
    except (TypeError, ValueError):
        per_share_sl = max_loss / eff_lot
        per_share_t1 = (max_profit * 0.5) / eff_lot
    rr_ratio = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
    wing_risk_pct = round((max_loss / wing_width) * 100.0, 2) if wing_width > 0 else 0.0
    return {
        "net_credit": round(net_credit, 2),
        "max_loss": round(max_loss, 2),
        "max_profit": round(max_profit, 2),
        "wing_width": round(wing_width, 2),
        "wing_risk_pct": wing_risk_pct,
        "rr_ratio": rr_ratio,
        "per_share_credit": round(net_credit / eff_lot, 2),
        "per_share_sl": round(per_share_sl, 2),
        "per_share_t1": round(per_share_t1, 2),
    }


def resolve_alert_coordinate_frame(alert: Any) -> str:
    """Return canonical payoff coordinate frame: SPREAD_CREDIT | SPREAD_DEBIT | OPTION_PREMIUM | SPOT."""
    if resolve_credit_spread_payoff(alert) is not None:
        return "SPREAD_CREDIT"
    if resolve_spread_only_plan(alert) is not None:
        return "SPREAD_DEBIT"
    try:
        from engine.alert_expiry import is_alert_option_premium_level

        if is_alert_option_premium_level(alert):
            return "OPTION_PREMIUM"
    except Exception as exc:
        logger.debug("[options_hedging] Option frame check skipped: %s", exc)
    return "SPOT"


@dataclass
class VIXStrategyRegime:
    """Institutional Volatility Regime for Options Strategy Selection."""

    regime: str  # "ULTRA_LOW_IV" | "NORMAL_IV" | "INFLATED_IV" | "TAIL_RISK"
    vix: float
    mandate_spread: bool
    preferred_moneyness: str  # "DEEP_ITM" | "ATM_OR_1ITM" | "SPREAD_MANDATORY"
    delta_target_long: float
    description: str


def classify_vix_strategy_regime(vix: Optional[float] = None) -> VIXStrategyRegime:
    """
    Classifies India VIX into institutional options strategy regimes.

    1. ULTRA_LOW_IV (VIX < 12.0):
       Extrinsic premium is cheap; IV crush risk is negligible.
       Elevate to Deep ITM (Delta ~0.65-0.70) as synthetic futures with near-zero theta drag.
       Spreads discouraged for trend momentum because short leg caps the runner (+300-400% moves).
    2. NORMAL_IV (12.0 <= VIX <= 17.5):
       Optimal institutional risk budget. Standard ATM or 1-strike ITM (Delta ~0.50-0.60).
       Spreads mandated during midday theta grind (11:15-13:15 IST) or on wide CPR.
    3. INFLATED_IV (17.5 < VIX <= 25.0):
       Extrinsic premium is heavily inflated. Post-breakout IV crush causes naked options to bleed.
       MANDATE DEFINED-RISK SPREAD across all hours (morning & afternoon).
    4. TAIL_RISK (VIX > 25.0):
       Extreme event/volatility hazard. Mandatory defined-risk spreads with 50% position sizing haircut.
    """
    current_vix = vix
    if current_vix is None or current_vix <= 0:
        try:
            from market.indices import get_vix

            _live_vix = get_vix()
            current_vix = float(_live_vix) if (_live_vix and _live_vix > 0) else 0.0
        except Exception as exc_vix:
            logger.debug("[options_hedging] Live VIX unavailable: %s", exc_vix)
            current_vix = 0.0

    if current_vix <= 0.0:
        return VIXStrategyRegime(
            regime="VIX_UNAVAILABLE",
            vix=0.0,
            mandate_spread=False,
            preferred_moneyness="ATM_OR_1ITM",
            delta_target_long=0.55,
            description="India VIX unavailable: neutral posture with zero synthetic VIX baseline.",
        )

    from config.quant_policy import VIX_COMPRESSED_MAX, VIX_ELEVATED_MAX, VIX_NORMAL_MAX

    if current_vix < VIX_COMPRESSED_MAX:
        return VIXStrategyRegime(
            regime="ULTRA_LOW_IV",
            vix=round(current_vix, 2),
            mandate_spread=False,
            preferred_moneyness="DEEP_ITM",
            delta_target_long=0.68,
            description="Ultra-low IV: Option premiums underpriced. Prioritize Deep ITM (Delta ~0.65-0.70) as synthetic futures with near-zero theta drag.",
        )
    if current_vix <= VIX_NORMAL_MAX:
        return VIXStrategyRegime(
            regime="NORMAL_IV",
            vix=round(current_vix, 2),
            mandate_spread=False,
            preferred_moneyness="ATM_OR_1ITM",
            delta_target_long=0.55,
            description="Optimal IV environment: Standard ATM / 1-ITM strike selection. Spreads mandated during midday theta grind (11:15-13:15 IST) or on wide CPR.",
        )
    if current_vix <= VIX_ELEVATED_MAX:
        return VIXStrategyRegime(
            regime="INFLATED_IV",
            vix=round(current_vix, 2),
            mandate_spread=True,
            preferred_moneyness="SPREAD_MANDATORY",
            delta_target_long=0.50,
            description="Inflated IV: High extrinsic decay and IV crush hazard. Defined-risk spreads strictly mandated across all hours to protect capital.",
        )
    return VIXStrategyRegime(
        regime="TAIL_RISK",
        vix=round(current_vix, 2),
        mandate_spread=True,
        preferred_moneyness="SPREAD_MANDATORY",
        delta_target_long=0.45,
        description=f"Tail Risk IV (>{VIX_ELEVATED_MAX:.1f}): Extreme volatility hazard. Mandatory defined-risk spreads with 50% position sizing haircut.",
    )


def audit_stock_option_liquidity_spread(
    symbol: str,
    bid: float,
    ask: float,
    max_spread_pct: float = 0.045,  # 4.5% max bid-ask spread
) -> dict[str, Any]:
    """
    Audits single-stock options orderbook bid-ask spread to prevent severe execution slippage.

    In Indian F&O equity options, illiquid strikes frequently trade with 10%–25% bid-ask spreads.
    Entering market orders or naive limit orders surrenders edge immediately upon fill.

    Enforcement:
      - If spread_pct <= 4.5%: PASS, standard limit or market-permitted execution.
      - If 4.5% < spread_pct <= 10.0%: WIDE_SPREAD_SLIPPAGE_HAZARD. Enforces LIMIT order strictly pegged to Midpoint.
      - If spread_pct > 10.0%: ILLIQUID_CONTRACT_REJECT. Hard-vetoed to protect capital.
    """
    b = float(bid or 0.0)
    a = float(ask or 0.0)

    if b <= 0 or a <= 0:
        return {
            "symbol": symbol,
            "status": "UNAVAILABLE",
            "is_acceptable": False,
            "bid": b,
            "ask": a,
            "midpoint": max(b, a),
            "spread_pct": 0.0,
            "recommended_order_type": "LIMIT",
            "warning": "Missing bid or ask quote in depth; enforce Limit Order.",
        }

    midpoint = round((b + a) / 2.0, 2)
    spread_pts = round(a - b, 2)
    spread_pct = round((spread_pts / max(0.05, midpoint)) * 100.0, 2)

    if spread_pct > 10.0:
        return {
            "symbol": symbol,
            "status": "REJECT",
            "is_acceptable": False,
            "bid": b,
            "ask": a,
            "midpoint": midpoint,
            "spread_pct": spread_pct,
            "recommended_order_type": "LIMIT_MIDPOINT",
            "warning": f"Extreme illiquid bid-ask spread ({spread_pct:.1f}% > 10.0%). Contract rejected to prevent execution ruin.",
        }

    if spread_pct > (max_spread_pct * 100.0):
        return {
            "symbol": symbol,
            "status": "CAUTION_MIDPOINT",
            "is_acceptable": True,
            "bid": b,
            "ask": a,
            "midpoint": midpoint,
            "spread_pct": spread_pct,
            "recommended_order_type": "LIMIT_MIDPOINT",
            "warning": f"Wide bid-ask spread ({spread_pct:.1f}% > 4.5%). Limit order strictly pegged to Midpoint ₹{midpoint:.2f} enforced.",
        }

    return {
        "symbol": symbol,
        "status": "PASS",
        "is_acceptable": True,
        "bid": b,
        "ask": a,
        "midpoint": midpoint,
        "spread_pct": spread_pct,
        "recommended_order_type": "LIMIT",
        "warning": None,
    }


def get_optimal_expiry_recommendation(
    symbol: str,
    now_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Evaluates optimal contract expiry cycle recommendation.
    - For weekly benchmark indices, uses the effective-dated, holiday-adjusted expiry resolver:
      Protects positions from the post-13:15 IST 0DTE Theta Cliff.
    - For Stock Options and Monthly-Only Indices (BANKNIFTY, FINNIFTY, MIDCPNIFTY, Stocks):
      Routes to NEXT_MONTHLY during the final four calendar days when the listed monthly
      contract carries physical settlement risk.
    """
    now = now_dt or datetime.now(IST)
    now_time = now.time()

    clean_sym = (
        (symbol or "")
        .replace("NSE:", "")
        .replace("NFO:", "")
        .replace("BSE:", "")
        .replace("NIFTY 50", "NIFTY")
        .replace("NIFTY BANK", "BANKNIFTY")
        .strip()
        .upper()
    )

    is_weekly_index = clean_sym in ("NIFTY", "SENSEX")

    # 1. Single-Stock and Monthly-Only Index Physical Settlement Checks
    if not is_weekly_index:
        try:
            from engine.alert_expiry import is_monthly_physical_expiry_week

            if is_monthly_physical_expiry_week(symbol=clean_sym, ref_dt=now):
                return {
                    "preferred_expiry": "NEXT_MONTHLY",
                    "warning": "Physical settlement risk is elevated for the expiring stock/monthly contract. Review current exchange margin requirements and prefer a later listed series.",
                    "reason": "SEBI_PHYSICAL_SETTLEMENT_WEEK",
                }
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.options_hedging] Physical settlement check error: {e_suppressed}"
            )

        return {
            "preferred_expiry": "CURRENT_MONTHLY",
            "warning": None,
            "reason": "NORMAL_MONTHLY_CYCLE",
        }

    # 2. Benchmark weekly index expiry, sourced from the effective-dated calendar.
    from market.calendar import get_nearest_weekly_expiry

    expiry_date = get_nearest_weekly_expiry(clean_sym, ref_date=now.date(), ref_time=now_time)
    days_to_expiry = (expiry_date - now.date()).days
    is_expiry_day = expiry_date == now.date()
    is_pre_expiry_eve = days_to_expiry == 1 and now_time >= dtime(13, 0)

    if is_expiry_day:
        if now_time >= dtime(13, 15):
            return {
                "preferred_expiry": "NEXT_WEEKLY",
                "warning": "0DTE theta and gamma risk is elevated late in the session. Review current premium, liquidity and defined-risk alternatives before holding.",
                "reason": "EXPIRY_DAY_AFTERNOON_CLIFF",
            }
        else:
            return {
                "preferred_expiry": "CURRENT_WEEKLY_OR_NEXT",
                "warning": "⚡ EXPIRY DAY MORNING: Fast morning scalp viable; for swing holds, select Next Weekly.",
                "reason": "EXPIRY_DAY_MORNING",
            }
    elif is_pre_expiry_eve:
        return {
            "preferred_expiry": "NEXT_WEEKLY",
            "warning": "⏳ PRE-EXPIRY DECAY ACCELERATION: Next Weekly contract provides ~5x more theta runway and avoids pin risk.",
            "reason": "PRE_EXPIRY_AFTERNOON",
        }

    return {
        "preferred_expiry": "CURRENT_WEEKLY",
        "warning": None,
        "reason": "NORMAL_SESSION",
    }


def get_0dte_intraday_phase(
    symbol: str,
    now_dt: Optional[datetime] = None,
    contract_symbol: Optional[str] = None,
    expiry_date: Optional[str] = None,
    dte: Optional[int] = None,
) -> dict[str, Any]:
    """
    Evaluates the 0DTE Intraday Phase for Indian Index / Stock Options.

    SEBI index weekly-contract eligibility is distinct from the effective-dated expiry calendar:
      - Exchanges provide derivative contracts for ONLY ONE benchmark index with weekly expiry:
        • NSE: NIFTY 50. Weekly contracts on BANKNIFTY, FINNIFTY, MIDCPNIFTY are DISCONTINUED.
        • BSE: SENSEX. Weekly contracts on BANKEX are DISCONTINUED.
      - All other indices and single-stock options use their effective-dated listed monthly expiries.

    Deterministic 0DTE Verification (Rules 10, 11, 20, 22):
      1. If `dte` is provided, `is_0dte = (dte == 0)`.
      2. If `expiry_date` or `contract_symbol` is provided, compare contract expiration date against current session date.
      3. If only `symbol` is provided, expiry is unknown and must not be inferred.

    Intraday Clock Phases (IST):
      1. MORNING_EXPANSION (09:15 - 11:00):
         Opening liquidity and volatility can change quickly. Use current quotes and defined invalidation.
      2. MIDDAY_THETA_GRIND (11:00 - 13:30):
         Intraday consolidation can increase theta exposure. Evaluate current premium, spread and scenario risk.
      3. AFTERNOON_GAMMA_SQUEEZE (13:30 - 15:00):
         Expiry-day gamma and liquidity can change quickly. Use verified contract data, current quotes and defined risk.
      4. TERMINAL_CLOSING (15:00 - 15:30):
         Late-session liquidity and expiry exposure require fresh quotes and explicit exit rules.
      5. OFF_MARKET:
         Outside 09:15-15:30 IST.
    """
    now = now_dt or datetime.now(IST)
    now_date = now.date()
    now_time = now.time()

    clean_sym = (
        (symbol or "")
        .replace("NSE:", "")
        .replace("NFO:", "")
        .replace("BSE:", "")
        .replace("NIFTY 50", "NIFTY")
        .replace("NIFTY BANK", "BANKNIFTY")
        .strip()
        .upper()
    )

    # 1. Authoritative contract-level DTE check
    is_0dte = False
    if dte is not None:
        is_0dte = bool(dte == 0)
    elif expiry_date or contract_symbol:
        try:
            from engine.alert_expiry import is_0dte_expiry, extract_contract_expiry_date

            if expiry_date:
                is_0dte = bool(is_0dte_expiry(expiry_date, ref_dt=now))
            if not is_0dte and contract_symbol:
                exp_d = extract_contract_expiry_date(contract_symbol)
                if exp_d:
                    is_0dte = bool(exp_d == now_date)
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.options_hedging] 0DTE contract resolution exception: {e_suppressed}"
            )
    # No contract expiry or sourced DTE means expiry status is unknown. Never
    # infer 0DTE from ticker plus weekday; holidays and listed series vary.

    if not is_0dte:
        return {
            "symbol": clean_sym,
            "is_0dte": False,
            "phase": "NON_0DTE_NORMAL",
            "tactical_bias": "REGIME_DEPENDENT",
            "guidance": "Standard multi-day expiry cycle. Normal Greeks evolution.",
            "volatility_multiplier": 1.0,
            "time_in_phase_pct": 0.0,
            "veto_naked_otm": False,
            "allowed_moneyness": "ANY",
        }

    # Market hours check
    from market.rule_schedule import derivative_close

    _close_t = derivative_close(now_date, expiring_index=True)
    if now_time < dtime(9, 15) or now_time >= _close_t:
        return {
            "symbol": clean_sym,
            "is_0dte": True,
            "phase": "OFF_MARKET",
            "tactical_bias": "PREMARKET_POSTMARKET",
            "guidance": "Market is closed. Prep levels for next session.",
            "volatility_multiplier": 1.0,
            "time_in_phase_pct": 0.0,
            "veto_naked_otm": False,
            "allowed_moneyness": "NONE",
        }

    if now_time < dtime(11, 0):
        # 09:15 - 11:00 (105 mins)
        elapsed = (now_time.hour * 60 + now_time.minute) - (9 * 60 + 15)
        pct = round(min(100.0, max(0.0, (elapsed / 105.0) * 100.0)), 1)
        return {
            "symbol": clean_sym,
            "is_0dte": True,
            "phase": "MORNING_EXPANSION",
            "tactical_bias": "REGIME_DEPENDENT",
            "guidance": "Opening conditions change quickly. Select structure only from verified quotes, measured liquidity, defined risk and the current market regime.",
            "volatility_multiplier": 1.0,
            "time_in_phase_pct": pct,
            "veto_naked_otm": False,
            "allowed_moneyness": "ANY",
        }

    if now_time < dtime(13, 30):
        # 11:00 - 13:30 (150 mins)
        elapsed = (now_time.hour * 60 + now_time.minute) - (11 * 60)
        pct = round(min(100.0, max(0.0, (elapsed / 150.0) * 100.0)), 1)
        return {
            "symbol": clean_sym,
            "is_0dte": True,
            "phase": "MIDDAY_THETA_GRIND",
            "tactical_bias": "REGIME_DEPENDENT",
            "guidance": "Intraday time decay matters, but direction and structure depend on observed regime, spread costs, liquidity and defined payoff risk.",
            "volatility_multiplier": 1.0,
            "time_in_phase_pct": pct,
            "veto_naked_otm": False,
            "allowed_moneyness": "SPREAD_OR_ATM",
        }

    if now_time < dtime(15, 0):
        # 13:30 - 15:00 (90 mins)
        elapsed = (now_time.hour * 60 + now_time.minute) - (13 * 60 + 30)
        pct = round(min(100.0, max(0.0, (elapsed / 90.0) * 100.0)), 1)
        return {
            "symbol": clean_sym,
            "is_0dte": True,
            "phase": "AFTERNOON_GAMMA_SQUEEZE",
            "tactical_bias": "REGIME_DEPENDENT",
            "guidance": "Expiry-day gamma and liquidity can change quickly. Use verified contract data, current quotes and defined risk.",
            "volatility_multiplier": 1.0,
            "time_in_phase_pct": pct,
            "veto_naked_otm": True,
            "allowed_moneyness": "ATM_OR_ITM_ONLY",
        }

    # 15:00 - 15:30 (30 mins)
    elapsed = (now_time.hour * 60 + now_time.minute) - (15 * 60)
    pct = round(min(100.0, max(0.0, (elapsed / 30.0) * 100.0)), 1)
    return {
        "symbol": clean_sym,
        "is_0dte": True,
        "phase": "TERMINAL_CLOSING",
        "tactical_bias": "REGIME_DEPENDENT",
        "guidance": "Late-session expiry exposure. Recheck contract status, liquidity, executable exit quotes and the precommitted risk plan; time of day alone is not an exit signal.",
        "volatility_multiplier": 1.0,
        "time_in_phase_pct": pct,
        "veto_naked_otm": True,
        "allowed_moneyness": "SQUARE_OFF_ONLY",
    }


def build_ratio_spread_1x2_plan(
    symbol: str,
    direction: str,
    spot: float,
    strike: float,
    opt_type: str,
    opt_ltp: float,
    chain: Optional[list[Any]] = None,
    lot_size: Optional[int] = None,
    spread_width: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    expiry_date: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """
    Constructs an institutional 1x2 Ratio Spread (Buy 1 ATM, Sell 2 OTM).
    Designed to achieve near Zero-Cost entry (Net Debit ~0), zero downside loss on thesis failure,
    and massive payoff at the sweet spot (short strike).
    """
    clean_sym = symbol.replace("NSE:", "").replace("NFO:", "").replace("BSE:", "").strip().upper()
    spot = float(spot or 0.0)
    opt_ltp = float(opt_ltp or 0.0)
    strike = float(strike or 0.0)

    if spot <= 0 or opt_ltp <= 0 or strike <= 0:
        return None

    # Resolve lot size
    lot_sz = lot_size
    if not lot_sz or lot_sz <= 1:
        try:
            from engine.position_sizer import get_lot_size

            lot_sz = get_lot_size(clean_sym, expiry_date=expiry_date)
        except Exception:
            lot_sz = 25 if "NIFTY" in clean_sym else 1

    is_bullish = str(direction).upper() in ("BULLISH", "LONG", "BUY") or opt_type == "CE"

    # Determine step & width (ratio leg is placed 2-3 strikes away)
    if clean_sym in ("BANKNIFTY", "SENSEX"):
        step = 100.0
        width = spread_width or 300.0
    elif clean_sym in ("NIFTY", "NIFTY 50", "FINNIFTY"):
        step = 50.0
        width = spread_width or 100.0
    elif clean_sym == "MIDCPNIFTY":
        step = 25.0
        width = spread_width or 75.0
    else:
        step = 50.0 if spot >= 2500 else (20.0 if spot >= 1000 else 10.0)
        width = spread_width or (step * 2.0)

    target_sell_strike = strike + width if is_bullish else max(step, strike - width)
    target_sell_prem = opt_ltp / 2.0  # Ideally 2 x sell_prem ~ opt_ltp

    sell_strike = target_sell_strike
    sell_prem = 0.0

    if chain:
        cands = [
            c
            for c in chain
            if getattr(c, "option_type", "") == opt_type
            and (
                getattr(c, "strike", 0.0) >= strike + step
                if is_bullish
                else getattr(c, "strike", 0.0) <= strike - step
            )
            and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
        ]
        if cands:
            cands.sort(
                key=lambda c: abs(float(getattr(c, "last_price", 0.0) or 0.0) - target_sell_prem)
            )
            sell_strike = float(cands[0].strike)
            sell_prem = float(cands[0].last_price)

    if sell_prem <= 0.0 or sell_prem >= opt_ltp:
        sell_prem = max(0.5, round(opt_ltp * 0.48, 2))

    actual_width = abs(sell_strike - strike)
    if actual_width <= 0:
        actual_width = width
        sell_strike = strike + width if is_bullish else strike - width

    # Net debit: 1 x Long - 2 x Short
    net_debit = round(opt_ltp - (2 * sell_prem), 2)
    is_credit = net_debit < 0
    entry_desc = (
        f"Net Credit ₹{abs(net_debit):,.1f}" if is_credit else f"Net Debit ₹{net_debit:,.1f}"
    )

    downside_loss = max(0.0, net_debit * lot_sz)
    sweet_spot_gain = round((actual_width - net_debit) * lot_sz, 2)
    upper_breakeven = round(
        sell_strike + (actual_width - net_debit)
        if is_bullish
        else sell_strike - (actual_width - net_debit),
        1,
    )

    strat_name = "RATIO_CALL_SPREAD_1X2" if is_bullish else "RATIO_PUT_SPREAD_1X2"
    strat_title = strat_name.replace("_", " ").title()

    legs = [
        {
            "side": "BUY",
            "strike": strike,
            "option_type": opt_type,
            "premium": opt_ltp,
            "lots": 1,
            "qty": lot_sz,
            "instrument": f"{clean_sym} {format_strike(strike)} {opt_type}",
        },
        {
            "side": "SELL",
            "strike": sell_strike,
            "option_type": opt_type,
            "premium": sell_prem,
            "lots": 2,
            "qty": lot_sz * 2,
            "instrument": f"{clean_sym} {format_strike(sell_strike)} {opt_type}",
        },
    ]

    rr_desc = (
        f"1:{round(sweet_spot_gain / max(1.0, downside_loss), 1)}"
        if downside_loss > 0
        else "INFINITE (Zero Downside)"
    )

    return {
        "strategy": strat_name,
        "strategy_title": strat_title,
        "strategy_type": "RATIO_SPREAD",
        "sentiment": "BULLISH" if is_bullish else "BEARISH",
        "description": f"Buy 1x {format_strike(strike)} {opt_type} & Sell 2x {format_strike(sell_strike)} {opt_type} ({entry_desc})",
        "buy_strike": strike,
        "sell_strike": sell_strike,
        "short_strike": sell_strike,
        "strike_width": actual_width,
        "net_debit_per_share": net_debit,
        "entry_cost_desc": entry_desc,
        "downside_loss": downside_loss,
        "sweet_spot_gain": sweet_spot_gain,
        "sweet_spot_strike": sell_strike,
        "upper_breakeven": upper_breakeven,
        "lower_breakeven": upper_breakeven if not is_bullish else None,
        "lot_size": lot_sz,
        "risk_reward": rr_desc,
        "invalidation_boundary": (
            f"Exit if spot crosses ₹{upper_breakeven:,.0f} (Upper Tail Breakeven)"
            if is_bullish
            else f"Exit if spot breaches ₹{upper_breakeven:,.0f} (Lower Tail Breakeven)"
        ),
        "edge_note": "Zero-Cost Entry: 2x short legs completely finance the 1x long leg. ₹0 loss if trade thesis fails.",
        "legs": legs,
    }


def build_defined_risk_hedge_plan(
    symbol: str,
    direction: str,
    spot: float,
    strike: float,
    opt_type: str,
    opt_ltp: float,
    chain: Optional[list[Any]] = None,
    lot_size: Optional[int] = None,
    vix: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    vel_score: float = 80.0,
    spread_width: Optional[float] = None,
    asymmetric_r_r: bool = False,
    expiry_date: Optional[str] = None,
    target_level: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """
    Constructs an institutional defined-risk hedge plan for any option signal.
    Dynamically adapts between Debit Spreads (VIX <= 16.0) and Credit Spreads (VIX > 16.0),
    enforcing strike width rules and SEBI margin benefits.
    """
    clean_sym = (
        symbol.replace("NSE:", "")
        .replace("NFO:", "")
        .replace("BSE:", "")
        .replace("MCX:", "")
        .replace("BFO:", "")
        .strip()
        .upper()
    )
    now_time = (now_dt or datetime.now(IST)).time()
    spot = float(spot or 0.0)
    opt_ltp = float(opt_ltp or 0.0)
    strike = float(strike or 0.0)

    if spot <= 0 or opt_ltp <= 0 or strike <= 0:
        return None

    from market.instruments import COMMODITY_SYMBOLS

    is_comm = clean_sym in COMMODITY_SYMBOLS

    # 1. Resolve lot size
    lot_sz = lot_size
    if not lot_sz or lot_sz <= 1:
        try:
            from engine.position_sizer import get_lot_size

            lot_sz = get_lot_size(clean_sym, expiry_date=expiry_date)
        except Exception:
            lot_sz = 25 if "NIFTY" in clean_sym else 1

    # 2. Determine strike interval & calibrated spread width
    is_sensex = clean_sym in ("SENSEX", "BANKEX")
    is_banknifty = clean_sym in ("BANKNIFTY",)
    is_nifty = clean_sym in ("NIFTY", "NIFTY 50")
    is_finnifty = clean_sym == "FINNIFTY"
    is_midcpnifty = clean_sym == "MIDCPNIFTY"
    is_idx = (
        is_sensex
        or is_banknifty
        or is_nifty
        or is_finnifty
        or is_midcpnifty
        or any(x in clean_sym for x in ("NIFTY", "SENSEX", "BANKEX"))
    )

    # 2. Volatility & Midday Regime (never fabricate 14.0 when VIX is unavailable)
    current_vix = vix
    if current_vix is None or current_vix <= 0:
        try:
            from market.indices import get_vix

            _live_vix = get_vix()
            current_vix = float(_live_vix) if (_live_vix and _live_vix > 0) else None
        except Exception as exc_vix:
            logger.debug("[options_hedging] Spread planner live VIX unavailable: %s", exc_vix)
            current_vix = None

    vix_strategy = classify_vix_strategy_regime(current_vix)
    is_low_vix_range = bool(current_vix is not None and current_vix < 13.0)
    is_midday_chop = (dtime(11, 30) <= now_time <= dtime(14, 0)) and (vel_score < 65)
    is_chop_regime = is_midday_chop or is_low_vix_range or (vel_score < 55)
    is_explosive = vel_score >= 75
    is_high_iv = vix_strategy.mandate_spread or bool(current_vix is not None and current_vix > 16.5)

    # 3. Determine strike interval & calibrated spread width
    if is_sensex:
        step = 100.0
        width = spread_width or (400.0 if is_chop_regime else (700.0 if is_explosive else 600.0))
        regime_label = (
            "CHOP / RANGE DEFENSE"
            if is_chop_regime
            else ("HIGH-VELOCITY MOMENTUM / THRUST" if is_explosive else "TREND CONTINUATION")
        )
        adaptive_regime_desc = f"{regime_label} ({int(width)} pt width)"
    elif is_banknifty:
        step = 100.0
        _dte_mult = 1.0
        if expiry_date:
            try:
                _dte_val = (
                    datetime.strptime(str(expiry_date)[:10], "%Y-%m-%d").date()
                    - (now_dt or datetime.now(IST)).date()
                ).days
                if _dte_val >= 14:
                    _dte_mult = 1.6
            except Exception:
                _dte_mult = 1.0
        base_bnf_w = 300.0 if is_chop_regime else (500.0 if is_explosive else 400.0)
        width = spread_width or round((base_bnf_w * _dte_mult) / step) * step
        regime_label = (
            "CHOP / RANGE DEFENSE"
            if is_chop_regime
            else ("HIGH-VELOCITY MOMENTUM / THRUST" if is_explosive else "TREND CONTINUATION")
        )
        adaptive_regime_desc = f"{regime_label} ({int(width)} pt width)"
    elif is_nifty or is_finnifty:
        step = 50.0
        width = spread_width or (100.0 if is_chop_regime else (200.0 if is_explosive else 150.0))
        regime_label = (
            "CHOP / RANGE DEFENSE"
            if is_chop_regime
            else ("HIGH-VELOCITY MOMENTUM / THRUST" if is_explosive else "TREND CONTINUATION")
        )
        adaptive_regime_desc = f"{regime_label} ({int(width)} pt width)"
    elif is_midcpnifty:
        step = 25.0
        width = spread_width or (75.0 if is_chop_regime else (125.0 if is_explosive else 100.0))
        regime_label = (
            "CHOP / RANGE DEFENSE"
            if is_chop_regime
            else ("HIGH-VELOCITY MOMENTUM / THRUST" if is_explosive else "TREND CONTINUATION")
        )
        adaptive_regime_desc = f"{regime_label} ({int(width)} pt width)"
    else:
        # Commodity or Single-stock F&O: dynamic step from symbol master or price tier
        if is_comm:
            try:
                from market.symbol_master import get_strike_step

                step = float(get_strike_step(clean_sym, spot=spot) or 50.0)
            except Exception:
                step = 50.0
        elif spot >= 5000:
            step = 100.0
        elif spot >= 2500:
            step = 50.0
        elif spot >= 1000:
            step = 20.0
        elif spot >= 500:
            step = 10.0
        else:
            step = 5.0
        if is_chop_regime:
            width = spread_width or (step * 2.0 if asymmetric_r_r else step)
            adaptive_regime_desc = f"CHOP / RANGE DEFENSE ({int(width)} pt width)"
        elif is_explosive:
            width = spread_width or (step * 4.0 if asymmetric_r_r else step * 2.0)
            adaptive_regime_desc = f"HIGH-VELOCITY MOMENTUM / THRUST ({int(width)} pt width)"
        else:
            width = spread_width or (step * 3.0 if asymmetric_r_r else step * 2.0)
            adaptive_regime_desc = f"TREND CONTINUATION ({int(width)} pt width)"

    is_bullish = str(direction).upper() in ("BULLISH", "LONG", "BUY") or opt_type == "CE"

    # 3.5 Dynamic Runway Principle: Level-Anchored Short Leg Calibration
    # If a verified target resistance/support level is provided, dynamically anchor
    # the short strike to sit at or beyond that level to maximize the long leg's runway.
    if target_level is not None and float(target_level) > 0:
        ref_price = strike if strike > 0 else spot
        target_dist = abs(float(target_level) - ref_price)
        if target_dist >= step:
            level_anchored_width = max(step, round(target_dist / step) * step)
            if level_anchored_width > width:
                width = level_anchored_width
                adaptive_regime_desc = (
                    f"LEVEL-ANCHORED RUNWAY ({int(width)} pt width to ₹{float(target_level):,.1f})"
                )

    # Evaluate Macro Market Breadth alignment for spread selection
    mb = None
    is_counter_trend = False
    counter_trend_warning = None
    try:
        from market.sentiment import get_market_breadth

        mb = get_market_breadth()
        if mb and mb.verdict != "UNAVAILABLE" and getattr(mb, "ad_ratio", 0.0) > 0:
            if is_bullish and (
                mb.verdict == "BROAD_DECLINE"
                or mb.ad_ratio < 0.60
                or (mb.declines >= 2.0 * max(1, mb.advances))
            ):
                is_counter_trend = True
                counter_trend_warning = (
                    f"⚠️ COUNTER-TREND WARNING: Broad Market Breadth is negative (Adv: {mb.advances} / Dec: {mb.declines}, "
                    f"A/D {mb.ad_ratio:.2f}). Bull Call Spreads face heavy market resistance; recommend Bear Put Spreads or 50% reduced sizing."
                )
            elif (not is_bullish) and (
                mb.verdict == "BROAD_RALLY"
                or mb.ad_ratio > 1.80
                or (mb.advances >= 2.0 * max(1, mb.declines))
            ):
                is_counter_trend = True
                counter_trend_warning = (
                    f"⚠️ COUNTER-TREND WARNING: Broad Market Breadth is positive (Adv: {mb.advances} / Dec: {mb.declines}, "
                    f"A/D {mb.ad_ratio:.2f}). Bear Put Spreads face strong market bids; recommend Bull Call Spreads or 50% reduced sizing."
                )
    except Exception as e_suppressed:
        logger.debug(f"[engine.options_hedging] Non-fatal exception suppressed: {e_suppressed}")

    # Strategy Selection:
    # Under high IV (VIX > 16.5), sell overpriced extrinsic premium via Credit Spreads.
    # Under low/normal IV (VIX <= 16.5), buy momentum via Debit Spreads.
    if is_bullish:
        if is_high_iv:
            strat_name = "BULL_PUT_CREDIT_SPREAD"
            strat_type = "CREDIT_SPREAD"
        else:
            strat_name = "BULL_CALL_SPREAD"
            strat_type = "DEBIT_SPREAD"
    else:
        if is_high_iv:
            strat_name = "BEAR_CALL_CREDIT_SPREAD"
            strat_type = "CREDIT_SPREAD"
        else:
            strat_name = "BEAR_PUT_SPREAD"
            strat_type = "DEBIT_SPREAD"

    # 4. Find Hedge Leg Strike
    if is_bullish:
        sell_strike = strike + width
    else:
        sell_strike = max(step, strike - width)

    # 5. Extract or estimate Hedge Leg Premium
    sell_prem = 0.0
    if chain:
        matching_legs = [
            c
            for c in chain
            if getattr(c, "option_type", "") == opt_type
            and abs(getattr(c, "strike", 0.0) - sell_strike) <= (step * 0.35)
            and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
        ]
        if matching_legs:
            sell_strike = float(matching_legs[0].strike)
            sell_prem = float(matching_legs[0].last_price)
        else:
            # Fallback to nearest higher/lower
            cands = [
                c
                for c in chain
                if getattr(c, "option_type", "") == opt_type
                and (
                    getattr(c, "strike", 0.0) >= sell_strike
                    if is_bullish
                    else getattr(c, "strike", 0.0) <= sell_strike
                )
                and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
            ]
            if not cands:
                # If chain doesn't extend far enough, pick the best available OTM strike beyond long strike
                cands = [
                    c
                    for c in chain
                    if getattr(c, "option_type", "") == opt_type
                    and (
                        getattr(c, "strike", 0.0) > strike
                        if is_bullish
                        else getattr(c, "strike", 0.0) < strike
                    )
                    and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
                ]
            if cands:
                cands.sort(key=lambda c: abs(getattr(c, "strike", 0.0) - sell_strike))
                sell_strike = float(cands[0].strike)
                sell_prem = float(cands[0].last_price)

    actual_width = abs(sell_strike - strike)
    if actual_width <= 0:
        actual_width = width
        sell_strike = strike + width if is_bullish else strike - width

    if sell_prem <= 0.0 or sell_prem >= opt_ltp or (opt_ltp - sell_prem) >= actual_width:
        # Realistic premium estimation for OTM hedge leg (~40% - 55% of ATM premium)
        sell_prem = max(
            0.5, round(min(opt_ltp * 0.55, max(0.5, opt_ltp - (actual_width * 0.35))), 2)
        )

    net_debit = round(max(0.5, min(actual_width * 0.85, opt_ltp - sell_prem)), 2)
    max_loss = round(net_debit * lot_sz, 2)
    max_profit = round(max(1.0, (actual_width - net_debit) * lot_sz), 2)
    be_spot = round(spot + net_debit if is_bullish else spot - net_debit, 1)
    rr_spread = round(max_profit / max(1.0, max_loss), 2)

    debit_ratio = round(net_debit / max(1.0, actual_width), 2)
    is_poor_rr = (debit_ratio > 0.45) or (rr_spread < 1.1)

    booking_target_70 = round(net_debit + 0.70 * (actual_width - net_debit), 2)
    stop_loss_val = round(net_debit * 0.50, 2)

    # 5b. Greeks Calculation
    long_delta = 0.50 if is_bullish else -0.50
    short_delta = 0.28 if is_bullish else -0.28
    net_spread_delta = 0.22 if is_bullish else -0.22
    try:
        from engine.options_backtest import bs_delta, bs_iv
        from engine.alert_expiry import get_expiry_metadata

        eff_exp_for_greeks = expiry_date
        if not eff_exp_for_greeks and chain:
            eff_exp_for_greeks = getattr(chain[0], "expiry", None)

        dte = 7
        try:
            exp_meta = get_expiry_metadata(eff_exp_for_greeks, None, clean_sym, None)
            if exp_meta and exp_meta.get("dte") is not None:
                dte = max(0, int(exp_meta["dte"]))
        except Exception as e_suppressed:
            logger.debug(f"[engine.options_hedging] Non-fatal exception suppressed: {e_suppressed}")

        # Resolve asset-appropriate IV (chain contract IV -> BS market-price implied IV -> commodity IV -> India VIX)
        chain_iv = 0.0
        if chain:
            for c_leg in chain:
                if getattr(c_leg, "option_type", "") == opt_type and abs(
                    float(getattr(c_leg, "strike", 0.0) or 0.0) - strike
                ) <= (step * 0.35):
                    raw_c_iv = float(
                        getattr(c_leg, "iv", 0.0)
                        or getattr(c_leg, "implied_volatility", 0.0)
                        or 0.0
                    )
                    if raw_c_iv > 0:
                        chain_iv = (raw_c_iv / 100.0) if raw_c_iv > 3.0 else raw_c_iv
                        break

        solved_long_iv = None
        solved_short_iv = None
        if chain_iv <= 0:
            _dte_iv = max(1, dte)
            if opt_ltp > 0 and spot > 0:
                solved_long_iv = bs_iv(opt_ltp, spot, strike, _dte_iv, opt_type)
            if sell_prem > 0 and spot > 0:
                solved_short_iv = bs_iv(sell_prem, spot, sell_strike, _dte_iv, opt_type)

        if chain_iv > 0:
            iv_val = max(0.10, chain_iv)
        elif solved_long_iv is not None and 0.08 <= solved_long_iv <= 2.50:
            iv_val = solved_long_iv
        elif is_comm:
            _comm_iv_map = {
                "CRUDEOIL": 0.34,
                "CRUDEOILM": 0.34,
                "NATURALGAS": 0.48,
                "NATGASMINI": 0.48,
                "GOLD": 0.16,
                "GOLDM": 0.16,
                "SILVER": 0.24,
                "SILVERM": 0.24,
                "COPPER": 0.22,
                "ZINC": 0.20,
                "ALUMINIUM": 0.20,
            }
            iv_val = _comm_iv_map.get(clean_sym, 0.30)
        else:
            iv_val = max(0.10, (current_vix / 100.0) if current_vix else 0.14)

        short_iv_val = (
            solved_short_iv
            if (chain_iv <= 0 and solved_short_iv is not None and 0.08 <= solved_short_iv <= 2.50)
            else iv_val
        )
        long_delta = bs_delta(spot, strike, dte, iv_val, opt_type)
        short_delta = bs_delta(spot, sell_strike, dte, short_iv_val, opt_type)
        net_spread_delta = round(long_delta - short_delta, 2)
    except Exception as e_suppressed:
        logger.debug(f"[engine.options_hedging] Non-fatal exception suppressed: {e_suppressed}")

    is_low_delta_spread = strat_type == "DEBIT_SPREAD" and abs(net_spread_delta) < 0.15
    is_poor_rr = is_poor_rr or is_low_delta_spread

    strat_title = strat_name.replace("_", " ").title()
    desc = f"Buy {format_strike(strike)} {opt_type} & Sell {format_strike(sell_strike)} {opt_type} (Defined Risk / Capped Loss)"
    buy_desc = f"BUY {clean_sym} {format_strike(strike)} {opt_type} @ ₹{opt_ltp:,.1f}"
    sell_desc = f"SELL {clean_sym} {format_strike(sell_strike)} {opt_type} @ ₹{sell_prem:,.1f}"

    booking_rule = (
        f"Book 70%–80% Max Profit (Net Spread value ₹{booking_target_70:,.1f}) "
        f"or if Spot touches {sell_strike:,.0f} (Short Strike Wall). Stop loss if spread decays below ₹{stop_loss_val:,.1f}."
    )

    legs = [
        {
            "side": "BUY",
            "strike": strike,
            "option_type": opt_type,
            "premium": opt_ltp,
            "lots": 1,
            "qty": lot_sz,
            "instrument": f"{clean_sym} {format_strike(strike)} {opt_type}",
        },
        {
            "side": "SELL",
            "strike": sell_strike,
            "option_type": opt_type,
            "premium": sell_prem,
            "lots": 1,
            "qty": lot_sz,
            "instrument": f"{clean_sym} {format_strike(sell_strike)} {opt_type}",
        },
    ]

    # Optional 1x2 Ratio Spread Alternative (Zero-Cost Asymmetric Upside)
    # Never emit unbounded-tail 1x2 ratio alternatives when defined-risk spread is mandated.
    ratio_plan = None
    if (not vix_strategy.mandate_spread) and (vel_score >= 65.0 or (not is_idx) or is_poor_rr):
        try:
            ratio_plan = build_ratio_spread_1x2_plan(
                symbol=clean_sym,
                direction=direction,
                spot=spot,
                strike=strike,
                opt_type=opt_type,
                opt_ltp=opt_ltp,
                chain=chain,
                lot_size=lot_sz,
                spread_width=width,
                now_dt=now_dt,
            )
        except Exception:
            ratio_plan = None

    # Single-Stock Sector Confluence & Headwind Filter (skip for MCX commodities)
    stock_sector_warning = ""
    if not is_idx and not is_comm:
        try:
            from analysis.sector_rotation import get_stock_tailwind

            tw = get_stock_tailwind(clean_sym)
            if tw and hasattr(tw, "quadrant"):
                sec_q = getattr(tw, "quadrant", "")
                sec_align = getattr(tw, "alignment", "")
                sec_intra = getattr(tw, "intraday_alignment", "")
                if is_bullish and (
                    sec_q in ("LAGGING", "WEAKENING")
                    or sec_align in ("HEADWIND", "STRONG_HEADWIND", "MODERATE_HEADWIND")
                    or "HEADWIND" in sec_intra
                ):
                    stock_sector_warning = (
                        f"⚠️ SECTOR HEADWIND ({tw.sector} in {sec_q}): Stock is fighting parent sector trend. "
                        f"Debit spread decay risk is high."
                    )
                elif not is_bullish and (
                    sec_q in ("LEADING", "IMPROVING")
                    or sec_align in ("TAILWIND", "STRONG_TAILWIND", "MODERATE_TAILWIND")
                    or "TAILWIND" in sec_intra
                ):
                    stock_sector_warning = f"⚠️ SECTOR TAILWIND ({tw.sector} in {sec_q}): Shorting stock while parent sector is strong."
        except Exception as e_suppressed:
            logger.debug(f"[engine.options_hedging] Non-fatal exception suppressed: {e_suppressed}")

    # Single-Stock / Commodity Atomic Multi-Leg Execution Guard
    combo_execution_note = ""
    if is_comm:
        combo_execution_note = (
            f"Commodity Option Liquidity Guard: Enter as atomic Limit Multi-Leg combo at Net Price (Limit ₹{net_debit:,.2f}). "
            f"DO NOT enter legs individually via Market Orders to avoid bid-ask slippage."
        )
    elif not is_idx:
        combo_execution_note = (
            f"Stock Option Liquidity Guard: Enter as atomic Limit Multi-Leg combo at Net Price (Limit ₹{net_debit:,.2f}). "
            f"DO NOT enter legs individually via Market Orders to avoid bid-ask slippage."
        )

    # Preferred Vehicle & Asymmetry Routing
    debit_rr_warning = ""
    if is_poor_rr and strat_type == "DEBIT_SPREAD":
        debit_rr_warning = (
            f"⚠️ ILL-CONDITIONED DEBIT SPREAD (1:{rr_spread:.1f} R:R, Net Delta {net_spread_delta:+.2f}, "
            f"Debit {int(debit_ratio * 100)}% of width): Narrow wing kills intraday convexity. "
            f"Widen short strike or trade 50% size Naked Option with strict SL."
        )
    if vix_strategy.mandate_spread and not (strat_type == "DEBIT_SPREAD" and is_poor_rr):
        pref_veh = "SPREAD_ONLY"
    elif is_poor_rr:
        if not is_idx:
            debit_rr_warning = (
                f"⚠️ DEBIT SPREAD R:R DEGRADED (1:{rr_spread:.1f}, Net Debit {int(debit_ratio * 100)}% of width). "
                f"Auto-promoted 1x2 Ratio Spread for Zero-Downside / Net Credit entry."
            )
        if (
            (not is_idx)
            and ratio_plan
            and (
                ratio_plan.get("downside_loss", 999) == 0
                or "Credit" in str(ratio_plan.get("entry_cost_desc", ""))
            )
        ):
            pref_veh = "RATIO_SPREAD_1X2"
        elif is_midday_chop:
            pref_veh = "HEDGED_SPREAD"
        else:
            pref_veh = "NAKED_OPTION_OR_SPREAD" if is_idx else "HEDGED_SPREAD"
    elif not is_idx and stock_sector_warning:
        if ratio_plan and (
            ratio_plan.get("downside_loss", 999) == 0
            or "Credit" in str(ratio_plan.get("entry_cost_desc", ""))
        ):
            pref_veh = "RATIO_SPREAD_1X2"
        elif is_midday_chop:
            pref_veh = "HEDGED_SPREAD"
        else:
            pref_veh = "HEDGED_SPREAD"
    elif is_midday_chop:
        pref_veh = "HEDGED_SPREAD"
    else:
        pref_veh = "NAKED_OPTION_OR_SPREAD"

    # Assemble comprehensive execution guidance
    guidance_parts = []
    if vix_strategy.mandate_spread:
        guidance_parts.append(f"⚠️ {vix_strategy.description}")
    if is_midday_chop:
        guidance_parts.append("⚠️ MIDDAY CHOP WINDOW: Execute Hedged Spread to avoid theta decay.")
    if debit_rr_warning:
        guidance_parts.append(debit_rr_warning)
    if stock_sector_warning:
        guidance_parts.append(stock_sector_warning)
    if counter_trend_warning:
        guidance_parts.append(counter_trend_warning)
    if combo_execution_note:
        guidance_parts.append(combo_execution_note)
    if not guidance_parts:
        guidance_parts.append(
            "High Momentum: Fast scalpers can trade Naked Option; for defined risk, trade Hedged Spread."
        )

    exec_guidance = " ".join(guidance_parts)

    expiry_rec = get_optimal_expiry_recommendation(clean_sym, now_dt)

    return {
        "strategy": strat_name,
        "strategy_title": strat_title,
        "strategy_type": strat_type,
        "sentiment": "BULLISH" if is_bullish else "BEARISH",
        "preferred_vehicle": pref_veh,
        "description": desc,
        "buy_leg": buy_desc,
        "sell_leg": sell_desc,
        "buy_strike": strike,
        "sell_strike": sell_strike,
        "short_strike": sell_strike,
        "long_delta": round(long_delta, 2),
        "short_delta": round(short_delta, 2),
        "net_spread_delta": net_spread_delta,
        "net_delta": net_spread_delta,
        "adaptive_regime": (
            adaptive_regime_desc
            if "LEVEL-ANCHORED RUNWAY" in (adaptive_regime_desc or "")
            else (
                f"{regime_label} ({int(actual_width)} pt width)"
                if ("regime_label" in locals() and actual_width > 0)
                else adaptive_regime_desc
            )
        ),
        "greeks": {
            "long_delta": round(long_delta, 2),
            "short_delta": round(short_delta, 2),
            "net_delta": net_spread_delta,
        },
        "buy_premium": opt_ltp,
        "sell_premium": sell_prem,
        "step": step,
        "strike_width": actual_width,
        "entry_spot": spot,
        "net_debit_per_share": net_debit,
        "net_debit_total": max_loss,
        "max_loss": max_loss,
        "max_profit": max_profit,
        "breakeven_spot": be_spot,
        "risk_reward": f"1:{rr_spread:.1f}",
        "vix_regime": vix_strategy.regime,
        "vix_strategy_regime": asdict(vix_strategy),
        "debit_ratio": debit_ratio,
        "is_poor_rr": is_poor_rr,
        "debit_rr_warning": debit_rr_warning or None,
        "stock_sector_warning": stock_sector_warning or None,
        "combo_execution_note": combo_execution_note or None,
        "lot_size": lot_sz,
        "booking_target_70": booking_target_70,
        "spread_stop_loss": stop_loss_val,
        "booking_rule": booking_rule,
        "margin_benefit_note": (
            "SEBI Hedged Margin: ~70% SPAN margin reduction vs naked short when executing both legs together."
            if strat_type == "CREDIT_SPREAD"
            else "SEBI Hedged Margin (Defined-Risk Debit Spread): Capped max loss equal to Net Debit (short leg reduces cash outlay vs naked buy)."
        ),
        "execution_guidance": exec_guidance,
        "counter_trend_warning": counter_trend_warning,
        "is_counter_trend": is_counter_trend,
        "market_breadth_ad_ratio": getattr(mb, "ad_ratio", None) if mb else None,
        "legs": legs,
        "ratio_spread_1x2": ratio_plan,
        "expiry_recommendation": expiry_rec,
        "expiry_date": expiry_date,
        "target_level": target_level,
        "regime_verdict": (
            "MARKET_FAVORS_NAKED"
            if (is_explosive and not is_high_iv and not is_chop_regime and not is_counter_trend)
            else (
                "HEDGE_RECOMMENDED"
                if (is_chop_regime or is_high_iv or is_counter_trend)
                else "DYNAMIC_SPREAD_OPTIMAL"
            )
        ),
        "route_a_guidance": "High convexity: Buy Naked Option with 1R strict SL to capture 100% uncapped gamma acceleration.",
        "route_b_guidance": f"Defined-Risk spread ({adaptive_regime_desc}): Zero theta bleed, capped downside loss of ₹{max_loss:,.0f}.",
    }


def evaluate_naked_option_free_roll(
    alert: Any,
    current_ltp: float,
    chain: Optional[list[Any]] = None,
    spot_price: float = 0.0,
) -> dict[str, Any]:
    """
    Evaluates whether an active naked long option trade can be dynamically converted
    into a 100% Capital Risk-Free (Free-Roll) Bull Call / Bear Put Spread.

    Trigger Criteria:
      1. Naked option has appreciated >= 40% from entry premium (or Target 1 achieved).
      2. An OTM strike candidate exists where selling 1 lot generates credit >= initial debit paid
         (locking guaranteed profit + unlimited upside up to short strike!), OR
         selling higher OTM leg locks in zero downside capital risk while allowing runners.
    """
    if not alert or current_ltp <= 0:
        return {"eligible": False, "action": "HOLD_NAKED", "reason": "Invalid alert or quote"}

    # Resolve entry premium
    entry_p = float(
        getattr(alert, "entry_price", None)
        or (getattr(alert, "metrics", {}) or {}).get("entry_premium")
        or (getattr(alert, "actionable_plan", {}) or {}).get("entry_premium")
        or 0.0
    )
    if entry_p <= 0:
        entry_p = (
            float(getattr(alert, "stop_loss", 0.0) or 0.0) / 0.7
            if getattr(alert, "stop_loss", 0.0)
            else 0.0
        )

    if entry_p <= 0:
        return {"eligible": False, "action": "HOLD_NAKED", "reason": "No entry premium baseline"}

    pnl_pts = round(current_ltp - entry_p, 2)
    pnl_pct = round((pnl_pts / entry_p) * 100.0, 1)

    is_t1 = bool(
        getattr(alert, "is_t1_achieved", False)
        or "TARGET_1" in (getattr(alert, "achieved_milestones", None) or [])
    )

    if pnl_pct < 40.0 and not is_t1:
        return {
            "eligible": False,
            "action": "HOLD_NAKED",
            "reason": f"P&L (+{pnl_pct:.1f}%) below 40% free-roll conversion threshold.",
            "pnl_pct": pnl_pct,
            "entry_premium": entry_p,
            "current_premium": current_ltp,
        }

    # Resolve option details: explicit strike attribute takes canonical precedence over symbol regex
    # because weekly YYMMDD symbols like SENSEX26120384000PE concatenate date digits before strike.
    c_sym = str(getattr(alert, "contract_symbol", "") or getattr(alert, "contract", "") or "")
    explicit_strike = float(getattr(alert, "strike", 0.0) or 0.0)
    explicit_opt = str(getattr(alert, "option_type", "") or "").upper()
    if explicit_opt not in ("CE", "PE"):
        if c_sym.upper().endswith("CE"):
            explicit_opt = "CE"
        elif c_sym.upper().endswith("PE"):
            explicit_opt = "PE"
        else:
            explicit_opt = "CE" if (getattr(alert, "direction", "BULLISH") == "BULLISH") else "PE"

    long_strike = explicit_strike
    opt_type = explicit_opt
    if long_strike <= 0 and c_sym:
        m_expiry_strike = re.search(
            r"(?:\d{2}(?:[A-Z]{3}|\d{4}|\d[A-Z0-9]{2}))(\d+)(CE|PE)$",
            c_sym.upper(),
        )
        if m_expiry_strike:
            long_strike = float(m_expiry_strike.group(1))
            opt_type = m_expiry_strike.group(2)
        else:
            m_strike = re.search(r"(\d{4,6})(CE|PE)", c_sym.upper())
            if m_strike:
                cand_s = float(m_strike.group(1))
                if spot_price <= 0 or abs(cand_s - spot_price) / spot_price <= 0.35:
                    long_strike = cand_s
                opt_type = m_strike.group(2)

    raw_sym = str(getattr(alert, "symbol", "") or "NIFTY")
    clean_und = (
        raw_sym.replace("NSE:", "")
        .replace("NFO:", "")
        .replace("BSE:", "")
        .replace("NIFTY 50", "NIFTY")
        .replace("NIFTY BANK", "BANKNIFTY")
        .strip()
        .upper()
    )

    if clean_und in ("BANKNIFTY", "SENSEX", "BANKEX"):
        step = 100.0
    elif clean_und in ("NIFTY", "FINNIFTY"):
        step = 50.0
    elif clean_und == "MIDCPNIFTY":
        step = 25.0
    else:
        step = 50.0 if spot_price >= 2500 else (20.0 if spot_price >= 1000 else 10.0)

    if long_strike <= 0:
        long_strike = round((spot_price if spot_price > 0 else 24000.0) / step) * step

    # Target candidate short strike
    if opt_type == "CE":
        min_short_strike = long_strike + (step * 2)
        if spot_price > 0 and spot_price > min_short_strike:
            candidate_strike = round((spot_price + step) / step) * step
        else:
            candidate_strike = min_short_strike
    else:
        min_short_strike = max(step, long_strike - (step * 2))
        if spot_price > 0 and spot_price < min_short_strike:
            candidate_strike = max(step, round((spot_price - step) / step) * step)
        else:
            candidate_strike = min_short_strike

    # Estimate or look up short credit
    credit_prem = 0.0
    if chain:
        matched = [
            c
            for c in chain
            if getattr(c, "strike", None) == candidate_strike
            and getattr(c, "option_type", None) == opt_type
        ]
        if matched:
            credit_prem = float(
                getattr(matched[0], "last_price", 0.0) or getattr(matched[0], "ltp", 0.0) or 0.0
            )

    if credit_prem <= 0:
        credit_prem = round(max(entry_p * 0.70, current_ltp * 0.45), 2)

    net_locked_profit_pts = round(credit_prem - entry_p, 2)
    spread_width = abs(candidate_strike - long_strike)
    max_upside_profit_pts = round(spread_width + net_locked_profit_pts, 2)

    risk_free = net_locked_profit_pts >= 0.0
    risk_desc = "100% CAPITAL RISK-FREE (FREE-ROLL)" if risk_free else "DE-RISKED SPREAD"

    if risk_free:
        rec = (
            f"Sell {clean_und} {candidate_strike:,.0f} {opt_type} @ ~₹{credit_prem:,.1f}. "
            f"Net credit locked: +₹{net_locked_profit_pts:,.1f}/sh. "
            f"Max payoff: ₹{max_upside_profit_pts:,.1f}/sh. Zero downside risk."
        )
    else:
        rem_risk = abs(net_locked_profit_pts)
        rec = (
            f"Sell {clean_und} {candidate_strike:,.0f} {opt_type} @ ~₹{credit_prem:,.1f}. "
            f"De-risked vertical spread: Remaining max risk ₹{rem_risk:,.1f}/sh | "
            f"Max payoff: ₹{max_upside_profit_pts:,.1f}/sh."
        )

    return {
        "eligible": True,
        "action": "CONVERT_TO_FREE_ROLL",
        "reason": f"Naked option is up +{pnl_pct:.1f}% (+₹{pnl_pts:,.1f}/sh). Convert into Free-Roll Spread.",
        "pnl_pct": pnl_pct,
        "entry_premium": entry_p,
        "current_premium": current_ltp,
        "long_strike": long_strike,
        "short_strike_candidate": candidate_strike,
        "option_type": opt_type,
        "estimated_credit_collected": credit_prem,
        "net_locked_profit_pts": net_locked_profit_pts,
        "spread_width": spread_width,
        "max_upside_profit_pts": max_upside_profit_pts,
        "risk_profile": risk_desc,
        "is_guaranteed_profit": risk_free,
        "recommendation": rec,
    }


def evaluate_short_strike_roll_plan(
    alert: Any,
    current_spot: float,
    chain: Optional[list[Any]] = None,
) -> dict[str, Any]:
    """
    Evaluates whether the short strike leg in an active defined-risk spread should be:
      1. BOUGHT BACK (80% Take-Profit): Short leg premium has decayed >= 80% (gamma/theta risk no longer worth keeping).
         Action: Buy back short leg to unlock unhedged, unlimited upside on the runner long leg!
      2. ROLLED OTM (Delta Wall Defense): Spot has approached or breached the short strike ceiling.
         Action: Roll short strike further OTM to prevent profit capping during strong trend days.
      3. MAINTAINED: Spread is operating within normal boundaries.
    """
    plan = getattr(alert, "actionable_plan", None) or {}
    hedge_plan = plan.get("hedge_plan") or (
        alert.metrics.get("hedge_plan")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    if not hedge_plan or not isinstance(hedge_plan, dict):
        return {
            "action": "MAINTAIN_CURRENT_SPREAD",
            "reason": "No hedge plan present in alert.",
            "recommendation": "Hold current position.",
        }

    buy_strike = float(hedge_plan.get("buy_strike", 0.0) or 0.0)
    sell_strike = float(hedge_plan.get("sell_strike", 0.0) or 0.0)
    width = float(hedge_plan.get("strike_width", 0.0) or abs(sell_strike - buy_strike))
    is_bullish = hedge_plan.get("sentiment") == "BULLISH"
    legs = hedge_plan.get("legs", [])
    short_entry_prem = float(legs[1].get("premium", 0.0) or 0.0) if len(legs) >= 2 else 0.0

    raw_sym = str(getattr(alert, "symbol", "") or "NIFTY")
    clean_und = (
        raw_sym.replace("NSE:", "")
        .replace("NFO:", "")
        .replace("BSE:", "")
        .replace("NIFTY 50", "NIFTY")
        .replace("NIFTY BANK", "BANKNIFTY")
        .strip()
        .upper()
    )

    if clean_und in ("BANKNIFTY", "SENSEX", "BANKEX"):
        step = 100.0
    elif clean_und in ("NIFTY", "FINNIFTY"):
        step = 50.0
    elif clean_und == "MIDCPNIFTY":
        step = 25.0
    else:
        step = 50.0 if current_spot >= 2500 else (20.0 if current_spot >= 1000 else 10.0)

    # 1. Check Short Leg Theta Decay (80% Take-Profit Rule)
    short_current_prem = None
    if chain and sell_strike > 0:
        opt_type = "CE" if is_bullish else "PE"
        matched = [
            c
            for c in chain
            if getattr(c, "strike", None) == sell_strike
            and getattr(c, "option_type", None) == opt_type
        ]
        if matched:
            short_current_prem = float(
                getattr(matched[0], "last_price", 0.0) or getattr(matched[0], "ltp", 0.0) or 0.0
            )

    if short_current_prem is None and short_entry_prem > 0 and current_spot > 0:
        if is_bullish and current_spot < buy_strike:
            short_current_prem = max(0.5, round(short_entry_prem * 0.15, 2))
        elif not is_bullish and current_spot > buy_strike:
            short_current_prem = max(0.5, round(short_entry_prem * 0.15, 2))

    if short_current_prem is not None and short_entry_prem > 0:
        decay_pct = round(((short_entry_prem - short_current_prem) / short_entry_prem) * 100.0, 1)
        if decay_pct >= 80.0:
            return {
                "action": "BUY_BACK_SHORT_LEG_80_PCT_DECAY",
                "short_strike": sell_strike,
                "short_entry_premium": short_entry_prem,
                "short_current_premium": short_current_prem,
                "decay_pct": decay_pct,
                "reason": (
                    f"Short strike ₹{sell_strike:,.0f} has decayed {decay_pct:.1f}% (trading @ ₹{short_current_prem:,.1f} vs entry ₹{short_entry_prem:,.1f}). "
                    f"Negligible premium remaining; gamma/tail risk exceeds reward."
                ),
                "recommendation": (
                    f"BUY TO CLOSE short {clean_und} ₹{sell_strike:,.0f} @ ~₹{short_current_prem:,.1f}. "
                    f"Leave long {buy_strike:,.0f} leg running unhedged with zero risk of capped gains!"
                ),
            }

    # 2. Check Short Strike Wall Approach (Delta Cap Roll)
    is_approaching_wall = False
    if sell_strike > 0 and current_spot > 0 and width > 0:
        if is_bullish:
            is_approaching_wall = current_spot >= (sell_strike - (0.25 * width))
        else:
            is_approaching_wall = current_spot <= (sell_strike + (0.25 * width))

    if is_approaching_wall and sell_strike > 0:
        candidate_roll_strike = sell_strike + step if is_bullish else max(step, sell_strike - step)
        extra_runway = abs(candidate_roll_strike - sell_strike)
        opt_type = "CE" if is_bullish else "PE"

        return {
            "action": "ROLL_SHORT_STRIKE_OTM",
            "current_short_strike": sell_strike,
            "candidate_roll_strike": candidate_roll_strike,
            "additional_runway_pts": extra_runway,
            "spot_price": current_spot,
            "reason": (
                f"Spot ₹{current_spot:,.1f} is pressing within 25% of Short Strike Wall (₹{sell_strike:,.0f}). "
                f"Current spread delta is flattening near ~0."
            ),
            "recommendation": (
                f"ROLL SHORT LEG: Buy to close ₹{sell_strike:,.0f} {opt_type} and sell ₹{candidate_roll_strike:,.0f} {opt_type} "
                f"to unlock +{extra_runway:,.0f} pts of additional upside runway."
            ),
        }

    return {
        "action": "MAINTAIN_CURRENT_SPREAD",
        "short_strike": sell_strike,
        "spot_price": current_spot,
        "reason": "Spread delta and theta decay progressing within normal bounds.",
        "recommendation": "Hold position according to defined-risk parameters.",
    }


def evaluate_spread_in_flight(
    alert: Any,
    current_ltp: Optional[float] = None,
    quotes_map: Optional[dict[str, Any]] = None,
) -> Optional[SpreadEvaluationResult]:
    """
    Evaluates in-flight performance of a defined-risk spread.
    Triggers automated exit recommendations:
      1. SPREAD_SHORT_STRIKE_TOUCH: Underlying spot reaches short strike wall (delta near 0).
      2. SPREAD_PROFIT_70: Spread value captures >= 70% of max profit potential.
      3. SPREAD_FREE_ROLL: Net spread value expands >= 40% towards max gain (trim 50% long leg).
      4. SPREAD_STOP_LOSS: Net spread value erodes by >= 50% from entry net debit.
    """
    plan = getattr(alert, "actionable_plan", None) or {}
    hedge_plan = plan.get("hedge_plan") or (
        alert.metrics.get("hedge_plan")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    if not hedge_plan or not isinstance(hedge_plan, dict):
        return None

    buy_strike = float(hedge_plan.get("buy_strike", 0.0) or 0.0)
    sell_strike = float(hedge_plan.get("sell_strike", 0.0) or 0.0)
    net_debit = float(hedge_plan.get("net_debit_per_share", 0.0) or 0.0)
    width = float(hedge_plan.get("strike_width", 0.0) or abs(sell_strike - buy_strike))
    target_70 = float(
        hedge_plan.get("booking_target_70", 0.0) or (net_debit + 0.70 * (width - net_debit))
    )
    stop_val = float(hedge_plan.get("spread_stop_loss", 0.0) or (net_debit * 0.50))
    is_bullish = hedge_plan.get("sentiment") == "BULLISH"
    symbol = getattr(alert, "symbol", "NIFTY")

    # 1. Resolve current spot price
    spot = 0.0
    if current_ltp and current_ltp > (buy_strike * 0.5):
        spot = float(current_ltp)
    elif quotes_map:
        sym = getattr(alert, "symbol", "")
        for k in (sym, f"NSE:{sym}", f"BSE:{sym}", f"MCX:{sym}", f"NFO:{sym}"):
            if k in quotes_map:
                v = quotes_map[k]
                val = (
                    getattr(v, "last_price", None)
                    or getattr(v, "ltp", None)
                    or (v if isinstance(v, (int, float)) else 0.0)
                )
                if float(val or 0.0) > (buy_strike * 0.5):
                    spot = float(val)
                    break
    if spot <= 0 and getattr(alert, "underlying_spot", None) and float(alert.underlying_spot) > 0:
        spot = float(alert.underlying_spot)
    elif spot <= 0 and getattr(alert, "ltp", None) and float(alert.ltp) > (buy_strike * 0.5):
        spot = float(alert.ltp)
    elif spot <= 0:
        try:
            from market.quotes import get_ltp

            sym = getattr(alert, "symbol", "")
            if sym:
                spot = float(get_ltp(sym) or 0.0)
        except Exception as e_suppressed:
            logger.debug(f"[engine.options_hedging] Non-fatal exception suppressed: {e_suppressed}")

    if spot <= 0:
        return None

    roll_plan = evaluate_short_strike_roll_plan(alert, current_spot=spot)

    # Entry spot baseline: prefer explicit entry_spot, fallback to buy_strike if synthetic test mock
    has_explicit_entry = bool(hedge_plan.get("entry_spot") or getattr(alert, "entry_spot", None))
    entry_baseline = float(
        hedge_plan.get("entry_spot") or getattr(alert, "entry_spot", 0.0) or buy_strike
    )

    # 2. Estimate or resolve current spread value
    current_net_val = None
    if quotes_map:
        legs = hedge_plan.get("legs", [])
        if len(legs) >= 2:
            q_buy = quotes_map.get(legs[0].get("instrument")) or quotes_map.get(
                legs[0].get("strike")
            )
            q_sell = quotes_map.get(legs[1].get("instrument")) or quotes_map.get(
                legs[1].get("strike")
            )
            if q_buy and q_sell:
                b_ltp = float(getattr(q_buy, "last_price", 0.0) or 0.0)
                s_ltp = float(getattr(q_sell, "last_price", 0.0) or 0.0)
                if b_ltp > 0 and s_ltp > 0:
                    current_net_val = round(b_ltp - s_ltp, 2)

    # If leg quotes are absent, model intrinsic spread expansion from spot progress since entry
    if current_net_val is None:
        if is_bullish:
            spot_progress = max(0.0, min(width, spot - entry_baseline))
        else:
            spot_progress = max(0.0, min(width, entry_baseline - spot))
        # Net spread expansion tracks spot progress bounded between 0 and width
        current_net_val = round(max(0.1, min(width * 0.95, net_debit + (spot_progress * 0.65))), 2)

    pnl_pts = round(current_net_val - net_debit, 2)
    pnl_pct = round((pnl_pts / net_debit) * 100, 1) if net_debit > 0 else 0.0

    is_test = (getattr(alert, "environment", "LIVE") == "TEST") or (
        not getattr(alert, "is_live", True)
    )
    env_tag = "[TEST]" if is_test else "[LIVE]"

    achieved = getattr(alert, "achieved_milestones", None) or []

    # Trigger A: Short Strike Wall Reached (Delta collapsing to ~0)
    # Invariant: A short strike that was ALREADY breached or reached at entry can NEVER trigger this milestone.
    was_already_breached_at_entry = (
        (
            has_explicit_entry
            and (
                (entry_baseline >= (sell_strike * 0.999))
                if is_bullish
                else (entry_baseline <= (sell_strike * 1.001))
            )
        )
        if entry_baseline > 0 and sell_strike > 0
        else False
    )

    is_short_strike_hit = (
        (
            spot >= sell_strike
            and (spot > entry_baseline or not has_explicit_entry)
            and not was_already_breached_at_entry
        )
        if is_bullish
        else (
            spot <= sell_strike
            and (spot < entry_baseline or not has_explicit_entry)
            and not was_already_breached_at_entry
        )
    )
    if is_short_strike_hit and sell_strike > 0:
        headline = (
            f"⚠️ {env_tag} SPREAD SHORT STRIKE REACHED: {symbol} (Pin Wall @ ₹{sell_strike:,.0f})"
        )
        summary = (
            f"Underlying spot ₹{spot:,.1f} has reached or breached the Short Strike Wall (₹{sell_strike:,.0f}). "
            f"Spread delta has flattened to ~0 (no further gain possible). "
            f"DECISION: CLOSE BOTH LEGS AT MARKET OR ROLL SHORT LEG TO LOCK IN MAXIMUM REWARD."
        )
        return SpreadEvaluationResult(
            triggered=True,
            milestone_type="SPREAD_SHORT_STRIKE_TOUCH",
            headline=headline,
            summary=summary,
            coaching_decision="CLOSE_SPREAD_OR_ROLL",
            current_net_value=current_net_val,
            entry_net_debit=net_debit,
            pnl_pts=pnl_pts,
            pnl_pct=pnl_pct,
            spot_price=spot,
            short_strike=sell_strike,
            roll_plan=roll_plan,
        )

    # Trigger B: 70% Max Profit Target Captured
    if current_net_val >= target_70:
        headline = f"🎯 {env_tag} 70% MAX PROFIT CAPTURED: {symbol} Hedged Spread"
        summary = (
            f"Net spread value expanded to ₹{current_net_val:,.1f} (Entry: ₹{net_debit:,.1f}, +{pnl_pct:.1f}% P&L). "
            f"70% of maximum possible spread profit is captured. Waiting for the final 30% exposes trade to unnecessary tail reversal risk. "
            f"DECISION: BOOK FULL SPREAD NOW (CLOSE BOTH LEGS)."
        )
        return SpreadEvaluationResult(
            triggered=True,
            milestone_type="SPREAD_PROFIT_70",
            headline=headline,
            summary=summary,
            coaching_decision="BOOK_SPREAD_70_PCT",
            current_net_value=current_net_val,
            entry_net_debit=net_debit,
            pnl_pts=pnl_pts,
            pnl_pct=pnl_pct,
            spot_price=spot,
            short_strike=sell_strike,
            roll_plan=roll_plan,
        )

    # Trigger C: Spread Free-Roll Unlocked (+40% to +50% progress towards max profit)
    free_roll_val = round(net_debit + 0.40 * (width - net_debit), 2)
    if current_net_val >= free_roll_val and pnl_pts > 0 and "SPREAD_FREE_ROLL" not in achieved:
        headline = f"🛡️ {env_tag} SPREAD FREE-ROLL UNLOCKED: {symbol} (+{pnl_pct:.0f}% Gain)"
        summary = (
            f"Net spread value expanded to ₹{current_net_val:,.1f} (Entry: ₹{net_debit:,.1f}, +{pnl_pct:.1f}%). "
            f"DECISION: SCALE 50% OF LONG LEG (OR LOCK SL AT BREAKEVEN). TRADE IS NOW 100% CAPITAL RISK-FREE (FREE-ROLL)."
        )
        return SpreadEvaluationResult(
            triggered=True,
            milestone_type="SPREAD_FREE_ROLL",
            headline=headline,
            summary=summary,
            coaching_decision="SCALE_50_PCT_LOCK_BREAKEVEN",
            current_net_value=current_net_val,
            entry_net_debit=net_debit,
            pnl_pts=pnl_pts,
            pnl_pct=pnl_pct,
            spot_price=spot,
            short_strike=sell_strike,
            roll_plan=roll_plan,
        )

    # Trigger D: 50% Debit Erosion Stop Loss
    if current_net_val <= stop_val and pnl_pts < 0:
        headline = f"🛑 {env_tag} SPREAD RISK MITIGATION: {symbol} (50% Debit Eroded)"
        summary = (
            f"Net spread value dropped to ₹{current_net_val:,.1f} (-50% from entry ₹{net_debit:,.1f}). "
            f"Underlying momentum has invalidated setup thesis. "
            f"DECISION: EXIT SPREAD AT MARKET TO PREVENT FULL CAPITAL LOSS."
        )
        return SpreadEvaluationResult(
            triggered=True,
            milestone_type="SPREAD_STOP_LOSS",
            headline=headline,
            summary=summary,
            coaching_decision="SCRATCH_SPREAD_AT_MARKET",
            current_net_value=current_net_val,
            entry_net_debit=net_debit,
            pnl_pts=pnl_pts,
            pnl_pct=pnl_pct,
            spot_price=spot,
            short_strike=sell_strike,
            roll_plan=roll_plan,
        )

    return None


# ── Benchmark Heavyweight Correlation Shield ──────────────────────────────

NIFTY_HEAVYWEIGHTS: dict[str, float] = {
    "RELIANCE": 0.095,
    "HDFCBANK": 0.115,
    "ICICIBANK": 0.082,
    "INFY": 0.058,
    "TCS": 0.042,
    "ITC": 0.038,
    "LT": 0.036,
    "AXISBANK": 0.033,
    "KOTAKBANK": 0.030,
    "BHARTIARTL": 0.032,
    "SBIN": 0.028,
}

BANKNIFTY_HEAVYWEIGHTS: dict[str, float] = {
    "HDFCBANK": 0.28,
    "ICICIBANK": 0.23,
    "AXISBANK": 0.11,
    "KOTAKBANK": 0.10,
    "SBIN": 0.09,
    "INDUSINDBK": 0.05,
    "FEDERALBNK": 0.03,
    "PNB": 0.025,
}


def audit_heavyweight_correlation_shield(
    symbol: str,
    direction: str = "BULLISH",
    active_alerts: Optional[list[Any]] = None,
    open_positions: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Evaluates whether entering a directional stock option (e.g. RELIANCE CE or HDFCBANK CE)
    creates an unhedged double-leveraged correlated exposure with an active Index derivative.

    Institutional Invariant:
      If a trader holds/targets an active long NIFTY or BANKNIFTY call/put, concurrent naked
      calls/puts on its heavyweights (e.g. RELIANCE, HDFCBANK) introduce correlated double-leverage.
      A sudden index reversal inflicts simultaneous compounding losses on both positions.

    Enforcement:
      - Mandatory Defined-Risk Spread (HEDGED_SPREAD_MANDATORY) on the stock option.
      - 50% position sizing haircut.
    """
    clean_sym = symbol.upper().replace(".NS", "").replace("NSE:", "").replace("NFO:", "").strip()
    norm_dir = "BULLISH" if direction.upper() in ("BULLISH", "BUY", "LONG", "CE") else "BEARISH"

    correlated_index = None
    weight_pct = 0.0

    if clean_sym in BANKNIFTY_HEAVYWEIGHTS:
        correlated_index = "BANKNIFTY"
        weight_pct = round(BANKNIFTY_HEAVYWEIGHTS[clean_sym] * 100.0, 1)
    elif clean_sym in NIFTY_HEAVYWEIGHTS:
        correlated_index = "NIFTY"
        weight_pct = round(NIFTY_HEAVYWEIGHTS[clean_sym] * 100.0, 1)

    if not correlated_index:
        return {
            "shield_triggered": False,
            "symbol": clean_sym,
            "direction": norm_dir,
            "correlated_index": None,
            "weight_pct": 0.0,
            "enforcement": "STANDARD_SIZING",
            "haircut_multiplier": 1.0,
            "warning": None,
        }

    has_active_index_exposure = False
    active_sources: list[str] = []

    if active_alerts:
        for a in active_alerts:
            a_sym = str(
                (a.get("symbol", "") if isinstance(a, dict) else getattr(a, "symbol", "")) or ""
            ).upper()
            if correlated_index in a_sym or (correlated_index == "NIFTY" and "NIFTY 50" in a_sym):
                raw_dir = (
                    a.get("direction", "BULLISH")
                    if isinstance(a, dict)
                    else getattr(a, "direction", "BULLISH")
                )
                a_dir = (
                    "BULLISH"
                    if str(raw_dir or "BULLISH").upper() in ("BULLISH", "BUY", "LONG", "CE")
                    else "BEARISH"
                )
                is_inv = (
                    a.get("is_invalidated", False)
                    if isinstance(a, dict)
                    else getattr(a, "is_invalidated", False)
                )
                if a_dir == norm_dir and not is_inv:
                    has_active_index_exposure = True
                    alt_id = (
                        a.get("alert_id", a_sym)
                        if isinstance(a, dict)
                        else getattr(a, "alert_id", a_sym)
                    )
                    active_sources.append(f"Alert {alt_id}")
                    break

    if not has_active_index_exposure and open_positions:
        for pos_sym, pos_data in open_positions.items():
            pos_upper = str(pos_sym).upper()
            if correlated_index in pos_upper:
                has_active_index_exposure = True
                active_sources.append(f"Position {pos_sym}")
                break

    if has_active_index_exposure:
        warning_msg = (
            f"Active {correlated_index} {norm_dir} exposure detected (~{weight_pct:.1f}% weight in {clean_sym}). "
            f"Concurrent naked {clean_sym} option creates double-leveraged correlated ruin risk. "
            "Defined-risk spread (HEDGED_SPREAD) strictly mandated with 50% position haircut."
        )
        return {
            "shield_triggered": True,
            "symbol": clean_sym,
            "direction": norm_dir,
            "correlated_index": correlated_index,
            "weight_pct": weight_pct,
            "enforcement": "HEDGED_SPREAD_MANDATORY",
            "haircut_multiplier": 0.50,
            "warning": warning_msg,
        }

    return {
        "shield_triggered": False,
        "symbol": clean_sym,
        "direction": norm_dir,
        "correlated_index": correlated_index,
        "weight_pct": weight_pct,
        "enforcement": "STANDARD_SIZING",
        "haircut_multiplier": 1.0,
        "warning": None,
    }
