"""
market/fyers_sdk_hardening.py
============================

Idempotent runtime hardening patches for `fyers_apiv3` 3.3.0 WebSocket & HSM layers:
  1. Replace O(N) `FyersDataSocket.message.pop(0)` Python list with O(1) `collections.deque`.
  2. Patch `FyersDataSocket.__channel_resume_pause()` so Channel 11 (`SymbolUpdate`)
     and Channel 12 (`DepthUpdate`) stay resumed simultaneously on a single socket
     (unless Fyers server multiplexing rejection forces dedicated `L2_DEPTH` fallback).
  3. Local zero-HTTP `SymbolConversion.symbol_to_hsmtoken()` resolution from
     `market.symbol_master.get_symbol_info()["fyToken"]`, with rate-gated/timed
     SDK fallback for unmapped symbols (e.g. indices).
  4. 5-minute TTL cache + `timeout=5.0` on `tbt_ws.getUrl()`.
"""

from __future__ import annotations

import collections
import functools
import json
import logging
import pathlib
import threading
import time
from typing import Any, Optional

logger = logging.getLogger("market.fyers_sdk_hardening")

_HARDEN_LOCK = threading.Lock()
_REQUESTS_PATCH_LOCK = threading.Lock()
_HARDENED = False

import market.http_pool as _http_pool
from market.single_flight_cache import BoundedTTLCache

_TBT_URL_TTL_SECONDS = 300.0
_tbt_url_ttl_cache: BoundedTTLCache[str, str] = BoundedTTLCache(
    ttl_seconds=_TBT_URL_TTL_SECONDS,
    max_size=32,
    name="fyers_tbt_url",
)
_TBT_URL_LOCK = _tbt_url_ttl_cache.lock
_TBT_URL_CACHE = _tbt_url_ttl_cache._store
_TBT_FALLBACK_URL = "wss://rtsocket-api.fyers.in/versova"

_DEFAULT_EXCH_SEG_DICT: dict[str, str] = {
    "1010": "nse_cm",
    "1011": "nse_fo",
    "1120": "mcx_fo",
    "1210": "bse_cm",
    "1012": "cde_fo",
    "1211": "bse_fo",
    "1212": "bcs_fo",
    "1020": "nse_com",
}


class _O1MessageDeque(collections.deque):
    """Drop-in deque replacement for SDK list supporting `pop(0)` in O(1)."""

    def pop(self, index: int = -1) -> Any:  # type: ignore[override]
        if index == 0:
            return self.popleft()
        if index == -1 or index == len(self) - 1:
            return super().pop()
        if index < 0:
            index += len(self)
        item = self[index]
        del self[index]
        return item


