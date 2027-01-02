"""Fyers HTTP transport hardening, rate-gate coordination, retry buffering, and failure classifiers."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Optional

from brokers.auth_backoff import AuthBackoffStore
from brokers.fyers_parts._facade import get_fyers_facade
from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker
from market.fyers_rate_gate import (
    FyersCallCategory,
    UnifiedFyersRateGate,
    get_fyers_rate_gate,
)

logger = logging.getLogger("brokers.fyers")

_FYERS_AUTH_BACKOFF = AuthBackoffStore("fyers")

_GLOBAL_FYERS_AUTH_LOCK = threading.RLock()
_GLOBAL_QUOTES_V2_LOCK = threading.Lock()
_GLOBAL_QUOTES_V2_BLOCKED_UNTIL: float = 0.0
_GLOBAL_SCREENER_PACER_LOCK = threading.Lock()
_GLOBAL_SCREENER_NEXT_SLOT_MONO: float = 0.0
_SCREENER_MIN_INTERVAL_SEC: float = max(
    0.0, float(os.getenv("FYERS_SCREENER_MIN_INTERVAL_SEC", "0.28"))
)
_FYERS_SDK_TLS = threading.local()
_FYERS_AUTH_RECOVERY_TLS = threading.local()

_GLOBAL_AUTH_LAST_ATTEMPT_TS: float = 0.0
_GLOBAL_AUTH_BACKOFF_UNTIL: float = 0.0
_GLOBAL_AUTH_FAILURE_COUNT: int = 0
_GLOBAL_AUTH_LAST_ERROR: str = ""
_GLOBAL_AUTH_LAST_WARNING_TS: float = 0.0

_last_cb_warn_times: dict[str, float] = {}


def _facade_rate_limiter() -> Any:
    facade = get_fyers_facade()
    if facade is not None and hasattr(facade, "_fyers_rate_limiter"):
        return facade._fyers_rate_limiter
    return get_fyers_rate_gate()


def _facade_circuit_breaker() -> Any:
    facade = get_fyers_facade()
    if facade is not None and hasattr(facade, "get_fyers_circuit_breaker"):
        return facade.get_fyers_circuit_breaker()
    return get_fyers_circuit_breaker()


def _pace_screener_call(
    *,
    is_mock_sdk: bool = False,
    min_interval_sec: Optional[float] = None,
) -> float:
    """Space Fyers /screeners/* requests across worker threads to avoid -360 burst 429s."""
    global _GLOBAL_SCREENER_NEXT_SLOT_MONO
    if is_mock_sdk:
        return 0.0
    if (
        min_interval_sec is None
        and os.getenv("PYTEST_CURRENT_TEST")
        and not os.getenv("FYERS_SCREENER_PACER_FORCE")
    ):
        return 0.0
    interval = (
        _SCREENER_MIN_INTERVAL_SEC
        if min_interval_sec is None
        else max(0.0, float(min_interval_sec))
    )
    if interval <= 0.0:
        return 0.0
    with _GLOBAL_SCREENER_PACER_LOCK:
        facade = get_fyers_facade()
        cur_slot = (
            float(
                getattr(facade, "_GLOBAL_SCREENER_NEXT_SLOT_MONO", _GLOBAL_SCREENER_NEXT_SLOT_MONO)
            )
            if facade is not None
            else _GLOBAL_SCREENER_NEXT_SLOT_MONO
        )
        now = time.monotonic()
        slot = max(now, cur_slot)
        next_slot = slot + interval
        _GLOBAL_SCREENER_NEXT_SLOT_MONO = next_slot
        if facade is not None and hasattr(facade, "_GLOBAL_SCREENER_NEXT_SLOT_MONO"):
            facade._GLOBAL_SCREENER_NEXT_SLOT_MONO = next_slot
        wait_sec = max(0.0, slot - now)
    if wait_sec > 0.0:
        time.sleep(wait_sec)
    return wait_sec


def _push_screener_backoff(delay_sec: float = 1.5) -> None:
    """Advance the global screener pacer cursor after a 429/-360 response."""
    global _GLOBAL_SCREENER_NEXT_SLOT_MONO
    delay = max(0.0, float(delay_sec))
    with _GLOBAL_SCREENER_PACER_LOCK:
        facade = get_fyers_facade()
        cur_slot = (
            float(
                getattr(facade, "_GLOBAL_SCREENER_NEXT_SLOT_MONO", _GLOBAL_SCREENER_NEXT_SLOT_MONO)
            )
            if facade is not None
            else _GLOBAL_SCREENER_NEXT_SLOT_MONO
        )
        target = time.monotonic() + delay
        if target > cur_slot:
            _GLOBAL_SCREENER_NEXT_SLOT_MONO = target
            if facade is not None and hasattr(facade, "_GLOBAL_SCREENER_NEXT_SLOT_MONO"):
                facade._GLOBAL_SCREENER_NEXT_SLOT_MONO = target


def _get_auth_backoff_remaining() -> float:
    now = time.time()
    mem_rem = max(0.0, _GLOBAL_AUTH_BACKOFF_UNTIL - now)
    disk_rem = _FYERS_AUTH_BACKOFF.remaining()
    return max(mem_rem, disk_rem)


def _record_auth_failure(
    error: str, *, cooldown_sec: float, status_code: Optional[int] = None
) -> float:
    global _GLOBAL_AUTH_BACKOFF_UNTIL, _GLOBAL_AUTH_FAILURE_COUNT, _GLOBAL_AUTH_LAST_ERROR
    _GLOBAL_AUTH_FAILURE_COUNT += 1
    _GLOBAL_AUTH_LAST_ERROR = str(error)
    rem = _FYERS_AUTH_BACKOFF.record_failure(
        error, cooldown_sec=cooldown_sec, status_code=status_code
    )
    _GLOBAL_AUTH_BACKOFF_UNTIL = max(_GLOBAL_AUTH_BACKOFF_UNTIL, time.time() + rem)
    return rem


def _reset_auth_backoff() -> None:
    global _GLOBAL_AUTH_BACKOFF_UNTIL, _GLOBAL_AUTH_FAILURE_COUNT, _GLOBAL_AUTH_LAST_ERROR
    _GLOBAL_AUTH_BACKOFF_UNTIL = 0.0
    _GLOBAL_AUTH_FAILURE_COUNT = 0
    _GLOBAL_AUTH_LAST_ERROR = ""
    _FYERS_AUTH_BACKOFF.reset()


def get_fyers_auth_backoff_snapshot() -> dict[str, Any]:
    snap = _FYERS_AUTH_BACKOFF.snapshot()
    mem_rem = max(0.0, _GLOBAL_AUTH_BACKOFF_UNTIL - time.time())
    if mem_rem > snap["remaining_sec"]:
        snap["active"] = True
        snap["remaining_sec"] = round(mem_rem, 1)
        snap["last_error"] = snap["last_error"] or _GLOBAL_AUTH_LAST_ERROR
        snap["failure_count"] = max(snap["failure_count"], _GLOBAL_AUTH_FAILURE_COUNT)
    return snap


class FyersRateLimiter:
    """Thread-safe sliding-window rate limiter delegating to UnifiedFyersRateGate."""

    def __init__(self, max_per_sec: float = 8.0, max_per_min: float = 160.0):
        self._gate = UnifiedFyersRateGate(max_per_sec=max_per_sec, max_per_min=max_per_min)

    def acquire(self, category: Any = None, timeout: Optional[float] = None) -> bool:
        if category is None:
            category = FyersCallCategory.ORDER
        return self._gate.acquire(category=category, timeout=timeout)


def _cb_is_tripped(plane: Any = None) -> bool:
    """Check Fyers circuit breaker with fallback for 0-arg test doubles."""
    cb = _facade_circuit_breaker()
    if cb is None:
        return False
    if plane is None:
        return bool(cb.is_tripped())
    try:
        return bool(cb.is_tripped(plane))
    except TypeError:
        return bool(cb.is_tripped())


def _warn_circuit_breaker_open(op: str, target: str = "") -> None:
    now = time.time()
    last = _last_cb_warn_times.get(op, 0.0)
    if now - last >= 30.0:
        _last_cb_warn_times[op] = now
        tgt_str = f" for {target}" if target else ""
        logger.warning(
            f"[FyersAPI] Circuit breaker is OPEN. Suppressing {op}{tgt_str} (debounced 30s)."
        )
    else:
        logger.debug(f"[FyersAPI] Circuit breaker is OPEN. Suppressing {op} for {target}.")


def _is_real_sdk_method(sdk_obj: Any, method_name: str) -> bool:
    """Return True if method_name is a real SDK method or explicitly configured mock."""
    fn = getattr(sdk_obj, method_name, None)
    if not callable(fn):
        return False
    if hasattr(fn, "assert_called"):
        return getattr(fn, "side_effect", None) is not None or isinstance(
            getattr(fn, "return_value", None), dict
        )
    return True


def _is_real_fyers_model(sdk_obj: Any) -> bool:
    """Return True when sdk_obj is an authentic fyers_apiv3 SDK client instance."""
    mod = getattr(type(sdk_obj), "__module__", "")
    return isinstance(mod, str) and mod.startswith("fyers_apiv3")


def _log_rate_gate_denied(operation: str, *, default_level: int = logging.WARNING) -> None:
    """Log rate-gate denials at DEBUG when caused by expired thread scan deadline."""
    try:
        from market.fyers_rate_gate import get_thread_rate_deadline

        deadline = get_thread_rate_deadline()
        if deadline is not None and time.monotonic() >= deadline:
            logger.debug(
                f"[FyersAPI] Rate gate denied permit for {operation} (scan budget expired)."
            )
            return
    except Exception as e:
        logger.debug("[FyersAPI] Failed checking thread rate deadline for %s: %s", operation, e)
    logger.log(default_level, f"[FyersAPI] Rate gate denied permit for {operation}.")


class _FyersApiProbeNoiseFilter(logging.Filter):
    """Suppress expected SDK error logs during v2 probes or retryable attempt-1 buffering."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(_FYERS_SDK_TLS, "suppress_v2_probe_error", False):
            return False
        deferred = getattr(_FYERS_SDK_TLS, "deferred_sdk_records", None)
        if isinstance(deferred, list):
            deferred.append(record)
            return False
        return True


def _resolve_fyers_rest_timeout(url: str) -> tuple[float, float]:
    """Return explicit (connect, read) HTTP timeouts tuned per Fyers REST endpoint."""
    norm_url = str(url or "").lower()
    if "/history/fno/expired/" in norm_url:
        return (3.05, 25.0)
    if "/history" in norm_url:
        return (3.05, 18.0)
    return (3.05, 8.0)


def _replay_sdk_log_records(records: list[logging.LogRecord]) -> None:
    """Emit buffered FyersAPI SDK log records unchanged when a call fails non-transiently."""
    if not records:
        return
    sdk_logger = logging.getLogger("FyersAPI")
    prev_deferred = getattr(_FYERS_SDK_TLS, "deferred_sdk_records", None)
    _FYERS_SDK_TLS.deferred_sdk_records = None
    try:
        for rec in records:
            sdk_logger.handle(rec)
    finally:
        _FYERS_SDK_TLS.deferred_sdk_records = prev_deferred


def _attach_safe_json_hook(session: Any) -> None:
    """Attach an idempotent requests response hook so non-JSON error bodies never raise JSONDecodeError."""
    if session is None:
        return
    headers = getattr(session, "headers", None)
    if isinstance(headers, dict) or (hasattr(headers, "get") and hasattr(headers, "__setitem__")):
        try:
            cur_accept = str(headers.get("Accept") or "").strip()
            if not cur_accept or cur_accept == "*/*":
                headers["Accept"] = "application/json"
        except Exception as e:
            logger.debug("[FyersAPI] Unable to inspect/update Accept header on session: %s", e)
    hooks = getattr(session, "hooks", None)
    if not isinstance(hooks, dict):
        return
    resp_hooks = hooks.setdefault("response", [])
    if any(getattr(h, "_chanakya_safe_json_hook", False) for h in resp_hooks):
        return

    def _safe_json_response_hook(resp: Any, *args: Any, **kwargs: Any) -> Any:
        orig_json = getattr(resp, "json", None)
        if not callable(orig_json) or getattr(orig_json, "_chanakya_guarded_json", False):
            return resp

        def _guarded_json(**jkw: Any) -> Any:
            resp_headers = getattr(resp, "headers", {}) or {}
            status = int(getattr(resp, "status_code", 0) or -99)
            try:
                parsed = orig_json(**jkw)
                if isinstance(parsed, dict) and (
                    status in (429, 503)
                    or parsed.get("code") in (-429, 429, -360)
                    or parsed.get("s") == "error"
                ):
                    for hk in (
                        "Retry-After",
                        "X-Retry-After-Ms",
                        "retry-after",
                        "x-retry-after-ms",
                    ):
                        hv = resp_headers.get(hk)
                        if hv is not None and str(hv).strip():
                            parsed.setdefault(hk, str(hv).strip())
                return parsed
            except ValueError as json_err:
                ctype = str(resp_headers.get("content-type", "") or "").split(";")[0].strip()
                raw_text = str(getattr(resp, "text", "") or "")
                snippet = " ".join(raw_text[:120].split())
                msg = f"HTTP {status} non-JSON response ({ctype or 'empty'})"
                if snippet and not snippet.lstrip().startswith("<"):
                    msg = f"{msg}: {snippet}"
                err_payload = {
                    "s": "error",
                    "code": status,
                    "message": msg,
                    "_non_json_error": str(json_err),
                }
                for hk in ("Retry-After", "X-Retry-After-Ms", "retry-after", "x-retry-after-ms"):
                    hv = resp_headers.get(hk)
                    if hv is not None and str(hv).strip():
                        err_payload[hk] = str(hv).strip()
                return err_payload

        setattr(_guarded_json, "_chanakya_guarded_json", True)
        resp.json = _guarded_json
        return resp

    setattr(_safe_json_response_hook, "_chanakya_safe_json_hook", True)
    resp_hooks.append(_safe_json_response_hook)


