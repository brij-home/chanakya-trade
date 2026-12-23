"""
engine/pipeline/engine_parts/pre_dispatch_gates.py — Pre-dispatch revalidation and ExecutionGateReport ingestion.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EnginePreDispatchGatesMixin:
    def revalidate_pre_dispatch(
        self,
        alert: AutoAlert,
        current_quote: Optional[dict[str, Any]] = None,
        *,
        require_quote: bool = False,
    ) -> tuple[bool, str]:
        """
        Revalidates alert conditions right before worker/channel dispatch:
        1. Creation Age SLA (LIVE non-milestone initial entries): reject stale SCALP (>75s) or
           intraday momentum (>150s) setups delayed by scan/rate-limit queues.
        2. Quote freshness SLA: In production (is_live / environment == 'LIVE'), quote must be
           non-future and <= 15.0s old.
        3. Entry Integrity & SL Collapse Check: Bought option LTP/Ask must not have already hit SL
           or collapsed >55% of initial SL risk below entry trigger before dispatch.
        4. Anti-FOMO No-Chase Boundary:
           - Long-premium bought options (CE and PE): option LTP/Ask must not exceed no_chase_boundary.
           - Underlying spot/equity direction: BULLISH <= upper cap, BEARISH >= lower cap.
        """
        is_live_prod = (
            getattr(alert, "is_live", False) and getattr(alert, "environment", "") == "LIVE"
        )
        is_milestone = bool(
            getattr(alert, "achieved_milestones", None)
            or getattr(alert, "is_invalidated", False)
            or getattr(alert, "is_update", False)
            or (getattr(alert, "update_number", 0) or 0) > 0
            or str(getattr(alert, "stage", "") or "").upper()
            in (
                "INVALIDATED",
                "EXPIRED",
                "CANCELLED",
                "DISQUALIFIED",
                "SETUP_DISQUALIFIED",
                "TIME_STOP_EXIT",
                "TIME_STOP_SCRATCH",
                "RUNNER_EXIT",
                "PROFIT_SECURED",
                "BREAKEVEN_EXIT",
                "DE_RISK_0_5R",
                "BREAKEVEN_LOCKED",
                "T0_5_ACHIEVED",
                "T1_ACHIEVED",
                "T2_ACHIEVED",
                "T3_ACHIEVED",
                "TARGET_ACHIEVED",
                "COMPLETED",
            )
        )
        if is_live_prod and not is_milestone:
            created_epoch = float(getattr(alert, "created_epoch", 0.0) or 0.0)
            if created_epoch <= 0.0:
                created_str = (
                    str(getattr(alert, "created_at", "") or "").replace(" IST", "").strip()[:19]
                )
                if created_str:
                    for _fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
                        try:
                            created_epoch = (
                                aae_facade()
                                .datetime.strptime(created_str, _fmt)
                                .replace(tzinfo=IST)
                                .timestamp()
                            )
                            break
                        except ValueError:
                            continue
            if created_epoch > 0.0:
                sig_age_s = aae_facade().datetime.now(IST).timestamp() - created_epoch
                horizon_u = str(getattr(alert, "time_horizon", "") or "").upper()
                atype_u = str(getattr(alert, "alert_type", "") or "").upper()
                max_age_s: Optional[float] = None
                if horizon_u == "SCALP" or atype_u in (
                    "INDEX_MICRO_SCALP",
                    "MTF_OTE_STOCH_SCALP",
                    "FNO_STOCK_MICRO_SCALP",
                ):
                    max_age_s = 75.0
                elif atype_u in (
                    "OPTIONS_MOMENTUM",
                    "GAMMA_BLAST",
                    "OPENING_DRIVE_IGNITION",
                    "INDEX_CALL_SETUP",
                    "INDEX_PUT_SETUP",
                ):
                    max_age_s = 150.0
                if max_age_s is not None and sig_age_s > max_age_s:
                    return (
                        False,
                        f"Stale {atype_u or horizon_u} signal aged {sig_age_s:.0f}s exceeds {max_age_s:.0f}s pre-dispatch SLA",
                    )

        if current_quote is None:
            if require_quote:
                return False, "Current quote unavailable for pre-dispatch revalidation"
            return True, "No current quote provided for revalidation"

        from engine.scan_scheduler import select_fresh_quote_timestamp

        q_time = select_fresh_quote_timestamp(current_quote)
        if isinstance(q_time, str) and not q_time.strip():
            q_time = None
        is_live_prod = (
            getattr(alert, "is_live", False) and getattr(alert, "environment", "") == "LIVE"
        )

        if is_live_prod:
            if q_time is None and require_quote:
                return False, "Missing quote timestamp for live pre-dispatch revalidation"
            if q_time is not None:
                parsed_ts: Optional[float] = None
                if isinstance(q_time, (int, float)):
                    parsed_ts = float(q_time)
                elif isinstance(q_time, str):
                    try:
                        parsed_ts = float(q_time)
                    except ValueError:
                        try:
                            from market.data_events import parse_timestamp

                            dt_q = parse_timestamp(q_time, require_tz=True)
                            if dt_q is not None:
                                parsed_ts = dt_q.timestamp()
                        except (TypeError, ValueError) as exc_parse:
                            logger.debug(
                                f"[AutoAlertEngine] ISO quote timestamp parse skipped for {q_time!r}: {exc_parse}"
                            )
                            parsed_ts = None
                if parsed_ts is None:
                    return False, "Unparseable quote timestamp for live revalidation"
                age = aae_facade().time.time() - parsed_ts
                if age < -2.0:
                    return False, f"Future-dated quote timestamp rejected (age={age:.1f}s)"
                if age > 15.0:
                    return False, f"Quote age {age:.1f}s exceeds 15.0s SLA limit"

        is_bought_option = (
            getattr(alert, "option_type", None) in ("CE", "PE")
            or str(getattr(alert, "instrument_type", "") or "").upper() == "OPTION"
            or str(getattr(alert, "derivative_type", "") or "").upper() == "OPT"
        ) and "WRITE" not in str(getattr(alert, "alert_type", "") or "").upper()

        ask_px = current_quote.get("ask")
        raw_ltp = current_quote.get("ltp") or current_quote.get("last_price") or 0.0
        try:
            current_ltp = float(raw_ltp or 0.0)
        except (TypeError, ValueError):
            return False, "Unparseable current LTP during pre-dispatch revalidation"
        if is_bought_option and ask_px is not None:
            try:
                ask_val = float(ask_px)
                if ask_val > 0:
                    current_ltp = ask_val
            except (TypeError, ValueError):
                logger.debug(f"[AutoAlertEngine] Non-numeric ask price {ask_px!r} skipped")

        if current_ltp > 0:
            if is_bought_option and not is_milestone:
                sl_px = float(getattr(alert, "stop_loss", 0.0) or 0.0)
                trig_px = float(
                    getattr(alert, "initial_entry_premium", 0.0)
                    or getattr(alert, "trigger_level", 0.0)
                    or 0.0
                )
                if sl_px > 0 and current_ltp <= sl_px:
                    return (
                        False,
                        f"Option premium {current_ltp:.2f} already breached stop-loss {sl_px:.2f} before dispatch",
                    )
                if (
                    sl_px > 0
                    and trig_px > sl_px
                    and str(getattr(alert, "stage", "") or "").upper()
                    in ("IGNITED", "ACTIVE", "TRIGGERED")
                ):
                    collapse_floor = trig_px - 0.40 * (trig_px - sl_px)
                    if current_ltp < collapse_floor:
                        return (
                            False,
                            f"Option premium {current_ltp:.2f} collapsed below entry integrity floor {collapse_floor:.2f} (trigger {trig_px:.2f}, SL {sl_px:.2f})",
                        )

            spot_live = 0.0
            try:
                spot_live = float(
                    current_quote.get("underlying_spot") or current_quote.get("spot") or 0.0
                )
            except (TypeError, ValueError):
                spot_live = 0.0
            if spot_live > 0 and not is_milestone:
                spot_sl = float(
                    getattr(alert, "structural_spot_sl", 0.0)
                    or getattr(alert, "underlying_sl", 0.0)
                    or 0.0
                )
                dir_u = str(getattr(alert, "direction", "") or "").upper()
                opt_u = str(getattr(alert, "option_type", "") or "").upper()
                is_pe_dir = opt_u == "PE" or dir_u in ("BEARISH", "SELL", "BUY_PUT")
                is_ce_dir = opt_u == "CE" or dir_u in ("BULLISH", "BUY", "BUY_CALL")
                if spot_sl > 0:
                    if is_pe_dir and spot_live >= spot_sl:
                        return (
                            False,
                            f"Underlying spot {spot_live:.1f} already breached PE spot SL {spot_sl:.1f} before dispatch",
                        )
                    if is_ce_dir and spot_live <= spot_sl:
                        return (
                            False,
                            f"Underlying spot {spot_live:.1f} already breached CE spot SL {spot_sl:.1f} before dispatch",
                        )
                if str(getattr(alert, "time_horizon", "") or "").upper() == "SCALP":
                    vw_val = float((getattr(alert, "metrics", {}) or {}).get("vwap") or 0.0)
                    if vw_val > 0:
                        if is_pe_dir and spot_live > vw_val * 1.0005:
                            return (
                                False,
                                f"Underlying spot {spot_live:.1f} flipped above VWAP {vw_val:.1f} before SCALP PE dispatch",
                            )
                        if is_ce_dir and spot_live < vw_val * 0.9995:
                            return (
                                False,
                                f"Underlying spot {spot_live:.1f} flipped below VWAP {vw_val:.1f} before SCALP CE dispatch",
                            )

            act_plan = getattr(alert, "actionable_plan", {}) or {}
            no_chase = act_plan.get("no_chase_boundary")
            if no_chase is None:
                no_chase = getattr(alert, "no_chase_boundary", None)

            if no_chase is not None:
                try:
                    no_chase_val = float(str(no_chase).replace("₹", "").replace(",", "").strip())
                except (TypeError, ValueError):
                    return False, f"Unparseable no-chase boundary {no_chase!r}"

                direction = getattr(alert, "direction", "BULLISH").upper()
                if is_bought_option:
                    # Bought CE and bought PE are both long-premium contracts: upper bound on entry ask/LTP.
                    if current_ltp > no_chase_val:
                        return (
                            False,
                            f"Option premium {current_ltp} breached buy-side no-chase ceiling {no_chase_val}",
                        )
                elif direction in ("BULLISH", "BUY", "BUY_CALL") and current_ltp > no_chase_val:
                    return (
                        False,
                        f"Price {current_ltp} breached no-chase upper boundary {no_chase_val}",
                    )
                elif direction in ("BEARISH", "SELL", "BUY_PUT") and current_ltp < no_chase_val:
                    return (
                        False,
                        f"Price {current_ltp} breached no-chase lower boundary {no_chase_val}",
                    )

        return True, "Revalidation passed"

    def ingest_execution_gate_report(self, report: Any) -> Optional[AutoAlert]:
        """

        Ingests an ExecutionGateReport into the canonical AutoAlertEngine pipeline.

        Guarantees:

          1. Deterministic alert ID generated via generate_alert_id()

          2. In-memory circular buffer & persistence in auto_alerts.json

          3. Real-time Server-Sent Events (SSE) broadcast to React UI

          4. Single-source Telegram evaluation through _dispatch()

        """

        from engine.alert_identity import canonical_alert_symbol, generate_alert_id

        if isinstance(report, dict):
            raw_sym = str(report.get("symbol") or "").strip()

            exec_status = str(report.get("execution_status") or "READY").strip().upper()

            tact_score = float(report.get("tactical_score") or 75.0)

            strat_score = float(report.get("strategic_score") or 75.0)

            entry_val = float(report.get("entry_price") or report.get("ltp") or 0.0)

            sl_val = float(report.get("stop_loss") or 0.0)

            t1_val = float(report.get("target_1") or 0.0)

            t2_val = float(report.get("target_2") or 0.0)

            trade_bias = str(report.get("trade_bias") or "LONG").strip().upper()

            setup_title = str(report.get("setup_title") or "Execution Setup").strip()

            action_summary = str(report.get("action_summary") or "").strip()

            expected_timeline = str(report.get("expected_timeline") or "SWING_SHORT").strip()

            profit_booking_plan = str(
                report.get("profit_booking_plan") or "Scale 50% at Target 1, trail SL to breakeven"
            ).strip()

            _raw_rr = report.get("risk_reward_ratio")
            if _raw_rr not in (None, "") and float(_raw_rr) > 0:
                rr_val = float(_raw_rr)
            elif entry_val > 0 and sl_val > 0 and t1_val > 0 and abs(entry_val - sl_val) > 1e-6:
                rr_val = abs(t1_val - entry_val) / abs(entry_val - sl_val)
            else:
                rr_val = 0.0

            sector = str(report.get("sector") or "").strip()

            catalysts = list(report.get("catalysts") or [])

            squeeze_fired = bool(report.get("squeeze_fired", False))

            _raw_rv = report.get("rvol")
            rvol = float(_raw_rv) if _raw_rv not in (None, "") else None

            exch = str(report.get("exchange") or "NSE").strip().upper()

            ltp_val = float(report.get("ltp") or entry_val or 0.0)

        else:
            raw_sym = str(getattr(report, "symbol", "") or "").strip()

            exec_status = (
                str(getattr(report, "execution_status", "READY") or "READY").strip().upper()
            )

            tact_score = float(getattr(report, "tactical_score", 75.0) or 75.0)

            strat_score = float(getattr(report, "strategic_score", 75.0) or 75.0)

            entry_val = float(
                getattr(report, "entry_price", 0.0) or getattr(report, "ltp", 0.0) or 0.0
            )

            sl_val = float(getattr(report, "stop_loss", 0.0) or 0.0)

            t1_val = float(getattr(report, "target_1", 0.0) or 0.0)

            t2_val = float(getattr(report, "target_2", 0.0) or 0.0)

            trade_bias = str(getattr(report, "trade_bias", "LONG") or "LONG").strip().upper()

            setup_title = str(
                getattr(report, "setup_title", "Execution Setup") or "Execution Setup"
            ).strip()

            action_summary = str(getattr(report, "action_summary", "") or "").strip()

            expected_timeline = str(
                getattr(report, "expected_timeline", "SWING_SHORT") or "SWING_SHORT"
            ).strip()

            profit_booking_plan = str(
                getattr(
                    report, "profit_booking_plan", "Scale 50% at Target 1, trail SL to breakeven"
                )
                or "Scale 50% at Target 1, trail SL to breakeven"
            ).strip()

            _raw_rr_obj = getattr(report, "risk_reward_ratio", None)
            if _raw_rr_obj not in (None, "") and float(_raw_rr_obj) > 0:
                rr_val = float(_raw_rr_obj)
            elif entry_val > 0 and sl_val > 0 and t1_val > 0 and abs(entry_val - sl_val) > 1e-6:
                rr_val = abs(t1_val - entry_val) / abs(entry_val - sl_val)
            else:
                rr_val = 0.0

            sector = str(getattr(report, "sector", "") or "").strip()

            catalysts = list(getattr(report, "catalysts", []) or [])

            squeeze_fired = bool(getattr(report, "squeeze_fired", False))

            _raw_rv_obj = getattr(report, "rvol", None)
            rvol = float(_raw_rv_obj) if _raw_rv_obj not in (None, "") else None

            exch = str(getattr(report, "exchange", "NSE") or "NSE").strip().upper()

            ltp_val = float(getattr(report, "ltp", entry_val) or entry_val or 0.0)

        sym = canonical_alert_symbol(raw_sym)

        if not sym:
            return None

        aid = generate_alert_id(sym, "EXECUTION_READY", variant=exec_status.lower())

        now_ist = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        conf = int(round(max(tact_score, strat_score)))

        plan = {
            "entry_range": f"₹{entry_val:,.2f}",
            "entry_price": entry_val,
            "stop_loss": sl_val,
            "target_1": t1_val,
            "target_2": t2_val,
            "risk_reward": f"1:{rr_val:.1f}",
            "expected_timeline": expected_timeline,
            "profit_booking_plan": profit_booking_plan,
        }

        alert = aae_facade().AutoAlert(
            alert_id=aid,
            symbol=sym,
            exchange=exch,
            alert_type="EXECUTION_READY",
            stage="IGNITED" if exec_status == "READY" else "EARLY_WARNING",
            direction="BULLISH" if trade_bias in ("LONG", "BULLISH", "BUY") else "BEARISH",
            headline=f"🎯 {sym} {setup_title} ({exec_status})",
            summary=action_summary
            or f"Two-tier execution candidate: tactical score {tact_score:.0f}, strategic score {strat_score:.0f}",
            ltp=ltp_val,
            trigger_level=entry_val,
            target_level=t1_val or (entry_val * 1.05),
            stop_loss=sl_val or (entry_val * 0.98),
            confidence=conf,
            created_at=now_ist,
            segment="EQUITY",
            time_horizon=expected_timeline,
            actionable_plan=plan,
            metrics={
                "tactical_score": tact_score,
                "strategic_score": strat_score,
                "sector": sector,
                "catalysts": catalysts,
                "squeeze_fired": squeeze_fired,
                "rvol": rvol,
            },
        )

        alert.record_audit(
            event_type="INGESTED",
            message=f"Ingested from Execution Gate with status {exec_status} (tactical: {tact_score:.0f}, strategic: {strat_score:.0f})",
            actor="EXECUTION_GATE",
            details={
                "tactical_score": tact_score,
                "strategic_score": strat_score,
                "risk_reward": rr_val,
            },
        )

        self.record_alert(alert)

        with self._lock:
            existing = self._get_alert_by_id_unlocked(aid)

            return existing or alert