def _read_sdk_map_json() -> dict[str, Any]:
    try:
        import fyers_apiv3.FyersWebsocket as _fw

        map_path = pathlib.Path(_fw.__file__).parent / "map.json"
        if map_path.exists():
            raw = json.loads(map_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception as exc:
        logger.debug("[FyersSdkHardening] Could not load map.json HSM tables: %s", exc)
    return {}


def _load_sdk_exch_seg_dict() -> dict[str, str]:
    merged = dict(_DEFAULT_EXCH_SEG_DICT)
    exch_map = _read_sdk_map_json().get("exch_seg_dict")
    if isinstance(exch_map, dict):
        for k, v in exch_map.items():
            if k and v:
                merged[str(k)] = str(v)
    return merged


def _load_sdk_index_dict() -> dict[str, str]:
    merged: dict[str, str] = {}
    idx_map = _read_sdk_map_json().get("index_dict")
    if isinstance(idx_map, dict):
        for k, v in idx_map.items():
            if k and v:
                merged[str(k)] = str(v)
    return merged


def invalidate_tbt_url_cache(access_token: Optional[str] = None) -> None:
    """Clear cached TBT WebSocket bootstrap URL(s)."""
    if access_token is None:
        _tbt_url_ttl_cache.clear()
    else:
        _tbt_url_ttl_cache.invalidate(str(access_token))


def _patch_data_socket_sdk(data_ws: Any) -> None:
    cls = getattr(data_ws, "FyersDataSocket", None)
    if cls is None or getattr(cls, "_chanakya_sdk_hardened", False):
        return

    # 1. O(1) deque message queue across __init__ and __on_open
    orig_init = cls.__init__

    @functools.wraps(orig_init)
    def _hardened_init(self: Any, *args: Any, **kwargs: Any) -> Any:
        res = orig_init(self, *args, **kwargs)
        existing = getattr(self, "message", None)
        if not isinstance(existing, _O1MessageDeque):
            self.message = _O1MessageDeque(existing or ())
        return res

    cls.__init__ = _hardened_init

    orig_on_open_name = "_FyersDataSocket__on_open"
    orig_on_open = getattr(cls, orig_on_open_name, None)
    if callable(orig_on_open):

        @functools.wraps(orig_on_open)
        def _hardened_on_open(self: Any, ws: Any) -> Any:
            res = orig_on_open(self, ws)
            msg_q = getattr(self, "message", None)
            if not isinstance(msg_q, _O1MessageDeque):
                self.message = _O1MessageDeque(msg_q or ())
            return res

        setattr(cls, orig_on_open_name, _hardened_on_open)

    # 2. Simultaneous Channel 11 (SymbolUpdate) + Channel 12 (DepthUpdate) non-pause
    crp_attr = "_FyersDataSocket__channel_resume_pause"
    orig_crp = getattr(cls, crp_attr, None)
    if callable(orig_crp):

        @functools.wraps(orig_crp)
        def _hardened_channel_resume_pause(self: Any) -> Any:
            ch_cur = getattr(self, "channel_num", None)
            ch_act = getattr(self, "active_channel", None)
            multiplex_allowed = True
            try:
                from market.fyers_ws_arbiter import get_fyers_ws_arbiter

                multiplex_allowed = get_fyers_ws_arbiter().is_multiplex_depth_supported()
            except Exception as exc:
                logger.debug("[fyers_sdk_hardening] Multiplex arbiter check skipped: %s", exc)

            if multiplex_allowed and ch_act in (11, 12) and ch_cur in (11, 12) and ch_act != ch_cur:
                resumed = getattr(self, "_chanakya_resumed_channels", None)
                if not isinstance(resumed, set):
                    resumed = {int(ch_act)}
                    setattr(self, "_chanakya_resumed_channels", resumed)
                if int(ch_cur) not in resumed:
                    resume_msg_fn = getattr(self, "_FyersDataSocket__channel_resume_msg", None)
                    add_msg_fn = getattr(self, "add_message", None)
                    if callable(resume_msg_fn) and callable(add_msg_fn):
                        try:
                            add_msg_fn(resume_msg_fn(int(ch_cur)))
                        except TypeError:
                            try:
                                add_msg_fn(resume_msg_fn())
                            except Exception as exc:
                                logger.debug(
                                    "[FyersSdkHardening] Channel %s resume msg note: %s",
                                    ch_cur,
                                    exc,
                                )
                        except Exception as exc:
                            logger.debug(
                                "[FyersSdkHardening] Channel %s resume note: %s",
                                ch_cur,
                                exc,
                            )
                    resumed.add(int(ch_cur))
                running_ch = getattr(self, "running_channels", None)
                if isinstance(running_ch, set):
                    running_ch.add(int(ch_act))
                    running_ch.add(int(ch_cur))
                self.active_channel = ch_cur
                return None

            return orig_crp(self)

        setattr(cls, crp_attr, _hardened_channel_resume_pause)

    setattr(cls, "_chanakya_sdk_hardened", True)


def _patch_symbol_conversion_sdk(data_ws: Any) -> None:
    sym_conv = getattr(data_ws, "SymbolConversion", None)
    orig_fn = getattr(sym_conv, "symbol_to_hsmtoken", None) if sym_conv else None
    if (
        sym_conv is None
        or not callable(orig_fn)
        or getattr(sym_conv, "_chanakya_hsm_hardened", False)
    ):
        return

    exch_seg_dict = _load_sdk_exch_seg_dict()
    index_dict = _load_sdk_index_dict()

    @functools.wraps(orig_fn)
    def _hardened_symbol_to_hsmtoken(
        self: Any, symbols: Any
    ) -> tuple[dict[str, str], Any, Any, str]:
        if not symbols:
            return {}, [], False, ""
        sym_list = list(symbols)
        local_map: dict[str, str] = {}
        fallback_syms: list[str] = []
        wrong_syms: list[str] = []
        idx_dp_flag = False
        is_depth = str(getattr(self, "data_type", "") or "") == "DepthUpdate"

        try:
            from market.symbol_master import get_symbol_info
        except Exception:
            get_symbol_info = None  # type: ignore[assignment]

        if callable(get_symbol_info) or index_dict:
            prefix = "dp" if is_depth else "sf"
            for raw_sym in sym_list:
                sym = str(raw_sym or "").strip()
                if not sym:
                    continue
                if sym.endswith("-INDEX"):
                    if is_depth:
                        idx_dp_flag = True
                        continue
                    try:
                        info = get_symbol_info(sym) if callable(get_symbol_info) else None
                    except Exception:
                        info = None
                    fy_tok = str((info or {}).get("fyToken") or "").strip()
                    seg = exch_seg_dict.get(fy_tok[:4], "") if len(fy_tok) >= 4 else ""
                    if not seg and sym in index_dict:
                        seg = "bse_cm" if sym.startswith("BSE:") else "nse_cm"
                    exch_tok = index_dict.get(sym, "")
                    if not exch_tok and info and ":" in sym:
                        exch_tok = sym.split(":", 1)[1].rsplit("-", 1)[0]
                    if seg and exch_tok:
                        local_map[f"if|{seg}|{exch_tok}"] = sym
                    else:
                        fallback_syms.append(sym)
                    continue
                try:
                    info = get_symbol_info(sym) if callable(get_symbol_info) else None
                except Exception:
                    info = None
                fy_tok = str((info or {}).get("fyToken") or "").strip()
                if len(fy_tok) >= 11 and fy_tok[:4] in exch_seg_dict and fy_tok[10:].isdigit():
                    seg = exch_seg_dict[fy_tok[:4]]
                    exch_tok = fy_tok[10:]
                    local_map[f"{prefix}|{seg}|{exch_tok}"] = sym
                else:
                    fallback_syms.append(sym)
        else:
            fallback_syms = sym_list

        if not fallback_syms:
            return local_map, wrong_syms, idx_dp_flag, ""

        try:
            from market.fyers_rate_gate import FyersCallCategory, get_fyers_rate_gate

            if not get_fyers_rate_gate().acquire(FyersCallCategory.URGENT_QUOTE, timeout=3.0):
                logger.debug("[fyers_sdk_hardening] Rate gate denied symbol_to_hsmtoken lookup")
                return (
                    local_map,
                    list(wrong_syms),
                    bool(idx_dp_flag),
                    ("" if local_map else "Rate gate denied symbol_to_hsmtoken lookup"),
                )
        except Exception as exc:
            logger.debug("[fyers_sdk_hardening] Rate limiter acquire skipped: %s", exc)

        # Enforce finite HTTP timeout on SDK SymbolConversion REST POST/GET calls
        import requests as _req

        req_mod = getattr(data_ws, "requests", _req)
        with _REQUESTS_PATCH_LOCK:
            orig_post = getattr(req_mod, "post", None)
            orig_get = getattr(req_mod, "get", None)
            patched_post = False
            patched_get = False
            try:
                if (
                    req_mod is not None
                    and callable(orig_post)
                    and not getattr(orig_post, "_chanakya_timed", False)
                ):

                    def _timed_post(*p_args: Any, **p_kwargs: Any) -> Any:
                        p_kwargs.setdefault("timeout", 6.0)
                        return orig_post(*p_args, **p_kwargs)

                    _timed_post._chanakya_timed = True  # type: ignore[attr-defined]
                    setattr(req_mod, "post", _timed_post)
                    patched_post = True

                if (
                    req_mod is not None
                    and callable(orig_get)
                    and not getattr(orig_get, "_chanakya_timed", False)
                ):

                    def _timed_get(*g_args: Any, **g_kwargs: Any) -> Any:
                        g_kwargs.setdefault("timeout", 6.0)
                        return orig_get(*g_args, **g_kwargs)

                    _timed_get._chanakya_timed = True  # type: ignore[attr-defined]
                    setattr(req_mod, "get", _timed_get)
                    patched_get = True

                fb_res = orig_fn(self, fallback_syms)
            finally:
                if patched_post and callable(orig_post):
                    setattr(req_mod, "post", orig_post)
                if patched_get and callable(orig_get):
                    setattr(req_mod, "get", orig_get)

        if not isinstance(fb_res, tuple) or len(fb_res) < 4:
            return local_map, wrong_syms, idx_dp_flag, ""

        fb_map, fb_wrong, fb_idx_dp, fb_err = fb_res[0], fb_res[1], fb_res[2], fb_res[3]
        if fb_err:
            if local_map:
                return local_map, list(fb_wrong or []), bool(idx_dp_flag or fb_idx_dp), ""
            return {}, list(fb_wrong or []), bool(idx_dp_flag or fb_idx_dp), str(fb_err)

        merged = dict(local_map)
        if isinstance(fb_map, dict):
            merged.update(fb_map)
        if isinstance(fb_wrong, list):
            wrong_syms.extend(fb_wrong)
        idx_dp_flag = bool(idx_dp_flag or fb_idx_dp)
        return merged, wrong_syms, idx_dp_flag, ""

    sym_conv.symbol_to_hsmtoken = _hardened_symbol_to_hsmtoken
    setattr(sym_conv, "_chanakya_hsm_hardened", True)


def _patch_tbt_url_lookup(tbt_ws: Any) -> None:
    orig_get_url = getattr(tbt_ws, "getUrl", None)
    if not callable(orig_get_url) or getattr(orig_get_url, "_chanakya_cached", False):
        return

    def _cached_get_url(access_token: str) -> str:
        tok_key = str(access_token or "")
        cached_url = _tbt_url_ttl_cache.get(tok_key)
        if cached_url is not None:
            return cached_url

        url = _TBT_FALLBACK_URL
        ttl_sec = _TBT_URL_TTL_SECONDS
        try:
            resp = _http_pool.get_shared_client().get(
                "https://api-t1.fyers.in/indus/home/tbtws",
                headers={"Authorization": tok_key},
                timeout=5.0,
            )
            if resp.status_code == 200:
                payload = resp.json()
                fetched = (
                    (payload.get("data") or {}).get("socket_url")
                    if isinstance(payload, dict)
                    else None
                )
                if fetched:
                    url = str(fetched)
            elif resp.status_code == 429:
                ttl_sec = 120.0
                try:
                    from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

                    retry_hdr = (
                        resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
                    )
                    retry_sec = float(retry_hdr) if retry_hdr and str(retry_hdr).strip() else None
                    get_fyers_circuit_breaker().record_failure(
                        status_code=429,
                        error_message="Fyers TBT URL bootstrap HTTP 429",
                        is_429=True,
                        retry_after_sec=retry_sec,
                        plane=CircuitPlane.DATA_QUOTES,
                    )
                except Exception as exc_cb:
                    logger.debug("[FyersSdkHardening] TBT 429 CB notification skipped: %s", exc_cb)
        except Exception as exc:
            logger.debug("[FyersSdkHardening] TBT URL bootstrap fallback (%s)", exc)

        _tbt_url_ttl_cache.set(
            tok_key, url, timestamp=time.time() - (_TBT_URL_TTL_SECONDS - ttl_sec)
        )
        return url

    _cached_get_url._chanakya_cached = True  # type: ignore[attr-defined]
    tbt_ws.getUrl = _cached_get_url


def _patch_tbt_ws_sdk(tbt_ws: Any) -> None:
    """Fix FyersTbtSocket singleton collision, shared DataStore, uninterruptible ping, on_open double-sub, and close_connection()."""
    cls = getattr(tbt_ws, "FyersTbtSocket", None)
    if cls is None or getattr(cls, "_chanakya_tbt_hardened", False):
        return

    # RCA Fix 1: fyers_apiv3's FyersTbtSocket.__new__ enforces a module-wide singleton (`cls._instance`),
    # causing our 3 concurrent TbtWorkers (5 symbols each) to share and overwrite the same socket,
    # subscription table, and onDepthUpdate callback. Allocate an independent instance per worker.
    def _isolated_tbt_new(sub_cls: Any, *args: Any, **kwargs: Any) -> Any:
        return object.__new__(sub_cls)

    setattr(cls, "__new__", _isolated_tbt_new)

    # RCA Fix 2: Isolate DataStore.depth per socket instance (SDK declares depth={} on the class body)
    # and attach per-socket send lock + interruptible ping stop event.
    orig_tbt_init = getattr(cls, "__init__", None)
    if callable(orig_tbt_init):

        @functools.wraps(orig_tbt_init)
        def _hardened_tbt_init(self: Any, *args: Any, **kwargs: Any) -> Any:
            res = orig_tbt_init(self, *args, **kwargs)
            ds = getattr(self, "_datastore", None)
            if ds is not None:
                ds.depth = {}
            self._chanakya_send_lock = threading.Lock()
            self._chanakya_ping_stop = threading.Event()
            return res

        cls.__init__ = _hardened_tbt_init

    # RCA Fix 3: Guard all socket .send() paths (subscribe/unsubscribe/switchChannel/__ping) with a per-socket lock.
    for _send_method_name in ("subscribe", "unsubscribe", "switchChannel"):
        _orig_sm = getattr(cls, _send_method_name, None)
        if callable(_orig_sm):

            def _make_locked_send(orig_fn: Any) -> Any:
                @functools.wraps(orig_fn)
                def _locked_send(self: Any, *args: Any, **kwargs: Any) -> Any:
                    lk = getattr(self, "_chanakya_send_lock", None)
                    if lk is None:
                        return orig_fn(self, *args, **kwargs)
                    with lk:
                        return orig_fn(self, *args, **kwargs)

                return _locked_send

            setattr(cls, _send_method_name, _make_locked_send(_orig_sm))

    # RCA Fix 4: Make FyersTbtSocket.__ping() interruptible via Event.wait(10.0) so teardown completes in <50ms
    # instead of stalling ping_thread.join(timeout=1.5) past FyersWsArbiter's 2.0s close timeout.
    orig_ping_name = "_FyersTbtSocket__ping"
    if callable(getattr(cls, orig_ping_name, None)):

        def _interruptible_ping(self: Any) -> None:
            stop_ev = getattr(self, "_chanakya_ping_stop", None)
            if stop_ev is None:
                stop_ev = threading.Event()
                self._chanakya_ping_stop = stop_ev
            stop_ev.clear()
            while not stop_ev.is_set():
                ws_obj = getattr(self, "_FyersTbtSocket__ws_object", None)
                sock = getattr(ws_obj, "sock", None) if ws_obj is not None else None
                if ws_obj is None or sock is None or not getattr(sock, "connected", False):
                    break
                try:
                    lk = getattr(self, "_chanakya_send_lock", None)
                    if lk is not None:
                        with lk:
                            ws_obj.send("ping")
                    else:
                        ws_obj.send("ping")
                except Exception as exc_ping:
                    logger.debug(
                        "[FyersSdkHardening] TBT ping skipped during teardown: %s", exc_ping
                    )
                    break
                if stop_ev.wait(timeout=10.0):
                    break

        setattr(cls, orig_ping_name, _interruptible_ping)

    # RCA Fix 5: Avoid duplicate subscribe/switchChannel frames (and empty switchChannel(set(), set()))
    # right after self.onopen() inside on_open().
    orig_on_open = getattr(cls, "on_open", None)
    if callable(orig_on_open):

        def _dedup_on_open(self: Any) -> None:
            try:
                user_cb = getattr(self, "onopen", None)
                subs = getattr(self, "_subsinfo", None)
                before_chans = set(subs.getChannelInfo()) if subs is not None else set()
                if user_cb:
                    user_cb()
                if subs is None:
                    return
                open_chans = set(subs.getChannelInfo())
                # If user_cb newly activated channels during this open, user_cb already sent switchChannel/subscribe.
                # Only replay pre-existing channels if user_cb did not modify/activate them itself.
                replay_chans = open_chans.intersection(before_chans) if user_cb else open_chans
                if replay_chans:
                    self.switchChannel(replay_chans, set())
                    for channel in replay_chans:
                        self.subscribe(
                            subs.getSymbolsInfo(channel),
                            channel,
                            subs.getModeInfo(channel),
                        )
            except Exception as exc_open:
                on_err_fn = getattr(self, "On_error", None)
                if callable(on_err_fn):
                    on_err_fn(exc_open)

        cls.on_open = _dedup_on_open

    orig_on_msg_name = "_FyersTbtSocket__on_message"
    orig_on_msg = getattr(cls, orig_on_msg_name, None)
    if callable(orig_on_msg):

        @functools.wraps(orig_on_msg)
        def _hardened_on_message(self: Any, message: Any) -> Any:
            if message == "pong":
                cb = getattr(self, "_chanakya_on_pong", None)
                if callable(cb):
                    try:
                        cb()
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[fyers_sdk_hardening] Non-fatal exception suppressed: {e_suppressed}"
                        )
            return orig_on_msg(self, message)

        setattr(cls, orig_on_msg_name, _hardened_on_message)

    def _safe_close_connection(self: Any) -> None:
        stop_ev = getattr(self, "_chanakya_ping_stop", None)
        if stop_ev is not None:
            stop_ev.set()
        ws_obj = getattr(self, "_FyersTbtSocket__ws_object", None)
        setattr(self, "restart_flag", False)
        setattr(self, "_FyersTbtSocket__ws_run", None)
        if ws_obj is not None:
            setattr(self, "_FyersTbtSocket__ws_object", None)
            try:
                ws_obj.close()
            except Exception as exc:
                logger.debug("[FyersSdkHardening] TBT ws_obj close skipped: %s", exc)
        deadline = time.monotonic() + 0.9
        for attr in ("ping_thread", "running_thread", "t"):
            th = getattr(self, attr, None)
            if th is not None and hasattr(th, "is_alive") and th.is_alive():
                rem = max(0.05, deadline - time.monotonic())
                try:
                    th.join(timeout=min(0.45, rem))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[fyers_sdk_hardening] Non-fatal exception suppressed: {e_suppressed}"
                    )

    cls.close_connection = _safe_close_connection
    setattr(cls, "_chanakya_tbt_hardened", True)


def install_fyers_sdk_hardening() -> bool:
    """Idempotently harden `fyers_apiv3` data_ws, SymbolConversion, and tbt_ws."""
    global _HARDENED
    if _HARDENED:
        return True
    with _HARDEN_LOCK:
        if _HARDENED:
            return True
        try:
            import market.fyers_socket_patch  # noqa: F401 - ensures pkg_resources + daemon threads
            from fyers_apiv3.FyersWebsocket import data_ws, tbt_ws

            _patch_data_socket_sdk(data_ws)
            _patch_symbol_conversion_sdk(data_ws)
            _patch_tbt_url_lookup(tbt_ws)
            _patch_tbt_ws_sdk(tbt_ws)
            _HARDENED = True
            return True
        except ImportError:
            return False
        except Exception as exc:
            logger.debug("[FyersSdkHardening] Non-fatal SDK hardening notice: %s", exc)
            return False


install_fyers_sdk_hardening()