class _ThreadLocalErrorResp(dict):
    """Thread-local dict view so FyersServiceSync error_resp mutations never race across workers."""

    def __init__(self, template: Optional[dict[str, Any]] = None) -> None:
        super().__init__(template or {"s": "error", "code": -99, "message": "Bad request"})
        self._template = dict(template or {"s": "error", "code": -99, "message": "Bad request"})
        self._tls = threading.local()

    def _local(self) -> dict[str, Any]:
        d = getattr(self._tls, "data", None)
        if d is None:
            d = dict(self._template)
            self._tls.data = d
        return d

    def __getitem__(self, key: Any) -> Any:
        return self._local()[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        self._local()[key] = value

    def get(self, key: Any, default: Any = None) -> Any:
        return self._local().get(key, default)

    def copy(self) -> dict[str, Any]:
        return dict(self._local())

    def to_dict(self) -> dict[str, Any]:
        return dict(self._local())


def _resolve_order_proxy_url() -> str:
    """Return optional static-IPv4 egress proxy URL dedicated to Fyers order TX calls."""
    return os.environ.get("FYERS_ORDER_PROXY_URL", "").strip()


def _patch_fyers_rest_service(fyers_obj: Any, *, proxy_url: Optional[str] = None) -> None:
    """Harden FyersModel.service REST transport: pool=32, default timeouts, safe JSON & optional TX proxy."""
    if fyers_obj is None:
        return
    try:
        from market.fyers_sdk_hardening import install_fyers_sdk_hardening

        install_fyers_sdk_hardening()
    except Exception as exc:
        logger.debug("[brokers.fyers] SDK hardening install skipped: %s", exc)
    sdk_logger = logging.getLogger("FyersAPI")
    if not any(isinstance(f, _FyersApiProbeNoiseFilter) for f in sdk_logger.filters):
        sdk_logger.addFilter(_FyersApiProbeNoiseFilter())
    service = getattr(fyers_obj, "service", None)
    session = getattr(service, "session", None) if service is not None else None
    clean_proxy = str(proxy_url or "").strip()
    if clean_proxy and session is not None:
        session.proxies = {"http": clean_proxy, "https": clean_proxy}
        session.trust_env = False
    if service is None or getattr(service, "_chanakya_rest_patched", False):
        return
    _attach_safe_json_hook(session)

    if session is not None:
        try:
            from requests.adapters import HTTPAdapter

            if not getattr(session, "_chanakya_pool_upgraded", False):
                adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
                if hasattr(session, "mount"):
                    session.mount("https://", adapter)
                    session.mount("http://", adapter)
                setattr(session, "_chanakya_pool_upgraded", True)
        except Exception as exc:
            logger.debug("[brokers.fyers] Session pool upgrade skipped: %s", exc)

        orig_request = getattr(session, "request", None)
        if callable(orig_request) and not getattr(orig_request, "_chanakya_timed", False):

            def _timed_request(*args: Any, **kwargs: Any) -> Any:
                if kwargs.get("timeout") is None:
                    target_url = kwargs.get("url")
                    if not target_url and len(args) > 1:
                        target_url = args[1]
                    kwargs["timeout"] = _resolve_fyers_rest_timeout(str(target_url or ""))
                return orig_request(*args, **kwargs)

            _timed_request._chanakya_timed = True  # type: ignore[attr-defined]
            session.request = _timed_request

    err_template = getattr(service, "error_resp", None)
    if isinstance(err_template, dict) and not isinstance(err_template, _ThreadLocalErrorResp):
        try:
            service.error_resp = _ThreadLocalErrorResp(err_template)
        except Exception as exc:
            logger.debug("[brokers.fyers] Thread-local error_resp wrap skipped: %s", exc)

    for method_name in ("get_call", "post_call", "delete_call", "patch_call"):
        orig_method = getattr(service, method_name, None)
        if not callable(orig_method):
            continue

        def _make_safe_call(fn: Any) -> Any:
            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                res = fn(*args, **kwargs)
                err_obj = getattr(service, "error_resp", None)
                if isinstance(res, _ThreadLocalErrorResp) or (
                    isinstance(res, dict) and err_obj is not None and res is err_obj
                ):
                    return dict(res.copy() if hasattr(res, "copy") else res)
                return res

            return _wrapped

        setattr(service, method_name, _make_safe_call(orig_method))
    setattr(service, "_chanakya_rest_patched", True)


def _get_sdk():
    """Lazy import fyers SDK."""
    try:
        from fyers_apiv3 import fyersModel

        return fyersModel
    except ImportError:
        raise RuntimeError("fyers-apiv3 not installed. Run:\n  pip install fyers-apiv3")


def _is_fyers_transport_error_resp(data: Any) -> bool:
    """True when FyersServiceSync returned its -99/'Bad request' catch-all on socket reset or timeout."""
    if not isinstance(data, dict):
        return False
    return (
        data.get("s") != "ok"
        and data.get("code") == -99
        and str(data.get("message", "")).strip().lower() == "bad request"
    )


def _call_sdk_read_with_transient_retry(call_fn: Any, *, delay_sec: float = 0.25) -> Any:
    """Execute an idempotent Fyers SDK read call with a single retry on transient transport errors."""
    sdk_logger = logging.getLogger("FyersAPI")
    if not any(isinstance(f, _FyersApiProbeNoiseFilter) for f in sdk_logger.filters):
        sdk_logger.addFilter(_FyersApiProbeNoiseFilter())

    prev_deferred = getattr(_FYERS_SDK_TLS, "deferred_sdk_records", None)
    deferred: list[logging.LogRecord] = []
    _FYERS_SDK_TLS.deferred_sdk_records = deferred
    try:
        res = call_fn()
    except (ConnectionError, TimeoutError, OSError) as first_exc:
        _FYERS_SDK_TLS.deferred_sdk_records = prev_deferred
        time.sleep(delay_sec)
        try:
            retry_res = call_fn()
        except Exception:
            _replay_sdk_log_records(deferred)
            raise
        if _is_fyers_transport_error_resp(retry_res):
            _replay_sdk_log_records(deferred)
        else:
            logger.debug("[FyersAPI] Recovered transient SDK exception on retry: %s", first_exc)
        return retry_res
    except Exception:
        _FYERS_SDK_TLS.deferred_sdk_records = prev_deferred
        _replay_sdk_log_records(deferred)
        raise

    _FYERS_SDK_TLS.deferred_sdk_records = prev_deferred
    if _is_fyers_transport_error_resp(res):
        time.sleep(delay_sec)
        try:
            retry_res = call_fn()
        except Exception:
            _replay_sdk_log_records(deferred)
            raise
        if not _is_fyers_transport_error_resp(retry_res):
            logger.debug(
                "[FyersAPI] Recovered transient SDK transport error (-99) on retry (%d deferred log(s)).",
                len(deferred),
            )
        return retry_res

    _replay_sdk_log_records(deferred)
    return res


def _is_fyers_auth_error(data: Any) -> bool:
    """Check if Fyers API response indicates an invalid, expired, or rejected session token."""
    if not isinstance(data, dict):
        return False
    code = data.get("code")
    msg = str(data.get("message", "")).lower()
    if code in (-8, -14, -15, -16, -17, 401):
        return True
    if code == 403 and msg.strip() != "bad request":
        return True
    return any(
        token_err in msg
        for token_err in (
            "could not authenticate",
            "authentication failed",
            "token is expired",
            "token expired",
            "valid token",
            "invalid token",
            "token is invalid",
            "token invalid or expired",
            "invalid or expired",
            "jwt expired",
            "signature has expired",
            "unauthorized",
        )
    )


def _extract_fyers_error_message(data: Any, default: str = "Unknown error") -> str:
    """Extract human-readable error message from Fyers SDK dicts or Cloudflare error JSON."""
    if not isinstance(data, dict):
        return str(data) if data not in (None, "") else default
    msg = str(data.get("message") or "").strip()
    if msg:
        return msg
    title = str(data.get("title") or "").strip()
    detail = str(data.get("detail") or "").strip()
    if title and detail:
        return f"{title} - {detail}"
    return title or detail or default


def _is_fyers_rate_limit_error(data: Any = None, err_msg: str = "") -> bool:
    """Check if Fyers API response or exception indicates HTTP 429 / Error Code -429 / -360 / CF 1015 throttling."""
    if isinstance(data, dict):
        code = data.get("code")
        status = data.get("status")
        err_code = data.get("error_code")
        err_name = str(data.get("error_name") or "").lower()
        if (
            code in (-429, -360, 429)
            or status == 429
            or err_code == 1015
            or err_name == "rate_limited"
        ):
            return True
    msg = (err_msg or _extract_fyers_error_message(data, default="")).lower()
    return any(
        token in msg
        for token in (
            "-429",
            "429",
            "-360",
            "rate limit",
            "api request limit",
            "plan limit",
            "5,000 requests",
            "500,000 requests",
            "too many requests",
            "blocked for the rest of the day",
            "more than 3 times",
        )
    )


def _is_fyers_transport_error(data: Any) -> bool:
    """Return True when fyers_apiv3 returns its SDK catch-all -99 or transient 5xx transport error."""
    if not isinstance(data, dict):
        return False
    code = data.get("code")
    if _is_fyers_auth_error(data):
        return False
    if code in (502, 503, 504):
        return True
    if code != -99:
        return False
    msg = str(data.get("message", "")).strip().lower()
    return (
        msg in ("bad request", "invalid input please check your input", "")
        or "non-json response" in msg
    )


def _extract_fy_id_from_token(token: str) -> Optional[str]:
    """Decode Fyers JWT payload locally to extract fy_id without any network call."""
    if not token or "." not in token:
        return None
    try:
        import base64

        parts = token.split(".")
        if len(parts) < 2:
            return None
        seg = parts[1] + ("=" * (-len(parts[1]) % 4))
        payload = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8"))
        fy_id = payload.get("fy_id") or payload.get("sub")
        if fy_id and str(fy_id).strip():
            return str(fy_id).strip()
    except Exception:
        return None
    return None


def _extract_retry_after_seconds(headers: Any) -> Optional[float]:
    """Parse Fyers X-Retry-After-Ms or Retry-After from HTTP headers or SDK error dicts."""
    if not headers:
        return None
    try:
        ms_raw = (
            headers.get("X-Retry-After-Ms")
            or headers.get("x-retry-after-ms")
            or headers.get("retry_after_ms")
            or headers.get("retryAfterMs")
        )
        if ms_raw is not None and str(ms_raw).strip():
            ms_val = float(ms_raw)
            if ms_val > 0:
                return max(0.5, ms_val / 1000.0)
        sec_raw = (
            headers.get("Retry-After")
            or headers.get("retry-after")
            or headers.get("retry_after")
            or headers.get("retry_after_sec")
            or headers.get("retryAfter")
        )
        if sec_raw is not None and str(sec_raw).strip():
            sec_val = float(sec_raw)
            if sec_val > 0:
                return sec_val
    except (TypeError, ValueError):
        return None
    return None


def _begin_fyers_inflight(category: FyersCallCategory) -> bool:
    """Acquire bounded concurrent HTTP socket slot if supported by active rate gate."""
    limiter = _facade_rate_limiter()
    begin_fn = getattr(limiter, "begin_inflight", None)
    if callable(begin_fn):
        try:
            return bool(begin_fn(category=category, timeout=1.5))
        except Exception:
            return False
    return False


def _end_fyers_inflight(
    category: FyersCallCategory,
    start_perf: float,
    *,
    acquired_inflight: bool,
    success: bool = True,
) -> None:
    """Release concurrent slot and feed RTT latency telemetry into FyersRateGate."""
    limiter = _facade_rate_limiter()
    rtt_ms = max(0.0, (time.perf_counter() - start_perf) * 1000.0)
    if acquired_inflight:
        end_fn = getattr(limiter, "end_inflight", None)
        if callable(end_fn):
            try:
                end_fn(category=category, rtt_ms=rtt_ms, success=success)
                return
            except Exception as exc:
                logger.debug(f"[brokers.fyers] end_inflight suppressed: {exc}")
    comp_fn = getattr(limiter, "record_completion", None)
    if callable(comp_fn):
        try:
            comp_fn(category=category, rtt_ms=rtt_ms, success=success)
        except Exception as exc:
            logger.debug(f"[brokers.fyers] record_completion suppressed: {exc}")


def _record_fyers_failure_if_applicable(
    data: Any = None,
    err_msg: str = "",
    default_status_code: int = 0,
    plane: Optional[CircuitPlane] = None,
    retry_after_sec: Optional[float] = None,
    micro_burst: Optional[bool] = None,
) -> bool:
    """Record auth, rate-limit (-429/429/-360), or SDK transport failures onto the scoped Fyers circuit breaker."""
    cb = _facade_circuit_breaker()
    raw_msg = err_msg or _extract_fyers_error_message(data)
    code = (
        (
            data.get("code")
            if data.get("code") is not None
            else data.get("status", default_status_code)
        )
        if isinstance(data, dict)
        else default_status_code
    )
    if retry_after_sec is None and isinstance(data, dict):
        retry_after_sec = _extract_retry_after_seconds(data)

    if _is_fyers_auth_error(data):
        cb.record_failure(status_code=code or -16, error_message=raw_msg, plane=plane)
        return True

    if _is_fyers_rate_limit_error(data, raw_msg):
        rate_code = code if code in (-429, -360, 429) else 429
        msg_lower = raw_msg.lower()
        eff_is_429 = bool(
            rate_code in (-429, 429)
            or "429" in raw_msg
            or "req/min" in msg_lower
            or "per-minute" in msg_lower
        )
        if micro_burst is None:
            eff_micro_burst = bool(
                rate_code == -360
                and not eff_is_429
                and plane
                in (CircuitPlane.SCREENERS, CircuitPlane.DATA_CHAIN, CircuitPlane.DATA_QUOTES)
            )
        else:
            eff_micro_burst = bool(micro_burst)
        cb.record_failure(
            status_code=rate_code,
            error_message=raw_msg,
            is_429=eff_is_429,
            retry_after_sec=retry_after_sec,
            plane=plane,
            micro_burst=eff_micro_burst,
        )
        return True

    if _is_fyers_transport_error(data):
        detail = raw_msg
        if isinstance(data, dict):
            alt_err = str(data.get("error") or data.get("detail") or "").strip()
            if alt_err and (not detail or detail.strip().lower() == "bad request"):
                detail = alt_err
        if not detail or detail.strip().lower() == "bad request":
            detail = "SDK transport/connectivity failure (see FyersAPI.log)"
        cb.record_failure(
            status_code=code if code in (502, 503, 504) else -99,
            error_message=f"Fyers SDK network/transport error ({code if code in (502, 503, 504) else -99}: {detail})",
            plane=plane,
        )
        return True

    return False


def _record_sdk_outcome(
    res: Any,
    *,
    plane: Optional[CircuitPlane] = CircuitPlane.EXECUTION,
) -> Any:
    """Record success or failure (-429/429/-360/auth/transport) uniformly for Fyers SDK calls."""
    if isinstance(res, dict) and res.get("s") == "ok":
        _facade_circuit_breaker().record_success(plane)
    elif isinstance(res, dict):
        err_msg = str(res.get("message") or res.get("error") or "")
        _record_fyers_failure_if_applicable(
            res, err_msg=err_msg, default_status_code=0, plane=plane
        )
    return res
