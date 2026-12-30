"""
engine/option_resolver.py
─────────────────────────
Institutional Option Contract, Defined-Risk Spread & Premium Resolver for Indian Derivatives (NSE / NFO / BSE).

Guarantees:
  1. Coordinate System Integrity: Resolves real Option Premiums for entry, stop-loss,
     and targets — NEVER leaks underlying spot levels into option fields.
  2. Index Derivative Policy: All index signals (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY,
     SENSEX, BANKEX) strictly resolve to defined-risk Options (CE / PE) instead of directional spot/futures.
  3. Dynamic ATM Resolution: Selects closest liquid ATM/near-the-money contract (within 2.0% of spot).
  4. VIX-Regime Strategy Matrix & Defined-Risk Spreads:
     - Elevated VIX (>= 19.0) or Event Days: Automatically constructs Defined-Risk Vertical Spreads
       (Bull Call Spread / Bear Put Spread) to eliminate post-event IV crush and Vega collapse.
     - Compressed VIX (<= 13.5): Tags high gamma-expansion potential for naked directional options.
     - Normal VIX (13.5–19.0): Disciplined ATM/near-ITM directional options.
  5. Off-Market / Fallback Resilience: Deterministic mathematical strike & premium estimation
     if broker options chain is temporarily degraded or off-market.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from config.constants import FNO_INDEX_ROOTS
from market.instruments import format_strike

logger = logging.getLogger("chanakya.engine.option_resolver")

INDEX_SYMBOLS = FNO_INDEX_ROOTS


@dataclass
class ResolvedOptionPlan:
    contract_symbol: str
    strike: float
    option_type: str  # "CE" or "PE"
    entry_premium: float
    sl_premium: float
    t1_premium: float
    t2_premium: float
    lot_size: int
    underlying_spot: float
    underlying_sl: float
    underlying_target: float
    is_estimated: bool = False
    expiry: Optional[str] = None
    t0_5_premium: Optional[float] = None
    t3_premium: Optional[float] = None
    strategy_type: str = (
        "NAKED_DIRECTIONAL"  # "NAKED_DIRECTIONAL" | "BULL_CALL_SPREAD" | "BEAR_PUT_SPREAD"
    )
    vix_regime: str = (
        "NORMAL_MOMENTUM"  # "COMPRESSED_VOL" | "NORMAL_MOMENTUM" | "ELEVATED_VOL_SPREAD"
    )
    vix_value: Optional[float] = None
    execution_style_mandate: str = "STANDARD"  # "STANDARD" | "HEDGED_SPREAD_MANDATORY"
    hedge_contract_symbol: Optional[str] = None
    hedge_strike: Optional[float] = None
    hedge_premium: Optional[float] = None
    net_debit: Optional[float] = None
    max_loss: Optional[float] = None
    max_profit: Optional[float] = None
    spread_details: Optional[dict[str, Any]] = None
    strike_tier: str = "ATM"  # "ATM" | "HIGH_GAMMA_ASYMMETRY" | "DEEP_ITM"
    execution_trigger: Optional[str] = None
    confirmation_rule: Optional[str] = None
    execution_notes: Optional[str] = None
    bid_ask_spread_pct: Optional[float] = None
    delta: Optional[float] = None
    iv: Optional[float] = None
    is_next_month_routed: bool = False
    horizon: str = "INTRADAY"
    theta_drag_pct: Optional[float] = None
    scenario_rr: Optional[float] = None

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "contract_symbol": self.contract_symbol,
            "strike": self.strike,
            "option_type": self.option_type,
            "expiry": self.expiry,
            "expiry_date": self.expiry,
            "entry_premium": self.entry_premium,
            "sl_premium": self.sl_premium,
            "t0_5_premium": self.t0_5_premium,
            "t1_premium": self.t1_premium,
            "t2_premium": self.t2_premium,
            "t3_premium": self.t3_premium,
            "lot_size": self.lot_size,
            "underlying_spot": self.underlying_spot,
            "underlying_sl": self.underlying_sl,
            "underlying_target": self.underlying_target,
            "is_estimated": self.is_estimated,
            "strategy_type": self.strategy_type,
            "vix_regime": self.vix_regime,
            "vix_value": round(self.vix_value, 2) if self.vix_value is not None else None,
            "execution_style_mandate": self.execution_style_mandate,
            "strike_tier": self.strike_tier,
            "execution_trigger": self.execution_trigger,
            "confirmation_rule": self.confirmation_rule,
            "execution_notes": self.execution_notes,
            "bid_ask_spread_pct": self.bid_ask_spread_pct,
            "delta": round(self.delta, 4) if self.delta is not None else None,
            "iv": round(self.iv, 2) if self.iv is not None else None,
            "is_next_month_routed": self.is_next_month_routed,
            "horizon": self.horizon,
            "theta_drag_pct": self.theta_drag_pct,
            "scenario_rr": self.scenario_rr,
            "order_type": "LIMIT",
            "execution_strategy": "LIMIT_WITH_PROTECTION",
            "limit_price": round(self.entry_premium * 1.005, 1),
            "protection_ceiling": round(self.entry_premium * 1.025, 1),
            "tif": "DAY",
        }
        if self.spread_details:
            d["hedged_spread"] = self.spread_details
            d["hedge_contract_symbol"] = self.hedge_contract_symbol
            d["hedge_strike"] = self.hedge_strike
            d["hedge_premium"] = self.hedge_premium
            d["net_debit"] = self.net_debit
            d["max_loss"] = self.max_loss
            d["max_profit"] = self.max_profit
        return d


def is_index_symbol(symbol: str) -> bool:
    clean = symbol.upper().replace("NSE:", "").replace("BSE:", "").strip()
    return clean in INDEX_SYMBOLS


def get_strike_step(symbol: str, spot: float = 0.0) -> float:
    from market.symbol_master import get_strike_step as _get_master_step

    return _get_master_step(symbol, spot=spot)


def extract_contract_delta(
    c: Any,
    spot: float,
    opt_type: str,
    expiry: Optional[str] = None,
) -> Optional[float]:
    """
    Extracts delta from contract, or dynamically computes Black-Scholes delta
    if missing or zero. Returns signed float (e.g. +0.50 for CE, -0.50 for PE).
    """
    d = getattr(c, "delta", None)
    if d is not None:
        try:
            d_flt = float(d)
            if math.isfinite(d_flt) and abs(d_flt) > 0.01:
                return d_flt
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[OptionResolver] Non-fatal delta parse error: {e_suppressed}")

    lp = float(getattr(c, "last_price", 0.0) or 0.0)
    stk = float(getattr(c, "strike", 0.0) or 0.0)
    exp = getattr(c, "expiry", None) or expiry
    if lp > 0.05 and stk > 0 and spot > 0 and exp:
        try:
            from analysis.options import compute_greeks

            g = compute_greeks(
                spot=spot,
                strike=stk,
                expiry=str(exp),
                option_type=opt_type,
                ltp=lp,
            )
            if g and math.isfinite(g.delta) and abs(g.delta) > 0.01:
                c.delta = g.delta
                if getattr(c, "iv", None) is None or getattr(c, "iv", 0.0) == 0:
                    c.iv = g.iv_pct
                return g.delta
        except Exception as e_suppressed:
            logger.debug(f"[OptionResolver] Non-fatal compute_greeks error: {e_suppressed}")
    return None


def resolve_option_contract(
    symbol: str,
    spot: float,
    direction: str,  # "BULLISH" / "BUY" or "BEARISH" / "SELL"
    underlying_sl: Optional[float] = None,
    underlying_target: Optional[float] = None,
    prefer_options: bool = False,
    india_vix: Optional[float] = None,
    prefer_spread: Optional[bool] = None,
    strike_tier: str = "ATM",  # "ATM" | "HIGH_GAMMA_ASYMMETRY" | "DEEP_ITM"
    roc_velocity: Optional[float] = None,
    contracts_override: Optional[list[Any]] = None,
    require_listed_contract: bool = False,
    horizon: Optional[str] = None,
    dte_days: Optional[int] = None,
    ref_time: Optional[datetime] = None,
    expiry_date: Optional[str] = None,
) -> Optional[ResolvedOptionPlan]:
    """
    Resolves real option contract and premium levels for an index or F&O stock.
    Supports VIX-regime aware automatic vertical spread construction, horizon-calibrated
    DTE/delta targeting, and Black-76 scenario pricing across SL/T1/T2 with theta decay.
    Returns None for non-F&O cash equities unless prefer_options is explicitly requested.
    """
    if spot <= 0:
        return None

    from engine.horizon_policy import resolve_horizon_spec

    h_spec = resolve_horizon_spec(horizon=horizon)
    clean_sym = symbol.upper().replace("NSE:", "").replace("BSE:", "").strip()
    is_idx = is_index_symbol(clean_sym)
    tier_upper = (strike_tier or "ATM").upper().strip()

    if not is_idx:
        try:
            from market.fno_ban import is_in_fno_ban

            if is_in_fno_ban(clean_sym):
                logger.info(
                    "[OptionResolver] Blocking option resolution for %s: underlying is in NSE F&O Ban Period.",
                    clean_sym,
                )
                return None
        except Exception as e_ban:
            logger.debug(f"[OptionResolver] F&O ban check skipped for {clean_sym}: {e_ban}")

    def _contract_ltp(contract: Any) -> float:
        raw_val = getattr(contract, "last_price", None)
        if raw_val is None or float(raw_val or 0.0) <= 0.0:
            raw_val = getattr(contract, "ltp", 0.0)
        return float(raw_val or 0.0)

    # Determine Option Type
    is_est = False
    is_bull = direction.upper() in ("BULLISH", "BUY", "LONG")
    opt_type = "CE" if is_bull else "PE"

    # Lot size resolution (effective-dated for Jan 2027+ SENSEX 20->25 & NSE stock revisions)
    lot_sz = 1
    _eff_exp = expiry_date
    if not _eff_exp and contracts_override:
        for _c in contracts_override:
            _ce = _c.get("expiry") if isinstance(_c, dict) else getattr(_c, "expiry", None)
            if _ce:
                _eff_exp = str(_ce)
                break
    try:
        from engine.position_sizer import get_lot_size
        from market.instruments import STANDARD_LOT_SIZES
        from market.rule_schedule import effective_lot_size

        lot_sz = get_lot_size(clean_sym, expiry_date=_eff_exp)
        if not lot_sz or lot_sz <= 0:
            lot_sz = effective_lot_size(
                clean_sym,
                expiry_date=_eff_exp,
                default_lot=STANDARD_LOT_SIZES.get(clean_sym, 65 if is_idx else 1),
            )
    except Exception:
        from market.instruments import STANDARD_LOT_SIZES
        from market.rule_schedule import effective_lot_size

        lot_sz = effective_lot_size(
            clean_sym,
            expiry_date=_eff_exp,
            default_lot=STANDARD_LOT_SIZES.get(clean_sym, 65 if is_idx else 1),
        )

    # If it's a cash equity with no F&O lot size and not requested, do not force options
    if not is_idx and not prefer_options and lot_sz <= 1:
        return None

    # Step 1: Resolve India VIX Regime via shared verified volatility authority
    vix_val: Optional[float] = None
    if india_vix is not None:
        try:
            v_float = float(india_vix)
            if v_float > 0 and math.isfinite(v_float):
                vix_val = v_float
        except (TypeError, ValueError):
            vix_val = None

    if vix_val is None and not require_listed_contract:
        try:
            from engine.market_dynamics_governor import get_market_dynamics_governor

            cached_vix = get_market_dynamics_governor().get_live_vix()
            if cached_vix is not None and float(cached_vix) > 0:
                vix_val = float(cached_vix)
        except Exception:
            vix_val = None

    if vix_val is None:
        try:
            from analysis.regime_governor import _fresh_live_vix

            vix_val = _fresh_live_vix()
        except Exception:
            vix_val = None

    if vix_val is None:
        try:
            from market.indices import get_vix

            fetched_vix = get_vix()
            if fetched_vix and float(fetched_vix) > 0 and math.isfinite(float(fetched_vix)):
                vix_val = float(fetched_vix)
        except Exception:
            vix_val = None

    if vix_val is None:
        if require_listed_contract:
            logger.info(
                "[OptionResolver] Holding actionable resolution for %s: verified India VIX quote unavailable",
                clean_sym,
            )
            return None
        is_est = True

    # VIX Regime Classification (SSOT: config/quant_policy.py)
    from config.quant_policy import classify_vix_regime_with_hysteresis

    _vix_cls, _, _ = classify_vix_regime_with_hysteresis(vix_val, hysteresis=0.0)
    is_slow_momentum = roc_velocity is not None and abs(float(roc_velocity)) < 0.20
    is_elevated_vix = (
        (_vix_cls in ("ELEVATED_VIX", "CRISIS_VIX")) or (prefer_spread is True) or is_slow_momentum
    )
    if is_elevated_vix:
        vix_regime = "ELEVATED_VOL_SPREAD"
        strategy_type = "BULL_CALL_SPREAD" if is_bull else "BEAR_PUT_SPREAD"
        exec_mandate = "HEDGED_SPREAD_MANDATORY"
    elif _vix_cls == "VIX_UNAVAILABLE":
        vix_regime = "VIX_UNAVAILABLE"
        strategy_type = "NAKED_DIRECTIONAL"
        exec_mandate = "STANDARD"
    elif _vix_cls == "LOW_VIX":
        vix_regime = "COMPRESSED_VOL"
        strategy_type = "NAKED_DIRECTIONAL"
        exec_mandate = "STANDARD"
    else:
        vix_regime = "NORMAL_MOMENTUM"
        strategy_type = "NAKED_DIRECTIONAL"
        exec_mandate = "STANDARD"

    # Compute effective reference IST datetime for explicit 0DTE evaluation once chain/expiry loads
    from datetime import time as dtime_type
    from config.constants import IST_ZONE as IST_Z

    ref_ist = (
        ref_time.astimezone(IST_Z)
        if ref_time is not None and getattr(ref_time, "tzinfo", None) is not None
        else (ref_time.replace(tzinfo=IST_Z) if ref_time is not None else datetime.now(IST_Z))
    )

    def _apply_explicit_0dte_gate(cand_contracts: list[Any]) -> None:
        nonlocal tier_upper, vix_regime, strategy_type, exec_mandate
        if not is_idx:
            return
        is_explicit_0dte = dte_days == 0
        if not is_explicit_0dte and (dte_days is None) and cand_contracts:
            today_ref = ref_ist.date()
            for item in cand_contracts:
                exp_raw = str(getattr(item, "expiry", "") or "").strip()
                if not exp_raw:
                    continue
                for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%b-%y", "%Y%m%d"):
                    try:
                        exp_d = datetime.strptime(exp_raw[:10], fmt).date()
                        if exp_d == today_ref:
                            is_explicit_0dte = True
                            break
                    except ValueError:
                        continue
                if is_explicit_0dte:
                    break
        if is_explicit_0dte and ref_ist.time() >= dtime_type(13, 0):
            if tier_upper == "HIGH_GAMMA_ASYMMETRY":
                tier_upper = "DEEP_ITM"
                logger.info(
                    f"[OptionResolver] 0DTE Afternoon Theta Gate on {clean_sym}: "
                    "Upgraded strike selection to DEEP_ITM (Delta >= 0.60) to eliminate OTM decay trap."
                )
            if not prefer_spread and ref_ist.time() >= dtime_type(14, 0):
                vix_regime = "ELEVATED_VOL_SPREAD"
                strategy_type = "BULL_CALL_SPREAD" if is_bull else "BEAR_PUT_SPREAD"
                exec_mandate = "HEDGED_SPREAD_MANDATORY"

    # Explicit dte_days==0 applies immediately; chain-derived expiry waits for Step 2 chain resolution
    if dte_days == 0:
        _apply_explicit_0dte_gate([])

    # Step 2: Query Live Options Chain
    chosen_contract = None
    opt_ltp = 0.0
    opt_strike = 0.0
    opt_sym = ""
    spread_pct_val: Optional[float] = None
    contract_delta: float = 0.0
    contract_iv: float = 0.0
    contracts: list[Any] = []
    step = get_strike_step(clean_sym, spot=spot)

    # SEBI Physical Settlement Expiry Week Check for Single-Stock Options:
    # During monthly expiry week (DTE <= 4), route single-stock options to next-month contract
    is_next_month = False
    recommended_expiry_str: Optional[str] = None
    if not is_idx:
        try:
            from engine.alert_expiry import (
                is_monthly_physical_expiry_week,
                resolve_recommended_derivative_expiry,
            )
            from market.options import get_expiries

            if is_monthly_physical_expiry_week(symbol=clean_sym):
                avail_exps = get_expiries(clean_sym)
                exp_res = resolve_recommended_derivative_expiry(
                    symbol=clean_sym,
                    instrument_type="OPTION",
                    available_expiries=avail_exps,
                )
                if exp_res.get("is_next_month_routed"):
                    is_next_month = True
                    recommended_expiry_str = exp_res.get("recommended_expiry")
        except Exception as e_exp_res:
            logger.debug(
                f"[OptionResolver] Expiry recommendation check for {clean_sym}: {e_exp_res}"
            )

    try:
        if contracts_override is not None:
            raw_chain = contracts_override
            if recommended_expiry_str:
                exp_matches = [
                    c
                    for c in raw_chain
                    if str(getattr(c, "expiry", "") or "").strip() == recommended_expiry_str
                ]
                if exp_matches:
                    raw_chain = exp_matches
        else:
            from engine.market_data_bus import get_chain_cached_first
            from market.options import get_options_chain

            if recommended_expiry_str:
                cached_full = get_chain_cached_first(clean_sym, allow_rest_fallback=False)
                exp_matches = [
                    c
                    for c in cached_full
                    if str(getattr(c, "expiry", "") or "").strip() == recommended_expiry_str
                ]
                raw_chain = (
                    exp_matches
                    if exp_matches
                    else get_options_chain(clean_sym, expiry=recommended_expiry_str)
                )
            else:
                raw_chain = get_chain_cached_first(clean_sym)
        contracts = (
            raw_chain.contracts
            if hasattr(raw_chain, "contracts")
            else (raw_chain if isinstance(raw_chain, list) else [])
        )
        if contracts and dte_days is None:
            _apply_explicit_0dte_gate(contracts)
        if contracts:
            # Align intraday index strike boundary with alert_scrutiny Gate 6 (1.2% distance cap),
            # falling back to 2.5% only if zero liquid contracts exist inside 1.2%.
            tight_dist_pct = (
                0.012
                if (is_idx and h_spec.is_intraday)
                else (0.025 if is_idx else max(0.045, (step * 3.5) / max(1.0, spot)))
            )
            fallback_dist_pct = 0.025 if is_idx else max(0.045, (step * 3.5) / max(1.0, spot))
            matching = [
                c
                for c in contracts
                if getattr(c, "option_type", "").upper() == opt_type
                and _contract_ltp(c) >= (1.0 if is_idx else 0.50)
                and (abs(float(getattr(c, "strike", 0.0)) - spot) / max(1.0, spot))
                <= tight_dist_pct
            ]
            if not matching and tight_dist_pct < fallback_dist_pct:
                matching = [
                    c
                    for c in contracts
                    if getattr(c, "option_type", "").upper() == opt_type
                    and _contract_ltp(c) >= (1.0 if is_idx else 0.50)
                    and (abs(float(getattr(c, "strike", 0.0)) - spot) / max(1.0, spot))
                    <= fallback_dist_pct
                ]
            # Unified Liquidity & Bid-Ask Spread Guard (aligned with scrutiny Gates 6b/26):
            # Enforce spread = (ask - bid) / mid <= 2.5% (index) or <= 4.5% (stock).
            liquid_matching = []
            max_spr_matching = 0.025 if is_idx else 0.045
            for c in matching:
                b = float(getattr(c, "bid", 0.0) or 0.0)
                a = float(getattr(c, "ask", 0.0) or 0.0)
                lp = _contract_ltp(c)
                if b > 0 and a > 0 and lp > 0:
                    mid_p = (a + b) / 2.0
                    spr = (a - b) / mid_p if mid_p > 0 else (a - b) / lp
                    if spr <= max_spr_matching:
                        liquid_matching.append(c)
                else:
                    liquid_matching.append(c)

            if liquid_matching:
                matching = liquid_matching

            # Horizon DTE filter: for Swing/Positional horizons, prefer expiries >= min_dte when available
            if not h_spec.is_intraday and h_spec.min_dte > 0:
                try:
                    from config.constants import IST_ZONE as _IST_H

                    today_d = datetime.now(_IST_H).date()
                    swing_dte_matches = []
                    for c in matching:
                        exp_raw = str(getattr(c, "expiry", "") or "").strip()
                        if not exp_raw:
                            continue
                        try:
                            exp_d = datetime.strptime(exp_raw[:10], "%Y-%m-%d").date()
                            if (exp_d - today_d).days >= h_spec.min_dte:
                                swing_dte_matches.append(c)
                        except ValueError:
                            continue
                    if swing_dte_matches:
                        matching = swing_dte_matches
                except (TypeError, ValueError, AttributeError) as exc_dte_flt:
                    logger.debug(f"[option_resolver] Swing DTE filter skipped: {exc_dte_flt}")

            if matching:
                # Zero-DTE afternoon shield (13:00–15:45 IST on contracts expiring today):
                # upgrade OTM HIGH_GAMMA_ASYMMETRY requests to DEEP_ITM (Delta >= 0.60)
                # to eliminate terminal theta collapse.
                if is_idx and tier_upper == "HIGH_GAMMA_ASYMMETRY":
                    try:
                        from datetime import time as _dtime_tier
                        from config.constants import IST_ZONE as _IST_TIER
                        from engine.alert_expiry import is_expiry_day

                        now_tier_dt = datetime.now(_IST_TIER)
                        now_tier_t = now_tier_dt.time()
                        today_iso = now_tier_dt.strftime("%Y-%m-%d")
                        chain_exps = {
                            str(getattr(c, "expiry", "") or "")[:10]
                            for c in matching
                            if getattr(c, "expiry", None)
                        }
                        expiring_today = (not chain_exps) or (today_iso in chain_exps)
                        if (
                            expiring_today
                            and is_expiry_day(clean_sym)
                            and _dtime_tier(13, 0) <= now_tier_t <= _dtime_tier(15, 45)
                        ):
                            tier_upper = "DEEP_ITM"
                    except Exception as _exc_0dte_tier:
                        logger.debug(
                            f"[option_resolver] 0DTE DEEP_ITM upgrade skipped: {_exc_0dte_tier}"
                        )

                # Pre-extract or compute deltas for near-the-money candidate contracts
                for c in matching:
                    extract_contract_delta(c, spot, opt_type, getattr(c, "expiry", None))

                if tier_upper == "ATM" and not h_spec.is_intraday:
                    d_lo, d_hi = h_spec.preferred_delta_band
                    d_mid = (d_lo + d_hi) / 2.0
                    swing_delta_cands = [
                        c
                        for c in matching
                        if getattr(c, "delta", None) is not None
                        and d_lo <= abs(float(c.delta)) <= d_hi
                    ]
                    if swing_delta_cands:
                        swing_delta_cands.sort(key=lambda c: abs(abs(float(c.delta)) - d_mid))
                        chosen = swing_delta_cands[0]
                    else:
                        chosen = matching[0]
                elif tier_upper == "HIGH_GAMMA_ASYMMETRY":
                    # Target delta ~ 0.35 (range [0.20, 0.45]) on OTM side
                    otm_delta_candidates = [
                        c
                        for c in matching
                        if (
                            float(getattr(c, "strike", 0.0)) > spot
                            if is_bull
                            else float(getattr(c, "strike", 0.0)) < spot
                        )
                        and getattr(c, "delta", None) is not None
                        and 0.20 <= abs(float(c.delta)) <= 0.45
                        and _contract_ltp(c) >= (15.0 if is_idx else 3.0)
                    ]
                    if otm_delta_candidates:
                        otm_delta_candidates.sort(key=lambda c: abs(abs(float(c.delta)) - 0.35))
                        chosen = otm_delta_candidates[0]
                    else:
                        # Fallback to strike step heuristic
                        if is_bull:
                            otm_candidates = [
                                c
                                for c in matching
                                if float(getattr(c, "strike", 0.0)) > spot
                                and (float(getattr(c, "strike", 0.0)) - spot) <= (step * 1.8)
                            ]
                            otm_candidates.sort(key=lambda c: float(getattr(c, "strike", 0.0)))
                        else:
                            otm_candidates = [
                                c
                                for c in matching
                                if float(getattr(c, "strike", 0.0)) < spot
                                and (spot - float(getattr(c, "strike", 0.0))) <= (step * 1.8)
                            ]
                            otm_candidates.sort(key=lambda c: -float(getattr(c, "strike", 0.0)))

                        min_viable_ltp = 15.0 if is_idx else 3.0
                        viable_otm = [
                            c for c in otm_candidates if _contract_ltp(c) >= min_viable_ltp
                        ]
                        if viable_otm:
                            chosen = viable_otm[0]
                        elif otm_candidates:
                            chosen = otm_candidates[0]
                        else:
                            matching.sort(
                                key=lambda c: abs(float(getattr(c, "strike", 0.0)) - spot)
                            )
                            chosen = matching[0]
                elif tier_upper == "DEEP_ITM":
                    # Target delta ~ 0.75 (range [0.65, 0.90]) on ITM side
                    itm_delta_candidates = [
                        c
                        for c in matching
                        if (
                            float(getattr(c, "strike", 0.0)) < spot
                            if is_bull
                            else float(getattr(c, "strike", 0.0)) > spot
                        )
                        and getattr(c, "delta", None) is not None
                        and 0.65 <= abs(float(c.delta)) <= 0.90
                    ]
                    if itm_delta_candidates:
                        itm_delta_candidates.sort(key=lambda c: abs(abs(float(c.delta)) - 0.75))
                        chosen = itm_delta_candidates[0]
                    else:
                        if is_bull:
                            itm_candidates = [
                                c
                                for c in matching
                                if float(getattr(c, "strike", 0.0)) < spot
                                and (spot - float(getattr(c, "strike", 0.0))) <= (step * 2.5)
                            ]
                            itm_candidates.sort(
                                key=lambda c: abs(float(getattr(c, "strike", 0.0)) - (spot - step))
                            )
                        else:
                            itm_candidates = [
                                c
                                for c in matching
                                if float(getattr(c, "strike", 0.0)) > spot
                                and (float(getattr(c, "strike", 0.0)) - spot) <= (step * 2.5)
                            ]
                            itm_candidates.sort(
                                key=lambda c: abs(float(getattr(c, "strike", 0.0)) - (spot + step))
                            )
                        chosen = itm_candidates[0] if itm_candidates else matching[0]
                else:  # Default "ATM"
                    if not h_spec.is_intraday and chosen is not None:
                        pass
                    else:
                        matching.sort(key=lambda c: abs(float(getattr(c, "strike", 0.0)) - spot))
                        chosen = matching[0]
                        # Institutional Delta Sweet-Spot (0.40 - 0.55):
                        # Prioritize sweet spot contracts, avoiding deep OTM lottery traps (|delta| < 0.35)
                        sweet_spot_candidates = [
                            c
                            for c in matching
                            if getattr(c, "delta", None) is not None
                            and 0.40 <= abs(float(c.delta)) <= 0.55
                        ]
                        if sweet_spot_candidates:
                            sweet_spot_candidates.sort(
                                key=lambda c: abs(abs(float(c.delta)) - 0.50)
                            )
                            chosen = sweet_spot_candidates[0]
                        else:
                            atm_delta_candidates = [
                                c
                                for c in matching
                                if getattr(c, "delta", None) is not None
                                and 0.35 <= abs(float(c.delta)) <= 0.65
                            ]
                            if atm_delta_candidates:
                                atm_delta_candidates.sort(
                                    key=lambda c: abs(abs(float(c.delta)) - 0.50)
                                )
                                chosen = atm_delta_candidates[0]

                if chosen is None:
                    chosen = matching[0]

                opt_sym = chosen.symbol
                opt_ltp = _contract_ltp(chosen)
                opt_strike = float(chosen.strike)
                chosen_contract = chosen

                # Step 2.5: Implied Volatility (IV) vs Realized Volatility (RV) Vega Trap Shield
                contract_iv = float(
                    getattr(chosen, "iv", 0.0) or getattr(chosen, "implied_volatility", 0.0) or 0.0
                )
                if contract_iv > 0:
                    from engine.index_calibration import get_calibrated_adr

                    calib_adr = get_calibrated_adr(clean_sym)
                    iv_rv_ratio: Optional[float] = None
                    if calib_adr and calib_adr > 0 and spot > 0:
                        realized_vol = (calib_adr / spot) * 15.8745 * 100.0
                        iv_rv_ratio = contract_iv / max(1.0, realized_vol)
                    elif vix_val is not None and vix_val > 0:
                        iv_rv_ratio = contract_iv / max(1.0, float(vix_val))

                    # When IV is bloated (IV/RV >= 1.40 or raw IV elevated), mandate defined-risk spread
                    if (
                        (iv_rv_ratio is not None and iv_rv_ratio >= 1.40)
                        or (is_idx and contract_iv >= 24.0)
                        or (not is_idx and contract_iv >= 50.0)
                    ):
                        is_elevated_vix = True
                        vix_regime = "ELEVATED_VOL_SPREAD"
                        strategy_type = "BULL_CALL_SPREAD" if is_bull else "BEAR_PUT_SPREAD"
                        exec_mandate = "HEDGED_SPREAD_MANDATORY"
                        logger.info(
                            f"[OptionResolver] High IV Vega Trap detected for {clean_sym}: "
                            f"IV={contract_iv:.1f}%, IV/RV ratio={iv_rv_ratio:.2f}x. "
                            f"Mandating {strategy_type} to eliminate Vega crush risk."
                        )
                b = float(getattr(chosen, "bid", 0.0) or 0.0)
                a = float(getattr(chosen, "ask", 0.0) or 0.0)
                if b > 0 and a > 0 and opt_ltp > 0:
                    spread_pct_val = round((a - b) / opt_ltp, 4)
                    max_viable_spr = 0.04 if is_idx else 0.08
                    if spread_pct_val > max_viable_spr:
                        if not prefer_options:
                            logger.info(
                                f"[OptionResolver] Discarding illiquid option contract for {clean_sym}: "
                                f"bid={b}, ask={a}, ltp={opt_ltp}, spread={spread_pct_val * 100:.1f}% > {max_viable_spr * 100:.1f}%. "
                                f"Defaulting to clean underlying spot execution."
                            )
                            return None
                        else:
                            is_est = True
    except Exception as e:
        logger.debug(f"[OptionResolver] Options chain query error for {clean_sym}: {e}")

    # Step 3: Deterministic Fallback if Live Chain is Down / Degraded (Preserve is_est)
    if not chosen_contract or opt_ltp <= 0:
        if require_listed_contract:
            return None

        if tier_upper == "HIGH_GAMMA_ASYMMETRY":
            if is_bull:
                opt_strike = float((math.floor(spot / step) + 1) * step)
            else:
                opt_strike = float((math.ceil(spot / step) - 1) * step)
            min_fb = 18.0 if is_idx else 3.0
        elif tier_upper == "DEEP_ITM" or not h_spec.is_intraday:
            opt_strike = float(round(spot / step) * step - (step if is_bull else -step))
            min_fb = 35.0 if is_idx else 8.0
        else:
            opt_strike = float(round(spot / step) * step)
            min_fb = 20.0 if is_idx else 5.0

        try:
            from engine.iv_history_backfill import black76_option_price
            from market.rule_schedule import monthly_expiry

            if dte_days is not None:
                eff_dte_fb = float(max(1, dte_days))
            elif not h_spec.is_intraday:
                eff_dte_fb = float(max(10, h_spec.min_dte))
            elif not is_idx:
                # Single-stock options only have monthly expiries; use calendar DTE to monthly expiry
                exch_fb = "BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"
                m_exp = monthly_expiry(ref_ist.year, ref_ist.month, exchange=exch_fb)
                if m_exp < ref_ist.date():
                    nxt_m = 1 if ref_ist.month == 12 else ref_ist.month + 1
                    nxt_y = ref_ist.year + 1 if ref_ist.month == 12 else ref_ist.year
                    m_exp = monthly_expiry(nxt_y, nxt_m, exchange=exch_fb)
                eff_dte_fb = float(max(5, (m_exp - ref_ist.date()).days))
            else:
                eff_dte_fb = 3.0

            if vix_val is None or vix_val <= 0:
                raise ValueError("Live VIX unavailable for Black-76 estimate")
            base_iv = float(vix_val) / 100.0
            eff_iv_fb = max(0.08, min(1.5, base_iv if is_idx else max(0.28, base_iv * 1.8)))
            from config.constants import RISK_FREE_RATE

            carry_fb = math.exp(RISK_FREE_RATE * (eff_dte_fb / 365.0))
            b76_px = black76_option_price(
                spot * carry_fb,
                opt_strike,
                eff_dte_fb,
                eff_iv_fb,
                option_type=opt_type,
            )
            intrinsic_fb = max(0.0, (spot - opt_strike) if is_bull else (opt_strike - spot))
            opt_ltp = round(max(min_fb, intrinsic_fb + 0.5, b76_px), 1)
        except Exception:
            intrinsic_fb = max(0.0, (spot - opt_strike) if is_bull else (opt_strike - spot))
            opt_ltp = round(max(min_fb, intrinsic_fb + 0.5, spot * 0.007), 1)

        opt_sym = f"{clean_sym} {format_strike(opt_strike)} {opt_type}"
        is_est = True

    if require_listed_contract:
        if is_est:
            logger.info(
                "[OptionResolver] Holding %s: estimated pricing is not allowed for listed contract requirement",
                opt_sym,
            )
            return None
        try:
            from market.contract_selection import resolve_active_contract

            active_res = resolve_active_contract(
                str(opt_sym), expected_underlying=clean_sym, require_fresh=True
            )
            if not active_res.is_valid or not active_res.contract:
                logger.warning(
                    "[OptionResolver] Holding %s: selected contract has no fresh active master lot: %s",
                    opt_sym,
                    active_res.rejection_reason,
                )
                return None
            lot_sz = active_res.contract.lot_size
            # Canonicalize broker-proprietary aliases (e.g. Flattrade tsym) to authoritative master ticker
            if active_res.contract.symbol:
                opt_sym = active_res.contract.symbol
        except Exception as exc:
            logger.warning(
                "[OptionResolver] Holding %s: exact master contract lookup failed: %s",
                opt_sym,
                exc,
            )
            return None

    # Step 4: Compute Premium-Space Invalidation Stop and Targets with Tiered Feasibility
    if tier_upper == "HIGH_GAMMA_ASYMMETRY":
        # High Gamma Asymmetry: -24% disciplined stop floor, explosive target expansion
        disciplined_sl_floor = round(max(0.1, opt_ltp * 0.76), 2)
        opt_t0_5 = round(opt_ltp * 1.15, 2)
        opt_t1 = round(opt_ltp * 1.35, 2)
        opt_t2 = round(opt_ltp * 1.80, 2)
        opt_t3 = round(opt_ltp * 2.80, 2)
        t1_ceiling = round(opt_ltp * 1.90, 2)
        t2_ceiling = round(opt_ltp * 2.90, 2)
        t3_ceiling = round(opt_ltp * 4.00, 2)
        exec_trig = f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE"
        conf_rule = "1_MIN_CANDLE_CLOSE_MANDATORY"
        exec_notes = (
            f"Wait for a 1-minute candle to close above ₹{opt_ltp:,.1f} before entering. "
            "Never chase unconfirmed wicks."
        )
    elif is_idx:
        # Index Options: disciplined intraday point + drawdown cap (prevents monthly 34-DTE swing targets)
        if clean_sym == "MIDCPNIFTY":
            _mid_risk = (
                min(45.0, round(opt_ltp * 0.16, 2))
                if opt_ltp >= 150.0
                else round(opt_ltp * 0.18, 2)
            )
            disciplined_sl_floor = round(max(0.1, opt_ltp - _mid_risk), 2)
            opt_t0_5 = round(opt_ltp + (_mid_risk * 1.0), 2)
            opt_t1 = round(opt_ltp + (_mid_risk * 2.0), 2)
            opt_t2 = round(opt_ltp + (_mid_risk * 3.2), 2)
            opt_t3 = round(opt_ltp + (_mid_risk * 5.0), 2)
            t1_ceiling = round(max(opt_ltp * 1.38, opt_ltp + (_mid_risk * 2.5)), 2)
            t2_ceiling = round(max(opt_ltp * 1.65, opt_ltp + (_mid_risk * 4.0)), 2)
            t3_ceiling = round(max(opt_ltp * 2.10, opt_ltp + (_mid_risk * 6.0)), 2)
        else:
            disciplined_sl_floor = round(max(0.1, opt_ltp * 0.82), 2)
            if opt_ltp >= 350:
                # Expensive Index contracts (e.g. Bank Nifty / Sensex ₹600-₹1200):
                # Allow 2.0R+ target ceilings against -18% risk floor so Tier-2 scrutiny R:R is not clipped to 1.22
                opt_t0_5 = round(opt_ltp * 1.12, 2)
                opt_t1 = round(opt_ltp * 1.36, 2)
                opt_t2 = round(opt_ltp * 1.65, 2)
                opt_t3 = round(opt_ltp * 2.00, 2)
                t1_ceiling = round(opt_ltp * 1.48, 2)
                t2_ceiling = round(opt_ltp * 1.88, 2)
                t3_ceiling = round(opt_ltp * 2.45, 2)
            else:
                # Lower-premium Index contracts (e.g. Nifty ATM ₹80-₹200):
                opt_t0_5 = round(opt_ltp * 1.10, 2)
                opt_t1 = round(opt_ltp * 1.28, 2)
                opt_t2 = round(opt_ltp * 1.55, 2)
                opt_t3 = round(opt_ltp * 1.90, 2)
                t1_ceiling = round(opt_ltp * 1.60, 2)
                t2_ceiling = round(opt_ltp * 2.20, 2)
                t3_ceiling = round(opt_ltp * 3.00, 2)
        exec_trig = f"CMP_OR_PULLBACK_₹{opt_ltp:,.1f}"
        conf_rule = "STANDARD_EXECUTION"
        exec_notes = f"Enter near ₹{opt_ltp:,.1f} on pullback or confirmation."
    else:
        # Stock Options: -15% floor for high-premium monthly (>= ₹150), -22% otherwise
        _stk_dd = 0.85 if opt_ltp >= 150.0 else 0.78
        disciplined_sl_floor = round(max(0.1, opt_ltp * _stk_dd), 2)
        opt_t0_5 = round(opt_ltp * (1.08 if opt_ltp >= 150.0 else 1.12), 2)
        opt_t1 = round(opt_ltp * (1.20 if opt_ltp >= 150.0 else 1.35), 2)
        opt_t2 = round(opt_ltp * (1.35 if opt_ltp >= 150.0 else 1.58), 2)
        opt_t3 = round(opt_ltp * (1.55 if opt_ltp >= 150.0 else 1.90), 2)
        t1_ceiling = round(opt_ltp * (1.25 if opt_ltp >= 150.0 else 1.55), 2)
        t2_ceiling = round(opt_ltp * (1.42 if opt_ltp >= 150.0 else 1.95), 2)
        t3_ceiling = round(opt_ltp * (1.70 if opt_ltp >= 150.0 else 2.50), 2)
        exec_trig = f"CMP_OR_PULLBACK_₹{opt_ltp:,.1f}"
        conf_rule = "STANDARD_EXECUTION"
        exec_notes = f"Enter near ₹{opt_ltp:,.1f} on pullback or confirmation."

    opt_sl = disciplined_sl_floor

    # Dynamic option stop-loss & target calibration using actual contract delta
    contract_delta = abs(float(getattr(chosen_contract, "delta", 0.0) or 0.0))
    if 0.15 <= contract_delta <= 0.95:
        delta_est = round(contract_delta, 3)
    else:
        delta_est = (
            0.40
            if tier_upper == "HIGH_GAMMA_ASYMMETRY"
            else (0.65 if tier_upper == "DEEP_ITM" else 0.50)
        )
    # Incorporate GEX / OI Wall headroom awareness for Index chains
    if is_idx and contracts and underlying_sl and underlying_sl > 0:
        try:
            from market.options import compute_chain_gex

            gex_res = compute_chain_gex(contracts, spot=spot)
            if isinstance(gex_res, dict) and gex_res.get("status") != "UNAVAILABLE":
                opp_wall = gex_res.get("call_wall") if is_bull else gex_res.get("put_wall")
                if opp_wall and float(opp_wall) > 0:
                    room_to_wall = (float(opp_wall) - spot) if is_bull else (spot - float(opp_wall))
                    spot_risk_ref = abs(spot - underlying_sl)
                    if 0 < room_to_wall < (spot_risk_ref * 1.15):
                        is_elevated_vix = True
                        strategy_type = "BULL_CALL_SPREAD" if is_bull else "BEAR_PUT_SPREAD"
                        exec_mandate = "HEDGED_SPREAD_MANDATORY"
                        exec_notes = f"{exec_notes} | OI/GEX Wall @ ₹{float(opp_wall):,.0f} caps headroom — hedged spread mandated."
        except Exception as e_gex:
            logger.debug(f"[option_resolver] GEX wall headroom check skipped: {e_gex}")

    if underlying_sl and underlying_sl > 0:
        spot_risk = abs(spot - underlying_sl)
        # Include 0.5x live bid-ask spread cushion so spread fluctuations don't instant-stop tight SLs
        live_b = float(getattr(chosen_contract, "bid", 0.0) or 0.0) if chosen_contract else 0.0
        live_a = float(getattr(chosen_contract, "ask", 0.0) or 0.0) if chosen_contract else 0.0
        spread_pad = 0.5 * max(0.0, live_a - live_b) if (live_b > 0 and live_a > live_b) else 0.0
        estimated_prem_risk = spot_risk * delta_est + spread_pad
        if 0 < estimated_prem_risk < opt_ltp:
            opt_sl = round(max(disciplined_sl_floor, opt_ltp - estimated_prem_risk), 2)

    if not h_spec.is_intraday:
        t1_ceiling = max(t1_ceiling, round(opt_ltp * 2.50, 2))
        t2_ceiling = max(t2_ceiling, round(opt_ltp * 3.80, 2))
        t3_ceiling = max(t3_ceiling, round(opt_ltp * 5.20, 2))

    if underlying_target and underlying_target > 0:
        spot_gain = abs(underlying_target - spot)
        estimated_prem_gain = spot_gain * delta_est
        if estimated_prem_gain > 0:
            opt_t1 = round(min(t1_ceiling, max(opt_t1, opt_ltp + estimated_prem_gain)), 2)
            opt_t2 = round(min(t2_ceiling, max(opt_t2, opt_ltp + 1.8 * estimated_prem_gain)), 2)
            opt_t3 = round(
                min(t3_ceiling, max(opt_t3, opt_t2 * 1.18, opt_ltp + 2.6 * estimated_prem_gain)), 2
            )

    # Black-76 scenario calibration accounting for Gamma convexity & holding Theta decay
    theta_drag_pct: Optional[float] = None
    scenario_rr: Optional[float] = None
    if underlying_sl and underlying_sl > 0 and underlying_target and underlying_target > 0:
        try:
            from engine.option_target_calibration import price_option_scenario_grid

            scen = price_option_scenario_grid(
                spot=spot,
                strike=opt_strike,
                opt_ltp=opt_ltp,
                underlying_sl=underlying_sl,
                underlying_t1=underlying_target,
                option_type=opt_type,
                dte_days=dte_days,
                iv=contract_iv if contract_iv > 0 else vix_val,
                horizon=h_spec.horizon,
                iv_crush_pct=-0.10 if is_elevated_vix else 0.0,
            )
            if scen is not None:
                theta_drag_pct = scen.theta_drag_pct
                scenario_rr = scen.scenario_rr
                if scen.scenario_t1_premium > opt_ltp:
                    opt_t1 = round(min(t1_ceiling, max(opt_t1, scen.scenario_t1_premium)), 2)
                if scen.scenario_t2_premium > opt_t1:
                    opt_t2 = round(min(t2_ceiling, max(opt_t2, scen.scenario_t2_premium)), 2)
        except (TypeError, ValueError, AttributeError) as exc_scen:
            logger.debug(f"[option_resolver] Scenario grid refinement skipped: {exc_scen}")

    # Defensive guarantee: Strict ascending target hierarchy
    if opt_t2 <= opt_t1:
        opt_t2 = round(opt_t1 * 1.15, 2)
    if opt_t3 <= opt_t2:
        opt_t3 = round(opt_t2 * 1.18, 2)

    if is_est:
        vix_note = f"assumed VIX={vix_val:.1f}" if vix_val is not None else "live VIX unavailable"
        exec_notes = (
            f"[ESTIMATE - RESEARCH ONLY] Modeled option levels (live chain unavailable; {vix_note}). "
            f"Not verified for execution. {exec_notes}"
        )

    opt_exp = getattr(chosen_contract, "expiry", None) if chosen_contract else None

    # Step 5: Construct Defined-Risk Vertical Spread if High VIX Regime
    hedge_contract_sym: Optional[str] = None
    hedge_strike: Optional[float] = None
    hedge_prem: Optional[float] = None
    net_debit: Optional[float] = None
    max_loss: Optional[float] = None
    max_profit: Optional[float] = None
    spread_dict: Optional[dict[str, Any]] = None

    if is_elevated_vix:
        otm_steps = 3 if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX") else 2
        hedge_strike = float(
            opt_strike + (otm_steps * step) if is_bull else opt_strike - (otm_steps * step)
        )

        chosen_hedge = None
        if contracts:
            prim_exp_str = (
                str(getattr(chosen_contract, "expiry", "") or "").strip() if chosen_contract else ""
            )
            hedge_matches = [
                c
                for c in contracts
                if getattr(c, "option_type", "").upper() == opt_type
                and float(getattr(c, "strike", 0.0) or 0.0) == hedge_strike
                and _contract_ltp(c) > 0
                and (
                    not prim_exp_str or str(getattr(c, "expiry", "") or "").strip() == prim_exp_str
                )
            ]
            if hedge_matches:
                chosen_hedge = hedge_matches[0]

        if require_listed_contract:
            # Actionable spread: require exact active listed hedge, matching expiry/lot/venue, non-crossed book, viable debit
            hedge_valid = False
            if chosen_hedge and chosen_contract:
                try:
                    from market.contract_selection import resolve_active_contract

                    hedge_sym_val = getattr(chosen_hedge, "symbol", "")
                    active_hedge = resolve_active_contract(
                        str(hedge_sym_val), expected_underlying=clean_sym, require_fresh=True
                    )
                    if active_hedge.is_valid and active_hedge.contract:
                        hedge_exp = getattr(chosen_hedge, "expiry", None)
                        prim_exp = getattr(chosen_contract, "expiry", None)
                        same_exp = bool(hedge_exp and prim_exp and str(hedge_exp) == str(prim_exp))
                        same_lot = bool(active_hedge.contract.lot_size == lot_sz)
                        valid_strikes = (
                            opt_strike < hedge_strike if is_bull else hedge_strike < opt_strike
                        )
                        buy_ask = float(getattr(chosen_contract, "ask", 0.0) or 0.0)
                        buy_bid = float(getattr(chosen_contract, "bid", 0.0) or 0.0)
                        sell_bid = float(getattr(chosen_hedge, "bid", 0.0) or 0.0)
                        sell_ask = float(getattr(chosen_hedge, "ask", 0.0) or 0.0)

                        valid_quotes = (
                            buy_ask > 0
                            and buy_bid > 0
                            and buy_bid <= buy_ask
                            and sell_bid > 0
                            and sell_ask > 0
                            and sell_bid <= sell_ask
                        )

                        if same_exp and same_lot and valid_strikes and valid_quotes:
                            indicative_debit = round(buy_ask - sell_bid, 2)
                            strike_width = abs(hedge_strike - opt_strike)
                            if 0 < indicative_debit < strike_width:
                                hedge_valid = True
                                hedge_contract_sym = chosen_hedge.symbol
                                hedge_prem = sell_bid
                                net_debit = indicative_debit
                                max_loss = round(net_debit * lot_sz, 2)
                                max_profit = round((strike_width - net_debit) * lot_sz, 2)
                                rr_spread = round(max_profit / max(1.0, max_loss), 2)
                            else:
                                logger.info(
                                    "[OptionResolver] Actionable spread held: debit ₹%.2f unviable for width ₹%.2f",
                                    indicative_debit,
                                    strike_width,
                                )
                except Exception as e_spr:
                    logger.debug("[OptionResolver] Spread validation exception: %s", e_spr)

            if hedge_valid:
                spread_dict = {
                    "strategy_name": strategy_type,
                    "sentiment": "BULLISH" if is_bull else "BEARISH",
                    "net_cashflow": net_debit,
                    "flow_type": "NET_DEBIT",
                    "max_loss": max_loss,
                    "max_profit": max_profit,
                    "risk_reward_ratio": rr_spread,
                    "legs": [
                        {
                            "option_type": opt_type,
                            "strike": opt_strike,
                            "side": "BUY",
                            "symbol": opt_sym,
                            "premium": round(buy_ask, 2),
                            "quantity": lot_sz,
                        },
                        {
                            "option_type": opt_type,
                            "strike": hedge_strike,
                            "side": "SELL",
                            "symbol": hedge_contract_sym,
                            "premium": round(sell_bid, 2),
                            "quantity": lot_sz,
                        },
                    ],
                    "breakeven_point": round(
                        opt_strike + net_debit if is_bull else opt_strike - net_debit, 1
                    ),
                    "thesis": (
                        f"Elevated India VIX ({vix_val:.1f} >= 16.0) favors defined-risk vertical spread to mitigate volatility crush and limit maximum risk to net debit."
                        if vix_val is not None
                        else "Defined-risk vertical spread mandated to mitigate volatility crush and limit maximum risk to net debit."
                    ),
                }
            else:
                hedge_contract_sym = None
                hedge_strike = None
                hedge_prem = None
                net_debit = None
                max_loss = None
                max_profit = None
                spread_dict = None
                if exec_mandate == "HEDGED_SPREAD_MANDATORY":
                    logger.info(
                        "[OptionResolver] Holding actionable setup for %s: hedged spread mandatory but no viable listed hedge found",
                        clean_sym,
                    )
                    return None
                strategy_type = "NAKED_DIRECTIONAL"
        else:
            # Research / Estimate Mode
            if chosen_hedge and _contract_ltp(chosen_hedge) > 0:
                hedge_contract_sym = chosen_hedge.symbol
                hedge_prem = _contract_ltp(chosen_hedge)
            else:
                hedge_contract_sym = f"{clean_sym} {format_strike(hedge_strike)} {opt_type}"
                hedge_prem = round(max(2.0, opt_ltp * 0.42), 1)
                is_est = True

            strike_width = abs(hedge_strike - opt_strike)
            net_debit = round(max(1.0, opt_ltp - hedge_prem), 2)
            if strike_width > 0 and net_debit >= (strike_width * 0.85):
                net_debit = round(strike_width * 0.55, 2)
                hedge_prem = round(max(1.0, opt_ltp - net_debit), 2)
                is_est = True

            max_loss = round(net_debit * lot_sz, 2)
            max_profit = round(max(0.0, (strike_width - net_debit) * lot_sz), 2)
            rr_spread = round(max_profit / max(1.0, max_loss), 2)

            spread_dict = {
                "strategy_name": strategy_type,
                "sentiment": "BULLISH" if is_bull else "BEARISH",
                "net_cashflow": net_debit,
                "flow_type": "NET_DEBIT",
                "max_loss": max_loss,
                "max_profit": max_profit,
                "risk_reward_ratio": rr_spread,
                "is_research_estimate": is_est,
                "legs": [
                    {
                        "option_type": opt_type,
                        "strike": opt_strike,
                        "side": "BUY",
                        "symbol": opt_sym,
                        "premium": opt_ltp,
                        "quantity": lot_sz,
                    },
                    {
                        "option_type": opt_type,
                        "strike": hedge_strike,
                        "side": "SELL",
                        "symbol": hedge_contract_sym,
                        "premium": hedge_prem,
                        "quantity": lot_sz,
                    },
                ],
                "breakeven_point": round(
                    opt_strike + net_debit if is_bull else opt_strike - net_debit, 1
                ),
                "thesis": (
                    f"Research Spread Model (VIX={vix_val:.1f})"
                    if vix_val is not None
                    else "Research Spread Model (VIX=UNAVAILABLE)"
                ),
            }

    return ResolvedOptionPlan(
        contract_symbol=opt_sym,
        strike=opt_strike,
        option_type=opt_type,
        entry_premium=opt_ltp,
        sl_premium=opt_sl,
        t1_premium=opt_t1,
        t2_premium=opt_t2,
        lot_size=lot_sz,
        underlying_spot=spot,
        underlying_sl=underlying_sl
        or (round(spot * 0.99, 1) if is_bull else round(spot * 1.01, 1)),
        underlying_target=underlying_target
        or (round(spot * 1.02, 1) if is_bull else round(spot * 0.98, 1)),
        is_estimated=is_est,
        expiry=opt_exp,
        t0_5_premium=opt_t0_5,
        t3_premium=opt_t3,
        strategy_type=strategy_type,
        vix_regime=vix_regime,
        vix_value=vix_val,
        execution_style_mandate=exec_mandate,
        hedge_contract_symbol=hedge_contract_sym,
        hedge_strike=hedge_strike,
        hedge_premium=hedge_prem,
        net_debit=net_debit,
        max_loss=max_loss,
        max_profit=max_profit,
        spread_details=spread_dict,
        strike_tier=tier_upper,
        execution_trigger=exec_trig,
        confirmation_rule=conf_rule,
        execution_notes=exec_notes,
        bid_ask_spread_pct=spread_pct_val,
        delta=contract_delta if contract_delta > 0 else None,
        iv=contract_iv if contract_iv > 0 else None,
        is_next_month_routed=is_next_month,
        horizon=h_spec.horizon,
        theta_drag_pct=theta_drag_pct,
        scenario_rr=scenario_rr,
    )


def build_spot_anchored_option_overlay(
    resolved_opt: Any,
    *,
    clean_sym: str,
    spot: float,
    spot_sl: float,
    spot_target: float,
) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    """
    Build unified option-recommendation metrics and dual-coordinate `actionable_plan`
    for spot-anchored setups (`CHART_*`, `INSTITUTIONAL_*`, `STRAT_*`, `BREAKOUT_RETEST`)
    without leaking option premiums onto spot `trigger_level`/`stop_loss`/`target_level`.
    """
    if resolved_opt is None or float(getattr(resolved_opt, "entry_premium", 0.0) or 0.0) <= 0:
        return {}, None

    opt_entry = float(resolved_opt.entry_premium)
    opt_sl = float(resolved_opt.sl_premium)
    opt_t1 = float(resolved_opt.t1_premium)
    opt_t2 = getattr(resolved_opt, "t2_premium", None)
    opt_type = str(getattr(resolved_opt, "option_type", "") or "CE").upper()

    extra_metrics: dict[str, Any] = {
        "option_contract": resolved_opt.contract_symbol,
        "option_entry": opt_entry,
        "option_sl": opt_sl,
        "option_t1": opt_t1,
    }
    if opt_t2 is not None:
        extra_metrics["option_t2"] = float(opt_t2)

    actionable_plan: dict[str, Any] = {
        "action": f"BUY {opt_type}",
        "instrument_type": "OPTION",
        "preferred_vehicle": "DEFINED_RISK_OPTION",
        "contract_symbol": resolved_opt.contract_symbol,
        "strike": getattr(resolved_opt, "strike", None),
        "option_type": opt_type,
        "option_entry": f"₹{opt_entry:,.2f}",
        "option_sl": f"₹{opt_sl:,.2f}",
        "option_target": f"₹{opt_t1:,.2f}",
        "option_target_1": f"₹{opt_t1:,.2f}",
        "option_target_2": f"₹{float(opt_t2):,.2f}" if opt_t2 else None,
        "lot_size": getattr(resolved_opt, "lot_size", 1),
        "underlying_symbol": clean_sym,
        "underlying_spot": f"₹{spot:,.1f}",
        "spot_stop_loss": spot_sl,
        "underlying_sl": spot_sl,
        "underlying_target": spot_target,
        "option_plan": resolved_opt.as_dict(),
    }
    return extra_metrics, actionable_plan
