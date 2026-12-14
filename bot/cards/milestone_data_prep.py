"""
bot/cards/milestone_data_prep.py — First-stage field extraction for MilestoneAlertData.from_alert.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from market.instruments import format_strike
from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


@dataclass
class MilestoneDataBuildState:
    cls: Any
    alert: Any
    milestone_type: str
    in_market: bool = True
    timestamp: str = ""
    act_plan: Any = None
    contract: Any = None
    created_at: Any = None
    direction: Any = None
    entry_price: Any = None
    entry_range: Any = None
    free_roll_rec: Any = None
    initial_sl: Any = None
    is_opt_contract: Any = None
    is_payoff_bullish: Any = None
    ltp: Any = None
    m: Any = None
    moon_val: Any = None
    pnl_pct: Any = None
    pnl_pts: Any = None
    r_multiple: Any = None
    sig_ref: Any = None
    strike_roll_rec: Any = None
    t0_5_val: Any = None
    t1_val: Any = None
    t2_val: Any = None
    target_level: Any = None
    trailing_stop: Any = None


def extract_milestone_base_fields(state: Any) -> None:
    alert = state.alert
    milestone_type = state.milestone_type
    in_market = state.in_market
    timestamp = state.timestamp
    if isinstance(alert, dict):
        from engine.alert_model import AutoAlert

        alert = AutoAlert.from_dict(alert)

    ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
    trailing_stop = getattr(alert, "trailing_stop", None)
    target_level = getattr(alert, "target_level", getattr(alert, "target_price", None))
    # Prefer original_call_time (immutable anchor set at signal creation) over created_at
    # to ensure "Call Given:" calculates elapsed time correctly on upgraded/ignited alerts
    created_at = getattr(alert, "original_call_time", None) or getattr(alert, "created_at", "")
    alert_id = getattr(alert, "alert_id", getattr(alert, "id", ""))
    direction = getattr(alert, "direction", "BULLISH") or "BULLISH"
    is_bullish = str(direction).upper() in ("BULLISH", "LONG", "BUY")

    # Contract resolution
    act_plan = getattr(alert, "actionable_plan", {}) or {}
    if not isinstance(act_plan, dict):
        act_plan = {}
    contract = (
        getattr(alert, "contract_symbol", None)
        or getattr(alert, "contract", None)
        or act_plan.get("contract")
    )
    if not contract and getattr(alert, "strike", None) and getattr(alert, "option_type", None):
        contract = f"{getattr(alert, 'symbol', '')} {format_strike(alert.strike)} {alert.option_type}".strip()

    # Determine payoff direction (higher price = profit vs lower price = profit)
    alert_type_raw = str(getattr(alert, "alert_type", "SETUP") or "").upper()
    is_opt_contract = bool(
        getattr(alert, "option_type", None)
        or getattr(alert, "strike", None)
        or (contract and any(k in contract.upper() for k in ("CE", "PE", "OPTION")))
        or (
            getattr(alert, "symbol", "")
            and any(k in str(alert.symbol).upper() for k in ("CE", "PE", "OPTION"))
        )
        or alert_type_raw in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "OPTION_WRITE")
    )
    action_str = str(act_plan.get("action", "")).upper()
    if is_opt_contract:
        # Option sellers/writers profit on premium decay; Option buyers (both CE and PE) profit on premium expansion!
        is_option_seller = (
            action_str
            in (
                "SELL_OPTION",
                "WRITE_OPTION",
                "SHORT_OPTION",
                "WRITE",
                "SELL_CE",
                "SELL_PE",
                "SHORT_CE",
                "SHORT_PE",
            )
            or alert_type_raw == "OPTION_WRITE"
            or getattr(alert, "derivative_type", "") == "OPTION_SELL"
            or act_plan.get("strategy_type")
            in ("CREDIT_SPREAD", "SHORT_STRADDLE", "SHORT_STRANGLE")
        )
        is_payoff_bullish = not is_option_seller
    else:
        is_payoff_bullish = is_bullish

    # Signal Reference Tag
    # Verify existing_ref doesn't have an outdated strike/contract conflict
    existing_ref = getattr(alert, "signal_ref", None)
    if existing_ref and contract:
        m_c = re.search(r"(\d+(?:\.\d+)?)\s*(CE|PE)", contract, re.IGNORECASE)
        if m_c:
            c_tag = f"{m_c.group(1).replace('.0', '')}{m_c.group(2).upper()}"
            m_ref = re.search(r"(\d+(?:\.\d+)?)(CE|PE)", existing_ref, re.IGNORECASE)
            if m_ref:
                ref_tag = f"{m_ref.group(1)}{m_ref.group(2).upper()}"
                if c_tag != ref_tag:
                    existing_ref = None

    sig_ref = existing_ref or templates_facade().build_signal_ref(
        symbol=getattr(alert, "symbol", "STOCK"),
        alert_id=str(alert_id),
        contract=str(contract or ""),
        created_at=str(created_at or ""),
    )
    if hasattr(alert, "signal_ref") and not getattr(alert, "signal_ref", None):
        try:
            alert.signal_ref = sig_ref
        except Exception as e:
            logger.debug(f"[bot.alert_templates] Failed to set alert.signal_ref: {e}")

    # Entry Price resolution (Actionable plan recommended_entry takes canonical precedence)
    entry_price = getattr(alert, "initial_entry_premium", None)
    opt_plan = act_plan.get("option_plan") if isinstance(act_plan, dict) else None
    spot_ref = (
        getattr(alert, "underlying_spot", None)
        or (opt_plan.get("underlying_spot") if isinstance(opt_plan, dict) else None)
        or (
            alert.metrics.get("spot") if isinstance(getattr(alert, "metrics", None), dict) else None
        )
        or getattr(alert, "trigger_level", None)
    )

    # For option contracts, extract explicit option premium first
    if not entry_price and is_opt_contract and isinstance(opt_plan, dict):
        if opt_plan.get("entry_premium"):
            try:
                entry_price = float(opt_plan["entry_premium"])
            except (ValueError, TypeError) as e_conv:
                logger.debug(f"[alert_templates] entry_premium float parse error: {e_conv}")

    entry_range = act_plan.get("entry_range")
    rec_entry = act_plan.get("recommended_entry")
    if not entry_price and rec_entry:
        m = re.search(r"[\d,]+(?:\.\d+)?", str(rec_entry))
        if m:
            cand_r = float(m.group(0).replace(",", ""))
            if (
                not is_opt_contract
                or not spot_ref
                or abs(cand_r - spot_ref) / max(1.0, spot_ref) >= 0.20
            ):
                entry_price = cand_r

    if not entry_price and is_opt_contract:
        # For option contracts, verify that alert.entry_price is option premium, NOT spot scale!
        cand_ep = getattr(alert, "entry_price", None)
        if cand_ep:
            try:
                cand_ep_f = float(cand_ep)
                # If spot_ref exists and cand_ep is near spot_ref, it is spot, NOT option premium!
                if spot_ref and abs(cand_ep_f - spot_ref) / max(1.0, spot_ref) < 0.20:
                    cand_ep_f = None
                elif cand_ep_f > 500 and not str(contract or "").startswith("BTC"):
                    cand_ep_f = None
                if cand_ep_f and cand_ep_f > 0:
                    entry_price = cand_ep_f
            except (ValueError, TypeError) as e_conv:
                logger.debug(f"[alert_templates] cand_ep float parse error: {e_conv}")
    if not entry_price and entry_range:
        matches = re.findall(r"[\d,]+(?:\.\d+)?", str(entry_range))
        if len(matches) >= 2:
            try:
                cand_mid = round(
                    (float(matches[0].replace(",", "")) + float(matches[1].replace(",", ""))) / 2.0,
                    2,
                )
                if (
                    not is_opt_contract
                    or not spot_ref
                    or abs(cand_mid - spot_ref) / max(1.0, spot_ref) >= 0.20
                ):
                    entry_price = cand_mid
            except ValueError as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        elif len(matches) == 1:
            try:
                cand_1 = float(matches[0].replace(",", ""))
                if (
                    not is_opt_contract
                    or not spot_ref
                    or abs(cand_1 - spot_ref) / max(1.0, spot_ref) >= 0.20
                ):
                    entry_price = cand_1
            except ValueError as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
    if not entry_price or entry_price == 0.0:
        if is_opt_contract:
            entry_price = getattr(alert, "option_premium", None) or (
                alert.ltp
                if (alert.ltp and (not getattr(alert, "strike", None) or alert.ltp != alert.strike))
                else None
            )
        else:
            entry_price = getattr(alert, "trigger_level", None) or getattr(alert, "ltp", None)
    if not entry_price or entry_price == 0.0:
        entry_price = getattr(alert, "option_premium", None) or getattr(alert, "threshold", None)

    # Strict Option LTP & Spot Contamination Interceptor (Rule 14.1)
    if is_opt_contract and entry_price and entry_price > 0:
        spot_ref = getattr(alert, "underlying_spot", None)
        # Case 1: LTP is spot scale while entry is option scale
        is_ltp_spot_scale = (ltp > entry_price * 3.5) or (
            spot_ref and abs(ltp - spot_ref) / max(1.0, spot_ref) < 0.15
        )
        if is_ltp_spot_scale:
            opt_prem_saved = getattr(alert, "option_premium", None)
            if opt_prem_saved and 0 < float(opt_prem_saved) <= (entry_price * 3.5):
                ltp = float(opt_prem_saved)
            else:
                ltp = entry_price

        # Case 2: Entry is spot scale while LTP is option scale
        is_entry_spot_scale = (entry_price > ltp * 3.5) or (
            spot_ref and abs(entry_price - spot_ref) / max(1.0, spot_ref) < 0.15
        )
        if is_entry_spot_scale and spot_ref and entry_price > spot_ref * 0.5:
            opt_prem_saved = getattr(alert, "option_premium", None)
            if opt_prem_saved and 0 < float(opt_prem_saved) <= (ltp * 3.5):
                entry_price = float(opt_prem_saved)
            elif isinstance(opt_plan, dict) and opt_plan.get("entry_premium"):
                entry_price = float(opt_plan["entry_premium"])
            else:
                entry_price = ltp

    # Initial Stop Loss resolution
    initial_sl = None
    if getattr(alert, "initial_stop_loss", None):
        try:
            initial_sl = float(alert.initial_stop_loss)
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")
    if (
        not initial_sl
        and is_opt_contract
        and isinstance(opt_plan, dict)
        and opt_plan.get("initial_sl_premium")
    ):
        try:
            initial_sl = float(opt_plan["initial_sl_premium"])
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")
    if not initial_sl and act_plan.get("initial_invalidation_stop"):
        try:
            initial_sl = float(act_plan["initial_invalidation_stop"])
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")
    if (
        not initial_sl
        and is_opt_contract
        and isinstance(opt_plan, dict)
        and opt_plan.get("sl_premium")
    ):
        initial_sl = float(opt_plan["sl_premium"])
    if not initial_sl:
        act_sl = act_plan.get("stop_loss")
        if act_sl:
            m = re.search(r"[\d,]+(?:\.\d+)?", str(act_sl))
            if m:
                initial_sl = float(m.group(0).replace(",", ""))
    if not initial_sl or initial_sl == 0.0:
        initial_sl = getattr(alert, "stop_loss", None)

    # Targets resolution (T0.5, T1, T2, Moonshot)
    t0_5_val = None
    t1_val = None
    t2_val = None
    moon_val = None

    if is_opt_contract and isinstance(opt_plan, dict):
        if opt_plan.get("t0_5_premium") or opt_plan.get("t05_premium"):
            t0_5_val = float(opt_plan.get("t0_5_premium") or opt_plan.get("t05_premium"))
        if opt_plan.get("t1_premium"):
            t1_val = float(opt_plan["t1_premium"])
        if opt_plan.get("t2_premium"):
            t2_val = float(opt_plan["t2_premium"])
        if opt_plan.get("t3_premium"):
            moon_val = float(opt_plan["t3_premium"])

    if "target_0_5" in act_plan:
        m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target_0_5"]))
        if m:
            t0_5_val = float(m.group(0).replace(",", ""))
    elif "target_05" in act_plan or "t0_5" in act_plan or "t05" in act_plan:
        m = re.search(
            r"[\d,]+(?:\.\d+)?",
            str(act_plan.get("target_05") or act_plan.get("t0_5") or act_plan.get("t05")),
        )
        if m:
            t0_5_val = float(m.group(0).replace(",", ""))

    if "target_1" in act_plan:
        m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target_1"]))
        if m:
            t1_val = float(m.group(0).replace(",", ""))
    elif "target" in act_plan:
        m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target"]))
        if m:
            t1_val = float(m.group(0).replace(",", ""))

    if "target_2" in act_plan:
        m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target_2"]))
        if m:
            t2_val = float(m.group(0).replace(",", ""))

    if "target_moonshot" in act_plan:
        m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target_moonshot"]))
        if m:
            moon_val = float(m.group(0).replace(",", ""))

    # Extract detector-level premium targets from metrics dict if available
    metrics_dict = getattr(alert, "metrics", {}) or {}
    if isinstance(metrics_dict, dict):
        if not t0_5_val and (
            "target_0_5_premium" in metrics_dict or "t0_5_premium" in metrics_dict
        ):
            try:
                t0_5_val = float(
                    metrics_dict.get("target_0_5_premium") or metrics_dict.get("t0_5_premium")
                )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        if not t1_val and ("target_1_premium" in metrics_dict or "t1_premium" in metrics_dict):
            try:
                t1_val = float(
                    metrics_dict.get("target_1_premium") or metrics_dict.get("t1_premium")
                )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        if not t2_val and ("target_2_premium" in metrics_dict or "t2_premium" in metrics_dict):
            try:
                t2_val = float(
                    metrics_dict.get("target_2_premium") or metrics_dict.get("t2_premium")
                )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        if not moon_val and ("target_3_premium" in metrics_dict or "t3_premium" in metrics_dict):
            try:
                moon_val = float(
                    metrics_dict.get("target_3_premium") or metrics_dict.get("t3_premium")
                )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

    # ONLY for non-option assets (Equity / Commodity / Currency directly), extract from trade_plan.
    # Option contracts must NEVER inherit underlying spot levels from trade_plan!
    if not is_opt_contract:
        tp_obj = act_plan.get("trade_plan")
        if tp_obj:
            if isinstance(tp_obj, dict):
                t0_5_val = t0_5_val or tp_obj.get("target_0_5") or tp_obj.get("target_05")
                t1_val = t1_val or tp_obj.get("target_1")
                t2_val = t2_val or tp_obj.get("target_2")
                moon_val = moon_val or tp_obj.get("target_moonshot")
            else:
                t0_5_val = t0_5_val or getattr(
                    tp_obj, "target_0_5", getattr(tp_obj, "target_05", None)
                )
                t1_val = t1_val or getattr(tp_obj, "target_1", None)
                t2_val = t2_val or getattr(tp_obj, "target_2", None)
                moon_val = moon_val or getattr(tp_obj, "target_moonshot", None)

    raw_target_level = getattr(alert, "target_level", getattr(alert, "target_price", None))
    if not t2_val and raw_target_level:
        is_valid_raw_tgt = True
        if is_opt_contract and entry_price and entry_price > 0:
            if raw_target_level > entry_price * 10:
                is_valid_raw_tgt = False
        if is_valid_raw_tgt:
            if t1_val and raw_target_level > t1_val:
                t2_val = raw_target_level
            elif not t1_val:
                if milestone_type in (
                    "TARGET_1",
                    "RUNNER_EXIT",
                    "PROFIT_SECURED",
                    "BREAKEVEN_EXIT",
                    "TRAILING_STOP_EXIT",
                ):
                    if (
                        entry_price
                        and abs(raw_target_level - entry_price) > abs(ltp - entry_price) * 1.3
                    ):
                        t1_val = ltp
                        t2_val = raw_target_level
                    else:
                        t1_val = raw_target_level
                else:
                    t2_val = raw_target_level

    if not t1_val:
        raw_t1 = getattr(alert, "target_1", None)
        if raw_t1 and (not is_opt_contract or (entry_price and raw_t1 <= entry_price * 10)):
            t1_val = raw_t1

    # Strict Domain Sanity Filter for Option Contracts:
    # Prevent any stray underlying spot prices from polluting option target/SL fields.
    if is_opt_contract and entry_price and entry_price > 0:
        if t1_val and t1_val > entry_price * 10:
            t1_val = None
        if t2_val and t2_val > entry_price * 10:
            t2_val = None
        if moon_val and moon_val > entry_price * 15:
            moon_val = None
        if initial_sl and initial_sl > entry_price * 4:
            initial_sl = round(max(0.05, entry_price * 0.70), 2)

    # Monotonic Target Integrity: Enforce that T1 is closer to entry than T2
    if t1_val and t2_val:
        if is_payoff_bullish and t1_val > t2_val:
            t1_val, t2_val = t2_val, t1_val
        elif not is_payoff_bullish and t1_val < t2_val:
            t1_val, t2_val = t2_val, t1_val

    # Payoff Direction Sanity Check for Initial Stop Loss:
    # Initial stop loss MUST be on the losing side of entry.
    # Long trades (is_payoff_bullish): initial_sl MUST be strictly < entry_price!
    # Short trades (not is_payoff_bullish): initial_sl MUST be strictly > entry_price!
    if entry_price and entry_price > 0 and initial_sl:
        if is_payoff_bullish and initial_sl >= entry_price:
            init_saved = getattr(alert, "initial_stop_loss", None)
            if init_saved and float(init_saved) < entry_price:
                initial_sl = float(init_saved)
            elif is_opt_contract:
                initial_sl = round(max(0.05, entry_price * 0.70), 2)
            else:
                initial_sl = round(entry_price * 0.985, 2)
        elif not is_payoff_bullish and initial_sl <= entry_price:
            init_saved = getattr(alert, "initial_stop_loss", None)
            if init_saved and float(init_saved) > entry_price:
                initial_sl = float(init_saved)
            else:
                initial_sl = round(entry_price * 1.015, 2)

    # Strict Fallback Calculation for Unresolved Targets (Mathematically Grounded - Rule 10 & 11)
    if entry_price and entry_price > 0 and initial_sl and entry_price != initial_sl:
        r_calc = abs(entry_price - initial_sl)
        if not t0_5_val and milestone_type == "TARGET_0_5":
            t0_5_val = round(
                entry_price + (r_calc * 1.0)
                if is_payoff_bullish
                else max(0.05, entry_price - (r_calc * 1.0)),
                2,
            )
        if not t1_val:
            t1_val = round(
                entry_price + (r_calc * 2.0)
                if is_payoff_bullish
                else max(0.05, entry_price - (r_calc * 2.0)),
                2,
            )
        if not t2_val:
            t2_val = round(
                entry_price + (r_calc * 3.5 if is_opt_contract else r_calc * 4.0)
                if is_payoff_bullish
                else max(0.05, entry_price - (r_calc * 3.5 if is_opt_contract else r_calc * 4.0)),
                2,
            )

    # Performance & Gain calculation
    # If pre-calculated on alert (e.g. spread evaluation or in-flight decay), prioritize it
    pnl_pts = getattr(alert, "pnl_pts", None)
    pnl_pct = getattr(alert, "pnl_pct", None)
    # Intercept corrupted scale leak P&L values (e.g. +2848% from spot vs option mismatch)
    if is_opt_contract and pnl_pct is not None and abs(float(pnl_pct)) > 500.0:
        pnl_pts = None
        pnl_pct = None
    # Recompute when pnl_pts is missing OR stuck at default 0.0 despite a material move
    needs_pnl_recalc = (
        pnl_pts is None
        or pnl_pct is None
        or (
            float(pnl_pts) == 0.0
            and entry_price
            and ltp
            and abs(ltp - entry_price) >= 0.05
            and abs(float(pnl_pct or 0.0)) >= 0.5
        )
    )
    if needs_pnl_recalc:
        if entry_price and entry_price > 0 and ltp and ltp > 0:
            pnl_pts = (
                round(ltp - entry_price, 2) if is_payoff_bullish else round(entry_price - ltp, 2)
            )
            pnl_pct = round((pnl_pts / entry_price) * 100.0, 1)

    # Strike roll recommendation for option milestones
    strike_roll_rec = getattr(alert, "revolve_advisory", None) or getattr(
        alert, "strike_roll_recommendation", None
    )
    if not strike_roll_rec and is_opt_contract:
        try:
            from engine.alert_evaluator import calculate_strike_roll_recommendation

            pnl_calc = pnl_pct if (pnl_pct is not None and pnl_pct > 0) else 0.0
            # Institutional Invariant: Strike rolling is ONLY evaluated at major target expansions (T1 / T2 / Final Target / Runner)
            # with substantial profit (>=25%). Never on trailing stop ratchets or early risk compression!
            if (
                milestone_type in ("TARGET_1", "TARGET_2", "FINAL_TARGET", "RUNNER_EXTENSION")
                and pnl_calc >= 25.0
            ):
                strike_roll_rec = calculate_strike_roll_recommendation(
                    alert,
                    current_ltp=ltp,
                    pnl_pct=pnl_calc,
                    is_bullish=is_bullish,
                )
        except Exception:
            strike_roll_rec = None

    # Free-roll conversion evaluation for profitable naked option campaigns
    free_roll_rec = (act_plan.get("free_roll_plan") if isinstance(act_plan, dict) else None) or (
        getattr(alert, "metrics", {}).get("free_roll_conversion")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    if not free_roll_rec and (
        is_opt_contract
        and (
            milestone_type in ("CONVERT_TO_FREE_ROLL", "TARGET_1", "TARGET_2")
            or (pnl_pct is not None and pnl_pct >= 40.0)
        )
    ):
        try:
            from engine.options_hedging import evaluate_naked_option_free_roll

            spot_val = float(
                getattr(alert, "underlying_spot", 0.0)
                or (getattr(alert, "metrics", {}) or {}).get("spot", 0.0)
                or 0.0
            )
            free_roll_rec = evaluate_naked_option_free_roll(
                alert,
                current_ltp=ltp,
                spot_price=spot_val,
            )
        except Exception:
            free_roll_rec = None

    # R-multiple calculation against initial risk
    r_multiple = getattr(alert, "r_multiple", None)
    if entry_price and initial_sl:
        init_risk = abs(entry_price - initial_sl)
        if init_risk > 0 and pnl_pts is not None:
            r_multiple = round(pnl_pts / init_risk, 2)
    if "act_plan" in locals():
        state.act_plan = locals()["act_plan"]
    if "contract" in locals():
        state.contract = locals()["contract"]
    if "created_at" in locals():
        state.created_at = locals()["created_at"]
    if "direction" in locals():
        state.direction = locals()["direction"]
    if "entry_price" in locals():
        state.entry_price = locals()["entry_price"]
    if "entry_range" in locals():
        state.entry_range = locals()["entry_range"]
    if "free_roll_rec" in locals():
        state.free_roll_rec = locals()["free_roll_rec"]
    if "initial_sl" in locals():
        state.initial_sl = locals()["initial_sl"]
    if "is_opt_contract" in locals():
        state.is_opt_contract = locals()["is_opt_contract"]
    if "is_payoff_bullish" in locals():
        state.is_payoff_bullish = locals()["is_payoff_bullish"]
    if "ltp" in locals():
        state.ltp = locals()["ltp"]
    if "m" in locals():
        state.m = locals()["m"]
    if "moon_val" in locals():
        state.moon_val = locals()["moon_val"]
    if "pnl_pct" in locals():
        state.pnl_pct = locals()["pnl_pct"]
    if "pnl_pts" in locals():
        state.pnl_pts = locals()["pnl_pts"]
    if "r_multiple" in locals():
        state.r_multiple = locals()["r_multiple"]
    if "sig_ref" in locals():
        state.sig_ref = locals()["sig_ref"]
    if "strike_roll_rec" in locals():
        state.strike_roll_rec = locals()["strike_roll_rec"]
    if "t0_5_val" in locals():
        state.t0_5_val = locals()["t0_5_val"]
    if "t1_val" in locals():
        state.t1_val = locals()["t1_val"]
    if "t2_val" in locals():
        state.t2_val = locals()["t2_val"]
    if "target_level" in locals():
        state.target_level = locals()["target_level"]
    if "trailing_stop" in locals():
        state.trailing_stop = locals()["trailing_stop"]
