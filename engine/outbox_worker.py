"""
engine/outbox_worker.py
───────────────────────
Transactional Outbox Worker for durable multi-channel alert delivery.

Guarantees:
1. Claim -> Dispatch -> Acknowledge/Fail lifecycle.
2. Channel dispatch authority for TELEGRAM and SSE.
3. Automatic lease expiration and crash recovery.
4. Prevents duplicate shadow dispatches.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Callable, Optional

from engine.sqlite_store import alert_sqlite_store

logger = logging.getLogger("engine.outbox_worker")


class OutboxWorker:
    """
    Active worker process for the transactional alert outbox.
    Leases pending entries, delivers across communication transports,
    and acknowledges completion atomically.
    """

    def __init__(
        self,
        store: Any = None,
        worker_id: Optional[str] = None,
        lease_seconds: float = 30.0,
        telegram_dispatcher: Optional[Callable[[dict[str, Any]], bool]] = None,
        sse_dispatcher: Optional[Callable[[dict[str, Any]], bool]] = None,
    ):
        self.store = store or alert_sqlite_store
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.lease_seconds = lease_seconds
        self._telegram_dispatcher = telegram_dispatcher
        self._sse_dispatcher = sse_dispatcher
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def _revalidate_entry_before_send(self, alert_id: str, channel: str) -> None:
        """Fail closed if a queued new-entry alert became stale, chased, or invalidated."""
        if not alert_id:
            return
        try:
            from engine.auto_alert_engine import auto_alert_engine

            alert_obj = auto_alert_engine.get_alert_by_id(alert_id)
            if alert_obj is None and hasattr(self.store, "get_alert"):
                raw_stored = self.store.get_alert(alert_id)
                if isinstance(raw_stored, dict):
                    from engine.alert_model import AutoAlert

                    alert_obj = (
                        AutoAlert.from_dict(raw_stored) if hasattr(AutoAlert, "from_dict") else None
                    )
            if alert_obj is None:
                return

            def _normalize_quote_dict(raw_q: Any, target_sym: str) -> Optional[dict[str, Any]]:
                q_obj = (
                    raw_q.get(target_sym)
                    or raw_q.get(str(target_sym).upper())
                    or next(iter(raw_q.values()), None)
                    if isinstance(raw_q, dict) and "ltp" not in raw_q and "last_price" not in raw_q
                    else raw_q
                )
                if isinstance(q_obj, dict):
                    ltp_v = q_obj.get("ltp") or q_obj.get("last_price")
                    if ltp_v:
                        out_q = dict(q_obj)
                        out_q.setdefault("ltp", float(ltp_v))
                        if not out_q.get("timestamp"):
                            out_q["timestamp"] = (
                                out_q.get("exchange_timestamp")
                                or out_q.get("last_trade_time")
                                or out_q.get("received_at")
                                or None
                            )
                        return out_q
                    return None
                if q_obj is not None:
                    ltp_v = getattr(q_obj, "ltp", None) or getattr(q_obj, "last_price", 0)
                    if ltp_v:
                        exch_ts = getattr(q_obj, "exchange_timestamp", None)
                        ts_val = getattr(q_obj, "timestamp", None)
                        recv_at = getattr(q_obj, "received_at", None)
                        return {
                            "ltp": float(ltp_v),
                            "ask": getattr(q_obj, "ask", None),
                            "bid": getattr(q_obj, "bid", None),
                            "exchange_timestamp": exch_ts or None,
                            "timestamp": (exch_ts or ts_val or recv_at) or None,
                            "received_at": recv_at or None,
                        }
                return None

            def _is_quote_stale(
                q_dict: Optional[dict[str, Any]], max_age_sec: float = 12.0
            ) -> bool:
                if not isinstance(q_dict, dict):
                    return True
                raw_ts = (
                    q_dict.get("timestamp")
                    or q_dict.get("exchange_timestamp")
                    or q_dict.get("received_at")
                )
                if raw_ts is None:
                    return False
                try:
                    import time as _time
                    from datetime import datetime as _dt, timezone as _tz

                    if isinstance(raw_ts, (int, float)):
                        ts_sec = float(raw_ts) / 1000.0 if float(raw_ts) > 1e12 else float(raw_ts)
                        return (_time.time() - ts_sec) > max_age_sec
                    if isinstance(raw_ts, _dt):
                        dt_utc = (
                            raw_ts.replace(tzinfo=_tz.utc)
                            if raw_ts.tzinfo is None
                            else raw_ts.astimezone(_tz.utc)
                        )
                        return (_dt.now(_tz.utc) - dt_utc).total_seconds() > max_age_sec
                    if isinstance(raw_ts, str):
                        parsed = _dt.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                        dt_utc = (
                            parsed.replace(tzinfo=_tz.utc)
                            if parsed.tzinfo is None
                            else parsed.astimezone(_tz.utc)
                        )
                        return (_dt.now(_tz.utc) - dt_utc).total_seconds() > max_age_sec
                except Exception:
                    return False
                return False

            is_test_alert = bool(
                getattr(alert_obj, "is_test", False)
                or str(getattr(alert_obj, "environment", "")).upper() == "TEST"
            )
            is_live_prod = bool(
                getattr(alert_obj, "is_live", False)
                and str(getattr(alert_obj, "environment", "")).upper() == "LIVE"
            )
            in_market_now = False
            try:
                from market.instruments import get_market_session_state

                exch = str(getattr(alert_obj, "exchange", "NFO") or "NFO").upper()
                if exch not in ("NSE", "BSE", "MCX", "CDS", "NFO", "BFO", "NSE_IFSC"):
                    exch = "NSE"
                in_market_now = bool(get_market_session_state(exch).is_open)
            except Exception:
                in_market_now = False

            live_quote = None
            sym = getattr(alert_obj, "contract_symbol", None) or getattr(alert_obj, "symbol", None)
            if sym:
                try:
                    from market.quotes import get_quote

                    live_quote = _normalize_quote_dict(get_quote(sym, ws_only=True), sym)
                    if (
                        not is_test_alert
                        and in_market_now
                        and (live_quote is None or _is_quote_stale(live_quote, max_age_sec=12.0))
                    ):
                        refreshed_q = _normalize_quote_dict(get_quote(sym, ws_only=False), sym)
                        if refreshed_q is not None:
                            live_quote = refreshed_q
                    if isinstance(live_quote, dict) and getattr(alert_obj, "option_type", None) in (
                        "CE",
                        "PE",
                    ):
                        u_sym = str(getattr(alert_obj, "symbol", "") or "").upper()
                        if u_sym:
                            u_norm = _normalize_quote_dict(get_quote(u_sym, ws_only=True), u_sym)
                            if isinstance(u_norm, dict) and u_norm.get("ltp"):
                                live_quote.setdefault("underlying_spot", float(u_norm["ltp"]))
                except Exception as exc_q:
                    logger.debug(f"[OutboxWorker] Quote lookup skipped for {sym}: {exc_q}")

            ok, reason = auto_alert_engine.revalidate_pre_dispatch(
                alert_obj,
                live_quote,
                require_quote=bool(not is_test_alert and is_live_prod and in_market_now),
            )
            if not ok:
                raise RuntimeError(
                    f"Pre-dispatch revalidation held {channel} outbox entry {alert_id}: {reason}"
                )
        except RuntimeError:
            raise
        except ImportError as exc_imp:
            logger.debug(
                f"[OutboxWorker] Revalidation skipped due to import note for {alert_id}: {exc_imp}"
            )

    def dispatch_channel_entry(self, entry: dict[str, Any]) -> bool:
        """Deliver a claimed outbox entry to its target transport."""
        channel = str(entry.get("channel") or "").upper().strip()
        payload = entry.get("payload") or {}

        if channel == "SSE":
            if self._sse_dispatcher:
                return bool(self._sse_dispatcher(payload))
            try:
                from web.sse import event_bus

                event_bus.publish_sync("alert", payload)
                return True
            except Exception as e_sse:
                logger.debug(f"[OutboxWorker] SSE delivery error: {e_sse}")
                raise

        elif channel == "TELEGRAM":
            if self._telegram_dispatcher:
                return bool(self._telegram_dispatcher(payload))
            try:
                _metrics_p = (
                    payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
                )
                _bad_sources = {"SYNTHETIC", "MOCK", "TEST", "PAPER_SIM"}
                _src_vals = {
                    str(payload.get("provenance", "") or "").upper(),
                    str(payload.get("data_source", "") or "").upper(),
                    str(_metrics_p.get("source", "") or "").upper(),
                    str(_metrics_p.get("provenance", "") or "").upper(),
                }
                _env_u = str(payload.get("environment", "") or "").upper()
                is_test = (
                    _env_u in ("TEST", "SIMULATION", "PAPER")
                    or not payload.get("is_live", True)
                    or str(payload.get("alert_id", "")).startswith(("test-", "mock-"))
                    or bool(payload.get("is_mock") or _metrics_p.get("is_mock"))
                    or bool(_src_vals & _bad_sources)
                )
                if is_test:
                    if _env_u == "LIVE" and (
                        _src_vals & _bad_sources
                        or payload.get("is_mock")
                        or _metrics_p.get("is_mock")
                    ):
                        logger.warning(
                            "[OutboxWorker] Blocked synthetic/test evidence claiming LIVE for alert_id=%s",
                            payload.get("alert_id"),
                        )
                    return True

                alert_id_kw = payload.get("alert_id") or None
                sig_id = payload.get("signal_id") or payload.get("signal_ref")
                stage_u = str(payload.get("stage", "") or "").upper()
                is_milestone_payload = bool(
                    payload.get("is_update")
                    or (payload.get("update_number") or 0) > 0
                    or payload.get("achieved_milestones")
                    or payload.get("is_invalidated")
                    or stage_u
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
                        "TRAILING_STOP_EXIT",
                        "IN_FLIGHT_WARNING",
                        "T0_5_ACHIEVED",
                        "T1_ACHIEVED",
                        "T2_ACHIEVED",
                        "T3_ACHIEVED",
                        "TRAIL_UPDATE",
                        "STOP_LOSS_HIT",
                        "SPREAD_FREE_ROLL",
                        "SPREAD_PROFIT_70",
                        "SPREAD_SHORT_STRIKE_TOUCH",
                        "SPREAD_STOP_LOSS",
                        "FREE_ROLL_UNLOCKED",
                        "COMPLETED",
                        "SUPERSEDED",
                    )
                )

                # If synchronous _dispatch() already delivered this non-milestone setup,
                # skip duplicate redelivery and let outbox acknowledge cleanly.
                if (
                    alert_id_kw
                    and not is_milestone_payload
                    and int(entry.get("event_version") or 1) == 1
                    and hasattr(self.store, "get_alert")
                ):
                    try:
                        persisted = self.store.get_alert(alert_id_kw)
                        if isinstance(persisted, dict) and persisted.get("telegram_dispatched"):
                            logger.debug(
                                f"[OutboxWorker] Skipping already-dispatched initial Telegram alert {alert_id_kw}"
                            )
                            return True
                    except Exception as e_chk:
                        logger.debug(f"[OutboxWorker] Persisted dispatch check note: {e_chk}")

                if alert_id_kw and not is_milestone_payload:
                    self._revalidate_entry_before_send(str(alert_id_kw), "TELEGRAM")

                # Render the alert payload dict into a Telegram-formatted string.
                # send_push() expects a str as its first argument; passing the raw
                # dict causes "expected string or bytes-like object, got 'dict'".
                try:
                    from bot.alert_templates import render_auto_alert
                    from bot.cards.auto_alert_state import resolve_alert_in_market

                    rendered_text = render_auto_alert(
                        payload,
                        in_market=resolve_alert_in_market(payload, None),
                    )
                except Exception as e_render:
                    logger.warning(
                        f"[OutboxWorker] render_auto_alert failed, falling back to headline: {e_render}"
                    )
                    rendered_text = str(
                        payload.get("headline")
                        or payload.get("summary")
                        or payload.get("alert_id")
                        or "Alert"
                    )

                is_up = payload.get("is_update")
                if is_up is None and is_milestone_payload:
                    is_up = True
                reply_to = payload.get("reply_to_message_id")
                dis_notif = payload.get("disable_notification")
                target_chat_id = payload.get("chat_id") or payload.get("target_chat_id")
                if not target_chat_id:
                    try:
                        from engine.alert_preferences import (
                            alert_preferences,
                            classify_alert_segment,
                        )

                        target_seg = classify_alert_segment(payload)
                        target_chat_id = alert_preferences.get_telegram_chat_id(target_seg)
                    except Exception as e_seg:
                        logger.debug(f"[OutboxWorker] Segment lookup note: {e_seg}")
                        target_chat_id = None

                import inspect

                def _invoke_push(fn):
                    kw = dict(
                        parse_mode="HTML",
                        chat_id=target_chat_id,
                        alert_id=alert_id_kw,
                        signal_id=sig_id,
                        is_update=is_up,
                        reply_to_message_id=reply_to,
                        disable_notification=dis_notif,
                    )
                    try:
                        sig_params = inspect.signature(fn).parameters
                        if "wait" in sig_params:
                            kw["wait"] = True
                        if "symbol" in sig_params and payload.get("symbol"):
                            kw["symbol"] = payload.get("symbol")
                    except (TypeError, ValueError) as e_sig:
                        logger.debug(f"[OutboxWorker] Signature inspection skipped: {e_sig}")
                    return fn(rendered_text, **kw)

                try:
                    from bot.telegram_bot import get_telegram_bot

                    bot = get_telegram_bot()
                    if bot and hasattr(bot, "send_push"):
                        res = _invoke_push(bot.send_push)
                        if res is False:
                            raise RuntimeError("Telegram send_push returned False")
                        return True
                except ImportError as e_import:
                    logger.debug(f"[OutboxWorker] Telegram singleton import failed: {e_import}")

                from bot.telegram_bot import send_push

                res = _invoke_push(send_push)
                if res is False:
                    raise RuntimeError("Telegram send_push returned False")
                return True
            except Exception as e_tg:
                if "Pre-dispatch revalidation held" in str(e_tg):
                    logger.warning(f"[OutboxWorker] Telegram entry held: {e_tg}")
                else:
                    logger.error(f"[OutboxWorker] Telegram delivery error: {e_tg}")
                raise

        elif channel == "FREE_TELEGRAM":
            # Never silently ACK missing alerts or failed dispatches (fail closed).
            try:
                aid = str(payload.get("alert_id") or entry.get("alert_id") or "").strip()
                if not aid:
                    raise ValueError("FREE_TELEGRAM outbox entry missing alert_id")
                from engine.auto_alert_engine import auto_alert_engine

                alert_obj = auto_alert_engine.get_alert_by_id(aid)
                if alert_obj is None and hasattr(self.store, "get_alert"):
                    raw_stored = self.store.get_alert(aid)
                    if isinstance(raw_stored, dict):
                        from engine.alert_model import AutoAlert

                        alert_obj = (
                            AutoAlert.from_dict(raw_stored)
                            if hasattr(AutoAlert, "from_dict")
                            else None
                        )
                if alert_obj is None:
                    raise RuntimeError(f"Cannot dispatch FREE_TELEGRAM outbox {aid}: alert missing")
                dispatched_ch = getattr(alert_obj, "dispatched_channels", []) or []
                if "free_telegram" in dispatched_ch:
                    return True
                self._revalidate_entry_before_send(aid, "FREE_TELEGRAM")
                from engine.free_index_router import free_index_router

                sent = free_index_router.dispatch(alert_obj, repository=self.store)
                if not sent:
                    skip_r = str(getattr(free_index_router, "last_skip_reason", "") or "")
                    if skip_r.startswith("POLICY_FILTER:"):
                        logger.info(f"[OutboxWorker] FREE_TELEGRAM skipped ({skip_r}) for {aid}")
                        return True
                    raise RuntimeError(f"FreeIndexRouter dispatch returned False for {aid}")
                return True
            except Exception as e_free:
                if "Pre-dispatch revalidation held" in str(e_free):
                    logger.warning(f"[OutboxWorker] FREE_TELEGRAM entry held: {e_free}")
                else:
                    logger.error(f"[OutboxWorker] FREE_TELEGRAM delivery error: {e_free}")
                raise

        else:
            logger.error(f"[OutboxWorker] Unknown channel {channel}; rejecting outbox entry")
            raise ValueError(f"Unsupported outbox channel: {channel}")

    def process_outbox_batch(self, limit: int = 50, channel: Optional[str] = None) -> int:
        """
        Runs one claim -> dispatch -> acknowledge pass.
        Returns count of successfully acknowledged entries.
        """
        claimed = self.store.claim_pending_outbox_entries(
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
            limit=limit,
            channel=channel,
        )
        if not claimed:
            return 0

        processed = 0
        for entry in claimed:
            outbox_id = entry["outbox_id"]
            try:
                self.dispatch_channel_entry(entry)
                self.store.mark_outbox_acknowledged(outbox_id, worker_id=self.worker_id)
                processed += 1
            except Exception as e:
                if "Pre-dispatch revalidation held" in str(e):
                    logger.info(f"[OutboxWorker] Held {outbox_id} (non-retryable): {e}")
                    try:
                        self.store.mark_outbox_failed(
                            outbox_id,
                            error=str(e),
                            worker_id=self.worker_id,
                            terminal_status="SUPPRESSED_BY_GATE",
                        )
                    except TypeError:
                        self.store.mark_outbox_failed(
                            outbox_id, error=str(e), worker_id=self.worker_id
                        )
                else:
                    logger.error(f"[OutboxWorker] Delivery error for {outbox_id}: {e}")
                    self.store.mark_outbox_failed(outbox_id, error=str(e), worker_id=self.worker_id)

        return processed

    def reclaim_expired_leases(self, older_than_seconds: float = 60.0) -> int:
        """Reclaims unacknowledged entries whose leases have expired."""
        ambiguous = self.store.get_ambiguous_outbox_entries(older_than_seconds=older_than_seconds)
        reclaimed = 0
        for entry in ambiguous:
            outbox_id = entry["outbox_id"]
            ok = self.store.reclaim_ambiguous_entry(
                outbox_id, retry=True, error="Worker lease expired"
            )
            if ok:
                reclaimed += 1
        return reclaimed

    def start(self, poll_interval: float = 1.0) -> None:
        """Start background worker thread."""
        if self._running:
            return
        self._running = True

        def _loop():
            while self._running:
                try:
                    self.process_outbox_batch()
                    self.reclaim_expired_leases()
                except Exception as e:
                    logger.debug(f"[OutboxWorker] Background loop exception: {e}")
                time.sleep(poll_interval)

        self._thread = threading.Thread(target=_loop, name=f"outbox-{self.worker_id}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop background worker thread."""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            self._thread = None


