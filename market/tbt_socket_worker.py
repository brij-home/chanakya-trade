"""
market/tbt_socket_worker.py
───────────────────────────
Concurrent Fyers TBT 50-level depth WebSocket worker (5 symbols per socket,
non-blocking RAM callback handoff, automatic reconnect & dead-symbol pruning).
Extracted cleanly from ``market/fyers_tbt_manager.py`` (re-exported there for compatibility).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger("market.fyers_tbt")

# Fyers API physical hard limit: at most 5 active symbols per WebSocket connection
MAX_SYMBOLS_PER_WORKER = 5


class TbtSocketWorker:
    """
    Worker managing a single concurrent Fyers TBT WebSocket connection.
    Fyers Prime allows up to 3 concurrent connections, each holding up to 5 symbols (total 15).
    """

    def __init__(
        self,
        worker_id: int,
        auth_token_getter: Callable[[], str],
        on_depth: Callable[[str, Any], None],
        on_status: Callable[[int, str], None],
        on_heartbeat: Optional[Callable[[], None]] = None,
    ) -> None:
        self.worker_id = worker_id
        self._auth_token_getter = auth_token_getter
        self._on_depth = on_depth
        self._on_status = on_status
        self._on_heartbeat = on_heartbeat
        self.ws: Any = None
        self.connected: bool = False
        self.status: str = "DISCONNECTED"  # DISCONNECTED, CONNECTING, CONNECTED, DEGRADED_429
        self.subscribed: set[str] = set()
        self.desired: list[str] = []
        self._channel_symbols: dict[str, set[str]] = {"1": set()}
        self._channel_resumed: bool = False
        self.last_connected_at: float = 0.0
        self.last_packet_at: float = 0.0
        self.last_heartbeat_at: float = 0.0
        self.degraded_until: float = 0.0
        self._consecutive_429: int = 0
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def connect(self) -> None:
        with self._lock:
            if self.connected or self.status == "CONNECTING":
                return
            if time.time() < self.degraded_until:
                logger.debug(
                    f"[TbtWorker-{self.worker_id}] In backoff cooldown until {self.degraded_until:.0f}"
                )
                return
            self.status = "CONNECTING"
            self._thread = threading.Thread(
                target=self._do_connect, daemon=True, name=f"tbt-worker-{self.worker_id}"
            )
            self._thread.start()

    def _close_ws_instance_sync(self, ws_to_close: Any) -> None:
        if not ws_to_close:
            return
        try:
            setattr(ws_to_close, "restart_flag", False)
            if hasattr(ws_to_close, "close_connection"):
                ws_to_close.close_connection()
            elif hasattr(ws_to_close, "close"):
                ws_to_close.close()
        except Exception as e_close:
            logger.debug(f"[TbtWorker-{self.worker_id}] Close helper suppressed: {e_close}")

    def _do_connect(self) -> None:
        acquired_slot = False
        slot_name = f"TBT_{self.worker_id}"
        try:
            import market.fyers_socket_patch  # noqa: F401 - ensure patches are applied
            from market.fyers_sdk_hardening import install_fyers_sdk_hardening
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter
            from fyers_apiv3.FyersWebsocket.tbt_ws import FyersTbtSocket

            install_fyers_sdk_hardening()
            token = self._auth_token_getter()
            if not token:
                with self._lock:
                    self.status = "DISCONNECTED"
                return

            with self._lock:
                prev_ws = self.ws
                self.ws = None
                self.connected = False

            arbiter = get_fyers_ws_arbiter()
            if not arbiter.acquire_slot(
                slot_name,
                close_prev_fn=(
                    (lambda: self._close_ws_instance_sync(prev_ws)) if prev_ws is not None else None
                ),
                meta={"worker_id": self.worker_id},
            ):
                with self._lock:
                    self.status = "DISCONNECTED"
                    self.connected = False
                return
            acquired_slot = True

            from config.log_hygiene import sdk_log_dir as _sdk_log_dir

            self.ws = FyersTbtSocket(
                access_token=token,
                log_path=_sdk_log_dir(),
                on_depth_update=self._handle_depth,
                on_error_message=self._on_server_error,
                on_connect=self._on_connect,
                on_open=self._on_connect,
                on_close=self._on_close,
                on_error=self._on_error,
                reconnect=False,  # Autonomous control: prevent Fyers SDK uncontrolled 5s hammer loops
            )
            setattr(self.ws, "_chanakya_on_pong", self._handle_pong)
            try:
                from config.log_hygiene import install as _install_bounded_sdk_logs

                _install_bounded_sdk_logs()
            except Exception as exc:
                logger.warning(f"[TbtWorker-{self.worker_id}] SDK log rotation unavailable: {exc}")
            self.ws.onopen = self._on_connect
            self.ws.background_flag = True
            self.ws.connect()
        except ImportError:
            if acquired_slot:
                try:
                    from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                    get_fyers_ws_arbiter().release_slot(slot_name)
                except Exception as exc:
                    logger.debug(
                        f"[TbtWorker-{self.worker_id}] Arbiter release on ImportError skipped: {exc}"
                    )
            with self._lock:
                self.status = "UNAVAILABLE"
            # SDK absence logged once per session by _is_fyers_sdk_available().
            # Suppress per-worker repeats -- INC-001 RCA 2026-10-30.
            logger.debug(f"[TbtWorker-{self.worker_id}] fyers_apiv3 unavailable (already logged)")
        except Exception as e:
            if acquired_slot:
                try:
                    from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                    get_fyers_ws_arbiter().release_slot(slot_name)
                except Exception as exc:
                    logger.debug(
                        f"[TbtWorker-{self.worker_id}] Arbiter release on connect error skipped: {exc}"
                    )
            logger.warning(f"[TbtWorker-{self.worker_id}] Connect exception: {e}")
            with self._lock:
                self.status = "DISCONNECTED"
                self.connected = False

    def _handle_depth(self, symbol: str, depth_obj: Any) -> None:
        now_t = time.time()
        self.last_packet_at = now_t
        self.last_heartbeat_at = now_t
        self._on_depth(symbol, depth_obj)

    def _handle_pong(self) -> None:
        self.last_heartbeat_at = time.time()
        if callable(self._on_heartbeat):
            self._on_heartbeat()

    def _on_connect(self, *args, **kwargs) -> None:
        with self._lock:
            self.connected = True
            self.status = "CONNECTED"
            self.last_connected_at = time.time()
            self._consecutive_429 = 0
        logger.info(
            f"[TbtWorker-{self.worker_id}] Connection confirmed. Synchronizing {len(self.desired)} symbols..."
        )
        self.sync()
        self._on_status(self.worker_id, "CONNECTED")

    def _on_server_error(self, message: str) -> None:
        logger.warning(f"[TbtWorker-{self.worker_id}] Fyers server error: {message}")
        msg_lower = str(message).lower()
        if (
            "token is expired" in msg_lower
            or "-99" in msg_lower
            or "-16" in msg_lower
            or "401" in msg_lower
            or "403" in msg_lower
            or "unauthorized" in msg_lower
        ):
            logger.warning(
                f"[TbtWorker-{self.worker_id}] Token expiration/auth failure detected from Fyers server ({message}). Triggering re-authentication..."
            )
            with self._lock:
                ws_to_close = self.ws
                self.ws = None
                self.connected = False
                self.status = "DEGRADED_AUTH"
                self._channel_symbols = {"1": set()}
            if ws_to_close:
                try:
                    setattr(ws_to_close, "restart_flag", False)
                    if hasattr(ws_to_close, "close_connection"):
                        ws_to_close.close_connection()
                    elif hasattr(ws_to_close, "close"):
                        ws_to_close.close()
                except Exception as e_close:
                    logger.debug(f"[TbtWorker-{self.worker_id}] Socket teardown error: {e_close}")
            self._on_status(self.worker_id, "DEGRADED_AUTH")

            def _trigger_reauth():
                try:
                    from brokers.session import get_data_broker

                    b = get_data_broker()
                    if hasattr(b, "_handle_auth_failure"):
                        b._handle_auth_failure()
                except Exception as e_supp:
                    logger.debug(
                        f"[TbtWorker-{self.worker_id}] Auth recovery dispatch notice: {e_supp}"
                    )

            threading.Thread(target=_trigger_reauth, daemon=True, name="TbtReauth").start()
            return

        if (
            "invalid symbol" in msg_lower
            or "-300" in msg_lower
            or "not supported" in msg_lower
            or "does not exist" in msg_lower
        ):
            bad_syms = re.findall(r"(?:NSE|BSE|MCX|CDS):[A-Z0-9_&-]+", str(message).upper())
            for bad_sym in bad_syms:
                from market.fyers_tbt_manager import blacklist_tbt_symbol

                blacklist_tbt_symbol(bad_sym, reason=str(message))
                with self._lock:
                    self.subscribed.discard(bad_sym)
                    self.desired = [s for s in self.desired if s != bad_sym]
                    self._channel_symbols.get("1", set()).discard(bad_sym)
            if bad_syms:
                logger.warning(
                    f"[TbtWorker-{self.worker_id}] Blacklisted unsupported/invalid TBT symbol(s): {bad_syms}"
                )

        if "symbol count exceeds limit" in str(message).lower():
            logger.info(
                f"[TbtWorker-{self.worker_id}] Server symbol limit exceeded; closing socket to clear server-side channels cleanly..."
            )
            with self._lock:
                ws_to_close = self.ws
                self.ws = None
                self.connected = False
                self.status = "DISCONNECTED"
                self._channel_symbols = {"1": set()}
                self.degraded_until = time.time() + 5.0
            if ws_to_close:
                self._close_ws_instance_sync(ws_to_close)
            try:
                from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
            except Exception as exc:
                logger.debug(f"[TbtWorker-{self.worker_id}] Arbiter release skipped: {exc}")

    def _on_close(self, *args, **kwargs) -> None:
        with self._lock:
            self.connected = False
            self._channel_symbols = {"1": set()}
            self._channel_resumed = False
            if self.status != "DEGRADED_429":
                self.status = "DISCONNECTED"
        try:
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter

            get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
        except Exception as exc:
            logger.debug(f"[TbtWorker-{self.worker_id}] Arbiter release skipped: {exc}")
        logger.info(f"[TbtWorker-{self.worker_id}] Disconnected")
        self._on_status(self.worker_id, self.status)

    def _on_error(self, err: Any, *args, **kwargs) -> None:
        err_msg = str(err)
        err_lower = err_msg.lower()
        if (
            "token is expired" in err_lower
            or "-99" in err_lower
            or "-16" in err_lower
            or "401" in err_lower
            or "403" in err_lower
            or "unauthorized" in err_lower
        ):
            self._on_server_error(err_msg)
            return

        if "429" in err_msg or "Too Many Requests" in err_msg:
            with self._lock:
                self._consecutive_429 += 1
                # Standard exponential backoff (60s, 120s, 240s, max 300s)
                cooldown = min(60.0 * (2 ** (self._consecutive_429 - 1)), 300.0)
                self.status = "DEGRADED_429"
                self.degraded_until = time.time() + cooldown
                self.connected = False
                ws_to_close = self.ws
                self.ws = None

            if ws_to_close:
                try:
                    setattr(ws_to_close, "restart_flag", False)
                    if hasattr(ws_to_close, "close_connection"):
                        ws_to_close.close_connection()
                    elif hasattr(ws_to_close, "close"):
                        ws_to_close.close()
                except Exception as e_close:
                    logger.debug(
                        f"[TbtWorker-{self.worker_id}] Error socket close suppressed: {e_close}"
                    )
            try:
                from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
            except Exception as exc_rel:
                logger.debug(f"[TbtWorker-{self.worker_id}] 429 arbiter release skipped: {exc_rel}")

            if self.worker_id > 0:
                logger.info(
                    f"[TbtWorker-{self.worker_id}] Fyers single-user account limit active (429 connection cap). "
                    "Secondary worker quiescent; primary worker (Worker-0) retains top 5 priority slots "
                    "and overflow exposures route to 5-level DepthUpdate/REST."
                )
            elif self._consecutive_429 <= 2:
                logger.warning(
                    f"[TbtWorker-{self.worker_id}] Handshake 429 Too Many Requests (Fyers connection cap/throttle). "
                    f"Backing off for {cooldown:.0f}s (strike {self._consecutive_429})."
                )
            else:
                logger.info(
                    f"[TbtWorker-{self.worker_id}] Connection cap active (429 rate limit). Cooldown: {cooldown:.0f}s (strike {self._consecutive_429})."
                )
            self._on_status(self.worker_id, "DEGRADED_429")
        else:
            logger.debug(f"[TbtWorker-{self.worker_id}] Socket message: {err}")
            with self._lock:
                should_reset = (not self.connected) and (self.status == "CONNECTING")
                if should_reset:
                    self.status = "DISCONNECTED"
                    ws_to_close = self.ws
                    self.ws = None
                else:
                    ws_to_close = None
            if ws_to_close is not None:
                self._close_ws_instance_sync(ws_to_close)
                try:
                    from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                    get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
                except Exception as exc_sym:
                    logger.debug("[TbtManager] Symbol normalization skipped: %s", exc_sym)
                self._on_status(self.worker_id, "DISCONNECTED")

    def sync(self) -> None:
        with self._lock:
            if not self.connected or not self.ws:
                return
            from market.fyers_tbt_manager import is_tbt_eligible_symbol

            # Strict per-connection invariant: Never attempt > 5 symbols on a single WebSocket connection!
            desired_list = [
                s for s in self.desired[:MAX_SYMBOLS_PER_WORKER] if is_tbt_eligible_symbol(s)
            ]
            desired_set = set(desired_list)

            try:
                from fyers_apiv3.FyersWebsocket.tbt_ws import SubscriptionModes
            except ImportError:

                class SubscriptionModes:
                    DEPTH = "DEPTH"

            ch = "1"
            target_syms = desired_set
            current_syms = set(self._channel_symbols.get(ch, set()))

            to_unsub = current_syms - target_syms
            to_sub = target_syms - current_syms
            if not to_unsub and not to_sub and getattr(self, "_channel_resumed", False):
                return

            new_ch_syms = set(current_syms)
            if to_unsub:
                try:
                    self.ws.unsubscribe(
                        symbol_tickers=set(to_unsub),
                        channelNo=ch,
                        mode=SubscriptionModes.DEPTH,
                    )
                    new_ch_syms.difference_update(to_unsub)
                    logger.info(
                        f"[TbtWorker-{self.worker_id}] Unsubscribed {len(to_unsub)} symbols from ch {ch}: {to_unsub}"
                    )
                except Exception as e:
                    logger.debug(f"[TbtWorker-{self.worker_id}] Unsubscribe failed on ch {ch}: {e}")

            sub_sent = False
            if to_sub:
                try:
                    self.ws.subscribe(
                        symbol_tickers=set(to_sub),
                        channelNo=ch,
                        mode=SubscriptionModes.DEPTH,
                    )
                    new_ch_syms.update(to_sub)
                    sub_sent = True
                    logger.info(
                        f"[TbtWorker-{self.worker_id}] Subscribed {len(to_sub)} symbols to ch {ch}: {to_sub}"
                    )
                except Exception as e:
                    logger.debug(f"[TbtWorker-{self.worker_id}] Subscribe failed on ch {ch}: {e}")

            self._channel_symbols[ch] = new_ch_syms
            self.subscribed = set(new_ch_syms)

            if (
                (sub_sent or not getattr(self, "_channel_resumed", False))
                and hasattr(self.ws, "switchChannel")
                and self.subscribed
            ):
                try:
                    self.ws.switchChannel(resume_channels={"1"}, pause_channels=set())
                    self._channel_resumed = True
                except Exception as e:
                    logger.debug(f"[TbtWorker-{self.worker_id}] switchChannel failed: {e}")

    def switch_channels(
        self,
        resume_channels: Optional[set[str]] = None,
        pause_channels: Optional[set[str]] = None,
    ) -> bool:
        """Pause or resume warm TBT channels (1..50) without tearing down the WebSocket."""
        with self._lock:
            if not self.connected or not self.ws or not hasattr(self.ws, "switchChannel"):
                return False
            resume_set = {str(c) for c in (resume_channels or set())}
            pause_set = {str(c) for c in (pause_channels or set())}
            try:
                self.ws.switchChannel(resume_channels=resume_set, pause_channels=pause_set)
                return True
            except Exception as exc:
                logger.debug(f"[TbtWorker-{self.worker_id}] switch_channels failed: {exc}")
                return False

    def unsubscribe(self, symbols: set[str] | list[str]) -> None:
        with self._lock:
            sym_set = set(symbols)
            to_remove = self.subscribed.intersection(sym_set)
            if to_remove:
                from market.fyers_tbt_manager import is_tbt_eligible_symbol

                self.subscribed.difference_update(to_remove)
                self.desired = [s for s in self.desired if s not in to_remove]
                to_remove_tbt = {s for s in to_remove if is_tbt_eligible_symbol(s)}
                if self.connected and self.ws and to_remove_tbt:
                    try:
                        from fyers_apiv3.FyersWebsocket.tbt_ws import SubscriptionModes
                    except ImportError:

                        class SubscriptionModes:
                            DEPTH = "DEPTH"

                    try:
                        ch = "1"
                        in_ch = self._channel_symbols.get(ch, set()).intersection(to_remove_tbt)
                        if in_ch:
                            self._channel_symbols[ch].difference_update(in_ch)
                            self.ws.unsubscribe(
                                symbol_tickers=set(in_ch),
                                channelNo=ch,
                                mode=SubscriptionModes.DEPTH,
                            )
                    except Exception as e:
                        logger.debug(f"[TbtWorker-{self.worker_id}] Unsubscribe error: {e}")

    def close(self) -> None:
        with self._lock:
            self.connected = False
            self.status = "DISCONNECTED"
            self.desired = []
            self.subscribed.clear()
            ws_to_close = self.ws
            self.ws = None
            conn_thread = self._thread
            self._thread = None

        if ws_to_close:
            self._close_ws_instance_sync(ws_to_close)
        if conn_thread and conn_thread.is_alive():
            try:
                conn_thread.join(timeout=1.5)
            except Exception as e_suppressed:
                logger.debug(f"[fyers_tbt_manager] Non-fatal exception suppressed: {e_suppressed}")
        try:
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter

            get_fyers_ws_arbiter().release_slot(f"TBT_{self.worker_id}")
        except Exception as exc:
            logger.debug(f"[TbtWorker-{self.worker_id}] Arbiter release skipped: {exc}")

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "worker_id": self.worker_id,
                "status": self.status,
                "connected": self.connected,
                "subscribed_count": len(self.subscribed),
                "subscribed_symbols": sorted(self.subscribed),
                "desired_count": len(self.desired),
                "last_connected_at": self.last_connected_at,
                "last_packet_at": self.last_packet_at,
                "degraded_until": self.degraded_until,
            }
