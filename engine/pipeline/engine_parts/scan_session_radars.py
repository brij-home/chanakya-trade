"""
engine/pipeline/engine_parts/scan_session_radars.py — Premarket gap invalidation, radars & post-market digest.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert
    from engine.auto_alert_engine import PostMarketDigestResult

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanSessionRadarsMixin:
    def check_premarket_gap_invalidation(
        self, quotes_map: Optional[dict[str, Any]] = None
    ) -> list[AutoAlert]:
        """

        Pre-market gap risk sentinel (evaluates 09:08–09:14 IST).

        Queries indicative pre-open auction prices for active swing setups.

        Flags opening gap risks (GAP_OVER_SL or GAP_NO_CHASE) to prevent slippage churn.

        """

        updated: list[AutoAlert] = []

        try:
            with self._lock:
                active_swings = [
                    a
                    for a in self._alerts
                    if a.is_active
                    and a.time_horizon
                    in ("SWING_SHORT", "SWING_MID", "LONG_TERM", "POSITIONAL", "MULTIBAGGER")
                    and (a.exchange or "NSE").upper() in ("NSE", "BSE", "NFO", "BFO")
                ]

            if not active_swings:
                return []

            from market.quotes import get_quote

            from engine.alert_identity import canonical_alert_symbol

            syms = [a.symbol for a in active_swings]

            quotes = quotes_map if quotes_map is not None else get_quote(syms)

            for a in active_swings:
                clean_sym = canonical_alert_symbol(a.symbol)

                spot_exch = "BSE" if (a.exchange or "NSE").upper() in ("BSE", "BFO") else "NSE"
                exch_prefix = f"{spot_exch}:{clean_sym}"

                q = (
                    quotes.get(exch_prefix)
                    or quotes.get(a.symbol)
                    or quotes.get(clean_sym)
                    or quotes.get(f"NSE:{clean_sym}")
                    or quotes.get(f"BSE:{clean_sym}")
                )

                if not q:
                    continue

                pre_price = getattr(q, "last_price", None) or (
                    q.get("last_price") or q.get("open") or q.get("ltp")
                    if isinstance(q, dict)
                    else None
                )

                if not pre_price or pre_price <= 0:
                    continue

                # Keep comparisons strictly in underlying equity spot coordinate space
                is_deriv_seg = (a.segment or "").upper() in ("NFO", "BFO", "OPTIONS", "FUTURES")
                metrics_d = a.metrics or {}
                plan_d = a.actionable_plan or {}

                spot_sl = metrics_d.get("underlying_sl") or (
                    a.stop_loss
                    if (not is_deriv_seg or (a.stop_loss and a.stop_loss >= pre_price * 0.30))
                    else None
                )
                spot_tgt = metrics_d.get("underlying_target") or (
                    a.target_level
                    if (not is_deriv_seg or (a.target_level and a.target_level >= pre_price * 0.30))
                    else None
                )
                spot_nc = (
                    getattr(a, "spot_no_chase_boundary", None)
                    or metrics_d.get("spot_no_chase_boundary")
                    or plan_d.get("spot_no_chase_boundary")
                    or (
                        a.no_chase_boundary
                        if (
                            not is_deriv_seg
                            or (a.no_chase_boundary and a.no_chase_boundary >= pre_price * 0.30)
                        )
                        else None
                    )
                )

                # Check gap beyond stop loss

                if a.direction in ("BULLISH", "LONG", "BUY") and spot_sl and pre_price < spot_sl:
                    a.premarket_gap_risk = "GAP_OVER_SL"

                    a.is_invalidated = True

                    a.stage = "INVALIDATED"

                    a.target_status = "GAP_OVER_SL"

                    a.is_active = False

                    a.is_archived = True

                    a.archived_at = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                    a.archive_reason = f"GAP_OVER_SL: Pre-open indicative price ₹{pre_price:,.2f} gapped below Stop Loss ₹{spot_sl:,.2f}."

                    a.invalidation_reason = a.archive_reason

                    a.should_trail = False

                    a.details["gap_risk"] = "GAP_OVER_SL"

                    a.details["gap_warning"] = a.invalidation_reason

                    a.record_audit("PREMARKET_GAP_SL", a.invalidation_reason)

                    self._dispatch(a)

                    updated.append(a)

                elif (
                    a.direction in ("BEARISH", "SHORT", "SELL") and spot_sl and pre_price > spot_sl
                ):
                    a.premarket_gap_risk = "GAP_OVER_SL"

                    a.is_invalidated = True

                    a.stage = "INVALIDATED"

                    a.target_status = "GAP_OVER_SL"

                    a.is_active = False

                    a.is_archived = True

                    a.archived_at = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                    a.archive_reason = f"GAP_OVER_SL: Pre-open indicative price ₹{pre_price:,.2f} gapped above Stop Loss ₹{spot_sl:,.2f}."

                    a.invalidation_reason = a.archive_reason

                    a.should_trail = False

                    a.details["gap_risk"] = "GAP_OVER_SL"

                    a.details["gap_warning"] = a.invalidation_reason

                    a.record_audit("PREMARKET_GAP_SL", a.invalidation_reason)

                    self._dispatch(a)

                    updated.append(a)

                elif spot_nc and (
                    (a.direction in ("BULLISH", "LONG", "BUY") and pre_price > spot_nc)
                    or (a.direction in ("BEARISH", "SHORT", "SELL") and pre_price < spot_nc)
                ):
                    a.premarket_gap_risk = "GAP_NO_CHASE"

                    a.details["gap_risk"] = "GAP_NO_CHASE"

                    msg = f"GAP_NO_CHASE: Pre-open indicative price ₹{pre_price:,.2f} gapped past maximum boundary ₹{spot_nc:,.2f}. Do not chase."

                    a.details["gap_warning"] = msg

                    a.record_audit("PREMARKET_GAP_CHASE", msg)

                    self._dispatch(a)

                    updated.append(a)

                elif (
                    a.direction in ("BULLISH", "LONG", "BUY") and spot_tgt and pre_price >= spot_tgt
                ):
                    a.premarket_gap_risk = "GAP_NO_CHASE"

                    a.details["gap_risk"] = "GAP_NO_CHASE"

                    a.details["gap_warning"] = (
                        f"Indicative pre-open ₹{pre_price:,.2f} gapped past Target 1 ₹{spot_tgt:,.2f}. Do not chase at market open."
                    )

                    a.record_audit("PREMARKET_GAP_CHASE", a.details["gap_warning"])

                    self._dispatch(a)

                    updated.append(a)

            if updated:
                self._save()

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Pre-market gap check error: {e}")

        return updated

    def broadcast_premarket_strike_radar(self) -> Optional[str]:
        """

        Dispatches the 09:10 IST Pre-Market Index Strike Radar.

        Pushes two-sided ready-to-execute strikes for NIFTY, BANKNIFTY, SENSEX, FINNIFTY

        to Telegram and UI SSE bus so traders can arm their watchlists BEFORE 09:15.

        """

        try:
            from market.indices import get_premarket_battle_plan, format_premarket_strike_radar

            plan = get_premarket_battle_plan(
                ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"]
            )

            if not plan:
                logger.warning("[AutoAlertEngine] Pre-market strike radar: empty plan generated.")

                return None

            radar_text = format_premarket_strike_radar(plan)
            try:
                from engine.ops_telemetry_brief import format_premarket_ops_appendix

                radar_text = f"{radar_text}{format_premarket_ops_appendix()}"
            except Exception as _ops_err:
                logger.debug(f"[AutoAlertEngine] Read-only ops telemetry brief skipped: {_ops_err}")

            # 1. Real-time SSE push to Web / Desktop Terminal

            try:
                from web.sse import event_bus

                event_bus.publish_sync(
                    "premarket_radar",
                    {
                        "plan": plan,
                        "formatted": radar_text,
                        "timestamp": aae_facade().datetime.now(IST).isoformat(),
                    },
                )

            except Exception as _sse_err:
                logger.debug(f"[AutoAlertEngine] SSE premarket radar error: {_sse_err}")

            # 2. Telegram Broadcast

            try:
                from bot.telegram_bot import dispatch_audited_system_push

                dispatch_audited_system_push(
                    radar_text,
                    channel_source="engine.auto_alert_engine.radar",
                    parse_mode="HTML",
                )

            except Exception as _tg_err:
                logger.debug(
                    f"[AutoAlertEngine] Telegram premarket radar broadcast error: {_tg_err}"
                )

            logger.info(
                "[AutoAlertEngine] 🎯 Pre-Market Index Strike Radar dispatched successfully."
            )

            return radar_text

        except Exception as e:
            logger.error(
                f"[AutoAlertEngine] Failed to broadcast pre-market strike radar: {e}", exc_info=True
            )

            return None

    def broadcast_opening_range_radar(self) -> Optional[str]:
        """

        Dispatches the 09:18 IST Opening Range Breakout (ORB) Radar.

        Pushes locked 3-minute opening brackets (ORH / ORL) and pre-staged strikes

        to Telegram and UI SSE bus so traders can place SL-Limit orders before 09:20.

        """

        try:
            from market.indices import get_opening_range_battle_plan, format_opening_range_radar

            plan = get_opening_range_battle_plan(["NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"])

            if not plan:
                logger.warning("[AutoAlertEngine] Opening range radar: empty plan generated.")

                return None

            radar_text = format_opening_range_radar(plan)

            # 1. Real-time SSE push to Web / Desktop Terminal

            try:
                from web.sse import event_bus

                event_bus.publish_sync(
                    "opening_range_radar",
                    {
                        "plan": plan,
                        "formatted": radar_text,
                        "timestamp": aae_facade().datetime.now(IST).isoformat(),
                    },
                )

            except Exception as _sse_err:
                logger.debug(f"[AutoAlertEngine] SSE opening range radar error: {_sse_err}")

            # 2. Telegram Broadcast

            try:
                from bot.telegram_bot import dispatch_audited_system_push

                dispatch_audited_system_push(
                    radar_text,
                    channel_source="engine.auto_alert_engine.radar",
                    parse_mode="HTML",
                )

            except Exception as _tg_err:
                logger.debug(
                    f"[AutoAlertEngine] Telegram opening range radar broadcast error: {_tg_err}"
                )

            logger.info("[AutoAlertEngine] ⚡ Opening Range Index Radar dispatched successfully.")

            return radar_text

        except Exception as e:
            logger.error(
                f"[AutoAlertEngine] Failed to broadcast opening range radar: {e}", exc_info=True
            )

            return None

    def scan_post_market_digest(self) -> PostMarketDigestResult:
        """

        Off-market EOD post-market digest & Mark-To-Market sweep (triggers at/after 15:45 IST).

        1. Evaluates all active multi-day swing & multibagger setups against official EOD closing quotes.

        2. High-Water Mark Trailing Stop Ratchet: If T1 (+2R) reached, locks in profit, advances stage to T1_ACHIEVED, and trails SL to Breakeven.

        3. Stagnation Sentinel: Flags setups consolidating without momentum for >= 3 trading sessions.

        4. SEBI Physical Settlement Risk: Flags near-month stock options within 4 sessions of monthly expiry.

        5. Automatically screens for fresh Multibagger and Swing Breakouts for tomorrow's playbook.

        """

        results = {
            "alerts_swept": 0,
            "trailing_stops_ratcheted": 0,
            "stagnation_warnings": 0,
            "physical_delivery_risks": 0,
            "fresh_swings": 0,
        }

        try:
            with self._lock:
                active_swings = [
                    a
                    for a in self._alerts
                    if a.is_active
                    and a.time_horizon
                    in ("SWING_SHORT", "SWING_MID", "LONG_TERM", "POSITIONAL", "MULTIBAGGER")
                ]

            from market.quotes import get_quote

            from market.calendar import get_trading_days_elapsed

            from engine.alert_identity import canonical_alert_symbol

            today = aae_facade().datetime.now(IST).date()

            if active_swings:
                syms = [a.symbol for a in active_swings]

                quotes = get_quote(syms)

                for a in active_swings:
                    results["alerts_swept"] += 1

                    q = quotes.get(a.symbol) or quotes.get(canonical_alert_symbol(a.symbol))

                    close_px = None

                    if q:
                        close_px = getattr(q, "last_price", None) or (
                            q.get("last_price") or q.get("close") or q.get("ltp")
                            if isinstance(q, dict)
                            else None
                        )

                    if close_px and close_px > 0:
                        a.ltp = close_px

                        # Calculate PnL and R-multiple with Defensive Coordinate Sanity (Invariants 10 & 16)

                        if a.trigger_level and a.trigger_level > 0:
                            is_opt = bool(
                                getattr(a, "option_type", None)
                                or getattr(a, "contract_symbol", None)
                            )

                            effective_close = close_px

                            if is_opt and a.trigger_level > 0 and close_px > 3.5 * a.trigger_level:
                                logger.warning(
                                    f"[AutoAlertEngine] Options coordinate bleed detected for {a.symbol} ({a.alert_id}): "
                                    f"close_px={close_px} exceeds 3.5x trigger_level={a.trigger_level}. Clamping close_px."
                                )

                                effective_close = float(a.trigger_level)

                            if a.direction in ("BULLISH", "LONG", "BUY"):
                                a.pnl_pct = round(
                                    ((effective_close - a.trigger_level) / a.trigger_level) * 100, 2
                                )

                                risk = abs(a.trigger_level - a.stop_loss) if a.stop_loss else 1.0

                                calc_r = round(
                                    (effective_close - a.trigger_level) / max(0.01, risk), 2
                                )

                            else:
                                a.pnl_pct = round(
                                    ((a.trigger_level - effective_close) / a.trigger_level) * 100, 2
                                )

                                risk = abs(a.stop_loss - a.trigger_level) if a.stop_loss else 1.0

                                calc_r = round(
                                    (a.trigger_level - effective_close) / max(0.01, risk), 2
                                )

                            # Defensive boundary guard against wild R-multiple spikes (Rule 10 & 16)

                            if calc_r > 10.0:
                                calc_r = 4.0 if getattr(a, "achieved_milestones", None) else 0.0

                            elif calc_r < -4.0:
                                calc_r = -1.0

                            a.r_multiple = calc_r

                        # High-Water Mark Milestone Progression

                        if a.direction in ("BULLISH", "LONG", "BUY"):
                            plan = getattr(a, "actionable_plan", {}) or {}

                            trade_plan = (
                                plan.get("trade_plan", {}) if isinstance(plan, dict) else {}
                            )

                            metrics = getattr(a, "metrics", {}) or {}

                            def _parse_flt(val):

                                if val is None:
                                    return None

                                try:
                                    m = re.search(r"[\d,]+(?:\.\d+)?", str(val))

                                    return float(m.group(0).replace(",", "")) if m else None

                                except Exception:
                                    return None

                            t2 = (
                                _parse_flt(trade_plan.get("target_2"))
                                or _parse_flt(plan.get("target_2"))
                                or _parse_flt(metrics.get("target_2"))
                            )

                            t_moon = (
                                _parse_flt(trade_plan.get("target_3"))
                                or _parse_flt(trade_plan.get("moonshot"))
                                or _parse_flt(plan.get("runner_target"))
                                or _parse_flt(plan.get("moonshot_target"))
                                or _parse_flt(metrics.get("target_moonshot"))
                                or _parse_flt(metrics.get("target_3"))
                            )

                            # 1. Check Moonshot / Final Target

                            if t_moon and close_px >= t_moon:
                                a.stage = "TARGET_ACHIEVED"

                                a.target_status = "TARGET_ACHIEVED"

                                a.is_active = False

                                a.record_audit(
                                    "MILESTONE_MOONSHOT",
                                    f"EOD close ₹{close_px:,.2f} reached Moonshot Target ₹{t_moon:,.2f}. All targets achieved.",
                                )

                                self._dispatch(a)

                                results["trailing_stops_ratcheted"] += 1

                            # 2. Check Target 2 (+4R Milestone)

                            elif t2 and close_px >= t2:
                                if a.target_status != "T2_ACHIEVED":
                                    a.stage = "TRAILING_UPDATE"

                                    a.target_status = "T2_ACHIEVED"

                                    ratchet_lvl = a.target_level or (
                                        a.trigger_level * 1.05
                                        if a.trigger_level
                                        else close_px * 0.95
                                    )

                                    a.trailing_stop = ratchet_lvl

                                    a.stop_loss = max(a.stop_loss or 0.0, ratchet_lvl)

                                    a.should_trail = True

                                    a.record_audit(
                                        "MILESTONE_T2",
                                        f"EOD close ₹{close_px:,.2f} reached Target 2 ₹{t2:,.2f}. SL ratcheted to T1 level ₹{ratchet_lvl:,.2f}.",
                                    )

                                    self._dispatch(a)

                                    results["trailing_stops_ratcheted"] += 1

                            # 3. Check Target 1 (+2R Milestone)

                            elif a.target_level and close_px >= a.target_level:
                                if a.stage in (
                                    "IGNITED",
                                    "ACTIVE",
                                    "EARLY_WARNING",
                                ) or a.target_status in (None, "", "PENDING"):
                                    a.stage = "TRAILING_UPDATE"

                                    a.target_status = "T1_ACHIEVED"

                                    a.trailing_stop = a.trigger_level  # Ratchet SL to Breakeven

                                    a.stop_loss = max(a.stop_loss or 0.0, a.trigger_level or 0.0)

                                    a.should_trail = True

                                    a.record_audit(
                                        "MILESTONE_T1",
                                        f"EOD close ₹{close_px:,.2f} reached Target 1 ₹{a.target_level:,.2f}. SL moved to Breakeven ₹{a.trigger_level:,.2f}.",
                                    )

                                    self._dispatch(a)

                                    results["trailing_stops_ratcheted"] += 1

                            # 4. Check Trailing Breakeven Exit (Runner Stopped Out in Profit/Breakeven)

                            elif (
                                a.trailing_stop
                                and close_px <= a.trailing_stop
                                and a.target_status in ("T1_ACHIEVED", "T2_ACHIEVED")
                            ):
                                a.stage = "RUNNER_EXIT"

                                a.target_status = "RUNNER_CLOSED"

                                a.is_active = False

                                a.record_audit(
                                    "RUNNER_CLOSED",
                                    f"EOD close ₹{close_px:,.2f} triggered trailing stop ₹{a.trailing_stop:,.2f}. Profit banked.",
                                )

                                self._dispatch(a)

                            # 5. Check Initial Invalidation Stop Loss Hit

                            elif a.stop_loss and close_px <= a.stop_loss:
                                a.stage = "SL_HIT"

                                a.is_active = False

                                a.record_audit(
                                    "SL_EXIT",
                                    f"EOD close ₹{close_px:,.2f} hit Stop Loss ₹{a.stop_loss:,.2f}.",
                                )

                                self._dispatch(a)

                        # Stagnation Sentinel (>= 3 trading days within chop band)

                        created_dt = None

                        if a.created_at:
                            try:
                                clean_ts = a.created_at.replace(" IST", "").strip()[:10]

                                created_dt = (
                                    aae_facade().datetime.strptime(clean_ts, "%Y-%m-%d").date()
                                )

                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                                )

                        if created_dt:
                            t_days = get_trading_days_elapsed(
                                created_dt, today, exchange=a.exchange or "NSE"
                            )

                            if (
                                t_days >= 3
                                and a.trigger_level
                                and abs(close_px - a.trigger_level) / a.trigger_level < 0.02
                            ):
                                a.stagnation_warning = f"Stagnant in chop for {t_days} trading days without reaching T1 (+2R). Trailing SL held at breakeven."

                                a.details["stagnation_warning"] = a.stagnation_warning

                                a.details["stagnation_days"] = t_days

                                a.record_audit("STAGNATION_FLAG", a.stagnation_warning)

                                results["stagnation_warnings"] += 1

                        # SEBI Physical Delivery Risk for near-expiry derivatives

                        if a.strike and a.expiry_date:
                            try:
                                exp_dt = (
                                    aae_facade()
                                    .datetime.strptime(a.expiry_date.strip()[:10], "%Y-%m-%d")
                                    .date()
                                )

                                days_to_exp = get_trading_days_elapsed(
                                    today, exp_dt, exchange=a.exchange or "NFO"
                                )

                                if 0 <= days_to_exp <= 4:
                                    a.physical_delivery_risk = True

                                    a.details["physical_delivery_risk"] = True

                                    a.details["physical_delivery_warning"] = (
                                        "Near-expiry stock derivative subject to physical delivery margin escalation."
                                    )

                                    results["physical_delivery_risks"] += 1

                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                                )

            # Off-market scan for fresh compounders & positional setups for tomorrow

            fresh: list[AutoAlert] = []

            try:
                # 1. Policy-aware swing sweep: reserve nifty_total_market cash sweep for BALANCED research mode
                from config.discovery_policy import get_discovery_policy

                _pol = get_discovery_policy()
                if _pol.profile == "BALANCED":
                    fresh.extend(
                        self.scan_swing_inflections(
                            universe="nifty_total_market", min_score=65, top_n=30
                        )
                    )
                fresh.extend(self.scan_index_positional_setups(use_local_cache=True))
                fresh.extend(self.scan_fno_stock_swing_setups(min_score=65, top_n=20))

                # 2. Check precursor radars, squeeze breakouts, and compounders

                fresh.extend(self.scan_precursor_radars())

                fresh.extend(self.scan_asymmetric_opportunities())

                fresh.extend(self.scan_squeeze_breakouts())

                fresh.extend(self.scan_pre_inflection_dryup())

                fresh.extend(self.scan_incubation_triggers())

                fresh.extend(self.scan_multibagger_compounders(top_n=5))

            except Exception as e_scans:
                logger.debug(f"[AutoAlertEngine] Post-market playbook scan error: {e_scans}")

            results["fresh_swings"] = len(fresh)

            self._save()

            logger.info(f"[AutoAlertEngine] Post-market digest completed: {results}")

            return aae_facade().PostMarketDigestResult(items=fresh, summary=results)

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Post-market digest execution error: {e}")

            return aae_facade().PostMarketDigestResult(items=[], summary=results)
