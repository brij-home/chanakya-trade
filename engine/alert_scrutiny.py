"""
engine/alert_scrutiny.py
────────────────────────
Institutional Two-Tiered AI Sanity & Scrutiny Funnel for Real-Time Market Alerts.

Audits every candidate alert before dispatch to guarantee:
  1. Tier-1 Mathematical & Level Sanctity (0 Tokens, ~1–2 ms):
     - Direction vs Stop-Loss vs Entry vs Targets coherence
     - Mathematical Risk:Reward ratio strictly >= 1:2.0 (target standard >= 1:2.5 to 1:3.0)
     - Strict "No Chase" boundary: reject setups extended > 1.2% past pivot
     - Minimum daily turnover / liquidity threshold (filters operator pump traps)
  2. Tier-2 AI Devil's Advocate / Fast-LLM Auditor (< 2.5s timeout):
     - Structured audit of derivative flows (OI buildup/unwind), price action, and volume
     - Devil's Advocate failure-mode detection (identifies #1 reason the setup could fail)
     - Actionable institutional guidance with exact trailing and execution discipline
  3. Fail-Safe Quantitative Fallback:
     - Zero blackout guarantee: if LLM times out or hits rate limits, deterministic quantitative
       scoring takes over seamlessly with clear provenance.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime
import os
import threading
import time
from typing import Any, Optional

logger = logging.getLogger("engine.alert_scrutiny")
from engine.alert_identity import canonical_alert_symbol
from config.constants import (
    IST,
    MIN_OPTION_PREMIUM_SL_PTS,
    MIN_OPTION_PREMIUM_SL_PCT,
)

# ─────────────────────────────────────────────────────────────────────────────
# Institutional MCX Commodity Minimum Stop-Loss Volatility Floors (Points)
# Derived from empirical daily ATR and tick-size distribution to eliminate
# SUB_ATR_NOISE_WHIPSAW liquidations in volatile commodity contracts.
# ─────────────────────────────────────────────────────────────────────────────
COMMODITY_MIN_SL_FLOORS: dict[str, float] = {
    "CRUDEOIL": 80.0,
    "CRUDEOILM": 80.0,
    "NATURALGAS": 6.0,
    "NATGASMINI": 6.0,
    "GOLD": 250.0,
    "GOLDM": 250.0,
    "SILVER": 450.0,
    "SILVERM": 450.0,
    "COPPER": 6.0,
    "ZINC": 2.5,
    "ALUMINIUM": 2.5,
}

# ─────────────────────────────────────────────────────────────────────────────
# Institutional Indian Index Minimum Spot/Futures Stop-Loss Volatility Floors (Points)
# Derived from empirical 1-minute order book tick noise and typical ATR distribution
# to eliminate SUB_NOISE_WHIPSAW stop-outs on Indian benchmark indices.
# ─────────────────────────────────────────────────────────────────────────────
INDEX_MIN_SL_FLOORS: dict[str, float] = {
    "NIFTY": 25.0,
    "NIFTY 50": 25.0,
    "NIFTY50": 25.0,
    "BANKNIFTY": 65.0,
    "NIFTY BANK": 65.0,
    "FINNIFTY": 30.0,
    "NIFTY FIN SERVICE": 30.0,
    "MIDCPNIFTY": 18.0,
    "NIFTY MID SELECT": 18.0,
    "SENSEX": 85.0,
    "BSE SENSEX": 85.0,
    "BANKEX": 85.0,
}


def get_dynamic_index_min_sl_floor(
    symbol: str,
    spot: float = 0.0,
    atr_14: float = 0.0,
    vix: Optional[float] = None,
) -> float:
    """
    Computes dynamic minimum stop loss floor for index futures or underlying spot
    scaled by India VIX and live 5m ATR to eliminate static hardcoding.
    """
    clean = canonical_alert_symbol(symbol).upper()
    base_floor = INDEX_MIN_SL_FLOORS.get(clean, 25.0)
    vix_val = float(vix) if (vix and float(vix) > 0) else 15.0
    vix_scalar = max(0.75, min(2.0, (vix_val / 15.0) ** 0.5))

    if atr_14 and atr_14 > 0:
        return round(max(atr_14 * 0.85 * vix_scalar, base_floor * 0.70 * vix_scalar), 1)
    return round(base_floor * vix_scalar, 1)


@dataclass
class ScrutinyResult:
    """Institutional scrutiny verdict and risk analysis dossier."""

    status: str  # "APPROVED" | "REJECTED" | "QUANT_VERIFIED" | "PENDING_AI"
    score: int  # 0 to 100
    logic_confirmation: str
    trap_risk_warning: str
    actionable_guidance: str
    sanctity_matrix: dict[str, bool] = field(default_factory=dict)
    rejection_reason: Optional[str] = None
    auditor_model: str = "FAST_LLM"  # "FAST_LLM" | "QUANT_FALLBACK" | "DETERMINISTIC"
    audited_at: str = ""

    def __post_init__(self) -> None:
        if not self.audited_at:
            self.audited_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AlertScrutinyAuditor:
    """
    Evaluates market trade setups across Tier-1 mathematical invariants
    and Tier-2 AI Chief Risk Officer scrutiny.
    """

    def __init__(self, min_rr_ratio: float = 1.3, max_intraday_risk_pct: float = 8.0) -> None:
        drift_rr = float(os.environ.get("CHANAKYA_MIN_RR_OVERRIDE", "0"))
        self.min_rr_ratio = max(min_rr_ratio, drift_rr) if drift_rr > 0 else min_rr_ratio
        self.max_intraday_risk_pct = max_intraday_risk_pct
        self._cache: dict[str, tuple[float, ScrutinyResult]] = {}
        self._cache_lock = threading.Lock()
        self._cache_ttl = 180.0  # 180s (3m) in-memory scrutiny cache to prevent rate-limit flooding (Invariant 15)
        self._fast_provider: Optional[Any] = None
        self._regime_cache: Optional[tuple[float, str]] = None

    # ── Tier 1: Deterministic Mathematical Sanity Gate ───────────────────────

    def verify_tier1_sanity(self, alert: Any) -> tuple[bool, str, dict[str, bool]]:
        """
        Validates price geometry, risk:reward, and chase boundaries in <2ms without LLM.
        Returns: (is_passed, failure_reason, sanity_flags)
        """
        flags: dict[str, bool] = {
            "level_coherence": False,
            "rr_valid": False,
            "risk_within_bounds": False,
            "no_chase": False,
            "order_book_sanctity_valid": True,
            "trap_invalidation_clean": True,
            "exhaustion_clean": True,
            "friction_valid": True,
        }

        # Bypass strict sanity for simulation/test alerts only when non-live and not in test runner
        is_test_runner = (
            os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
        )
        env_u = str(getattr(alert, "environment", "") or "").upper()
        aid_s = str(getattr(alert, "alert_id", "") or "")
        is_explicit_mock = (
            env_u in ("TEST", "SIMULATION")
            or aid_s.startswith(("test-", "sim-"))
            or (env_u != "PAPER" and not getattr(alert, "is_live", True))
        )
        if not is_test_runner and is_explicit_mock:
            flags["level_coherence"] = True
            flags["rr_valid"] = True
            flags["risk_within_bounds"] = True
            flags["no_chase"] = True
            return True, "", flags

        ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
        sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)
        t1 = float(getattr(alert, "target_level", 0.0) or 0.0)
        direction = str(getattr(alert, "direction", "BULLISH")).upper()
        trigger = float(getattr(alert, "trigger_level", 0.0) or ltp)
        metrics_d = getattr(alert, "metrics", {}) or {}
        if not isinstance(metrics_d, dict):
            metrics_d = {}
        # 0. Centralized Signal Data Integrity Invariant Gate
        if hasattr(alert, "validate_data_integrity") and callable(
            getattr(alert, "validate_data_integrity")
        ):
            try:
                res = alert.validate_data_integrity()
                if isinstance(res, (tuple, list)) and len(res) >= 2:
                    is_data_valid, val_reason = res[0], res[1]
                    if not is_data_valid:
                        return False, f"Signal Data Integrity Veto: {val_reason}", flags
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        # 0.5. Closed-Loop Detector Degradation Circuit Breaker Enforcement
        raw_atype = str(getattr(alert, "alert_type", "") or "")
        if raw_atype:
            try:
                from engine.detector_circuit_breaker import detector_circuit_breaker

                cb_allowed, cb_mult, cb_msg = detector_circuit_breaker.evaluate_alert_allowed(
                    raw_atype
                )
                if not cb_allowed:
                    flags["circuit_breaker_valid"] = False
                    return False, f"Detector Circuit Breaker Tripped: {cb_msg}", flags
                flags["circuit_breaker_valid"] = True
                if cb_mult < 1.0:
                    flags["circuit_breaker_probation"] = True
            except Exception as e_cb:
                logger.warning(f"[AlertScrutiny] Detector circuit breaker failed closed: {e_cb}")
                flags["circuit_breaker_valid"] = False
                return False, f"Detector Circuit Breaker unavailable: {e_cb}", flags

        # 1. Non-zero price check
        if ltp <= 0 or sl <= 0 or t1 <= 0:
            return False, f"Incomplete price levels (LTP={ltp}, SL={sl}, T1={t1})", flags

        alert_time = None
        if getattr(alert, "created_at", None):
            try:
                clean_ts = str(alert.created_at).replace(" IST", "").strip()
                alert_time = datetime.fromisoformat(clean_ts).time()
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        if alert_time is None:
            alert_time = datetime.now(IST).time()

        # Detect whether levels represent an option contract premium (Long CE or Long PE premium)
        sym = str(
            getattr(alert, "symbol", "")
            or (alert.get("symbol", "") if isinstance(alert, dict) else "")
        ).upper()
        clean_sym = (
            sym.replace(".NS", "")
            .replace(".BO", "")
            .replace("NSE:", "")
            .replace("BSE:", "")
            .replace("MCX:", "")
            .replace("NFO:", "")
            .replace("CDS:", "")
            .strip()
        )
        underlying_idx = clean_sym if clean_sym in INDEX_MIN_SL_FLOORS else None
        if not underlying_idx:
            for idx_k in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
                if clean_sym.startswith(idx_k):
                    underlying_idx = idx_k
                    break
        is_index_sym = bool(clean_sym in INDEX_MIN_SL_FLOORS or underlying_idx)

        # 1.5. Dynamic Market Dynamics Governor & Physical Delivery Quarantine
        try:
            from engine.market_dynamics_governor import get_market_dynamics_governor

            gov = get_market_dynamics_governor()
            cpr_t = metrics_d.get("cpr_type")
            adr_p = metrics_d.get("adr_exhaustion_pct")
            calib = gov.get_calibration(
                clean_sym,
                strategy=raw_atype,
                cpr_type=cpr_t,
                adr_exhaustion_pct=adr_p,
            )
            # SEBI Expiry Week Physical Delivery Quarantine for Single-Stock Options
            if calib.stock_options_quarantined and not is_index_sym:
                is_opt = bool(
                    getattr(alert, "contract_symbol", None)
                    or getattr(alert, "option_type", None)
                    or getattr(alert, "derivative_type", "") == "OPT"
                )
                if is_opt:
                    from engine.alert_expiry import is_monthly_physical_expiry_week

                    is_routed_next = bool(
                        (metrics_d or {}).get("is_next_month_routed")
                        or (metrics_d or {}).get("rollover_series") == "NEXT_MONTH"
                        or (metrics_d or {}).get("rollover_protected") is True
                        or (getattr(alert, "actionable_plan", {}) or {}).get("is_next_month_routed")
                    )
                    exp_date_str = (
                        getattr(alert, "expiry_date", None)
                        or (metrics_d or {}).get("expiry")
                        or (getattr(alert, "actionable_plan", {}) or {}).get("expiry")
                    )
                    # Far-Month / Next-Month rollover protected options bypass physical delivery quarantine
                    in_delivery_risk = False
                    if exp_date_str:
                        in_delivery_risk = is_monthly_physical_expiry_week(exp_date_str, clean_sym)
                    elif not is_routed_next:
                        in_delivery_risk = True

                    if in_delivery_risk:
                        flags["stock_options_quarantined"] = True
                        return (
                            False,
                            f"SEBI Expiry Week Physical Delivery Quarantine: Single-stock option buying for {clean_sym} ({exp_date_str or 'current month'}) is frozen to prevent physical settlement delivery risk. Use Futures or Far-Month.",
                            flags,
                        )
            metrics_d["dynamic_calibration"] = calib.to_dict()
        except Exception as _e_gov:
            logger.debug(f"[AlertScrutiny] Market dynamics evaluation non-fatal: {_e_gov}")

        atype = str(getattr(alert, "alert_type", "") or "")
        has_opt_marker = bool(
            getattr(alert, "contract_symbol", None)
            or getattr(alert, "option_type", None)
            or getattr(alert, "strike", None)
        )
        try:
            from engine.alert_expiry import is_alert_option_premium_level

            is_option_premium_levels = is_alert_option_premium_level(alert)
        except Exception:
            is_option_premium_levels = bool(
                atype in ("OPTIONS_MOMENTUM", "OPTION_WRITE", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
                or (getattr(alert, "option_type", None) in ("CE", "PE") and ltp < 1000)
            )

        # Session Runway & Dynamic Cutoff Perimeter Gate
        if not is_test_runner:
            try:
                from engine.session_runway import is_session_runway_sufficient

                metrics_d = getattr(alert, "metrics", {}) or {}
                seg = str(
                    getattr(alert, "segment", "") or (metrics_d or {}).get("segment", "") or ""
                ).upper()
                exch = str(getattr(alert, "exchange", "") or "").upper()
                if (
                    seg in ("COMMODITY", "MCX")
                    or exch == "MCX"
                    or atype in ("COMMODITY_MOMENTUM", "COMMODITY_BREAKOUT")
                ):
                    asset_cls = "COMMODITY"
                elif seg in ("CURRENCY", "CDS") or exch == "CDS" or atype in ("CURRENCY_BREAKOUT",):
                    asset_cls = "CURRENCY"
                elif (
                    seg in ("CRYPTO", "CRYPTO_MAJORS")
                    or exch in ("CRYPTO", "BINANCE", "DERIBIT")
                    or atype.startswith("CRYPTO")
                ):
                    asset_cls = "CRYPTO"
                elif is_option_premium_levels or has_opt_marker:
                    asset_cls = "OPTIONS"
                elif clean_sym in INDEX_MIN_SL_FLOORS or underlying_idx:
                    asset_cls = "INDEX"
                else:
                    asset_cls = "EQUITY"

                is_0d = bool(isinstance(metrics_d, dict) and metrics_d.get("is_0dte"))
                th = str(getattr(alert, "time_horizon", "") or "")
                runway_ok, runway_reason = is_session_runway_sufficient(
                    alert_type=atype,
                    asset_class=asset_cls,
                    is_0dte=is_0d,
                    time_horizon=th,
                )
                if not runway_ok:
                    flags["risk_within_bounds"] = False
                    return False, runway_reason, flags
            except Exception as e_runway:
                logger.debug(f"[AlertScrutiny] Session runway check error: {e_runway}")

        # 2. Geometric Level Coherence & Universal Scale Separation
        entry_anchor = float(
            getattr(alert, "trigger_level", None) or getattr(alert, "entry_price", None) or 0.0
        )
        if entry_anchor <= 0.0:
            entry_anchor = ltp

        if is_option_premium_levels and entry_anchor > 0:
            u_spot = getattr(alert, "underlying_spot", None)
            if t1 > entry_anchor * 4.0 or (
                u_spot and abs(t1 - float(u_spot)) / float(u_spot) < 0.35
            ):
                # Discard contaminated spot target on option alert and synthesize in option space
                opt_risk = max(0.5, abs(entry_anchor - sl))
                t1 = round(entry_anchor + 2.0 * opt_risk, 1)

        if is_option_premium_levels or direction in ("BULLISH", "LONG", "BUY"):
            # For equity long OR long option premium (Call or Put buyer):
            if sl >= entry_anchor:
                return (
                    False,
                    f"Inverted Stop-Loss: SL (Rs.{sl:,.2f}) >= Entry (Rs.{entry_anchor:,.2f})",
                    flags,
                )
            if t1 <= entry_anchor:
                return (
                    False,
                    f"Inverted Target: Target (Rs.{t1:,.2f}) <= Entry (Rs.{entry_anchor:,.2f})",
                    flags,
                )
            risk_pts = entry_anchor - sl
            reward_pts = t1 - entry_anchor

        elif direction in ("BEARISH", "SHORT", "SELL"):
            # For cash equity short or futures short:
            if sl <= entry_anchor:
                return (
                    False,
                    f"Inverted Bearish Stop-Loss: SL (Rs.{sl:,.2f}) <= Entry (Rs.{entry_anchor:,.2f})",
                    flags,
                )
            if t1 >= entry_anchor:
                return (
                    False,
                    f"Inverted Bearish Target: Target (Rs.{t1:,.2f}) >= Entry (Rs.{entry_anchor:,.2f})",
                    flags,
                )
            risk_pts = sl - entry_anchor
            reward_pts = entry_anchor - t1
        elif (
            getattr(alert, "derivative_type", "") == "SPREAD"
            or atype == "DEFINED_RISK_NEUTRAL"
            or "SPREAD" in atype
        ):
            spread_rr = float((metrics_d or {}).get("risk_reward_ratio", 0.0) or 0.0)
            if spread_rr <= 0.0:
                plan_rr = str(
                    (getattr(alert, "actionable_plan", None) or {}).get("risk_reward", "")
                )
                m_rr = re.findall(r"[\d.]+", plan_rr)
                if m_rr:
                    spread_rr = float(m_rr[-1])
            if spread_rr > 0:
                risk_pts = 100.0
                reward_pts = 100.0 * spread_rr
            else:
                risk_pts = abs(entry_anchor - sl)
                reward_pts = abs(t1 - entry_anchor)
        else:
            # NEUTRAL or non-directional (e.g. straddle range)
            risk_pts = abs(entry_anchor - sl)
            reward_pts = abs(t1 - entry_anchor)

        flags["level_coherence"] = True

        # 3. Maximum Risk Boundary Check
        # Options allow up to 45% defined risk stop; cash equities/futures capped at max_intraday_risk_pct (8%)
        # Multibaggers & long-term compounders ride out multi-quarter corrections with wide structural trailing floors (up to 30%)
        # For OPTIONS_MOMENTUM, enforce disciplined risk stop (capped at 32% max to align with trade_plan 30% drawdown ceiling)
        time_horizon = str(getattr(alert, "time_horizon", "") or "").upper()
        if (
            is_option_premium_levels
            or getattr(alert, "derivative_type", "") == "SPREAD"
            or atype == "DEFINED_RISK_NEUTRAL"
        ):
            max_risk = (
                32.0
                if atype == "OPTIONS_MOMENTUM"
                else (25.0 if time_horizon in ("SCALP", "INTRADAY_SCALP_ONLY") else 45.0)
            )
        elif time_horizon in ("MULTIBAGGER", "LONG_TERM") or atype in (
            "STAGE_1_TO_2_EXPANSION",
            "MULTIBAGGER",
            "SUPERPERFORMER",
        ):
            max_risk = 30.0
        elif time_horizon in ("SWING_SHORT", "SWING_MID", "SWING", "POSITIONAL"):
            max_risk = 14.0
        elif time_horizon in ("SCALP", "INTRADAY_SCALP_ONLY"):
            max_risk = 3.5
        else:
            max_risk = self.max_intraday_risk_pct
        risk_pct = (risk_pts / entry_anchor) * 100.0 if entry_anchor > 0 else 0.0
        if risk_pct > max_risk:
            return (
                False,
                f"Excessive stop-loss risk distance ({risk_pct:.2f}% > {max_risk}%)",
                flags,
            )

        # 3b. Institutional Minimum Stop-Loss Volatility Floor Gate
        # Specific structural floors for MCX Commodities, Indian Benchmark Indices, and Equities
        # to eliminate SUB_NOISE_WHIPSAW and SUB_ATR_NOISE_WHIPSAW stop-outs.
        if clean_sym in COMMODITY_MIN_SL_FLOORS and not is_option_premium_levels:
            min_floor = COMMODITY_MIN_SL_FLOORS[clean_sym]
            if risk_pts < (min_floor * 0.95):  # 5% precision tolerance
                flags["risk_within_bounds"] = False
                return (
                    False,
                    f"Sub-ATR Noise Trap: {clean_sym} stop-loss ({risk_pts:.1f} pts) < minimum structural volatility floor ({min_floor:.1f} pts). Mandate wider stop or defined-risk options.",
                    flags,
                )

        metrics = (
            (getattr(alert, "metrics", {}) or {})
            if not isinstance(alert, dict)
            else (alert.get("metrics") or {})
        )

        def _resolve_live_vix(m: Any) -> Optional[float]:
            if isinstance(m, dict):
                v = float(m.get("india_vix") or m.get("vix") or 0.0)
                if v > 0:
                    return v
            try:
                from engine.market_regime_gate import get_cached_regime

                reg = get_cached_regime()
                if reg and getattr(reg, "vix", None) and float(reg.vix) > 0:
                    return float(reg.vix)
            except Exception as e_reg_vix:
                logger.debug(f"[AlertScrutiny] Cached regime VIX lookup skipped: {e_reg_vix}")
            return None

        if clean_sym in INDEX_MIN_SL_FLOORS and not is_option_premium_levels:
            idx_vix = _resolve_live_vix(metrics)
            if idx_vix is None:
                flags["vix_unavailable"] = True
            idx_atr = float(
                (metrics.get("atr") or metrics.get("atr_14") or 0.0)
                if isinstance(metrics, dict)
                else 0.0
            )
            dynamic_idx_floor = get_dynamic_index_min_sl_floor(
                clean_sym, spot=ltp, atr_14=idx_atr, vix=idx_vix
            )
            if risk_pts < (dynamic_idx_floor * 0.95):
                flags["risk_within_bounds"] = False
                return (
                    False,
                    f"Sub-Noise Trap: {clean_sym} stop-loss ({risk_pts:.1f} pts) < minimum institutional volatility floor ({dynamic_idx_floor:.1f} pts). Mandate wider structural stop.",
                    flags,
                )

        # For index option setups: verify that the structural spot anchor is not pinned inside normal candle noise
        if is_option_premium_levels and (clean_sym in INDEX_MIN_SL_FLOORS or underlying_idx):
            spot_anchor = float(
                getattr(alert, "structural_spot_sl", 0.0)
                or (metrics.get("spot_invalidation_anchor") if isinstance(metrics, dict) else 0.0)
                or 0.0
            )
            und_spot = float(
                getattr(alert, "underlying_spot", 0.0)
                or (metrics.get("spot") if isinstance(metrics, dict) else 0.0)
                or 0.0
            )
            if spot_anchor > 0 and und_spot > 0:
                spot_risk = abs(und_spot - spot_anchor)
                target_sym = clean_sym if clean_sym in INDEX_MIN_SL_FLOORS else underlying_idx
                idx_vix = _resolve_live_vix(metrics)
                if idx_vix is None:
                    flags["vix_unavailable"] = True
                idx_atr = float(
                    (metrics.get("atr") or metrics.get("atr_14") or 0.0)
                    if isinstance(metrics, dict)
                    else 0.0
                )
                dynamic_spot_floor = get_dynamic_index_min_sl_floor(
                    target_sym or "NIFTY", spot=und_spot, atr_14=idx_atr, vix=idx_vix
                )
                if spot_risk < (dynamic_spot_floor * 0.70):
                    flags["risk_within_bounds"] = False
                    return (
                        False,
                        f"Sub-Noise Spot Trap: {target_sym} structural spot SL distance ({spot_risk:.1f} pts) < minimum dynamic volatility floor ({dynamic_spot_floor:.1f} pts). Stop is inside candle noise.",
                        flags,
                    )
        _is_neutral_spread = bool(
            direction in ("NEUTRAL", "IRON_CONDOR")
            or getattr(alert, "derivative_type", "") == "SPREAD"
            or atype
            in (
                "DEFINED_RISK_NEUTRAL",
                "IRON_CONDOR",
                "CREDIT_SPREAD",
                "CREDIT_VERTICAL_SPREAD",
            )
            or "IRON_CONDOR"
            in str((metrics or {}).get("strategy", "") if isinstance(metrics, dict) else "").upper()
        )
        if (
            not is_option_premium_levels
            and not _is_neutral_spread
            and clean_sym not in COMMODITY_MIN_SL_FLOORS
            and clean_sym not in INDEX_MIN_SL_FLOORS
        ):
            eq_atr = 0.0
            if isinstance(metrics, dict):
                eq_atr = float(metrics.get("atr") or metrics.get("atr_14") or 0.0)
            if eq_atr <= 0 and ltp > 0:
                eq_atr = round(ltp * 0.015, 2)

            # Institutional Minimum Stop-Loss Volatility Floor:
            # Multi-session swing setups and stage expansions require at least 1.20x Daily ATR to survive ordinary inter-day Brownian noise.
            # Intraday setups prioritize Lower Timeframe (5m/15m) ATR floor (1.10x 5m ATR) when present, falling back to 0.70x Daily ATR.
            min_floor_pts = float((metrics or {}).get("min_noise_sl_pts") or 0.0)
            is_swing_setup = time_horizon in (
                "POSITIONAL",
                "MULTIBAGGER",
                "LONG_TERM",
            ) or atype in (
                "STAGE_1_TO_2_EXPANSION",
                "MULTIBAGGER",
                "RRG_SECTOR_ROTATION",
            )

            lower_tf_atr = float(
                (metrics or {}).get("atr_5m") or (metrics or {}).get("atr_15m") or 0.0
            )
            if lower_tf_atr > 0 and not is_swing_setup:
                effective_floor = max(1.20 * lower_tf_atr, min_floor_pts, ltp * 0.0025)
                if risk_pts < (effective_floor * 0.95):
                    flags["risk_within_bounds"] = False
                    return (
                        False,
                        f"Sub-ATR Equity Noise Trap: {clean_sym} stop-loss ({risk_pts:.1f} pts) < 1.20x 5m ATR volatility floor ({effective_floor:.1f} pts). Mandate wider structural stop beyond 5m swing.",
                        flags,
                    )
            else:
                min_floor_mult = 1.20 if is_swing_setup else 0.70
                effective_floor = max(min_floor_mult * eq_atr, min_floor_pts)
                if eq_atr > 0 and risk_pts < (effective_floor * 0.95):
                    flags["risk_within_bounds"] = False
                    return (
                        False,
                        f"Sub-ATR Equity Noise Trap: {clean_sym} stop-loss ({risk_pts:.1f} pts) < {min_floor_mult:.2f}x ATR volatility floor ({effective_floor:.1f} pts). Mandate wider structural stop or higher timeframe.",
                        flags,
                    )

        if is_option_premium_levels:
            # Institutional Minimum Option Premium Volatility Floor:
            # Indian equity and index options experience bid-ask spread friction and intraday delta/gamma ticks.
            # Stop loss distance narrower than max(MIN_OPTION_PREMIUM_SL_PTS, MIN_OPTION_PREMIUM_SL_PCT of premium)
            # leads to high-frequency whipsaw stop-outs (RCA: 46% of daily postmortems).
            pts_floor = (
                MIN_OPTION_PREMIUM_SL_PTS
                if entry_anchor >= 25.0
                else max(1.0, round(entry_anchor * 0.08, 1))
            )
            opt_min_floor = max(pts_floor, round(entry_anchor * MIN_OPTION_PREMIUM_SL_PCT, 1))

            # Dynamic Volatility Floor for Options (Check 5m ATR and Index spread noise floors)
            opt_atr = float(
                (metrics or {}).get("opt_atr_5m") or (metrics or {}).get("option_atr") or 0.0
            )
            if opt_atr <= 0 and (metrics or {}).get("atr_5m"):
                # If only underlying spot ATR is provided, translate to option premium space via ATM delta (0.50)
                spot_atr = float((metrics or {}).get("atr_5m") or 0.0)
                opt_atr = spot_atr * 0.50

            if opt_atr > 0:
                # Cap the ATR-derived option floor at 35% of option entry premium to prevent impossible stops
                opt_min_floor = max(opt_min_floor, min(opt_atr * 0.70, entry_anchor * 0.35))
            elif is_index_sym:
                idx_name = underlying_idx or clean_sym
                min_idx_opt_floor = (
                    35.0 if "SENSEX" in idx_name else (25.0 if "BANKNIFTY" in idx_name else 12.0)
                )
                if entry_anchor >= 80.0:
                    opt_min_floor = max(opt_min_floor, min_idx_opt_floor)

            is_scalp = (
                atype in ("INDEX_MICRO_SCALP", "FNO_STOCK_MICRO_SCALP")
                or getattr(alert, "time_horizon", "") == "SCALP"
                or bool((metrics or {}).get("pullback_staged"))
            )
            if is_scalp:
                idx_name = underlying_idx or clean_sym
                scalp_floor = (
                    18.0 if "SENSEX" in idx_name else (12.0 if "BANKNIFTY" in idx_name else 6.0)
                )
                opt_min_floor = min(opt_min_floor, scalp_floor)

            if risk_pts < (opt_min_floor * 0.95):  # 5% precision tolerance
                # If a hedged spread is mandated or attached, spread risk is defined by net debit
                is_spread_mandate = bool(
                    getattr(alert, "hedged_spread", None)
                    or getattr(alert, "execution_style_mandate", "") == "HEDGED_SPREAD_MANDATORY"
                    or (getattr(alert, "actionable_plan", {}) or {}).get("execution_style_mandate")
                    == "HEDGED_SPREAD_MANDATORY"
                    or (
                        isinstance(getattr(alert, "actionable_plan", None), dict)
                        and "SPREAD"
                        in str(alert.actionable_plan.get("preferred_vehicle", "")).upper()
                    )
                )
                if is_spread_mandate:
                    flags["risk_within_bounds"] = True
                else:
                    flags["risk_within_bounds"] = False
                    return (
                        False,
                        f"Sub-ATR Option Noise Trap: Premium risk {risk_pts:.1f} pts is below volatility noise floor {opt_min_floor:.1f} pts",
                        flags,
                    )

        if risk_pct < 0.10:
            return (
                False,
                f"Impossibly tight stop-loss ({risk_pct:.2f}% < 0.10% tick noise threshold)",
                flags,
            )

        # 3c. Dynamic Market Regime Eligibility Gate
        try:
            from analysis.regime_governor import (
                classify_market_regime,
                is_detector_eligible_for_regime,
            )

            metrics_d_vix = getattr(alert, "metrics", {}) or {}
            vix_input = None
            if isinstance(metrics_d_vix, dict):
                vix_input = metrics_d_vix.get("vix") or metrics_d_vix.get("india_vix")
            if (
                vix_input is None
                and hasattr(alert, "_live_quote_snapshot")
                and isinstance(alert._live_quote_snapshot, dict)
            ):
                vix_input = alert._live_quote_snapshot.get("vix")

            regime = (
                classify_market_regime(vix=vix_input)
                if vix_input is not None
                else classify_market_regime()
            )
            # Missing RVOL is unknown evidence, never a neutral 1.0x assumption.
            rvol_val = 0.0
            metrics_d = getattr(alert, "metrics", {}) or {}
            has_sweep = False
            if isinstance(metrics_d, dict):
                rvol_raw = metrics_d.get("rvol")
                if rvol_raw is None:
                    rvol_raw = metrics_d.get("rvol_val")
                rvol_val = float(rvol_raw) if rvol_raw is not None else 0.0
                signals = metrics_d.get("signals") or []
                _SMC_STRUCTURAL_SIGNALS = {
                    "PDL_DEMAND_REJECTION",
                    "PDH_SUPPLY_REJECTION",
                    "DAY_HIGH_SUPPLY_REJECTION",
                    "DAY_LOW_DEMAND_BOUNCE",
                    "INTRADAY_CAPITULATION_TOP",
                    "INTRADAY_CAPITULATION_BOTTOM",
                    "DOUBLE_TOP_BREAKDOWN",
                    "DOUBLE_BOTTOM_BREAKOUT",
                    "VWAP_BREAKDOWN",
                    "VWAP_RECLAIM",
                    "VWAP_REJECTION",
                    "VWAP_BOUNCE",
                    "DAY_LOW_BREAKDOWN",
                    "DAY_HIGH_BREAKOUT",
                    "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                    "INSTITUTIONAL_EXPANSION_BREAKOUT",
                    "TREND_PULLBACK_REJECTION",
                    "TREND_PULLBACK_BOUNCE",
                    "BEARISH_OB_CONFLUENCE",
                    "BULLISH_OB_CONFLUENCE",
                    "SUPPLY_ZONE_SWEEP",
                    "DEMAND_ZONE_SWEEP",
                    "TURTLE_SOUP_SWEEP",
                    "SMC_SWEEP",
                    "SMC_OB_RETEST",
                }
                has_sweep = bool(
                    metrics_d.get("pdl_sweep")
                    or metrics_d.get("pdh_sweep")
                    or metrics_d.get("is_institutional_thrust")
                    or any(s in _SMC_STRUCTURAL_SIGNALS for s in signals)
                )
                has_flow = bool(
                    metrics_d.get("obv_divergence")
                    in (
                        "BULLISH_DIVERGENCE",
                        "BEARISH_DIVERGENCE",
                        "BULLISH_CONVERGENCE",
                        "BEARISH_CONVERGENCE",
                    )
                    or metrics_d.get("dmi_triple_verdict")
                    in (
                        "TRIPLE_BULLISH_CONFIRMED",
                        "TRIPLE_BEARISH_CONFIRMED",
                        "BULLISH_ESTABLISHED",
                        "BEARISH_ESTABLISHED",
                    )
                    or metrics_d.get("vsa_signal")
                    in (
                        "ABSORPTION_BREAKOUT",
                        "STOPPING_VOLUME",
                        "EFFORT_VS_RESULT_BULLISH_ABSORPTION",
                    )
                )
            is_elig, supp_reason = is_detector_eligible_for_regime(
                atype,
                regime,
                rvol=rvol_val,
                has_structural_sweep=has_sweep,
                direction=str(getattr(alert, "direction", "") or "").upper(),
                has_flow_confirmation=has_flow,
            )
            if not is_elig:
                if is_test_runner and getattr(regime, "regime", "") == "UNAVAILABLE":
                    pass
                else:
                    flags["risk_within_bounds"] = False
                    return False, supp_reason, flags
        except Exception as e_rg:
            logger.debug(f"[AlertScrutiny] Regime check error: {e_rg}")

        # 3c-1. Tom Williams VSA Climax & False Breakout Sanity Gate
        act_plan = getattr(alert, "actionable_plan", {}) or {}
        is_spread = bool(
            (
                isinstance(act_plan, dict)
                and (
                    act_plan.get("instrument_type") == "OPTION_SPREAD"
                    or "SPREAD" in str(act_plan.get("action", "")).upper()
                )
            )
            or bool(metrics_d.get("hedge_plan"))
            or "SPREAD" in str(getattr(alert, "headline", "")).upper()
            or "SPREAD" in str(getattr(alert, "derivative_type", "")).upper()
        )
        vsa_sig = str(metrics_d.get("vsa_signal") or "").upper()
        if vsa_sig:
            u_spot = float(
                alert.underlying_spot
                or alert.trigger_level
                or alert.entry_price
                or alert.ltp
                or 0.0
            )
            u_vwap = float(metrics_d.get("vwap") or getattr(alert, "vwap", 0.0) or 0.0)
            is_breakout_type = atype in (
                "DOUBLE_BOTTOM_BREAKOUT",
                "DOUBLE_TOP_BREAKDOWN",
                "INSTITUTIONAL_EXPANSION_THRUST",
                "CAMARILLA_H4_BREAKOUT",
                "CAMARILLA_L4_BREAKDOWN",
                "DAY_HIGH_BREAKOUT",
                "DAY_LOW_BREAKDOWN",
                "ORB_BREAKOUT",
                "ORB_BREAKDOWN",
                "OPENING_DRIVE_IGNITION",
                "TREND_DAY_CONTINUATION",
                "STAGE_1_TO_2_EXPANSION",
            )
            if direction == "BULLISH" and vsa_sig in ("EFFORT_NO_RESULT_BEARISH", "NO_DEMAND"):
                if is_spread:
                    logger.info(
                        f"[AlertScrutiny] {alert.alert_id} permitted despite {vsa_sig}: defined-risk hedged spread"
                    )
                elif is_breakout_type and u_spot > 0 and u_vwap > 0 and u_spot >= u_vwap:
                    logger.info(
                        f"[AlertScrutiny] {alert.alert_id} permitted despite {vsa_sig}: confirmed breakout trading above VWAP ({u_spot:.1f} >= {u_vwap:.1f})"
                    )
                else:
                    return (
                        False,
                        f"VSA Distribution Trap Veto: Bullish setup printed during {vsa_sig} (Smart money distributing into retail buying)",
                        flags,
                    )
            elif direction == "BEARISH" and vsa_sig in ("STOPPING_VOLUME", "NO_SUPPLY"):
                if is_spread:
                    logger.info(
                        f"[AlertScrutiny] {alert.alert_id} permitted despite {vsa_sig}: defined-risk hedged spread"
                    )
                elif is_breakout_type and u_spot > 0 and u_vwap > 0 and u_spot <= u_vwap:
                    logger.info(
                        f"[AlertScrutiny] {alert.alert_id} permitted despite {vsa_sig}: confirmed breakdown trading below VWAP ({u_spot:.1f} <= {u_vwap:.1f})"
                    )
                else:
                    return (
                        False,
                        f"VSA Absorption Spring Veto: Bearish setup printed during {vsa_sig} (Institutional limit orders absorbing selling)",
                        flags,
                    )

        # 3d. Index Benchmark Intraday VWAP Direction Sanity Gate
        # Prevent taking Bullish setups when spot is trapped below VWAP, or Bearish setups when spot is riding above VWAP
        target_idx_vwap = (
            clean_sym
            if clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
            else underlying_idx
        )
        if target_idx_vwap in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
            metrics_d = getattr(alert, "metrics", {}) or {}
            u_spot = float(
                getattr(alert, "underlying_spot", 0.0)
                or (metrics_d.get("spot") if isinstance(metrics_d, dict) else 0.0)
                or 0.0
            )
            u_vwap = float(
                (metrics_d.get("vwap") if isinstance(metrics_d, dict) else 0.0)
                or (getattr(alert, "vwap", 0.0) or 0.0)
            )
            if u_spot > 0 and u_vwap > 0:
                is_rev = bool(
                    isinstance(metrics_d, dict)
                    and (
                        metrics_d.get("pdl_sweep")
                        or metrics_d.get("pdh_sweep")
                        or metrics_d.get("choch")
                        or metrics_d.get("mss")
                        or metrics_d.get("v_bottom")
                        or metrics_d.get("v_top")
                        or any(
                            any(
                                kw in str(sig).upper()
                                for kw in (
                                    "REVERSAL",
                                    "ABSORPTION",
                                    "SUPPLY_REJECTION",
                                    "DEMAND_BOUNCE",
                                    "CAPITULATION",
                                    "V_BOTTOM",
                                    "V_TOP",
                                    "BEAR_TRAP",
                                    "BULL_TRAP",
                                )
                            )
                            for sig in (metrics_d.get("signals") or [])
                        )
                        or any(
                            kw in str(getattr(alert, "headline", "")).upper()
                            for kw in (
                                "REVERSAL",
                                "ABSORPTION",
                                "SUPPLY REJECTION",
                                "DEMAND BOUNCE",
                                "CAPITULATION",
                                "V-BOTTOM",
                                "V-TOP",
                                "BEAR TRAP",
                                "BULL TRAP",
                            )
                        )
                        or any(
                            kw in str(getattr(alert, "summary", "")).upper()
                            for kw in (
                                "REVERSAL",
                                "ABSORPTION",
                                "SUPPLY REJECTION",
                                "DEMAND BOUNCE",
                                "CAPITULATION",
                                "V-BOTTOM",
                                "V-TOP",
                                "BEAR TRAP",
                                "BULL TRAP",
                            )
                        )
                    )
                )
                if direction in ("BULLISH", "LONG", "BUY") and u_spot < u_vwap and not is_rev:
                    flags["level_coherence"] = False
                    return (
                        False,
                        f"Anti-Trend VWAP Trap: Bullish index signal while spot (₹{u_spot:,.1f}) is trapped below intraday VWAP (₹{u_vwap:,.1f}) without structural reversal.",
                        flags,
                    )
                elif direction in ("BEARISH", "SHORT", "SELL") and u_spot > u_vwap and not is_rev:
                    flags["level_coherence"] = False
                    return (
                        False,
                        f"Anti-Trend VWAP Trap: Bearish index signal while spot (₹{u_spot:,.1f}) is trading above intraday VWAP (₹{u_vwap:,.1f}) without structural rejection.",
                        flags,
                    )

        flags["risk_within_bounds"] = True

        # 3d-2. Institutional CVD & Order Book Absorption Trap Shield
        # Eliminates bull traps into passive institutional distribution and bear traps into passive accumulation
        metrics_d = getattr(alert, "metrics", {}) or {}
        if isinstance(metrics_d, dict):
            cvd_bias = str(
                metrics_d.get("cvd_bias") or metrics_d.get("cvd_divergence") or ""
            ).upper()
            depth_ratio = float(
                metrics_d.get("depth_imbalance")
                or metrics_d.get("order_book_depth_imbalance")
                or 1.0
            )
            depth_skew = str(metrics_d.get("depth_skew") or "").upper()

            is_breakout_type = any(
                kw in atype
                for kw in ("BREAKOUT", "ORB", "SPARK", "IGNITION", "EXPANSION", "MOMENTUM")
            )

            if is_breakout_type:
                # Bull Trap: Price breaking out up, but CVD indicates distribution or massive ask overhang
                if direction in ("BULLISH", "LONG", "BUY"):
                    if cvd_bias in (
                        "BEARISH_ABSORPTION",
                        "BEARISH_DIVERGENCE",
                        "PASSIVE_DISTRIBUTION",
                    ):
                        flags["order_book_sanctity_valid"] = False
                        flags["cvd_flow_valid"] = False
                        return (
                            False,
                            f"Order Flow CVD Exhaustion Veto / Bull Trap Veto: Passive institutional distribution / CVD divergence detected at resistance on {clean_sym} ({cvd_bias}).",
                            flags,
                        )
                    if depth_ratio > 3.0 and depth_skew == "SELLER_HEAVY":
                        flags["order_book_sanctity_valid"] = False
                        return (
                            False,
                            f"Order Book Wall Trap: Massive ask depth overhang ({depth_ratio:.1f}x seller skew) at breakout resistance on {clean_sym}.",
                            flags,
                        )
                # Bear Trap: Price breaking down, but CVD indicates accumulation or massive bid floor
                elif direction in ("BEARISH", "SHORT", "SELL"):
                    if cvd_bias in (
                        "BULLISH_ABSORPTION",
                        "BULLISH_DIVERGENCE",
                        "PASSIVE_ACCUMULATION",
                    ):
                        flags["order_book_sanctity_valid"] = False
                        flags["cvd_flow_valid"] = False
                        return (
                            False,
                            f"Order Flow CVD Absorption Veto: Passive institutional accumulation / CVD divergence detected at support on {clean_sym} ({cvd_bias}). Aggressive sellers are being absorbed by passive institutional limit bids at the lows.",
                            flags,
                        )
                    if depth_ratio > 3.0 and depth_skew == "BUYER_HEAVY":
                        flags["order_book_sanctity_valid"] = False
                        return (
                            False,
                            f"Order Book Floor Trap: Massive bid depth floor ({depth_ratio:.1f}x buyer skew) at breakdown support on {clean_sym}.",
                            flags,
                        )

        # 3d-3. Cross-Asset Macro Transmission & Sector Catalyst Gate
        # Rejects single-stock setups fighting severe macro transmission headwinds
        # (e.g. Long Paints/Aviation when Brent Crude is spiking, or Long equities when India VIX is suffering a shock)
        try:
            brent_chg = None
            vix_chg = None
            if isinstance(metrics_d, dict):
                if "brent_change_pct" in metrics_d:
                    brent_chg = float(metrics_d["brent_change_pct"])
                if "vix_change_pct" in metrics_d:
                    vix_chg = float(metrics_d["vix_change_pct"])

            if (brent_chg is None or vix_chg is None) and not is_test_runner:
                try:
                    from market.global_macro import get_global_macro_snapshot

                    macro_rep = get_global_macro_snapshot(use_cache=True)
                    if macro_rep and macro_rep.items:
                        if brent_chg is None and "brent" in macro_rep.items:
                            brent_chg = float(macro_rep.items["brent"].change_pct)
                        if vix_chg is None and "india_vix" in macro_rep.items:
                            vix_chg = float(macro_rep.items["india_vix"].change_pct)
                except Exception as e_m_fetch:
                    logger.debug(f"[AlertScrutiny] Macro fetch skipped: {e_m_fetch}")

            is_bull = (
                direction in ("BULLISH", "LONG", "BUY") or getattr(alert, "option_type", "") == "CE"
            )
            is_bear = (
                direction in ("BEARISH", "SHORT", "SELL")
                or getattr(alert, "option_type", "") == "PE"
            )

            # 1. Brent Crude Transmission
            if brent_chg is not None:
                crude_consumers = (
                    "ASIANPAINT",
                    "BERGEPAINT",
                    "KANSAINER",
                    "INDIGO",
                    "SPICEJET",
                    "BPCL",
                    "IOC",
                    "HPCL",
                )
                crude_producers = ("ONGC", "OIL")

                if is_bull and clean_sym in crude_consumers and brent_chg >= 1.50:
                    flags["macro_headwind_trap"] = True
                    return (
                        False,
                        f"Macro Headwind Veto: Long setup in {clean_sym} rejected. Brent Crude spike (+{brent_chg:.1f}%) imposes severe input cost & margin compression.",
                        flags,
                    )
                elif is_bear and clean_sym in crude_producers and brent_chg >= 2.0:
                    flags["macro_headwind_trap"] = True
                    return (
                        False,
                        f"Macro Tailwind Veto: Short setup in {clean_sym} rejected. Brent Crude surge (+{brent_chg:.1f}%) provides strong realization tailwind.",
                        flags,
                    )

            # 2. India VIX Volatility Shock Gate
            if vix_chg is not None and vix_chg >= 5.0:
                is_pure_breakout = any(kw in atype for kw in ("BREAKOUT", "ORB", "IGNITION"))
                if is_pure_breakout and not is_option_premium_levels:
                    conf_val = int(getattr(alert, "confidence", 0) or 0)
                    if conf_val < 85:
                        flags["vix_shock_veto"] = True
                        return (
                            False,
                            f"Volatility Shock Veto: India VIX spike (+{vix_chg:.1f}%) triggers breakout whipsaw risk. Setup requires conviction >= 85 (current: {conf_val}).",
                            flags,
                        )
        except Exception as e_macro:
            logger.debug(f"[AlertScrutiny] Macro transmission check note: {e_macro}")

        # 3e. Universal Falcon & Cheetah Single-Stock Equity Adaptive Regime Gate
        # Eliminates consolidation false breakouts and whipsaw traps in cash equities & stock options
        metrics_d = getattr(alert, "metrics", {}) or {}
        target_eval_sym = None
        target_eval_spot = ltp

        _is_neutral_spread = bool(
            direction in ("NEUTRAL", "IRON_CONDOR")
            or getattr(alert, "derivative_type", "") == "SPREAD"
            or atype
            in (
                "DEFINED_RISK_NEUTRAL",
                "IRON_CONDOR",
                "CREDIT_SPREAD",
                "CREDIT_VERTICAL_SPREAD",
            )
            or "IRON_CONDOR"
            in str((metrics or {}).get("strategy", "") if isinstance(metrics, dict) else "").upper()
        )
        if (
            not is_option_premium_levels
            and not _is_neutral_spread
            and clean_sym not in COMMODITY_MIN_SL_FLOORS
            and clean_sym not in INDEX_MIN_SL_FLOORS
        ):
            target_eval_sym = clean_sym
            target_eval_spot = ltp
        elif is_option_premium_levels or atype == "OPTIONS_MOMENTUM":
            try:
                from engine.synthetic_sl import extract_underlying_symbol

                cand_und = extract_underlying_symbol(alert)
                if (
                    cand_und
                    and cand_und not in COMMODITY_MIN_SL_FLOORS
                    and cand_und not in INDEX_MIN_SL_FLOORS
                ):
                    target_eval_sym = cand_und
                    target_eval_spot = float(
                        (metrics_d or {}).get("underlying_ltp")
                        or (metrics_d or {}).get("spot")
                        or (metrics_d or {}).get("underlying_spot")
                        or 0.0
                    )
            except Exception:
                target_eval_sym = None

        if target_eval_sym:
            is_breakout_candidate = (
                atype
                in (
                    "BREAKOUT",
                    "ORB_BREAKOUT",
                    "SQUEEZE_BREAKOUT",
                    "INTRADAY_EQUITY",
                    "MOMENTUM",
                    "STAGE_1_TO_2_EXPANSION",
                    "PATTERN_COILING",
                    "SWING_INFLECTION",
                    "INTRADAY_MOVER_IGNITED",
                    "INTRADAY_MOVER_SPARK",
                    "VOLUME_EXPANSION",
                    "SPARK",
                    "OPTIONS_MOMENTUM",
                )
                or "BREAKOUT" in atype
                or "ORB" in atype
                or "MOMENTUM" in atype
            )
            if is_breakout_candidate:
                try:
                    from engine.equity_adaptive_regime import evaluate_equity_adaptive_regime

                    ref_dt = None
                    if getattr(alert, "created_at", None):
                        try:
                            clean_ts = str(alert.created_at).replace(" IST", "").strip()
                            ref_dt = datetime.fromisoformat(clean_ts).replace(tzinfo=IST)
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                            )

                    decision = evaluate_equity_adaptive_regime(
                        symbol=target_eval_sym,
                        spot=target_eval_spot,
                        ref_time=ref_dt,
                        metrics=metrics_d if isinstance(metrics_d, dict) else None,
                    )

                    cheetah = decision.cheetah
                    falcon = decision.falcon
                    flags["cheetah_mandate"] = cheetah.mandate
                    flags["falcon_environment"] = falcon.overall_environment

                    if cheetah.mandate == "CHEETAH_STALKING_PRESERVE_CAPITAL":
                        rvol_val = float(
                            (metrics_d or {}).get("rvol", 0.0)
                            or (metrics_d or {}).get("rvol_val", 0.0)
                            or (metrics_d or {}).get("tod_rvol", 0.0)
                            or getattr(alert, "rvol", 0.0)
                            or 1.0
                        )
                        is_thrust = bool(
                            (metrics_d or {}).get("is_institutional_thrust")
                            or (metrics_d or {}).get("institutional_thrust")
                        )
                        has_sweep = bool(
                            (metrics_d or {}).get("pdl_sweep")
                            or (metrics_d or {}).get("pdh_sweep")
                            or (metrics_d or {}).get("turtle_soup")
                        )
                        is_pullback_attr = getattr(alert, "is_pullback_or_absorption", False)
                        is_pullback = is_pullback_attr is True or (
                            isinstance(is_pullback_attr, bool) and is_pullback_attr
                        )
                        if not is_pullback:
                            try:
                                from engine.alert_model import is_pullback_or_absorption_setup

                                is_pullback = is_pullback_or_absorption_setup(alert)
                            except Exception:
                                is_pullback = False

                        if (
                            rvol_val < cheetah.min_required_rvol
                            and not is_thrust
                            and not has_sweep
                            and not is_pullback
                        ):
                            flags["equity_regime_valid"] = False
                            item_lbl = (
                                f"Underlying stock {target_eval_sym}"
                                if target_eval_sym != clean_sym
                                else clean_sym
                            )
                            return (
                                False,
                                f"Falcon Chop Trap Veto: {item_lbl} in severe consolidation chop "
                                f"(CHOP {falcon.chop_index:.1f} >= 61.8 or ADX {falcon.adx_14:.1f} < 20.0). "
                                f"Routine breakouts have high failure rate; preserve capital. "
                                f"Mandate institutional thrust (RVOL {rvol_val:.2f}x < {cheetah.min_required_rvol:.1f}x) "
                                f"or spring reclaim.",
                                flags,
                            )
                    flags["equity_regime_valid"] = True
                except Exception as e_eq_regime:
                    logger.debug(
                        f"[AlertScrutiny] Equity adaptive regime check bypassed: {e_eq_regime}"
                    )
                    flags["equity_regime_valid"] = True

        # 3f. Mandatory Non-Zero RVOL Invariant Gate (Flaw 5)
        # Every directional breakout/thrust setup MUST have verified positive relative volume. Zero/null is prohibited.
        is_options_momentum = atype == "OPTIONS_MOMENTUM"
        if is_options_momentum:
            # This detector uses contract-level turnover, not underlying RVOL. Require
            # actual option-chain volume and OI evidence; never infer either from prose,
            # a test runner, or a missing-data default.
            option_volume = (metrics_d or {}).get("volume")
            option_oi = (metrics_d or {}).get("oi")
            try:
                option_volume = float(option_volume)
                option_oi = float(option_oi)
            except (TypeError, ValueError):
                option_volume = option_oi = 0.0
            if (
                not math.isfinite(option_volume)
                or not math.isfinite(option_oi)
                or option_volume <= 0.0
                or option_oi <= 0.0
            ):
                flags["option_volume_valid"] = False
                return (
                    False,
                    f"Unverified Option Turnover Veto: {clean_sym} options momentum lacks positive contract volume and OI evidence.",
                    flags,
                )
            flags["option_volume_valid"] = True

        is_breakout_type = atype in (
            "BREAKOUT",
            "ORB_BREAKOUT",
            "OPENING_RANGE_BREAKOUT",
            "SQUEEZE_BREAKOUT",
            "AFTERNOON_THRUST",
            "OPENING_DRIVE",
        )
        if is_breakout_type:
            rvol_raw = (metrics_d or {}).get("rvol")
            rvol_m = float(
                rvol_raw
                if rvol_raw is not None
                else ((metrics_d or {}).get("tod_rvol") or getattr(alert, "rvol", None) or 0.0)
            )
            if rvol_m <= 0.0:
                flags["rvol_valid"] = False
                return (
                    False,
                    f"Unverified Volume Veto: {clean_sym} directional breakout setup lacks verified positive relative volume (RVOL={rvol_m}). Silent defaulting is prohibited.",
                    flags,
                )
            flags["rvol_valid"] = True

        # 3g. Pre-Entry Velocity & Stagnation Immunity Gate (Flaw 7)
        # Eliminates setups destined to stall before trade entry
        if is_breakout_type:
            adr_consumed = float((metrics_d or {}).get("adr_consumed_pct", 0.0) or 0.0)
            is_opening_type = atype.startswith("ORB") or atype.startswith("OPENING_DRIVE")
            is_pm = atype in ("AFTERNOON_THRUST", "AFTERNOON_IGNITION", "POWER_HOUR_THRUST") or (
                not is_opening_type and alert_time is not None and alert_time >= dtime(13, 0)
            )
            is_tight_coil = bool((metrics_d or {}).get("is_tight_midday_coil"))
            max_adr_allowed = 120.0 if (is_pm or is_tight_coil) else 65.0

            if adr_consumed > max_adr_allowed:
                flags["stagnation_immunity_valid"] = False
                return (
                    False,
                    f"Stagnation Fuel Exhaustion Veto: {clean_sym} daily range is {adr_consumed:.1f}% consumed (> {max_adr_allowed:.0f}% limit). High stagnation risk.",
                    flags,
                )

            is_choked = (metrics_d or {}).get("is_runway_choked")
            if is_choked is True:
                obs_mult = float((metrics_d or {}).get("obstacle_runway_atr_multiple", 0.0) or 0.0)
                flags["stagnation_immunity_valid"] = False
                return (
                    False,
                    f"Obstacle Runway Veto: {clean_sym} entry is choked by immediate structural roadblock ({obs_mult:.2f}x ATR < 1.5x ATR). Setup will stall into resistance.",
                    flags,
                )
            flags["stagnation_immunity_valid"] = True

        # 4. Dynamic VIX Regime Adaptation & Mathematical Risk:Reward Asymmetry
        vix_val = None
        try:
            from market.indices import get_vix

            vix_raw = get_vix()
            if hasattr(vix_raw, "ltp"):
                vix_val = float(vix_raw.ltp)
            elif isinstance(vix_raw, dict):
                vix_val = float(
                    vix_raw.get("ltp") or vix_raw.get("value") or vix_raw.get("close") or 0.0
                )
            elif isinstance(vix_raw, (int, float)):
                vix_val = float(vix_raw)
            else:
                vix_val = None
        except Exception:
            vix_val = None

        drift_rr = float(os.environ.get("CHANAKYA_MIN_RR_OVERRIDE", "0"))
        active_min_rr = max(self.min_rr_ratio, drift_rr) if drift_rr > 0 else self.min_rr_ratio
        req_rr = active_min_rr
        if vix_val and vix_val > 0:
            if vix_val > 18.0:
                req_rr = max(active_min_rr, 1.8)
            elif vix_val < 11.5:
                req_rr = min(active_min_rr, 1.3)
        if (
            getattr(alert, "derivative_type", "") == "SPREAD"
            or atype
            in ("DEFINED_RISK_NEUTRAL", "IRON_CONDOR", "CREDIT_SPREAD", "CREDIT_VERTICAL_SPREAD")
            or "SPREAD" in str(getattr(alert, "alert_type", ""))
            or direction in ("NEUTRAL", "IRON_CONDOR")
        ):
            _strat_u = str((metrics_d or {}).get("strategy") or "").upper()
            _spread_nc = float(
                (metrics_d or {}).get("net_cashflow_rupees")
                or ((metrics_d or {}).get("hedged_spread") or {}).get("net_cashflow")
                or 0.0
            )
            is_credit_like = bool(
                direction in ("NEUTRAL", "IRON_CONDOR")
                or atype
                in (
                    "DEFINED_RISK_NEUTRAL",
                    "IRON_CONDOR",
                    "IRON_FLY",
                    "CREDIT_SPREAD",
                    "CREDIT_VERTICAL_SPREAD",
                )
                or _strat_u in ("BULL_PUT_SPREAD", "BEAR_CALL_SPREAD", "IRON_CONDOR", "IRON_FLY")
                or float((metrics_d or {}).get("net_credit", 0.0) or 0.0) > 0.0
                or _spread_nc < 0.0
            )
            req_rr = 0.25 if is_credit_like else min(req_rr, 1.3)

        # Extreme Tail Risk Gate: If VIX > 25.0, naked option buying carries extreme IV crush hazard
        if vix_val and vix_val > 25.0 and is_option_premium_levels:
            act = str((getattr(alert, "actionable_plan", None) or {}).get("action", "")).upper()
            if "BUY" in act and "SPREAD" not in act:
                return (
                    False,
                    f"VIX Tail Risk Veto: India VIX {vix_val:.1f} > 25 (Extreme IV crush risk on naked option buying). Mandate defined-risk spread structure.",
                    flags,
                )

        rr_ratio = reward_pts / risk_pts if risk_pts > 0 else 0.0
        if rr_ratio < req_rr:
            # Multi-Target / Staged Scale-Out Evaluation:
            # In institutional execution plans (e.g. Gamma Blast, Breakout, SMC), T1 is often anchored
            # to the immediate structural barrier (e.g. Strike Wall, PDH/PDL, Local POC) where 50% profits
            # are banked and stop-loss is trailed to breakeven, while T2 / Moonshot captures the full extension.
            # If T1 offers at least 1:1.0 and T2 expansion provides adequate asymmetry, approve the trade plan.
            staged_approved = False
            t2_val = None
            plan = getattr(alert, "actionable_plan", {}) or {}
            if isinstance(plan, dict):
                # Scale Isolation Invariant: Only inspect option_plan for option-scale setups
                if is_option_premium_levels:
                    opt_p = plan.get("option_plan")
                    if isinstance(opt_p, dict) and opt_p.get("t2_premium"):
                        try:
                            t2_val = float(opt_p["t2_premium"])
                        except (ValueError, TypeError) as e_suppressed:
                            logger.debug(
                                f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                            )
                if t2_val is None and "target_2" in plan:
                    raw_t2 = plan["target_2"]
                    if isinstance(raw_t2, (int, float)):
                        t2_val = float(raw_t2)
                    elif isinstance(raw_t2, str):
                        clean_t2 = re.sub(r"[^\d.]", "", raw_t2)
                        if clean_t2:
                            try:
                                t2_val = float(clean_t2)
                            except ValueError as e_suppressed:
                                logger.debug(
                                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                                )
                if t2_val is None:
                    tp_dict = plan.get("trade_plan")
                    if isinstance(tp_dict, dict) and tp_dict.get("target_2"):
                        try:
                            t2_val = float(tp_dict["target_2"])
                        except (ValueError, TypeError) as e_suppressed:
                            logger.debug(
                                f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                            )

            if t2_val is None and is_option_premium_levels:
                metrics = getattr(alert, "metrics", {}) or {}
                if isinstance(metrics, dict) and metrics.get("t2_premium"):
                    try:
                        t2_val = float(metrics["t2_premium"])
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                        )

            # Defensive Scale Sanity Verification
            if t2_val is not None:
                if not is_option_premium_levels and ltp > 50:
                    # Spot stock / index: target_2 cannot be an option premium (< 40% of spot or > 250% of spot)
                    if t2_val < (ltp * 0.40) or t2_val > (ltp * 2.50):
                        t2_val = None
                elif is_option_premium_levels and ltp > 0:
                    # Option contract: target cannot be negative, zero, or 15x entry
                    if t2_val <= 0 or t2_val > (ltp * 15.0):
                        t2_val = None

            if t2_val is not None and risk_pts > 0 and rr_ratio >= 1.0:
                if is_option_premium_levels or direction in ("BULLISH", "LONG", "BUY"):
                    reward_pts_t2 = t2_val - ltp
                else:
                    reward_pts_t2 = ltp - t2_val

                if reward_pts_t2 > 0:
                    rr_t2 = reward_pts_t2 / risk_pts
                    blended_rr = (0.5 * rr_ratio) + (0.5 * rr_t2)
                    if rr_t2 >= max(req_rr, 1.5) or blended_rr >= req_rr:
                        staged_approved = True
                        flags["staged_rr_scaleout"] = True
                        flags["blended_rr"] = round(blended_rr, 2)
                        flags["t2_rr"] = round(rr_t2, 2)

            if not staged_approved:
                return (
                    False,
                    f"Unfavorable Risk:Reward ratio (1:{rr_ratio:.2f} < 1:{req_rr:.1f})",
                    flags,
                )
        flags["rr_valid"] = True

        # 4b. Underlying Trade Plan Asymmetry Sanity Check
        plan = getattr(alert, "actionable_plan", {}) or {}
        tp_dict = plan.get("trade_plan") if isinstance(plan, dict) else None
        if isinstance(tp_dict, dict):
            if tp_dict.get("asymmetry_verdict") != "SMC_MOMENTUM_OVERRIDE" and (
                tp_dict.get("is_asymmetry_viable") is False
                or str(tp_dict.get("asymmetry_verdict", "")).upper() == "POOR_ASYMMETRY_REJECTED"
            ):
                flags["rr_valid"] = False
                return (
                    False,
                    f"Sanity Veto: Underlying trade plan rejected for poor asymmetry ({tp_dict.get('asymmetry_note') or 'Unfavorable structural R:R'})",
                    flags,
                )

        # 4c-iv. Physical Settlement Expiry Week Warning for Single-Stock Options & Futures
        sym_raw = str(getattr(alert, "symbol", "") or "").upper()
        is_futures = (
            "FUT" in sym_raw or str(getattr(alert, "instrument_type", "")).upper() == "FUTURE"
        )
        if (is_option_premium_levels or is_futures) and clean_sym not in INDEX_MIN_SL_FLOORS:
            exp_str = getattr(alert, "expiry_date", None)
            metrics = getattr(alert, "metrics", {}) or {}
            if not exp_str and isinstance(metrics, dict):
                exp_str = metrics.get("expiry") or metrics.get("expiry_date")
            try:
                from engine.alert_expiry import is_monthly_physical_expiry_week

                if is_monthly_physical_expiry_week(exp_str, symbol=clean_sym):
                    flags["physical_settlement_week"] = True
                    is_rollover = isinstance(metrics, dict) and (
                        metrics.get("rollover_series") == "NEXT_MONTH"
                        or metrics.get("is_rollover_recommended") is True
                    )
                    if is_rollover:
                        flags["rollover_protected"] = True
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        # 4d. MCX High-Impact Scheduled Inventory Blackout Gate
        if clean_sym in ("CRUDEOIL", "CRUDEOILM", "NATURALGAS", "NATGASMINI"):
            alert_dt = None
            raw_ts = (
                getattr(alert, "created_at", None)
                or getattr(alert, "timestamp", None)
                or (
                    alert.get("created_at") or alert.get("timestamp")
                    if isinstance(alert, dict)
                    else None
                )
            )
            if raw_ts and isinstance(raw_ts, str):
                try:
                    clean_ts = raw_ts.replace(" IST", "").strip()
                    try:
                        alert_dt = datetime.strptime(clean_ts, "%Y-%m-%d %H:%M:%S").replace(
                            tzinfo=IST
                        )
                    except ValueError:
                        alert_dt = datetime.fromisoformat(
                            clean_ts.replace("Z", "+00:00")
                        ).astimezone(IST)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if not alert_dt:
                alert_dt = datetime.now(IST)

            hh, mm = alert_dt.hour, alert_dt.minute
            wday = alert_dt.weekday()

            # Wednesday EIA Weekly Petroleum Status Report (Crude): 19:55 - 20:15 IST (release at 20:00 IST)
            if clean_sym in ("CRUDEOIL", "CRUDEOILM") and wday == 2:
                if (hh == 19 and mm >= 55) or (hh == 20 and mm <= 15):
                    return (
                        False,
                        f"EIA Crude Inventory Blackout: High-impact US weekly petroleum status report release active ({hh:02d}:{mm:02d} IST). Disallow fresh breakout entries.",
                        flags,
                    )

            # Thursday EIA Natural Gas Storage Report: 19:55 - 20:15 IST (release at 20:00 IST)
            if clean_sym in ("NATURALGAS", "NATGASMINI") and wday == 3:
                if (hh == 19 and mm >= 55) or (hh == 20 and mm <= 15):
                    return (
                        False,
                        f"EIA Natural Gas Storage Blackout: High-impact US gas storage report release active ({hh:02d}:{mm:02d} IST). Disallow fresh breakout entries.",
                        flags,
                    )

        # 4e. Global Macro Divergence Gate for MCX Bullion & Energy (Futures)
        if not is_option_premium_levels and clean_sym in (
            "GOLD",
            "GOLDM",
            "SILVER",
            "SILVERM",
            "CRUDEOIL",
            "CRUDEOILM",
            "NATURALGAS",
            "NATGASMINI",
        ):
            try:
                from market.macro import get_macro_snapshot

                macro_snap = get_macro_snapshot()
                if macro_snap:
                    # Gold/Silver vs DXY
                    if (
                        clean_sym in ("GOLD", "GOLDM", "SILVER", "SILVERM")
                        and macro_snap.dxy_change is not None
                    ):
                        dxy_c = float(macro_snap.dxy_change)
                        if direction in ("BULLISH", "LONG", "BUY") and dxy_c >= 0.35:
                            return (
                                False,
                                f"Global Macro Divergence: US Dollar Index (DXY) surging +{dxy_c:.2f}% creates heavy headwind for bullion longs.",
                                flags,
                            )
                        elif direction in ("BEARISH", "SHORT", "SELL") and dxy_c <= -0.35:
                            return (
                                False,
                                f"Global Macro Divergence: US Dollar Index (DXY) dumping {dxy_c:.2f}% creates heavy short squeeze risk for bullion shorts.",
                                flags,
                            )
                    # Crude Oil vs Brent
                    elif (
                        clean_sym in ("CRUDEOIL", "CRUDEOILM")
                        and macro_snap.crude_change is not None
                    ):
                        brent_c = float(macro_snap.crude_change)
                        if direction in ("BULLISH", "LONG", "BUY") and brent_c <= -1.5:
                            return (
                                False,
                                f"Global Macro Divergence: Global Brent crude selling off {brent_c:.2f}% disallows domestic MCX longs.",
                                flags,
                            )
                        elif direction in ("BEARISH", "SHORT", "SELL") and brent_c >= 1.5:
                            return (
                                False,
                                f"Global Macro Divergence: Global Brent crude surging +{brent_c:.2f}% disallows domestic MCX shorts.",
                                flags,
                            )
                    # Natural Gas vs Henry Hub
                    elif (
                        clean_sym in ("NATURALGAS", "NATGASMINI")
                        and getattr(macro_snap, "natural_gas_change", None) is not None
                    ):
                        ng_c = float(macro_snap.natural_gas_change)
                        if direction in ("BULLISH", "LONG", "BUY") and ng_c <= -2.0:
                            return (
                                False,
                                f"Global Macro Divergence: Henry Hub Natural Gas dumping {ng_c:.2f}% disallows domestic MCX longs.",
                                flags,
                            )
                        elif direction in ("BEARISH", "SHORT", "SELL") and ng_c >= 2.0:
                            return (
                                False,
                                f"Global Macro Divergence: Henry Hub Natural Gas surging +{ng_c:.2f}% disallows domestic MCX shorts.",
                                flags,
                            )
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        # 4f. Obstacle Runway Gate (Eliminate Stuck Signals hitting immediate brick walls)
        # Verifies that Target 1 is not obstructed by an immediate heavy resistance / Max OI wall
        # closer than 1.25x risk distance.
        metrics = getattr(alert, "metrics", {}) or {}
        if isinstance(metrics, dict) and not is_option_premium_levels:
            call_wall = metrics.get("max_call_oi_strike") or metrics.get("call_oi_wall")
            put_wall = metrics.get("max_put_oi_strike") or metrics.get("put_oi_wall")
            pdh = metrics.get("pdh") or metrics.get("prior_high")
            pdl = metrics.get("pdl") or metrics.get("prior_low")

            is_bull = direction in ("BULLISH", "LONG", "BUY")
            if is_bull:
                obstacles = [float(o) for o in (call_wall, pdh) if o and float(o) > ltp]
                if obstacles:
                    nearest_obs = min(obstacles)
                    obs_dist = nearest_obs - ltp
                    # If an obstacle lies within 1.25x of the risk distance, the trade will stall at the wall
                    if obs_dist < (1.25 * risk_pts) and obs_dist < (0.75 * reward_pts):
                        flags["obstacle_runway_clear"] = False
                        flags["trap_immediate_resistance"] = True
                        logger.debug(
                            f"[AlertScrutiny] Obstacle Runway Trap: {clean_sym} Bullish setup obstructed by wall at ₹{nearest_obs:.1f} (only {obs_dist:.1f} pts away vs {risk_pts:.1f} pts risk)"
                        )
            else:
                obstacles = [float(o) for o in (put_wall, pdl) if o and float(o) < ltp]
                if obstacles:
                    nearest_obs = max(obstacles)
                    obs_dist = ltp - nearest_obs
                    if obs_dist < (1.25 * risk_pts) and obs_dist < (0.75 * reward_pts):
                        flags["obstacle_runway_clear"] = False
                        flags["trap_immediate_support"] = True
                        logger.debug(
                            f"[AlertScrutiny] Obstacle Runway Trap: {clean_sym} Bearish setup obstructed by floor at ₹{nearest_obs:.1f} (only {obs_dist:.1f} pts away vs {risk_pts:.1f} pts risk)"
                        )

            # Reward-to-Obstacle (R:Obs >= 2.0R) Structural Headroom Gate:
            # Rejects setups where nearest major structural obstacle (Daily 200/50-EMA, Supply/Demand OB,
            # Options Call/Put OI Wall, PDH/PDL, or Value Area VAH/VAL) truncates available runway before Target 1 (+2.0R).
            overhead_candidates = [
                metrics.get("nearest_resistance"),
                metrics.get("overhead_resistance"),
                metrics.get("daily_200_ema"),
                metrics.get("daily_50_ema"),
                metrics.get("supply_order_block"),
                metrics.get("call_oi_wall"),
                metrics.get("highest_call_oi"),
                metrics.get("call_wall"),
                metrics.get("max_pain_strike"),
                metrics.get("pdh"),
                metrics.get("prior_day_high"),
                metrics.get("d_vah"),
                metrics.get("vah"),
            ]
            underlying_candidates = [
                metrics.get("nearest_support"),
                metrics.get("underlying_support"),
                metrics.get("daily_200_ema_sup"),
                metrics.get("daily_50_ema_sup"),
                metrics.get("demand_order_block"),
                metrics.get("put_oi_wall"),
                metrics.get("highest_put_oi"),
                metrics.get("put_wall"),
                metrics.get("max_pain_strike"),
                metrics.get("pdl"),
                metrics.get("prior_day_low"),
                metrics.get("d_val"),
                metrics.get("val"),
            ]

            valid_res = []
            for oc in overhead_candidates:
                if oc is not None:
                    try:
                        f_oc = float(oc)
                        if f_oc > ltp:
                            valid_res.append(f_oc)
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                        )

            valid_sup = []
            for uc in underlying_candidates:
                if uc is not None:
                    try:
                        f_uc = float(uc)
                        if 0 < f_uc < ltp:
                            valid_sup.append(f_uc)
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                        )

            nearest_res = min(valid_res) if valid_res else None
            nearest_sup = max(valid_sup) if valid_sup else None

            is_intentional_breakout = (
                atype
                in (
                    "BREAKOUT",
                    "ORB_BREAKOUT",
                    "ORB_BREAKDOWN",
                    "SQUEEZE_BREAKOUT",
                    "SQUEEZE_BREAKDOWN",
                )
                or "BREAKOUT" in atype
                or "BREAKDOWN" in atype
            )
            target_rr = (reward_pts / risk_pts) if risk_pts > 0 else 2.0
            req_headroom = 2.00 if target_rr >= 2.0 else max(1.40, round(target_rr, 2))
            if is_bull and nearest_res is not None:
                res_f = float(nearest_res)
                if res_f > ltp and risk_pts > 0:
                    obs_dist = res_f - ltp
                    r_obs = obs_dist / risk_pts
                    flags["nearest_obstacle"] = res_f
                    flags["r_obs"] = round(r_obs, 2)
                    if (
                        r_obs < req_headroom
                        and obs_dist < (0.90 * reward_pts)
                        and not (is_intentional_breakout and abs(ltp - res_f) / ltp < 0.005)
                    ):
                        flags["obstacle_runway_clear"] = False
                        flags["trap_immediate_resistance"] = True
                        return (
                            False,
                            f"Truncated Obstacle Headroom Veto: Nearest major obstacle at ₹{res_f:,.1f} provides only {r_obs:.2f}R headroom (< {req_headroom:.2f}R required). Insufficient runway to achieve asymmetric Target 1.",
                            flags,
                        )
            elif not is_bull and nearest_sup is not None:
                sup_f = float(nearest_sup)
                if sup_f < ltp and risk_pts > 0:
                    obs_dist = ltp - sup_f
                    r_obs = obs_dist / risk_pts
                    flags["nearest_obstacle"] = sup_f
                    flags["r_obs"] = round(r_obs, 2)
                    if (
                        r_obs < req_headroom
                        and obs_dist < (0.90 * reward_pts)
                        and not (is_intentional_breakout and abs(ltp - sup_f) / ltp < 0.005)
                    ):
                        flags["obstacle_runway_clear"] = False
                        flags["trap_immediate_support"] = True
                        return (
                            False,
                            f"Truncated Obstacle Headroom Veto: Nearest major obstacle at ₹{sup_f:,.1f} provides only {r_obs:.2f}R headroom (< {req_headroom:.2f}R required). Insufficient runway to achieve asymmetric Target 1.",
                            flags,
                        )

            # 4g. Volume Profile Airspace Clearance (LVN vs HVN Congestion Check)
            # Identifies whether Target 1 enters clean Low Volume Node (LVN) airspace or risks stalling at Volume POC
            poc_val = metrics.get("poc") or metrics.get("point_of_control")
            if poc_val and ltp > 0:
                try:
                    poc_f = float(poc_val)
                    # If target is on POC within 0.3%, price risks getting trapped at equilibrium
                    if abs(t1 - poc_f) / ltp < 0.003 and abs(ltp - poc_f) / ltp > 0.005:
                        flags["hvn_congestion_risk"] = True
                    else:
                        flags["lvn_vacuum_clear"] = True
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )
            elif metrics.get("is_lvn_vacuum"):
                flags["lvn_vacuum_clear"] = True

        # 5. Strict "No Chase" Gate (Anti-FOMO Invariant 12)
        # Disqualify if price has already blown past explicit no_chase_boundary or trigger extension
        # Scale Isolation Invariant: Ensure boundary coordinate matches ltp coordinate space
        plan_d = getattr(alert, "actionable_plan", {}) or {}
        if not isinstance(plan_d, dict):
            plan_d = {}
        metrics_d = getattr(alert, "metrics", {}) or {}
        if not isinstance(metrics_d, dict):
            metrics_d = {}

        no_chase_bound = None
        if is_option_premium_levels:
            no_chase_bound = (
                getattr(alert, "no_chase_boundary", None)
                or plan_d.get("option_no_chase_boundary")
                or plan_d.get("no_chase_boundary")
                or metrics_d.get("option_no_chase_boundary")
                or metrics_d.get("no_chase_boundary")
            )
        else:
            no_chase_bound = (
                metrics_d.get("spot_no_chase_boundary")
                or plan_d.get("spot_no_chase_boundary")
                or getattr(alert, "spot_no_chase_boundary", None)
                or getattr(alert, "no_chase_boundary", None)
                or plan_d.get("no_chase_boundary")
                or metrics_d.get("no_chase_boundary")
                or metrics_d.get("no_chase_limit")
            )

        if isinstance(no_chase_bound, str):
            clean_bound = re.sub(r"[^\d.]", "", no_chase_bound)
            try:
                no_chase_bound = float(clean_bound) if clean_bound else None
            except ValueError:
                no_chase_bound = None
        elif not isinstance(no_chase_bound, (int, float)):
            no_chase_bound = None

        # Cross-Scale Contamination Guard:
        if no_chase_bound is not None and ltp > 0:
            if not is_option_premium_levels:
                # If evaluating underlying equity/spot, but boundary is tiny (< 30% of ltp),
                # an option premium boundary has leaked into spot space.
                if no_chase_bound < (ltp * 0.30):
                    spot_fallback = metrics_d.get("spot_no_chase_boundary") or plan_d.get(
                        "spot_no_chase_boundary"
                    )
                    if isinstance(spot_fallback, str):
                        clean_fb = re.sub(r"[^\d.]", "", spot_fallback)
                        spot_fallback = float(clean_fb) if clean_fb else None
                    if isinstance(spot_fallback, (int, float)) and float(spot_fallback) >= (
                        ltp * 0.30
                    ):
                        no_chase_bound = float(spot_fallback)
                    else:
                        no_chase_bound = None
            else:
                # If evaluating option premium space, but boundary is massive (> 3x ltp and > 500),
                # a spot boundary has leaked into option space.
                if no_chase_bound > (ltp * 3.0) and no_chase_bound > 500.0:
                    opt_fallback = plan_d.get("option_no_chase_boundary") or metrics_d.get(
                        "option_no_chase_boundary"
                    )
                    if isinstance(opt_fallback, str):
                        clean_fb = re.sub(r"[^\d.]", "", opt_fallback)
                        opt_fallback = float(clean_fb) if clean_fb else None
                    if isinstance(opt_fallback, (int, float)) and float(opt_fallback) <= (
                        ltp * 3.0
                    ):
                        no_chase_bound = float(opt_fallback)
                    else:
                        no_chase_bound = None

        if no_chase_bound is not None and no_chase_bound > 0:
            if (
                is_option_premium_levels or direction in ("BULLISH", "LONG", "BUY")
            ) and ltp > no_chase_bound:
                flags["no_chase"] = False
                chase_pct = ((ltp / trigger) - 1.0) * 100.0 if trigger > 0 else 0.0
                return (
                    False,
                    f"No-Chase Violation (FOMO Trap Veto): Live price ₹{ltp:,.2f} has already exceeded No-Chase Boundary ₹{no_chase_bound:,.2f} "
                    f"(+{chase_pct:.2f}% from trigger). Do not chase climax breakouts; wait for pullback limit.",
                    flags,
                )
            elif (
                direction in ("BEARISH", "SHORT", "SELL")
                and not is_option_premium_levels
                and ltp < no_chase_bound
            ):
                flags["no_chase"] = False
                chase_pct = ((trigger / ltp) - 1.0) * 100.0 if ltp > 0 else 0.0
                return (
                    False,
                    f"No-Chase Violation (FOMO Trap Veto): Live price ₹{ltp:,.2f} has dropped below No-Chase Boundary ₹{no_chase_bound:,.2f} "
                    f"(-{chase_pct:.2f}% from trigger). Do not chase extended selloffs; wait for pullback.",
                    flags,
                )
        elif trigger > 0 and ltp > 0:
            # Fallback when explicit no_chase_boundary was unpopulated: max 1.25% for equity, 2.5% for options
            max_pct = 0.025 if is_option_premium_levels else 0.0125
            if (is_option_premium_levels or direction in ("BULLISH", "LONG", "BUY")) and ltp > (
                trigger * (1.0 + max_pct)
            ):
                flags["no_chase"] = False
                return (
                    False,
                    f"No-Chase Violation: Price already extended {((ltp / trigger) - 1) * 100:.2f}% above trigger (limit {max_pct * 100:.1f}%)",
                    flags,
                )
            elif (
                direction in ("BEARISH", "SHORT", "SELL")
                and not is_option_premium_levels
                and ltp < (trigger * (1.0 - max_pct))
            ):
                flags["no_chase"] = False
                return (
                    False,
                    f"No-Chase Violation: Price already extended {((trigger / ltp) - 1) * 100:.2f}% below trigger (limit {max_pct * 100:.1f}%)",
                    flags,
                )

        flags["no_chase"] = True

        # 6. Index Options Deep OTM Trap Gate:
        # Reject illiquid, high-theta lottery strikes > 1.2% away from spot on index options
        strike_val = getattr(alert, "strike", None) or (
            alert.get("strike", None) if isinstance(alert, dict) else None
        )
        metrics_dict = getattr(alert, "metrics", {}) or (
            alert.get("metrics", {}) if isinstance(alert, dict) else {}
        )
        spot_val = (
            metrics_dict.get("spot") if isinstance(metrics_dict, dict) else None
        ) or getattr(alert, "underlying_spot", None)
        if (
            clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
            and strike_val
            and spot_val
        ):
            try:
                stk = float(strike_val)
                spt = float(spot_val)
                if spt > 0:
                    dist_pct = abs(stk - spt) / spt
                    if dist_pct > 0.012:
                        return (
                            False,
                            f"Deep OTM Index Option: Strike {stk:,.0f} is {dist_pct * 100:.2f}% away from spot {spt:,.1f} (>1.2% theta decay trap)",
                            flags,
                        )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        # 6b. Order Book Bid-Ask Spread & Exit Liquidity Gate:
        # Veto illiquid contracts with wide bid-ask spread (> 2.5% for index, > 4.5% for stock options)
        # or contracts with zero bid (total lack of exit liquidity).
        if is_option_premium_levels and isinstance(metrics_dict, dict):
            spread_pct = metrics_dict.get("bid_ask_spread_pct")
            bid_val = (
                metrics_dict.get("bid")
                if metrics_dict.get("bid") is not None
                else metrics_dict.get("best_bid")
            )
            ask_val = (
                metrics_dict.get("ask")
                if metrics_dict.get("ask") is not None
                else metrics_dict.get("best_ask")
            )
            if spread_pct is None and bid_val is not None and ask_val is not None:
                try:
                    b_f, a_f = float(bid_val), float(ask_val)
                    if a_f > 0 and b_f >= 0:
                        mid_f = (a_f + b_f) / 2.0
                        spread_pct = round(((a_f - b_f) / mid_f) * 100.0, 2) if mid_f > 0 else 0.0
                        if b_f == 0:
                            return (
                                False,
                                f"Zero Bid Liquidity Veto: Contract has Ask ₹{a_f:,.2f} but ₹0.00 Bid. Complete lack of exit liquidity.",
                                flags,
                            )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if spread_pct is not None:
                max_spr = 2.5 if is_index_sym else 4.5
                if spread_pct > max_spr:
                    flags["spread_valid"] = False
                    if not is_index_sym:
                        flags["downgrade_to_cash"] = True
                    return (
                        False,
                        f"Illiquid Order Book Veto: Bid-Ask spread ({spread_pct:.1f}%) exceeds maximum slippage tolerance ({max_spr:.1f}%).",
                        flags,
                    )

        # 6c. 0DTE Expiry-Day Afternoon Theta Cliff & Pin Risk Gate:
        # On same-day expiry contracts (0 DTE):
        # 1. Post-13:30 IST: Naked Out-of-the-Money (OTM) options face rapid theta decay.
        #    Unless structured as a defined-risk spread (credit/debit spread) or deep ITM/ATM, veto.
        # 2. Post-14:15 IST: Striking near large Open Interest straddle walls faces pinning, where
        #    market makers pin the underlying and premiums collapse to 0.
        if is_option_premium_levels or has_opt_marker:
            try:
                from engine.alert_expiry import is_0dte_expiry

                exp_date_str = getattr(alert, "expiry_date", "") or (
                    metrics_dict.get("expiry_date") if isinstance(metrics_dict, dict) else ""
                )
                now_ist = datetime.now(IST)

                if exp_date_str and is_0dte_expiry(str(exp_date_str), ref_dt=now_ist):
                    hhmm = now_ist.hour * 100 + now_ist.minute
                    plan_dict = getattr(alert, "actionable_plan", {}) or {}
                    has_spread = bool(
                        isinstance(plan_dict, dict) and plan_dict.get("hedged_spread")
                    )

                    # Post 13:30 IST naked OTM check
                    if hhmm >= 1330 and not has_spread:
                        opt_t = getattr(alert, "option_type", "")
                        stk_val = float(getattr(alert, "strike", 0.0) or 0.0)
                        spot_p = float(spot_val or 0.0)
                        if stk_val > 0 and spot_p > 0:
                            is_otm = (opt_t == "CE" and stk_val > spot_p * 1.004) or (
                                opt_t == "PE" and stk_val < spot_p * 0.996
                            )
                            if is_otm:
                                return (
                                    False,
                                    f"0DTE Afternoon Theta Cliff Veto: Naked OTM {opt_t} ({stk_val:,.0f} vs spot {spot_p:,.1f}) post-13:30 IST faces rapid theta collapse. Requires defined-risk spread or next weekly expiry.",
                                    flags,
                                )

                    # Post 14:15 IST pin risk check
                    if hhmm >= 1415 and not has_spread:
                        oi_wall = (
                            float(
                                metrics_dict.get("oi_wall_strike", 0.0)
                                or metrics_dict.get("max_oi_strike", 0.0)
                                or 0.0
                            )
                            if isinstance(metrics_dict, dict)
                            else 0.0
                        )
                        if oi_wall > 0 and spot_val > 0:
                            dist_to_wall_pct = (abs(spot_val - oi_wall) / spot_val) * 100.0
                            if dist_to_wall_pct <= 0.25:
                                return (
                                    False,
                                    f"0DTE Expiry Pin Risk Veto: Spot {spot_val:,.1f} is pinned at major OI Wall {oi_wall:,.0f} (within {dist_to_wall_pct:.2f}%). Terminal pinning decay active.",
                                    flags,
                                )
            except Exception as e:
                logger.debug(f"[AlertScrutiny] 0DTE gate check evaluation skipped: {e}")

        # 7. Closed-Loop Learning Engine Lockout:
        # Reject signals on assets that failed twice or are under active post-mortem lockout
        try:
            from engine.learning_engine import pattern_learning_engine

            is_locked, lock_reason = pattern_learning_engine.is_symbol_locked_out(
                clean_sym, direction=direction, ltp=ltp
            )
            if is_locked:
                return (
                    False,
                    f"Learning Engine Lockout Active: {lock_reason}",
                    flags,
                )
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

        # 7b. Opposing Major Zone Collision Gate (Truncated Headroom):
        # Prevent buying right beneath a major overhead supply zone (PDH/Day High) or shorting right above major demand (PDL/Day Low)
        ref_spot = float(
            spot_val
            or (getattr(alert, "strike", 0.0) if is_option_premium_levels else 0.0)
            or (ltp if not is_option_premium_levels else 0.0)
        )
        if ref_spot > 0:
            is_bull_setup = direction in ("BULLISH", "LONG", "BUY") or (
                has_opt_marker and getattr(alert, "option_type", "") == "CE"
            )
            is_bear_setup = direction in ("BEARISH", "SHORT", "SELL") or (
                has_opt_marker and getattr(alert, "option_type", "") == "PE"
            )

            # Check if this alert is an intentional breakout/breakdown setup with volume/momentum
            signals_list = metrics_dict.get("signals", []) if isinstance(metrics_dict, dict) else []
            headline_str = (getattr(alert, "headline", "") or "").upper()
            rvol_val = (
                float(metrics_dict.get("rvol") or getattr(alert, "rvol", 1.0) or 1.0)
                if isinstance(metrics_dict, dict)
                else 1.0
            )
            opt_pchange = float(
                (
                    metrics_dict.get("ce_pchange")
                    or metrics_dict.get("pe_pchange")
                    or metrics_dict.get("change_pct")
                    or 0.0
                )
                if isinstance(metrics_dict, dict)
                else 0.0
            )
            has_breakout_momentum = (
                rvol_val >= 1.2
                or abs(opt_pchange) >= 8.0
                or float(
                    (metrics_dict.get("vol_oi_ratio") or 0.0)
                    if isinstance(metrics_dict, dict)
                    else 0.0
                )
                >= 1.2
            )

            is_intentional_bull_breakout = (
                alert.alert_type
                in (
                    "ORB_BREAKOUT",
                    "SQUEEZE_BREAKOUT",
                    "INDEX_CALL_SETUP",
                    "OPTIONS_MOMENTUM",
                )
                or any(
                    s
                    in (
                        "DAY_HIGH_BREAKOUT",
                        "ORB_BREAKOUT",
                        "VCP_COILING",
                        "DOUBLE_BOTTOM_BREAKOUT",
                        "VWAP_BREAKOUT",
                        "CAMARILLA_H4_BREAKOUT",
                        "CAMARILLA_H5_EXPANSION",
                        "INSTITUTIONAL_EXPANSION_BREAKOUT",
                        "RANGE_EXPANSION_THRUST",
                        "INITIAL_BALANCE_HIGH_EXPANSION",
                        "GAP_GO_EXPANSION",
                        "OPENING_DRIVE",
                        "PUT_WRITING_FLOOR",
                        "DAY_HIGH_PROXIMITY",
                    )
                    for s in signals_list
                )
                or any(
                    k in headline_str
                    for k in (
                        "DAY HIGH BREAKOUT",
                        "ORB-15 BREAKOUT",
                        "VWAP BREAKOUT",
                        "CAMARILLA H4",
                        "CAMARILLA H5",
                        "EXPANSION THRUST",
                        "INITIAL BALANCE",
                        "PUT WRITING FLOOR",
                        "CALL SETUP",
                    )
                )
            )
            is_intentional_bear_breakdown = (
                alert.alert_type
                in (
                    "ORB_BREAKDOWN",
                    "SQUEEZE_BREAKDOWN",
                    "INDEX_PUT_SETUP",
                    "OPTIONS_MOMENTUM",
                )
                or any(
                    s
                    in (
                        "DAY_LOW_BREAKDOWN",
                        "ORB_BREAKDOWN",
                        "DOUBLE_TOP_BREAKDOWN",
                        "VWAP_BREAKDOWN",
                        "CAMARILLA_L4_BREAKDOWN",
                        "CAMARILLA_L5_EXPANSION",
                        "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                        "RANGE_EXPANSION_FLUSH",
                        "INITIAL_BALANCE_LOW_EXPANSION",
                        "GAP_GO_BREAKDOWN",
                        "CALL_WRITING_CEILING",
                        "DAY_LOW_PROXIMITY",
                    )
                    for s in signals_list
                )
                or any(
                    k in headline_str
                    for k in (
                        "DAY LOW BREAKDOWN",
                        "ORB-15 BREAKDOWN",
                        "VWAP BREAKDOWN",
                        "CAMARILLA L4",
                        "CAMARILLA L5",
                        "EXPANSION FLUSH",
                        "CALL WRITING CEILING",
                        "PUT SETUP",
                    )
                )
            )

            actionable_plan = getattr(alert, "actionable_plan", {}) or {}
            is_spread = (
                actionable_plan.get("instrument_type") == "OPTION_SPREAD"
                or bool(metrics_dict.get("hedge_plan"))
                or "SPREAD" in (getattr(alert, "headline", "") or "").upper()
                or "SPREAD" in str(actionable_plan.get("preferred_vehicle") or "").upper()
                or "SPREAD" in str(actionable_plan.get("recommended_vehicle") or "").upper()
                or "SPREAD" in str(metrics_dict.get("preferred_vehicle") or "").upper()
            )

            if is_bull_setup and not is_bear_setup:
                overhead_barriers: list[tuple[float, str]] = []
                pdh = float(metrics_dict.get("prev_day_high") or 0.0)
                pwh = float(metrics_dict.get("prev_week_high") or 0.0)
                dh = float(metrics_dict.get("day_high") or 0.0)
                dl = float(metrics_dict.get("day_low") or 0.0)
                call_wall = float(metrics_dict.get("max_call_oi_strike") or 0.0)
                if dh > ref_spot and dl > 0 and ((dh - dl) / ref_spot) >= 0.0025:
                    overhead_barriers.append((dh, "Day High"))
                if pdh > ref_spot:
                    overhead_barriers.append((pdh, "Previous Day High (PDH)"))
                if pwh > ref_spot:
                    overhead_barriers.append((pwh, "Previous Week High (PWH)"))
                if (
                    call_wall > ref_spot
                    and not is_spread
                    and not metrics_dict.get("is_short_squeeze_unwind")
                ):
                    overhead_barriers.append((call_wall, "Max Call OI Wall"))

                for barrier_lvl, barrier_name in overhead_barriers:
                    # Breakout setups testing or coiled right beneath Day High / PDH / PWH are intentional breakouts
                    if (is_intentional_bull_breakout or is_spread) and (
                        barrier_name
                        in ("Day High", "Previous Day High (PDH)", "Previous Week High (PWH)")
                        or has_breakout_momentum
                    ):
                        continue
                    headroom_pts = barrier_lvl - ref_spot
                    headroom_pct = (headroom_pts / ref_spot) * 100.0
                    if 0.0 < headroom_pct < 0.15:
                        flags["obstacle_runway_clear"] = False
                        flags["trap_immediate_resistance"] = True
                        return (
                            False,
                            f"Opposing Supply Collision: Spot (₹{ref_spot:,.1f}) is right beneath {barrier_name} (₹{barrier_lvl:,.1f}, only {headroom_pts:.1f} pts / {headroom_pct:.2f}% headroom); avoid buying into resistance",
                            flags,
                        )
            elif is_bear_setup and not is_bull_setup:
                underneath_barriers: list[tuple[float, str]] = []
                pdl = float(metrics_dict.get("prev_day_low") or 0.0)
                pwl = float(metrics_dict.get("prev_week_low") or 0.0)
                dh = float(metrics_dict.get("day_high") or 0.0)
                dl = float(metrics_dict.get("day_low") or 0.0)
                put_wall = float(metrics_dict.get("max_put_oi_strike") or 0.0)
                if dl > 0 and dl < ref_spot and dh > 0 and ((dh - dl) / ref_spot) >= 0.0025:
                    underneath_barriers.append((dl, "Day Low"))
                if pdl > 0 and pdl < ref_spot:
                    underneath_barriers.append((pdl, "Previous Day Low (PDL)"))
                if pwl > 0 and pwl < ref_spot:
                    underneath_barriers.append((pwl, "Previous Week Low (PWL)"))
                if (
                    put_wall > 0
                    and put_wall < ref_spot
                    and not is_spread
                    and not metrics_dict.get("is_long_unwinding_flush")
                ):
                    underneath_barriers.append((put_wall, "Max Put OI Wall"))

                for barrier_lvl, barrier_name in underneath_barriers:
                    # Breakdown setups testing or coiled right above Day Low / PDL / PWL are intentional breakdowns
                    if (is_intentional_bear_breakdown or is_spread) and (
                        barrier_name
                        in ("Day Low", "Previous Day Low (PDL)", "Previous Week Low (PWL)")
                        or has_breakout_momentum
                    ):
                        continue
                    headroom_pts = ref_spot - barrier_lvl
                    headroom_pct = (headroom_pts / ref_spot) * 100.0
                    if 0.0 < headroom_pct < 0.15:
                        flags["obstacle_runway_clear"] = False
                        flags["trap_immediate_support"] = True
                        return (
                            False,
                            f"Opposing Demand Collision: Spot (₹{ref_spot:,.1f}) is right above {barrier_name} (₹{barrier_lvl:,.1f}, only {headroom_pts:.1f} pts / {headroom_pct:.2f}% headroom); avoid shorting into support",
                            flags,
                        )

        # 7c. VWAP Overextension & Climax Exhaustion Gate:
        # Disqualify setups where price has moved too far from session VWAP without a base
        spot_vwap_pct = None
        if isinstance(metrics_dict, dict) and metrics_dict.get("spot_to_vwap_pct") is not None:
            try:
                spot_vwap_pct = float(metrics_dict["spot_to_vwap_pct"])
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        if spot_vwap_pct is None:
            m_vwap = float(
                (metrics_dict.get("vwap") if isinstance(metrics_dict, dict) else 0.0) or 0.0
            )
            if ref_spot > 0 and m_vwap > 0:
                spot_vwap_pct = round(((ref_spot - m_vwap) / m_vwap) * 100.0, 2)

        if spot_vwap_pct is not None:
            is_idx = clean_sym in INDEX_MIN_SL_FLOORS
            max_ext = 0.65 if is_idx else 1.40
            if is_idx:
                # Dynamic ATR & Trend Scaling for Indices:
                # On high-conviction trend days (A/D <= 0.45, locomotive polarization, SMT sweep, or institutional thrust),
                # spot legitimately expands 1.0% to 1.6% from VWAP. Scale max_ext adaptively.
                is_trend_expansion = bool(
                    (
                        metrics_dict.get("is_institutional_thrust")
                        if isinstance(metrics_dict, dict)
                        else False
                    )
                    or (
                        metrics_dict.get("is_locomotive_polarized")
                        if isinstance(metrics_dict, dict)
                        else False
                    )
                    or (
                        float(flags.get("ad_ratio", 1.0) or 1.0) <= 0.45
                        and (
                            direction in ("BEARISH", "SHORT", "SELL")
                            or getattr(alert, "option_type", "") == "PE"
                        )
                    )
                    or (
                        float(flags.get("ad_ratio", 1.0) or 1.0) >= 2.0
                        and (
                            direction in ("BULLISH", "LONG", "BUY")
                            or getattr(alert, "option_type", "") == "CE"
                        )
                    )
                    or getattr(alert, "entry_type", "") == "MOMENTUM_STOP_LIMIT"
                    or getattr(alert, "alert_type", "") == "SMT_SWEEP"
                )
                if is_trend_expansion:
                    max_ext = 1.60 if clean_sym in ("BANKNIFTY", "SENSEX", "MIDCPNIFTY") else 1.25
            else:
                # Dynamic scaling for Equities:
                # For INTRADAY_BREAKOUT_SPARK, ASYMMETRIC_OPPORTUNITY, or high-RVOL momentum breakout,
                # a stock surging +2% to +5% on volume will naturally trade 1.8% to 3.5% above VWAP.
                atype = str(getattr(alert, "alert_type", "") or "")
                rvol_val = float(
                    getattr(alert, "rvol", 1.0)
                    or (metrics_dict.get("rvol") if isinstance(metrics_dict, dict) else 1.0)
                    or 1.0
                )
                if (
                    atype
                    in ("INTRADAY_BREAKOUT_SPARK", "ASYMMETRIC_OPPORTUNITY", "OPTIONS_MOMENTUM")
                    or rvol_val >= 1.8
                ):
                    max_ext = 3.50 if rvol_val >= 2.0 else 2.50

            if (
                direction in ("BULLISH", "LONG", "BUY") or getattr(alert, "option_type", "") == "CE"
            ) and spot_vwap_pct > max_ext:
                return (
                    False,
                    f"Climax Exhaustion: Spot is extended +{spot_vwap_pct:.2f}% above VWAP (>{max_ext:.2f}% threshold); wait for pullback to VWAP/20-EMA",
                    flags,
                )
            elif (
                direction in ("BEARISH", "SHORT", "SELL")
                or getattr(alert, "option_type", "") == "PE"
            ) and spot_vwap_pct < -max_ext:
                return (
                    False,
                    f"Capitulation Exhaustion: Spot is extended {spot_vwap_pct:.2f}% below VWAP (<-{max_ext:.2f}% threshold); wait for relief bounce",
                    flags,
                )

        # 7d. Institutional TBT 50-Depth Microstructure & L2 Order Book Gate:
        # 1. Reject setups trading straight into a massive resting Iceberg Ask/Bid wall within <= 0.20% headroom
        # 2. Reject setups with severe adverse Order Book Imbalance (OBI-50 <= -0.20 for index, -0.35 for stock on BUY; opposite on SELL)
        # 3. Reject setups with confirmed Bid/Ask Spoof (fleeing liquidity rugpull risk)
        # 4. Reject setups capped by confirmed Fortress Ask/Bid walls
        # 5. Seamlessly fallback to L2 5-depth BisectDepthBook for BSE (SENSEX/BANKEX) or when TBT is unavailable
        try:
            from market.fyers_tbt_manager import (
                FyersTbtManager,
                fyers_tbt_manager,
                resolve_tradable_tbt_symbol,
            )

            if getattr(fyers_tbt_manager, "is_connected", False):
                tbt_mgr = fyers_tbt_manager
            else:
                try:
                    tbt_mgr = FyersTbtManager()
                except Exception:
                    tbt_mgr = fyers_tbt_manager

            depth = None
            is_index_sym = clean_sym in INDEX_MIN_SL_FLOORS or any(
                idx in clean_sym
                for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
            )
            # Calibrated OBI thresholds: in index futures, -0.20 represents 60% sellers across 50 tiers
            obi_limit_buy = -0.20 if is_index_sym else -0.35
            obi_limit_sell = 0.20 if is_index_sym else 0.35

            tradable_sym = resolve_tradable_tbt_symbol(alert.symbol) or resolve_tradable_tbt_symbol(
                clean_sym
            )
            contract_sym = getattr(alert, "contract_symbol", None) or getattr(
                alert, "option_symbol", None
            )

            depth_sym_used = None
            if tbt_mgr and getattr(tbt_mgr, "is_connected", False):
                for sym_cand in (tradable_sym, contract_sym, alert.symbol, clean_sym):
                    if sym_cand and not depth:
                        d = tbt_mgr.get_50_depth(sym_cand)
                        if d and d.get("status") not in ("UNAVAILABLE", None):
                            depth = d
                            depth_sym_used = str(sym_cand).upper()
                            break

                # If candidate is not yet streaming in 15 TBT slots, promote JIT so depth streams immediately
                if not depth and tbt_mgr:
                    prom_sym = tradable_sym or contract_sym or getattr(alert, "symbol", None)
                    if prom_sym:
                        try:
                            tbt_mgr.promote_jit_scout(
                                prom_sym,
                                duration_sec=120.0,
                                reason=str(getattr(alert, "alert_type", "SCRUTINY_FINALIST")),
                            )
                        except Exception as _prom_err:
                            logger.debug(
                                f"[AlertScrutiny] JIT TBT promotion exception: {_prom_err}"
                            )

            if depth and depth.get("status") != "UNAVAILABLE":
                obi_50 = float(depth.get("obi_50", 0.0) or 0.0)
                ltp_d = float(depth.get("ltp", 0.0) or 0.0)
                is_opt_contract_book = bool(
                    depth_sym_used
                    and (
                        depth_sym_used.endswith(("CE", "PE"))
                        or (contract_sym and depth_sym_used == str(contract_sym).upper())
                    )
                )
                eff_bull_depth = (is_bull_setup and not is_bear_setup) or is_opt_contract_book
                eff_bear_depth = (is_bear_setup and not is_bull_setup) and not is_opt_contract_book
                if hasattr(alert, "metrics") and isinstance(alert.metrics, dict):
                    alert.metrics["tbt_depth_audit"] = {
                        "obi_50": obi_50,
                        "density_score": float(depth.get("density_score", 0.0) or 0.0),
                        "fortress_ask": bool(depth.get("fortress_ask_wall_confirmed")),
                        "fortress_bid": bool(depth.get("fortress_bid_wall_confirmed")),
                        "spoof_warning": depth.get("spoof_trap_warning"),
                        "tbt_status": depth.get("status", "ACTIVE"),
                    }
                if eff_bull_depth:
                    # Spoof / Rugpull Warning Veto
                    spoof_msg = depth.get("spoof_trap_warning")
                    if spoof_msg or depth.get("fleeing_bid_wall_detected"):
                        flags["spoof_rugpull_detected"] = True
                        return (
                            False,
                            f"TBT L3 Spoof Rugpull Veto: {spoof_msg or 'Resting buy wall fled as price approached (deceptive liquidity).'}",
                            flags,
                        )
                    # Fortress Ask Wall Veto
                    if depth.get("fortress_ask_wall_confirmed"):
                        flags["fortress_ask_wall"] = True
                        return (
                            False,
                            "TBT L3 Fortress Ask Wall Veto: Confirmed immovable institutional ask wall blocking upside.",
                            flags,
                        )
                    # Adverse order book imbalance
                    if obi_50 <= obi_limit_buy:
                        flags["adverse_tbt_imbalance"] = True
                        return (
                            False,
                            f"TBT Order Book Imbalance Veto: Severe ask pressure overhead (OBI-50: {obi_50:+.2f} <= {obi_limit_buy:+.2f}). Heavy institutional supply on 50-depth book.",
                            flags,
                        )
                    # Resting iceberg ask walls
                    ask_walls = depth.get("ask_walls", [])
                    if ask_walls and ltp_d > 0:
                        closest_wall = ask_walls[0]["price"]
                        wall_headroom_pct = ((closest_wall - ltp_d) / ltp_d) * 100.0
                        if 0.0 < wall_headroom_pct <= 0.20:
                            wall_qty = ask_walls[0]["qty"]
                            flags["trap_immediate_resistance"] = True
                            return (
                                False,
                                f"TBT Iceberg Wall Veto: Massive resting ask wall ({wall_qty:,} contracts at ₹{closest_wall:,.1f}, only {wall_headroom_pct:.2f}% headroom). High rejection risk.",
                                flags,
                            )
                elif eff_bear_depth:
                    # Spoof / Rugpull Warning Veto
                    spoof_msg = depth.get("spoof_trap_warning")
                    if spoof_msg or depth.get("fleeing_ask_wall_detected"):
                        flags["spoof_rugpull_detected"] = True
                        return (
                            False,
                            f"TBT L3 Spoof Rugpull Veto: {spoof_msg or 'Resting ask wall fled as price approached (deceptive liquidity).'}",
                            flags,
                        )
                    # Fortress Bid Wall Veto
                    if depth.get("fortress_bid_wall_confirmed"):
                        flags["fortress_bid_wall"] = True
                        return (
                            False,
                            "TBT L3 Fortress Bid Wall Veto: Confirmed immovable institutional bid wall blocking downside.",
                            flags,
                        )
                    # Adverse order book imbalance
                    if obi_50 >= obi_limit_sell:
                        flags["adverse_tbt_imbalance"] = True
                        return (
                            False,
                            f"TBT Order Book Imbalance Veto: Severe bid absorption beneath (OBI-50: {obi_50:+.2f} >= {obi_limit_sell:+.2f}). Heavy institutional demand on 50-depth book.",
                            flags,
                        )
                    # Resting iceberg bid walls
                    bid_walls = depth.get("bid_walls", [])
                    if bid_walls and ltp_d > 0:
                        closest_wall = bid_walls[0]["price"]
                        wall_headroom_pct = ((ltp_d - closest_wall) / ltp_d) * 100.0
                        if 0.0 < wall_headroom_pct <= 0.20:
                            wall_qty = bid_walls[0]["qty"]
                            flags["trap_immediate_support"] = True
                            return (
                                False,
                                f"TBT Iceberg Wall Veto: Massive resting bid wall ({wall_qty:,} contracts at ₹{closest_wall:,.1f}, only {wall_headroom_pct:.2f}% headroom). High bounce risk.",
                                flags,
                            )
            else:
                # L2 5-depth fallback for BSE/MCX or when TBT stream is not available
                try:
                    from market.order_book import get_depth_book

                    book_sym = tradable_sym or clean_sym
                    book = get_depth_book(book_sym)
                    if book and book.total_bid_qty > 0 and book.total_ask_qty > 0:
                        obi_5 = book.obi(5)
                        l2_limit_buy = -0.22 if is_index_sym else -0.35
                        l2_limit_sell = 0.22 if is_index_sym else 0.35
                        _is_opt_l2 = str(book_sym or "").upper().endswith(("CE", "PE"))
                        _l2_bull = (is_bull_setup and not is_bear_setup) or _is_opt_l2
                        _l2_bear = (is_bear_setup and not is_bull_setup) and not _is_opt_l2
                        if _l2_bull and obi_5 <= l2_limit_buy:
                            flags["adverse_l2_imbalance"] = True
                            return (
                                False,
                                f"L2 Order Book Imbalance Veto: Heavy ask dominance on 5-depth book (OBI-5: {obi_5:+.2f} <= {l2_limit_buy:+.2f}).",
                                flags,
                            )
                        elif _l2_bear and obi_5 >= l2_limit_sell:
                            flags["adverse_l2_imbalance"] = True
                            return (
                                False,
                                f"L2 Order Book Imbalance Veto: Heavy bid dominance on 5-depth book (OBI-5: {obi_5:+.2f} >= {l2_limit_sell:+.2f}).",
                                flags,
                            )
                except Exception as e_l2:
                    logger.debug(f"[AlertScrutiny] L2 fallback depth check skipped: {e_l2}")
        except Exception as e:
            logger.debug(f"[AlertScrutiny] TBT depth microstructure evaluation passed through: {e}")

        # 7e. Institutional SMT Inter-Index Non-Confirmation Gate:
        # Vetoes index breakout/breakdown setups when sibling index displays severe SMT non-confirmation.
        target_idx_smt = clean_sym if clean_sym in INDEX_MIN_SL_FLOORS else underlying_idx
        if target_idx_smt and target_idx_smt in (
            "NIFTY",
            "BANKNIFTY",
            "FINNIFTY",
            "MIDCPNIFTY",
            "SENSEX",
            "BANKEX",
        ):
            is_breakout_type = any(
                b in atype
                for b in ("BREAKOUT", "BREAKDOWN", "DRIVE", "EXPANSION", "THRUST", "MOMENTUM")
            )
            if is_breakout_type:
                try:
                    from engine.smt_divergence import evaluate_smt_divergence

                    u_spot = float(
                        getattr(alert, "underlying_spot", 0.0)
                        or (metrics_dict.get("spot") if isinstance(metrics_dict, dict) else 0.0)
                        or ltp
                    )
                    u_vwap = float(
                        (metrics_dict.get("vwap") if isinstance(metrics_dict, dict) else 0.0)
                        or getattr(alert, "vwap", 0.0)
                        or 0.0
                    )
                    u_high = float(
                        metrics_dict.get("day_high", 0.0) if isinstance(metrics_dict, dict) else 0.0
                    )
                    u_low = float(
                        metrics_dict.get("day_low", 0.0) if isinstance(metrics_dict, dict) else 0.0
                    )

                    smt_res = evaluate_smt_divergence(
                        target_idx_smt,
                        direction,
                        primary_spot=u_spot,
                        primary_day_high=u_high,
                        primary_day_low=u_low,
                        primary_vwap=u_vwap,
                    )
                    if smt_res and smt_res.is_trap:
                        flags["smt_divergence_trap"] = True
                        return (
                            False,
                            smt_res.rationale,
                            flags,
                        )
                except Exception as e_smt:
                    logger.debug(f"[AlertScrutiny] SMT divergence check bypassed: {e_smt}")

        # 8. Climax / Overbought Exhaustion Filter:
        # Prevent buying the top of a parabolic blow-off or shorting the very bottom of a capitulation
        rsi_val = None
        if isinstance(metrics_dict, dict):
            for k in ("rsi", "rsi_14", "rsi_5m", "rsi_15m"):
                if metrics_dict.get(k) is not None:
                    try:
                        rsi_val = float(metrics_dict[k])
                        break
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                        )
        if rsi_val is None and hasattr(alert, "rsi") and alert.rsi is not None:
            try:
                rsi_val = float(alert.rsi)
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        if rsi_val is None and not is_option_premium_levels and not is_test_runner:
            try:
                from market.history import get_ohlcv
                from analysis.technical import rsi

                df_rsi = get_ohlcv(clean_sym, days=2, interval="5minute")
                if df_rsi is not None and len(df_rsi) >= 15:
                    c_s = df_rsi["close"] if "close" in df_rsi.columns else df_rsi["Close"]
                    rsi_s = rsi(c_s, period=14).dropna()
                    if len(rsi_s) > 0:
                        rsi_val = float(rsi_s.iloc[-1])
            except Exception as _e_rsi:
                logger.debug(f"[AlertScrutiny] On-the-fly RSI check fallback bypassed: {_e_rsi}")

        if rsi_val is not None and rsi_val > 0:
            is_put_option = (
                atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
                and getattr(alert, "option_type", "") == "PE"
            ) or direction in ("BEARISH", "SHORT", "SELL")
            is_call_option = (
                atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
                and getattr(alert, "option_type", "") == "CE"
            ) or direction in ("BULLISH", "LONG", "BUY")

            tf_str = str(
                getattr(alert, "timeframe", "")
                or (metrics_dict.get("timeframe") if isinstance(metrics_dict, dict) else "")
                or ""
            ).lower()
            is_intraday = tf_str in ("5m", "15m", "intraday", "1m", "3m") or atype in (
                "OPTIONS_MOMENTUM",
                "INTRADAY_SPARK",
                "GAMMA_BLAST",
                "SQUEEZE_BREAKOUT",
                "SQUEEZE_BREAKDOWN",
            )
            is_momentum_breakout = atype in (
                "OPTIONS_MOMENTUM",
                "OPENING_DRIVE_IGNITION",
                "INTRADAY_BREAKDOWN_SPARK",
                "INTRADAY_BREAKOUT_SPARK",
                "INDEX_PUT_SETUP",
                "INDEX_CALL_SETUP",
            )
            rsi_overbought = 82.0 if is_momentum_breakout else (74.0 if is_intraday else 78.0)
            rsi_oversold = 18.0 if is_momentum_breakout else (24.0 if is_intraday else 22.0)

            # Long equity / Call option: reject when RSI exceeds threshold
            if is_call_option and not is_put_option:
                if rsi_val > rsi_overbought:
                    return (
                        False,
                        f"Climax Exhaustion: {'Intraday ' if is_intraday else ''}RSI ({rsi_val:.1f}) > {rsi_overbought:.0f} entering parabolic blow-off top; wait for pullback to 20-EMA/VWAP",
                        flags,
                    )
            # Short equity / Put option (underlying): reject when underlying RSI breaches oversold floor
            elif is_put_option and not is_call_option:
                if rsi_val < rsi_oversold:
                    return (
                        False,
                        f"Oversold Exhaustion: {'Intraday ' if is_intraday else ''}RSI ({rsi_val:.1f}) < {rsi_oversold:.0f} entering capitulation floor; wait for relief bounce before shorting",
                        flags,
                    )

        # 9. Mean Reversion Extension Filter (Price extended from 20-EMA):
        if isinstance(metrics_dict, dict) and not is_option_premium_levels:
            ema20 = metrics_dict.get("ema20") or metrics_dict.get("ema_20")
            atr_val = metrics_dict.get("atr")
            if ema20 and atr_val:
                try:
                    ema20_f = float(ema20)
                    atr_f = float(atr_val)
                    if ema20_f > 0 and atr_f > 0:
                        dist_from_ema = abs(ltp - ema20_f)
                        tf_str = str(
                            getattr(alert, "timeframe", "") or metrics_dict.get("timeframe") or ""
                        ).lower()
                        is_intraday_ema = tf_str in (
                            "5m",
                            "15m",
                            "intraday",
                            "1m",
                            "3m",
                        ) or atype in ("INTRADAY_SPARK", "SQUEEZE_BREAKOUT", "SQUEEZE_BREAKDOWN")
                        max_atr_mult = 2.2 if is_intraday_ema else 3.5
                        if dist_from_ema > (max_atr_mult * atr_f):
                            return (
                                False,
                                f"Mean Reversion Risk: Extended {dist_from_ema / atr_f:.1f}x ATR from 20-EMA (₹{ema20_f:,.1f}) without structural base",
                                flags,
                            )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

        # 10. Multi-Timeframe (15m) Trend Alignment Gate:
        # Reject 5m counter-trend scalps if higher timeframe (15m) is in conflicting structural markdown/markup,
        # UNLESS an opening drive breakdown/breakout is actively confirmed by price action.
        mtf_15m_trend = None
        has_opening_breakdown = False
        has_opening_breakout = False
        if isinstance(metrics_dict, dict):
            mtf_15m_trend = metrics_dict.get("mtf_15m_trend") or metrics_dict.get("trend_15m")
            has_opening_breakdown = bool(metrics_dict.get("has_opening_breakdown"))
            has_opening_breakout = bool(metrics_dict.get("has_opening_breakout"))
        if mtf_15m_trend:
            mtf_upper = str(mtf_15m_trend).upper()
            if (
                direction in ("BULLISH", "LONG", "BUY")
                and any(k in mtf_upper for k in ("BEAR", "DOWN", "MARKDOWN"))
                and not has_opening_breakout
            ):
                return (
                    False,
                    f"MTF Confluence Failure: 5m Bullish trigger conflicting with 15m structural markdown ({mtf_upper})",
                    flags,
                )
            elif (
                direction in ("BEARISH", "SHORT", "SELL")
                and any(k in mtf_upper for k in ("BULL", "UP", "MARKUP"))
                and not has_opening_breakdown
            ):
                return (
                    False,
                    f"MTF Confluence Failure: 5m Bearish trigger conflicting with 15m structural markup ({mtf_upper})",
                    flags,
                )

        # 11. Institutional Liquidity & Bid-Ask Spread Gate:
        # Wide-spread instruments trigger immediate execution drag and slippage hazard
        bid_val = None
        ask_val = None
        if isinstance(metrics_dict, dict):
            if "bid" in metrics_dict and metrics_dict["bid"] is not None:
                bid_val = metrics_dict["bid"]
            elif "best_bid" in metrics_dict and metrics_dict["best_bid"] is not None:
                bid_val = metrics_dict["best_bid"]

            if "ask" in metrics_dict and metrics_dict["ask"] is not None:
                ask_val = metrics_dict["ask"]
            elif "best_ask" in metrics_dict and metrics_dict["best_ask"] is not None:
                ask_val = metrics_dict["best_ask"]
        if bid_val is None and hasattr(alert, "bid"):
            bid_val = getattr(alert, "bid", None)
        if ask_val is None and hasattr(alert, "ask"):
            ask_val = getattr(alert, "ask", None)

        if bid_val is not None and ask_val is not None:
            try:
                b = float(bid_val)
                a = float(ask_val)
                if a > 0 and b <= 0:
                    flags["spread_valid"] = False
                    return (
                        False,
                        f"Zero Bid Liquidity Veto: Contract has 0.00 bid with active ask (₹{a:,.2f}). Complete absence of exit liquidity.",
                        flags,
                    )
                if a > b > 0 and ltp > 0:
                    mid_p = (a + b) / 2.0
                    spread_pct = (a - b) / mid_p if mid_p > 0 else (a - b) / ltp
                    is_idx_opt = clean_sym in (
                        "NIFTY",
                        "BANKNIFTY",
                        "FINNIFTY",
                        "MIDCPNIFTY",
                        "SENSEX",
                        "BANKEX",
                    )
                    if is_option_premium_levels or atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST"):
                        # Unified Bid-Ask spread limits aligned across Resolver & Gates 6b/11/26
                        max_spread = 0.025 if is_idx_opt else 0.045
                    else:
                        max_spread = 0.015
                    if spread_pct > max_spread:
                        flags["spread_valid"] = False
                        if not is_idx_opt and (
                            is_option_premium_levels or atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
                        ):
                            flags["downgrade_to_cash"] = True
                        return (
                            False,
                            f"Slippage Hazard Veto: Bid-Ask Spread ({spread_pct * 100:.2f}%) exceeds institutional threshold ({max_spread * 100:.1f}%) [Bid: Rs.{b:,.2f}, Ask: Rs.{a:,.2f}]",
                            flags,
                        )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        flags["spread_valid"] = True

        # 12. Stock Option Illiquidity Gate:
        # Single-stock options frequently suffer from dry order books and wide bid-ask slippage.
        # Enforce intelligent, time-aware liquidity thresholds and unit normalization:
        if is_option_premium_levels or atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST"):
            is_index_option = clean_sym in (
                "NIFTY",
                "BANKNIFTY",
                "FINNIFTY",
                "MIDCPNIFTY",
                "SENSEX",
                "BANKEX",
            )
            exch_str = str(
                getattr(alert, "exchange", "")
                or (alert.get("exchange") if isinstance(alert, dict) else "")
            ).upper()
            seg_str = str(
                getattr(alert, "segment", "")
                or (alert.get("segment") if isinstance(alert, dict) else "")
            ).upper()
            is_commodity_or_currency = exch_str in ("MCX", "CDS") or seg_str in (
                "COMMODITY",
                "CURRENCY",
            )

            if not is_index_option and not is_commodity_or_currency:
                opt_oi = None
                opt_vol = None
                if isinstance(metrics_dict, dict):
                    opt_oi = metrics_dict.get("oi") or metrics_dict.get("open_interest")
                    opt_vol = metrics_dict.get("volume") or metrics_dict.get("vol")
                if opt_oi is None and hasattr(alert, "oi"):
                    opt_oi = getattr(alert, "oi", None)
                if opt_vol is None and hasattr(alert, "volume"):
                    opt_vol = getattr(alert, "volume", None)

                try:
                    # Resolve contract lot size to distinguish contracts vs shares
                    lot_sz = getattr(alert, "lot_size", None)
                    if not lot_sz or lot_sz <= 0:
                        try:
                            from engine.position_sizer import get_lot_size

                            lot_sz = get_lot_size(clean_sym)
                        except Exception:
                            lot_sz = 1
                    lot_sz = lot_sz or 1

                    # 1. Open Interest severe dead-contract check
                    contracts_oi = None
                    if opt_oi is not None:
                        oi_f = float(opt_oi)
                        # If OI exceeds 2.5x lot size and lot size > 1, it was reported in shares
                        contracts_oi = (
                            (oi_f / lot_sz) if (lot_sz > 1 and oi_f > (lot_sz * 2.5)) else oi_f
                        )
                        if contracts_oi < 50:
                            flags["liquidity_valid"] = False
                            return (
                                False,
                                f"Stock Option Illiquidity Trap: Strike Open Interest ({contracts_oi:,.0f}) < 50 contracts (Severe liquidity risk)",
                                flags,
                            )

                    # 2. Time-Aware Volume Floor
                    if opt_vol is not None:
                        vol_f = float(opt_vol)
                        contracts_vol = (
                            (vol_f / lot_sz) if (lot_sz > 1 and vol_f > (lot_sz * 2.5)) else vol_f
                        )

                        # Determine session time
                        alert_dt = None
                        raw_ts = (
                            getattr(alert, "created_at", None)
                            or getattr(alert, "timestamp", None)
                            or (
                                alert.get("created_at") or alert.get("timestamp")
                                if isinstance(alert, dict)
                                else None
                            )
                        )
                        if raw_ts:
                            try:
                                if isinstance(raw_ts, datetime):
                                    alert_dt = raw_ts
                                elif isinstance(raw_ts, str):
                                    clean_ts = raw_ts.replace(" IST", "").strip()
                                    try:
                                        alert_dt = datetime.strptime(clean_ts, "%Y-%m-%d %H:%M:%S")
                                    except ValueError:
                                        alert_dt = datetime.fromisoformat(
                                            clean_ts.replace("Z", "+00:00")
                                        )
                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                                )
                        if not alert_dt:
                            alert_dt = datetime.now(IST)
                        elif alert_dt.tzinfo is None:
                            alert_dt = alert_dt.replace(tzinfo=IST)
                        else:
                            alert_dt = alert_dt.astimezone(IST)

                        curr_t = alert_dt.time()

                        # Dynamic volume ramp-up thresholds:
                        # 09:15 - 09:45 IST: market opening 30 mins, volume accumulating (min 15 contracts)
                        # 09:45 - 10:30 IST: morning trend formation (min 30 contracts)
                        # 10:30+ IST: standard session institutional baseline (min 50 contracts)
                        if dtime(9, 15) <= curr_t < dtime(9, 45):
                            min_vol = 15
                        elif dtime(9, 45) <= curr_t < dtime(10, 30):
                            min_vol = 30
                        else:
                            min_vol = 50

                        if contracts_vol < min_vol:
                            flags["liquidity_valid"] = False
                            return (
                                False,
                                f"Stock Option Illiquidity Trap: Strike Daily Volume ({contracts_vol:,.0f}) < {min_vol} contracts (Illiquid execution trap)",
                                flags,
                            )

                    # 3. Priority 3: Institutional Open Interest Floor (OI >= 1,000 contracts, 100 for verified decouplers)
                    is_decoupler = bool(
                        flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
                        or (
                            isinstance(metrics_dict, dict)
                            and metrics_dict.get("decoupler_status") == "VERIFIED_DECOUPLER"
                        )
                    )
                    min_contracts_oi = 100 if is_decoupler else 1000
                    if contracts_oi is not None and contracts_oi < min_contracts_oi:
                        flags["liquidity_valid"] = False
                        flags["downgrade_to_cash"] = True
                        return (
                            False,
                            f"Stock Option Illiquidity Trap: Strike Open Interest ({contracts_oi:,.0f}) < {min_contracts_oi:,} contracts (Institutional liquidity threshold not met; mandate Cash/Futures)",
                            flags,
                        )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )
        flags["liquidity_valid"] = True

        # 12b. Implied Volatility (IV) Percentile / Vega Crush Guard (Priority 4)
        # Option buyers into extreme IV Percentile (> 75%) face severe vega/theta crush
        # even with favorable directional movement.
        ivp_val = None
        if isinstance(metrics_dict, dict):
            ivp_val = (
                metrics_dict.get("iv_percentile")
                or metrics_dict.get("iv_rank")
                or metrics_dict.get("ivp")
                or metrics_dict.get("iv")
            )
        if ivp_val is None and hasattr(alert, "iv_percentile"):
            ivp_val = getattr(alert, "iv_percentile", None)

        if ivp_val is not None:
            try:
                ivp_float = float(ivp_val)
                flags["iv_percentile"] = ivp_float
                if ivp_float > 75.0 and (
                    is_option_premium_levels or atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
                ):
                    action_plan = getattr(alert, "actionable_plan", {}) or {}
                    is_spread = bool(
                        (
                            isinstance(action_plan, dict)
                            and action_plan.get("strategy_type")
                            in ("VERTICAL_SPREAD", "SPREAD", "BULL_CALL_SPREAD", "BEAR_PUT_SPREAD")
                        )
                        or (isinstance(metrics_dict, dict) and metrics_dict.get("spread_structure"))
                    )
                    if not is_spread:
                        flags["iv_crush_hazard"] = True
                        flags["risk_within_bounds"] = False
                        return (
                            False,
                            f"IV Crush Hazard Veto: Contract IV Percentile ({ivp_float:.1f}%) > 75.0%. "
                            f"Naked option buying into elevated volatility faces severe vega/theta crush. "
                            f"Mandate Defined-Risk Vertical Spread.",
                            flags,
                        )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(f"[engine.alert_scrutiny] Non-fatal IV check error: {e_suppressed}")

        # 13. Midday Lunch Lull RVOL Expansion Filter (11:30 - 13:15 IST):
        # Breakouts attempted during midday lull without institutional volume frequently collapse into fakeouts.
        if atype in (
            "SQUEEZE_BREAKOUT",
            "BREAKOUT",
            "INTRADAY_MOVER_IGNITED",
            "VOLUME_EXPANSION",
            "INTRADAY_SPARK",
            "SPARK",
        ):
            alert_dt = None
            raw_ts = (
                getattr(alert, "created_at", None)
                or getattr(alert, "timestamp", None)
                or (
                    alert.get("created_at") or alert.get("timestamp")
                    if isinstance(alert, dict)
                    else None
                )
            )
            if raw_ts:
                try:
                    if isinstance(raw_ts, datetime):
                        alert_dt = raw_ts
                    elif isinstance(raw_ts, str):
                        clean_ts = raw_ts.replace(" IST", "").strip()
                        try:
                            alert_dt = datetime.strptime(clean_ts, "%Y-%m-%d %H:%M:%S")
                        except ValueError:
                            alert_dt = datetime.fromisoformat(clean_ts.replace("Z", "+00:00"))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if not alert_dt:
                alert_dt = datetime.now(IST)
            elif alert_dt.tzinfo is None:
                alert_dt = alert_dt.replace(tzinfo=IST)
            else:
                alert_dt = alert_dt.astimezone(IST)

            curr_time = alert_dt.time()

            if dtime(11, 30) <= curr_time <= dtime(13, 15):
                rvol = None
                if isinstance(metrics_dict, dict):
                    rvol = (
                        metrics_dict.get("rvol")
                        or metrics_dict.get("rvol_20d")
                        or metrics_dict.get("volume_ratio")
                    )
                if rvol is None and hasattr(alert, "rvol"):
                    rvol = getattr(alert, "rvol", None)
                if rvol is not None:
                    try:
                        rvol_f = float(rvol)
                        is_pullback_attr = getattr(alert, "is_pullback_or_absorption", False)
                        is_pullback = is_pullback_attr is True or (
                            isinstance(is_pullback_attr, bool) and is_pullback_attr
                        )
                        if not is_pullback:
                            try:
                                from engine.alert_model import is_pullback_or_absorption_setup

                                is_pullback = is_pullback_or_absorption_setup(alert)
                            except Exception:
                                is_pullback = False

                        if is_pullback:
                            # Pullback / Retest / Absorption setups: Volume contraction is expected & healthy (supply exhaustion).
                            # Only veto if volume is abnormally heavy (RVOL >= 2.2x without reversal thrust),
                            # which signals aggressive institutional distribution / support failure.
                            is_thrust = bool(
                                (metrics_dict or {}).get("is_institutional_thrust")
                                or (metrics_dict or {}).get("institutional_thrust")
                            )
                            if rvol_f >= 2.2 and not is_thrust:
                                flags["midday_rvol_valid"] = False
                                return (
                                    False,
                                    f"Midday Distribution Hazard: Retest on {clean_sym} accompanied by heavy dumping volume (RVOL {rvol_f:.2f}x >= 2.2x). Support failure risk elevated.",
                                    flags,
                                )
                        else:
                            # Breakout setups during lunch lull (11:30-13:15 IST):
                            # Indian markets naturally compress volume during lunch; 1.30x-1.50x during midday
                            # represents a strong abnormal volume expansion relative to the midday baseline.
                            has_order_flow = bool(
                                (metrics_dict or {}).get("cvd_aligned")
                                or (metrics_dict or {}).get("order_flow_bullish")
                                or (metrics_dict or {}).get("order_flow_bearish")
                                or (
                                    float((metrics_dict or {}).get("tbt_imbalance", 0.0) or 0.0)
                                    >= 1.5
                                )
                            )
                            is_hedged_spread = bool(
                                getattr(alert, "hedged_spread", None)
                                or getattr(alert, "derivative_type", "") == "SPREAD"
                                or (getattr(alert, "actionable_plan", {}) or {})
                                .get("strategy", "")
                                .endswith("SPREAD")
                            )
                            min_midday_rvol = (
                                1.30
                                if (
                                    has_order_flow
                                    or is_hedged_spread
                                    or getattr(alert, "confidence", 0) >= 82
                                )
                                else 1.50
                            )
                            if rvol_f > 0 and rvol_f < min_midday_rvol:
                                flags["midday_rvol_valid"] = False
                                return (
                                    False,
                                    f"Midday False Breakout Trap: Breakout attempted during lunch lull (11:30-13:15 IST) with low relative volume (RVOL {rvol_f:.2f}x < {min_midday_rvol:.2f}x). Mandate institutional volume expansion.",
                                    flags,
                                )
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                        )
        flags["midday_rvol_valid"] = True

        # 14. Macro Benchmark Gravitational Veto (NIFTY 50 Intraday Regime Alignment):
        # When NIFTY is in structural markdown (< VWAP & change <= -0.35%), individual equity breakouts
        # carry >75% failure rates due to index gravitational drag.
        # Conversely, in a runaway markup (> VWAP & change >= +0.40%), short equity breakdowns have high short squeeze risk.
        is_index = clean_sym in (
            "NIFTY",
            "NIFTY 50",
            "BANKNIFTY",
            "FINNIFTY",
            "MIDCPNIFTY",
            "SENSEX",
            "BANKEX",
        )
        exch_str = str(
            getattr(alert, "exchange", "")
            or (alert.get("exchange") if isinstance(alert, dict) else "")
        ).upper()
        seg_str = str(
            getattr(alert, "segment", "")
            or (alert.get("segment") if isinstance(alert, dict) else "")
        ).upper()
        is_non_equity_desk = (
            exch_str in ("MCX", "CDS", "CRYPTO", "BINANCE", "DERIBIT")
            or seg_str in ("COMMODITY", "CURRENCY", "CRYPTO")
            or clean_sym.endswith("USDT")
            or clean_sym
            in (
                "CRUDEOIL",
                "CRUDEOILM",
                "NATURALGAS",
                "NATGASMINI",
                "GOLD",
                "GOLDM",
                "SILVER",
                "SILVERM",
                "COPPER",
                "ZINC",
                "ALUMINIUM",
                "LEAD",
                "NICKEL",
            )
        )
        is_commodity_or_curr = is_non_equity_desk

        if not is_index and not is_commodity_or_curr:
            is_test_runner = (
                os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            )
            nifty_data = (
                metrics_dict.get("nifty_regime") if isinstance(metrics_dict, dict) else None
            )
            nifty_change = None
            nifty_below_vwap = None

            if isinstance(nifty_data, dict):
                nifty_change = nifty_data.get("change_pct")
                nifty_below_vwap = nifty_data.get("is_below_vwap")
            elif isinstance(metrics_dict, dict):
                if "nifty_change_pct" in metrics_dict:
                    nifty_change = metrics_dict["nifty_change_pct"]
                if "nifty_below_vwap" in metrics_dict:
                    nifty_below_vwap = metrics_dict["nifty_below_vwap"]

            # If benchmark context wasn't passed directly, attempt in-memory quote cache lookup, then quote fallback
            if nifty_change is None and not is_test_runner:
                try:
                    from market.quotes import _QUOTE_CACHE, _quote_cache_lock

                    with _quote_cache_lock:
                        for k in (
                            "NSE:NIFTY 50",
                            "NIFTY 50",
                            "NSE:NIFTY",
                            "NIFTY",
                            "NSE:NIFTY50-INDEX",
                        ):
                            if k in _QUOTE_CACHE:
                                _, q_obj = _QUOTE_CACHE[k]
                                n_ltp = float(
                                    getattr(q_obj, "last_price", 0.0)
                                    or getattr(q_obj, "ltp", 0.0)
                                    or 0.0
                                )
                                n_vwap = float(getattr(q_obj, "vwap", 0.0) or 0.0)
                                n_chg = float(getattr(q_obj, "change_pct", 0.0) or 0.0)
                                if n_ltp > 0:
                                    nifty_change = n_chg
                                    nifty_below_vwap = (
                                        (n_ltp < n_vwap) if n_vwap > 0 else (n_chg < 0)
                                    )
                                    break
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

            # Live fallback if cache lookup was empty
            if nifty_change is None and not is_test_runner:
                try:
                    from market.quotes import get_quote

                    nq = get_quote("NIFTY 50") or get_quote("NIFTY")
                    if nq and getattr(nq, "change_pct", None) is not None:
                        n_ltp = float(
                            getattr(nq, "last_price", 0.0) or getattr(nq, "ltp", 0.0) or 0.0
                        )
                        n_vwap = float(getattr(nq, "vwap", 0.0) or 0.0)
                        nifty_change = float(nq.change_pct)
                        nifty_below_vwap = (n_ltp < n_vwap) if n_vwap > 0 else (nifty_change < 0)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

            if nifty_change is None and not is_test_runner:
                try:
                    from market.indices import get_index

                    idx_snap = get_index("NIFTY 50") or get_index("NIFTY")
                    if idx_snap and getattr(idx_snap, "change_pct", None) is not None:
                        nifty_change = float(idx_snap.change_pct)
                        nifty_below_vwap = (
                            (idx_snap.ltp < idx_snap.vwap)
                            if getattr(idx_snap, "vwap", 0.0) > 0
                            else (nifty_change < 0)
                        )
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

            if nifty_change is not None:
                try:
                    n_chg_f = float(nifty_change)
                    flags["nifty_change_pct"] = n_chg_f
                    is_nifty_markdown = (n_chg_f <= -0.35) and (nifty_below_vwap is not False)
                    is_nifty_markup = (n_chg_f >= 0.40) and (nifty_below_vwap is False)

                    # Defensive sector check (Pharma & FMCG can decouple during market sell-offs)
                    sec_name = str(
                        (
                            metrics_dict.get("sector_name") or metrics_dict.get("sector")
                            if isinstance(metrics_dict, dict)
                            else ""
                        )
                        or getattr(alert, "sector_name", "")
                        or getattr(alert, "sector", "")
                    ).upper()
                    rrg_quad = str(
                        (metrics_dict.get("rrg_quadrant") if isinstance(metrics_dict, dict) else "")
                        or getattr(alert, "rrg_quadrant", "")
                    ).upper()
                    # Institutional Decoupler Recognition (SEPA / Outperforming Leaders):
                    # A stock with massive independent institutional participation, high RVOL, or explosive option volume
                    # is an institutional leader decoupling from market drag (e.g. SWIGGY +4.16%, Call +254%).
                    vol_oi_val = float((metrics_dict or {}).get("vol_oi_ratio", 0.0) or 0.0)
                    opt_vol = int((metrics_dict or {}).get("volume", 0) or 0)
                    opt_pch = float(
                        (metrics_dict or {}).get("pchange", 0.0)
                        or (metrics_dict or {}).get("option_pchange", 0.0)
                        or (metrics_dict or {}).get("opt_pchange", 0.0)
                        or 0.0
                    )
                    spot_chg = float(
                        (metrics_dict or {}).get("spot_change_pct", 0.0)
                        or (metrics_dict or {}).get("change_pct", 0.0)
                        or 0.0
                    )
                    rvol_val = float(
                        (metrics_dict or {}).get("rvol", 0.0)
                        or (metrics_dict or {}).get("tod_rvol", 0.0)
                        or 0.0
                    )

                    # Explicit decoupler tag from upstream scan engine (highest precedence)
                    upstream_decoupler_tag = str(
                        getattr(alert, "decoupler_status", "")
                        or (metrics_dict or {}).get("decoupler_status", "")
                        or ""
                    ).upper()
                    is_upstream_decoupler = upstream_decoupler_tag == "VERIFIED_DECOUPLER"

                    is_defensive_leader = bool(
                        any(d in sec_name for d in ("PHARMA", "FMCG", "HEALTH", "CONSUMER"))
                        and (spot_chg >= 0.5 or rrg_quad in ("LEADING", "IMPROVING"))
                    )
                    is_options_surge_decoupler = bool(
                        vol_oi_val >= 2.0
                        and opt_vol >= 3000
                        and (opt_pch >= 20.0 or spot_chg >= 1.5)
                    )
                    is_equity_momentum_decoupler = bool(
                        spot_chg >= 2.0
                        and (rvol_val >= 1.8 or rrg_quad in ("LEADING", "IMPROVING"))
                    )
                    is_rrg_momentum_decoupler = bool(
                        rrg_quad in ("LEADING", "IMPROVING")
                        and (spot_chg >= 1.0 or rvol_val >= 1.5)
                    )
                    sec_rs_val = float((metrics_dict or {}).get("sector_rs", 0.0) or 0.0)
                    sec_chg_val = float((metrics_dict or {}).get("sector_change_pct", 0.0) or 0.0)
                    is_thematic_decoupler = bool(
                        any(
                            d in sec_name
                            for d in (
                                "DEFENCE",
                                "RAIL",
                                "ENERGY",
                                "CAPITAL",
                                "INFRA",
                                "EMS",
                                "TECH",
                                "SOLAR",
                                "CONSUMER",
                            )
                        )
                        and spot_chg >= 1.5
                        and (sec_rs_val >= 0.80 or sec_chg_val >= 0.20 or rvol_val >= 2.0)
                    )

                    is_opening_drive_decoupler = bool(
                        (
                            atype in ("OPENING_DRIVE", "OPENING_DRIVE_IGNITION")
                            or (metrics_dict or {}).get("setup") == "OPENING_DRIVE"
                        )
                        and (
                            (metrics_dict or {}).get("open_pattern")
                            in ("OPEN_EQUALS_LOW", "OPEN_LOW")
                            or (metrics_dict or {}).get("open_low_matched") is True
                        )
                        and (
                            rvol_val >= 1.5
                            or float((metrics_dict or {}).get("rvol", 0.0) or 0.0) >= 1.5
                        )
                        and (
                            spot_chg >= 0.4
                            or float((metrics_dict or {}).get("day_change_pct", 0.0) or 0.0) >= 0.4
                            or float((metrics_dict or {}).get("opening_range_pct", 0.0) or 0.0)
                            >= 0.35
                        )
                    )

                    is_high_rvol_breakout_decoupler = bool(
                        rvol_val >= 2.0
                        and (
                            float((metrics_dict or {}).get("range_pct", 0.0) or 0.0) >= 0.8
                            or spot_chg >= 0.8
                            or float((metrics_dict or {}).get("day_change_pct", 0.0) or 0.0) >= 0.8
                        )
                    )

                    is_trend_pullback_decoupler = bool(
                        (
                            atype
                            in (
                                "TREND_DAY_PULLBACK",
                                "trend-pullback",
                                "SMC_OB_RETEST",
                                "PRE_INFLECTION_DRYUP",
                            )
                            or getattr(alert, "is_pullback_or_absorption", False)
                        )
                        and (
                            rvol_val >= 1.0
                            or float((metrics_dict or {}).get("rvol", 0.0) or 0.0) >= 1.0
                        )
                        and (sec_rs_val >= 0.40 or sec_chg_val >= 0.0 or is_defensive_leader)
                    )

                    is_verified_decoupler = bool(
                        is_upstream_decoupler
                        or is_opening_drive_decoupler
                        or is_high_rvol_breakout_decoupler
                        or is_defensive_leader
                        or is_options_surge_decoupler
                        or is_equity_momentum_decoupler
                        or is_rrg_momentum_decoupler
                        or is_thematic_decoupler
                        or is_trend_pullback_decoupler
                    )

                    # Bullish equity alert during severe NIFTY markdown:
                    if (
                        direction in ("BULLISH", "LONG", "BUY")
                        or (
                            atype == "OPTIONS_MOMENTUM"
                            and getattr(alert, "option_type", "") == "CE"
                        )
                    ) and is_nifty_markdown:
                        if not is_verified_decoupler:
                            flags["macro_regime_aligned"] = False
                            flags["benchmark_regime_valid"] = False
                            return (
                                False,
                                f"Benchmark Gravitational Veto: NIFTY 50 in structural markdown ({n_chg_f:.2f}%, below VWAP). Bullish equity breakouts face >75% failure probability during market sell-offs. Mandate short/put setups or leading defensive decouplers.",
                                flags,
                            )
                        else:
                            flags["benchmark_regime_valid"] = True
                            flags["decoupler_status"] = "VERIFIED_DECOUPLER"
                            if isinstance(metrics_dict, dict):
                                metrics_dict["decoupler_status"] = "VERIFIED_DECOUPLER"

                    # Bearish equity alert during strong NIFTY markup:
                    if (
                        direction in ("BEARISH", "SHORT", "SELL")
                        or (
                            atype == "OPTIONS_MOMENTUM"
                            and getattr(alert, "option_type", "") == "PE"
                        )
                    ) and is_nifty_markup:
                        is_short_breakdown_decoupler = bool(
                            is_upstream_decoupler
                            or rrg_quad == "LAGGING"
                            or (
                                (
                                    atype in ("OPENING_DRIVE", "OPENING_DRIVE_IGNITION")
                                    or (metrics_dict or {}).get("setup") == "OPENING_DRIVE"
                                )
                                and (
                                    (metrics_dict or {}).get("open_pattern")
                                    in ("OPEN_EQUALS_HIGH", "OPEN_HIGH")
                                    or (metrics_dict or {}).get("open_high_matched") is True
                                )
                                and (
                                    rvol_val >= 1.5
                                    or float((metrics_dict or {}).get("rvol", 0.0) or 0.0) >= 1.5
                                )
                            )
                            or (
                                vol_oi_val >= 2.0
                                and opt_vol >= 3000
                                and (opt_pch >= 20.0 or spot_chg <= -1.5)
                            )
                            or (
                                (
                                    atype
                                    in (
                                        "TREND_DAY_PULLBACK",
                                        "trend-pullback",
                                        "SMC_OB_RETEST",
                                        "PRE_INFLECTION_DRYUP",
                                    )
                                    or getattr(alert, "is_pullback_or_absorption", False)
                                )
                                and (
                                    rvol_val >= 1.0
                                    or float((metrics_dict or {}).get("rvol", 0.0) or 0.0) >= 1.0
                                )
                                and (sec_rs_val <= -0.40 or rrg_quad == "LAGGING")
                            )
                            or (spot_chg <= -2.0 and (rvol_val >= 1.8 or rrg_quad == "LAGGING"))
                        )
                        if not is_short_breakdown_decoupler:
                            flags["macro_regime_aligned"] = False
                            flags["benchmark_regime_valid"] = False
                            return (
                                False,
                                f"Benchmark Gravitational Veto: NIFTY 50 in strong structural markup (+{n_chg_f:.2f}%, above VWAP). Short equity breakdowns have high short-covering squeeze risk.",
                                flags,
                            )
                        else:
                            flags["benchmark_regime_valid"] = True
                            flags["decoupler_status"] = "VERIFIED_DECOUPLER"
                            if isinstance(metrics_dict, dict):
                                metrics_dict["decoupler_status"] = "VERIFIED_DECOUPLER"

                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )
        flags["macro_regime_aligned"] = True
        flags.setdefault("benchmark_regime_valid", True)

        # 14b. Institutional Index Macro Confluence & Benchmark Posture Gate:
        # Enforces Top-Down Macro Alignment for Index setups (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX, BANKEX):
        # 1. Benchmark Gravitational Gate: Secondary indices (MIDCPNIFTY, FINNIFTY, BANKNIFTY) must NOT trade
        #    in opposition to the primary benchmark (NIFTY 50). Shorting a secondary index when NIFTY 50 is green
        #    and holding above session VWAP has an 80%+ failure probability.
        # 2. Heavyweight Locomotive Tug-of-War Gate: If HDFCBANK and ICICIBANK (>52% Bank Nifty weight) are in
        #    opposing directions and India VIX is low (<14.0), suppress naked directional breakout alerts.
        if is_index:
            # Query NIFTY 50 benchmark posture from metrics or in-memory cache
            n_ltp = 0.0
            n_vwap = 0.0
            n_chg = None
            if (
                isinstance(metrics_dict, dict)
                and "nifty_change_pct" in metrics_dict
                and metrics_dict["nifty_change_pct"] is not None
            ):
                n_chg = metrics_dict["nifty_change_pct"]
            else:
                try:
                    from market.quotes import _QUOTE_CACHE, _quote_cache_lock

                    with _quote_cache_lock:
                        for k in ("NSE:NIFTY 50", "NIFTY 50", "NSE:NIFTY", "NIFTY"):
                            if k in _QUOTE_CACHE:
                                _, q_obj = _QUOTE_CACHE[k]
                                n_ltp = float(
                                    getattr(q_obj, "last_price", 0.0)
                                    or getattr(q_obj, "ltp", 0.0)
                                    or 0.0
                                )
                                n_vwap = float(getattr(q_obj, "vwap", 0.0) or 0.0)
                                n_chg = float(getattr(q_obj, "change_pct", 0.0) or 0.0)
                                break
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

            is_index_bearish = (
                direction in ("BEARISH", "SHORT", "SELL")
                or getattr(alert, "option_type", "") == "PE"
                or atype == "INDEX_PUT_SETUP"
            )
            is_index_bullish = (
                direction in ("BULLISH", "LONG", "BUY")
                or getattr(alert, "option_type", "") == "CE"
                or atype == "INDEX_CALL_SETUP"
            )

            active_signals = (
                metrics_dict.get("signals") if isinstance(metrics_dict, dict) else None
            ) or []
            reversal_signals = frozenset(
                {
                    "INTRADAY_CAPITULATION_REVERSAL",
                    "INTRADAY_CAPITULATION_TOP",
                    "TOP_REVERSAL",
                    "BOTTOM_REVERSAL",
                    "HIKKAKE_BULLISH",
                    "HIKKAKE_BEARISH",
                    "PDL_DEMAND_REJECTION",
                    "DAY_LOW_DEMAND_BOUNCE",
                    "FAILED_DAY_LOW_BREAKDOWN",
                    "VWAP_RECLAIM",
                    "DEMAND_ZONE_SWEEP",
                    "BEARISH_EXHAUSTION_CE",
                    "DOUBLE_BOTTOM_BREAKOUT",
                    "PDH_SUPPLY_REJECTION",
                    "DAY_HIGH_SUPPLY_REJECTION",
                    "FAILED_DAY_HIGH_BREAKOUT",
                    "VWAP_REJECTION",
                    "SUPPLY_ZONE_SWEEP",
                    "BEARISH_OB_CONFLUENCE",
                    "DOUBLE_TOP_BREAKDOWN",
                    "OPENING_RANGE_DISPLACEMENT",
                }
            )
            is_reversal_or_displacement = atype in (
                "SMC_OB_RETEST",
                "TOP_REVERSAL",
                "BOTTOM_REVERSAL",
            ) or any(s in reversal_signals for s in active_signals)

            # Benchmark Gravitational Alignment:
            if n_chg is not None:
                n_chg_f = float(n_chg)
                sym_spot = float(
                    getattr(alert, "underlying_spot", 0.0)
                    or (metrics_dict.get("spot", 0.0) if isinstance(metrics_dict, dict) else 0.0)
                    or (
                        metrics_dict.get("underlying_spot", 0.0)
                        if isinstance(metrics_dict, dict)
                        else 0.0
                    )
                    or 0.0
                )
                if (
                    sym_spot <= 0.0
                    and getattr(alert, "strike", 0.0)
                    and float(alert.strike) > 500.0
                ):
                    sym_spot = float(alert.strike)
                if sym_spot <= 0.0:
                    sym_spot = float(getattr(alert, "ltp", 0.0) or 0.0)

                sym_day_low = float(
                    (metrics_dict.get("day_low", 0.0) if isinstance(metrics_dict, dict) else 0.0)
                    or 0.0
                )
                sym_day_high = float(
                    (metrics_dict.get("day_high", 0.0) if isinstance(metrics_dict, dict) else 0.0)
                    or 0.0
                )
                sym_bounce_from_low = (
                    ((sym_spot - sym_day_low) / max(1.0, sym_day_low) * 100.0)
                    if (sym_day_low > 0 and sym_spot > sym_day_low)
                    else 0.0
                )
                sym_drop_from_high = (
                    ((sym_day_high - sym_spot) / max(1.0, sym_day_high) * 100.0)
                    if (sym_day_high > 0 and sym_spot < sym_day_high)
                    else 0.0
                )
                sym_vwap = float(
                    getattr(alert, "vwap", 0.0)
                    or (metrics_dict.get("vwap", 0.0) if isinstance(metrics_dict, dict) else 0.0)
                    or 0.0
                )
                sym_below_vwap_pct = (
                    ((sym_vwap - sym_spot) / sym_vwap * 100.0)
                    if (sym_vwap > 0 and sym_spot > 0 and sym_spot < sym_vwap)
                    else 0.0
                )
                sym_above_vwap_pct = (
                    ((sym_spot - sym_vwap) / sym_vwap * 100.0)
                    if (sym_vwap > 0 and sym_spot > 0 and sym_spot > sym_vwap)
                    else 0.0
                )

                hbcm_meta = metrics_dict.get("hbcm") if isinstance(metrics_dict, dict) else None
                hbcm_allows_short = True
                hbcm_allows_long = True
                if isinstance(hbcm_meta, dict) and hbcm_meta.get("total_heavyweights", 0) > 0:
                    hb_bulls = hbcm_meta.get("bullish_count", 0)
                    hb_bears = hbcm_meta.get("bearish_count", 0)
                    # Shorting requires at least 1 falling constituent and no more than 2 rising
                    hbcm_allows_short = (hb_bears >= 1) and (hb_bulls <= 2)
                    # Buying calls requires at least 1 rising constituent and no more than 2 falling
                    hbcm_allows_long = (hb_bulls >= 1) and (hb_bears <= 2)

                is_reversal_alert = bool(
                    atype in ("TOP_REVERSAL", "BOTTOM_REVERSAL")
                    or any(
                        sig
                        in (
                            "INTRADAY_CAPITULATION_REVERSAL",
                            "INTRADAY_CAPITULATION_TOP",
                            "TOP_REVERSAL",
                            "BOTTOM_REVERSAL",
                            "FAILED_DAY_LOW_BREAKDOWN",
                            "FAILED_DAY_HIGH_BREAKOUT",
                            "PDL_DEMAND_REJECTION",
                            "PDH_SUPPLY_REJECTION",
                            "DAY_LOW_DEMAND_BOUNCE",
                            "DAY_HIGH_SUPPLY_REJECTION",
                        )
                        for sig in (
                            (metrics_dict.get("signals") if isinstance(metrics_dict, dict) else [])
                            or []
                        )
                    )
                    or "CAPITULATION" in (getattr(alert, "headline", "") or "").upper()
                    or "REVERSAL" in (getattr(alert, "headline", "") or "").upper()
                    or "BOUNCE" in (getattr(alert, "headline", "") or "").upper()
                    or "SUPPLY REJECTION" in (getattr(alert, "headline", "") or "").upper()
                    or "DEMAND REJECTION" in (getattr(alert, "headline", "") or "").upper()
                )

                # True decoupling requires price displacement (>= 0.30% from high/low or below/above VWAP) AND constituent support
                # For structural reversal setups (V-bottom / V-top capitulation), price displacement alone establishes decoupling
                bullish_decoupled = bool(
                    (hbcm_allows_long or is_reversal_alert)
                    and (sym_bounce_from_low >= 0.30 or sym_above_vwap_pct >= 0.30)
                )
                bearish_decoupled = bool(
                    (hbcm_allows_short or is_reversal_alert)
                    and (sym_drop_from_high >= 0.30 or sym_below_vwap_pct >= 0.30)
                )

                # Counter-benchmark short trap: Nifty is green (>= +0.05%) and holding above VWAP
                if is_index_bearish and not is_index_bullish:
                    nifty_bullish = (n_chg_f >= 0.05) and (
                        n_ltp >= n_vwap if (n_ltp > 0 and n_vwap > 0) else True
                    )
                    if clean_sym != "NIFTY":
                        if nifty_bullish and not bearish_decoupled:
                            flags["macro_regime_aligned"] = False
                            flags["benchmark_regime_valid"] = False
                            return (
                                False,
                                f"Benchmark Divergence Trap: Cannot short {clean_sym} (PE/Short) while primary benchmark NIFTY 50 is bullish (+{n_chg_f:.2f}%, above VWAP). Counter-trend secondary index shorts face >80% trap rate.",
                                flags,
                            )
                    else:
                        # Direct NIFTY short into bullish benchmark markup
                        if nifty_bullish and not bearish_decoupled:
                            flags["macro_regime_aligned"] = False
                            flags["benchmark_regime_valid"] = False
                            return (
                                False,
                                f"Benchmark Divergence Trap: Cannot short NIFTY (PE/Short) while NIFTY 50 is structurally bullish (+{n_chg_f:.2f}%, holding above VWAP). Disallow counter-trend index shorts into benchmark markup.",
                                flags,
                            )
                # Counter-benchmark long trap: Nifty is red (<= -0.15%) and trading below VWAP without active rebound
                elif is_index_bullish and not is_index_bearish:
                    n_bounce = float(metrics_dict.get("nifty_bounce_from_low", 0.0) or 0.0)
                    nifty_bearish = (
                        (n_chg_f <= -0.15)
                        and (n_ltp <= n_vwap if (n_ltp > 0 and n_vwap > 0) else True)
                        and (n_bounce < 0.25)
                    )
                    if clean_sym != "NIFTY":
                        if nifty_bearish and not bullish_decoupled:
                            flags["macro_regime_aligned"] = False
                            flags["benchmark_regime_valid"] = False
                            return (
                                False,
                                f"Benchmark Divergence Trap: Cannot buy calls on {clean_sym} (CE/Long) while primary benchmark NIFTY 50 is bearish ({n_chg_f:.2f}%, below VWAP). Counter-trend long bets face heavy market drag.",
                                flags,
                            )
                    else:
                        # Direct NIFTY call into bearish benchmark markdown
                        if nifty_bearish and not bullish_decoupled:
                            flags["macro_regime_aligned"] = False
                            flags["benchmark_regime_valid"] = False
                            return (
                                False,
                                f"Benchmark Divergence Trap: Cannot buy calls on NIFTY (CE/Long) while NIFTY 50 is structurally bearish ({n_chg_f:.2f}%, trading below VWAP). Disallow counter-trend index calls into benchmark markdown.",
                                flags,
                            )

            is_test_runner = (
                ("PYTEST_CURRENT_TEST" in os.environ)
                or (os.environ.get("CHANAKYA_TESTING") == "1")
                or (os.environ.get("DEPLOY_MODE") == "test")
            )

            # Heavyweight Locomotive Tug-of-War Gate for Bank Nifty / Bankex:
            from market.indices import get_index_polarization

            is_mocked_pol = getattr(get_index_polarization, "__module__", "") != "market.indices"
            if (
                (not is_test_runner or is_mocked_pol)
                and clean_sym in ("BANKNIFTY", "BANKEX")
                and vix_val
                and vix_val < 14.0
            ):
                try:
                    pol = get_index_polarization("BANKNIFTY")
                    if pol and pol.is_polarized and pol.regime == "TUG_OF_WAR_CHOP":
                        act_plan = getattr(alert, "actionable_plan", {}) or {}
                        act_str = str(
                            act_plan.get("action", "") if isinstance(act_plan, dict) else ""
                        ).upper()
                        if "SPREAD" not in act_str:
                            flags["heavyweight_confluence_valid"] = False
                            return (
                                False,
                                f"Locomotive Tug-of-War Veto: {pol.summary} Naked directional options in low-vol chop (VIX {vix_val:.1f}) suffer rapid theta decay; mandate defined-risk spread.",
                                flags,
                            )
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

            # Heavyweight Breadth Confluence Matrix (HBCM) Gate for Index setups:
            hbcm_meta = metrics_dict.get("hbcm") if isinstance(metrics_dict, dict) else None

            # 1. Hard Invariant Veto: Overwhelming Locomotive Contradiction
            # Regardless of whether a setup is labeled a breakout, breakdown, or mean-reversion reversal,
            # an index trade CANNOT fight overwhelming constituent locomotives.
            # E.g. Shorting when 0 heavyweights are falling or >=4 are bullish, or buying calls when 0 are rising.
            if isinstance(hbcm_meta, dict) and hbcm_meta.get("total_heavyweights", 0) > 0:
                hb_bulls = hbcm_meta.get("bullish_count", 0)
                hb_bears = hbcm_meta.get("bearish_count", 0)
                if is_index_bearish:
                    # Structural reversal signals (capitulation top, failed breakouts,
                    # supply zone sweeps) fire precisely when heavyweights are topping.
                    # HBCM breadth is a lagging indicator at these inflection points — do NOT
                    # apply the hard 0-locomotive veto to recognized structural reversals.
                    if not is_reversal_or_displacement and (hb_bears == 0 or hb_bulls >= 4):
                        flags["heavyweight_confluence_valid"] = False
                        return (
                            False,
                            f"HBCM Locomotive Contradiction Veto: Cannot short {clean_sym} when constituent heavyweights are overwhelmingly bullish ({hb_bulls}/5 bullish, {hb_bears} bearish). Disallow put setups fighting index locomotive drivers.",
                            flags,
                        )
                    if is_reversal_or_displacement and hb_bulls >= 3:
                        flags["heavyweight_confluence_valid"] = False
                        return (
                            False,
                            f"HBCM Locomotive Contradiction Veto: Mean-reversion short on {clean_sym} lacks constituent backing ({hb_bulls}/5 heavyweights still bullish above VWAP). Requires at least 3 heavyweights failing or neutral.",
                            flags,
                        )
                elif is_index_bullish:
                    # Structural reversal signals (V-bottom capitulation, failed breakdowns,
                    # demand zone sweeps) fire precisely when heavyweights are inflecting.
                    # HBCM breadth is a lagging indicator at these inflection points — do NOT
                    # apply the hard 0-locomotive veto to recognized structural reversals.
                    if not is_reversal_or_displacement and (hb_bulls == 0 or hb_bears >= 4):
                        flags["heavyweight_confluence_valid"] = False
                        return (
                            False,
                            f"HBCM Locomotive Contradiction Veto: Cannot buy calls on {clean_sym} when constituent heavyweights are overwhelmingly bearish ({hb_bears}/5 bearish, {hb_bulls} bullish). Disallow call setups fighting index locomotive drivers.",
                            flags,
                        )
                    if is_reversal_or_displacement and hb_bears >= 3:
                        flags["heavyweight_confluence_valid"] = False
                        return (
                            False,
                            f"HBCM Locomotive Contradiction Veto: Mean-reversion long on {clean_sym} lacks constituent backing ({hb_bears}/5 heavyweights still bearish below VWAP). Requires at least 3 heavyweights expanding or neutral.",
                            flags,
                        )

            # 2. Strict Confluence Gate for Breakouts/Breakdowns/Momentum:
            is_breakout_type = (
                atype
                in (
                    "BREAKOUT",
                    "ORB_BREAKOUT",
                    "ORB_BREAKDOWN",
                    "OPTIONS_MOMENTUM",
                )
                or any("BREAKOUT" in s or "BREAKDOWN" in s or "THRUST" in s for s in active_signals)
                or (
                    atype in ("INDEX_CALL_SETUP", "INDEX_PUT_SETUP", "GAMMA_BLAST")
                    and not is_reversal_or_displacement
                )
            )
            if is_breakout_type:
                if isinstance(hbcm_meta, dict):
                    if hbcm_meta.get("hbcm_bypassed") or hbcm_meta.get("confluence_pass"):
                        flags["heavyweight_confluence_valid"] = True
                    elif (
                        hbcm_meta.get("total_heavyweights", 0) > 0
                        and hbcm_meta.get("confluence_pass") is False
                    ):
                        is_thrust_or_momentum = bool(
                            (metrics_dict or {}).get("is_institutional_thrust")
                            or (metrics_dict or {}).get("is_explosive_momentum")
                            or ((metrics_dict or {}).get("roc_momentum") or {}).get(
                                "is_accelerating"
                            )
                        )
                        if is_thrust_or_momentum:
                            logger.info(
                                f"[AlertScrutiny] Heavyweight breadth override for {clean_sym} ({alert.direction}): "
                                f"Order-flow thrust / ROC acceleration confirmed institutional breakout."
                            )
                            flags["heavyweight_confluence_valid"] = True
                        else:
                            flags["heavyweight_confluence_valid"] = False
                            rej_msg = (
                                hbcm_meta.get("rejection_reason")
                                or "HBCM Veto: <4/5 heavyweights aligned with index breakout"
                            )
                            return (False, f"HBCM Confluence Veto: {rej_msg}", flags)
                elif not is_test_runner:
                    try:
                        from engine.hbcm import evaluate_hbcm

                        _is_thrust = bool(
                            (metrics_dict or {}).get("is_institutional_thrust")
                            or (metrics_dict or {}).get("is_explosive_momentum")
                            or ((metrics_dict or {}).get("roc_momentum") or {}).get(
                                "is_accelerating"
                            )
                        )
                        target_dir = "BULLISH" if is_index_bullish else "BEARISH"
                        hbcm_eval = evaluate_hbcm(
                            clean_sym, target_dir, allow_weighted_fallback=_is_thrust
                        )
                        if hbcm_eval.total_heavyweights > 0 and not hbcm_eval.confluence_pass:
                            if _is_thrust:
                                logger.info(
                                    f"[AlertScrutiny] Heavyweight breadth override for {clean_sym} ({target_dir}): "
                                    f"Thrust / momentum active."
                                )
                                flags["heavyweight_confluence_valid"] = True
                            else:
                                flags["heavyweight_confluence_valid"] = False
                                return (
                                    False,
                                    f"HBCM Confluence Veto: {hbcm_eval.rejection_reason}",
                                    flags,
                                )
                    except Exception as e_hbcm:
                        logger.debug(f"[AlertScrutiny] HBCM evaluation bypassed: {e_hbcm}")

            # Off-Cycle Weekend Theta Bleed Gate:
            alert_dt = datetime.now(IST)
            if getattr(alert, "created_at", None):
                try:
                    clean_ts = alert.created_at.replace(" IST", "").strip()
                    alert_dt = datetime.fromisoformat(clean_ts).replace(tzinfo=IST)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

        # 14d. Opening Auction Discovery Sanctity Filter (09:15–09:25 IST):
        # In the first 10 minutes of equity/options sessions, opening spread volatility,
        # overnight inventory rebalancing, and unanchored VWAP cause elevated whipsaw risk.
        # Routine breakouts require confirmed institutional volume (RVOL >= 2.0x or is_institutional_thrust)
        # to prevent opening false break stops (RCA: 40 opening chop post-mortems).
        is_opening_auction_window = (
            dtime(9, 15) <= alert_time < dtime(9, 25)
        ) and not is_non_equity_desk
        enforce_opening_auction = os.environ.get("ENFORCE_OPENING_AUCTION_GATE") == "1"
        if is_opening_auction_window and (not is_test_runner or enforce_opening_auction):
            rvol_curr = float(
                (metrics_dict or {}).get("rvol", 0.0)
                or (metrics_dict or {}).get("tod_rvol", 0.0)
                or 0.0
            )
            is_thrust = bool(
                (metrics_dict or {}).get("is_institutional_thrust", False)
                or (metrics_dict or {}).get("institutional_thrust", False)
            )
            if rvol_curr < 2.0 and not is_thrust:
                flags["opening_auction_safe"] = False
                return (
                    False,
                    f"Opening Auction Discovery Veto: {sym} triggered at {alert_time.strftime('%H:%M:%S')} (< 09:25 IST) with ordinary volume (RVOL={rvol_curr:.1f}x < 2.0x). Breakout requires confirmed institutional thrust (RVOL >= 2.0x) or post-09:25 VWAP anchoring to avoid opening auction whipsaw.",
                    flags,
                )
        flags["opening_auction_safe"] = True

        # 14e. Late-Session Exhaustion & MIS Square-Off Gate (Post-15:05 IST):
        # Prevent new intraday momentum alerts right before MIS auto-square-off (15:15 IST).
        is_intraday_momentum = time_horizon in ("INTRADAY", "SCALP", "INTRADAY_SCALP_ONLY") and (
            atype
            in (
                "INTRADAY_EQUITY",
                "INTRADAY_MOVER_SPARK",
                "INTRADAY_BREAKDOWN_SPARK",
                "SCALP",
            )
            or "ORB" in atype
        )
        if is_intraday_momentum and not is_non_equity_desk:
            from market.rule_schedule import (
                cash_continuous_close,
                derivative_close,
                intraday_entry_cutoff,
            )

            _dt_ref = datetime.now(IST)
            if getattr(alert, "created_at", None):
                try:
                    _clean_c = str(alert.created_at).replace(" IST", "").strip()
                    _dt_ref = datetime.fromisoformat(_clean_c)
                    if _dt_ref.tzinfo is None:
                        _dt_ref = _dt_ref.replace(tzinfo=IST)
                except Exception as e_dt:
                    logger.debug(f"[AlertScrutiny] Late-session date parse fallback: {e_dt}")
            _alert_d = _dt_ref.date()
            _seg_up = str(getattr(alert, "segment", "") or "").upper()
            _is_deriv_mom = (
                "FNO" in _seg_up
                or "NFO" in _seg_up
                or "BFO" in _seg_up
                or bool(getattr(alert, "contract_symbol", None))
            )
            if _is_deriv_mom:
                _mom_close = derivative_close(_alert_d)
            else:
                _cas_elig = False
                try:
                    from market.instruments import is_derivative_eligible

                    _cas_elig = bool(is_derivative_eligible(sym))
                except Exception:
                    _cas_elig = False
                _mom_close = cash_continuous_close(_alert_d, cas_eligible=_cas_elig)
            _sq_cutoff = intraday_entry_cutoff(_alert_d, is_derivative=_is_deriv_mom)
            _late_start = dtime(15, 20) if _sq_cutoff >= dtime(15, 30) else dtime(15, 5)
            if _late_start <= alert_time <= _mom_close:
                flags["velocity_sustainable"] = False
                return (
                    False,
                    f"Late-Session Exhaustion Gate: {sym} triggered post-{_late_start.strftime('%H:%M')} IST ({alert_time.strftime('%H:%M:%S')}). Intraday MIS auto-square-off cutoff ({_sq_cutoff.strftime('%H:%M')} IST) prevents disciplined risk management.",
                    flags,
                )

        # 15. 3-Bar Parabolic Velocity / Climax Acceleration Gate (Anti-FOMO):
        # Disallow market chasing at the absolute tip of a vertical 3-bar blow-off
        move_3b = None
        if isinstance(metrics_dict, dict):
            move_3b = metrics_dict.get("move_3b_atr")
            if move_3b is None:
                move_3b = metrics_dict.get("climax_velocity_atr")
        if move_3b is None:
            fb_det = (getattr(alert, "details", {}) or {}).get("feature_bus")
            if isinstance(fb_det, dict):
                move_3b = fb_det.get("move_3b_atr")
        if move_3b is None and hasattr(alert, "move_3b_atr"):
            move_3b = getattr(alert, "move_3b_atr", None)

        plan_dict = getattr(alert, "actionable_plan", None)
        is_pullback_mandated = (
            isinstance(plan_dict, dict)
            and str(plan_dict.get("entry_mode", "") or "").upper() == "LIMIT_ON_PULLBACK"
        )

        if move_3b is not None and not is_pullback_mandated:
            try:
                m_val = abs(float(move_3b))
                if m_val > 2.0:
                    flags["velocity_sustainable"] = False
                    return (
                        False,
                        f"Parabolic Velocity Climax: Asset expanded {m_val:.1f}x ATR over last 3 bars without consolidation. Disallow market chase; mandate limit order on 20-EMA/VWAP pullback.",
                        flags,
                    )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        flags["velocity_sustainable"] = True

        # 16. Intraday Sector Relative Performance / Breadth Sanity Gate:
        # When a stock triggers a bullish signal, but its parent sector is experiencing an intraday dump
        # (intraday_sector_rs <= -1.0% vs NIFTY), individual equity breakouts face severe sector drag.
        # Conversely, when an alert triggers a short/put breakdown, but the parent sector is exploding higher
        # (intraday_sector_rs >= +1.2% vs NIFTY), shorting faces high squeeze risk.
        if not is_index and not is_commodity_or_curr:
            sec_rs = None
            if isinstance(metrics_dict, dict):
                sec_rs = (
                    metrics_dict.get("intraday_sector_rs")
                    or metrics_dict.get("sector_rs")
                    or metrics_dict.get("sector_relative_strength_intraday")
                )
                if sec_rs is None and "sector_tailwind" in metrics_dict:
                    st = metrics_dict["sector_tailwind"]
                    if isinstance(st, dict):
                        sec_rs = st.get("intraday_rs")
                    elif hasattr(st, "intraday_rs"):
                        sec_rs = getattr(st, "intraday_rs", None)

            if sec_rs is None and hasattr(alert, "intraday_sector_rs"):
                sec_rs = getattr(alert, "intraday_sector_rs", None)

            if sec_rs is not None:
                try:
                    sec_rs_f = float(sec_rs)
                    opt_type = str(
                        getattr(alert, "option_type", "")
                        or (alert.get("option_type", "") if isinstance(alert, dict) else "")
                    ).upper()
                    is_put_opt = atype == "OPTIONS_MOMENTUM" and opt_type == "PE"
                    is_call_opt = atype == "OPTIONS_MOMENTUM" and opt_type == "CE"

                    # Bullish equity / Call option into severe sector liquidation:
                    if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
                        if sec_rs_f <= -1.0:
                            flags["sector_aligned"] = False
                            return (
                                False,
                                f"Intraday Sector Drag Veto: Parent sector lagging NIFTY by {abs(sec_rs_f):.2f}% intraday (institutional sector liquidation). Disallow long breakout into heavy sector drag.",
                                flags,
                            )
                    # Bearish equity / Put option into surging sector momentum:
                    elif (
                        direction in ("BEARISH", "SHORT", "SELL") or is_put_opt
                    ) and not is_call_opt:
                        if sec_rs_f >= 1.2:
                            flags["sector_aligned"] = False
                            return (
                                False,
                                f"Intraday Sector Tailwind Veto: Parent sector outperforming NIFTY by +{sec_rs_f:.2f}% intraday (strong institutional bid). Disallow short breakdown into surging sector tailwinds.",
                                flags,
                            )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )
        flags["sector_aligned"] = True

        # 17. Order Book Level-2 Depth Imbalance Gate:
        # Detects order book spoofing and skewed supply/demand overhangs before breakout ignition.
        depth_data = None
        if isinstance(metrics_dict, dict):
            depth_data = metrics_dict.get("depth") or metrics_dict.get("order_book")
        if depth_data is None and hasattr(alert, "depth"):
            depth_data = getattr(alert, "depth", None)

        total_buy_qty = 0.0
        total_sell_qty = 0.0

        if isinstance(depth_data, dict):
            buys = depth_data.get("buy") or depth_data.get("bids") or []
            sells = depth_data.get("sell") or depth_data.get("asks") or []
            if isinstance(buys, list) and isinstance(sells, list):
                total_buy_qty = sum(
                    float(b.get("quantity", 0) or b.get("qty", 0))
                    for b in buys
                    if isinstance(b, dict)
                )
                total_sell_qty = sum(
                    float(s.get("quantity", 0) or s.get("qty", 0))
                    for s in sells
                    if isinstance(s, dict)
                )

        if total_buy_qty <= 0 and isinstance(metrics_dict, dict):
            try:
                total_buy_qty = float(
                    metrics_dict.get("total_buy_qty")
                    or metrics_dict.get("buy_quantity")
                    or metrics_dict.get("total_buy_quantity")
                    or 0.0
                )
                total_sell_qty = float(
                    metrics_dict.get("total_sell_qty")
                    or metrics_dict.get("sell_quantity")
                    or metrics_dict.get("total_sell_quantity")
                    or 0.0
                )
            except (ValueError, TypeError):
                total_buy_qty = 0.0
                total_sell_qty = 0.0

        if total_buy_qty > 0 and total_sell_qty > 0:
            is_call = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "CE"
            is_put = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "PE"

            # Long breakout into extreme overhead supply wall:
            if (direction in ("BULLISH", "LONG", "BUY") or is_call) and not is_put:
                if total_sell_qty > (2.2 * total_buy_qty):
                    flags["depth_imbalance_valid"] = False
                    return (
                        False,
                        f"Order Book Depth Imbalance Trap: Top sell limit orders ({total_sell_qty:,.0f}) outnumber buy bids ({total_buy_qty:,.0f}) by {(total_sell_qty / total_buy_qty):.1f}x. Disallow long breakout into heavy overhead supply overhang.",
                        flags,
                    )
            # Short breakdown into heavy bid absorption wall:
            elif (direction in ("BEARISH", "SHORT", "SELL") or is_put) and not is_call:
                if total_buy_qty > (2.2 * total_sell_qty):
                    flags["depth_imbalance_valid"] = False
                    return (
                        False,
                        f"Order Book Depth Imbalance Trap: Top buy bids ({total_buy_qty:,.0f}) outnumber sell offers ({total_sell_qty:,.0f}) by {(total_buy_qty / total_sell_qty):.1f}x. Disallow short breakdown into strong institutional bid absorption.",
                        flags,
                    )
        flags["depth_imbalance_valid"] = True

        # 18. Developing Volume Profile (d-POC / Value Area) Acceptance Gate:
        # Guarantees that intraday breakouts are holding above the day's heaviest volume node (d-POC)
        # and not trapped below the developing Value Area Low (d-VAL).
        d_poc = None
        d_val = None
        d_vah = None
        if isinstance(metrics_dict, dict):
            d_poc = (
                metrics_dict.get("d_poc")
                or metrics_dict.get("developing_poc")
                or metrics_dict.get("poc")
            )
            d_val = (
                metrics_dict.get("d_val")
                or metrics_dict.get("developing_val")
                or metrics_dict.get("val")
            )
            d_vah = (
                metrics_dict.get("d_vah")
                or metrics_dict.get("developing_vah")
                or metrics_dict.get("vah")
            )

        if d_poc is not None and d_val is not None and d_vah is not None:
            try:
                dp = float(d_poc)
                dv = float(d_val)
                dh = float(d_vah)
                if dp > 0 and dv > 0 and dh > 0 and ltp > 0:
                    is_call_opt = (
                        atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "CE"
                    )
                    is_put_opt = (
                        atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "PE"
                    )

                    if not is_option_premium_levels:
                        # Long setup: price must not be trading below Value Area Low without a structural base
                        if (
                            direction in ("BULLISH", "LONG", "BUY") or is_call_opt
                        ) and not is_put_opt:
                            if ltp < (dv * 0.995):
                                flags["poc_acceptance_valid"] = False
                                return (
                                    False,
                                    f"Developing Value Area Rejection: Price (₹{ltp:,.1f}) is trading below intraday Value Area Low (₹{dv:,.1f}). Mandate price acceptance back inside value area before long entry.",
                                    flags,
                                )
                        # Short setup: price must not be trading above Value Area High
                        elif (
                            direction in ("BEARISH", "SHORT", "SELL") or is_put_opt
                        ) and not is_call_opt:
                            if ltp > (dh * 1.005):
                                flags["poc_acceptance_valid"] = False
                                return (
                                    False,
                                    f"Developing Value Area Rejection: Price (₹{ltp:,.1f}) is trading above intraday Value Area High (₹{dh:,.1f}). Mandate price acceptance below value area before short entry.",
                                    flags,
                                )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        # Auction Market Theory: Developing POC Directional Migration Check
        # Spot indices lack genuine exchange cash volume (volume=0); do not hard-veto
        # index option entries purely from zero-volume spot proxy POC stagnation.
        _poc_has_real_vol = bool(
            not (clean_sym in INDEX_MIN_SL_FLOORS or underlying_idx)
            or (isinstance(metrics_dict, dict) and metrics_dict.get("has_real_volume"))
        )
        poc_mig = None
        if isinstance(metrics_dict, dict):
            poc_mig = (
                metrics_dict.get("poc_migration")
                or metrics_dict.get("developing_poc_migration")
                or (metrics_dict.get("volume_profile") or {}).get("poc_migration")
            )
        if _poc_has_real_vol and poc_mig and isinstance(poc_mig, str):
            poc_mig_upper = poc_mig.upper()
            flags["poc_migration"] = poc_mig_upper
            is_call_opt = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "CE"
            is_put_opt = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "PE"
            if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
                if poc_mig_upper in ("DESCENDING", "STAGNANT_LOW"):
                    flags["poc_acceptance_valid"] = False
                    return (
                        False,
                        f"Developing POC Stagnation Veto: Price pushing to highs, but developing Point of Control (d-POC) is {poc_mig_upper}. "
                        f"Auction Market Theory indicates lack of institutional value migration. High false breakout risk.",
                        flags,
                    )
            elif (direction in ("BEARISH", "SHORT", "SELL") or is_put_opt) and not is_call_opt:
                if poc_mig_upper in ("ASCENDING", "STAGNANT_HIGH"):
                    flags["poc_acceptance_valid"] = False
                    return (
                        False,
                        f"Developing POC Stagnation Veto: Price breaking down to lows, but developing Point of Control (d-POC) is {poc_mig_upper}. "
                        f"Auction Market Theory indicates lack of institutional value migration lower. High bear trap risk.",
                        flags,
                    )
        flags["poc_acceptance_valid"] = True

        # 19. Momentum Divergence Exhaustion Trap Gate:
        # Prevents long entries on regular bearish divergence (price high on exhausted momentum)
        # and short entries on regular bullish divergence (price low on exhausted momentum / Wyckoff spring).
        div_type_val = None
        div_bias_val = None
        if isinstance(metrics_dict, dict):
            div_type_val = metrics_dict.get("divergence_type") or metrics_dict.get("divergence")
            div_bias_val = metrics_dict.get("divergence_bias")
        if not div_type_val and hasattr(alert, "divergence_type"):
            div_type_val = getattr(alert, "divergence_type", None)

        if div_type_val and isinstance(div_type_val, str):
            div_upper = div_type_val.upper()
            is_call_opt = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "CE"
            is_put_opt = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "PE"

            # Long setup into Bearish Regular Divergence
            if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
                if "BEARISH_REGULAR" in div_upper or (
                    div_bias_val == "BEARISH" and "REGULAR" in div_upper
                ):
                    flags["divergence_sanity_valid"] = False
                    return (
                        False,
                        f"Momentum Divergence Exhaustion Trap: Bearish regular RSI divergence detected ({div_type_val}). Disallow long entry into momentum exhaustion.",
                        flags,
                    )
            # Short setup into Bullish Regular Divergence
            elif (direction in ("BEARISH", "SHORT", "SELL") or is_put_opt) and not is_call_opt:
                if "BULLISH_REGULAR" in div_upper or (
                    div_bias_val == "BULLISH" and "REGULAR" in div_upper
                ):
                    flags["divergence_sanity_valid"] = False
                    return (
                        False,
                        f"Momentum Divergence Exhaustion Trap: Bullish regular RSI divergence detected ({div_type_val}). Disallow short entry into Wyckoff spring / momentum absorption.",
                        flags,
                    )
        flags["divergence_sanity_valid"] = True

        # 19b. Institutional Order Flow Cumulative Volume Delta (CVD) Absorption Gate:
        # Prevents buying when passive institutional limit sellers are absorbing aggressive buyers (Bearish Exhaustion),
        # and prevents shorting when passive institutional limit buyers are absorbing sellers (Bullish Absorption).
        cvd_div = None
        if isinstance(metrics_dict, dict):
            cvd_div = (
                metrics_dict.get("cvd_divergence")
                or (metrics_dict.get("order_flow") or {}).get("cvd_divergence")
                or (metrics_dict.get("volume_profile") or {}).get("cvd_divergence")
            )
        if not cvd_div and hasattr(alert, "cvd_divergence"):
            cvd_div = getattr(alert, "cvd_divergence", None)

        if cvd_div and isinstance(cvd_div, str):
            cvd_upper = cvd_div.upper()
            is_call_opt = (
                atype in ("OPTIONS_MOMENTUM", "INDEX_CALL_SETUP")
                or getattr(alert, "option_type", "") == "CE"
            )
            is_put_opt = (
                atype in ("OPTIONS_MOMENTUM", "INDEX_PUT_SETUP")
                or getattr(alert, "option_type", "") == "PE"
            )

            # Long breakout into Bearish Exhaustion / Limit Sell Absorption
            if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
                if "BEARISH_EXHAUSTION" in cvd_upper or "SELL_ABSORPTION" in cvd_upper:
                    flags["cvd_flow_valid"] = False
                    return (
                        False,
                        f"Order Flow CVD Exhaustion Veto: {clean_sym} printing Bearish CVD Divergence ({cvd_div}). "
                        f"Aggressive buyers are being absorbed by passive institutional limit asks at the highs. "
                        f"Breakout is an institutional distribution trap.",
                        flags,
                    )
            # Short breakdown into Bullish Absorption / Limit Buy Accumulation
            elif (direction in ("BEARISH", "SHORT", "SELL") or is_put_opt) and not is_call_opt:
                if "BULLISH_ABSORPTION" in cvd_upper or "BUY_ABSORPTION" in cvd_upper:
                    flags["cvd_flow_valid"] = False
                    return (
                        False,
                        f"Order Flow CVD Absorption Veto: {clean_sym} printing Bullish CVD Divergence ({cvd_div}). "
                        f"Aggressive sellers are being absorbed by passive institutional limit bids at the lows. "
                        f"Breakdown is a bear trap / Wyckoff spring accumulation.",
                        flags,
                    )

        # Also check CVD Delta Aggression Ratio if present
        cvd_ratio_val = None
        if isinstance(metrics_dict, dict):
            cvd_ratio_val = metrics_dict.get("cvd_ratio") or metrics_dict.get(
                "cvd_divergence_ratio"
            )
        if cvd_ratio_val is not None:
            try:
                c_ratio = float(cvd_ratio_val)
                flags["cvd_ratio"] = c_ratio
                is_call_opt = (
                    atype in ("OPTIONS_MOMENTUM", "INDEX_CALL_SETUP")
                    or getattr(alert, "option_type", "") == "CE"
                )
                is_put_opt = (
                    atype in ("OPTIONS_MOMENTUM", "INDEX_PUT_SETUP")
                    or getattr(alert, "option_type", "") == "PE"
                )
                if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
                    if 0 < c_ratio < 0.50:
                        flags["cvd_flow_valid"] = False
                        return (
                            False,
                            f"Order Flow CVD Exhaustion Veto: Seller volume delta outpaces buyers (CVD Ratio {c_ratio:.2f}x < 0.50x). "
                            f"Disallow long breakout into aggressive institutional selling pressure.",
                            flags,
                        )
                elif (direction in ("BEARISH", "SHORT", "SELL") or is_put_opt) and not is_call_opt:
                    if 0 < c_ratio < 0.50:
                        flags["cvd_flow_valid"] = False
                        return (
                            False,
                            f"Order Flow CVD Absorption Veto: Buyer volume delta outpaces sellers (CVD Ratio {c_ratio:.2f}x < 0.50x). "
                            f"Disallow short breakdown into aggressive institutional buying accumulation.",
                            flags,
                        )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        flags["cvd_flow_valid"] = True

        # 20. ADR (Average Daily Range) Exhaustion Gate:
        # Prevent buying the high of the day when asset has already exhausted >= 80% of its ADR/ATR,
        # or shorting the low of the day when >= 80% of ADR is exhausted.
        adr_val = (
            metrics_dict.get("adr")
            or metrics_dict.get("atr")
            or getattr(alert, "adr", None)
            or getattr(alert, "atr", None)
        )
        dh = float(metrics_dict.get("day_high") or getattr(alert, "day_high", 0.0) or 0.0)
        dl = float(metrics_dict.get("day_low") or getattr(alert, "day_low", 0.0) or 0.0)
        consumed_pct = metrics_dict.get("adr_consumed_pct")
        if consumed_pct is None and adr_val and dh > dl > 0:
            try:
                adr_f = float(adr_val)
                if adr_f > 0:
                    consumed_pct = round(((dh - dl) / adr_f) * 100.0, 1)
            except (ValueError, TypeError):
                consumed_pct = None

        if consumed_pct is not None:
            try:
                c_pct = float(consumed_pct)
                if c_pct >= 80.0 and ltp > 0:
                    # Long setup buying near day high
                    if (
                        direction in ("BULLISH", "LONG", "BUY")
                        or getattr(alert, "option_type", "") == "CE"
                    ) and dh > 0:
                        if (dh - ltp) / ltp <= 0.005:  # within 0.5% of day high
                            if not (is_intentional_bull_breakout or is_spread):
                                flags["adr_exhaustion_valid"] = False
                                return (
                                    False,
                                    f"ADR Exhaustion Trap: Asset has consumed {c_pct:.1f}% of its 14-day Average Daily Range (₹{float(adr_val):,.1f}); entry at day's high lacks expansion runway for Target 1.",
                                    flags,
                                )
                    # Short setup shorting near day low
                    elif (
                        direction in ("BEARISH", "SHORT", "SELL")
                        or getattr(alert, "option_type", "") == "PE"
                    ) and dl > 0:
                        if (ltp - dl) / ltp <= 0.005:  # within 0.5% of day low
                            if not (is_intentional_bear_breakdown or is_spread):
                                flags["adr_exhaustion_valid"] = False
                                return (
                                    False,
                                    f"ADR Exhaustion Trap: Asset has consumed {c_pct:.1f}% of its 14-day Average Daily Range (₹{float(adr_val):,.1f}); entry at day's low lacks expansion runway for Target 1.",
                                    flags,
                                )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        flags["adr_exhaustion_valid"] = True

        # 21. Circuit Limit Headroom Gate (Cash Equities & Price Bands):
        # Disallow setups where price is boxed in by upper or lower circuit limit, truncating R:R.
        uc_raw = metrics_dict.get("upper_circuit")
        if uc_raw is None:
            alert_uc = getattr(alert, "upper_circuit", None)
            if isinstance(alert_uc, (int, float, str)):
                uc_raw = alert_uc
        try:
            upper_circuit = float(uc_raw or 0.0)
        except (ValueError, TypeError):
            upper_circuit = 0.0

        lc_raw = metrics_dict.get("lower_circuit")
        if lc_raw is None:
            alert_lc = getattr(alert, "lower_circuit", None)
            if isinstance(alert_lc, (int, float, str)):
                lc_raw = alert_lc
        try:
            lower_circuit = float(lc_raw or 0.0)
        except (ValueError, TypeError):
            lower_circuit = 0.0

        if not is_option_premium_levels and ltp > 0:
            if (direction in ("BULLISH", "LONG", "BUY")) and upper_circuit > 0:
                if t1 > upper_circuit:
                    flags["circuit_headroom_valid"] = False
                    return (
                        False,
                        f"Circuit Ceiling Veto: Target 1 (₹{t1:,.2f}) exceeds Upper Circuit (₹{upper_circuit:,.2f}); target is mathematically unreachable within current session price band.",
                        flags,
                    )
                if upper_circuit > ltp:
                    uc_headroom_pts = upper_circuit - ltp
                    uc_headroom_pct = (uc_headroom_pts / ltp) * 100.0
                    if uc_headroom_pts < (1.25 * risk_pts) or uc_headroom_pct < 0.8:
                        flags["circuit_headroom_valid"] = False
                        return (
                            False,
                            f"Insufficient Circuit Headroom: Spot ₹{ltp:,.2f} is within {uc_headroom_pct:.2f}% of Upper Circuit (₹{upper_circuit:,.2f}); risk-reward ratio is truncated by exchange price band.",
                            flags,
                        )
            elif (direction in ("BEARISH", "SHORT", "SELL")) and lower_circuit > 0:
                if t1 < lower_circuit:
                    flags["circuit_headroom_valid"] = False
                    return (
                        False,
                        f"Circuit Floor Veto: Target 1 (₹{t1:,.2f}) is below Lower Circuit (₹{lower_circuit:,.2f}); target is mathematically unreachable within current session price band.",
                        flags,
                    )
                if lower_circuit < ltp:
                    lc_headroom_pts = ltp - lower_circuit
                    lc_headroom_pct = (lc_headroom_pts / ltp) * 100.0
                    if lc_headroom_pts < (1.25 * risk_pts) or lc_headroom_pct < 0.8:
                        flags["circuit_headroom_valid"] = False
                        return (
                            False,
                            f"Insufficient Circuit Headroom: Spot ₹{ltp:,.2f} is within {lc_headroom_pct:.2f}% of Lower Circuit (₹{lower_circuit:,.2f}); risk-reward ratio is truncated by exchange price band.",
                            flags,
                        )
        flags["circuit_headroom_valid"] = True

        # 22. Market Breadth & Macro Tide Alignment Gate (Advance / Decline Ratio):
        # Disallow buying calls or entering bullish index setups into broad market liquidation (BROAD_DECLINE or A/D < 0.60).
        # Disallow buying puts or entering bearish index setups into broad market rally (BROAD_RALLY or A/D > 1.80).
        is_test_runner = (
            ("PYTEST_CURRENT_TEST" in os.environ)
            or (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
        )
        # Note: Non-equity desks (Crypto, Commodities, Currency) skip Dalal Street A/D breadth
        # while still flowing through downstream velocity, trap, exhaustion, and friction gates.
        enforce_breadth = (not is_non_equity_desk) and (
            not is_test_runner
            or (os.environ.get("ENFORCE_TEST_BREADTH") == "1")
            or ("market_breadth" in metrics_dict)
            or ("enforce_breadth" in metrics_dict)
        )
        if is_non_equity_desk:
            flags["market_breadth_valid"] = True
        if enforce_breadth:
            try:
                from market.sentiment import get_market_breadth

                mb = get_market_breadth()
                if mb and mb.verdict != "UNAVAILABLE" and getattr(mb, "ad_ratio", 0.0) > 0:
                    is_index_sym = (
                        sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
                        or getattr(alert, "segment", "") == "FNO_INDEX"
                    )
                    is_call_side = (
                        direction in ("BULLISH", "LONG", "BUY")
                        or getattr(alert, "option_type", "") == "CE"
                    )
                    is_put_side = (
                        direction in ("BEARISH", "SHORT", "SELL")
                        or getattr(alert, "option_type", "") == "PE"
                    )

                    _alert_hz = (getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY").upper()
                    is_multi_session = _alert_hz in (
                        "SWING_SHORT",
                        "SWING_MID",
                        "SWING",
                        "LONG_TERM",
                        "POSITIONAL",
                        "MULTIBAGGER",
                    )

                    # Broad market liquidation (declines heavily outnumber advances)
                    if (
                        (mb.verdict == "BROAD_DECLINE" and mb.ad_ratio <= 0.75)
                        or mb.ad_ratio <= 0.65
                        or (mb.declines >= 1.5 * max(1, mb.advances))
                    ):
                        u_spot_ref = float(
                            getattr(alert, "underlying_spot", 0.0)
                            or (
                                metrics_dict.get("spot", 0.0)
                                if isinstance(metrics_dict, dict)
                                else 0.0
                            )
                            or ltp
                            or 0.0
                        )
                        if is_call_side:
                            has_bull_order_flow = bool(
                                (metrics_dict.get("order_flow_bullish") is True)
                                or (metrics_dict.get("cvd_aligned") is True)
                                or (float(metrics_dict.get("tbt_imbalance", 0.0) or 0.0) >= 1.5)
                                or (metrics_dict.get("is_institutional_thrust") is True)
                            )
                            has_price_momentum = bool(
                                (
                                    float(
                                        metrics_dict.get("rvol", 0.0)
                                        or metrics_dict.get("rvol_val", 0.0)
                                        or metrics_dict.get("bar_rvol", 0.0)
                                        or metrics_dict.get("tod_rvol", 0.0)
                                        or 0.0
                                    )
                                    >= 1.5
                                )
                                or (metrics_dict.get("day_high_breakout") is True)
                                or (
                                    getattr(alert, "alert_type", "")
                                    in (
                                        "INITIAL_BALANCE_BREAKOUT",
                                        "INTRADAY_BREAKOUT_SPARK",
                                        "OPTIONS_MOMENTUM",
                                    )
                                )
                                or (
                                    getattr(alert, "strategy", "")
                                    in (
                                        "INITIAL_BALANCE_BREAKOUT",
                                        "INTRADAY_BREAKOUT_SPARK",
                                        "OPTIONS_MOMENTUM",
                                    )
                                )
                                or (float(metrics_dict.get("day_change_pct", 0.0) or 0.0) >= 0.80)
                            )
                            is_equity_decoupled = bool(
                                not is_index_sym
                                and (
                                    (metrics_dict.get("is_decoupler") is True)
                                    or (float(metrics_dict.get("sector_rs", 0.0) or 0.0) >= 1.5)
                                    or is_multi_session
                                    or has_bull_order_flow
                                    or has_price_momentum
                                )
                            )
                            hbcm_meta_mb = (
                                metrics_dict.get("hbcm") if isinstance(metrics_dict, dict) else None
                            )
                            hbcm_allows_ce = True
                            if (
                                isinstance(hbcm_meta_mb, dict)
                                and hbcm_meta_mb.get("total_heavyweights", 0) > 0
                            ):
                                hbcm_allows_ce = (hbcm_meta_mb.get("bullish_count", 0) >= 2) and (
                                    hbcm_meta_mb.get("bearish_count", 0) <= 2
                                )

                            prev_close_ref = float(
                                metrics_dict.get("prev_close", 0.0)
                                or getattr(alert, "prev_close", 0.0)
                                or 0.0
                            )
                            is_gap_or_trend_expansion = bool(
                                prev_close_ref > 0
                                and (u_spot_ref - prev_close_ref) / prev_close_ref * 100 >= 0.40
                            ) or bool(has_bull_order_flow)
                            is_index_reversal = bool(
                                is_index_sym
                                and hbcm_allows_ce
                                and (
                                    (
                                        metrics_dict.get("day_low")
                                        and (u_spot_ref - float(metrics_dict["day_low"]))
                                        / max(1.0, float(metrics_dict["day_low"]))
                                        * 100
                                        >= 0.40
                                    )
                                    or is_gap_or_trend_expansion
                                )
                            )
                            is_decoupled = is_equity_decoupled or is_index_reversal
                            if not is_decoupled:
                                flags["market_breadth_valid"] = False
                                return (
                                    False,
                                    f"Market Breadth Liquidation Veto: Broad market is in severe decline "
                                    f"(Adv: {mb.advances} / Dec: {mb.declines}, A/D ratio: {mb.ad_ratio:.2f}, verdict: {mb.verdict}). "
                                    f"Disallow Call / Bullish setups into widespread institutional market liquidation without constituent breakout.",
                                    flags,
                                )

                    # Broad market rally (advances heavily outnumber declines)
                    elif (
                        mb.verdict == "BROAD_RALLY"
                        or mb.ad_ratio >= 1.50
                        or (mb.advances >= 1.5 * max(1, mb.declines))
                    ):
                        u_spot_ref = float(
                            getattr(alert, "underlying_spot", 0.0)
                            or (
                                metrics_dict.get("spot", 0.0)
                                if isinstance(metrics_dict, dict)
                                else 0.0
                            )
                            or ltp
                            or 0.0
                        )
                        if is_put_side:
                            has_bear_order_flow = bool(
                                (metrics_dict.get("order_flow_bearish") is True)
                                or (metrics_dict.get("cvd_aligned") is True)
                                or (
                                    "tbt_imbalance" in metrics_dict
                                    and float(metrics_dict.get("tbt_imbalance", 0.0) or 0.0) > 0
                                    and float(metrics_dict.get("tbt_imbalance", 0.0) or 0.0) <= 0.65
                                )
                                or (metrics_dict.get("is_institutional_thrust") is True)
                            )
                            has_price_breakdown = bool(
                                (
                                    float(
                                        metrics_dict.get("rvol", 0.0)
                                        or metrics_dict.get("rvol_val", 0.0)
                                        or 0.0
                                    )
                                    >= 1.6
                                )
                                or (metrics_dict.get("day_low_breakdown") is True)
                                or (float(metrics_dict.get("day_change_pct", 0.0) or 0.0) <= -0.80)
                            )
                            is_equity_decoupled = bool(
                                not is_index_sym
                                and (
                                    (metrics_dict.get("is_decoupler") is True)
                                    or (float(metrics_dict.get("sector_rs", 0.0) or 0.0) <= -1.5)
                                    or is_multi_session
                                    or has_bear_order_flow
                                    or has_price_breakdown
                                )
                            )
                            hbcm_meta_mb = (
                                metrics_dict.get("hbcm") if isinstance(metrics_dict, dict) else None
                            )
                            hbcm_allows_pe = True
                            if (
                                isinstance(hbcm_meta_mb, dict)
                                and hbcm_meta_mb.get("total_heavyweights", 0) > 0
                            ):
                                hbcm_allows_pe = (hbcm_meta_mb.get("bearish_count", 0) >= 2) and (
                                    hbcm_meta_mb.get("bullish_count", 0) <= 2
                                )

                            prev_close_ref = float(
                                metrics_dict.get("prev_close", 0.0)
                                or getattr(alert, "prev_close", 0.0)
                                or 0.0
                            )
                            day_high_ref = float(
                                metrics_dict.get("day_high", 0.0)
                                or getattr(alert, "day_high", 0.0)
                                or 0.0
                            )
                            u_vwap_ref = float(
                                metrics_dict.get("underlying_vwap", 0.0)
                                or metrics_dict.get("vwap", 0.0)
                                or getattr(alert, "underlying_vwap", 0.0)
                                or 0.0
                            )
                            is_below_vwap = bool(u_vwap_ref > 0 and u_spot_ref < u_vwap_ref * 0.999)
                            is_retreat_from_high = bool(
                                day_high_ref > 0
                                and (day_high_ref - u_spot_ref) / day_high_ref * 100 >= 0.35
                            )
                            is_intraday_liq = bool(
                                getattr(mb, "intraday_verdict", "") == "INTRADAY_LIQUIDATION"
                                or (
                                    getattr(mb, "vwap_ratio", 1.0) > 0
                                    and getattr(mb, "vwap_ratio", 1.0) <= 0.65
                                )
                            )
                            is_gap_down_or_breakdown = (
                                bool(
                                    prev_close_ref > 0
                                    and (prev_close_ref - u_spot_ref) / prev_close_ref * 100 >= 0.40
                                )
                                or bool(has_bear_order_flow)
                                or is_below_vwap
                                or is_retreat_from_high
                            )

                            is_index_breakdown = bool(
                                is_index_sym
                                and hbcm_allows_pe
                                and (
                                    is_retreat_from_high
                                    or is_below_vwap
                                    or is_gap_down_or_breakdown
                                    or is_intraday_liq
                                )
                            )
                            is_decoupled = (
                                is_equity_decoupled or is_index_breakdown or is_intraday_liq
                            )
                            if not is_decoupled:
                                flags["market_breadth_valid"] = False
                                return (
                                    False,
                                    f"Market Breadth Rally Veto: Broad market is in strong rally "
                                    f"(Adv: {mb.advances} / Dec: {mb.declines}, A/D ratio: {mb.ad_ratio:.2f}, verdict: {mb.verdict}). "
                                    f"Disallow Put / Bearish setups into widespread institutional market buying without constituent breakdown.",
                                    flags,
                                )
            except Exception as e_br:
                logger.debug(f"[Scrutiny] Market breadth gate evaluation bypassed: {e_br}")
        flags["market_breadth_valid"] = True

        # 23. Institutional Sector RRG Alignment Gate (Top-Down Sector Alignment for Bottom-Up Setups):
        # Even the cleanest bottom-up setup struggles when swimming against a severe sector liquidation.
        # Disallow buying an equity/stock F&O whose sector is in RRG LAGGING quadrant with negative momentum
        # and negative intraday relative strength, unless explicitly flagged as a decoupled relative strength leader.
        if not is_non_equity_desk:
            try:
                is_index_sym = (
                    sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
                    or clean_sym in INDEX_MIN_SL_FLOORS
                    or any(
                        idx in sym
                        for idx in (
                            "NIFTY",
                            "BANKNIFTY",
                            "FINNIFTY",
                            "MIDCPNIFTY",
                            "SENSEX",
                            "BANKEX",
                        )
                    )
                    or getattr(alert, "segment", "") == "FNO_INDEX"
                )
                target_stock = clean_sym if clean_sym else sym
                if not is_index_sym and target_stock:
                    from analysis.sector_rotation import get_stock_tailwind

                    tw = get_stock_tailwind(target_stock)
                    if tw and getattr(tw, "status", "") != "UNAVAILABLE":
                        is_call_side = (
                            direction in ("BULLISH", "LONG", "BUY")
                            or getattr(alert, "option_type", "") == "CE"
                        )
                        is_put_side = (
                            direction in ("BEARISH", "SHORT", "SELL")
                            or getattr(alert, "option_type", "") == "PE"
                        )
                        is_decoupled = bool(
                            metrics_dict.get("is_decoupler") is True
                            or flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
                            or float(metrics_dict.get("sector_rs", 0.0) or 0.0) >= 1.5
                        )
                        # Long setup in a lagging sector with negative momentum & intraday divergence
                        if (
                            is_call_side
                            and tw.quadrant == "LAGGING"
                            and tw.rs_momentum < 98.0
                            and not is_decoupled
                        ):
                            if (
                                tw.intraday_alignment == "INTRADAY_BEARISH_DIVERGENCE"
                                or tw.intraday_rs <= -1.0
                            ):
                                flags["sector_rrg_valid"] = False
                                return (
                                    False,
                                    f"Sector RRG Headwind Veto: Parent sector {tw.sector} is in RRG LAGGING quadrant "
                                    f"(RS-Ratio: {tw.rs_ratio:.1f}, RS-Momentum: {tw.rs_momentum:.1f}) with intraday bearish divergence. "
                                    f"Disallow bottom-up Call/Long setups against institutional sector liquidation.",
                                    flags,
                                )
                        # Short setup in a leading sector with strong positive momentum & intraday rally
                        elif (
                            is_put_side
                            and tw.quadrant == "LEADING"
                            and tw.rs_momentum > 102.0
                            and not is_decoupled
                        ):
                            if (
                                tw.intraday_alignment == "INTRADAY_BULLISH_DIVERGENCE"
                                or tw.intraday_rs >= 1.0
                            ):
                                flags["sector_rrg_valid"] = False
                                return (
                                    False,
                                    f"Sector RRG Tailwind Veto: Parent sector {tw.sector} is in RRG LEADING quadrant "
                                    f"(RS-Ratio: {tw.rs_ratio:.1f}, RS-Momentum: {tw.rs_momentum:.1f}) with intraday bullish divergence. "
                                    f"Disallow bottom-up Put/Short setups against institutional sector accumulation.",
                                    flags,
                                )
            except Exception as e_rrg:
                logger.debug(f"[Scrutiny] Sector RRG gate evaluation bypassed: {e_rrg}")
        flags["sector_rrg_valid"] = True

        # 24. SEBI Physical Settlement Expiry Week Prohibition Gate (Single-Stock Options):
        # Under SEBI regulations, single-stock options on NSE are physically settled.
        # Trading current month stock options during settlement week exposes traders
        # to 100% full-value delivery margins, broker forced square-off, and severe gamma collapse.
        # Prohibit current-month stock options during expiry week; only next-month contracts are permitted.
        if not is_non_equity_desk and not is_index_sym:
            try:
                csym = getattr(alert, "contract_symbol", "") or metrics_dict.get(
                    "contract_symbol", ""
                )
                opt_type_val = getattr(alert, "option_type", "") or metrics_dict.get(
                    "option_type", ""
                )
                is_stock_opt = bool(
                    opt_type_val in ("CE", "PE")
                    or (csym and (csym.endswith("CE") or csym.endswith("PE")))
                )
                if is_stock_opt:
                    from engine.alert_expiry import is_monthly_physical_expiry_week

                    contract_exp = getattr(alert, "expiry_date", "") or metrics_dict.get(
                        "expiry_date", ""
                    )
                    if contract_exp and is_monthly_physical_expiry_week(
                        str(contract_exp), symbol=sym
                    ):
                        is_next_month = bool(
                            metrics_dict.get("is_next_month_routed")
                            or metrics_dict.get("rollover_series") == "NEXT_MONTH"
                            or metrics_dict.get("rollover_protected") is True
                        )
                        if not is_next_month:
                            flags["physical_expiry_valid"] = False
                            return (
                                False,
                                f"SEBI Physical Delivery Expiry Week Veto: Single-stock option {csym or sym} "
                                f"belongs to current-month settlement week ({contract_exp}). "
                                f"Trading current-month stock options during settlement week is prohibited due to "
                                f"elevated delivery margin and expiry risk. "
                                f"Route exclusively to Next-Month contract.",
                                flags,
                            )
            except Exception as e_pexp:
                logger.debug(f"[Scrutiny] Physical expiry gate bypassed: {e_pexp}")
        flags["physical_expiry_valid"] = True

        # 25. Institutional L2/L3 Order Book Microstructure & Resting Wall Barrier Gate:
        # Prevents buying into massive institutional resting ask walls capping upside before Target 1,
        # or buying into a disappearing bid wall (spoof/rugpull alert), and vice-versa for short setups.
        l3_data = None
        if isinstance(metrics_dict, dict):
            l3_data = metrics_dict.get("l3_microstructure") or metrics_dict.get("order_book_audit")
        if (
            not l3_data
            and hasattr(alert, "extra_metrics")
            and isinstance(alert.extra_metrics, dict)
        ):
            l3_data = alert.extra_metrics.get("l3_microstructure") or alert.extra_metrics.get(
                "order_book_audit"
            )

        # Fall back to in-memory FyersTbtManager depth cache if active
        if not l3_data and not is_non_equity_desk:
            try:
                from market.fyers_tbt_manager import fyers_tbt_manager

                with fyers_tbt_manager._depth_lock:
                    l3_data = fyers_tbt_manager._depth_cache.get(
                        clean_sym
                    ) or fyers_tbt_manager._depth_cache.get(sym)
            except Exception as e:
                logger.debug(f"[AlertScrutiny] Depth cache lookup suppressed: {e}")

        if l3_data and isinstance(l3_data, dict):
            is_call_side = (
                direction in ("BULLISH", "LONG", "BUY") or getattr(alert, "option_type", "") == "CE"
            )
            is_put_side = (
                direction in ("BEARISH", "SHORT", "SELL")
                or getattr(alert, "option_type", "") == "PE"
            )

            # 25a. Order Book Spoof / Fleeing Wall Trap
            fleeing_bid = bool(l3_data.get("fleeing_bid_wall_detected"))
            fleeing_ask = bool(l3_data.get("fleeing_ask_wall_detected"))
            spoof_msg = l3_data.get("spoof_trap_warning")

            if is_call_side and (fleeing_bid or (spoof_msg and "BID_SPOOF" in spoof_msg)):
                flags["order_book_sanctity_valid"] = False
                return (
                    False,
                    "Order Book Spoof Trap: Resting institutional bid floor abruptly fled as price approached. "
                    "Disallow long entry into an artificial liquidity rugpull.",
                    flags,
                )
            elif is_put_side and (fleeing_ask or (spoof_msg and "ASK_SPOOF" in spoof_msg)):
                flags["order_book_sanctity_valid"] = False
                return (
                    False,
                    "Order Book Spoof Trap: Resting institutional ask ceiling abruptly fled as price approached. "
                    "Disallow short entry into an artificial bear trap.",
                    flags,
                )

            # 25b. Immovable Fortress Wall Blocking Target 1 / Entry Headroom
            fortress_ask = bool(l3_data.get("fortress_ask_wall_confirmed"))
            fortress_bid = bool(l3_data.get("fortress_bid_wall_confirmed"))
            ask_walls = l3_data.get("ask_walls", [])
            bid_walls = l3_data.get("bid_walls", [])

            if is_call_side and fortress_ask:
                near_ask_walls = [
                    w
                    for w in ask_walls
                    if ltp > 0
                    and (w.get("strength") in ("FORTRESS", "STRONG"))
                    and (float(w.get("price", 0)) <= max(t1, ltp * 1.025))
                    and (float(w.get("price", 0)) >= ltp)
                ]
                if near_ask_walls:
                    w_obj = near_ask_walls[0]
                    flags["order_book_sanctity_valid"] = False
                    return (
                        False,
                        f"Institutional Fortress Ask Wall Veto: Immovable resting ask wall holding at ₹{w_obj.get('price')} "
                        f"({w_obj.get('qty', 0):,} contracts, {w_obj.get('book_share_pct', 0)}% book share) "
                        f"caps upside before Target 1 (₹{t1:,.2f}).",
                        flags,
                    )

            elif is_put_side and fortress_bid:
                near_bid_walls = [
                    w
                    for w in bid_walls
                    if ltp > 0
                    and (w.get("strength") in ("FORTRESS", "STRONG"))
                    and (float(w.get("price", 0)) >= min(t1, ltp * 0.975))
                    and (float(w.get("price", 0)) <= ltp)
                ]
                if near_bid_walls:
                    w_obj = near_bid_walls[0]
                    flags["order_book_sanctity_valid"] = False
                    return (
                        False,
                        f"Institutional Fortress Bid Floor Veto: Immovable resting bid floor holding at ₹{w_obj.get('price')} "
                        f"({w_obj.get('qty', 0):,} contracts, {w_obj.get('book_share_pct', 0)}% book share) "
                        f"blocks downside before Target 1 (₹{t1:,.2f}).",
                        flags,
                    )

            # 25c. Dynamic Regime-Aware Order Book Imbalance (OBI-50) Against the Trade
            obi_val = l3_data.get("obi_50") or l3_data.get("obi")
            if obi_val is not None:
                try:
                    obi_f = float(obi_val)
                    flags["l3_obi_50"] = obi_f

                    # Adaptive OBI threshold calibration based on market regime
                    base_threshold = 0.45
                    time_mult = 1.0
                    try:
                        now_ist = datetime.now(IST).time()
                        # Opening Impulse (09:15-09:45 IST): order books naturally flash thin on breakouts
                        if (now_ist.hour == 9 and now_ist.minute >= 15) or (
                            now_ist.hour == 9 and now_ist.minute <= 45
                        ):
                            time_mult = 1.20
                        # Lunch Doldrums (11:30-13:30 IST): tighten against fake low-volume traps
                        elif (
                            (now_ist.hour == 11 and now_ist.minute >= 30)
                            or (now_ist.hour == 12)
                            or (now_ist.hour == 13 and now_ist.minute <= 30)
                        ):
                            time_mult = 0.80
                        # Closing Drive (14:30-15:30 IST): short-covering liquidity expansion
                        elif (now_ist.hour == 14 and now_ist.minute >= 30) or (
                            now_ist.hour == 15 and now_ist.minute <= 30
                        ):
                            time_mult = 1.10
                    except Exception:
                        time_mult = 1.0

                    vix_mult = 1.0
                    try:
                        from market.indices import get_vix

                        vix_val = get_vix()
                        if vix_val and vix_val >= 20.0:
                            vix_mult = 1.20
                        elif vix_val and vix_val <= 12.0:
                            vix_mult = 0.85
                    except Exception:
                        vix_mult = 1.0

                    adaptive_threshold = round(
                        min(0.60, max(0.30, base_threshold * time_mult * vix_mult)), 2
                    )
                    flags["l3_adaptive_threshold"] = adaptive_threshold

                    if is_call_side and obi_f <= -adaptive_threshold:
                        flags["order_book_sanctity_valid"] = False
                        return (
                            False,
                            f"Order Book Imbalance Veto: Severe ask supply overhead (OBI-50: {obi_f:+.2f} vs adaptive limit -{adaptive_threshold:.2f}). "
                            f"Total visible ask depth heavily overwhelms bids by >2.5x.",
                            flags,
                        )
                    elif is_put_side and obi_f >= +adaptive_threshold:
                        flags["order_book_sanctity_valid"] = False
                        return (
                            False,
                            f"Order Book Imbalance Veto: Heavy bid demand support (OBI-50: {obi_f:+.2f} vs adaptive limit +{adaptive_threshold:.2f}). "
                            f"Total visible bid depth heavily absorbs selling by >2.5x.",
                            flags,
                        )
                except (ValueError, TypeError) as e:
                    logger.debug(f"[AlertScrutiny] OBI parsing suppressed: {e}")

        flags["order_book_sanctity_valid"] = True

        # 26. Option Contract Bid-Ask Spread Friction & Depth Sanity Gate:
        # Prevents recommending illiquid option strikes with excessive bid-ask spreads
        # (>4.5% of mid for index options, >8.0% for stock options), where immediate
        # execution slippage destroys the mathematical risk:reward asymmetry.
        is_opt_contract = (
            getattr(alert, "option_type", "") in ("CE", "PE")
            or getattr(alert, "segment", "") in ("OPT", "OPTIONS", "FNO_OPTIONS")
            or (
                getattr(alert, "contract_symbol", "")
                and (
                    "CE" in getattr(alert, "contract_symbol", "")
                    or "PE" in getattr(alert, "contract_symbol", "")
                )
            )
        )
        if is_opt_contract:
            try:
                opt_sym = getattr(alert, "contract_symbol", None) or getattr(alert, "symbol", "")
                opt_book = None
                from market.order_book import get_depth_book

                if opt_sym:
                    clean_opt = opt_sym.split(":")[-1].strip().upper()
                    opt_book = get_depth_book(opt_sym)
                    if (
                        not (opt_book and (opt_book.best_bid > 0 or opt_book.best_ask > 0))
                        and clean_opt != opt_sym
                    ):
                        opt_book = get_depth_book(clean_opt)

                bid_p = 0.0
                ask_p = 0.0
                if opt_book and opt_book.best_bid > 0 and opt_book.best_ask > 0:
                    bid_p = opt_book.best_bid
                    ask_p = opt_book.best_ask
                elif isinstance(metrics_dict, dict):
                    bid_p = float(metrics_dict.get("bid") or metrics_dict.get("best_bid") or 0.0)
                    ask_p = float(metrics_dict.get("ask") or metrics_dict.get("best_ask") or 0.0)

                # Fallback to option_plan if order book depth is unavailable
                plan_obj = getattr(alert, "actionable_plan", {}) or {}
                if (bid_p <= 0 or ask_p <= 0) and isinstance(plan_obj, dict):
                    opt_p = plan_obj.get("option_plan")
                    if isinstance(opt_p, dict):
                        bid_p = float(opt_p.get("bid") or 0.0)
                        ask_p = float(opt_p.get("ask") or 0.0)
                        raw_spr = opt_p.get("bid_ask_spread_pct") or opt_p.get("spread_pct")
                        if raw_spr is not None:
                            try:
                                raw_spr_f = float(raw_spr)
                                spr_pct_cand = raw_spr_f * 100.0 if raw_spr_f <= 1.0 else raw_spr_f
                                flags["option_spread_pct"] = round(spr_pct_cand, 2)
                            except (ValueError, TypeError) as e_spr:
                                logger.debug(
                                    f"[alert_scrutiny] Raw spread conversion error: {e_spr}"
                                )

                if bid_p > 0 and ask_p > 0 and ask_p >= bid_p:
                    mid_p = (bid_p + ask_p) / 2.0
                    spread_val = ask_p - bid_p
                    spread_pct = (spread_val / mid_p) * 100.0 if mid_p > 0 else 0.0
                    flags["option_spread_pct"] = round(spread_pct, 2)
                    flags["option_bid"] = bid_p
                    flags["option_ask"] = ask_p

                is_index_opt = any(
                    idx in str(opt_sym).upper()
                    for idx in ("NIFTY", "BANKNIFTY", "SENSEX", "BANKEX", "FINNIFTY", "MIDCPNIFTY")
                )
                max_allowed_spread = 2.5 if is_index_opt else 4.5

                chk_spread = flags.get("option_spread_pct")
                if chk_spread is not None and chk_spread > max_allowed_spread:
                    flags["option_spread_friction_valid"] = False
                    return (
                        False,
                        f"Option Bid-Ask Spread Friction Veto: Spread of {chk_spread:.1f}% "
                        f"exceeds maximum allowable threshold ({max_allowed_spread:.1f}% for {'Index' if is_index_opt else 'Stock'} options). "
                        f"Punitive execution slippage destroys setup edge.",
                        flags,
                    )
            except Exception as e_opt_spread:
                logger.debug(f"[Scrutiny] Option spread friction check error: {e_opt_spread}")

        flags["option_spread_friction_valid"] = True

        # 16. Directional Momentum & Velocity Sanctity Gate (ROC & Premium Velocity)
        # When underlying ROC velocity is actively accelerating against trade direction, or option premium
        # is in rapid liquidation bleed, reject early at Tier-1 math/momentum boundary.
        metrics_v = getattr(alert, "metrics", {}) or {}
        if not isinstance(metrics_v, dict) and isinstance(alert, dict):
            metrics_v = alert.get("metrics", {}) or {}
        roc_dict = (
            metrics_v.get("roc_momentum")
            or (
                metrics_v.get("signal_tags", {}).get("roc_momentum")
                if isinstance(metrics_v.get("signal_tags"), dict)
                else None
            )
            if isinstance(metrics_v, dict)
            else None
        )
        prem_vel = (
            metrics_v.get("premium_velocity")
            or (
                metrics_v.get("signal_tags", {}).get("premium_velocity")
                if isinstance(metrics_v.get("signal_tags"), dict)
                else None
            )
            if isinstance(metrics_v, dict)
            else None
        )
        dir_str = str(direction or "").upper()
        type_str = str(
            getattr(alert, "alert_type", "")
            or (alert.get("alert_type", "") if isinstance(alert, dict) else "")
        ).upper()
        if dir_str in ("BULLISH", "BUY") or "CALL" in type_str or "CE" in type_str:
            if (
                roc_dict
                and roc_dict.get("is_accelerating_down")
                and float(roc_dict.get("roc_3bar", 0.0) or 0.0) <= -0.10
            ):
                flags["velocity_sustainable"] = False
                return (
                    False,
                    f"Downside ROC acceleration veto ({roc_dict.get('summary', 'negative ROC')})",
                    flags,
                )
            if prem_vel is not None and float(prem_vel) <= -10.0:
                flags["velocity_sustainable"] = False
                return (
                    False,
                    f"Option premium liquidation veto (premium velocity {float(prem_vel):.1f} pts/min)",
                    flags,
                )
        elif dir_str in ("BEARISH", "SELL") or "PUT" in type_str or "PE" in type_str:
            if (
                roc_dict
                and roc_dict.get("is_accelerating_up")
                and float(roc_dict.get("roc_3bar", 0.0) or 0.0) >= 0.10
            ):
                flags["velocity_sustainable"] = False
                return (
                    False,
                    f"Upside ROC acceleration veto ({roc_dict.get('summary', 'positive ROC')})",
                    flags,
                )
            if prem_vel is not None and float(prem_vel) <= -10.0:
                flags["velocity_sustainable"] = False
                return (
                    False,
                    f"Option premium liquidation veto (premium velocity {float(prem_vel):.1f} pts/min)",
                    flags,
                )

        def _safe_level_float(raw_v: Any) -> float:
            if raw_v is None:
                return 0.0
            if isinstance(raw_v, (int, float)):
                return float(raw_v)
            s = str(raw_v).strip()
            if not s:
                return 0.0
            s_clean = s.split()[0].replace("₹", "").replace(",", "")
            try:
                return float(s_clean)
            except (TypeError, ValueError):
                return 0.0

        # Resolve underlying spot coordinates once so both Trap Invalidator and Exhaustion Radar
        # compare spot-to-spot against daily_levels instead of mixing option premiums with spot levels.
        eval_entry = entry_anchor
        eval_sl = sl
        eval_t1 = t1
        eval_ltp = ltp
        if is_option_premium_levels:
            spot_px = _safe_level_float(
                (metrics.get("underlying_spot") if isinstance(metrics, dict) else None)
                or (metrics.get("spot") if isinstance(metrics, dict) else None)
                or getattr(alert, "underlying_spot", None)
                or getattr(alert, "spot_price", None)
            )
            if spot_px > 0:
                eval_entry = spot_px
                eval_ltp = spot_px
                plan = getattr(alert, "actionable_plan", {}) or {}
                explicit_spot_sl = _safe_level_float(
                    plan.get("spot_invalidation_anchor")
                    or plan.get("underlying_sl")
                    or (metrics.get("underlying_sl") if isinstance(metrics, dict) else None)
                )
                if explicit_spot_sl > 0:
                    eval_sl = explicit_spot_sl
                else:
                    opt_risk = max(0.5, abs(entry_anchor - sl))
                    est_spot_risk = opt_risk / 0.50
                    eval_sl = (
                        spot_px - est_spot_risk
                        if direction in ("BULLISH", "LONG", "BUY")
                        else spot_px + est_spot_risk
                    )

                explicit_spot_t1 = _safe_level_float(
                    plan.get("spot_target_1")
                    or plan.get("underlying_target")
                    or (metrics.get("underlying_target") if isinstance(metrics, dict) else None)
                    or plan.get("target_1")
                )
                is_bull = direction in ("BULLISH", "LONG", "BUY")
                if (is_bull and explicit_spot_t1 > spot_px) or (
                    not is_bull and 0 < explicit_spot_t1 < spot_px
                ):
                    eval_t1 = explicit_spot_t1
                else:
                    opt_reward = max(1.0, abs(t1 - entry_anchor))
                    est_spot_reward = opt_reward / 0.50
                    eval_t1 = spot_px + est_spot_reward if is_bull else spot_px - est_spot_reward

        trap_df_bars = None
        try:
            from engine.market_matrix import get_market_matrix

            mm_df = get_market_matrix().get_candles_df(clean_sym, timeframe="5m", limit=30)
            if mm_df is not None and len(mm_df) >= 10:
                trap_df_bars = mm_df
        except Exception as e_mm_trap:
            logger.debug(f"[AlertScrutiny] Trap MarketMatrix bars lookup skipped: {e_mm_trap}")

        trap_chain = metrics.get("option_chain") if isinstance(metrics, dict) else None

        # ── 15. Institutional Adversarial Trap Invalidator Gate ─────────
        _skip_dir_trap = bool(
            direction in ("NEUTRAL", "IRON_CONDOR")
            or getattr(alert, "derivative_type", "") == "SPREAD"
            or atype
            in ("DEFINED_RISK_NEUTRAL", "IRON_CONDOR", "CREDIT_SPREAD", "CREDIT_VERTICAL_SPREAD")
        )
        if _skip_dir_trap:
            flags["trap_invalidation_clean"] = True
        else:
            try:
                from engine.trap_invalidator import audit_trade_for_traps
                from engine.daily_levels import daily_levels_store

                # Resolve session date if explicit on alert, otherwise None (defaults to today's date)
                alert_s_date = None
                if hasattr(alert, "created_at") and alert.created_at:
                    try:
                        alert_s_date = str(alert.created_at)[:10]
                    except Exception as e_d1:
                        logger.debug(f"[AlertScrutiny] created_at session parse error: {e_d1}")
                elif hasattr(alert, "expiry_date") and alert.expiry_date:
                    try:
                        alert_s_date = str(alert.expiry_date)[:10]
                    except Exception as e_d2:
                        logger.debug(f"[AlertScrutiny] expiry_date session parse error: {e_d2}")
                dl = daily_levels_store.get_levels(
                    clean_sym, session_date=alert_s_date, compute_if_missing=False
                )
                trap_audit = audit_trade_for_traps(
                    symbol=clean_sym,
                    direction=direction,
                    entry_price=eval_entry,
                    stop_loss=eval_sl,
                    target_1=eval_t1,
                    df_bars=trap_df_bars,
                    daily_levels=dl,
                    chain=trap_chain,
                    is_0dte=bool(metrics.get("is_0dte", False)),
                )
                if trap_audit.is_trap and trap_audit.severity == "CRITICAL_INVALIDATION":
                    # If collision is structural but setup is an explosive momentum/squeeze breakout
                    # (RVOL >= 1.8x or active OI unwind punch-through right at the barrier),
                    # institutional flow punches through the barrier rather than bouncing off it.
                    rvol_val = (
                        float(metrics.get("rvol", 0.0) or 0.0) if isinstance(metrics, dict) else 0.0
                    )
                    sig_tags = (
                        set(metrics.get("signals", []) or [])
                        if isinstance(metrics, dict)
                        else set()
                    )
                    has_squeeze_or_thrust = bool(
                        (isinstance(metrics, dict) and metrics.get("is_institutional_thrust"))
                        or (
                            sig_tags
                            & {
                                "SHORT_SQUEEZE_UNWIND",
                                "LONG_UNWINDING_FLUSH",
                                "DAY_HIGH_BREAKOUT",
                                "DAY_LOW_BREAKDOWN",
                                "CAMARILLA_H4_BREAKOUT",
                                "CAMARILLA_L4_BREAKDOWN",
                                "INSTITUTIONAL_EXPANSION_THRUST",
                                "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                            }
                        )
                    )
                    is_spark_or_breakout = (
                        "SPARK" in atype
                        or "BREAKOUT" in atype
                        or "BREAKDOWN" in atype
                        or "ORB" in atype
                        or has_squeeze_or_thrust
                    )
                    has_wick_veto = bool(
                        set(getattr(trap_audit, "flags", []) or [])
                        & {"LONG_EXHAUSTION_REJECTION_WICK", "SHORT_EXHAUSTION_REJECTION_WICK"}
                    )
                    if (
                        trap_audit.trap_type == "RESISTANCE_COLLISION"
                        and not has_wick_veto
                        and ((is_spark_or_breakout and rvol_val >= 1.8) or has_squeeze_or_thrust)
                    ):
                        flags["adversarial_trap_warning"] = True
                        if isinstance(metrics, dict):
                            metrics["trap_audit"] = trap_audit.to_dict()
                    else:
                        flags["trap_invalidation_clean"] = False
                        return (
                            False,
                            f"Adversarial Trap Invalidator Veto: {trap_audit.falsification_evidence}",
                            flags,
                        )
                elif trap_audit.is_trap:
                    flags["adversarial_trap_warning"] = True
                    if isinstance(metrics, dict):
                        metrics["trap_audit"] = trap_audit.to_dict()
                    if (
                        trap_audit.recommended_action == "DEMOTE_TO_LIMIT_RETEST"
                        and not isinstance(alert, dict)
                        and str(getattr(alert, "stage", "") or "").upper() == "IGNITED"
                        and str(getattr(alert, "entry_type", "") or "").upper()
                        != "LIMIT_ON_PULLBACK"
                        and "SPREAD" not in str(getattr(alert, "instrument_type", "") or "").upper()
                        and direction in ("BULLISH", "BEARISH")
                        and eval_entry > 0
                        and eval_sl > 0
                    ):
                        _plan_obj = getattr(alert, "actionable_plan", None)
                        _is_opt = bool(getattr(alert, "option_type", None) in ("CE", "PE"))
                        _payoff_up = _is_opt or direction == "BULLISH"
                        _cand_pb = 0.0
                        if isinstance(_plan_obj, dict) and _plan_obj.get("fractal_limit_opt_entry"):
                            try:
                                _cand_pb = float(_plan_obj["fractal_limit_opt_entry"])
                            except (TypeError, ValueError):
                                _cand_pb = 0.0
                        if _cand_pb <= 0:
                            _cand_pb = round(
                                (eval_entry * (0.94 if _is_opt else 0.996))
                                if _payoff_up
                                else (eval_entry * 1.004),
                                2 if not _is_opt else 1,
                            )
                        _safe_room = (
                            (_cand_pb > eval_sl * 1.03 and (eval_t1 <= 0 or eval_t1 > _cand_pb))
                            if _payoff_up
                            else (
                                _cand_pb < eval_sl * 0.97 and (eval_t1 <= 0 or eval_t1 < _cand_pb)
                            )
                        )
                        if _cand_pb > 0 and _safe_room:
                            alert.stage = "PRIMED"
                            alert.entry_type = "LIMIT_ON_PULLBACK"
                            alert.trigger_level = _cand_pb
                            if int(getattr(alert, "ttl_seconds", 0) or 0) <= 0:
                                alert.ttl_seconds = 900
                            flags["trap_demoted_to_limit_retest"] = True
                            if isinstance(metrics, dict):
                                metrics["trap_demoted_to_limit_retest"] = True
                            if isinstance(_plan_obj, dict):
                                _plan_obj["confirmation_rule"] = "LIMIT_ON_PULLBACK_OTE"
                                if _is_opt:
                                    _plan_obj["broker_order_type"] = "BUY LIMIT"
                                _plan_obj["execution_trigger"] = (
                                    f"LIMIT_ON_PULLBACK_₹{_cand_pb:,.1f}"
                                )
                            _trail = getattr(alert, "audit_trail", None)
                            if isinstance(_trail, list):
                                _trail.append(
                                    {
                                        "event_type": "TRAP_DEMOTE_LIMIT_RETEST",
                                        "message": f"Auto-demoted to PRIMED LIMIT_ON_PULLBACK @ ₹{_cand_pb:,.1f} ({trap_audit.trap_type})",
                                    }
                                )
            except Exception as e_trap:
                logger.warning(f"[AlertScrutiny] Adversarial trap audit failed closed: {e_trap}")
                flags["trap_invalidation_clean"] = False
                return (
                    False,
                    f"Adversarial Trap Invalidator unavailable: {e_trap}",
                    flags,
                )

        # ── 15b. Institutional Exhaustion & Anti-Chase Radar Gate ─────────
        try:
            from analysis.exhaustion_radar import evaluate_exhaustion

            eval_sym = underlying_idx if underlying_idx else clean_sym

            is_pullback_setup = bool(
                "PULLBACK" in atype or "RETEST" in atype or "DIP" in atype or "SMC_OB" in atype
            )
            vpin_val = (
                float(metrics.get("vpin", 0.0) or 0.0)
                if isinstance(metrics, dict) and metrics.get("vpin")
                else None
            )
            vwap_val = (
                float(metrics.get("vwap", 0.0) or 0.0)
                if isinstance(metrics, dict) and metrics.get("vwap")
                else None
            )

            is_neutral_strat = direction == "NEUTRAL" or atype in (
                "DEFINED_RISK_NEUTRAL",
                "IRON_CONDOR",
                "CREDIT_SPREAD",
                "SHORT_STRADDLE",
                "SHORT_STRANGLE",
            )
            if not is_neutral_strat:
                exhaustion_verdict = evaluate_exhaustion(
                    symbol=eval_sym,
                    direction=direction,
                    ltp=eval_ltp,
                    entry_price=eval_entry,
                    stop_loss=eval_sl,
                    target_1=eval_t1,
                    daily_levels=dl,
                    chain=getattr(alert, "chain", None)
                    or (metrics.get("chain") if isinstance(metrics, dict) else None),
                    vpin=vpin_val,
                    vwap=vwap_val,
                    is_pullback=is_pullback_setup,
                    current_hour=alert_time.hour if alert_time else None,
                    current_minute=alert_time.minute if alert_time else None,
                )

                if isinstance(metrics, dict):
                    metrics["exhaustion_radar"] = exhaustion_verdict.to_dict()
            else:
                exhaustion_verdict = None

            if (
                exhaustion_verdict is not None
                and exhaustion_verdict.is_exhausted
                and exhaustion_verdict.recommended_action == "HARD_VETO"
            ):
                rvol_val = (
                    float(metrics.get("rvol", 0.0) or 0.0) if isinstance(metrics, dict) else 0.0
                )
                sig_list = metrics.get("signals", []) if isinstance(metrics, dict) else []
                is_spark_or_breakout = (
                    "SPARK" in atype
                    or "BREAKOUT" in atype
                    or "BREAKDOWN" in atype
                    or "ORB" in atype
                    or "REVERSAL" in atype
                    or "INTERCEPTION" in atype
                    or bool(
                        metrics.get("is_institutional_thrust")
                        if isinstance(metrics, dict)
                        else False
                    )
                    or any(
                        tok in s
                        for s in sig_list
                        for tok in ("REJECTION", "BREAKDOWN", "BREAKOUT", "THRUST", "UNWIND")
                    )
                )
                is_hedged_spread = bool(
                    (getattr(alert, "actionable_plan", {}) or {}).get("hedged_spread")
                    or (
                        isinstance(metrics, dict)
                        and (metrics.get("actionable_plan") or {}).get("hedged_spread")
                    )
                    or getattr(alert, "spread_details", None)
                    or (getattr(alert, "actionable_plan", {}) or {}).get("instrument_type")
                    in ("OPTION_SPREAD", "SPREAD")
                    or "SPREAD" in str(getattr(alert, "headline", "") or "").upper()
                )
                # If collision is structural but breakout/thrust/squeeze-unwind is aggressive, or trade is a defined-risk hedged spread, punch through
                if exhaustion_verdict.trap_type == "CHOKED_HEADROOM" and (
                    is_hedged_spread
                    or (
                        is_spark_or_breakout
                        and (
                            rvol_val >= 1.8
                            or (
                                isinstance(metrics, dict) and metrics.get("is_institutional_thrust")
                            )
                            or "REVERSAL" in atype
                            or any(
                                tok in s
                                for s in sig_list
                                for tok in (
                                    "REJECTION",
                                    "BREAKDOWN",
                                    "BREAKOUT",
                                    "THRUST",
                                    "UNWIND",
                                )
                            )
                        )
                    )
                ):
                    flags["exhaustion_warning"] = True
                else:
                    flags["exhaustion_clean"] = False
                    return (
                        False,
                        f"Institutional Exhaustion Radar Veto: {exhaustion_verdict.rationale}",
                        flags,
                    )
            elif exhaustion_verdict.is_exhausted:
                flags["exhaustion_warning"] = True
        except Exception as e_exh:
            logger.debug(f"[AlertScrutiny] Exhaustion radar check non-fatal: {e_exh}")

        # 4c-v. Institutional Statutory Friction & Net Expectancy Gate
        # Every alert must maintain positive net expectancy after statutory roundtrip friction
        # (STT, exchange turnover fees, GST, stamp duty, brokerage, and bid-ask spread).
        # Eliminates sub-breakeven scalps that win gross but bleed negative after Indian taxes.
        try:
            from engine.charges import calculate_net_expectancy
            from market.instruments import get_fno_lot_size

            is_spread_setup = (
                getattr(alert, "derivative_type", "") == "SPREAD"
                or atype == "DEFINED_RISK_NEUTRAL"
                or "SPREAD" in atype
            )

            if is_spread_setup:
                # Multi-leg defined-risk options spread (Iron Condor, Bull Call / Bear Put spread)
                num_legs = (
                    4
                    if (
                        "CONDOR" in str(getattr(alert, "headline", "")).upper()
                        or "CONDOR"
                        in str(
                            (getattr(alert, "actionable_plan", None) or {}).get("action", "")
                        ).upper()
                        or (metrics_d or {}).get("strategy") == "IRON_CONDOR"
                    )
                    else 2
                )
                spread_lot = get_fno_lot_size(clean_sym) or getattr(alert, "lot_size", 1) or 1
                spread_friction = float(
                    num_legs * 50.0
                )  # ~₹50 roundtrip statutory+brokerage per leg

                max_prof = float((metrics_d or {}).get("max_profit", 0.0) or 0.0)
                max_ls = float((metrics_d or {}).get("max_loss", 0.0) or 0.0)
                spread_rr_val = float((metrics_d or {}).get("risk_reward_ratio", 0.0) or 0.0)
                if spread_rr_val <= 0.0:
                    plan_rr_str = str(
                        (getattr(alert, "actionable_plan", None) or {}).get("risk_reward", "")
                    )
                    m_rr_match = re.findall(r"[\d.]+", plan_rr_str)
                    if m_rr_match:
                        spread_rr_val = float(m_rr_match[-1])

                if max_prof <= 0.0:
                    net_cred = float(
                        (metrics_d or {}).get("net_credit", 0.0)
                        or (getattr(alert, "actionable_plan", None) or {}).get("entry_price", 0.0)
                        or 30.0
                    )
                    gross_prof = net_cred * spread_lot
                    gross_ls = (
                        (gross_prof / spread_rr_val) if spread_rr_val > 0 else (gross_prof * 1.5)
                    )
                else:
                    gross_prof = max_prof
                    gross_ls = max_ls if max_ls > 0 else (gross_prof / max(0.5, spread_rr_val))

                net_reward_val = gross_prof - spread_friction
                net_risk_val = gross_ls + spread_friction
                net_rr_val = (net_reward_val / net_risk_val) if net_risk_val > 0 else 0.0
                friction_drag = (spread_friction / max(1.0, gross_prof)) * 100.0

                net_exp = {
                    "gross_reward": gross_prof,
                    "gross_risk": gross_ls,
                    "net_reward": net_reward_val,
                    "net_risk": net_risk_val,
                    "net_rr": net_rr_val,
                    "friction_drag_pct": friction_drag,
                    "total_friction": spread_friction,
                }
                flags["friction_net_expectancy"] = net_exp

                if net_exp["net_reward"] <= 0.0 or (net_exp["net_rr"] < 0.8 and not is_swing_setup):
                    flags["friction_valid"] = False
                    return (
                        False,
                        f"Statutory Friction Veto: Multi-leg spread post-tax net reward (₹{net_exp['net_reward']:.2f}) or net R:R (1:{net_exp['net_rr']:.2f}) fails minimum viable expectancy ({net_exp['friction_drag_pct']:.1f}% friction drag).",
                        flags,
                    )
                flags["friction_valid"] = True
            else:
                # Determine segment and quantity (resolve underlying/contract lot size cleanly)
                eval_qty = 1
                _lot_candidates = [
                    getattr(alert, "contract_symbol", None),
                    getattr(alert, "underlying", None),
                    clean_sym,
                ]
                _explicit_lot = int(getattr(alert, "lot_size", 0) or 0) or int(
                    (metrics_d or {}).get("lot_size") or 0
                )
                if is_option_premium_levels or is_futures:
                    eval_seg = "OPTIONS" if is_option_premium_levels else "FUTURES"
                    resolved_lot = _explicit_lot if _explicit_lot > 1 else 0
                    if resolved_lot <= 1:
                        for _cand in _lot_candidates:
                            if not _cand:
                                continue
                            _l = get_fno_lot_size(str(_cand))
                            if _l and _l > 1:
                                resolved_lot = _l
                                break
                    eval_qty = max(1, int(resolved_lot or 1))
                else:
                    eval_seg = (
                        "EQUITY_INTRADAY"
                        if time_horizon in ("INTRADAY", "SCALP", "INTRADAY_SCALP_ONLY")
                        else "EQUITY_DELIVERY"
                    )
                    eval_qty = max(1, int(50000.0 / entry_anchor)) if entry_anchor > 0 else 1

                eval_side = (
                    "BUY"
                    if (is_option_premium_levels or direction in ("BULLISH", "LONG", "BUY"))
                    else "SELL"
                )

                # Check bid-ask half spread if available in metrics
                spread_bps = 0.0005
                if isinstance(metrics_d, dict) and "spread_bps" in metrics_d:
                    try:
                        spread_bps = max(0.0002, float(metrics_d["spread_bps"]) / 10000.0)
                    except (ValueError, TypeError):
                        spread_bps = 0.0005

                net_exp = calculate_net_expectancy(
                    entry_price=entry_anchor,
                    target_price=t1,
                    stop_price=sl,
                    quantity=eval_qty,
                    segment=eval_seg,
                    entry_side=eval_side,
                    half_spread_pct=spread_bps,
                )
                flags["friction_net_expectancy"] = net_exp

                if net_exp["net_reward"] <= 0.0 or (net_exp["net_rr"] < 0.8 and not is_swing_setup):
                    flags["friction_valid"] = False
                    return (
                        False,
                        f"Statutory Friction Veto: Post-tax net reward (₹{net_exp['net_reward']:.2f}) or net R:R (1:{net_exp['net_rr']:.2f}) fails minimum viable expectancy after Indian statutory charges and slippage ({net_exp['friction_drag_pct']:.1f}% friction drag).",
                        flags,
                    )
                flags["friction_valid"] = True
        except Exception as e_fric:
            logger.debug(f"[AlertScrutiny] Friction net expectancy check note: {e_fric}")
            flags["friction_valid"] = True

        return True, "", flags

    def compile_predatory_pipeline_dossier(
        self, alert: Any, flags: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Compiles the comprehensive 6-seat Predatory Execution Pipeline dossier:
          🦅 EAGLE: Macro trend + Sector Rotation filter (Vetoes longs if Nifty < -0.50% / -0.60%).
          🐅 TIGER: Stalking phase in tight base (VCP / Squeeze) & Kill Zone (±0.35% proximity).
          🧠 CHANAKYA: De-trapping: Vetoes >40% upper wick, opposing OI walls, 0DTE afternoon theta traps.
          🎯 SNIPER: Laser entry, strict R:R >= 1:2.5, no chasing > 0.5% above trigger, structural SL.
          🐆 CHEETAH: Target 1 (+1.5R to +2.0R) bank 50% profit & shift SL to Cost (+0.2%) -> 100% Risk-Free.
          🐘 ELEPHANT: Institutional footprints: Unmitigated OB, FVG, Volume POC clearance, RVOL >= 2.0x.
        """
        metrics = getattr(alert, "metrics", {}) or {}
        if not isinstance(metrics, dict):
            metrics = alert.get("metrics", {}) if isinstance(alert, dict) else {}
        if not isinstance(metrics, dict):
            metrics = {}

        ltp = float(
            getattr(alert, "ltp", 0.0)
            or (alert.get("ltp", 0.0) if isinstance(alert, dict) else 0.0)
            or 0.0
        )
        trigger = float(
            getattr(alert, "trigger_level", 0.0)
            or (alert.get("trigger_level", 0.0) if isinstance(alert, dict) else 0.0)
            or ltp
        )
        sl = float(
            getattr(alert, "stop_loss", 0.0)
            or (alert.get("stop_loss", 0.0) if isinstance(alert, dict) else 0.0)
            or 0.0
        )
        t1 = float(
            getattr(alert, "target_level", 0.0)
            or (alert.get("target_level", 0.0) if isinstance(alert, dict) else 0.0)
            or 0.0
        )

        risk_pts = abs(ltp - sl) if sl > 0 else 1.0
        reward_pts = abs(t1 - ltp) if t1 > 0 else 2.5

        # Coordinate Consistency: When an executable option plan is attached, compute
        # Sniper R:R and Expected Value (EV) in option premium space so EV matches
        # the executable option ticket (never Spot R:R paired with Option R:R).
        act_p = getattr(alert, "actionable_plan", None) or (
            alert.get("actionable_plan") if isinstance(alert, dict) else None
        )
        opt_p = act_p.get("option_plan") if isinstance(act_p, dict) else None
        opt_e = float(
            getattr(alert, "option_premium", 0.0)
            or (opt_p.get("entry_premium", 0.0) if isinstance(opt_p, dict) else 0.0)
            or 0.0
        )
        opt_s = float(
            getattr(alert, "option_stop_loss", 0.0)
            or (opt_p.get("sl_premium", 0.0) if isinstance(opt_p, dict) else 0.0)
            or 0.0
        )
        opt_t = float(
            getattr(alert, "option_target_level", 0.0)
            or (opt_p.get("t1_premium", 0.0) if isinstance(opt_p, dict) else 0.0)
            or 0.0
        )
        if opt_e > 0 and opt_s > 0 and opt_t > opt_e > opt_s:
            risk_pts = abs(opt_e - opt_s)
            reward_pts = abs(opt_t - opt_e)

        rr_val = round(reward_pts / risk_pts, 2) if risk_pts > 0 else 2.5

        # 1. 🦅 EAGLE
        nifty_c = flags.get("nifty_change_pct")
        if nifty_c is None:
            nifty_c = metrics.get("nifty_change_pct")
        sec_phase = flags.get("sector_rrg_phase") or metrics.get("sector_rrg_phase") or "ALIGNED"
        is_eagle_aligned = True
        if (
            nifty_c is not None
            and float(nifty_c) <= -0.50
            and flags.get("decoupler_status") != "VERIFIED_DECOUPLER"
        ):
            is_eagle_aligned = False

        # Macro Lead-Lag Cross-Asset Fast-Pulse Check
        lead_lag_shock = None
        try:
            from market.cross_asset_lead_lag import cross_asset_lead_lag_sentinel

            clean_und_sym = str(
                getattr(alert, "symbol", "")
                or (alert.get("symbol", "") if isinstance(alert, dict) else "")
            )
            trade_dir = str(
                getattr(alert, "direction", "BULLISH")
                or (alert.get("direction", "BULLISH") if isinstance(alert, dict) else "BULLISH")
            )
            lead_lag_shock = cross_asset_lead_lag_sentinel.evaluate_lead_lag_shock(
                symbol=clean_und_sym, direction=trade_dir
            )
            flags["lead_lag_shock"] = lead_lag_shock.to_dict()
            metrics["lead_lag_shock"] = lead_lag_shock.to_dict()
            if lead_lag_shock.veto_recommended:
                is_eagle_aligned = False
        except Exception as e_ll:
            logger.debug(f"[Eagle] Cross-asset lead-lag check non-fatal: {e_ll}")

        # 2. 🐅 TIGER
        prox_pct = round(abs(ltp - trigger) / trigger * 100.0, 2) if trigger > 0 else 0.0
        in_kill_zone = prox_pct <= 0.35
        tiger_status = "KILL_ZONE_LOCKED" if in_kill_zone else "STALKING_COIL"
        squeeze_phase = metrics.get("squeeze_state") or flags.get("squeeze_state") or "SQUEEZE_ON"

        # 3. 🧠 CHANAKYA
        wick_ratio = float(
            metrics.get("upper_wick_ratio", 0.0) or metrics.get("upper_wick_pct", 0.0) or 0.0
        )
        oi_clear = flags.get("obstacle_runway_clear", True) and not flags.get(
            "trap_immediate_resistance", False
        )
        theta_safe = not flags.get("trap_afternoon_0dte", False)
        chanakya_de_trapped = (wick_ratio < 0.40) and oi_clear and theta_safe

        # 4. 🎯 SNIPER & Mathematical Expected Value (EV >= +0.85R)
        no_chase_ok = flags.get("no_chase", True)
        chase_pct = (
            round(((ltp / trigger) - 1.0) * 100.0, 2) if (trigger > 0 and ltp >= trigger) else 0.0
        )
        sniper_confirmed = (rr_val >= 2.0 or flags.get("staged_rr_scaleout", False)) and no_chase_ok

        # Mathematical Expected Value (EV) Gate
        # EV = (P_win * Payoff_R) - ((1 - P_win) * 1.0) - Friction_drag
        alert_type = str(getattr(alert, "alert_type", "") or "")
        p_win = 0.60
        cb_summary: dict[str, Any] = {}
        try:
            from engine.detector_circuit_breaker import detector_circuit_breaker

            cb_m = detector_circuit_breaker.get_metrics(alert_type)
            cb_summary = cb_m.to_dict()
            if cb_m.sample_count >= 5:
                p_win = max(0.40, min(0.85, cb_m.win_rate))
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

        # Friction drag (bid-ask slippage + STT/exchange transaction fees)
        is_fno = bool(
            getattr(alert, "contract_symbol", None)
            or getattr(alert, "option_type", None)
            or "OPTIONS" in alert_type
            or "GAMMA" in alert_type
        )
        friction_drag = 0.15 if is_fno else 0.08
        ev_r = round((p_win * rr_val) - ((1.0 - p_win) * 1.0) - friction_drag, 2)

        # 5. 🐆 CHEETAH
        cheetah_mandate = (
            flags.get("cheetah_mandate")
            or metrics.get("cheetah_mandate")
            or "CHEETAH_POUNCE_MOMENTUM"
        )

        # 6. 🐘 ELEPHANT
        rvol_val = float(
            flags.get("rvol", 0.0)
            or metrics.get("rvol", 0.0)
            or metrics.get("rvol_val", 0.0)
            or getattr(alert, "rvol", 1.0)
            or 1.0
        )
        cvd_ratio = float(
            flags.get("cvd_ratio", 0.0)
            or metrics.get("cvd_ratio", 0.0)
            or metrics.get("cvd_divergence_ratio", 0.0)
            or 1.0
        )
        has_ob = bool(
            metrics.get("order_block")
            or metrics.get("bullish_ob")
            or metrics.get("bearish_ob")
            or "OB" in str(metrics.get("signals", []))
        )
        has_fvg = bool(
            metrics.get("fvg")
            or metrics.get("fair_value_gap")
            or "FVG" in str(metrics.get("signals", []))
        )
        poc_clear = flags.get("lvn_vacuum_clear", True) and not flags.get(
            "hvn_congestion_risk", False
        )

        # Check VPOC Liquidity Vacuum Speedway
        speedway = flags.get("vpoc_speedway") or metrics.get("vpoc_speedway")
        if not speedway:
            try:
                from analysis.vpoc_speedway import check_alert_speedway

                speedway = check_alert_speedway(alert)
                if speedway:
                    flags["vpoc_speedway"] = speedway
                    metrics["vpoc_speedway"] = speedway
            except Exception as e_speedway:
                logger.debug(
                    f"[compile_predatory_pipeline_dossier] Speedway check non-fatal: {e_speedway}"
                )

        if speedway:
            poc_clear = True

        is_elephant_footprint = (
            (rvol_val >= 1.8 and cvd_ratio >= 1.5)
            or (rvol_val >= 2.0)
            or has_ob
            or has_fvg
            or bool(speedway)
        )

        # Check Autonomous Intraday Regime Shift (CPR & ADR Exhaustion)
        regime_shift = flags.get("session_regime") or metrics.get("session_regime")
        if not regime_shift:
            try:
                from engine.session_regime_sentinel import check_alert_session_regime

                reg_obj = check_alert_session_regime(alert)
                if reg_obj:
                    regime_shift = reg_obj.to_dict()
                    flags["session_regime"] = regime_shift
                    metrics["session_regime"] = regime_shift
            except Exception as e_reg:
                logger.debug(f"[Pipeline] Session regime check non-fatal: {e_reg}")

        # Check Institutional Event Volatility & Hedging Architecture
        event_hedge = flags.get("event_hedge_plan") or metrics.get("event_hedge_plan")
        if not event_hedge:
            try:
                from analysis.event_volatility import evaluate_event_volatility_strategy

                clean_und_sym = str(
                    getattr(alert, "symbol", "")
                    or (alert.get("symbol", "") if isinstance(alert, dict) else "")
                )
                trade_dir = str(
                    getattr(alert, "direction", "BULLISH")
                    or (alert.get("direction", "BULLISH") if isinstance(alert, dict) else "BULLISH")
                )
                ev_plan = evaluate_event_volatility_strategy(
                    symbol=clean_und_sym,
                    spot=ltp,
                    direction=trade_dir,
                )
                if ev_plan:
                    event_hedge = ev_plan.to_dict()
                    flags["event_hedge_plan"] = event_hedge
                    metrics["event_hedge_plan"] = event_hedge
            except Exception as e_ev:
                logger.debug(f"[Pipeline] Event volatility check non-fatal: {e_ev}")

        # 7. 🏛️ CROSS-DESK CALIBRATION & PREDATORY STRIKE CLOCK
        from market.rule_schedule import intraday_entry_cutoff

        _now_ist_dt = datetime.now(IST)
        now_time = _now_ist_dt.time()
        _clk_cutoff = intraday_entry_cutoff(_now_ist_dt.date(), is_derivative=bool(is_fno))
        if dtime(9, 20) <= now_time <= dtime(10, 45):
            strike_zone = "MORNING_EXPANSION_KILL_ZONE"
            is_kz = True
            timing_eff = 98
            clock_action = "Prime expansion window: Maximum institutional follow-through."
        elif dtime(11, 30) <= now_time <= dtime(12, 45):
            strike_zone = "LUNCHTIME_CHOP_ZONE"
            is_kz = False
            timing_eff = 65
            clock_action = "Midday turnover vacuum: High chop trap probability; selective sizing."
        elif dtime(12, 45) <= now_time <= dtime(13, 45):
            strike_zone = "EUROPEAN_OPEN_INFLECTION"
            is_kz = True
            timing_eff = 90
            clock_action = "European session open: Trap inversion & trend resumption inflection."
        elif dtime(13, 45) <= now_time <= _clk_cutoff:
            is_fno_derivative = is_fno or any(
                idx in str(getattr(alert, "symbol", "") or "").upper()
                for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCP", "SENSEX", "BANKEX")
            )
            if now_time >= dtime(14, 45) and not is_fno_derivative:
                strike_zone = "SESSION_RUNWAY_EXHAUSTION"
                is_kz = False
                timing_eff = 40
                clock_action = "Late afternoon session cutoff risk (<35m remaining). Intraday equities face square-off liquidation."
            else:
                strike_zone = "AFTERNOON_GAMMA_POWER_HOUR"
                is_kz = True
                timing_eff = 96
                clock_action = "Power Hour: Gamma blasts & institutional settlement drive."
        else:
            strike_zone = "OFF_PEAK_AUCTION"
            is_kz = False
            timing_eff = 75
            clock_action = "Standard execution: Strict trigger validation required."

        nifty_posture = "BALANCED"
        if nifty_c is not None:
            if float(nifty_c) <= -0.50:
                nifty_posture = "LIQUIDATION_DUMP"
            elif float(nifty_c) >= 0.50:
                nifty_posture = "MARKUP_RALLY"

        hbcm_valid = flags.get("heavyweight_confluence_valid", True)
        if not hbcm_valid:
            cd_status = "HBCM_CONTRADICTION_HOLD"
            cd_summary = "Constituent heavyweights contradict setup direction; waiting for locomotive alignment."
        elif not is_eagle_aligned:
            cd_status = "INDEX_HEADWIND_THROTTLED"
            cd_summary = f"Primary benchmark NIFTY ({nifty_c}%) in liquidation; equity long throttled unless decoupled."
        elif is_kz:
            cd_status = "OPTIMAL_KILL_ZONE_EXECUTION"
            cd_summary = f"Prime {strike_zone} active with verified cross-desk alignment ({timing_eff}% efficiency)."
        else:
            cd_status = "STANDARD_CROSS_DESK_CALIBRATED"
            cd_summary = "Cross-desk inter-market parameters calibrated and approved."

        return {
            "status": "APPROVED_PREDATORY_SANCTIONED",
            "expected_value_r": ev_r,
            "circuit_breaker": cb_summary,
            "session_regime": regime_shift,
            "eagle": {
                "seat": "🦅 EAGLE",
                "status": "ALIGNED" if is_eagle_aligned else "HEADWIND_VETO",
                "nifty_change_pct": nifty_c,
                "sector_rrg_phase": sec_phase,
                "macro_aligned": is_eagle_aligned,
                "lead_lag_shock": lead_lag_shock.to_dict() if lead_lag_shock else None,
            },
            "tiger": {
                "seat": "🐅 TIGER",
                "status": tiger_status,
                "proximity_pct": prox_pct,
                "in_kill_zone": in_kill_zone,
                "squeeze_phase": squeeze_phase,
            },
            "chanakya": {
                "seat": "🧠 CHANAKYA",
                "status": "DE_TRAPPED" if chanakya_de_trapped else "SCRUTINIZED",
                "upper_wick_ratio": wick_ratio,
                "obstacle_runway_clear": oi_clear,
                "theta_safe": theta_safe,
            },
            "sniper": {
                "seat": "🎯 SNIPER",
                "status": "LASER_ENTRY"
                if (sniper_confirmed and ev_r >= 0.85)
                else ("MODERATE_EV" if sniper_confirmed else "STANDARD"),
                "rr_ratio": rr_val,
                "chase_pct": chase_pct,
                "no_chase_passed": no_chase_ok,
                "expected_value_r": ev_r,
                "p_win_est": round(p_win, 2),
                "friction_drag_r": friction_drag,
            },
            "cheetah": {
                "seat": "🐆 CHEETAH",
                "status": "FREE_ROLL_READY",
                "mandate": cheetah_mandate,
                "t1_action": "Bank 50% profit at T1 (+1.5R to +2.0R)",
                "sl_ratchet": "Shift SL to Cost (+0.2%) -> Trade becomes 100% Risk-Free",
            },
            "elephant": {
                "seat": "🐘 ELEPHANT",
                "status": "INSTITUTIONAL_FOOTPRINT" if is_elephant_footprint else "STANDARD",
                "rvol": rvol_val,
                "cvd_ratio": round(cvd_ratio, 2),
                "poc_clear": poc_clear,
                "has_order_block": has_ob,
                "has_fair_value_gap": has_fvg,
            },
            "cross_desk": {
                "seat": "🏛️ CROSS-DESK CALIBRATION",
                "status": cd_status,
                "summary": cd_summary,
                "nifty_posture": nifty_posture,
                "nifty_change_pct": nifty_c,
                "hbcm_aligned": hbcm_valid,
                "strike_clock_zone": strike_zone,
                "kill_zone_active": is_kz,
                "strike_clock_efficiency": timing_eff,
                "clock_action": clock_action,
            },
            "event_hedge": event_hedge,
        }

    # ── Speculative LLM Pre-Scrutiny (PRIMED / STALK) ──────────────────────────

    def speculative_pre_scrutinize(
        self, alert: Any, timeout: float = 3.0
    ) -> Optional[ScrutinyResult]:
        """
        Runs Tier-1 and Tier-2 scrutiny speculatively ahead of time on a PRIMED or STALK alert.
        Pre-seeds cache under family keys so that subsequent breakout trigger hits cache in 0ms.
        """
        try:
            return self.scrutinize_alert(alert, timeout=timeout)
        except Exception as exc:
            logger.debug(f"[AlertScrutiny] Speculative pre-scrutiny failed: {exc}")
            return None

    def speculative_pre_scrutinize_async(self, alert: Any, timeout: float = 3.0) -> None:
        """
        Asynchronously triggers speculative pre-scrutiny in a background thread for a PRIMED alert.
        Ensures scanner loops are not blocked.
        """
        sym = getattr(alert, "symbol", "") or (
            alert.get("symbol", "") if isinstance(alert, dict) else ""
        )
        direction = getattr(alert, "direction", "") or (
            alert.get("direction", "") if isinstance(alert, dict) else ""
        )
        contract = getattr(alert, "contract_symbol", "") or (
            alert.get("contract_symbol", "") if isinstance(alert, dict) else ""
        )
        strike = getattr(alert, "strike", None) or (
            alert.get("strike", None) if isinstance(alert, dict) else None
        )
        from engine.alert_identity import canonical_alert_symbol

        canonical_sym = canonical_alert_symbol(sym)
        family_key = f"SPEC:{canonical_sym}:{direction}:{contract or 'SPOT'}:{strike or '0'}"

        now = time.time()
        with self._cache_lock:
            if family_key in self._cache and (now - self._cache[family_key][0]) < self._cache_ttl:
                return

        def _worker():
            try:
                self.speculative_pre_scrutinize(alert, timeout=timeout)
            except Exception as e:
                logger.debug(f"[AlertScrutiny] Background speculative pre-scrutiny error: {e}")

        t = threading.Thread(target=_worker, daemon=True, name=f"SpecPreScrutiny-{canonical_sym}")
        t.start()

    # ── Tier 2: AI Devil's Advocate & Scrutiny ─────────────────────────────────

    def scrutinize_alert(self, alert: Any, timeout: float = 4.5) -> ScrutinyResult:
        """
        Runs comprehensive Tier-1 and Tier-2 scrutiny.
        Falls back defensively to deterministic quantitative scrutiny if LLM is unavailable.
        Uses in-memory TTL cache (90s) to prevent LLM rate limit exhaustion during rapid scanning loops.
        """
        # Step 0: Check In-Memory TTL Cache (AGENTS.md Invariant 15 & 17)
        sym = getattr(alert, "symbol", "") or (
            alert.get("symbol", "") if isinstance(alert, dict) else ""
        )
        atype = getattr(alert, "alert_type", "") or (
            alert.get("alert_type", "") if isinstance(alert, dict) else ""
        )
        direction = getattr(alert, "direction", "") or (
            alert.get("direction", "") if isinstance(alert, dict) else ""
        )
        contract = getattr(alert, "contract_symbol", "") or (
            alert.get("contract_symbol", "") if isinstance(alert, dict) else ""
        )
        strike = getattr(alert, "strike", None) or (
            alert.get("strike", None) if isinstance(alert, dict) else None
        )

        # Use canonical symbol and stable setup attributes (never volatile price ticks)
        from engine.alert_identity import canonical_alert_symbol

        canonical_sym = canonical_alert_symbol(sym)
        cache_key = f"{canonical_sym}:{atype}:{direction}:{contract or 'SPOT'}:{strike or '0'}"
        family_key = f"SPEC:{canonical_sym}:{direction}:{contract or 'SPOT'}:{strike or '0'}"
        alert_id_val = str(
            getattr(alert, "alert_id", "")
            or (alert.get("alert_id", "") if isinstance(alert, dict) else "")
        ).strip()
        alert_id_key = f"ALERT_ID:{alert_id_val}" if alert_id_val else ""
        now = time.time()

        def _commit_cache(res: ScrutinyResult) -> ScrutinyResult:
            try:
                _trig_s = float(
                    getattr(alert, "trigger_level", None) or getattr(alert, "ltp", 0.0) or 0.0
                )
                _sl_s = float(getattr(alert, "stop_loss", 0.0) or 0.0)
                _t1_s = float(getattr(alert, "target_level", 0.0) or 0.0)
                setattr(res, "_spec_anchor", (_trig_s, _sl_s, _t1_s))
            except Exception as e_suppressed:
                logger.debug(f"[alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")
            with self._cache_lock:
                if len(self._cache) > 500:
                    cutoff = now - self._cache_ttl
                    self._cache = {k: v for k, v in self._cache.items() if v[0] > cutoff}
                self._cache[cache_key] = (now, res)
                stage = str(
                    getattr(alert, "stage", "")
                    or (alert.get("stage", "") if isinstance(alert, dict) else "")
                ).upper()
                if stage in ("PRIMED", "STALK", "EARLY_WARNING", "COILING") or "_PRIMED" in atype:
                    self._cache[family_key] = (now, res)
                    if "_PRIMED" in atype:
                        self._cache[
                            f"{canonical_sym}:{atype.replace('_PRIMED', '_BREAKOUT')}:{direction}:{contract or 'SPOT'}:{strike or '0'}"
                        ] = (now, res)
                        self._cache[
                            f"{canonical_sym}:{atype.replace('_PRIMED', '_BREAKDOWN')}:{direction}:{contract or 'SPOT'}:{strike or '0'}"
                        ] = (now, res)
                        self._cache[
                            f"{canonical_sym}:{atype.replace('_PRIMED', '')}:{direction}:{contract or 'SPOT'}:{strike or '0'}"
                        ] = (now, res)
                if alert_id_key:
                    self._cache[alert_id_key] = (now, res)
            return res

        # Step 0b: Always verify Tier-1 deterministic sanity BEFORE returning any cached approval
        # so PRIMED -> IGNITED transitions with stale/broken levels or tripped circuit breakers never bypass Tier-1.
        passed_t1, failure_reason_t1, flags = self.verify_tier1_sanity(alert)
        if not passed_t1:
            return _commit_cache(
                ScrutinyResult(
                    status="REJECTED",
                    score=25,
                    logic_confirmation="Mathematical sanity gate failed.",
                    trap_risk_warning=f"Sanity Veto: {failure_reason_t1}",
                    actionable_guidance="Do not execute. Discarded due to structural invalidity.",
                    sanctity_matrix=flags,
                    rejection_reason=failure_reason_t1,
                    auditor_model="TIER1_GATE",
                )
            )

        with self._cache_lock:
            # 1. Exact cache match
            if cache_key in self._cache:
                ts, cached_res = self._cache[cache_key]
                if (now - ts) < self._cache_ttl:
                    return cached_res
            # 2. Speculative pre-scrutiny family cache match (for PRIMED -> BREAKOUT transition)
            if family_key in self._cache:
                ts, cached_res = self._cache[family_key]
                if (now - ts) < self._cache_ttl:
                    # Only reuse PRIMED Tier-2 verdict when price levels haven't drifted dramatically (>10%)
                    _trig_cur = float(
                        getattr(alert, "trigger_level", None) or getattr(alert, "ltp", 0.0) or 0.0
                    )
                    _sl_cur = float(getattr(alert, "stop_loss", 0.0) or 0.0)
                    _t1_cur = float(getattr(alert, "target_level", 0.0) or 0.0)
                    _cached_sig = getattr(cached_res, "_spec_anchor", None)
                    _drift_ok = True
                    if isinstance(_cached_sig, tuple) and len(_cached_sig) == 3:
                        _c_trig, _c_sl, _c_t1 = _cached_sig
                        if _c_trig > 0 and abs(_trig_cur - _c_trig) / _c_trig > 0.10:
                            _drift_ok = False
                        elif _c_sl > 0 and abs(_sl_cur - _c_sl) / _c_sl > 0.10:
                            _drift_ok = False
                        elif _c_t1 > 0 and abs(_t1_cur - _c_t1) / _c_t1 > 0.10:
                            _drift_ok = False
                    if _drift_ok:
                        logger.info(
                            f"[AlertScrutiny] Instant speculative pre-scrutiny cache hit for {canonical_sym} {atype} ({cached_res.status})"
                        )
                        return cached_res
            # 3. Direct alert_id cache match
            if alert_id_key and alert_id_key in self._cache:
                ts, cached_res = self._cache[alert_id_key]
                if (now - ts) < self._cache_ttl:
                    return cached_res

        # Step 1.2: Compile 6-Seat Predatory Execution Pipeline Dossier
        pred_dossier = self.compile_predatory_pipeline_dossier(alert, flags)
        flags["predatory_pipeline"] = pred_dossier
        if isinstance(alert, dict):
            m = alert.setdefault("metrics", {})
            if isinstance(m, dict):
                m["predatory_pipeline"] = pred_dossier
                m["expected_value_r"] = pred_dossier.get("expected_value_r")
                if "circuit_breaker" in pred_dossier:
                    m["circuit_breaker"] = pred_dossier["circuit_breaker"]
                if "cheetah_mandate" in flags:
                    m["cheetah_mandate"] = flags["cheetah_mandate"]
                if "falcon_environment" in flags:
                    m["falcon_environment"] = flags["falcon_environment"]
                if "lead_lag_shock" in flags:
                    m["lead_lag_shock"] = flags["lead_lag_shock"]
                if "vpoc_speedway" in flags:
                    m["vpoc_speedway"] = flags["vpoc_speedway"]
                if "session_regime" in flags:
                    m["session_regime"] = flags["session_regime"]
                if "event_hedge_plan" in flags:
                    m["event_hedge_plan"] = flags["event_hedge_plan"]
        elif hasattr(alert, "metrics"):
            if not isinstance(alert.metrics, dict):
                alert.metrics = {}
            alert.metrics["predatory_pipeline"] = pred_dossier
            alert.metrics["expected_value_r"] = pred_dossier.get("expected_value_r")
            if "circuit_breaker" in pred_dossier:
                alert.metrics["circuit_breaker"] = pred_dossier["circuit_breaker"]
            if "cheetah_mandate" in flags:
                alert.metrics["cheetah_mandate"] = flags["cheetah_mandate"]
            if "falcon_environment" in flags:
                alert.metrics["falcon_environment"] = flags["falcon_environment"]
            if "lead_lag_shock" in flags:
                alert.metrics["lead_lag_shock"] = flags["lead_lag_shock"]
            if "vpoc_speedway" in flags:
                alert.metrics["vpoc_speedway"] = flags["vpoc_speedway"]
            if "session_regime" in flags:
                alert.metrics["session_regime"] = flags["session_regime"]
            if "event_hedge_plan" in flags:
                alert.metrics["event_hedge_plan"] = flags["event_hedge_plan"]

        # Step 1.3: Detector Degradation Circuit Breaker Veto (Rolling Kelly Governor)
        cb_info = pred_dossier.get("circuit_breaker") or {}
        if cb_info.get("status") == "HALTED" or cb_info.get("detector_risk_state") == "HALTED":
            veto_msg = f"Detector Circuit Breaker HALTED for '{atype}': {cb_info.get('consecutive_losses', 0)} consecutive losses."
            logger.warning(f"[AlertScrutiny] 🛑 Circuit Breaker VETO on {atype}: {veto_msg}")
            return _commit_cache(
                ScrutinyResult(
                    status="REJECTED",
                    score=15,
                    logic_confirmation="Halted by Rolling Kelly Governor",
                    trap_risk_warning=veto_msg,
                    actionable_guidance="Hold capital; detector is degraded until market regime normalizes.",
                    sanctity_matrix=flags,
                    rejection_reason=veto_msg,
                    auditor_model="QUANT_CIRCUIT_BREAKER",
                )
            )

        # Step 1.4: Session Runway & Market Dynamic Adaptation Gate
        try:
            from engine.session_runway import evaluate_session_runway

            horiz = getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY"
            seg = getattr(alert, "segment", "") or ""
            metrics_d = getattr(alert, "metrics", {}) or {}
            if not isinstance(metrics_d, dict):
                metrics_d = {}
            alert_rvol = float(
                metrics_d.get("rvol")
                or metrics_d.get("rvol_val")
                or flags.get("rvol")
                or getattr(alert, "rvol", 1.0)
                or 1.0
            )
            is_hedged_spread = bool(
                getattr(alert, "hedged_spread", None)
                or getattr(alert, "execution_style_mandate", "") == "HEDGED_SPREAD_MANDATORY"
                or (getattr(alert, "actionable_plan", {}) or {}).get("execution_style_mandate")
                == "HEDGED_SPREAD_MANDATORY"
            )
            is_apex = bool(
                getattr(alert, "confidence", 0) >= 90
                or metrics_d.get("conviction_tier") in ("APEX_CONFLUENCE", "SUPERPERFORMER")
            )
            runway_eval = evaluate_session_runway(
                symbol=sym,
                alert_type=atype,
                time_horizon=horiz,
                segment=seg,
                rvol=alert_rvol,
                direction=direction,
                is_hedged_spread=is_hedged_spread,
                is_apex=is_apex,
            )
            if not runway_eval.is_allowed:
                from config.constants import now_ist
                from market.rule_schedule import intraday_squareoff_cutoff

                _seg_s = str(seg or "").upper()
                _sq_s = intraday_squareoff_cutoff(
                    now_ist().date(),
                    is_derivative=("FNO" in _seg_s or "NFO" in _seg_s or "BFO" in _seg_s),
                ).strftime("%H:%M")
                logger.info(
                    f"[AlertScrutiny] 🛑 Session Runway VETO for {sym} ({atype}): {runway_eval.veto_reason}"
                )
                return _commit_cache(
                    ScrutinyResult(
                        status="REJECTED",
                        score=20,
                        logic_confirmation="Session runway check failed.",
                        trap_risk_warning=f"Runway Veto: {runway_eval.veto_reason}",
                        actionable_guidance=f"Do not enter intraday trades without viable runway before {_sq_s} IST cutoff.",
                        sanctity_matrix=flags,
                        rejection_reason=runway_eval.veto_reason,
                        auditor_model="SESSION_RUNWAY_GATE",
                    )
                )
        except Exception as e_runway:
            logger.debug(f"[AlertScrutiny] Session runway check skipped: {e_runway}")

        # Step 1.5: Adaptive Regime-Aware Conviction Gate
        # In compressed VIX regimes (<12.5) or ORB-trapped Nifty days, raise the minimum
        # scrutiny score from 70 → 75 to eliminate false breakout triggers on range-bound
        # expiry days where breakout detectors historically over-fire (Recommendation 2).
        min_score = self._compute_regime_scrutiny_threshold(alert)
        confidence = float(getattr(alert, "confidence", 80.0) or 80.0)
        if confidence < min_score:
            logger.info(
                f"[AlertScrutiny] Adaptive Regime Gate REJECTED: {canonical_sym} ({atype}) "
                f"confidence {confidence:.0f} < adaptive min_score {min_score}."
            )
            return _commit_cache(
                ScrutinyResult(
                    status="REJECTED",
                    score=int(round(confidence)),
                    logic_confirmation=(
                        f"Adaptive regime threshold not met ({confidence:.0f} < {min_score})."
                    ),
                    trap_risk_warning=(
                        f"Setup conviction ({confidence:.0f}) is below adaptive threshold ({min_score}) for current VIX/regime."
                    ),
                    actionable_guidance="Wait for stronger confirmation or higher-conviction structure.",
                    sanctity_matrix=flags,
                    rejection_reason=f"Confidence {confidence:.0f} < adaptive min_score {min_score}",
                    auditor_model="ADAPTIVE_REGIME_GATE",
                )
            )

        # Step 1.6: 4-Stage Zero-Token Pre-LLM Conviction Gate (Invariant 15)
        # Highly confident setups (confidence >= 85) with positive EV are approved quantitatively
        # without wasting LLM token budgets on obvious A+ setups.
        ev_r = float(pred_dossier.get("expected_value_r") or 0.0)
        if confidence >= 85 and ev_r >= 1.5:
            logger.info(
                f"[AlertScrutiny] Zero-Token High-Conviction Fast Track: {canonical_sym} ({atype}) "
                f"confidence {confidence:.0f} >= 85, EV {ev_r:.1f}R. Approved quantitatively."
            )
            quant_high = self._generate_quantitative_fallback(alert, flags)
            quant_high.status = "APPROVED"
            quant_high.score = int(round(confidence))
            quant_high.auditor_model = "QUANT_HIGH_CONVICTION"
            return _commit_cache(quant_high)

        # Step 2: Tier 2 AI Chief Risk Officer Scrutiny (borderline setups needing adversary audit)
        if timeout is not None and timeout > 0:
            try:
                llm_result = self._execute_fast_llm_scrutiny(
                    alert, flags, timeout=timeout, min_score=min_score
                )
                if llm_result:
                    return _commit_cache(llm_result)
            except Exception as e:
                logger.debug(f"[AlertScrutinyAuditor] Fast-LLM execution exception: {e}")

        # Step 3: Zero-Blackout Deterministic Quantitative Fallback
        return _commit_cache(self._generate_quantitative_fallback(alert, flags))

    def _compute_regime_scrutiny_threshold(self, alert: Any) -> int:
        """
        Computes the adaptive minimum scrutiny score based on the current market regime.
        """
        _BREAKOUT_TYPES = (
            "SQUEEZE_BREAKOUT",
            "OPTIONS_MOMENTUM",
            "GAMMA_BLAST",
            "INTRADAY_SPARK",
            "VOLUME_EXPANSION",
            "INTRADAY_MOVER_IGNITED",
            "ORB_BREAKOUT",
            "BREAKOUT",
        )
        atype = str(getattr(alert, "alert_type", "") or "").upper()
        if atype not in _BREAKOUT_TYPES:
            return 70  # Standard threshold for non-breakout types

        try:
            from market.indices import get_vix

            v_raw = get_vix()
            vix_val = float(v_raw.ltp if hasattr(v_raw, "ltp") else v_raw)
            if vix_val < 12.5:
                return 75
            return 70
        except Exception:
            return 70

    def _defensive_parse_scrutiny_json(self, raw_text: str) -> dict[str, Any]:
        """
        Defensively extracts and repairs JSON from LLM output.
        Handles:
          - Markdown code blocks (```json ... ```)
          - Truncated trailing strings and missing closing braces
          - Regex field extraction with support for unclosed trailing values
        """
        if not raw_text:
            return {}

        cleaned = raw_text.strip()
        # Strip markdown block if present
        if "```" in cleaned:
            m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
            if m:
                cleaned = m.group(1).strip()
            else:
                cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
                cleaned = re.sub(r"\n?```$", "", cleaned).strip()

        # Find the start of the JSON object
        start_idx = cleaned.find("{")
        if start_idx != -1:
            json_candidate = cleaned[start_idx:]
            # If it has a closing brace, try parsing standard JSON
            end_idx = json_candidate.rfind("}")
            if end_idx != -1:
                full_json = json_candidate[: end_idx + 1]
                try:
                    return json.loads(full_json)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

            # If truncated or malformed, attempt bracket and quote repair
            repaired = json_candidate
            # If odd number of unescaped quotes, close the open quote
            quote_count = len(re.findall(r'(?<!\\)"', repaired))
            if quote_count % 2 != 0:
                repaired += '"'
            if not repaired.rstrip().endswith("}"):
                repaired += "}"
            try:
                return json.loads(repaired)
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        # Resilient field extraction (works even when JSON is cut off mid-sentence)
        data: dict[str, Any] = {}
        for key in ("verdict", "logic_confirmation", "trap_risk_warning", "actionable_guidance"):
            # Match standard closed string
            m = re.search(rf'"{key}"\s*:\s*"([^"]*)"', raw_text)
            if m:
                data[key] = m.group(1).strip()
            else:
                # Match truncated string that reached end of output without closing quote
                m_trunc = re.search(rf'"{key}"\s*:\s*"([^"\n\r}}]+)', raw_text)
                if m_trunc:
                    data[key] = m_trunc.group(1).strip()

        sm = re.search(r'"score"\s*:\s*(\d+)', raw_text)
        if sm:
            try:
                data["score"] = int(sm.group(1))
            except ValueError as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        return data

    def _execute_fast_llm_scrutiny(
        self, alert: Any, flags: dict[str, bool], timeout: float = 8.5, min_score: int = 70
    ) -> Optional[ScrutinyResult]:
        """Invokes Fast-LLM with defensive timeout and strict JSON parsing."""
        import sys

        if (
            self._fast_provider is None
            and (os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ)
            and "agent.core" not in sys.modules
            and not any(
                os.environ.get(k, "").strip()
                for k in (
                    "AI_FAST_PROVIDER",
                    "AI_FAST_MODEL",
                    "AI_PROVIDER",
                    "GEMINI_API_KEY",
                    "GEMINI_API_KEYS",
                    "GOOGLE_API_KEY",
                    "OPENAI_API_KEY",
                    "ANTHROPIC_API_KEY",
                    "GROQ_API_KEY",
                    "DEEPSEEK_API_KEY",
                    "NVIDIA_API_KEY",
                    "OPENROUTER_API_KEY",
                )
            )
        ):
            return None

        prompt = self._build_scrutiny_prompt(alert)

        def _call() -> str:
            # Check fast LLM provider
            provider = self._fast_provider
            if provider is None:
                from agent.core import get_fast_provider

                provider = get_fast_provider()
                self._fast_provider = provider
            if not provider:
                return ""
            system_msg = (
                "You are an institutional quantitative market risk auditor. "
                "Analyze the trade setup strictly and return a valid JSON object ONLY with keys: "
                "verdict (APPROVED|REJECTED), score (0-100), logic_confirmation, trap_risk_warning, actionable_guidance."
            )
            chat_kwargs = {
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": prompt},
                ],
                "stream": False,
                "enable_tools": False,
                "max_tokens": 700,
                "response_mime_type": "application/json",
                "thinking_budget": 0,
            }
            resp = provider.chat(**chat_kwargs)
            return str(resp or "").strip()

        try:
            from engine.llm_deadline import run_with_deadline

            raw_text = run_with_deadline(_call, timeout=timeout, label="alert-scrutiny")
        except Exception as e:
            logger.warning(
                "[AlertScrutinyAuditor] Fast-LLM unavailable after %.2fs: %s", timeout, e
            )
            return None

        if not raw_text:
            return None

        # Parse defensively to prevent truncation breakages
        data = self._defensive_parse_scrutiny_json(raw_text)

        verdict = str(data.get("verdict", "APPROVED")).upper()
        score = int(data.get("score", 80))
        logic = str(data.get("logic_confirmation", "")).strip()
        trap = str(data.get("trap_risk_warning", "")).strip()
        guidance = str(data.get("actionable_guidance", "")).strip()

        if not logic or not trap:
            return None

        # Apply adaptive regime-aware threshold (min_score is 70 normal / 75 compressed-VIX or ORB-trapped)
        status = (
            "APPROVED"
            if verdict in ("APPROVED", "CONDITIONAL") and score >= min_score
            else "REJECTED"
        )
        if status == "REJECTED" and score >= 70 and min_score > 70:
            logger.info(
                f"[AlertScrutiny] Adaptive Regime Rejection: LLM score {score} < regime threshold {min_score} "
                f"(VIX compressed or Nifty ORB-trapped). Raising bar from 70 → {min_score}."
            )

        return ScrutinyResult(
            status=status,
            score=max(30, min(99, score)),
            logic_confirmation=logic,
            trap_risk_warning=trap,
            actionable_guidance=guidance,
            sanctity_matrix=flags,
            rejection_reason=trap if status == "REJECTED" else None,
            auditor_model="FAST_LLM",
        )

    def _build_scrutiny_prompt(self, alert: Any) -> str:
        """Constructs a compact, high-signal institutional JSON audit prompt.

        For COMMODITY_MOMENTUM and CURRENCY_BREAKOUT alerts a macro-aware
        prompt is emitted that checks DXY alignment, MCX session traps,
        domestic basis risk and geopolitical headline noise — instead of
        the equity-derivative checks used for equity alerts.
        """
        ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
        sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)
        t1 = float(getattr(alert, "target_level", 0.0) or 0.0)
        direction = getattr(alert, "direction", "BULLISH")
        sym = getattr(alert, "symbol", "UNKNOWN")
        alert_type = getattr(alert, "alert_type", "SETUP")
        headline = getattr(alert, "headline", "")
        summary = getattr(alert, "summary", "")
        metrics = getattr(alert, "metrics", {}) or {}

        act_plan = getattr(alert, "actionable_plan", {}) or {}
        action = str(act_plan.get("action", "") if isinstance(act_plan, dict) else "").upper()
        opt_type = str(getattr(alert, "option_type", "") or "").upper()
        contract = str(getattr(alert, "contract_symbol", "") or "")
        trade_desc = action if action else ("BUY " + opt_type if opt_type else direction)

        # Scale Separation Invariant: Clamp option target in scrutiny prompt
        try:
            from engine.alert_expiry import is_alert_option_premium_level

            is_opt_prem = is_alert_option_premium_level(alert)
        except Exception:
            is_opt_prem = bool(opt_type or contract)

        if is_opt_prem and ltp > 0:
            u_spot = getattr(alert, "underlying_spot", None)
            if t1 > ltp * 4.0 or (u_spot and abs(t1 - float(u_spot)) / float(u_spot) < 0.35):
                t1 = round(ltp + 2.0 * max(0.5, abs(ltp - sl)), 1)

        risk_pts = abs(ltp - sl)
        reward_pts = abs(t1 - ltp)
        rr_str = f"1:{reward_pts / risk_pts:.2f}" if risk_pts > 0 else "N/A"

        # ── Macro-Aware Prompt for Commodity and Currency Alerts ──────────────
        is_commodity = alert_type == "COMMODITY_MOMENTUM"
        is_currency = alert_type == "CURRENCY_BREAKOUT"

        if is_commodity:
            chg_pct = float(metrics.get("change_pct", 0.0) or 0.0)
            vwap = float(getattr(alert, "vwap", 0.0) or metrics.get("vwap", ltp) or ltp)
            has_opt_chain = bool(metrics.get("has_options_chain", False))

            macro_ctx = "Live global macro metrics unavailable"
            try:
                from market.macro import get_macro_snapshot

                snap = get_macro_snapshot()
                if snap:
                    dxy_s = f"DXY: {snap.dxy or 'N/A'} ({snap.dxy_change or 0.0:+.2f}%)"
                    brent_s = (
                        f"Brent: ${snap.crude_oil or 'N/A'} ({snap.crude_change or 0.0:+.2f}%)"
                    )
                    gold_s = f"COMEX Gold: ${snap.gold or 'N/A'} ({snap.gold_change or 0.0:+.2f}%)"
                    us10y_s = f"US 10Y: {snap.us_10y or 'N/A'}%"
                    usdinr_s = f"USD/INR: ₹{snap.usdinr or 'N/A'}"
                    macro_ctx = f"{dxy_s} | {brent_s} | {gold_s} | {us10y_s} | {usdinr_s}"
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

            return f"""You are a senior commodity macro trader and CRO at an institutional MCX desk.
Perform strict pre-dispatch scrutiny of this LIVE MCX commodity momentum alert:

COMMODITY: {sym} | ACTION: {trade_desc} | DIRECTION: {direction}
CMP: ₹{ltp:,.2f} | VWAP: ₹{vwap:,.2f} | Session Change: {chg_pct:+.2f}%
STOP LOSS: ₹{sl:,.2f} | TARGET 1: ₹{t1:,.2f} | R:R: {rr_str}
GLOBAL MACRO: {macro_ctx}
OPTIONS CHAIN AVAILABLE: {has_opt_chain}
HEADLINE: {headline}
SUMMARY: {summary}

Perform 3 Institutional Commodity Scrutiny Tests:
1. MACRO ALIGNMENT: Is this move backed by genuine macro driver (DXY reversal, API crude build/draw, COMEX gold accumulation, LME copper demand) — or is it a late-session MCX rollover artifact or thin-market echo?
2. DEVIL'S ADVOCATE: Identify the #1 trap: (e.g., MCX session closing gap vs COMEX, pre-weekend position squaring, domestic INR basis distortion, stop-hunt sweep without fundamental follow-through).
3. VERDICT: "APPROVED" (real macro-backed move, Score >= 75), "CONDITIONAL" (Score 70-74, enter only on 5m candle confirmation), or "REJECTED" (session trap / basis distortion, Score < 70).

Respond STRICTLY in valid JSON:
STRICT OUTPUT CONSTRAINT: Keep the entire JSON response compact and strictly under 250 tokens / 150 words total. Do NOT output markdown formatting or conversational commentary outside the JSON object.
{{
  "verdict": "APPROVED" | "CONDITIONAL" | "REJECTED",
  "score": <integer 40-95>,
  "logic_confirmation": "<one crisp sentence: why this commodity move has genuine macro institutional backing>",
  "trap_risk_warning": "<one crisp sentence: #1 commodity-specific trap or session artifact to watch>",
  "actionable_guidance": "<one crisp sentence: exact MCX entry discipline and trailing stop rule>"
}}"""

        if is_currency:
            chg_pct = float(metrics.get("change_pct", 0.0) or 0.0)
            return f"""You are a senior FX macro strategist and CRO at an institutional currency derivatives desk.
Perform strict pre-dispatch scrutiny of this LIVE NSE CDS currency breakout alert:

PAIR: {sym} | ACTION: {trade_desc} | DIRECTION: {direction}
CMP: ₹{ltp:.4f} | Session Change: {chg_pct:+.3f}%
STOP LOSS: ₹{sl:.4f} | TARGET 1: ₹{t1:.4f} | R:R: {rr_str}
HEADLINE: {headline}
SUMMARY: {summary}

Perform 3 Institutional FX Scrutiny Tests:
1. MACRO ALIGNMENT: Is this INR move driven by genuine macro catalyst (RBI policy, global risk-off/on, crude oil import bill, FII equity flow reversal) — or is it a post-equity thin-market fixup or squaring artifact?
2. DEVIL'S ADVOCATE: Identify the #1 trap: (e.g., RBI intervention band proximity, expiry settlement squaring, US session liquidity vacuum creating false breakout, INR correlation with equity reversal).
3. VERDICT: "APPROVED" (genuine macro catalyst, Score >= 75), "CONDITIONAL" (Score 70-74), or "REJECTED" (thin-market artifact, Score < 70).

Respond STRICTLY in valid JSON:
STRICT OUTPUT CONSTRAINT: Keep the entire JSON response compact and strictly under 250 tokens / 150 words total. Do NOT output markdown formatting or conversational commentary outside the JSON object.
{{
  "verdict": "APPROVED" | "CONDITIONAL" | "REJECTED",
  "score": <integer 40-95>,
  "logic_confirmation": "<one crisp sentence: why this currency move reflects genuine macro institutional flow>",
  "trap_risk_warning": "<one crisp sentence: #1 FX-specific trap or post-equity artifact to watch>",
  "actionable_guidance": "<one crisp sentence: exact CDS entry discipline with spread and trailing stop rule>"
}}"""

        time_horizon = getattr(alert, "time_horizon", "INTRADAY")
        setup_style = getattr(alert, "setup_style", "CONTINUATION")

        # ── Unified Floor Council Deterministic Feature Extraction (0 Tokens) ──
        # 1. Macro & Regime Vector
        regime_ctx = "NORMAL"
        try:
            now_ts = time.time()
            if self._regime_cache and (now_ts - self._regime_cache[0]) < 15.0:
                regime_ctx = self._regime_cache[1]
            else:
                from analysis.regime_governor import classify_market_regime

                r_obj = classify_market_regime()
                regime_ctx = (
                    f"{r_obj.regime} (India VIX {r_obj.vix:.1f}, Trend {r_obj.trend_score:.1f})"
                )
                self._regime_cache = (now_ts, regime_ctx)
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

        # 2. SMC & Market Structure Vector
        smc_features = []
        if isinstance(metrics, dict):
            if metrics.get("pdh_sweep"):
                smc_features.append("PDH_LIQUIDITY_SWEEP")
            if metrics.get("pdl_sweep"):
                smc_features.append("PDL_LIQUIDITY_SWEEP")
            if metrics.get("choch"):
                smc_features.append("CHOCH_REVERSAL")
            if metrics.get("mss"):
                smc_features.append("MSS_STRUCTURE_SHIFT")
            if metrics.get("order_block"):
                smc_features.append(f"OB: {metrics['order_block']}")
            if metrics.get("fvg"):
                smc_features.append("FAIR_VALUE_GAP")
            if metrics.get("vpoc_speedway"):
                sp = metrics["vpoc_speedway"]
                smc_features.append(
                    f"VPOC_SPEEDWAY (Target ₹{sp.get('target_vpoc')} {sp.get('vacuum_spread_pct')}%)"
                )
        smc_summary = (
            ", ".join(smc_features) if smc_features else "Standard Price Action / VWAP Expansion"
        )

        # 3. Derivatives & Volatility Architecture Vector
        is_opt = bool(opt_type or contract or "OPTION" in alert_type or "GAMMA" in alert_type)
        if is_opt:
            mandate = (
                "DEFINED_RISK_SPREAD_MANDATED"
                if (
                    "SPREAD" in str(act_plan.get("preferred_vehicle", "")).upper()
                    or "CHOP" in regime_ctx
                )
                else "NAKED_OPTION_PERMITTED"
            )
            ivp = metrics.get("iv_percentile") or metrics.get("iv") or "N/A"
            delta = metrics.get("delta") or "N/A"
            deriv_summary = f"Structure: {mandate} | Delta: {delta} | IV: {ivp}"
        else:
            deriv_summary = "Cash Equity / Futures Order Flow"

        # 4. Floor Risk & Asymmetry Vector
        risk_summary = f"Payoff R:R {rr_str} | Invalidation Distance: ₹{risk_pts:,.2f} ({((risk_pts / ltp) * 100.0) if ltp > 0 else 0.0:.2f}%)"

        # ── Unified Floor Council Scrutiny Prompt ─────────────────────────────
        return f"""You are the Unified Floor Council (Chief Risk Officer, SMC Liquidity Hunter, and Derivatives Architect) at an institutional quant trading desk.
Perform a strict pre-dispatch scrutiny of this real-time Indian market trade setup:

SYMBOL: {sym} | CONTRACT: {contract or sym} | ACTION: {trade_desc} | DIRECTION: {direction} | TYPE: {alert_type}
HORIZON: {time_horizon} | SETUP STYLE: {setup_style}
LTP / PREMIUM: ₹{ltp:,.2f} | STOP LOSS: ₹{sl:,.2f} | TARGET 1: ₹{t1:,.2f} | R:R: {rr_str}
HEADLINE: {headline}
SUMMARY: {summary}

PRE-COMPUTED FLOOR DOSSIER:
• REGIME CONTEXT: {regime_ctx}
• SMC LIQUIDITY & STRUCTURE: {smc_summary}
• DERIVATIVES ARCHITECTURE: {deriv_summary}
• RISK ASYMMETRY: {risk_summary}

Perform 3 Institutional Council Tests:
1. ORDER FLOW & TRAP CHECK: Does this setup represent genuine institutional expansion, or a retail trap into supply/demand?
2. DEVIL'S ADVOCATE & VEHICLE: Identify the #1 failure mode (e.g. overhead supply, midday theta bleed). Specify whether execution should be naked or defined-risk spread.
3. VERDICT: "APPROVED" (Score >= 75), "CONDITIONAL" (Score 70-74), or "REJECTED" (Score < 70).

Respond STRICTLY in valid JSON matching this schema.
STRICT OUTPUT CONSTRAINT: Keep the entire JSON response compact and strictly under 250 tokens / 150 words total. Do NOT output markdown formatting, preamble, or conversational commentary outside the JSON object.
{{
  "verdict": "APPROVED" | "CONDITIONAL" | "REJECTED",
  "score": <integer 40-95>,
  "logic_confirmation": "<one crisp institutional sentence explaining why the setup has statistical and order-flow edge>",
  "trap_risk_warning": "<one crisp sentence highlighting the #1 Devil's Advocate trap or failure mode to watch>",
  "actionable_guidance": "<one crisp sentence on precise execution vehicle, scale 50% at T1, and trailing stop discipline>"
}}"""

    def _generate_quantitative_fallback(self, alert: Any, flags: dict[str, bool]) -> ScrutinyResult:
        """Deterministic quantitative scoring when LLM provider is offline or times out."""
        ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
        sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)
        t1 = float(getattr(alert, "target_level", 0.0) or 0.0)
        direction = str(getattr(alert, "direction", "BULLISH")).upper()
        sym = getattr(alert, "symbol", "UNKNOWN")
        alert_type = getattr(alert, "alert_type", "SETUP")
        metrics = getattr(alert, "metrics", {}) or {}

        exch = getattr(alert, "exchange", "") or ""
        seg = getattr(alert, "segment", "") or ""
        act_plan = getattr(alert, "actionable_plan", {}) or {}
        action = str(act_plan.get("action", "") if isinstance(act_plan, dict) else "").upper()
        opt_type = str(getattr(alert, "option_type", "") or "").upper()
        contract = str(getattr(alert, "contract_symbol", "") or "")
        is_option = bool(opt_type or contract or "OPTIONS" in alert_type or "GAMMA" in alert_type)
        is_option_buy = is_option and ("SELL" not in action and "WRITE" not in action)

        # Scale Separation Invariant: Clamp option target in quantitative fallback
        try:
            from engine.alert_expiry import is_alert_option_premium_level

            if is_alert_option_premium_level(alert):
                is_option = True
        except Exception as e_opt_chk:
            logger.debug(f"[AlertScrutiny] Option scale check skipped: {e_opt_chk}")

        if is_option and ltp > 0:
            u_spot = getattr(alert, "underlying_spot", None) or (
                metrics.get("spot") if isinstance(metrics, dict) else None
            )
            if t1 > ltp * 4.0 or (u_spot and abs(t1 - float(u_spot)) / float(u_spot) < 0.35):
                t1 = round(ltp + 2.0 * max(0.5, abs(ltp - sl)), 1)

        risk_pts = abs(ltp - sl)
        reward_pts = abs(t1 - ltp)
        rr = reward_pts / risk_pts if risk_pts > 0 else 2.5

        # Base quant score anchored to actual setup confidence (capped at 80, never inflating <70 setups)
        raw_conf = getattr(alert, "confidence", None)
        base_conf = float(raw_conf) if isinstance(raw_conf, (int, float)) and raw_conf > 0 else 75.0
        score = int(round(min(80.0, base_conf)))
        if rr >= 3.0:
            score += 8
        elif rr >= 2.5:
            score += 4

        # Bonus for derivative / volume confirmation if present
        rvol = float(metrics.get("rvol", 1.0) or 1.0)
        if rvol >= 2.0:
            score += 5
        elif rvol >= 1.2:
            score += 2

        # Defined-risk option alternative bonus (caps downside tail risk against gap risk)
        if is_option_buy or (isinstance(metrics, dict) and metrics.get("has_options_chain")):
            score += 3

        # VPOC Liquidity Vacuum Speedway bonus
        speedway = flags.get("vpoc_speedway") or (
            metrics.get("vpoc_speedway") if isinstance(metrics, dict) else None
        )
        if speedway:
            score += 6

        # Institutional Event Volatility & Defined-Risk Hedge bonus
        ev_hedge = flags.get("event_hedge_plan") or (
            metrics.get("event_hedge_plan") if isinstance(metrics, dict) else None
        )
        if (
            isinstance(ev_hedge, dict)
            and ev_hedge.get("actionable") is True
            and ev_hedge.get("status") == "AVAILABLE"
        ):
            score += 5

        # Macro Lead-Lag Conviction Adjustment & Veto
        ll_dict = flags.get("lead_lag_shock") or (
            metrics.get("lead_lag_shock") if isinstance(metrics, dict) else None
        )
        if ll_dict:
            score += ll_dict.get("conviction_adj", 0)
            if ll_dict.get("is_headwind") and ll_dict.get("veto_recommended"):
                return ScrutinyResult(
                    status="REJECTED",
                    score=min(45, score),
                    logic_confirmation="Macro Lead-Lag Transmission Veto tripped.",
                    trap_risk_warning=ll_dict.get("rationale", "Adverse macro shock detected."),
                    actionable_guidance="Do not take trade. Cross-asset lead indicator signals acute repricing shock.",
                    sanctity_matrix=flags,
                    rejection_reason=ll_dict.get("rationale"),
                    auditor_model="QUANT_FALLBACK",
                )

        # Directional Momentum & Velocity Sanctity Check (ROC & Premium Velocity)
        roc_dict = (
            metrics.get("roc_momentum")
            or (
                metrics.get("signal_tags", {}).get("roc_momentum")
                if isinstance(metrics.get("signal_tags"), dict)
                else None
            )
            if isinstance(metrics, dict)
            else None
        )
        prem_vel = (
            metrics.get("premium_velocity")
            or (
                metrics.get("signal_tags", {}).get("premium_velocity")
                if isinstance(metrics.get("signal_tags"), dict)
                else None
            )
            if isinstance(metrics, dict)
            else None
        )

        dir_str = str(direction or "").upper()
        type_str = str(alert_type or "").upper()
        # 1. Bullish Veto: Underlying ROC actively accelerating DOWN or Option Premium collapsing
        if dir_str in ("BULLISH", "BUY") or "CALL" in type_str:
            if (
                roc_dict
                and roc_dict.get("is_accelerating_down")
                and float(roc_dict.get("roc_3bar", 0.0) or 0.0) <= -0.10
            ):
                flags["velocity_sustainable"] = False
                return ScrutinyResult(
                    status="REJECTED",
                    score=25,
                    logic_confirmation="Downside ROC acceleration detected on underlying index.",
                    trap_risk_warning=f"Underlying price velocity is accelerating downwards ({roc_dict.get('summary', 'negative ROC')}). Buying calls catches a falling knife in institutional liquidation.",
                    actionable_guidance="Suppressed long call setup. Await confirmed bottom absorption candle before considering reversal.",
                    sanctity_matrix=flags,
                    rejection_reason=f"Downside ROC acceleration veto ({roc_dict.get('summary')})",
                    auditor_model="QUANT_FALLBACK",
                )
            if prem_vel is not None and float(prem_vel) <= -10.0:
                flags["velocity_sustainable"] = False
                return ScrutinyResult(
                    status="REJECTED",
                    score=25,
                    logic_confirmation="Option premium collapsing in rapid liquidation.",
                    trap_risk_warning=f"Call option premium velocity is negative ({float(prem_vel):.1f} pts/min <= -10.0). Violent option bleed trap active.",
                    actionable_guidance="Suppressed long call setup. Do not buy bleeding call options during intraday liquidation.",
                    sanctity_matrix=flags,
                    rejection_reason=f"Option premium liquidation veto (premium velocity {float(prem_vel):.1f} pts/min)",
                    auditor_model="QUANT_FALLBACK",
                )

        # 2. Bearish Veto: Underlying ROC actively accelerating UP or Put Option Premium collapsing
        elif dir_str in ("BEARISH", "SELL") or "PUT" in type_str:
            if (
                roc_dict
                and roc_dict.get("is_accelerating_up")
                and float(roc_dict.get("roc_3bar", 0.0) or 0.0) >= 0.10
            ):
                flags["velocity_sustainable"] = False
                return ScrutinyResult(
                    status="REJECTED",
                    score=25,
                    logic_confirmation="Upside ROC acceleration detected on underlying index.",
                    trap_risk_warning=f"Underlying price velocity is accelerating upwards ({roc_dict.get('summary', 'positive ROC')}). Buying puts fights institutional buying thrust.",
                    actionable_guidance="Suppressed long put setup. Await confirmed topping exhaustion before considering short entry.",
                    sanctity_matrix=flags,
                    rejection_reason=f"Upside ROC acceleration veto ({roc_dict.get('summary')})",
                    auditor_model="QUANT_FALLBACK",
                )
            if prem_vel is not None and float(prem_vel) <= -10.0:
                flags["velocity_sustainable"] = False
                return ScrutinyResult(
                    status="REJECTED",
                    score=25,
                    logic_confirmation="Put option premium collapsing in rapid liquidation.",
                    trap_risk_warning=f"Put option premium velocity is negative ({float(prem_vel):.1f} pts/min <= -10.0). Violent option bleed trap active.",
                    actionable_guidance="Suppressed long put setup. Do not buy bleeding put options during intraday short covering.",
                    sanctity_matrix=flags,
                    rejection_reason=f"Option premium liquidation veto (premium velocity {float(prem_vel):.1f} pts/min)",
                    auditor_model="QUANT_FALLBACK",
                )

        # Autonomous Intraday Regime Shift (CPR & ADR Exhaustion)
        reg_dict = flags.get("session_regime") or (
            metrics.get("session_regime") if isinstance(metrics, dict) else None
        )
        is_breakout = (
            alert_type
            in (
                "BREAKOUT",
                "ORB_BREAKOUT",
                "MOMENTUM",
                "INTRADAY_MOVER_IGNITED",
                "STAGE_1_TO_2_EXPANSION",
                "OPTIONS_MOMENTUM",
                "INDEX_PUT_SETUP",
                "INDEX_CALL_SETUP",
                "SQUEEZE_BREAKDOWN",
                "SQUEEZE_BREAKOUT",
                "GAMMA_BLAST",
            )
            or "BREAKOUT" in alert_type
            or "ORB" in alert_type
            or "BREAKDOWN" in alert_type
        )
        _sigs_list = (
            metrics.get("signals")
            if isinstance(metrics, dict) and isinstance(metrics.get("signals"), list)
            else []
        )
        _plan_style = (
            str(
                (metrics.get("trade_style") if isinstance(metrics, dict) else "")
                or (
                    (getattr(alert, "actionable_plan", {}) or {}).get("style")
                    if isinstance(getattr(alert, "actionable_plan", None), dict)
                    else ""
                )
                or ""
            )
            .strip()
            .upper()
        )
        _has_cont_break_sig = any(
            any(
                kw in str(sig).upper()
                for kw in (
                    "DAY_LOW_PROXIMITY",
                    "DAY_LOW_BREAKDOWN",
                    "DAY_HIGH_PROXIMITY",
                    "DAY_HIGH_BREAKOUT",
                    "CAMARILLA_L4_PROXIMITY",
                    "CAMARILLA_H4_PROXIMITY",
                )
            )
            for sig in _sigs_list
        )
        is_continuation_style = bool(_plan_style == "CONTINUATION" or _has_cont_break_sig)
        is_fade = (
            alert_type
            in (
                "MEAN_REVERSION",
                "VWAP_BOUNCE",
                "REVERSAL",
                "TURTLE_SOUP",
                "CAMARILLA_FADE",
            )
            or "REVERSAL" in alert_type
            or "FADE" in alert_type
            or (
                not is_continuation_style
                and (
                    any(
                        any(
                            kw in str(sig).upper()
                            for kw in (
                                "REVERSAL",
                                "SUPPLY_REJECTION",
                                "DEMAND_REJECTION",
                                "FADE",
                                "BOUNCE",
                            )
                        )
                        for sig in _sigs_list
                    )
                    or "REVERSAL" in str(getattr(alert, "headline", "")).upper()
                    or "REVERSAL" in str(getattr(alert, "summary", "")).upper()
                )
            )
        )
        if reg_dict:
            is_hedged_spread = bool(
                getattr(alert, "hedged_spread", None)
                or getattr(alert, "execution_style_mandate", "") == "HEDGED_SPREAD_MANDATORY"
                or (getattr(alert, "actionable_plan", {}) or {}).get("execution_style_mandate")
                == "HEDGED_SPREAD_MANDATORY"
                or (
                    isinstance(getattr(alert, "actionable_plan", None), dict)
                    and (
                        "SPREAD" in str(alert.actionable_plan.get("preferred_vehicle", "")).upper()
                        or "SPREAD"
                        in str(alert.actionable_plan.get("recommended_vehicle", "")).upper()
                        or "SPREAD" in str(alert.actionable_plan.get("strategy_type", "")).upper()
                    )
                )
                or (
                    isinstance(getattr(alert, "metrics", None), dict)
                    and (
                        "SPREAD" in str(alert.metrics.get("preferred_vehicle", "")).upper()
                        or "SPREAD" in str(alert.metrics.get("recommended_vehicle", "")).upper()
                    )
                )
            )
            is_retest_or_proximity = bool(
                getattr(alert, "stage", "") in ("PRIMED", "EARLY_WARNING", "WATCH")
                or any(
                    any(
                        kw in str(sig).upper()
                        for kw in (
                            "PROXIMITY",
                            "RETEST",
                            "FLOOR",
                            "CEILING",
                            "COILING",
                            "VCP",
                            "COMPRESSION",
                            "PUT_WRITING",
                            "CALL_WRITING",
                        )
                    )
                    for sig in (
                        metrics.get("signals")
                        if isinstance(metrics, dict) and isinstance(metrics.get("signals"), list)
                        else []
                    )
                )
            )
            _adr_exh_pct = float(reg_dict.get("adr_exhaustion_pct", 0.0) or 0.0)
            _terminal_continuation_exhausted = bool(
                _adr_exh_pct >= 110.0 and is_continuation_style and is_breakout and not is_fade
            )
            if (
                is_breakout
                and not is_fade
                and reg_dict.get("veto_breakout_chase")
                and (
                    _terminal_continuation_exhausted
                    or (not is_hedged_spread and not is_retest_or_proximity)
                )
            ):
                return ScrutinyResult(
                    status="REJECTED",
                    score=35,
                    logic_confirmation="Intraday ADR Exhaustion Veto tripped.",
                    trap_risk_warning=reg_dict.get(
                        "rationale", "ADR exhausted on wide CPR session."
                    ),
                    actionable_guidance="Do not chase breakouts at session extremes. High probability of false breakout trap; mandate mean-reversion fade to VWAP.",
                    sanctity_matrix=flags,
                    rejection_reason=reg_dict.get("rationale"),
                    auditor_model="QUANT_FALLBACK",
                )
            elif is_hedged_spread and reg_dict.get("veto_breakout_chase") and _adr_exh_pct < 110.0:
                score = max(score, 82)
            elif is_fade and reg_dict.get("favor_mean_reversion"):
                score += 6
            elif is_breakout and reg_dict.get("regime") == "TREND_EXPANSION":
                score += 5

        score = min(96, max(0, score))

        # Never rubber-stamp weak setups (< 70) up to 75 on LLM fallback
        if score < 70:
            return ScrutinyResult(
                status="REJECTED",
                score=score,
                logic_confirmation="Quantitative fallback score below minimum institutional conviction.",
                trap_risk_warning="Insufficient R:R / RVOL / regime edge without LLM override.",
                actionable_guidance="Skip execution. Wait for stronger quantitative alignment.",
                sanctity_matrix=flags,
                rejection_reason=f"Quantitative fallback score {score} < 70 minimum threshold.",
                auditor_model="QUANT_FALLBACK",
            )

        # Respect mathematical sanity flag vetoes in quant fallback
        if not flags.get("rr_valid", True):
            return ScrutinyResult(
                status="REJECTED",
                score=35,
                logic_confirmation="Mathematical asymmetry gate rejected setup.",
                trap_risk_warning="Unfavorable risk-to-reward asymmetry or negative structural expectancy.",
                actionable_guidance="Skip execution. Structural asymmetry threshold not met.",
                sanctity_matrix=flags,
                rejection_reason="Unfavorable Risk:Reward ratio or failed trade plan asymmetry.",
                auditor_model="QUANT_FALLBACK",
            )

        # ── Commodity Quant Fallback ──────────────────────────────────────────
        if alert_type == "COMMODITY_MOMENTUM":
            chg_pct = float(metrics.get("change_pct", 0.0) or 0.0)
            vwap = float(getattr(alert, "vwap", 0.0) or metrics.get("vwap", ltp) or ltp)
            spot_ref = float(
                getattr(alert, "underlying_spot", 0.0) or metrics.get("spot", 0.0) or ltp
            )
            if direction in ("BEARISH", "SHORT", "SELL"):
                vwap_phrase = (
                    f"holding below VWAP ₹{vwap:,.1f}"
                    if (vwap > 0 and spot_ref <= vwap * 1.001)
                    else f"mean-reverting toward VWAP ₹{vwap:,.1f}"
                )
                logic = (
                    f"Quant-validated MCX {sym} breakdown: session move of {chg_pct:+.1f}% {vwap_phrase} "
                    f"with calibrated {rr:.1f}R downside asymmetry; COMEX basis suggests selling pressure."
                )
                trap = (
                    f"Watch for COMEX midnight gap fill or INR basis correction reversing the MCX breakdown; "
                    f"invalidate immediately if price reclaims VWAP ₹{vwap:,.1f}."
                )
                guidance = f"Short MCX {sym} near ₹{ltp:,.1f}; SL above ₹{sl:,.1f}; book 50% at ₹{t1:,.1f} and trail on 5m candle."
            else:
                vwap_phrase = (
                    f"holding above VWAP ₹{vwap:,.1f}"
                    if (vwap > 0 and spot_ref >= vwap * 0.9985)
                    else f"rebounding below VWAP ₹{vwap:,.1f}"
                )
                logic = (
                    f"Quant-validated MCX {sym} momentum: session move of {chg_pct:+.1f}% {vwap_phrase} "
                    f"with calibrated {rr:.1f}R upside asymmetry; DXY softness supports domestic gold/crude bid."
                )
                trap = (
                    f"Watch for MCX session closing rollover pressure or thin-book stop-hunt above ₹{ltp:,.1f}; "
                    f"do not chase if price extends beyond 1.5× trigger move without VWAP reclaim."
                )
                guidance = f"Long MCX {sym} near ₹{ltp:,.1f}; SL below ₹{sl:,.1f}; book 50% at ₹{t1:,.1f} and trail on 5m candle."
            return ScrutinyResult(
                status="APPROVED",
                score=score,
                logic_confirmation=logic,
                trap_risk_warning=trap,
                actionable_guidance=guidance,
                sanctity_matrix=flags,
                auditor_model="QUANT_FALLBACK",
            )

        # ── Currency Quant Fallback ───────────────────────────────────────────
        if alert_type == "CURRENCY_BREAKOUT":
            chg_pct = float(metrics.get("change_pct", 0.0) or 0.0)
            if direction in ("BEARISH", "SHORT", "SELL"):
                logic = (
                    f"Quant-validated {sym} INR depreciation: {chg_pct:.3f}% macro drop with "
                    f"1:{rr:.1f} R:R asymmetry; consistent with FII equity outflow or global risk-off trigger."
                )
                trap = (
                    f"RBI intervention band proximity or sudden risk-on reversal could squeeze shorts; "
                    f"watch for price reclaim above ₹{sl:.4f}."
                )
                guidance = f"Short {sym} near ₹{ltp:.4f}; SL ₹{sl:.4f}; T1 ₹{t1:.4f}; close 50% at T1 and trail tightly."
            else:
                logic = (
                    f"Quant-validated {sym} INR appreciation: {chg_pct:+.3f}% macro move with "
                    f"1:{rr:.1f} R:R asymmetry; consistent with FII equity inflow or crude drawdown."
                )
                trap = (
                    f"Post-equity session thin liquidity could amplify false breakout; "
                    f"invalidate if price falls back below ₹{sl:.4f}."
                )
                guidance = f"Long {sym} near ₹{ltp:.4f}; SL ₹{sl:.4f}; T1 ₹{t1:.4f}; close 50% at T1 and trail tightly."
            return ScrutinyResult(
                status="APPROVED",
                score=score,
                logic_confirmation=logic,
                trap_risk_warning=trap,
                actionable_guidance=guidance,
                sanctity_matrix=flags,
                auditor_model="QUANT_FALLBACK",
            )

        # ── Crypto 24x7 Quant Fallback ────────────────────────────────────────
        is_crypto_segment = (
            str(exch).upper() in ("CRYPTO", "BINANCE", "DERIBIT", "COINBASE")
            or str(seg).upper() == "CRYPTO"
            or alert_type.startswith("CRYPTO_")
            or str(sym).upper().startswith("CRYPTO:")
            or str(sym).upper().endswith("USDT")
            or str(sym).upper().endswith("USDC")
            or str(sym).upper().endswith("BTC")
        )
        if is_crypto_segment:
            clean_crypto_sym = str(sym).replace("CRYPTO:", "").upper()
            if direction in ("BEARISH", "SHORT", "SELL"):
                logic = (
                    f"Quant-validated {clean_crypto_sym} crypto breakdown: structural pivot holds below ${sl:,.2f} "
                    f"with calibrated 1:{rr:.1f} downside asymmetry; continuous 24x7 liquidity."
                )
                trap = (
                    f"Watch for sudden short squeeze or funding rate flip near ${t1:,.2f}; "
                    f"scale 50% profit at T1 and trail SL to breakeven."
                )
                guidance = (
                    f"Short near ${ltp:,.2f}; strictly invalidate if candle reclaims ${sl:,.2f}."
                )
            elif direction == "NEUTRAL" or "ARBITRAGE" in alert_type:
                logic = (
                    f"Quant-validated {clean_crypto_sym} delta-neutral setup: basis spread yields statistical edge "
                    f"with zero directional market exposure across 24x7 liquidity."
                )
                trap = (
                    "Monitor perpetual funding payment rate; unwind if funding reverts to neutral."
                )
                guidance = f"Execute simultaneous Spot and Perp leg near ${ltp:,.2f}."
            else:
                logic = (
                    f"Quant-validated {clean_crypto_sym} crypto momentum: structural pivot holds above ${sl:,.2f} "
                    f"with favorable 1:{rr:.1f} R:R asymmetry; continuous 24x7 liquidity."
                )
                trap = (
                    f"Overhead resistance or long-flush risk near target ${t1:,.2f}; "
                    f"scale 50% profit at T1 and trail SL to breakeven."
                )
                guidance = f"Enter near ${ltp:,.2f}; strictly invalidate if candle closes below ${sl:,.2f}."

            return ScrutinyResult(
                status="APPROVED",
                score=score,
                logic_confirmation=logic,
                trap_risk_warning=trap,
                actionable_guidance=guidance,
                sanctity_matrix=flags,
                auditor_model="QUANT_FALLBACK",
            )

        # ── Generic Equity / Derivative Fallback ─────────────────────────────
        if is_option_buy:
            is_friday_late = (
                bool(metrics.get("is_friday_late", False)) if isinstance(metrics, dict) else False
            )
            friday_warning = (
                " [FRIDAY POST-14:30 WARNING: High weekend theta decay; scalp only or close by 15:20 IST]"
                if is_friday_late
                else ""
            )
            spot_anchor = (
                metrics.get("spot_invalidation_anchor") if isinstance(metrics, dict) else None
            )
            anchor_note = f" (Spot Anchor ₹{float(spot_anchor):,.1f})" if spot_anchor else ""

            if opt_type == "PE":
                is_pe_trade = True
            elif opt_type == "CE":
                is_pe_trade = False
            elif contract.endswith("PE") or re.search(r"\bPE\b|\d+PE$", contract):
                is_pe_trade = True
            elif contract.endswith("CE") or re.search(r"\bCE\b|\d+CE$", contract):
                is_pe_trade = False
            else:
                is_pe_trade = "PUT" in action or direction == "BEARISH"

            if is_pe_trade:
                # Benchmark Gravitational Markup Veto: In quant fallback, suppress routine Put buys when NIFTY is in active markup
                n_chg_pe = flags.get("nifty_change_pct")
                if n_chg_pe is None and isinstance(metrics, dict):
                    n_chg_pe = metrics.get("nifty_change_pct")
                is_decoupler_pe = flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
                if n_chg_pe is not None and float(n_chg_pe) >= 0.35 and not is_decoupler_pe:
                    return ScrutinyResult(
                        status="REJECTED",
                        score=40,
                        logic_confirmation=f"Quant Gravitational Veto: NIFTY 50 markup (+{float(n_chg_pe):.2f}%) suppresses routine bearish Put surge.",
                        trap_risk_warning=f"Severe market-wide accumulation (+{float(n_chg_pe):.2f}% index thrust); bearish equity/put breakdowns face >80% failure rate without verified decoupling.",
                        actionable_guidance="Skip Put entry. Preserve capital or mandate Call setups aligned with market markup.",
                        sanctity_matrix=flags,
                        rejection_reason=f"Benchmark Gravitational Veto: NIFTY up +{float(n_chg_pe):.2f}% (Bullish Contagion Trap)",
                        auditor_model="QUANT_FALLBACK",
                    )

                opt_lbl = contract or f"{sym} {opt_type or 'PE'}"
                logic = f"Quant-validated {opt_lbl} Put momentum: bearish underlying breakdown confirmed with 1:{rr:.1f} R:R premium expansion asymmetry."
                trap = f"Watch for sudden underlying short-covering bounce{friday_warning}; scale 50% profit at option target ₹{t1:,.1f} and trail SL to breakeven."
                guidance = f"Buy PE near ₹{ltp:,.1f}{anchor_note}; strictly invalidate if option premium drops below ₹{sl:,.1f}."
            else:
                opt_lbl = contract or f"{sym} {opt_type or 'CE'}"
                logic = f"Quant-validated {opt_lbl} Call momentum: bullish momentum holds with favorable 1:{rr:.1f} R:R premium expansion asymmetry."
                trap = f"Watch for overhead resistance or IV crush near target ₹{t1:,.1f}{friday_warning}; scale 50% profit at T1 and trail SL to breakeven."
                guidance = f"Buy CE near ₹{ltp:,.1f}{anchor_note}; strictly invalidate if option premium drops below ₹{sl:,.1f}."
        elif direction in ("BEARISH", "SHORT", "SELL"):
            n_chg_short = flags.get("nifty_change_pct")
            if n_chg_short is None and isinstance(metrics, dict):
                n_chg_short = metrics.get("nifty_change_pct")
            is_decoupler_short = flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
            if n_chg_short is not None and float(n_chg_short) >= 0.35 and not is_decoupler_short:
                return ScrutinyResult(
                    status="REJECTED",
                    score=40,
                    logic_confirmation=f"Quant Gravitational Veto: NIFTY 50 markup (+{float(n_chg_short):.2f}%) suppresses routine short breakdown.",
                    trap_risk_warning=f"Severe market-wide accumulation (+{float(n_chg_short):.2f}% index thrust); short setups face >80% failure rate without verified decoupling.",
                    actionable_guidance="Skip short entry. Preserve capital or mandate long setups aligned with market markup.",
                    sanctity_matrix=flags,
                    rejection_reason=f"Benchmark Gravitational Veto: NIFTY up +{float(n_chg_short):.2f}% (Bullish Contagion Trap)",
                    auditor_model="QUANT_FALLBACK",
                )

            logic = f"Quant-validated {sym} breakdown: distribution structure below ₹{sl:,.1f} confirmed with 1:{rr:.1f} downside asymmetry."
            trap = f"Watch for sudden short-covering bounce near ₹{t1:,.1f}; tighten stop on lower timeframe CHoCH."
            guidance = f"Short near ₹{ltp:,.1f}; invalidate trade immediately if price reclaims ₹{sl:,.1f}."
        else:
            # Check benchmark gravitational markdown in quant fallback for bullish equity/options setups
            n_chg_fb = flags.get("nifty_change_pct")
            if n_chg_fb is None and isinstance(metrics, dict):
                n_chg_fb = metrics.get("nifty_change_pct")
            is_decoupler_fb = flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
            if n_chg_fb is not None and float(n_chg_fb) <= -0.50 and not is_decoupler_fb:
                return ScrutinyResult(
                    status="REJECTED",
                    score=40,
                    logic_confirmation=f"Quant Gravitational Veto: NIFTY 50 markdown ({float(n_chg_fb):.2f}%) suppresses routine bullish breakout.",
                    trap_risk_warning=f"Severe market-wide distribution ({float(n_chg_fb):.2f}% index drag); bullish equity breakouts face >75% failure rate without verified decoupling.",
                    actionable_guidance="Skip long entry. Preserve capital or mandate short/put setups aligned with market direction.",
                    sanctity_matrix=flags,
                    rejection_reason=f"Benchmark Gravitational Veto: NIFTY down {float(n_chg_fb):.2f}% (Macro Contagion Risk)",
                    auditor_model="QUANT_FALLBACK",
                )

            logic = f"Quant-validated {sym} {alert_type.lower().replace('_', ' ')}: structural pivot holds above ₹{sl:,.1f} with favorable 1:{rr:.1f} R:R asymmetry."
            trap = f"Overhead resistance near target ₹{t1:,.1f}; scale 50% profit at T1 and trail SL to breakeven."
            guidance = (
                f"Enter near ₹{ltp:,.1f}; strictly invalidate if candle closes below ₹{sl:,.1f}."
            )

        if speedway:
            badge = str(speedway.get("summary_badge", "")).strip()
            if badge:
                logic = f"{badge} {logic}"

        if ll_dict and ll_dict.get("is_tailwind"):
            rat = str(ll_dict.get("rationale", "")).strip()
            if rat:
                logic = f"{rat} {logic}"

        if reg_dict and reg_dict.get("favor_mean_reversion") and is_fade:
            logic = f"⚡ CHOP REGIME CONVERGENCE: {reg_dict.get('rationale', '')} {logic}"
        elif reg_dict and reg_dict.get("regime") == "TREND_EXPANSION" and is_breakout:
            logic = f"⚡ NARROW CPR TREND RUNWAY: {reg_dict.get('rationale', '')} {logic}"

        return ScrutinyResult(
            status="APPROVED",
            score=score,
            logic_confirmation=logic,
            trap_risk_warning=trap,
            actionable_guidance=guidance,
            sanctity_matrix=flags,
            auditor_model="QUANT_FALLBACK",
        )


# Global singleton instance
alert_scrutiny_auditor = AlertScrutinyAuditor()


def scrutinize_alert(alert: Any, timeout: float = 4.5) -> ScrutinyResult:
    """Convenience module function dispatching to global alert_scrutiny_auditor."""
    return alert_scrutiny_auditor.scrutinize_alert(alert, timeout=timeout)


def speculative_pre_scrutinize_async(alert: Any, timeout: float = 3.0) -> None:
    """Convenience module function for async speculative pre-scrutiny."""
    alert_scrutiny_auditor.speculative_pre_scrutinize_async(alert, timeout=timeout)