_global_outbox_worker: Optional[OutboxWorker] = None
_outbox_worker_lock = threading.Lock()


def get_outbox_worker() -> OutboxWorker:
    global _global_outbox_worker
    with _outbox_worker_lock:
        if _global_outbox_worker is None:
            _global_outbox_worker = OutboxWorker()
        return _global_outbox_worker


def dispatch_telegram_text(
    text: str,
    *,
    chat_id: Optional[str] = None,
    signal_id: Optional[str] = None,
    disable_notification: Optional[bool] = None,
    reply_to_message_id: Optional[int] = None,
    on_success: Any = None,
    alert_id: Optional[str] = None,
    is_update: bool = False,
    wait: Optional[bool] = None,
) -> Optional[bool]:
    """Single canonical Telegram dispatch gateway for synchronous & OutboxWorker callers."""
    import inspect

    from engine.alerts import _telegram_notify

    candidate_kwargs: dict[str, Any] = {}
    if chat_id is not None:
        candidate_kwargs["chat_id"] = chat_id
    if signal_id is not None:
        candidate_kwargs["signal_id"] = signal_id
    if disable_notification is not None:
        candidate_kwargs["disable_notification"] = disable_notification
    if reply_to_message_id is not None:
        candidate_kwargs["reply_to_message_id"] = reply_to_message_id
    if on_success is not None:
        candidate_kwargs["on_success"] = on_success
    if alert_id is not None:
        candidate_kwargs["alert_id"] = alert_id
    if is_update:
        candidate_kwargs["is_update"] = is_update
    if wait is not None:
        candidate_kwargs["wait"] = wait

    try:
        sig = inspect.signature(_telegram_notify)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if accepts_var_kw:
            return _telegram_notify(text, **candidate_kwargs)
        filtered = {k: v for k, v in candidate_kwargs.items() if k in params}
        return _telegram_notify(text, **filtered)
    except (TypeError, ValueError):
        try:
            return _telegram_notify(text, **candidate_kwargs)
        except TypeError:
            if chat_id:
                try:
                    return _telegram_notify(text, chat_id=chat_id)
                except TypeError:
                    return _telegram_notify(text)
            return _telegram_notify(text)
