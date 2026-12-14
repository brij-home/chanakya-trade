"""
engine/pipeline/engine_parts/session_closing.py — Session closing warnings and EOD review digests.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
import os
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineSessionClosingMixin:
    def check_session_closing_warning(
        self, force: bool = False, market: str = "ALL"
    ) -> Optional[dict[str, Any]]:
        """

        At 15:10–15:14 IST (10-15 mins before Indian equity/FNO market auto-square-off)

        and 23:10–23:14 IST (15-20 mins before MCX commodity market auto-square-off),

        scans all active, open intraday alerts. If any exist, emits a single high-priority

        pre-squareoff advisory to Telegram (routing to appropriate channel) and desktop UI SSE.

        Warns traders to lock in MTM gains or manually exit before broker penalty auto-liquidation.

        Idempotently latched per session date for each market segment.

        """

        now_dt = aae_facade().datetime.now(IST)

        today_str = now_dt.strftime("%Y-%m-%d")

        is_test_runner = bool(
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        market_filter = (market or "ALL").upper().strip()

        from market.calendar import is_trading_day

        is_equity_trading_day = is_trading_day(now_dt.date(), exchange="NSE")

        is_mcx_trading_day = is_trading_day(now_dt.date(), exchange="MCX")

        # ── 1. Indian Equity / FNO 15:10 IST pre-squareoff window ──────

        in_equity_window = (
            (is_equity_trading_day and now_dt.hour == 15 and 10 <= now_dt.minute <= 14)
            or (is_test_runner and market_filter in ("ALL", "EQUITY", "FNO"))
            or (force and market_filter in ("ALL", "EQUITY", "FNO"))
        )

        equity_already_warned = (self._session_closing_warned_date == today_str) and not force

        eval_equity = in_equity_window and not equity_already_warned

        # ── 2. MCX Commodity 23:10 IST pre-squareoff window ───────────

        in_mcx_window = (
            (is_mcx_trading_day and now_dt.hour == 23 and 10 <= now_dt.minute <= 14)
            or (is_test_runner and market_filter in ("ALL", "MCX", "COMMODITY"))
            or (force and market_filter in ("ALL", "MCX", "COMMODITY"))
        )

        mcx_already_warned = (
            getattr(self, "_session_closing_warned_mcx_date", None) == today_str
        ) and not force

        eval_mcx = in_mcx_window and not mcx_already_warned

        if not eval_equity and not eval_mcx:
            return None

        if eval_equity:
            try:
                self.evaluate_intraday_to_swing_promotions(now_dt)
            except Exception as e_promo:
                logger.debug(
                    f"[AutoAlertEngine] Intraday-to-swing promotion evaluation note: {e_promo}"
                )

        from engine.alert_expiry import is_alert_option_premium_level

        from engine.alert_preferences import alert_preferences

        from bot.telegram_bot import send_message as _tg_send

        intraday_types = {
            "OPTIONS_MOMENTUM",
            "SCALP",
            "OPENING_DRIVE",
            "OPENING_DRIVE_IGNITION",
            "INTRADAY_EQUITY",
            "GAMMA_BLAST",
            "INTRADAY_MOVER_SPARK",
            "INTRADAY_BREAKDOWN_SPARK",
            "SQUEEZE_BREAKDOWN",
            "SQUEEZE_BREAKOUT",
            "INDEX_CALL_SETUP",
            "INDEX_PUT_SETUP",
            "ORB",
            "FAST_SCALP",
        }

        commodity_intraday_types = {
            "COMMODITY_MOMENTUM",
            "COMMODITY_BREAKOUT",
            "SCALP",
            "FAST_SCALP",
        }

        def _calc_pnl_and_pos(a: AutoAlert) -> dict[str, Any]:

            is_opt = is_alert_option_premium_level(a) or bool(
                a.contract_symbol and str(a.contract_symbol).upper().endswith(("CE", "PE"))
            )

            if is_opt and getattr(a, "initial_entry_premium", 0.0) and a.initial_entry_premium > 0:
                entry = float(a.initial_entry_premium)

                cur_p = float(getattr(a, "option_premium", 0.0) or entry)

                pnl_pct = 0.0

                if entry > 0 and cur_p > 0:
                    pnl_pct = round(((cur_p - entry) / entry) * 100.0, 2)

            else:
                entry = float(a.trigger_level or a.entry_price or a.ltp or 0.0)

                cur_p = float(a.ltp or entry)

                pnl_pct = 0.0

                if entry > 0 and cur_p > 0:
                    if getattr(a, "direction", "BULLISH") == "BEARISH":
                        pnl_pct = round(((entry - cur_p) / entry) * 100.0, 2)

                    else:
                        pnl_pct = round(((cur_p - entry) / entry) * 100.0, 2)

            return {
                "symbol": a.contract_symbol or a.symbol,
                "pnl_pct": pnl_pct,
                "stage": a.stage,
                "milestones": a.achieved_milestones or [],
                "alert_id": a.alert_id,
            }

        open_equity_positions: list[dict[str, Any]] = []

        open_mcx_positions: list[dict[str, Any]] = []

        with self._lock:
            for a in self._alerts:
                if (
                    a.is_invalidated
                    or a.is_archived
                    or a.stage
                    in (
                        "INVALIDATED",
                        "COMPLETED",
                        "EXPIRED",
                        "EXPIRED_SESSION_END",
                        "RUNNER_EXIT",
                    )
                    or a.target_status
                    in ("COMPLETED", "EXPIRED_SESSION_END", "INVALIDATED", "RUNNER_CLOSED")
                ):
                    continue

                # Prior-session alerts must never be treated as today's active intraday positions

                is_prior_date = bool(a.created_at and a.created_at[:10] < today_str)

                if is_prior_date:
                    continue

                exch = (a.exchange or "NSE").upper()

                is_commodity = (
                    exch == "MCX"
                    or a.alert_type in ("COMMODITY_MOMENTUM", "COMMODITY_BREAKOUT")
                    or getattr(a, "segment", "") == "COMMODITY"
                )

                # Multi-session swing setups are explicitly excluded from intraday MIS squareoff warnings

                is_multi_session = getattr(a, "time_horizon", "") in (
                    "SWING",
                    "SWING_SHORT",
                    "SWING_MID",
                    "LONG_TERM",
                    "POSITIONAL",
                    "MULTIBAGGER",
                ) or getattr(a, "setup_style", "") in ("SWING", "POSITIONAL")

                if is_commodity:
                    if not eval_mcx:
                        continue

                    is_intra = (not is_multi_session) and (
                        a.alert_type in commodity_intraday_types
                        or getattr(a, "time_horizon", "INTRADAY")
                        in ("INTRADAY", "SCALP", "INTRADAY_SCALP_ONLY")
                    )

                    if is_intra:
                        open_mcx_positions.append(_calc_pnl_and_pos(a))

                else:
                    if not eval_equity:
                        continue

                    if exch not in ("NSE", "NFO", "BSE"):
                        continue

                    is_intra = (not is_multi_session) and (
                        a.alert_type in intraday_types
                        or getattr(a, "time_horizon", "INTRADAY")
                        in ("INTRADAY", "SCALP", "INTRADAY_SCALP_ONLY")
                    )

                    if is_intra:
                        open_equity_positions.append(_calc_pnl_and_pos(a))

        equity_dispatched = False

        mcx_dispatched = False

        # Process Equity / FNO

        if eval_equity and open_equity_positions:
            self._session_closing_warned_date = today_str

            equity_dispatched = True

            pos_lines = []

            for pos in open_equity_positions[:5]:
                pnl_sign = "+" if pos["pnl_pct"] >= 0 else ""

                icon = "🟢" if pos["pnl_pct"] >= 0 else "🔴"

                ms_tag = f" ({', '.join(pos['milestones'])})" if pos["milestones"] else ""

                pos_lines.append(
                    f"  {icon} <b>{pos['symbol']}</b>: {pnl_sign}{pos['pnl_pct']:.1f}%{ms_tag}"
                )

            pos_summary = "\n".join(pos_lines)

            if len(open_equity_positions) > 5:
                pos_summary += f"\n  <i>...and {len(open_equity_positions) - 5} more positions</i>"

            msg = (
                f"⏰ <b>[15:10 IST AUTO-SQUAREOFF ADVISORY]</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"⚠️ <b>Broker MIS Auto-Squareoff in ~10–15 Minutes!</b>\n"
                f"Brokers begin compulsory MIS square-off between 15:20–15:25 IST. "
                f"Manual exits avoid call & trade penalty charges.\n\n"
                f"📊 <b>Active Intraday Positions ({len(open_equity_positions)}):</b>\n"
                f"{pos_summary}\n\n"
                f"⚡️ <b>RECOMMENDED ACTION:</b> Lock remaining MTM gains, advance trailing stops, "
                f"or square off open intraday trades before 15:20 IST."
            )

            try:
                _tg_send(msg, parse_mode="HTML")

            except Exception as e:
                logger.debug(
                    f"[AutoAlertEngine] Equity pre-squareoff Telegram broadcast failed: {e}"
                )

            try:
                from web.sse import event_bus

                event_bus.publish_sync(
                    "alerts",
                    {
                        "type": "session_squareoff_advisory",
                        "segment": "EQUITY",
                        "open_count": len(open_equity_positions),
                        "positions": open_equity_positions,
                        "timestamp": now_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
                    },
                )
            except Exception as e_sse_eq:
                aae_facade()._surface_engine_exception(e_sse_eq, "equity_squareoff_sse")
            logger.info(
                f"[AutoAlertEngine] ⏰ Pre-squareoff advisory broadcast for {len(open_equity_positions)} open equity positions."
            )
        # Process MCX Commodities
        if eval_mcx and open_mcx_positions:
            self._session_closing_warned_mcx_date = today_str
            mcx_dispatched = True
            pos_lines = []
            for pos in open_mcx_positions[:5]:
                pnl_sign = "+" if pos["pnl_pct"] >= 0 else ""
                icon = "🟢" if pos["pnl_pct"] >= 0 else "🔴"
                ms_tag = f" ({', '.join(pos['milestones'])})" if pos["milestones"] else ""
                pos_lines.append(
                    f"  {icon} <b>{pos['symbol']}</b>: {pnl_sign}{pos['pnl_pct']:.1f}%{ms_tag}"
                )
            pos_summary = "\n".join(pos_lines)
            if len(open_mcx_positions) > 5:
                pos_summary += f"\n  <i>...and {len(open_mcx_positions) - 5} more positions</i>"
            mcx_msg = (
                f"⏰ <b>[23:10 IST MCX AUTO-SQUAREOFF ADVISORY]</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"⚠️ <b>Broker Commodity Auto-Squareoff in ~10–15 Minutes!</b>\n"
                f"Brokers begin compulsory commodity MIS square-off around 23:15–23:25 IST before the 23:30 IST session close. "
                f"Manual exits avoid penalty auto-liquidation charges.\n\n"
                f"📊 <b>Active MCX Commodity Positions ({len(open_mcx_positions)}):</b>\n"
                f"{pos_summary}\n\n"
                f"⚡️ <b>RECOMMENDED ACTION:</b> Lock remaining MTM gains, advance trailing stops, "
                f"or square off open commodity trades before 23:25 IST."
            )
            try:
                mcx_cid = alert_preferences.get_telegram_chat_id("COMMODITY")
                _tg_send(mcx_msg, parse_mode="HTML", chat_id=mcx_cid)
            except Exception as e:
                logger.debug(f"[AutoAlertEngine] MCX pre-squareoff Telegram broadcast failed: {e}")
            try:
                from web.sse import event_bus

                event_bus.publish_sync(
                    "alerts",
                    {
                        "type": "session_squareoff_advisory",
                        "segment": "COMMODITY",
                        "open_count": len(open_mcx_positions),
                        "positions": open_mcx_positions,
                        "timestamp": now_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
                    },
                )
            except Exception as e_sse_mcx:
                aae_facade()._surface_engine_exception(e_sse_mcx, "mcx_squareoff_sse")
            logger.info(
                f"[AutoAlertEngine] ⏰ Pre-squareoff advisory broadcast for {len(open_mcx_positions)} open MCX positions."
            )

        if not equity_dispatched and not mcx_dispatched:
            return None

        total_positions = []

        if equity_dispatched:
            total_positions.extend(open_equity_positions)

        if mcx_dispatched:
            total_positions.extend(open_mcx_positions)

        return {
            "open_count": len(total_positions),
            "positions": total_positions,
            "equity_open_count": len(open_equity_positions) if equity_dispatched else 0,
            "mcx_open_count": len(open_mcx_positions) if mcx_dispatched else 0,
        }

    def check_eod_session_review(self, force: bool = False) -> Optional[dict[str, Any]]:
        """

        At 15:35–15:45 IST (immediately after market close), automatically computes session

        quantitative attribution, win rate, profit factor, best trade, and triggers

        closed-loop factor recalibration.

        Broadcasts EOD Performance Card to Telegram & desktop UI SSE.

        Idempotently latched per session date.

        """

        now_dt = aae_facade().datetime.now(IST)

        today_str = now_dt.strftime("%Y-%m-%d")

        is_test_runner = bool(
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        from market.calendar import is_trading_day
        from market.rule_schedule import derivative_close

        is_equity_day = is_trading_day(now_dt.date(), exchange="NSE")
        _deriv_close = derivative_close(now_dt.date())
        _pm_total_min = _deriv_close.hour * 60 + _deriv_close.minute + 5
        _pm_start = dtime(_pm_total_min // 60, _pm_total_min % 60)

        in_time_window = (is_equity_day and now_dt.time() >= _pm_start) or is_test_runner or force

        if not in_time_window:
            return None

        session_slug = today_str.replace("-", "")
        from config.paths import app_data_path

        broadcast_marker = app_data_path("postmortem") / f"broadcast_{session_slug}.sent"

        if (
            getattr(self, "_eod_session_reviewed_date", None) == today_str
            or (broadcast_marker.exists() and not force and not is_test_runner)
        ) and not force:
            self._eod_session_reviewed_date = today_str
            return None  # Already reviewed today

        try:
            from engine.alert_postmortem_runner import run_eod_alert_postmortems

            report = run_eod_alert_postmortems(auto_engine=self, force=force, broadcast=True)

            if report.get("status") in ("SKIPPED_WEEKEND_OR_HOLIDAY", "SKIPPED_MARKET_OPEN"):
                return None

            self._eod_session_reviewed_date = today_str
            if not is_test_runner:
                try:
                    broadcast_marker.parent.mkdir(parents=True, exist_ok=True)
                    broadcast_marker.write_text(now_dt.isoformat(), encoding="utf-8")
                except Exception as e_mark:
                    logger.debug(f"[AutoAlertEngine] Could not write broadcast marker: {e_mark}")

            logger.info(
                f"[AutoAlertEngine] 🏁 EOD Session Scorecard generated and broadcast for {report.get('processed_count', 0)} alerts."
            )

            return report

        except Exception as e:
            logger.warning(f"[AutoAlertEngine] Error conducting automated EOD session review: {e}")

            return None
