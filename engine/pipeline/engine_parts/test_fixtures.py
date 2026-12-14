"""
engine/pipeline/engine_parts/test_fixtures.py — Synthetic test alert helpers.
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import TYPE_CHECKING

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineTestFixturesMixin:
    def create_test_in_flight_warning_alert(
        self,
        warning_type: str = "DANGER_ZONE",  # "DANGER_ZONE" | "THETA_STAGNATION"
        symbol: str = "RELIANCE",
    ) -> AutoAlert:
        """

        Generates a simulated test In-Flight Decay / Danger Zone Warning alert clearly tagged as [TEST].

        Verifies notifications, toasts, and UI cards for proactive risk coaching.

        """

        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        alert_id = f"test-decay-{uuid.uuid4().hex[:6]}"

        w_type = warning_type.upper()

        if "VWAP" in w_type:
            stage = "IN_FLIGHT_WARNING"

            headline = (
                f"🌊 [TEST] IN-FLIGHT WARNING: {symbol} (VWAP -1.0σ Institutional Band Breakdown)"
            )

            decision = "SCRATCH_OR_TIGHTEN_TO_VWAP"

            summary = (
                "Price ₹2,810.00 crossed below intraday VWAP -1.0σ band (₹2,822.00, VWAP ₹2,835.00, -0.9%). "
                "Institutional order flow distribution confirmed before nominal Stop-Loss (₹2,800.00) is hit. "
                "DECISION: SCRATCH POSITION AT MARKET OR TIGHTEN STOP TO VWAP LOWER BAND (₹2,822.00)."
            )

            ltp = 2810.0

            trigger_level = 2840.0

            stop_loss = 2800.0

            target_level = 2920.0

            pnl_pct = -1.1

        elif "CLIFF" in w_type or ("0DTE" in w_type and "AFTERNOON" in w_type):
            stage = "IN_FLIGHT_WARNING"

            headline = f"⏳ [TEST] IN-FLIGHT WARNING: {symbol} (0DTE Theta Cliff: 9m No Progress)"

            decision = "EXIT_0DTE_OPTION_IMMEDIATELY"

            summary = (
                "0DTE option position active for 9m post-13:30 IST with zero momentum (P&L: -5.5%). "
                "Rapid afternoon pin-risk & gamma collapse underway. "
                "DECISION: EXIT 0DTE OPTION IMMEDIATELY TO AVOID PIN-RISK PREMIUM EVAPORATION."
            )

            ltp = 38.0

            trigger_level = 42.0

            stop_loss = 25.0

            target_level = 65.0

            pnl_pct = -5.5

        elif "SCRATCH" in w_type or "BAILOUT" in w_type:
            stage = "IN_FLIGHT_WARNING"

            headline = (
                f"⚡ [TEST] [THETA SCRATCH BAILOUT] {symbol}: Post-13:30 Stagnation Scratch (16m)"
            )

            decision = "THETA_STAGNATION_SCRATCH"

            summary = (
                "0DTE afternoon theta cliff: Position active for 16m post-13:30 IST with spot stagnant (±0.15%) without reaching T1. "
                "DECISION: THETA_STAGNATION_SCRATCH. Scratch trade immediately at -6.5% (-5% to -10%) to prevent terminal pin-risk premium evaporation."
            )

            ltp = 37.0

            trigger_level = 42.0

            stop_loss = 25.0

            target_level = 65.0

            pnl_pct = -6.5

        elif "THETA" in w_type:
            stage = "IN_FLIGHT_WARNING"

            headline = f"⏳ [TEST] IN-FLIGHT WARNING: {symbol} (Theta Stagnation: 18m No Progress)"

            decision = "EXIT_STAGNANT_OPTION"

            summary = (
                f"Option position {symbol} 2900 CE active for 18m without upside momentum (P&L: -4.2%). "
                f"Accelerating theta decay threatens capital. "
                f"DECISION: SCRATCH / EXIT AT MARKET BEFORE THETA EROSION REACHES STOP-LOSS."
            )

            ltp = 48.0

            trigger_level = 50.0

            stop_loss = 35.0

            target_level = 75.0

            pnl_pct = -4.2

        else:  # DANGER_ZONE
            stage = "IN_FLIGHT_WARNING"

            headline = f"⚠️ [TEST] IN-FLIGHT WARNING: {symbol} (Danger Zone: 75% Risk Consumed)"

            decision = "SCRATCH_OR_TIGHTEN_STOP"

            summary = (
                "LTP ₹2,830.00 is within 0.4% of Stop-Loss (₹2,820.00). "
                "75% of risk budget is eroded (P&L: -1.0%). "
                "DECISION: SCRATCH POSITION AT MARKET OR TIGHTEN STOP TO PREVENT FULL CAPITAL LOSS."
            )

            ltp = 2830.0

            trigger_level = 2860.0

            stop_loss = 2820.0

            target_level = 3050.0

            pnl_pct = -1.0

        alert = aae_facade().AutoAlert(
            alert_id=alert_id,
            alert_type="SQUEEZE_BREAKOUT",
            stage=stage,
            symbol=symbol,
            exchange="NSE",
            direction="BULLISH",
            headline=headline,
            summary=summary,
            ltp=ltp,
            trigger_level=trigger_level,
            target_level=target_level,
            stop_loss=stop_loss,
            confidence=88,
            created_at=now_iso,
            is_live=False,
            environment="TEST",
            is_invalidated=False,
            is_archived=False,
            trailing_decision=decision,
            trailing_stop=stop_loss,
            pnl_pct=pnl_pct,
            in_flight_warning_sent=True,
            in_flight_warning_reason=summary,
            in_flight_warning_at=now_iso,
            theta_scratch_recommended=(decision == "THETA_STAGNATION_SCRATCH"),
            stagnation_bailout_reason=summary if (decision == "THETA_STAGNATION_SCRATCH") else None,
        )

        with self._lock:
            self._alerts.insert(0, alert)

            if len(self._alerts) > self._max_buffer:
                self._alerts.pop()

            self._save()

        self._dispatch(alert)

        return alert

    def create_test_target_alert(
        self,
        milestone: str = "T1",  # "T1" | "FINAL" | "TRAIL"
        should_trail: bool = True,
        symbol: str = "RELIANCE",
    ) -> AutoAlert:
        """

        Generates a simulated test Target Achieved or Trailing Stop alert clearly tagged as [TEST].

        Verifies notifications, toasts, and UI cards for target progression and trailing guidance.

        """

        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        alert_id = f"test-target-{uuid.uuid4().hex[:6]}"

        if milestone.upper() == "T1":
            stage = "T1_ACHIEVED"

            headline = f"🎯 [TEST] TARGET 1 ACHIEVED: {symbol} (₹2,920.00, +2.0R)"

            decision = "BOOK_50_TRAIL_BREAKEVEN"

            trail_sl = 2865.0

            locked_pts = 5.0

            locked_pct = 0.2

            rationale = (
                f"Target 1 reached at ₹2,920.00 (+2.1%, +2.0R). "
                f"DECISION: BOOK 50% PARTIAL PROFIT NOW & TRAIL STOP-LOSS TO BREAKEVEN (₹{trail_sl:,.2f}). "
                f"Trade is now 100% risk-free. Hold remaining 50% runner for Target 2."
            )

            achieved = ["T1_ACHIEVED"]

        elif milestone.upper() == "TRAIL":
            stage = "TRAILING_UPDATE"

            trail_sl = 2950.0

            headline = f"📈 [TEST] TRAILING STOP UPDATED: {symbol} → ₹{trail_sl:,.2f}"

            decision = "TRAIL_DYNAMIC_ATR"

            locked_pts = 90.0

            locked_pct = 3.1

            rationale = (
                f"Price expanded to ₹2,990.00 (+4.5%, +3.8R). "
                f"DECISION: RATCHET TRAILING STOP HIGHER to ₹{trail_sl:,.2f} (Chandelier ATR Trail). "
                f"Guaranteed locked profit increased to +₹{locked_pts:,.2f}/sh (+{locked_pct:.1f}%)."
            )

            achieved = ["T1_ACHIEVED"]

        else:  # FINAL
            stage = "TARGET_ACHIEVED"

            headline = f"🏁 [TEST] FINAL TARGET ACHIEVED: {symbol} (₹3,050.00, +6.6%)"

            if should_trail:
                decision = "TRAIL_DYNAMIC_ATR"

                trail_sl = 2980.0

                locked_pts = 120.0

                locked_pct = 4.2

                rationale = (
                    f"Primary target reached with runaway volume (+2.4x). "
                    f"DECISION: TRAIL STOP-LOSS TO ₹{trail_sl:,.2f} (Chandelier ATR Trail). "
                    f"DO NOT FULLY EXIT RUNNER — Let runners ride!"
                )

            else:
                decision = "BOOK_FULL_PROFIT_NO_TRAIL"

                trail_sl = 3050.0

                locked_pts = 190.0

                locked_pct = 6.6

                rationale = (
                    "Final target reached at major resistance. "
                    "DECISION: FULL PROFIT BOOKING RECOMMENDED. Close all positions at market. "
                    "DO NOT TRAIL FURTHER — high probability of mean-reversion exhaustion."
                )

            achieved = ["T1_ACHIEVED", "TARGET_ACHIEVED"]

        is_archived_final = stage == "TARGET_ACHIEVED" and not should_trail

        alert = aae_facade().AutoAlert(
            alert_id=alert_id,
            alert_type="SQUEEZE_BREAKOUT",
            stage=stage,
            symbol=symbol,
            exchange="NSE",
            direction="BULLISH",
            headline=headline,
            summary=rationale,
            ltp=2945.0
            if milestone.upper() == "T1"
            else (2990.0 if milestone.upper() == "TRAIL" else 3050.0),
            trigger_level=2860.0,
            target_level=3050.0,
            stop_loss=2820.0,
            confidence=92,
            created_at=now_iso,
            is_live=False,
            environment="TEST",
            is_invalidated=False,
            is_archived=is_archived_final,
            archived_at=now_iso if is_archived_final else None,
            archive_reason="Final target achieved (Full exit)" if is_archived_final else None,
            achieved_milestones=achieved,
            target_status=stage if stage in ("T1_ACHIEVED", "TARGET_ACHIEVED") else "T1_ACHIEVED",
            should_trail=should_trail if milestone.upper() != "T1" else True,
            trailing_decision=decision,
            trailing_stop=trail_sl,
            trailing_rationale=rationale,
            locked_profit_pts=locked_pts,
            locked_profit_pct=locked_pct,
            metrics={"is_test": True, "rvol": 2.4, "vol_oi_ratio": 2.2},
            actionable_plan={
                "action": decision,
                "recommended_stop": trail_sl,
                "target_1": 2940.0,
                "target_2": 3050.0,
                "final_target": 3050.0,
            },
        )

        with self._lock:
            self._alerts.insert(0, alert)

            if len(self._alerts) > self._max_buffer:
                self._alerts.pop()

            is_test_env = bool(
                os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            )
            if is_test_env:
                self._save()

        self._dispatch(alert)

        return alert

    def create_test_alert(
        self,
        alert_type: str = "GAMMA_BLAST",
        stage: str = "EARLY_WARNING",
        symbol: str = "RELIANCE",
        is_invalidation: bool = False,
    ) -> AutoAlert:
        """

        Generates an explicit TEST alert to verify notifications, Toasts, and SSE streams.

        Always clearly tagged as [TEST] so it can never be mistaken for real live market action.

        """

        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        alert_id = f"test-alert-{uuid.uuid4().hex[:6]}"

        if is_invalidation:
            alert = aae_facade().AutoAlert(
                alert_id=alert_id,
                alert_type=alert_type,
                stage="INVALIDATED",
                symbol=symbol,
                exchange="NSE",
                direction="BULLISH",
                headline=f"⚠️ [TEST] VIEW INVALIDATED: {symbol} {alert_type.replace('_', ' ')}",
                summary=(
                    "Stop-loss level breached at ₹2,840.00 (LTP ₹2,835.00). "
                    "Squeeze breakout thesis is no longer valid. Close active positions."
                ),
                ltp=2835.0,
                trigger_level=2880.0,
                target_level=3020.0,
                stop_loss=2840.0,
                confidence=90,
                created_at=now_iso,
                is_live=False,
                environment="TEST",
                is_invalidated=True,
                is_archived=True,
                archived_at=now_iso,
                archive_reason="Stop-loss level breached at ₹2,840.00 (LTP ₹2,835.00). Trade setup invalidated.",
                invalidation_reason=(
                    "Stop-loss level breached at ₹2,840.00 (LTP ₹2,835.00). "
                    "Trade setup invalidated."
                ),
                invalidated_at=now_iso,
                metrics={"is_test": True, "test_mode": "invalidation_simulation"},
            )

        else:
            is_opt = alert_type == "GAMMA_BLAST"

            if symbol in ("NIFTY", "BANKNIFTY"):
                strike_val = 24500.0 if symbol == "NIFTY" else 51500.0
                spot_val = 24450.0 if symbol == "NIFTY" else 51400.0
            elif symbol == "RELIANCE":
                strike_val = 1300.0
                spot_val = 1280.0
            else:
                strike_val = 1000.0
                spot_val = 980.0

            if is_opt:
                now_dt = aae_facade().datetime.now(IST)
                try:
                    from market.instruments import _calc_monthly_expiry_date

                    exp_d = _calc_monthly_expiry_date(
                        "NSE", symbol, now_dt.year, now_dt.month, is_option=True
                    )
                    if now_dt.date() > exp_d:
                        next_mo = now_dt.month + 1 if now_dt.month < 12 else 1
                        next_yr = now_dt.year if now_dt.month < 12 else now_dt.year + 1
                        exp_d = _calc_monthly_expiry_date(
                            "NSE", symbol, next_yr, next_mo, is_option=True
                        )
                    yr_short = exp_d.strftime("%y")
                    mo_str = exp_d.strftime("%b").upper()
                    exp_date_val = exp_d.strftime("%Y-%m-%d")
                    contract_sym = (
                        f"NSE:{symbol}{yr_short}{mo_str}{aae_facade().format_strike(strike_val)}CE"
                    )
                except Exception:
                    yr_short = now_dt.strftime("%y")
                    mo_str = now_dt.strftime("%b").upper()
                    exp_date_val = now_dt.strftime("%Y-%m-%d")
                    contract_sym = (
                        f"NSE:{symbol}{yr_short}{mo_str}{aae_facade().format_strike(strike_val)}CE"
                    )
            else:
                contract_sym = None
                exp_date_val = None

            exp_type_val = "MONTHLY" if is_opt else None

            prem_val = 145.0 if is_opt else (spot_val if spot_val else 2860.0)

            alert = aae_facade().AutoAlert(
                alert_id=alert_id,
                alert_type=alert_type,
                stage=stage,
                symbol=symbol,
                exchange="NFO" if is_opt else "NSE",
                direction="BULLISH",
                headline=f"🧪 [TEST] ⚡ {alert_type.replace('_', ' ')} {stage.replace('_', ' ')}: {symbol}",
                summary=(
                    "Call writers shedding 14.5% OI with 2.4x turnover holding intraday VWAP. "
                    "Coiling for momentum expansion."
                ),
                ltp=prem_val,
                trigger_level=strike_val if is_opt else (spot_val if spot_val else 2880.0),
                target_level=320.0
                if is_opt
                else (round(spot_val * 1.05, 1) if spot_val else 3050.0),
                stop_loss=95.0 if is_opt else (round(spot_val * 0.98, 1) if spot_val else 2820.0),
                strike=strike_val if is_opt else None,
                option_type="CE" if is_opt else None,
                contract_symbol=contract_sym,
                expiry_date=exp_date_val,
                expiry_type=exp_type_val,
                underlying_spot=spot_val if is_opt else None,
                option_premium=prem_val if is_opt else None,
                confidence=88,
                created_at=now_iso,
                is_live=False,
                environment="TEST",
                is_invalidated=False,
                is_archived=False,
                metrics={"is_test": True, "vol_oi_ratio": 2.4, "oi_change_pct": -14.5, "rvol": 1.8},
                actionable_plan={
                    "action": "BUY" if is_opt else "TEST_ONLY",
                    "instrument": contract_sym or symbol,
                    "strike": strike_val if is_opt else None,
                    "option_type": "CE" if is_opt else None,
                    "expiry_date": exp_date_val,
                    "expiry_type": exp_type_val,
                    "recommended_entry": f"₹{prem_val:.1f} (Option Premium)"
                    if is_opt
                    else "Market",
                    "target": "₹320.0 (+120%)" if is_opt else "₹3050.0",
                    "stop_loss": "₹95.0 (-35%)" if is_opt else "₹2820.0",
                    "note": "SIMULATED TEST ALERT - DO NOT PLACE REAL ORDER",
                },
            )

        with self._lock:
            self._alerts.insert(0, alert)

            if len(self._alerts) > self._max_buffer:
                self._alerts.pop()

            is_test_env = bool(
                os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            )
            if is_test_env:
                self._save()

        self._dispatch(alert)

        return alert
