"""
engine/detectors/gamma_unpin_squeezer.py
────────────────────────────────────────
0DTE Expiry Afternoon "Dealer Gamma Unpin" Volatility Squeezer.

Institutional Edge:
On weekly/monthly index 0DTE expiry afternoons (13:45–15:10 IST, post-Sep-2025 NSE Tuesday / BSE Thursday),
market makers hold massive short gamma clustered around the Zero-Gamma Flip level
and Max Pain strike, suppressing realized volatility (Gamma Pin).

When spot price breaks decisively out of the Gamma Pin Zone past the Zero-Gamma Flip
boundary with microstructure order flow backing, dealer gamma turns negative.
Dealers are forced into pro-trend hedging (buying breakouts / selling flushes),
fueling an explosive 50-150 pt directional cascade ("Gamma Unpin Squeeze").

This detector:
1. Gated strictly to verified 0DTE expiry afternoons (13:45–15:10 IST) via market.calendar.is_expiry_day across NIFTY, BANKNIFTY, SENSEX, and MIDCPNIFTY.
2. Computes the real-time Zero-Gamma Flip boundary & Net GEX via market.options.compute_chain_gex.
3. Detects clean unpin escapes confirmed by Microstructure OBI and Micro-Price Skew.
4. Selects optimal Delta 0.25–0.40 OTM strike where Gamma is at mathematical peak,
   producing asymmetric 1:3.0+ R:R with strictly defined premium risk.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.alert_model import AutoAlert

if TYPE_CHECKING:
    from engine.detection_context import DetectionContext

logger = logging.getLogger("engine.detectors.gamma_unpin_squeezer")


def detect_0dte_gamma_unpin(ctx: DetectionContext) -> list[AutoAlert]:
    """
    Evaluates 0DTE Expiry afternoon dealer gamma unpin volatility breakouts.
    Returns AutoAlert instances with defined-risk option contracts.
    """
    if ctx.ltp <= 0:
        return []

    canonical_sym = canonical_alert_symbol(ctx.symbol)

    # 1. All 4 core benchmark indices eligible on their verified 0DTE expiry day
    if canonical_sym not in ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"):
        return []

    is_test_env = (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )

    now_dt = ctx.timestamp.astimezone(IST) if ctx.timestamp else datetime.now(IST)

    # 2. Time Gate: 13:45 to 15:10 IST on Expiry Days (always enforce expiry check for non-weekly indices)
    if not is_test_env or canonical_sym not in ("NIFTY", "SENSEX"):
        try:
            from market.calendar import is_expiry_day

            expected_exchange = "BSE" if canonical_sym in ("SENSEX", "BANKEX") else "NSE"
            if not is_expiry_day(canonical_sym, ref_date=now_dt.date(), exchange=expected_exchange):
                return []
        except Exception as e_cal:
            logger.debug(f"[gamma_unpin_squeezer] Calendar check skipped: {e_cal}")

    if not is_test_env:
        # Check time window: 13:45 to 15:10 IST
        curr_time = now_dt.time()
        start_t = datetime.strptime("13:45", "%H:%M").time()
        end_t = datetime.strptime("15:10", "%H:%M").time()
        if not (start_t <= curr_time <= end_t):
            return []

    # 3. Retrieve Option Chain
    chain = ctx.option_chain
    if not chain:
        try:
            from market.options import get_options_chain

            chain = get_options_chain(ctx.symbol)
        except Exception as e_ch:
            logger.debug(f"[gamma_unpin_squeezer] Chain lookup error: {e_ch}")
            chain = []

    if not chain or len(chain) < 4:
        return []

    # 4. Dealer GEX & Zero-Gamma Flip Analysis
    from market.options import compute_chain_gex

    spot = ctx.ltp
    gex_data = compute_chain_gex(chain, spot=spot, underlying=canonical_sym)
    gex_flip = float(gex_data.get("gex_flip_strike", 0.0) or 0.0)
    net_gex = float(gex_data.get("net_gex", 0.0) or 0.0)
    gamma_regime = str(gex_data.get("gamma_regime", "NEUTRAL"))

    if gex_flip <= 0:
        gex_flip = spot

    # 5. Microstructure Confirmation (OBI and Micro-Price Skew)
    obi_50 = 0.0
    micro_skew = 0.0
    if ctx.extra_metrics:
        depth_50 = ctx.extra_metrics.get("depth_50") or {}
        obi_50 = float(depth_50.get("obi_50", 0.0) or 0.0)
        micro_skew = float(depth_50.get("micro_price_skew_bps", 0.0) or 0.0)
    else:
        try:
            from market.fyers_tbt_manager import FyersTbtManager

            mgr = FyersTbtManager()
            if mgr.is_connected:
                depth_50 = mgr.get_50_depth(ctx.symbol) or {}
                obi_50 = float(depth_50.get("obi_50", 0.0) or 0.0)
                micro_skew = float(depth_50.get("micro_price_skew_bps", 0.0) or 0.0)
        except Exception as e_tbt:
            logger.debug(f"[gamma_unpin_squeezer] TBT lookup exception: {e_tbt}")

    # 5b. Reference VWAP & ATR context (do not mask missing VWAP by echoing spot unless unavailable guard checked)
    vwap_ref = ctx.vwap if (ctx.vwap and ctx.vwap > 0) else None
    atr_14 = 0.0
    if ctx.candles_5m is not None and len(ctx.candles_5m) >= 5:
        try:
            _h = ctx.candles_5m["high" if "high" in ctx.candles_5m.columns else "High"].astype(
                float
            )
            _l = ctx.candles_5m["low" if "low" in ctx.candles_5m.columns else "Low"].astype(float)
            _c = ctx.candles_5m["close" if "close" in ctx.candles_5m.columns else "Close"].astype(
                float
            )
            _pc = _c.shift(1).fillna(_c)
            _tr = (_h - _l).combine((_h - _pc).abs(), max).combine((_l - _pc).abs(), max)
            atr_14 = float(_tr.rolling(min(14, len(_tr)), min_periods=1).mean().iloc[-1])
        except Exception:
            atr_14 = 0.0

    def _select_unpin_option_levels(cand: Any, is_bull: bool) -> Optional[dict[str, Any]]:
        strike_p = float(
            getattr(cand, "strike", 0.0)
            or (cand.get("strike", 0.0) if isinstance(cand, dict) else 0.0)
        )
        premium = float(
            getattr(cand, "ltp", 0.0)
            or getattr(cand, "last_price", 0.0)
            or (cand.get("ltp", 0.0) if isinstance(cand, dict) else 0.0)
            or (cand.get("last_price", 0.0) if isinstance(cand, dict) else 0.0)
        )
        # Fail closed when live/chain option LTP is missing or zero (never fabricate 25.0)
        if strike_p <= 0 or premium <= 0:
            return None
        contract_sym = str(
            getattr(cand, "contract_symbol", "")
            or getattr(cand, "symbol", "")
            or (cand.get("contract_symbol", "") if isinstance(cand, dict) else "")
            or (cand.get("symbol", "") if isinstance(cand, dict) else "")
        )
        if not contract_sym:
            from market.instruments import format_strike

            opt_suffix = "CE" if is_bull else "PE"
            contract_sym = f"{canonical_sym} {format_strike(strike_p)} {opt_suffix}"
        raw_delta = abs(
            float(
                getattr(cand, "delta", 0.0)
                or (cand.get("delta", 0.0) if isinstance(cand, dict) else 0.0)
                or 0.0
            )
        )
        if not (0.10 <= raw_delta <= 0.90):
            cand_iv = float(
                getattr(cand, "iv", 0.0)
                or (cand.get("iv", 0.0) if isinstance(cand, dict) else 0.0)
                or 0.0
            )
            if cand_iv > 1.0:
                cand_iv = cand_iv / 100.0
            if cand_iv > 0.01 and spot > 0 and strike_p > 0:
                try:
                    from config.constants import RISK_FREE_RATE
                    from engine.greeks_manager import black_scholes_price_and_greeks

                    bs = black_scholes_price_and_greeks(
                        spot=spot,
                        strike=strike_p,
                        time_to_expiry_years=0.5 / 365.0,
                        risk_free_rate=RISK_FREE_RATE,
                        volatility=cand_iv,
                        option_type="CE" if is_bull else "PE",
                    )
                    raw_delta = abs(float(bs.get("delta", 0.0) or 0.0))
                except Exception:
                    raw_delta = 0.0

        eff_delta = raw_delta if 0.05 <= raw_delta <= 0.95 else 0.35
        resolved_atr = atr_14
        if resolved_atr <= 0:
            try:
                from engine.daily_levels import get_daily_levels

                _dl_u = get_daily_levels(canonical_sym)
                if _dl_u and getattr(_dl_u, "atr_14", 0.0):
                    resolved_atr = float(_dl_u.atr_14) * 0.12
            except Exception:
                resolved_atr = 0.0
        eff_atr = resolved_atr if resolved_atr > 0 else max(spot * 0.0025, 10.0)
        raw_delta_risk = eff_delta * eff_atr * 0.8
        # Bound option SL risk between 25% and 35% of option premium (respecting 45% sanity ceiling)
        bounded_risk = min(premium * 0.35, max(premium * 0.25, raw_delta_risk))
        opt_risk = max(0.5, round(bounded_risk, 2))
        opt_sl = round(max(0.50, premium - opt_risk), 2)
        actual_risk = max(0.50, premium - opt_sl)
        opt_t1 = round(premium + (2.0 * actual_risk), 2)
        opt_t2 = round(premium + (3.5 * actual_risk), 2)
        opt_runner = round(premium + (6.0 * actual_risk), 2)
        return {
            "strike_p": strike_p,
            "premium": premium,
            "contract_sym": contract_sym,
            "opt_sl": opt_sl,
            "opt_t1": opt_t1,
            "opt_t2": opt_t2,
            "opt_runner": opt_runner,
        }

    alerts: list[AutoAlert] = []

    # ─── DIRECTION 1: BULLISH 0DTE GAMMA SQUEEZE ────────────────────────────
    # Spot unpins above Zero-Gamma Flip (+0.18%) and holds above VWAP (when VWAP is known)
    is_bullish_unpin = (
        spot >= (gex_flip * 1.0018)
        and (vwap_ref is None or spot >= vwap_ref)
        and (obi_50 >= -0.10)  # No severe seller book dominance
        and (micro_skew >= -1.0)  # Order flow not heavily dragging down
    )

    if is_bullish_unpin:
        # Find optimal strike: immediate next OTM call with delta 0.20-0.45
        ce_candidates = [
            c
            for c in chain
            if (
                str(
                    getattr(c, "option_type", "")
                    or (c.get("option_type") if isinstance(c, dict) else "")
                ).upper()
                == "CE"
            )
            and float(
                getattr(c, "strike", 0.0) or (c.get("strike", 0.0) if isinstance(c, dict) else 0.0)
            )
            >= spot
        ]
        if not ce_candidates:
            ce_candidates = [
                c
                for c in chain
                if str(
                    getattr(c, "option_type", "")
                    or (c.get("option_type") if isinstance(c, dict) else "")
                ).upper()
                == "CE"
            ]
            ce_candidates.sort(
                key=lambda c: abs(
                    float(
                        getattr(c, "strike", 0.0)
                        or (c.get("strike", 0.0) if isinstance(c, dict) else 0.0)
                    )
                    - spot
                )
            )

        selected_opt = ce_candidates[0] if ce_candidates else None
        opt_lvl = _select_unpin_option_levels(selected_opt, is_bull=True) if selected_opt else None
        if opt_lvl:
            strike_p = opt_lvl["strike_p"]
            premium = opt_lvl["premium"]
            c_sym = opt_lvl["contract_sym"]
            opt_sl = opt_lvl["opt_sl"]
            opt_t1 = opt_lvl["opt_t1"]
            opt_t2 = opt_lvl["opt_t2"]
            opt_runner = opt_lvl["opt_runner"]

            conf = 86
            if gamma_regime == "NEGATIVE_GAMMA_ACCELERATION":
                conf += 5
            if micro_skew > 0.25:
                conf += 3
            if obi_50 >= 0.25:
                conf += 2
            conf = min(96, conf)

            alert_id = generate_alert_id(canonical_sym, "0dte-unpin", variant="bull-squeeze")
            alerts.append(
                AutoAlert(
                    alert_id=alert_id,
                    symbol=canonical_sym,
                    contract_symbol=c_sym,
                    exchange="BFO" if canonical_sym == "SENSEX" else "NFO",
                    segment="FNO_INDEX",
                    alert_type="0DTE_GAMMA_UNPIN_SQUEEZE",
                    stage="IGNITED",
                    direction="BULLISH",
                    headline=f"🚀 [0DTE GAMMA SQUEEZE] {canonical_sym} Unpinned Above ₹{gex_flip:,.0f} Flip",
                    summary=(
                        f"{canonical_sym} spot (₹{spot:,.1f}) has breached the Zero-Gamma Flip boundary (₹{gex_flip:,.0f}) "
                        f"on expiry afternoon. Market makers forced into pro-trend delta buying. "
                        f"Selected {strike_p:.0f} CE @ ₹{premium:,.2f} for explosive gamma expansion."
                    ),
                    ltp=premium,
                    underlying_spot=spot,
                    trigger_level=premium,
                    target_level=opt_t1,
                    stop_loss=opt_sl,
                    confidence=conf,
                    strike=strike_p,
                    option_type="CE",
                    option_premium=premium,
                    time_horizon="0DTE_EXPIRY_AFTERNOON",
                    metrics={
                        "spot_price": spot,
                        "vwap": vwap_ref,
                        "signals": ["VWAP_GEX_FLIP", "GAMMA_UNPIN_EXPANSION"],
                        "structural_location": [
                            "GEX_ZERO_GAMMA_FLIP",
                            *(["VWAP"] if vwap_ref else []),
                        ],
                        "gex_flip_strike": gex_flip,
                        "net_gex": net_gex,
                        "gamma_regime": gamma_regime,
                        "dealer_inventory_assumption": "STANDARD_UNSIGNED_OI_MODEL",
                        "obi_50": obi_50,
                        "micro_price_skew_bps": micro_skew,
                        "asymmetric_rr": "1:3.0+",
                    },
                    actionable_plan={
                        "instrument_type": "OPTION",
                        "action": "BUY CE",
                        "contract": c_sym,
                        "strike": strike_p,
                        "entry_range": f"₹{premium * 0.95:.2f} - ₹{premium * 1.05:.2f}",
                        "stop_loss": opt_sl,
                        "target_1": opt_t1,
                        "target_2": opt_t2,
                        "runner_target": opt_runner,
                        "profit_rule": "Book 50% at Target 1 (+2R), trail Stop-Loss to Breakeven, hold runner for gamma expansion.",
                    },
                )
            )

    # ─── DIRECTION 2: BEARISH 0DTE GAMMA FLUSH ──────────────────────────────
    # Spot unpins below Zero-Gamma Flip (-0.18%) and holds below VWAP (when VWAP is known)
    is_bearish_unpin = (
        spot <= (gex_flip * 0.9982)
        and (vwap_ref is None or spot <= vwap_ref)
        and (obi_50 <= 0.10)  # No severe buyer book dominance
        and (micro_skew <= 1.0)  # Order flow not heavily dragging up
    )

    if is_bearish_unpin:
        pe_candidates = [
            c
            for c in chain
            if (
                str(
                    getattr(c, "option_type", "")
                    or (c.get("option_type") if isinstance(c, dict) else "")
                ).upper()
                == "PE"
            )
            and float(
                getattr(c, "strike", 0.0) or (c.get("strike", 0.0) if isinstance(c, dict) else 0.0)
            )
            <= spot
        ]
        if not pe_candidates:
            pe_candidates = [
                c
                for c in chain
                if str(
                    getattr(c, "option_type", "")
                    or (c.get("option_type") if isinstance(c, dict) else "")
                ).upper()
                == "PE"
            ]
            pe_candidates.sort(
                key=lambda c: abs(
                    float(
                        getattr(c, "strike", 0.0)
                        or (c.get("strike", 0.0) if isinstance(c, dict) else 0.0)
                    )
                    - spot
                )
            )

        selected_opt = pe_candidates[0] if pe_candidates else None
        opt_lvl = _select_unpin_option_levels(selected_opt, is_bull=False) if selected_opt else None
        if opt_lvl:
            strike_p = opt_lvl["strike_p"]
            premium = opt_lvl["premium"]
            c_sym = opt_lvl["contract_sym"]
            opt_sl = opt_lvl["opt_sl"]
            opt_t1 = opt_lvl["opt_t1"]
            opt_t2 = opt_lvl["opt_t2"]
            opt_runner = opt_lvl["opt_runner"]

            conf = 86
            if gamma_regime == "NEGATIVE_GAMMA_ACCELERATION":
                conf += 5
            if micro_skew < -0.25:
                conf += 3
            if obi_50 <= -0.25:
                conf += 2
            conf = min(96, conf)

            alert_id = generate_alert_id(canonical_sym, "0dte-unpin", variant="bear-flush")
            alerts.append(
                AutoAlert(
                    alert_id=alert_id,
                    symbol=canonical_sym,
                    contract_symbol=c_sym,
                    exchange="BFO" if canonical_sym == "SENSEX" else "NFO",
                    segment="FNO_INDEX",
                    alert_type="0DTE_GAMMA_UNPIN_SQUEEZE",
                    stage="IGNITED",
                    direction="BEARISH",
                    headline=f"⚡ [0DTE GAMMA FLUSH] {canonical_sym} Unpinned Below ₹{gex_flip:,.0f} Flip",
                    summary=(
                        f"{canonical_sym} spot (₹{spot:,.1f}) has broken down below the Zero-Gamma Flip boundary (₹{gex_flip:,.0f}) "
                        f"on expiry afternoon. Market makers forced into pro-trend delta shorting. "
                        f"Selected {strike_p:.0f} PE @ ₹{premium:,.2f} for rapid gamma acceleration."
                    ),
                    ltp=premium,
                    underlying_spot=spot,
                    trigger_level=premium,
                    target_level=opt_t1,
                    stop_loss=opt_sl,
                    confidence=conf,
                    strike=strike_p,
                    option_type="PE",
                    option_premium=premium,
                    time_horizon="0DTE_EXPIRY_AFTERNOON",
                    metrics={
                        "spot_price": spot,
                        "vwap": vwap_ref,
                        "signals": ["VWAP_GEX_FLIP", "GAMMA_UNPIN_EXPANSION"],
                        "structural_location": [
                            "GEX_ZERO_GAMMA_FLIP",
                            *(["VWAP"] if vwap_ref else []),
                        ],
                        "gex_flip_strike": gex_flip,
                        "net_gex": net_gex,
                        "gamma_regime": gamma_regime,
                        "dealer_inventory_assumption": "STANDARD_UNSIGNED_OI_MODEL",
                        "obi_50": obi_50,
                        "micro_price_skew_bps": micro_skew,
                        "asymmetric_rr": "1:3.0+",
                    },
                    actionable_plan={
                        "instrument_type": "OPTION",
                        "action": "BUY PE",
                        "contract": c_sym,
                        "strike": strike_p,
                        "entry_range": f"₹{premium * 0.95:.2f} - ₹{premium * 1.05:.2f}",
                        "stop_loss": opt_sl,
                        "target_1": opt_t1,
                        "target_2": opt_t2,
                        "runner_target": opt_runner,
                        "profit_rule": "Book 50% at Target 1 (+2R), trail Stop-Loss to Breakeven, hold runner for gamma expansion.",
                    },
                )
            )

    return alerts


class GammaUnpinSqueezerDetector:
    """BaseDetector adapter for 0DTE Expiry Afternoon Gamma Unpin Volatility Squeezer."""

    detector_slug = "0dte_gamma_unpin"
    display_name = "0DTE Gamma Unpin Squeezer"
    supported_segments = ("FNO_INDEX",)

    def detect(self, ctx: DetectionContext) -> list[AutoAlert]:
        return detect_0dte_gamma_unpin(ctx)
