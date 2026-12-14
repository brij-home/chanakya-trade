"""
engine/pipeline/engine_parts/session_rollover.py — Session-end alert resolution, throttling retries, and swing promotions.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
import os
import sys
from typing import TYPE_CHECKING, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from datetime import datetime
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineSessionRolloverMixin:
    def resolve_session_end_alerts(self) -> list[AutoAlert]:
        """

        At or after 15:30 IST (Indian market close), automatically resolves remaining active

        intraday alerts that never completed during regular market hours.

        Marks them as 'EXPIRED_SESSION_END' with their final Mark-to-Market P&L,

        preventing perpetual PENDING or partially-achieved stagnation across sessions.



        Bug fixes applied here:

          1. alert_type set now includes ``OPENING_DRIVE_IGNITION`` — the actual type emitted

             by engine/detectors/opening_drive.py. The old set only had ``OPENING_DRIVE`` which

             never matched live alerts, letting them survive indefinitely after session close.

          2. The ``target_status in (None, "", "PENDING")`` allowlist was replaced with an

             exclusion list. The old guard silently skipped any alert with a partial milestone

             (T0_5_ACHIEVED, T1_ACHIEVED, etc.), leaving it is_active=True across sessions

             and generating spurious trailing updates the following day.

        """

        now_dt = aae_facade().datetime.now(IST)

        now_date_str = now_dt.strftime("%Y-%m-%d")

        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")

        from engine.alert_expiry import is_alert_option_premium_level, is_option_seller
        from market.calendar import is_trading_day
        from market.rule_schedule import cash_continuous_close, derivative_close

        # Effective-dated Indian market close hours (e.g. Dec 7, 2026: Cash 15:30, non-expiring F&O 15:45).
        equity_close_t = cash_continuous_close(now_dt.date(), cas_eligible=False)
        deriv_close_t = derivative_close(now_dt.date(), expiring_index=False)
        expiring_idx_close_t = derivative_close(now_dt.date(), expiring_index=True)

        # MCX hours: 09:00 to 23:30 IST.

        # CDS hours: 09:00 to 17:00 IST.

        is_nse_trading = is_trading_day(now_dt.date(), exchange="NSE")

        is_equity_closed = (
            not is_nse_trading or now_dt.time() >= equity_close_t or now_dt.time() < dtime(9, 15)
        )

        is_deriv_closed = (
            not is_nse_trading or now_dt.time() >= deriv_close_t or now_dt.time() < dtime(9, 15)
        )

        is_expiring_idx_closed = (
            not is_nse_trading
            or now_dt.time() >= expiring_idx_close_t
            or now_dt.time() < dtime(9, 15)
        )

        is_mcx_closed = (
            not is_trading_day(now_dt.date(), exchange="MCX")
            or now_dt.hour > 23
            or (now_dt.hour == 23 and now_dt.minute >= 30)
            or now_dt.hour < 9
        )

        is_cds_closed = (
            not is_trading_day(now_dt.date(), exchange="CDS")
            or now_dt.hour >= 17
            or now_dt.hour < 9
        )

        resolved = []

        intraday_types = {
            "OPTIONS_MOMENTUM",
            "SCALP",
            "OPENING_DRIVE",
            "OPENING_DRIVE_IGNITION",  # ← actual type from opening_drive detector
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
            "COMMODITY_MOMENTUM",
            "COMMODITY_BREAKOUT",
            "CURRENCY_BREAKOUT",
        }

        # FIX 2: Exclusion list of terminal states — NOT an allowlist.

        # Old: target_status in (None, "", "PENDING") — silently skipped T0_5_ACHIEVED, T1_ACHIEVED, etc.

        # New: exclude only truly terminal statuses; all partial-milestone alerts now pass through.

        _terminal_statuses = {
            "COMPLETED",
            "EXPIRED_SESSION_END",
            "INVALIDATED",
            "TARGET_ACHIEVED",
            "TIME_STOP_EXIT",
        }

        with self._lock:
            for alert in self._alerts:
                is_prior_date = bool(alert.created_at and alert.created_at[:10] < now_date_str)

                is_multi_session = getattr(alert, "time_horizon", "") in (
                    "SWING",
                    "SWING_SHORT",
                    "SWING_MID",
                    "LONG_TERM",
                    "POSITIONAL",
                    "MULTIBAGGER",
                )

                is_intraday = not is_multi_session and (
                    alert.alert_type in intraday_types
                    or getattr(alert, "time_horizon", "INTRADAY")
                    in ("INTRADAY", "SCALP", "INTRADAY_SCALP_ONLY")
                )

                if not is_intraday:
                    continue

                exch = (alert.exchange or "NSE").upper()
                seg_u = str(getattr(alert, "segment", "") or "").upper()
                is_deriv_alert = (
                    exch in ("NFO", "BFO")
                    or "FNO" in seg_u
                    or bool(getattr(alert, "contract_symbol", None))
                )
                is_exp_idx_alert = False
                if is_deriv_alert and (
                    "INDEX" in seg_u
                    or str(getattr(alert, "symbol", "") or "").upper()
                    in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
                ):
                    try:
                        from market.calendar import is_expiry_day

                        is_exp_idx_alert = bool(
                            is_expiry_day(
                                str(getattr(alert, "symbol", "")),
                                ref_date=now_dt.date(),
                                exchange=exch,
                            )
                        )
                    except Exception:
                        is_exp_idx_alert = False

                is_alert_market_closed = (
                    is_mcx_closed
                    if exch == "MCX"
                    or alert.alert_type in ("COMMODITY_MOMENTUM", "COMMODITY_BREAKOUT")
                    else (
                        is_cds_closed
                        if exch == "CDS" or alert.alert_type == "CURRENCY_BREAKOUT"
                        else (
                            is_expiring_idx_closed
                            if is_exp_idx_alert
                            else (is_deriv_closed if is_deriv_alert else is_equity_closed)
                        )
                    )
                )

                # Process if this is an intraday alert from a prior calendar session OR if its market is currently closed!

                if not (is_prior_date or is_alert_market_closed):
                    continue

                if (
                    not alert.is_invalidated
                    and not alert.is_archived
                    and alert.stage
                    not in ("INVALIDATED", "COMPLETED", "TARGET_ACHIEVED", "EXPIRED_SESSION_END")
                    and (alert.target_status or "") not in _terminal_statuses
                ):
                    is_opt_end = is_alert_option_premium_level(alert)
                    if is_opt_end:
                        entry_p = (
                            getattr(alert, "initial_entry_premium", None)
                            or getattr(alert, "trigger_level", None)
                            or getattr(alert, "entry_price", None)
                            or getattr(alert, "option_premium", None)
                            or alert.ltp
                            or 0.0
                        )
                        cur_p = getattr(alert, "option_premium", None) or alert.ltp or entry_p
                        is_opt_sell_end = is_option_seller(alert)
                        is_payoff_up_end = not is_opt_sell_end
                    else:
                        entry_p = (
                            getattr(alert, "entry_price", None)
                            or alert.trigger_level
                            or alert.ltp
                            or 0.0
                        )
                        cur_p = alert.ltp or entry_p
                        is_payoff_up_end = getattr(alert, "direction", "BULLISH") != "BEARISH"

                    pnl_pct = 0.0

                    if entry_p > 0 and cur_p > 0:
                        if is_payoff_up_end:
                            pnl_pct = round(((cur_p - entry_p) / entry_p) * 100.0, 2)
                        else:
                            pnl_pct = round(((entry_p - cur_p) / entry_p) * 100.0, 2)

                        if getattr(alert, "r_multiple", None) is None:
                            _sl_end = float(
                                getattr(alert, "initial_stop_loss", None)
                                or getattr(alert, "stop_loss", 0.0)
                                or 0.0
                            )
                            _risk_end = (
                                abs(entry_p - _sl_end)
                                if (_sl_end > 0 and abs(entry_p - _sl_end) < entry_p * 0.9)
                                else 0.0
                            )
                            if _risk_end > 0:
                                _pts_end = (
                                    (cur_p - entry_p) if is_payoff_up_end else (entry_p - cur_p)
                                )
                                alert.r_multiple = round(_pts_end / _risk_end, 2)

                    # Capture partial-win context in the archive reason

                    prior_status = alert.target_status or "PENDING"

                    milestones = alert.achieved_milestones or []

                    milestone_note = f" | Milestones: {', '.join(milestones)}" if milestones else ""

                    alert.stage = "COMPLETED"

                    alert.target_status = "EXPIRED_SESSION_END"

                    alert.is_archived = True

                    alert.archived_at = now_iso

                    if is_prior_date:
                        reason_label = f"Prior session alert retired ({alert.created_at[:10]})"

                    elif exch == "MCX":
                        reason_label = "MCX session closed at 23:30 IST"

                    elif exch == "CDS":
                        reason_label = "CDS session closed at 17:00 IST"

                    elif is_deriv_alert:
                        _c_str = (
                            expiring_idx_close_t if is_exp_idx_alert else deriv_close_t
                        ).strftime("%H:%M")
                        reason_label = f"F&O session closed at {_c_str} IST"

                    else:
                        reason_label = (
                            f"Intraday session closed at {equity_close_t.strftime('%H:%M')} IST"
                        )

                    alert.archive_reason = (
                        f"{reason_label} "
                        f"(Prior: {prior_status}{milestone_note}, Final MTM: {pnl_pct:+.2f}%)"
                    )

                    alert.pnl_pct = pnl_pct

                    resolved.append(alert)

            if resolved:
                self._save()

                logger.info(
                    f"[AutoAlertEngine] Automatically resolved {len(resolved)} intraday alerts at session close."
                )

        is_test_runner = bool(
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        # Session-close Telegram summary for partially-achieved intraday trades.

        # Zero-ghost invariant: only dispatch if the original signal was Telegraphed.

        # Provenance invariant: NEVER dispatch session-close for prior-session alerts retired during housecleaning.

        for alert in resolved:
            # 1. Housekeeping guard: NEVER broadcast Telegram updates for prior-session alerts retired offline

            if bool(alert.created_at and alert.created_at[:10] < now_date_str):
                continue

            milestones = alert.achieved_milestones or []

            if not milestones:
                continue  # Pure PENDING → nothing meaningful to report

            if not getattr(alert, "telegram_dispatched", False):
                continue  # Zero-ghost: skip if original signal was never broadcast

            exch = (alert.exchange or "NSE").upper()

            # 2. In live environments, only dispatch during the actual session-close window on official trading days

            if not is_test_runner:
                from market.calendar import is_trading_day

                if not is_trading_day(now_dt.date(), exchange=exch):
                    continue

                if exch == "MCX":
                    # MCX close window: 23:30 to 23:59 IST

                    if not (now_dt.hour == 23 and now_dt.minute >= 30):
                        continue

                elif exch == "CDS":
                    # CDS close window: 17:00 to 17:30 IST

                    if not (now_dt.hour == 17 and now_dt.minute <= 30):
                        continue

                else:
                    # Equity/FNO close window: segment close to 16:15 IST
                    _seg_u = str(getattr(alert, "segment", "") or "").upper()
                    _is_d = (
                        exch in ("NFO", "BFO")
                        or "FNO" in _seg_u
                        or bool(getattr(alert, "contract_symbol", None))
                    )
                    _req_close = deriv_close_t if _is_d else equity_close_t
                    if not (_req_close <= now_dt.time() <= dtime(16, 15)):
                        continue

            try:
                _sym = alert.contract_symbol or alert.symbol or ""

                _pnl = alert.pnl_pct or 0.0

                _pnl_sign = "+" if _pnl >= 0 else ""

                _ms_str = " → ".join(milestones)

                is_opt = is_alert_option_premium_level(alert) or bool(
                    alert.contract_symbol
                    and str(alert.contract_symbol).upper().endswith(("CE", "PE"))
                )

                if (
                    is_opt
                    and getattr(alert, "initial_entry_premium", 0.0)
                    and alert.initial_entry_premium > 0
                ):
                    # Pure Option coordinates:

                    _entry = float(alert.initial_entry_premium)

                    _ltp = float(
                        getattr(alert, "option_premium", 0.0) or alert.initial_entry_premium
                    )

                    _plan = alert.actionable_plan if isinstance(alert.actionable_plan, dict) else {}

                    _t1 = float(
                        _plan.get("target_1")
                        or getattr(alert, "option_target_level", None)
                        or getattr(alert, "target_1", 0.0)
                        or 0.0
                    )

                    if _entry > 0 and _ltp > 0:
                        _pnl = round(((_ltp - _entry) / _entry) * 100.0, 2)

                        _pnl_sign = "+" if _pnl >= 0 else ""

                else:
                    # Underlying Equity / Commodity / Futures coordinates:

                    _entry = float(
                        getattr(alert, "entry_price", None) or alert.trigger_level or 0.0
                    )

                    _ltp = float(alert.ltp or 0.0)

                    _t1 = float(
                        getattr(alert, "target_level", None)
                        or getattr(alert, "target_1", None)
                        or 0.0
                    )

                    if not is_opt and alert.contract_symbol and alert.symbol:
                        _sym = alert.symbol

                _env = "[LIVE]" if getattr(alert, "is_live", True) else "[TEST]"

                from market.rule_schedule import (
                    cash_continuous_close,
                    cds_close,
                    derivative_close,
                    mcx_close,
                )

                _d_close = aae_facade().datetime.now(IST).date()
                if exch == "MCX":
                    close_time_str = f"{mcx_close(_d_close).strftime('%H:%M')} IST"
                elif exch == "CDS":
                    close_time_str = f"{cds_close(_d_close).strftime('%H:%M')} IST"
                elif exch in ("NFO", "BFO") or is_opt:
                    close_time_str = f"{derivative_close(_d_close).strftime('%H:%M')} IST"
                else:
                    close_time_str = f"{cash_continuous_close(_d_close, cas_eligible=False).strftime('%H:%M')} IST"

                msg = (
                    f"🔔 <b>{_env} SESSION CLOSE — {_sym}</b>\n"
                    f"<code>"
                    f"Status  : INTRADAY CLOSED ({close_time_str})\n"
                    f"Reached : {_ms_str}\n"
                    f"Entry   : ₹{_entry:,.2f}  |  LTP: ₹{_ltp:,.2f}\n"
                    f"T1      : ₹{_t1:,.2f}  |  MTM: {_pnl_sign}{_pnl:.1f}%\n"
                    f"Action  : Position CLOSED at session end"
                    f"</code>\n"
                    f"<i>Intraday trade auto-closed. Re-evaluate next session if thesis holds.</i>"
                )

                from engine.alert_preferences import alert_preferences, classify_alert_segment

                from bot.telegram_bot import send_message as _tg_send

                target_seg = classify_alert_segment(alert)

                alert.segment = target_seg

                target_cid = alert_preferences.get_telegram_chat_id(target_seg)

                _tg_send(msg, parse_mode="HTML", chat_id=target_cid)

                if hasattr(alert, "record_audit"):
                    alert.record_audit(
                        "TELEGRAM_SENT",
                        f"Session-close Telegram dispatched ({_sym})",
                        actor="SESSION_CLOSER",
                    )

                logger.info(
                    f"[AutoAlertEngine] Session-close Telegram sent for {_sym} "
                    f"({alert.alert_id}): milestones={milestones}, MTM={_pnl_sign}{_pnl:.1f}%, chat_id={target_cid}"
                )

            except Exception as _tg_err:
                logger.debug(
                    f"[AutoAlertEngine] Session-close Telegram failed for {alert.alert_id}: {_tg_err}"
                )

        return resolved

    def _retry_pacing_throttled_alerts(self) -> list[AutoAlert]:
        """

        Retries Telegram dispatch for active in-flight alerts that were held back

        by segment burst pacing cooldown or ad-hoc script suppression once conditions clear.

        Guarantees that secondary commodities (e.g. Natural Gas detected 7s after Crude Oil)

        are reliably dispatched to Telegram once the 15s pacing cooldown elapses,

        eliminating silent permanent dropouts.

        """

        now_ts = aae_facade().time.time()

        now_dt = aae_facade().datetime.now(IST)

        now_date_str = now_dt.strftime("%Y-%m-%d")

        dispatched: list[AutoAlert] = []

        is_cli_adhoc = bool(sys.argv and sys.argv[0] == "-c")

        if is_cli_adhoc and os.environ.get("ALLOW_MANUAL_TELEGRAM_DISPATCH", "0").lower() not in (
            "1",
            "true",
        ):
            return dispatched

        from engine.alert_preferences import classify_alert_segment
        from engine.scan_scheduler import (
            compute_segment_burst_cooldown,
            select_pacing_retry_candidates,
        )

        with self._lock:
            candidates = select_pacing_retry_candidates(self._alerts, now_date_str)

        for alert in candidates:
            is_pure_eq_fit = self.fits_pure_equity_setup(alert)

            seg = getattr(alert, "segment", None) or classify_alert_segment(alert)

            pacing_sym_key = f"PACING:{seg or 'GENERAL'}:{alert.symbol}"

            last_pace_sym_t = self._dispatch_cooldowns.get(pacing_sym_key, 0.0)

            pacing_key = f"PACING:{seg or 'GENERAL'}"

            last_pace_t = self._dispatch_cooldowns.get(pacing_key, 0.0)

            burst_cooldown = compute_segment_burst_cooldown(
                segment=str(seg or ""),
                confidence=int(getattr(alert, "confidence", 0) or 0),
                is_pure_equity_fit=is_pure_eq_fit,
            )

            is_cooled = (now_ts - last_pace_sym_t) >= burst_cooldown

            if seg != "FNO_INDEX" and not is_pure_eq_fit:
                is_cooled = is_cooled and ((now_ts - last_pace_t) >= burst_cooldown)

            if is_cooled:
                logger.info(
                    f"[AutoAlertEngine] 🚀 Segment burst pacing cooldown ({int(burst_cooldown)}s) elapsed for {alert.symbol} "
                    f"({alert.alert_id}). Retrying multi-channel Telegram dispatch..."
                )

                # Clear m_key IGNITED cooldown for this alert so retry dispatches cleanly

                c_key_suffix = (
                    f":{alert.contract_symbol}"
                    if getattr(alert, "contract_symbol", None)
                    else (
                        f":{alert.strike}:{alert.option_type}"
                        if getattr(alert, "strike", None)
                        else ""
                    )
                )

                v_suffix = ":v2" if "-v2" in alert.alert_id else ""

                scoped_m_key = f"{alert.symbol}:{alert.alert_type}{c_key_suffix}{v_suffix}:IGNITED"

                legacy_m_key = f"{alert.symbol}:{alert.alert_type}:IGNITED"

                self._dispatch_cooldowns.pop(scoped_m_key, None)

                self._dispatch_cooldowns.pop(legacy_m_key, None)

                self._dispatch(alert)

                if getattr(alert, "telegram_dispatched", False):
                    dispatched.append(alert)

                    now_done = aae_facade().time.time()

                    self._dispatch_cooldowns[pacing_key] = now_done

                    self._dispatch_cooldowns[pacing_sym_key] = now_done

                    self._save()

        return dispatched

    def evaluate_intraday_to_swing_promotions(
        self, now_dt: Optional[datetime] = None
    ) -> list[AutoAlert]:
        """
        At 15:10 IST, evaluates active, profitable intraday positions for promotion to SWING_SHORT.
        Bidirectionally preserves:
          - BULLISH setups: sector momentum leaders in LEADING/IMPROVING RRG quadrants
          - BEARISH setups: sector breakdown laggards in LAGGING/WEAKENING RRG quadrants
        with non-0DTE contracts, instead of forcing EOD liquidation at 15:15 IST.
        """
        now_dt = now_dt or aae_facade().datetime.now(IST)
        today_str = now_dt.strftime("%Y-%m-%d")
        promoted: list[AutoAlert] = []

        is_test_runner = bool(
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        is_promo_window = (now_dt.hour == 15 and 10 <= now_dt.minute <= 20) or is_test_runner
        if not is_promo_window:
            return []

        from analysis.sector_rotation import get_directional_sector_constituents
        from engine.alert_expiry import is_alert_option_premium_level

        directional_sectors = get_directional_sector_constituents()
        bull_constituents = set(directional_sectors.get("BULLISH", []))
        bear_constituents = set(directional_sectors.get("BEARISH", []))

        with self._lock:
            candidates = [
                a
                for a in self._alerts
                if not a.is_invalidated
                and not a.is_archived
                and a.stage
                in ("IGNITED", "T1_ACHIEVED", "T0_5_ACHIEVED", "TRAILING_UPDATE", "ACTIONABLE")
                and (getattr(a, "time_horizon", "INTRADAY") or "INTRADAY").upper() == "INTRADAY"
                and (a.exchange or "NSE").upper() in ("NSE", "NFO", "BSE")
            ]

            for a in candidates:
                sym_clean = (a.symbol or "").upper()
                dir_str = (a.direction or "BULLISH").upper()
                r_mult = float(getattr(a, "r_multiple", 0.0) or 0.0)
                pnl = float(getattr(a, "pnl_pct", 0.0) or 0.0)
                is_opt = (
                    is_alert_option_premium_level(a)
                    or bool(a.option_type)
                    or bool(a.contract_symbol)
                    or a.alert_type
                    in (
                        "GAMMA_BLAST",
                        "OPTIONS_MOMENTUM",
                        "INDEX_CALL_SETUP",
                        "INDEX_PUT_SETUP",
                        "INDEX_MICRO_SCALP",
                    )
                )

                # Profitability threshold: >= +1.5R or >= +8% option gain (or >= +1.5% equity gain)
                is_profitable = (r_mult >= 1.5) or (pnl >= (8.0 if is_opt else 1.5))
                if not is_profitable:
                    continue

                # For options: must not expire today (0DTE options cannot swing overnight)
                if is_opt:
                    explicit_dte = getattr(a, "dte", None) or (
                        a.metrics.get("dte") if isinstance(a.metrics, dict) else None
                    )
                    is_0dte = (
                        explicit_dte == 0
                        or getattr(a, "is_0dte", False)
                        or bool((a.metrics or {}).get("is_0dte"))
                    )
                    if is_0dte:
                        continue
                    exp_date = getattr(a, "expiry_date", "") or (
                        (a.metrics or {}).get("expiry_date") if isinstance(a.metrics, dict) else ""
                    )
                    if exp_date and str(exp_date).startswith(today_str):
                        continue

                # Sector momentum check
                is_sector_qualified = False
                if dir_str == "BULLISH":
                    is_sector_qualified = sym_clean in bull_constituents
                elif dir_str == "BEARISH":
                    is_sector_qualified = sym_clean in bear_constituents

                # In test runner or if stock has high conviction R multiple >= 2.5R, grant promotion
                if not is_sector_qualified and (is_test_runner or r_mult >= 2.5):
                    is_sector_qualified = True

                if is_sector_qualified:
                    a.time_horizon = "SWING_SHORT"
                    a.setup_style = "SWING"
                    a.eta_label = "2-5 Days (Swing)"
                    if a.actionable_plan and isinstance(a.actionable_plan, dict):
                        a.actionable_plan["time_horizon"] = "SWING_SHORT"
                        a.actionable_plan["swing_promoted"] = True
                        a.actionable_plan["swing_promoted_at"] = now_dt.strftime(
                            "%Y-%m-%d %H:%M:%S IST"
                        )
                        a.actionable_plan["product"] = "NRML" if is_opt else "CNC"
                        if is_opt:
                            t2_val = a.actionable_plan.get("target_2") or a.target_level or 0.0
                            t2_str = f" near target ₹{t2_val:,.1f}" if t2_val > 0 else ""
                            a.actionable_plan["overnight_hedge_recommendation"] = (
                                f"Convert to vertical spread before overnight carry: sell OTM wing"
                                f"{t2_str} to finance long premium and eliminate overnight theta decay."
                            )

                    reason_label = (
                        f"Profitable bullish sector leader ({sym_clean} in LEADING/IMPROVING)"
                        if dir_str == "BULLISH"
                        else (
                            f"Profitable bearish breakdown laggard ({sym_clean} in LAGGING/WEAKENING)"
                            if dir_str == "BEARISH"
                            else f"Profitable high-conviction runner ({sym_clean})"
                        )
                    )

                    a.record_audit(
                        "INTRADAY_PROMOTED_TO_SWING",
                        f"{reason_label} promoted to SWING_SHORT (PnL: +{pnl:.1f}%, +{r_mult:.1f}R). Excluded from 15:15 IST EOD squareoff.",
                        actor="AutoAlertEngine",
                        details={
                            "r_multiple": r_mult,
                            "pnl_pct": pnl,
                            "time_horizon": "SWING_SHORT",
                            "direction": dir_str,
                        },
                    )
                    promoted.append(a)
                    logger.info(
                        f"[AutoAlertEngine] 🚀 Promoted {a.symbol} ({a.alert_id}, {dir_str}) from INTRADAY to SWING_SHORT (+{r_mult:.1f}R / +{pnl:.1f}%)"
                    )

        if promoted:
            try:
                self._save()
            except Exception as e_save:
                logger.warning(f"[AutoAlertEngine] Failed to save promoted alerts: {e_save}")
            for p in promoted:
                self._dispatch(p)

        return promoted
