"""
bot/cards/auto_alert_routes.py — Stage routing (milestone, in-flight, precursor, asymmetric).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


def _aa_route_special_cards(state: Any) -> Optional[str]:
    alert = state.alert
    in_market = state.in_market
    if isinstance(alert, dict):
        from engine.alert_model import AutoAlert

        alert = AutoAlert.from_dict(alert)

    is_test = (getattr(alert, "environment", "LIVE") == "TEST") or (
        not getattr(alert, "is_live", True)
    )
    env_tag = templates_facade().normalize_env_tag(getattr(alert, "environment", "LIVE"), in_market)

    # 0a. Spread In-Flight Milestones (70% profit, short strike wall, spread SL, free-roll)
    spread_ms = (
        getattr(alert, "stage", "")
        if getattr(alert, "stage", "")
        in (
            "SPREAD_PROFIT_70",
            "SPREAD_SHORT_STRIKE_TOUCH",
            "SPREAD_STOP_LOSS",
            "SPREAD_FREE_ROLL",
            "FREE_ROLL_UNLOCKED",
        )
        else (
            getattr(alert, "target_status", "")
            if getattr(alert, "target_status", "")
            in (
                "SPREAD_PROFIT_70",
                "SPREAD_SHORT_STRIKE_TOUCH",
                "SPREAD_STOP_LOSS",
                "SPREAD_FREE_ROLL",
                "FREE_ROLL_UNLOCKED",
            )
            else None
        )
    )
    if spread_ms:
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(alert, spread_ms, in_market=in_market),
            in_market=in_market,
        )

    # 0b. Velocity Time-Stop Exit & Momentum Window Expiry / Stagnation Scratch (prioritized over standard invalidation)
    if getattr(alert, "stage", "") not in ("IN_FLIGHT_WARNING", "DANGER_ZONE") and (
        getattr(alert, "stage", "")
        in ("TIME_STOP_EXIT", "TIME_STOP_SCRATCH", "EXPIRED", "STAGNATION_SCRATCH", "SCRATCH")
        or getattr(alert, "target_status", "")
        in ("TIME_STOP_EXIT", "TIME_STOP_SCRATCH", "TIME_EXPIRED", "STAGNATION_SCRATCH", "SCRATCH")
        or getattr(alert, "milestone_type", "")
        in ("TIME_STOP_EXIT", "TIME_STOP_SCRATCH", "STAGNATION_SCRATCH", "SCRATCH")
        or "time-stop" in str(getattr(alert, "archive_reason", "") or "").lower()
        or "stagnation" in str(getattr(alert, "archive_reason", "") or "").lower()
        or "scratch" in str(getattr(alert, "archive_reason", "") or "").lower()
        or "time-stop" in str(getattr(alert, "summary", "") or "").lower()
        or "stagnation" in str(getattr(alert, "summary", "") or "").lower()
        or "time-stop" in str(getattr(alert, "invalidation_reason", "") or "").lower()
        or "stagnation" in str(getattr(alert, "invalidation_reason", "") or "").lower()
    ):
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "TIME_STOP_EXIT", in_market=in_market
            ),
            in_market=in_market,
        )

    # 0c. Runner Exit / Profit Secured / Breakeven Exit / Trailing Stop Exit
    _exit_txt_chk = (
        str(getattr(alert, "invalidation_reason", "") or "")
        + " "
        + str(getattr(alert, "archive_reason", "") or "")
    ).lower()
    is_be_protection_exit = "breakeven protection triggered" in _exit_txt_chk
    is_runner_exit = (
        getattr(alert, "stage", "")
        in ("RUNNER_EXIT", "PROFIT_SECURED", "BREAKEVEN_EXIT", "TRAILING_STOP_EXIT")
        or getattr(alert, "target_status", "")
        in (
            "RUNNER_CLOSED",
            "RUNNER_EXIT",
            "PROFIT_SECURED",
            "TRAILING_STOP_EXIT",
            "BREAKEVEN_CLOSED",
        )
        or "RUNNER CLOSED" in (getattr(alert, "headline", "") or "").upper()
        or "BREAKEVEN PROTECTION EXIT" in (getattr(alert, "headline", "") or "").upper()
        or is_be_protection_exit
    )
    if is_runner_exit:
        m_exit = (
            "BREAKEVEN_EXIT"
            if (
                getattr(alert, "stage", "") == "BREAKEVEN_EXIT"
                or getattr(alert, "target_status", "") == "BREAKEVEN_CLOSED"
                or is_be_protection_exit
            )
            else "RUNNER_EXIT"
        )
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(alert, m_exit, in_market=in_market),
            in_market=in_market,
        )

    # 0d. Intraday Session Close Exit / EOD Square-Off
    is_session_close = (
        getattr(alert, "stage", "") in ("SESSION_CLOSE_EXIT", "SESSION_EXPIRED")
        or getattr(alert, "target_status", "") in ("SESSION_CLOSE_EXIT", "SESSION_EXPIRED")
        or "SESSION CLOSE EXIT" in (getattr(alert, "headline", "") or "").upper()
    )
    if is_session_close:
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "SESSION_CLOSE_EXIT", in_market=in_market
            ),
            in_market=in_market,
        )

    # 0e. Setup Disqualified (Untriggered Radar Invalidation)
    is_setup_disqualified = (
        getattr(alert, "target_status", "") == "SETUP_DISQUALIFIED"
        or getattr(alert, "stage", "") in ("SETUP_DISQUALIFIED", "DISQUALIFIED")
        or "SETUP DISQUALIFIED" in (getattr(alert, "headline", "") or "").upper()
    )
    if is_setup_disqualified:
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "SETUP_DISQUALIFIED", in_market=in_market
            ),
            in_market=in_market,
        )

    # 1. Invalidation
    if (
        getattr(alert, "is_invalidated", False)
        or getattr(alert, "stage", "") in ("INVALIDATED", "STOPPED_OUT", "CANCELLED")
        or getattr(alert, "status", "") in ("INVALIDATED", "STOPPED_OUT", "CANCELLED")
    ):
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "INVALIDATED", in_market=in_market
            ),
            in_market=in_market,
        )

    # 1b. In-Flight Decay & Danger Zone Warning
    if getattr(alert, "stage", "") in (
        "IN_FLIGHT_WARNING",
        "DANGER_ZONE",
        "THETA_STAGNATION",
        "THETA_STAGNATION_SCRATCH",
    ):
        return templates_facade().render_in_flight_warning_alert(alert, in_market=in_market)

    # 1c. Target 0.5 (Scale 1) De-Risk Milestone
    is_t0_5 = (
        "T0_5" in (getattr(alert, "target_status", "") or "").upper()
        or "T0.5" in (getattr(alert, "target_status", "") or "").upper()
        or getattr(alert, "stage", "")
        in ("T0_5_ACHIEVED", "TARGET_0_5", "TARGET_0_5_HIT", "T0.5_ACHIEVED", "SCALE_1_ACHIEVED")
        or "TARGET 0.5" in (getattr(alert, "headline", "") or "").upper()
        or "T0.5 ACHIEVED" in (getattr(alert, "headline", "") or "").upper()
        or "SCALE 1" in (getattr(alert, "headline", "") or "").upper()
    )
    if is_t0_5:
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "TARGET_0_5", in_market=in_market
            ),
            in_market=in_market,
        )

    # 2. Target 1
    is_t1 = "T1" in (getattr(alert, "target_status", "") or "").upper() or getattr(
        alert, "stage", ""
    ) in ("T1_ACHIEVED", "TARGET_1", "TARGET_1_HIT", "TARGET_1_ACHIEVED")
    if is_t1:
        # Integrity validation: Ensure price physically reached Target 1
        t1_raw = (
            getattr(alert, "target_1", None)
            or (getattr(alert, "actionable_plan", {}) or {}).get("target_1")
            or getattr(alert, "target_level", None)
        )
        cur_p = getattr(alert, "ltp", 0.0) or getattr(alert, "current_ltp", 0.0)
        entry_p = getattr(alert, "entry_price", None) or getattr(
            alert, "initial_entry_premium", None
        )
        act_p = getattr(alert, "actionable_plan", {}) or {}
        if not entry_p and isinstance(act_p, dict):
            rec_e = act_p.get("recommended_entry")
            if rec_e:
                m_e = re.search(r"[\d,]+(?:\.\d+)?", str(rec_e))
                if m_e:
                    entry_p = float(m_e.group(0).replace(",", ""))
        if entry_p:
            try:
                entry_p = float(entry_p)
            except (ValueError, TypeError):
                entry_p = None

        t1_num = None
        if t1_raw:
            m_t1 = re.search(r"[\d,]+(?:\.\d+)?", str(t1_raw))
            if m_t1:
                try:
                    t1_num = float(m_t1.group(0).replace(",", ""))
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        if not t1_num and entry_p and getattr(alert, "stop_loss", None):
            try:
                sl_val = float(alert.stop_loss)
                r_val = abs(entry_p - sl_val)
                if r_val > 0:
                    dir_chk = str(getattr(alert, "direction", "BULLISH")).upper()
                    t1_num = round(
                        entry_p + (r_val * 2.0)
                        if dir_chk not in ("BEARISH", "SHORT", "SELL")
                        else entry_p - (r_val * 2.0),
                        2,
                    )
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        alert_type_raw = str(getattr(alert, "alert_type", "") or "").upper()
        act_str = str((getattr(alert, "actionable_plan", {}) or {}).get("action", "")).upper()
        is_opt = bool(
            getattr(alert, "option_type", None)
            or getattr(alert, "strike", None)
            or "PE" in str(getattr(alert, "contract_symbol", "") or "")
            or "CE" in str(getattr(alert, "contract_symbol", "") or "")
            or alert_type_raw
            in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
        )
        if is_opt:
            from engine.alert_expiry import is_option_seller

            is_option_seller = is_option_seller(alert)
            is_downward = is_option_seller
        else:
            if t1_num and entry_p and entry_p > 0:
                is_downward = t1_num < entry_p
            else:
                is_downward = str(getattr(alert, "direction", "BULLISH")).upper() in (
                    "BEARISH",
                    "SHORT",
                    "SELL",
                )

        from engine.alert_view_model import verify_milestone_physical_reach

        resolved_t1, reach_info = verify_milestone_physical_reach(alert, "TARGET_1")
        if resolved_t1 != "TARGET_1":
            logger.warning(
                f"[AlertTemplates] Vetoed false TARGET_1 render for {getattr(alert, 'symbol', '')}: "
                f"LTP={reach_info['ltp']} has not reached Target 1={reach_info['t1']} "
                f"(downward={reach_info['is_downward']})."
            )
            t0_5_raw = getattr(alert, "target_0_5", None) or (
                getattr(alert, "actionable_plan", {}) or {}
            ).get("target_0_5")
            t0_5_num = None
            if t0_5_raw:
                m_t05 = re.search(r"[\d,]+(?:\.\d+)?", str(t0_5_raw))
                if m_t05:
                    try:
                        t0_5_num = float(m_t05.group(0).replace(",", ""))
                    except ValueError as e_suppressed:
                        logger.debug(
                            f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                        )
            _cur = reach_info["ltp"]
            _down = reach_info["is_downward"]
            has_hit_t0_5 = (
                t0_5_num is not None
                and t0_5_num > 0
                and _cur > 0
                and (
                    (not _down and _cur >= t0_5_num * 0.998) or (_down and _cur <= t0_5_num * 1.002)
                )
            )
            if has_hit_t0_5:
                return templates_facade().render_milestone_alert(
                    templates_facade().MilestoneAlertData.from_alert(
                        alert, "TARGET_0_5", in_market=in_market
                    ),
                    in_market=in_market,
                )
            return templates_facade().render_milestone_alert(
                templates_facade().MilestoneAlertData.from_alert(
                    alert, "TRAIL_RATCHET", in_market=in_market
                ),
                in_market=in_market,
            )
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "TARGET_1", in_market=in_market
            ),
            in_market=in_market,
        )

    # 2b. Target 2
    is_t2 = "T2" in (getattr(alert, "target_status", "") or "").upper() or getattr(
        alert, "stage", ""
    ) in ("T2_ACHIEVED", "TARGET_2", "TARGET_2_HIT", "TARGET_2_ACHIEVED")
    if is_t2:
        from engine.alert_view_model import verify_milestone_physical_reach

        resolved_t2, reach_t2_info = verify_milestone_physical_reach(alert, "TARGET_2")
        if resolved_t2 != "TARGET_2":
            logger.warning(
                f"[AlertTemplates] Vetoed false TARGET_2 render for {getattr(alert, 'symbol', '')}: "
                f"LTP={reach_t2_info['ltp']} has not reached Target 2={reach_t2_info['t2']} "
                f"(downward={reach_t2_info['is_downward']})."
            )
            return templates_facade().render_milestone_alert(
                templates_facade().MilestoneAlertData.from_alert(
                    alert,
                    "TARGET_1" if resolved_t2 == "TARGET_1" else "TRAIL_RATCHET",
                    in_market=in_market,
                ),
                in_market=in_market,
            )
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "TARGET_2", in_market=in_market
            ),
            in_market=in_market,
        )

    # 3. Final Target / Runner Extension (Strict Price Verification & Zero COMPLETED Ambiguity)
    is_target = (
        getattr(alert, "is_target_hit", False)
        or getattr(alert, "stage", "")
        in ("TARGET_ACHIEVED", "TARGET_3_ACHIEVED", "FINAL_TARGET", "FINAL_TARGET_ACHIEVED")
        or getattr(alert, "status", "") in ("TARGET_HIT", "TARGET_ACHIEVED")
        or (getattr(alert, "target_status", "") or "").upper()
        in ("TARGET", "TARGET_HIT", "TARGET_ACHIEVED", "FINAL_TARGET", "FINAL_TARGET_ACHIEVED")
    )
    if is_target:
        raw_final_tgt = (
            getattr(alert, "target_moonshot", None)
            or getattr(alert, "target_2", None)
            or getattr(alert, "target_1", None)
            or getattr(alert, "target_level", None)
        )
        final_tgt_num = None
        if raw_final_tgt:
            m_ft = re.search(r"[\d,]+(?:\.\d+)?", str(raw_final_tgt))
            if m_ft:
                try:
                    final_tgt_num = float(m_ft.group(0).replace(",", ""))
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )

        entry_ref = (
            getattr(alert, "initial_entry_premium", None)
            or getattr(alert, "trigger_level", None)
            or getattr(alert, "ltp", None)
        )
        cur_p = getattr(alert, "ltp", 0.0) or 0.0

        alert_type_raw = str(getattr(alert, "alert_type", "") or "").upper()
        is_opt = bool(
            getattr(alert, "option_type", None)
            or getattr(alert, "strike", None)
            or "PE" in str(getattr(alert, "contract_symbol", "") or "")
            or "CE" in str(getattr(alert, "contract_symbol", "") or "")
            or alert_type_raw
            in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
        )
        is_final_downward = False
        if is_opt:
            from engine.alert_expiry import is_option_seller

            is_final_downward = is_option_seller(alert)
        elif final_tgt_num and entry_ref and entry_ref > 0:
            is_final_downward = final_tgt_num < entry_ref
        else:
            is_final_downward = str(getattr(alert, "direction", "BULLISH")).upper() in (
                "BEARISH",
                "SHORT",
                "SELL",
            )

        has_hit_final = (
            final_tgt_num is not None
            and final_tgt_num > 0
            and cur_p > 0
            and (
                (not is_final_downward and cur_p >= final_tgt_num * 0.995)
                or (is_final_downward and cur_p <= final_tgt_num * 1.005)
            )
        )
        if not has_hit_final and not getattr(alert, "is_target_hit", False):
            logger.warning(
                f"[AlertTemplates] Vetoed false FINAL_TARGET render for {getattr(alert, 'symbol', '')}: "
                f"LTP={cur_p} has not reached Final Target={final_tgt_num} (downward={is_final_downward})."
            )
            # Route to trailing ratchet or velocity time-stop exit rather than falsely claiming target
            return templates_facade().render_milestone_alert(
                templates_facade().MilestoneAlertData.from_alert(
                    alert, "TRAIL_RATCHET", in_market=in_market
                ),
                in_market=in_market,
            )
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "FINAL_TARGET", in_market=in_market
            ),
            in_market=in_market,
        )

    # 4. Trailing Stop Ratchet, Wing Lock Conversion & Dynamic Risk Compression
    if getattr(alert, "stage", "") == "CONVERT_TO_FREE_ROLL":
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "CONVERT_TO_FREE_ROLL", in_market=in_market
            ),
            in_market=in_market,
        )
    if getattr(alert, "stage", "") in (
        "TRAILING_UPDATE",
        "DE_RISK_0_5R",
        "BREAKEVEN_LOCKED",
        "TRAIL_POST_SWEEP",
        "COMPRESS_STALL_RISK",
    ):
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(
                alert, "TRAIL_RATCHET", in_market=in_market
            ),
            in_market=in_market,
        )

    # 4b. Terminal COMPLETED / SUPERSEDED fallback (never fall through to NEW CALL without UPDATE #)
    if getattr(alert, "stage", "") in ("COMPLETED", "SUPERSEDED"):
        m_fb = (
            "PROFIT_SECURED"
            if (
                getattr(alert, "achieved_milestones", None)
                or (getattr(alert, "pnl_pct", 0) or 0) > 0
            )
            else "RUNNER_EXIT"
        )
        return templates_facade().render_milestone_alert(
            templates_facade().MilestoneAlertData.from_alert(alert, m_fb, in_market=in_market),
            in_market=in_market,
        )

    # 5. Precursor Radar
    if getattr(alert, "alert_type", "") == "PRECURSOR_RADAR":
        d = alert.to_dict() if hasattr(alert, "to_dict") else vars(alert)
        return templates_facade().render_precursor_alert(d, in_market=in_market)

    # 6. Asymmetric Opportunity & Opportunity Interception (Turtle Soup)
    if getattr(alert, "alert_type", "") in ("ASYMMETRIC_OPPORTUNITY", "TURTLE_SOUP_SWEEP"):
        d = alert.to_dict() if hasattr(alert, "to_dict") else vars(alert)
        return templates_facade().render_asymmetric_alert(d, in_market=in_market)

    is_crypto = (
        getattr(alert, "exchange", "") in ("CRYPTO", "BINANCE", "DERIBIT", "COINBASE")
        or getattr(alert, "segment", "") == "CRYPTO"
        or str(getattr(alert, "symbol", "")).upper().startswith("CRYPTO:")
        or str(getattr(alert, "symbol", "")).upper().endswith("USDT")
        or str(getattr(alert, "symbol", "")).upper().endswith("USDC")
        or str(getattr(alert, "symbol", "")).upper().endswith("BTC")
    )
    is_primed = (
        getattr(alert, "stage", "") == "PRIMED"
        or "PRIMED" in str(getattr(alert, "headline", "")).upper()
    )
    if "entry_p" in locals():
        state.entry_p = locals()["entry_p"]
    if "env_tag" in locals():
        state.env_tag = locals()["env_tag"]
    if "is_crypto" in locals():
        state.is_crypto = locals()["is_crypto"]
    if "is_primed" in locals():
        state.is_primed = locals()["is_primed"]
    if "is_test" in locals():
        state.is_test = locals()["is_test"]
    if "m_e" in locals():
        state.m_e = locals()["m_e"]
    if "sl_val" in locals():
        state.sl_val = locals()["sl_val"]
    if "t1_num" in locals():
        state.t1_num = locals()["t1_num"]
    if "t1_raw" in locals():
        state.t1_raw = locals()["t1_raw"]
    return None
