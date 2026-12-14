"""
bot/cards/milestone_data.py — Typed MilestoneAlertData contract and factory.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")

from bot.cards.milestone_data_prep import MilestoneDataBuildState, extract_milestone_base_fields


@dataclass
class MilestoneAlertData:
    """Data container for milestone events: Target Hit, Trailing Stop Ratchet, Invalidation."""

    milestone_type: (
        str  # "TARGET_1" | "TARGET_2" | "FINAL_TARGET" | "TRAIL_RATCHET" | "INVALIDATED"
    )
    symbol: str
    alert_type: str = "SETUP"
    ltp: float = 0.0
    target_level: Optional[float] = None
    trailing_stop: Optional[float] = None
    locked_profit_pts: Optional[float] = None
    locked_profit_pct: Optional[float] = None
    decisive_action: str = ""
    rationale: Optional[str] = None
    invalidation_reason: Optional[str] = None
    should_trail: bool = True
    environment: str = "LIVE"
    in_market: bool = True
    timestamp: str = ""
    # Traceability & Baseline Context
    signal_id: Optional[str] = None
    contract: Optional[str] = None
    call_time: Optional[str] = None
    entry_price: Optional[float] = None
    entry_range: Optional[str] = None
    initial_sl: Optional[float] = None
    target_0_5: Optional[float] = None
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    target_moonshot: Optional[float] = None
    pnl_pts: Optional[float] = None
    pnl_pct: Optional[float] = None
    r_multiple: Optional[float] = None
    direction: Optional[str] = "BULLISH"
    segment: Optional[str] = None
    exchange: Optional[str] = None
    lot_size: Optional[int] = None
    strike_roll_recommendation: Optional[dict[str, Any]] = None
    free_roll_plan: Optional[dict[str, Any]] = None
    roll_plan: Optional[dict[str, Any]] = None
    update_number: Optional[int] = None
    is_t1_achieved: bool = False
    hedge_plan: Optional[dict[str, Any]] = None
    spread_entry_debit: Optional[float] = None
    underlying_spot: Optional[float] = None
    spread_net_value: Optional[float] = None
    tactical_sl: Optional[float] = None
    trailing_spot_sl: Optional[float] = None
    spot_invalidation_anchor: Optional[float] = None
    disaster_stop_floor: Optional[float] = None
    is_payoff_bullish: bool = True
    preferred_vehicle: str = ""
    execution_style_mandate: Optional[str] = None

    @property
    def currency(self) -> str:
        sec_sym = (self.symbol or "").upper()
        if (
            str(self.exchange or "").upper() == "CRYPTO"
            or str(self.segment or "").upper() == "CRYPTO"
            or sec_sym.endswith("USDT")
            or sec_sym.endswith("USD")
            or sec_sym.endswith("BTC")
        ):
            return "$"
        return "₹"

    @classmethod
    def from_alert(
        cls,
        alert: Any,
        milestone_type: str,
        in_market: bool = True,
        timestamp: str = "",
    ) -> "MilestoneAlertData":
        """Build MilestoneAlertData cleanly across two deterministic extraction stages."""
        _ms_st = MilestoneDataBuildState(
            cls=cls,
            alert=alert,
            milestone_type=milestone_type,
            in_market=in_market,
            timestamp=timestamp,
        )
        extract_milestone_base_fields(_ms_st)
        act_plan = _ms_st.act_plan
        contract = _ms_st.contract
        created_at = _ms_st.created_at
        direction = _ms_st.direction
        entry_price = _ms_st.entry_price
        entry_range = _ms_st.entry_range
        free_roll_rec = _ms_st.free_roll_rec
        initial_sl = _ms_st.initial_sl
        is_opt_contract = _ms_st.is_opt_contract
        is_payoff_bullish = _ms_st.is_payoff_bullish
        ltp = _ms_st.ltp
        m = _ms_st.m
        moon_val = _ms_st.moon_val
        pnl_pct = _ms_st.pnl_pct
        pnl_pts = _ms_st.pnl_pts
        r_multiple = _ms_st.r_multiple
        sig_ref = _ms_st.sig_ref
        strike_roll_rec = _ms_st.strike_roll_rec
        t0_5_val = _ms_st.t0_5_val
        t1_val = _ms_st.t1_val
        t2_val = _ms_st.t2_val
        target_level = _ms_st.target_level
        trailing_stop = _ms_st.trailing_stop
        if milestone_type == "TARGET_0_5":
            default_action = "SCALE 35% PARTIAL PROFIT NOW & HOLD RUNNER"
            ts_val = trailing_stop or getattr(alert, "stop_loss", None)
            _skip_opt_early_be = (
                is_opt_contract
                and is_payoff_bullish
                and r_multiple is not None
                and float(r_multiple) < 1.15
            )
            if entry_price and is_payoff_bullish and not _skip_opt_early_be:
                from engine.alert_view_model import compute_display_cost_be

                be_clamp = compute_display_cost_be(
                    entry_price,
                    lot_size=int(getattr(alert, "lot_size", 0) or 0),
                    exchange=str(getattr(alert, "exchange", "NFO") or "NFO"),
                    is_option=is_opt_contract,
                    is_bullish=True,
                    alert=alert,
                )
                # Preserve an explicit positive trailing_stop already locked above entry; rescue unset/sub-entry SL
                if not ts_val or ts_val <= entry_price:
                    ts_val = be_clamp
            elif entry_price and not is_payoff_bullish:
                be_clamp = round(entry_price * 0.998, 2)
                if not ts_val or ts_val >= entry_price:
                    ts_val = be_clamp
            if not ts_val:
                ts_val = ltp * 0.998 if is_payoff_bullish else ltp * 1.002
            trailing_stop = ts_val
        elif milestone_type == "TARGET_1":
            default_action = "BOOK 50% PROFIT NOW & HOLD RUNNER"
            ts_val = trailing_stop or getattr(alert, "stop_loss", None)
            # Breakeven stop for long buyers uses cost-aware tick BE (covers Apr-2026 STT + fees)
            if entry_price and is_payoff_bullish:
                from engine.alert_view_model import compute_display_cost_be

                be_clamp = compute_display_cost_be(
                    entry_price,
                    lot_size=int(getattr(alert, "lot_size", 0) or 0),
                    exchange=str(getattr(alert, "exchange", "NFO") or "NFO"),
                    is_option=is_opt_contract,
                    is_bullish=True,
                    alert=alert,
                )
                if not ts_val or ts_val <= entry_price:
                    ts_val = be_clamp
            elif entry_price and not is_payoff_bullish:
                be_clamp = round(entry_price * 0.998, 2)
                if not ts_val or ts_val > be_clamp:
                    ts_val = be_clamp
            if not ts_val:
                ts_val = ltp * 0.998 if is_payoff_bullish else ltp * 1.002
            trailing_stop = ts_val
        elif milestone_type == "TARGET_2":
            # For Target 2, trailing stop is locked at Target 1 level
            ts_val = trailing_stop or t1_val or getattr(alert, "stop_loss", None)
            if not ts_val and entry_price:
                ts_val = (
                    round(entry_price * 1.15, 2)
                    if is_payoff_bullish
                    else round(entry_price * 0.85, 2)
                )
            trailing_stop = ts_val
            default_action = (
                f"TRAIL STOP-LOSS TO T1 (₹{ts_val:,.2f}) & HOLD RUNNER"
                if ts_val
                else "TRAIL STOP-LOSS TO T1 & HOLD RUNNER"
            )
        elif milestone_type == "FINAL_TARGET":
            should_trail = getattr(alert, "should_trail", False)
            default_action = (
                "LET RUNNER RIDE (TRAIL SL)"
                if should_trail
                else "CLOSE ALL POSITIONS (BOOK FULL PROFIT)"
            )
        elif milestone_type == "TRAIL_RATCHET":
            default_action = f"UPDATE SL ORDER TO ₹{trailing_stop or 0:,.2f}"
        elif milestone_type in (
            "TIME_STOP_SCRATCH",
            "TIME_STOP_EXIT",
            "EXPIRED",
            "TIME_EXPIRED",
            "STAGNATION_SCRATCH",
            "SCRATCH",
        ):
            default_action = "EXIT AT MARKET / SCRATCH NOW (STAGNATION TIME-STOP)"
        elif milestone_type in (
            "IN_FLIGHT_WARNING",
            "DANGER_ZONE",
            "THETA_STAGNATION",
            "THETA_STAGNATION_SCRATCH",
            "0DTE_AFTERNOON_THETA_CLIFF",
            "0DTE_INTRADAY_DECAY",
            "VWAP_BAND_BREAKDOWN",
        ):
            default_action = getattr(alert, "trailing_decision", None) or (
                "BAILOUT / SCRATCH OPTION AT MARKET (ZERO MOMENTUM EXIT)"
                if milestone_type == "THETA_STAGNATION_SCRATCH"
                or getattr(alert, "theta_scratch_recommended", False)
                else "SCRATCH POSITION AT MARKET OR TIGHTEN STOP"
            )
        elif milestone_type in ("SPREAD_PROFIT_70", "SPREAD_PROFIT_TARGET"):
            default_action = (
                getattr(alert, "trailing_decision", None)
                or "CLOSE BOTH LEGS AT MARKET (LOCK 70% GAIN)"
            )
        elif milestone_type == "SPREAD_SHORT_STRIKE_TOUCH":
            default_action = (
                getattr(alert, "trailing_decision", None) or "CLOSE SPREAD OR ROLL SHORT LEG HIGHER"
            )
        elif milestone_type == "SPREAD_STOP_LOSS":
            default_action = (
                getattr(alert, "trailing_decision", None) or "SCRATCH / EXIT SPREAD AT MARKET"
            )
        elif milestone_type in ("SPREAD_FREE_ROLL", "FREE_ROLL_UNLOCKED"):
            default_action = (
                getattr(alert, "trailing_decision", None)
                or "SCALE 50% LONG LEG (RUNNER IS 100% RISK-FREE)"
            )
        else:  # INVALIDATED
            default_action = "CANCEL PENDING ORDERS & CLOSE POSITIONS"

        # Timestamp: prioritize updated/triggered time or current IST time over static created_at
        now_ist_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        update_ts = (
            timestamp
            or getattr(alert, "updated_at", None)
            or getattr(alert, "triggered_at", None)
            or now_ist_str
        )

        # Strict Data Provenance Contract:
        raw_env = str(getattr(alert, "environment", "LIVE")).upper()
        is_live = getattr(alert, "is_live", True)
        is_realtime = getattr(alert, "is_realtime", True)
        if not is_live or not is_realtime or raw_env in ("TEST", "SIMULATED", "DEMO") or ltp <= 0.0:
            final_env = "TEST"
        else:
            final_env = raw_env

        lot_sz = (
            getattr(alert, "lot_size", None)
            or act_plan.get("lot_size")
            or (
                getattr(alert, "metrics", {}).get("lot_size")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
        )
        if not lot_sz and is_opt_contract:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(getattr(alert, "symbol", "") or contract or "")
                if ls and ls > 1:
                    lot_sz = ls
            except Exception:
                lot_sz = None

        achieved = getattr(alert, "achieved_milestones", None) or []
        achieved_u = {str(m).upper() for m in achieved}
        is_t1_achieved = (
            any(
                m in achieved_u
                for m in (
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "T3_ACHIEVED",
                    "TARGET_ACHIEVED",
                    "TARGET_1",
                )
            )
            or ("T1" in str(getattr(alert, "target_status", "")).upper())
            or ("T1" in str(getattr(alert, "stage", "")).upper())
            or (milestone_type.upper() in ("TARGET_1", "TARGET_2", "FINAL_TARGET"))
        )

        # Determine sequential update number
        update_num = getattr(alert, "update_number", None)
        if update_num is None:
            tg_cnt = getattr(alert, "telegram_update_count", None)
            if tg_cnt is not None and tg_cnt > 0:
                update_num = tg_cnt
            else:
                m_key = milestone_type.upper()
                found_idx = None
                for idx, m in enumerate(achieved):
                    m_str = str(m).upper()
                    if m_key == m_str or (m_key in m_str) or (m_str in m_key):
                        found_idx = idx + 1
                        break
                if found_idx is not None:
                    update_num = found_idx
                elif achieved:
                    update_num = len(achieved) + (0 if m_key in achieved else 1)
                else:
                    type_order_map = {
                        "TARGET_0_5": 1,
                        "TARGET_1": 1,
                        "TARGET_2": 2,
                        "FINAL_TARGET": 3,
                        "TRAIL_RATCHET": 1,
                        "RUNNER_EXIT": 2,
                        "PROFIT_SECURED": 2,
                        "BREAKEVEN_EXIT": 2,
                        "TIME_STOP_SCRATCH": 1,
                        "TIME_STOP_EXIT": 1,
                        "EXPIRED": 1,
                        "TIME_EXPIRED": 1,
                        "INVALIDATED": 1,
                        "IN_FLIGHT_WARNING": 1,
                        "SPREAD_FREE_ROLL": 1,
                        "SPREAD_PROFIT_70": 1,
                        "SPREAD_SHORT_STRIKE_TOUCH": 1,
                        "SPREAD_STOP_LOSS": 1,
                    }
                    update_num = type_order_map.get(m_key, 1)

                raw_update_cnt = getattr(alert, "update_count", None)
                if (
                    raw_update_cnt is not None
                    and int(raw_update_cnt) > 0
                    and not getattr(alert, "telegram_dispatched", False)
                ):
                    update_num = max(update_num or 1, int(raw_update_cnt))

        return cls(
            milestone_type=milestone_type,
            symbol=getattr(alert, "symbol", "UNKNOWN"),
            exchange=getattr(alert, "exchange", None),
            alert_type=getattr(alert, "alert_type", "SETUP").replace("_", " "),
            ltp=ltp,
            target_level=target_level
            or (
                t2_val
                if milestone_type == "TARGET_2"
                else (t1_val if milestone_type == "TARGET_1" else None)
            ),
            trailing_stop=trailing_stop,
            locked_profit_pts=(
                0.0
                if (
                    trailing_stop
                    and entry_price
                    and (
                        (is_payoff_bullish and trailing_stop <= entry_price)
                        or (not is_payoff_bullish and trailing_stop >= entry_price)
                    )
                )
                else (
                    float(getattr(alert, "locked_profit_pts"))
                    if getattr(alert, "locked_profit_pts", None) is not None
                    else (
                        round(
                            (trailing_stop - entry_price)
                            if is_payoff_bullish
                            else (entry_price - trailing_stop),
                            2,
                        )
                        if (
                            milestone_type in ("TARGET_1", "TARGET_2", "TRAIL_RATCHET")
                            and trailing_stop
                            and entry_price
                            and (
                                (is_payoff_bullish and trailing_stop > entry_price)
                                or (not is_payoff_bullish and trailing_stop < entry_price)
                            )
                        )
                        else None
                    )
                )
            ),
            locked_profit_pct=(
                0.0
                if (
                    trailing_stop
                    and entry_price
                    and (
                        (is_payoff_bullish and trailing_stop <= entry_price)
                        or (not is_payoff_bullish and trailing_stop >= entry_price)
                    )
                )
                else (
                    float(getattr(alert, "locked_profit_pct"))
                    if getattr(alert, "locked_profit_pct", None) is not None
                    else (
                        round(
                            (
                                (
                                    (trailing_stop - entry_price)
                                    if is_payoff_bullish
                                    else (entry_price - trailing_stop)
                                )
                                / entry_price
                            )
                            * 100.0,
                            1,
                        )
                        if (
                            milestone_type in ("TARGET_1", "TARGET_2", "TRAIL_RATCHET")
                            and trailing_stop
                            and entry_price
                            and entry_price > 0
                            and (
                                (is_payoff_bullish and trailing_stop > entry_price)
                                or (not is_payoff_bullish and trailing_stop < entry_price)
                            )
                        )
                        else None
                    )
                )
            ),
            decisive_action=templates_facade().humanize_decisive_action(
                getattr(alert, "trailing_decision", None) or default_action
            ),
            rationale=getattr(alert, "in_flight_warning_reason", None)
            or getattr(alert, "stagnation_bailout_reason", None)
            or getattr(alert, "trailing_rationale", None)
            or getattr(alert, "summary", ""),
            invalidation_reason=getattr(alert, "invalidation_reason", None)
            or getattr(alert, "archive_reason", None)
            or getattr(alert, "summary", ""),
            should_trail=getattr(alert, "should_trail", True),
            environment=final_env,
            in_market=in_market,
            timestamp=update_ts,
            signal_id=sig_ref,
            contract=contract,
            call_time=created_at,
            entry_price=entry_price,
            entry_range=entry_range,
            initial_sl=initial_sl,
            target_0_5=t0_5_val,
            target_1=t1_val,
            target_2=t2_val,
            target_moonshot=moon_val,
            pnl_pts=pnl_pts,
            pnl_pct=pnl_pct,
            r_multiple=r_multiple,
            direction=direction,
            segment=getattr(alert, "segment", None),
            lot_size=lot_sz,
            strike_roll_recommendation=strike_roll_rec,
            free_roll_plan=free_roll_rec,
            roll_plan=getattr(alert, "roll_plan", None)
            or (getattr(alert, "metrics", {}) or {}).get("roll_plan"),
            update_number=update_num,
            is_t1_achieved=is_t1_achieved,
            preferred_vehicle=str(
                getattr(alert, "preferred_vehicle", "")
                or act_plan.get("preferred_vehicle", "")
                or (
                    act_plan["hedge_plan"].get("preferred_vehicle", "")
                    if isinstance(act_plan.get("hedge_plan"), dict)
                    else ""
                )
                or ""
            ),
            execution_style_mandate=(
                act_plan.get("execution_style_mandate")
                or (
                    getattr(alert, "metrics", {}).get("execution_style_mandate")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
            ),
            hedge_plan=(
                (
                    (getattr(alert, "metrics", {}) or {}).get("in_flight_hedge_plan")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
                if milestone_type
                in (
                    "IN_FLIGHT_WARNING",
                    "DANGER_ZONE",
                    "THETA_STAGNATION",
                    "THETA_STAGNATION_SCRATCH",
                    "0DTE_AFTERNOON_THETA_CLIFF",
                    "0DTE_INTRADAY_DECAY",
                    "VWAP_BAND_BREAKDOWN",
                )
                else (
                    (
                        (getattr(alert, "metrics", {}) or {}).get("in_flight_hedge_plan")
                        if isinstance(getattr(alert, "metrics", None), dict)
                        else None
                    )
                    or (act_plan.get("hedge_plan") if isinstance(act_plan, dict) else None)
                    or (act_plan.get("hedged_spread") if isinstance(act_plan, dict) else None)
                    or (
                        (getattr(alert, "metrics", {}) or {}).get("hedge_plan")
                        if isinstance(getattr(alert, "metrics", None), dict)
                        else None
                    )
                )
            ),
            spread_entry_debit=(
                (
                    (getattr(alert, "metrics", {}) or {}).get("in_flight_hedge_plan", {})
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else {}
                ).get("net_debit_per_share")
                or (
                    (getattr(alert, "metrics", {}) or {}).get("in_flight_hedge_plan", {})
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else {}
                ).get("net_debit")
                or (
                    act_plan.get("hedge_plan", {}).get("net_debit_per_share")
                    if isinstance(act_plan, dict) and isinstance(act_plan.get("hedge_plan"), dict)
                    else None
                )
                or (
                    act_plan.get("hedge_plan", {}).get("net_debit")
                    if isinstance(act_plan, dict) and isinstance(act_plan.get("hedge_plan"), dict)
                    else None
                )
                or (
                    act_plan.get("hedged_spread", {}).get("net_debit_per_share")
                    if isinstance(act_plan, dict)
                    and isinstance(act_plan.get("hedged_spread"), dict)
                    else None
                )
                or (
                    (getattr(alert, "metrics", {}) or {})
                    .get("hedge_plan", {})
                    .get("net_debit_per_share")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    and isinstance((getattr(alert, "metrics", {}) or {}).get("hedge_plan"), dict)
                    else None
                )
                or (
                    (getattr(alert, "metrics", {}) or {}).get("entry_net_debit")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
            ),
            underlying_spot=getattr(alert, "underlying_spot", None)
            or (
                float(str(act_plan.get("underlying_spot", "")).replace("₹", "").replace(",", ""))
                if act_plan.get("underlying_spot")
                and re.search(r"\d", str(act_plan.get("underlying_spot")))
                else None
            )
            or (getattr(alert, "metrics", {}) or {}).get("spot"),
            spread_net_value=getattr(alert, "spread_net_value", None),
            tactical_sl=getattr(alert, "trailing_stop", None)
            or getattr(alert, "tactical_sl", None)
            or initial_sl,
            trailing_spot_sl=getattr(alert, "trailing_spot_sl", None),
            spot_invalidation_anchor=getattr(alert, "structural_spot_sl", None)
            or ((getattr(alert, "metrics", {}) or {}).get("spot_invalidation_anchor"))
            or act_plan.get("spot_invalidation_anchor")
            or act_plan.get("underlying_sl"),
            disaster_stop_floor=getattr(alert, "disaster_stop_floor", None)
            or (
                (getattr(alert, "metrics", {}) or {}).get("disaster_stop_floor")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
            or (round(entry_price * 0.68, 2) if (entry_price and is_opt_contract) else None),
            is_payoff_bullish=is_payoff_bullish,
        )
