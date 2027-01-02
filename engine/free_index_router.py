"""
engine/free_index_router.py
───────────────────────────
Dedicated router for the "Nifty BankNifty Free Signals" Telegram channel (Chat ID: -1004298387260).

Architecture & Invariants:
1. Strict Boundary: Only whitelisted Index setups (NIFTY, BANKNIFTY, MIDCPNIFTY, SENSEX)
   route to the Free Channel. Stock F&O, commodities, currency, and crypto are strictly excluded.
2. Full SEBI Compliance: Every message is rendered using bot.free_index_templates,
   incorporating mandatory SEBI derivatives risk disclosure and educational safe harbors.
3. Thread Partitioning: Replies and milestones in the Free Channel thread under the initial call
   specifically in that channel, maintaining clean discussions.
4. Independent Anti-Flood & Pacing: Maintains dedicated cooldown and deduplication state
   so free channel subscribers receive clean, non-spammy alerts without impacting other groups.
5. Zero Shadow Dispatches (Invariant 19): All dispatches are routed through centralized
   _telegram_notify and recorded in the alert's audit_trail.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Optional

from bot.free_index_templates import (
    DEFAULT_FREE_INDEX_CHAT_ID,
    render_free_index_alert,
)

logger = logging.getLogger("engine.free_index_router")


class FreeIndexRouter:
    """
    Dedicated routing controller for the Free Index Signals Telegram channel.
    Manages channel gating, formatting, threading, and rate-limiting.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dispatched_free_setups: set[str] = set()
        self._dispatched_free_milestones: set[str] = set()
        self._dispatch_cooldowns: dict[str, float] = {}
        self._suppress_warn_ts: dict[str, float] = {}
        self.last_skip_reason: str = ""

    def _should_log_suppression(self, key: str, *, cooldown_sec: float = 600.0) -> bool:
        now_m = time.monotonic()
        with self._lock:
            last = self._suppress_warn_ts.get(key)
            if last is not None and (now_m - last) < cooldown_sec:
                return False
            self._suppress_warn_ts[key] = now_m
            return True

    def get_chat_id(self) -> Optional[str]:
        """
        Retrieves the target Telegram chat ID for the Free Index Channel.
        Honors environment variable TELEGRAM_FREE_INDEX_CHAT_ID,
        alert preferences, or default '-1004298387260'.
        """
        env_id = os.environ.get("TELEGRAM_FREE_INDEX_CHAT_ID", "").strip()
        if env_id:
            return env_id
        try:
            from engine.alert_preferences import alert_preferences

            pref_id = alert_preferences.get_free_index_chat_id()
            if pref_id:
                return pref_id
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.free_index_router] Non-fatal exception suppressed: {e_suppressed}"
            )

        # In live production runtime, default to the canonical Free Index Channel ID.
        # In test environments (CHANAKYA_TESTING=1 or pytest running), return None unless explicitly set.
        if os.environ.get("CHANAKYA_TESTING") != "1" and "PYTEST_CURRENT_TEST" not in os.environ:
            return DEFAULT_FREE_INDEX_CHAT_ID
        return None

    def is_enabled(self) -> bool:
        """Checks if Free Index Channel routing is active."""
        env_flag = os.environ.get("TELEGRAM_FREE_INDEX_ENABLED", "").strip().lower()
        if env_flag in ("0", "false", "no"):
            return False
        if env_flag in ("1", "true", "yes"):
            return True
        if os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
            return False
        try:
            from engine.alert_preferences import alert_preferences

            return alert_preferences.is_free_index_enabled()
        except Exception:
            return True

    def is_candidate(self, alert: Any) -> bool:
        """
        Validates if an alert is eligible for the Free Index Channel:
        - Must be an Index call (NIFTY, BANKNIFTY, MIDCPNIFTY, SENSEX).
        - Must NOT be a disallowed index (FINNIFTY, BANKEX, etc.).
        - Must NOT be an equity stock, commodity, currency, or crypto.
        - Must meet minimum confidence threshold.
        """
        if not self.is_enabled():
            return False

        chat_id = self.get_chat_id()
        if not chat_id:
            return False

        # Segment check
        try:
            from engine.alert_preferences import (
                classify_alert_segment,
                is_fno_index_channel_allowed,
            )

            seg = getattr(alert, "segment", None) or classify_alert_segment(alert)
            if seg not in ("FNO_INDEX", "INDEX_FNO", "FNO_INDICES"):
                return False

            symbol = getattr(alert, "symbol", "") or ""
            # Whitelist check: strictly Nifty, BankNifty, Midcp, Sensex
            if not is_fno_index_channel_allowed(symbol):
                return False

            # Confidence threshold check
            conf = getattr(alert, "confidence", 0) or 0
            if conf and conf < 75:
                return False

            # ── Intraday & Scalping Strict Guardrails ──
            # Free Index Channel (t.me/IndiaIndexSignals) is strictly for Intraday & Scalping setups.
            # Multi-session/positional setups and wide stops (>28 pts on Nifty opt, >45 pts on spot)
            # are strictly prohibited to prevent insane unrealistic levels from leaking to subscribers.
            timeframe = getattr(alert, "time_horizon", "") or getattr(alert, "timeframe", "") or ""
            is_pos = getattr(alert, "is_positional", False)
            setup_tp = (
                getattr(alert, "setup_type", "")
                or getattr(alert, "alert_type", "")
                or (getattr(alert, "actionable_plan", {}) or {}).get("action", "")
            )
            if (
                is_pos
                or str(timeframe).upper()
                in (
                    "POSITIONAL",
                    "SWING",
                    "SWING_MID",
                    "SWING_SHORT",
                    "DAILY",
                    "WEEKLY",
                    "MULTIBAGGER",
                )
                or "200EMA" in str(setup_tp).upper()
                or "RUBBER_BAND" in str(setup_tp).upper()
            ):
                logger.debug(
                    f"[FreeIndexRouter] Suppressed positional/swing setup for {symbol}: "
                    f"setup_type={setup_tp}, timeframe={timeframe}"
                )
                return False

            # ── Coordinate Sanctity: Evaluate Stop Loss in Matching Coordinate Frame ──
            # (Quality Gate Invariant: Never mix spot prices with option premiums!)
            plan = getattr(alert, "actionable_plan", {}) or {}
            opt_p = plan.get("option_plan") or {}
            is_opt = bool(
                getattr(alert, "option_type", None)
                or getattr(alert, "contract_symbol", None)
                or opt_p.get("contract_symbol")
                or plan.get("contract")
                or getattr(alert, "alert_type", "")
                in (
                    "INDEX_CALL_SETUP",
                    "INDEX_PUT_SETUP",
                    "OPTIONS_MOMENTUM",
                    "GAMMA_BLAST",
                )
                or "-ce-" in getattr(alert, "alert_id", "").lower()
                or "-pe-" in getattr(alert, "alert_id", "").lower()
            )

            spot_ref = float(
                getattr(alert, "underlying_spot", 0.0) or getattr(alert, "ltp", 0.0) or 0.0
            )

            if is_opt:
                # 1. Option coordinate frame: validate derivative premium risk proportionally.
                #    SPREAD_ONLY vertical spreads carry defined net-debit risk hedged by the short leg,
                #    so evaluate spread max loss rather than gross naked Leg-1 SL distance.
                from engine.options_hedging import resolve_spread_only_plan

                spread_plan = resolve_spread_only_plan(alert)
                prem_e = (
                    opt_p.get("entry_premium")
                    or getattr(alert, "option_premium", None)
                    or (getattr(alert, "trigger_level", None) if is_opt else None)
                )
                prem_sl = (
                    opt_p.get("sl_premium")
                    or opt_p.get("stop_loss")
                    or getattr(alert, "option_stop_loss", None)
                    or getattr(alert, "tactical_sl", None)
                    or (getattr(alert, "stop_loss", None) if is_opt else None)
                )
                if prem_e is not None and (prem_sl is not None or spread_plan is not None):
                    try:
                        p_e = float(str(prem_e).replace("₹", "").replace(",", "").strip())
                        p_sl = (
                            float(str(prem_sl).replace("₹", "").replace(",", "").strip())
                            if prem_sl is not None
                            else 0.0
                        )
                        _is_major_high_prem = symbol in ("BANKNIFTY", "SENSEX", "BANKEX")
                        aid_key = str(getattr(alert, "alert_id", "") or symbol)
                        if spread_plan and spread_plan.get("max_loss_pts", 0.0) > 0 and p_e > 0:
                            spread_risk = float(spread_plan["max_loss_pts"])
                            if _is_major_high_prem:
                                max_spread_sl_pts = max(45.0, round(p_e * 0.35, 1))
                            else:
                                max_spread_sl_pts = max(25.0, min(round(p_e * 0.32, 1), 85.0))
                            if spread_risk > max_spread_sl_pts:
                                msg = (
                                    f"[FreeIndexRouter] Suppressed {aid_key} for {symbol}: "
                                    f"Spread max loss ({spread_risk:.1f} pts) exceeds defined-risk intraday ceiling ({max_spread_sl_pts:.1f} pts)"
                                )
                                if self._should_log_suppression(f"{aid_key}:spread_sl"):
                                    logger.warning(msg)
                                else:
                                    logger.debug(msg)
                                return False
                        elif p_e > 0 and p_sl > 0:
                            # Proportional intraday SL cap for naked single-leg options:
                            # major high-nominal indices (BANKNIFTY, SENSEX, BANKEX) scale at max(35, 30% of premium);
                            # NIFTY/FINNIFTY/MIDCPNIFTY stay capped tightly (<=35 pts).
                            if _is_major_high_prem:
                                max_opt_sl_pts = max(35.0, round(p_e * 0.30, 1))
                            else:
                                max_opt_sl_pts = max(18.0, min(round(p_e * 0.28, 1), 35.0))
                            opt_risk = abs(p_e - p_sl)
                            if opt_risk > max_opt_sl_pts:
                                msg = (
                                    f"[FreeIndexRouter] Suppressed {aid_key} for {symbol}: "
                                    f"Option SL distance ({opt_risk:.1f} pts) exceeds proportional intraday ceiling ({max_opt_sl_pts:.1f} pts)"
                                )
                                if self._should_log_suppression(f"{aid_key}:opt_sl"):
                                    logger.warning(msg)
                                else:
                                    logger.debug(msg)
                                return False
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.free_index_router] Non-fatal exception suppressed: {e_suppressed}"
                        )
            else:
                # 2. Defined-risk credit spreads (e.g. DEFINED_RISK_NEUTRAL Iron Condors) carry
                #    trigger_level=spot and stop_loss=max_loss/share; never subtract option pts from spot.
                from engine.options_hedging import resolve_credit_spread_payoff

                credit_payoff = resolve_credit_spread_payoff(alert)
                if credit_payoff is not None:
                    if credit_payoff["wing_risk_pct"] > 55.0:
                        aid_key = str(getattr(alert, "alert_id", "") or symbol)
                        msg = (
                            f"[FreeIndexRouter] Suppressed {aid_key} for {symbol}: "
                            f"Credit spread max loss ({credit_payoff['wing_risk_pct']:.1f}% of wing) "
                            "exceeds 55.0% defined-risk ceiling"
                        )
                        if self._should_log_suppression(f"{aid_key}:credit_spread_sl"):
                            logger.warning(msg)
                        else:
                            logger.debug(msg)
                        return False
                    return True

                # 3. Spot coordinate frame: validate underlying spot/futures risk dynamically (<= 0.60% of spot)
                spot_p = spot_ref
                spot_sl_val = (
                    plan.get("spot_stop_loss")
                    or plan.get("underlying_sl")
                    or getattr(alert, "structural_spot_sl", None)
                    or getattr(alert, "underlying_sl", None)
                    or getattr(alert, "spot_invalidation_anchor", None)
                    or (getattr(alert, "metrics", {}) or {}).get("spot_invalidation_anchor")
                    or getattr(alert, "stop_loss", None)
                )
                if spot_p > 0 and spot_sl_val is not None:
                    try:
                        s_sl = float(str(spot_sl_val).replace("₹", "").replace(",", "").strip())
                        if s_sl > 0:
                            spot_risk = abs(spot_p - s_sl)
                            spot_risk_pct = (spot_risk / spot_p) * 100.0
                            if spot_risk_pct > 0.60:
                                logger.warning(
                                    f"[FreeIndexRouter] Suppressed {getattr(alert, 'alert_id', '')} for {symbol}: "
                                    f"Spot SL distance ({spot_risk:.1f} pts / {spot_risk_pct:.2f}%) exceeds intraday 0.60% ceiling"
                                )
                                return False
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.free_index_router] Non-fatal exception suppressed: {e_suppressed}"
                        )

            return True
        except Exception as e:
            logger.warning(
                f"[FreeIndexRouter] Candidate validation failed for {getattr(alert, 'symbol', '')}: {e}"
            )
            return False

    def dispatch(
        self,
        alert: Any,
        in_market: bool = True,
        is_milestone: bool = False,
        sig_id: Optional[str] = None,
        disable_notification: Optional[bool] = None,
        repository: Any = None,
    ) -> bool:
        """
        Formats and dispatches the alert to the Free Index Channel with thread linkage
        and transactional FREE_TELEGRAM outbox audit parity.
        """
        self.last_skip_reason = ""
        chat_id = self.get_chat_id()
        if not chat_id:
            self.last_skip_reason = "POLICY_FILTER:NO_CHAT_ID"
            return False

        aid = str(getattr(alert, "alert_id", "") or getattr(alert, "id", "") or "")
        symbol = str(getattr(alert, "symbol", "") or "")
        stage = str(getattr(alert, "stage", "") or "").upper().strip()
        status_u = str(getattr(alert, "status", "") or "").upper().strip()

        # Hard gate: never dispatch cancelled, vetoed, rejected, invalidated, or expired setups
        # as fresh Free Channel entries (prevents scrutiny-race leaks to Telegram).
        _terminal_entry_states = frozenset(
            {"CANCELLED", "VETOED", "REJECTED", "INVALIDATED", "EXPIRED"}
        )
        if not is_milestone and (
            stage in _terminal_entry_states
            or status_u in (_terminal_entry_states | {"ARCHIVED"})
            or bool(getattr(alert, "is_invalidated", False))
            or bool(getattr(alert, "vetoed", False))
        ):
            self.last_skip_reason = f"POLICY_FILTER:TERMINAL_OR_VETOED:{aid}:{stage or status_u}"
            logger.info(
                "[FreeIndexRouter] Blocked non-milestone dispatch for %s (%s): stage=%s status=%s",
                symbol,
                aid,
                stage,
                status_u,
            )
            return False

        # Anti-flood & strict idempotent deduplication for the Free Channel
        now_ts = time.time()
        with self._lock:
            if not is_milestone:
                dispatched_ch = getattr(alert, "dispatched_channels", []) or []
                if aid and (
                    aid in self._dispatched_free_setups or "free_telegram" in dispatched_ch
                ):
                    self.last_skip_reason = f"POLICY_FILTER:DUPLICATE_SETUP:{aid}"
                    logger.debug(
                        "[FreeIndexRouter] Suppressed duplicate setup dispatch for %s (%s)",
                        symbol,
                        aid,
                    )
                    return False

            # Pacing check for free channel
            pacing_key = f"PACING:{symbol}"
            last_pacing = self._dispatch_cooldowns.get(pacing_key, 0.0)
            if (
                not is_milestone and (now_ts - last_pacing) < 300.0
            ):  # 5 min cooldown per symbol for free channel
                logger.debug(f"[FreeIndexRouter] Suppressed free channel pacing for {symbol}")
                self.last_skip_reason = f"POLICY_FILTER:COOLDOWN:{symbol}"
                return False

            # Milestone dedup and zero ghost lifecycle check (Invariant 19)
            if is_milestone:
                dispatched_ch = getattr(alert, "dispatched_channels", []) or []
                if "free_telegram" not in dispatched_ch and (
                    not aid or aid not in self._dispatched_free_setups
                ):
                    logger.debug(
                        f"[FreeIndexRouter] Suppressed milestone {stage} for {aid}: "
                        f"Original setup was never dispatched to Free Channel."
                    )
                    self.last_skip_reason = f"POLICY_FILTER:NO_PARENT_DISPATCH:{aid}"
                    return False
                m_key = f"FREE:{aid}:{stage}"
                if m_key in self._dispatched_free_milestones:
                    self.last_skip_reason = f"POLICY_FILTER:DUPLICATE_MILESTONE:{m_key}"
                    return False
                self._dispatched_free_milestones.add(m_key)
            else:
                if aid:
                    self._dispatched_free_setups.add(aid)
                self._dispatch_cooldowns[pacing_key] = now_ts

        # Render message using dedicated Free Index Template
        try:
            free_msg = render_free_index_alert(alert, in_market=in_market)
        except Exception as e:
            logger.error(
                f"[FreeIndexRouter] Failed to render free index message for {symbol}: {e}",
                exc_info=True,
            )
            return False

        # Stage FREE_TELEGRAM outbox entry (best-effort durable audit parity)
        def _resolve_repo() -> Any:
            if repository is not None:
                return repository
            try:
                from engine.storage.alert_repository import alert_repository

                return alert_repository
            except Exception:
                return None

        repo = _resolve_repo()
        if aid:
            try:
                from engine.sqlite_store import alert_sqlite_store

                latest_v = (
                    int(repo.get_latest_outbox_version(aid))
                    if repo is not None and hasattr(repo, "get_latest_outbox_version")
                    else int(alert_sqlite_store.get_latest_outbox_version(aid) or 0)
                )
                ev_ver = max(1, latest_v + (1 if is_milestone else 0))
                outbox_payload = {
                    "alert_id": aid,
                    "symbol": symbol,
                    "stage": stage,
                    "channel": "FREE_TELEGRAM",
                    "free_chat_id": str(chat_id),
                    "signal_id": str(sig_id or ""),
                    "is_milestone": bool(is_milestone),
                }
                # Free-channel dispatch is read-only projection: stage outbox entry ONLY without
                # overwriting the canonical alert row.
                if repo is not None and hasattr(repo, "stage_outbox_entry"):
                    repo.stage_outbox_entry(
                        alert_id=aid,
                        channel="FREE_TELEGRAM",
                        payload=outbox_payload,
                        event_version=ev_ver,
                    )
                else:
                    alert_sqlite_store.stage_outbox_entry(
                        alert_id=aid,
                        channel="FREE_TELEGRAM",
                        payload=outbox_payload,
                        event_version=ev_ver,
                    )
            except Exception as e_stage:
                logger.debug(
                    f"[FreeIndexRouter] Outbox staging note for {aid} FREE_TELEGRAM: {e_stage}"
                )

        # Resolve threading reply-to message ID in the Free Channel
        reply_to_message_id = None
        if is_milestone:
            try:
                from bot.telegram_bot import get_signal_message_id

                reply_to_message_id = get_signal_message_id(
                    sig_id,
                    chat_id=chat_id,
                    alert_id=aid,
                )
            except Exception as e:
                logger.debug(f"[FreeIndexRouter] Could not resolve reply_to for {sig_id}: {e}")

        def _ack_free_outbox() -> None:
            if not aid:
                return
            try:
                if repo is not None and hasattr(repo, "acknowledge_outbox_by_alert_channel"):
                    repo.acknowledge_outbox_by_alert_channel(aid, "FREE_TELEGRAM")
                else:
                    from engine.sqlite_store import alert_sqlite_store

                    alert_sqlite_store.acknowledge_outbox_by_alert_channel(aid, "FREE_TELEGRAM")
            except Exception as e_ack:
                logger.debug(f"[FreeIndexRouter] Outbox ack note for {aid}: {e_ack}")

        # Callback on successful Telegram dispatch to record thread message ID in Free Channel
        def _on_free_tg_sent(msg_id: int) -> None:
            try:
                from bot.telegram_bot import record_signal_message_id

                record_signal_message_id(
                    sig_id,
                    int(msg_id),
                    chat_id=chat_id,
                    alert_id=aid,
                )
                _ack_free_outbox()
                logger.info(
                    f"[FreeIndexRouter] Recorded Free Channel thread root msg_id={msg_id} "
                    f"for {sig_id} in {chat_id}"
                )
            except Exception as e:
                logger.warning(f"[FreeIndexRouter] Failed to record free channel msg_id: {e}")

        # Dispatch via centralized _telegram_notify
        try:
            from engine.alerts import _telegram_notify

            notify_res = _telegram_notify(
                free_msg,
                chat_id=chat_id,
                signal_id=sig_id,
                disable_notification=disable_notification,
                reply_to_message_id=reply_to_message_id,
                on_success=_on_free_tg_sent,
                alert_id=aid,
                is_update=is_milestone,
            )
            is_unmocked_test_suppression = bool(
                notify_res is None
                and os.environ.get("CHANAKYA_TESTING") == "1"
                and getattr(_telegram_notify, "__module__", "") == "engine.alerts"
            )
            if notify_res is False or is_unmocked_test_suppression:
                if hasattr(alert, "record_audit"):
                    alert.record_audit(
                        "FREE_INDEX_TELEGRAM_FAILED",
                        f"Free Index delivery aborted/unconfirmed for {chat_id} (result={notify_res!r})",
                        actor="FREE_INDEX_ROUTER",
                        details={"chat_id": chat_id, "stage": stage},
                    )
                logger.warning(
                    f"[FreeIndexRouter] Free Channel dispatch not delivered for {symbol} ({aid}): result={notify_res!r}"
                )
                return False

            if notify_res is True:
                _ack_free_outbox()

            # Record audit trail
            if hasattr(alert, "record_audit"):
                alert.record_audit(
                    "FREE_INDEX_TELEGRAM_SENT",
                    f"Dispatched SEBI-compliant signal to Free Index Channel ({chat_id})",
                    actor="FREE_INDEX_ROUTER",
                    details={
                        "chat_id": chat_id,
                        "confidence": getattr(alert, "confidence", 0),
                        "stage": stage,
                    },
                )
            if hasattr(alert, "dispatched_channels") and isinstance(
                alert.dispatched_channels, list
            ):
                if "free_telegram" not in alert.dispatched_channels:
                    alert.dispatched_channels.append("free_telegram")

            logger.info(
                f"[FreeIndexRouter] Dispatched SEBI-compliant setup for {symbol} ({aid}) "
                f"to Free Channel {chat_id}"
            )
            return True
        except Exception as e:
            logger.error(
                f"[FreeIndexRouter] Dispatch failed for {symbol} ({aid}): {e}", exc_info=True
            )
            return False


# Global singleton instance
free_index_router = FreeIndexRouter()
