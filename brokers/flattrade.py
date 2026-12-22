"""Flattrade Pi Connect API adapter for ChanakyaTrade.

Provides automated headless authentication (TOTP + REST API) and unified
order routing, quote feeds, options chains, and portfolio tracking over Flattrade's
Noren-based Pi Connect OMS backend.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, quote, urlparse

import httpx

from brokers.base import (
    save_secure_token,
    BrokerAPI,
    Funds,
    Holding,
    OptionsContract,
    Order,
    OrderRequest,
    OrderResponse,
    Position,
    Quote,
    UserProfile,
)

logger = logging.getLogger("brokers.flattrade")
log = logger


def _log_flattrade_ws_notice(error: Any) -> None:
    """Log WebSocket transport errors cleanly, downgrading off-market transient resets to INFO."""
    err_str = str(error)
    err_lower = err_str.lower()
    if "1000" in err_str or "normally" in err_lower:
        log.info(f"[Flattrade] WebSocket notice: {error}")
        return
    is_transient_sock = any(
        sig in err_lower
        for sig in (
            "10054",
            "10060",
            "10061",
            "timed out",
            "forcibly closed",
            "connection is already closed",
        )
    )
    is_off_market = False
    if is_transient_sock:
        try:
            from market.calendar import is_market_open as _ft_mkt_open

            is_off_market = not _ft_mkt_open("NSE") and not _ft_mkt_open("MCX")
        except Exception as e_cal:
            log.debug(f"[Flattrade] Market-open check skipped: {e_cal}")
    if is_off_market:
        log.info(f"[Flattrade] WebSocket off-market notice: {error}")
    else:
        log.warning(f"[Flattrade] WebSocket notice: {error}")


from config.paths import app_data_path
from market.single_flight_cache import BoundedTTLCache


def _parse_flattrade_exd(raw_exd: Any) -> Any:
    """Parse Flattrade/ISO expiry strings like '29-DEC-2026' or '2026-12-15' into a date object, or None."""
    txt = str(raw_exd or "").strip().upper()
    if not txt:
        return None
    for fmt in ("%d-%b-%Y", "%d-%b-%y", "%d-%B-%Y", "%Y-%m-%d", "%d%b%y", "%d%b%Y"):
        try:
            return datetime.strptime(txt, fmt).date()
        except ValueError:
            continue
    return None


_FLATTRADE_EMBEDDED_EXD_RE = re.compile(r"(\d{2}[A-Z]{3}\d{2})")


def _extract_flattrade_option_expiry(row: dict[str, Any]) -> Any:
    """Extract actual expiry date from a Flattrade GetOptionChain/SearchScrip row without trusting caller input."""
    exd_d = _parse_flattrade_exd(row.get("exd"))
    if exd_d is not None:
        return exd_d
    tsym = str(row.get("tsym") or "").upper().strip()
    exch = str(row.get("exch") or "NSE").upper().strip()
    if tsym:
        m = _FLATTRADE_EMBEDDED_EXD_RE.search(tsym)
        if m:
            parsed_d = _parse_flattrade_exd(m.group(1))
            if parsed_d is not None:
                return parsed_d
        try:
            from market.instruments import parse_derivative_contract

            parsed = parse_derivative_contract(f"{exch}:{tsym}")
            if parsed and getattr(parsed, "expiry_date", None) is not None:
                return parsed.expiry_date
        except Exception as exc_pd:
            log.debug(f"[Flattrade] Derivative expiry parse skipped for {tsym}: {exc_pd}")
    dname = str(row.get("dname") or row.get("cname") or "").upper()
    if dname:
        m_dn = _FLATTRADE_EMBEDDED_EXD_RE.search(dname.replace(" ", ""))
        if m_dn:
            return _parse_flattrade_exd(m_dn.group(1))
    return None


def _match_flattrade_derivative_row(
    rows: list[dict[str, Any]], deriv: Any
) -> Optional[dict[str, Any]]:
    """Select the exact Flattrade SearchScrip row matching a parsed F&O contract."""
    if not rows or deriv is None:
        return None
    und_u = str(getattr(deriv, "underlying", "") or "").upper().strip()
    if not und_u:
        return None
    exp_d = getattr(deriv, "expiry_date", None)
    und_prefix_re = re.compile(rf"^{re.escape(und_u)}\d")

    def _row_matches_underlying(row: dict[str, Any]) -> bool:
        sym_u = str(row.get("symname") or "").upper().strip()
        tsym_u = str(row.get("tsym") or "").upper().strip()
        dname_u = str(row.get("dname") or "").upper().strip()
        if sym_u == und_u:
            return True
        if sym_u in ("", "BSXOPT", "BKXOPT", "BSXFUT", "BKXFUT"):
            return bool(und_prefix_re.match(tsym_u) or dname_u.startswith(f"{und_u} "))
        return False

    if getattr(deriv, "is_future", False):
        exact_date_match: Optional[dict[str, Any]] = None
        same_month_match: Optional[dict[str, Any]] = None
        tag_fallback: Optional[dict[str, Any]] = None
        exp_tag_u = str(getattr(deriv, "expiry_tag", "") or "").upper().strip()
        mon_abbr = exp_d.strftime("%b").upper() if exp_d is not None else ""
        for v in rows:
            if not _row_matches_underlying(v):
                continue
            optt_u = str(v.get("optt") or "").upper().strip()
            inst_u = str(v.get("instname") or "").upper().strip()
            tsym_u = str(v.get("tsym") or "").upper().strip()
            if not (
                optt_u == "XX"
                or inst_u.startswith("FUT")
                or tsym_u.endswith("F")
                or tsym_u.endswith("FUT")
            ):
                continue
            row_exp = _parse_flattrade_exd(v.get("exd"))
            if exp_d is not None and row_exp is not None:
                if row_exp == exp_d:
                    exact_date_match = v
                    break
                if (row_exp.year, row_exp.month) == (exp_d.year, exp_d.month):
                    if same_month_match is None:
                        same_month_match = v
            elif row_exp is None:
                if (mon_abbr and mon_abbr in tsym_u) or (exp_tag_u and exp_tag_u in tsym_u):
                    if tag_fallback is None:
                        tag_fallback = v
        return exact_date_match or same_month_match or tag_fallback

    if getattr(deriv, "is_option", False):
        opt_type = str(getattr(deriv, "contract_type", "") or "").upper().strip()
        strike_val = getattr(deriv, "strike", None)
        if not opt_type or strike_val is None:
            return None
        strike_f = float(strike_val)
        strike_str = (
            str(int(strike_f)) if strike_f.is_integer() else str(strike_f).rstrip("0").rstrip(".")
        )
        opt_letter = opt_type[0]
        for v in rows:
            if not _row_matches_underlying(v):
                continue
            optt_u = str(v.get("optt") or "").upper().strip()
            tsym_u = str(v.get("tsym") or "").upper().strip()
            dname_u = str(v.get("dname") or "").upper().strip()
            if optt_u != opt_type:
                continue
            strprc = v.get("strprc")
            strike_ok = False
            if strprc not in (None, "", 0, "0"):
                try:
                    strike_ok = abs(float(strprc) - strike_f) < 0.01
                except (TypeError, ValueError):
                    strike_ok = False
            if not strike_ok:
                strike_ok = (
                    tsym_u.endswith(f"{opt_letter}{strike_str}")
                    or tsym_u.endswith(f"{strike_str}{opt_type}")
                    or f" {strike_str} " in f" {dname_u} "
                )
            if not strike_ok:
                continue
            row_exp = _parse_flattrade_exd(v.get("exd"))
            if exp_d is not None and row_exp is not None and row_exp != exp_d:
                continue
            return v
    return None


def _build_flattrade_derivative_queries(deriv: Any) -> list[str]:
    """Generate Flattrade SearchScrip stext candidates from a parsed F&O contract."""
    if deriv is None:
        return []
    und_u = str(getattr(deriv, "underlying", "") or "").upper().strip()
    if not und_u:
        return []
    exp_d = getattr(deriv, "expiry_date", None)
    queries: list[str] = []
    if getattr(deriv, "is_future", False):
        if exp_d is not None:
            queries.append(f"{und_u} {exp_d.strftime('%b').upper()} FUT")
        queries.append(und_u)
    elif getattr(deriv, "is_option", False):
        strike_val = getattr(deriv, "strike", None)
        opt_type = str(getattr(deriv, "contract_type", "") or "").upper().strip()
        if strike_val is not None and opt_type:
            strike_f = float(strike_val)
            strike_str = (
                str(int(strike_f))
                if strike_f.is_integer()
                else str(strike_f).rstrip("0").rstrip(".")
            )
            queries.append(f"{und_u} {strike_str} {opt_type}")
        queries.append(und_u)
    return list(dict.fromkeys(q for q in queries if q))


TOKEN_FILE = app_data_path("flattrade.json")
DEFAULT_API_URL = "https://piconnect.flattrade.in/PiConnectAPI/"
DEFAULT_WS_URL = "wss://piconnect.flattrade.in/PiConnectWSAPI/"
AUTH_API_BASE = "https://authapi.flattrade.in"

_EXCHANGE_MAP = {
    "NSE": "NSE",
    "BSE": "BSE",
    "NFO": "NFO",
    "BFO": "BFO",
    "MCX": "MCX",
    "CDS": "CDS",
}
_PRODUCT_MAP = {"CNC": "C", "MIS": "I", "NRML": "M", "CO": "H", "BO": "B"}
_REV_PRODUCT_MAP = {v: k for k, v in _PRODUCT_MAP.items()}
_ORDER_TYPE_MAP = {"MARKET": "MKT", "LIMIT": "LMT", "SL": "SL-LMT", "SL-M": "SL-MKT"}
from config.constants import IST_ZONE as _IST

_FLATTRADE_RESOLVED_CACHE: BoundedTTLCache[str, Any] = BoundedTTLCache(
    ttl_seconds=None,
    max_size=4096,
    name="flattrade_resolved",
)
_FLATTRADE_FUT_TSYM_CACHE: dict[tuple[str, str, str], tuple[str, float]] = {}
_FLATTRADE_OC_NEG_CACHE: dict[tuple[str, str, str], tuple[float, int, str]] = {}
_REJECTED_TOKEN_SIG: dict[str, tuple[int, int, str]] = {}
_CACHE_LOCK = threading.Lock()


def _encode_jdata_form(body: dict[str, Any], token: str = "") -> str:
    """Encode Noren jData form body while escaping JSON delimiters (&, +, %, #) and token."""
    jdata_safe = (
        json.dumps(body, separators=(",", ":"))
        .replace("&", "\\u0026")
        .replace("+", "\\u002b")
        .replace("%", "\\u0025")
        .replace("#", "\\u0023")
    )
    raw = f"jData={jdata_safe}"
    if token:
        raw += f"&jKey={quote(token, safe='')}"
    return raw


def _put_resolved_cache_locked(key: str, value: Any) -> None:
    _FLATTRADE_RESOLVED_CACHE.set(key, value)


_FUT_TSYM_TTL_SEC = 3600.0
_GLOBAL_FT_AUTH_LOCK = threading.Lock()


def _compute_flattrade_ws_backoff(
    prev_backoff: float,
    opened_at: float,
    now_ts: float,
    gateway_err: bool,
    market_open: Optional[bool] = None,
) -> float:
    """Compute next WS reconnect wait (s): only reset to 3s after healthy open >=5s."""
    if opened_at > 0.0 and (now_ts - opened_at) >= 5.0 and not gateway_err:
        return 3.0
    if market_open is None:
        try:
            from market.calendar import is_market_open

            market_open = bool(is_market_open("NSE") or is_market_open("MCX"))
        except Exception as exc:
            logger.debug("[Flattrade] Market hours check fallback in WS backoff: %s", exc)
            market_open = True
    base = max(float(prev_backoff), 3.0)
    if gateway_err or not market_open:
        floor = 15.0 if gateway_err else 30.0
        return min(max(base * 2.0, floor), 300.0)
    return min(base * 1.5, 60.0)


_GLOBAL_FT_AUTH_BACKOFF_UNTIL: float = 0.0
_GLOBAL_FT_AUTH_LAST_ERROR: str = ""
_GLOBAL_FT_AUTH_LAST_WARN_TS: float = 0.0

from brokers.auth_backoff import (  # noqa: E402
    AuthBackoffStore as _AuthBackoffStore,
    compute_jittered_backoff as _compute_jittered_backoff,
    parse_retry_after_sec as _parse_retry_after_sec,
)

_FT_AUTH_BACKOFF = _AuthBackoffStore("flattrade")


def _reset_auth_backoff() -> None:
    global _GLOBAL_FT_AUTH_BACKOFF_UNTIL, _GLOBAL_FT_AUTH_LAST_ERROR, _GLOBAL_FT_AUTH_LAST_WARN_TS
    _GLOBAL_FT_AUTH_BACKOFF_UNTIL = 0.0
    _GLOBAL_FT_AUTH_LAST_ERROR = ""
    _GLOBAL_FT_AUTH_LAST_WARN_TS = 0.0
    _FT_AUTH_BACKOFF.reset()


def _get_ft_auth_backoff_remaining() -> float:
    return max(0.0, _GLOBAL_FT_AUTH_BACKOFF_UNTIL - time.time(), _FT_AUTH_BACKOFF.remaining())


def _record_ft_auth_failure(err_str: str) -> None:
    global _GLOBAL_FT_AUTH_BACKOFF_UNTIL, _GLOBAL_FT_AUTH_LAST_ERROR
    _GLOBAL_FT_AUTH_LAST_ERROR = err_str
    upper = err_str.upper()
    is_slow_or_block = any(
        tok in upper
        for tok in ("INVALID_IP", "INVALID_SESSION", "TIMED OUT", "TIMEOUT", "CONNECTION")
    )
    base_cd = 300.0 if is_slow_or_block else 60.0
    rem = _FT_AUTH_BACKOFF.record_failure(
        err_str,
        cooldown_sec=_compute_jittered_backoff(base_cd, 1, max_sec=600.0, max_exp=1),
    )
    _GLOBAL_FT_AUTH_BACKOFF_UNTIL = max(_GLOBAL_FT_AUTH_BACKOFF_UNTIL, time.time() + rem)


def _today_ist() -> str:
    return datetime.now(_IST).date().isoformat()


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _canonical_symbol(value: Any) -> str:
    """Convert a broker trading symbol to the platform's plain ticker form."""
    symbol = str(value or "").split(":", 1)[-1]
    return symbol[:-3] if symbol.upper().endswith("-EQ") else symbol


def extract_noren_depth_levels(
    raw: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse 5-level PiConnect/Noren depth keys (bp1..5, sp1..5) into canonical book levels."""
    bids: list[dict[str, Any]] = []
    asks: list[dict[str, Any]] = []
    for level in range(1, 6):
        bp = _num(raw.get(f"bp{level}"))
        bq = _int(raw.get(f"bq{level}"))
        bo = max(1, _int(raw.get(f"bo{level}"), 1))
        if bp > 0 and bq > 0:
            bids.append({"price": bp, "qty": bq, "quantity": bq, "orders": bo})

        sp = _num(raw.get(f"sp{level}"))
        sq = _int(raw.get(f"sq{level}"))
        so = max(1, _int(raw.get(f"so{level}"), 1))
        if sp > 0 and sq > 0:
            asks.append({"price": sp, "qty": sq, "quantity": sq, "orders": so})
    return bids, asks


class FlattradeAPI(BrokerAPI):
    """Flattrade Pi Connect REST adapter with headless TOTP auto-login."""

    def __init__(
        self,
        user_id: Optional[str] = None,
        password: Optional[str] = None,
        totp_secret: Optional[str] = None,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        api_url: Optional[str] = None,
        ws_url: Optional[str] = None,
        token_file: Optional[Path] = None,
    ) -> None:
        from config.credentials import get_credential

        self._explicit_creds = bool(
            user_id is not None
            or password is not None
            or totp_secret is not None
            or api_key is not None
            or api_secret is not None
        )
        self.user_id = (
            (
                user_id
                if user_id is not None
                else (
                    get_credential("FLATTRADE_USER_ID", secret=False, required=False)
                    or os.environ.get("FLATTRADE_USER_ID", "")
                )
            )
            .strip()
            .upper()
        )
        self._password = (
            password
            if password is not None
            else (
                get_credential("FLATTRADE_PASSWORD", secret=True, required=False)
                or os.environ.get("FLATTRADE_PASSWORD", "")
            )
        ).strip()
        self._totp_secret = (
            totp_secret
            if totp_secret is not None
            else (
                get_credential("FLATTRADE_TOTP_SECRET", secret=True, required=False)
                or os.environ.get("FLATTRADE_TOTP_SECRET", "")
            )
        ).strip()
        self._api_key = (
            api_key
            if api_key is not None
            else (
                get_credential("FLATTRADE_API_KEY", secret=False, required=False)
                or os.environ.get("FLATTRADE_API_KEY", "")
            )
        ).strip()
        self._api_secret = (
            api_secret
            if api_secret is not None
            else (
                get_credential("FLATTRADE_API_SECRET", secret=True, required=False)
                or os.environ.get("FLATTRADE_API_SECRET", "")
            )
        ).strip()

        self.api_url = (
            api_url if api_url is not None else os.environ.get("FLATTRADE_API_URL", DEFAULT_API_URL)
        ).rstrip("/") + "/"
        self.ws_url = (
            ws_url if ws_url is not None else os.environ.get("FLATTRADE_WS_URL", DEFAULT_WS_URL)
        )
        self.token_file = token_file or TOKEN_FILE
        self._token = ""
        self._token_date = ""
        self._token_updated_at: Optional[datetime] = None
        self._account_id = ""
        self._user_profile: Optional[UserProfile] = None
        self._instrument_cache: dict[str, dict[str, str]] = {}
        self._token_map: dict[str, str] = {}
        self._canonical_token_map: dict[str, str] = {}
        from market.symbol_facade import _FLATTRADE_INDEX_REGISTRY, _FYERS_INDEX_REGISTRY

        for sym, item in _FLATTRADE_INDEX_REGISTRY.items():
            tok = item.get("token")
            exch = item.get("exch", "NSE")
            tsym = item.get("tsym") or sym
            if tok:
                exch_tok = f"{exch}|{tok}"
                self._token_map[exch_tok] = tsym
                self._token_map.setdefault(str(tok), tsym)
                if sym in _FYERS_INDEX_REGISTRY:
                    self._canonical_token_map[exch_tok] = _FYERS_INDEX_REGISTRY[sym]
                    self._canonical_token_map.setdefault(str(tok), _FYERS_INDEX_REGISTRY[sym])
        from market.http_pool import get_cached_ssl_context

        self._client = httpx.Client(
            timeout=httpx.Timeout(10.0, connect=3.05),
            verify=get_cached_ssl_context(),
        )
        self._ws = None
        self._ws_connected: bool = False
        self._ws_thread: Optional[threading.Thread] = None
        self._ws_stop = threading.Event()
        self._ws_wake = threading.Event()
        self._subscriptions: set[str] = set()
        self._depth_subscriptions: set[str] = set()
        self._sub_lock = threading.Lock()
        self._ws_lock = threading.RLock()
        self._rest_executor = None
        self._ocq_sem = threading.Semaphore(2)

        self._load_token()

    def _get_rest_executor(self):
        """Return shared bounded I/O executor (SSOT)."""
        from engine.shared_executors import get_io_executor

        return get_io_executor()

    def _get_ocq_sem(self):
        sem = getattr(self, "_ocq_sem", None)
        if sem is None:
            sem = threading.Semaphore(2)
            self._ocq_sem = sem
        return sem

    @property
    def account_id(self) -> str:
        return self._account_id or self.user_id

    # ── Session persistence ──────────────────────────────────────────────

    @staticmethod
    def _is_past_daily_cutoff(updated_at_dt: Optional[datetime]) -> bool:
        """Return True if a same-day token was issued prior to today's 06:30 IST session reset."""
        if updated_at_dt is None:
            return False
        now_ist = datetime.now(_IST)
        tok_ist = (
            updated_at_dt.astimezone(_IST)
            if updated_at_dt.tzinfo is not None
            else updated_at_dt.replace(tzinfo=_IST)
        )
        today_reset = now_ist.replace(hour=6, minute=30, second=0, microsecond=0)
        latest_reset = today_reset if now_ist >= today_reset else today_reset - timedelta(days=1)
        return tok_ist < latest_reset

    def _load_token(self) -> bool:
        try:
            if not self.token_file.exists():
                return False
            st = self.token_file.stat()
            tf_key = str(self.token_file)
            today_str = _today_ist()
            rej = _REJECTED_TOKEN_SIG.get(tf_key)
            if rej == (st.st_mtime_ns, st.st_size, today_str):
                self._token = ""
                self._token_date = ""
                self._token_updated_at = None
                return False
            data = json.loads(self.token_file.read_text(encoding="utf-8"))
            token_date = data.get("token_date", "")
            if data.get("token") and token_date == today_str:
                parsed_updated_at: Optional[datetime] = None
                raw_upd = data.get("updated_at")
                if isinstance(raw_upd, str) and raw_upd.strip():
                    try:
                        parsed_updated_at = datetime.fromisoformat(raw_upd.replace("Z", "+00:00"))
                    except ValueError:
                        parsed_updated_at = None
                if self._is_past_daily_cutoff(parsed_updated_at):
                    _REJECTED_TOKEN_SIG[tf_key] = (st.st_mtime_ns, st.st_size, today_str)
                    log.info(
                        "[Flattrade] Cached token pre-dates 06:30 IST daily reset; requiring fresh session."
                    )
                    self._token = ""
                    self._token_date = ""
                    self._token_updated_at = None
                    return False
                _REJECTED_TOKEN_SIG.pop(tf_key, None)
                self._token = data["token"]
                self._token_date = token_date
                self._token_updated_at = parsed_updated_at
                self.user_id = data.get("user_id", self.user_id)
                self._account_id = data.get("account_id", self.user_id)
                self._user_profile = UserProfile(
                    user_id=self.user_id,
                    name=data.get("name", self.user_id),
                    email=data.get("email", ""),
                    broker="FLATTRADE",
                )
                return True
        except (OSError, ValueError, TypeError) as e_suppressed:
            logger.debug(f"[brokers.flattrade] Non-fatal token read error: {e_suppressed}")
        return False

    def _save_token(
        self, token: str, user_id: str, account_id: str = "", name: str = "", email: str = ""
    ) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        now_utc = datetime.now(timezone.utc)
        self._token = token
        self._token_date = _today_ist()
        self._token_updated_at = now_utc
        self.user_id = user_id
        self._account_id = account_id or user_id
        self._user_profile = UserProfile(
            user_id=self.user_id,
            name=name or self.user_id,
            email=email or "",
            broker="FLATTRADE",
        )
        save_secure_token(
            self.token_file,
            json.dumps(
                {
                    "token": self._token,
                    "token_date": self._token_date,
                    "user_id": self.user_id,
                    "account_id": self._account_id,
                    "name": self._user_profile.name,
                    "email": self._user_profile.email,
                    "updated_at": now_utc.isoformat(),
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def _ensure_credentials(self) -> None:
        """Dynamically reload credentials from environment or keychain if unpopulated."""
        if getattr(self, "_explicit_creds", False):
            return
        from config.credentials import get_credential

        if not self.user_id:
            self.user_id = (
                (
                    get_credential("FLATTRADE_USER_ID", secret=False, required=False)
                    or os.environ.get("FLATTRADE_USER_ID", "")
                )
                .strip()
                .upper()
            )
        if not self._password:
            self._password = (
                get_credential("FLATTRADE_PASSWORD", secret=True, required=False)
                or os.environ.get("FLATTRADE_PASSWORD", "")
            ).strip()
        if not self._totp_secret:
            self._totp_secret = (
                get_credential("FLATTRADE_TOTP_SECRET", secret=True, required=False)
                or os.environ.get("FLATTRADE_TOTP_SECRET", "")
            ).strip()
        if not self._api_key:
            self._api_key = (
                get_credential("FLATTRADE_API_KEY", secret=False, required=False)
                or os.environ.get("FLATTRADE_API_KEY", "")
            ).strip()
        if not self._api_secret:
            self._api_secret = (
                get_credential("FLATTRADE_API_SECRET", secret=True, required=False)
                or os.environ.get("FLATTRADE_API_SECRET", "")
            ).strip()

    def is_authenticated(self, headless_retry: bool = True) -> bool:
        if (
            self._token
            and self._token_date == _today_ist()
            and not self._is_past_daily_cutoff(getattr(self, "_token_updated_at", None))
        ):
            return True
        # Try reloading token file from disk if date changed or external login occurred
        if self._load_token():
            return True
        if not headless_retry:
            return False
        self._ensure_credentials()
        # If token expired or not for today, but headless credentials exist, auto-authenticate
        if (
            self.user_id
            and self._password
            and self._totp_secret
            and self._api_key
            and self._api_secret
        ):
            now = time.time()
            with _GLOBAL_FT_AUTH_LOCK:
                if (
                    self._token
                    and self._token_date == _today_ist()
                    and not self._is_past_daily_cutoff(getattr(self, "_token_updated_at", None))
                ) or self._load_token():
                    return True
                rem = _get_ft_auth_backoff_remaining()
                if rem > 0:
                    global _GLOBAL_FT_AUTH_LAST_WARN_TS
                    if now - _GLOBAL_FT_AUTH_LAST_WARN_TS >= 120.0:
                        _GLOBAL_FT_AUTH_LAST_WARN_TS = now
                        log.debug(
                            f"[Flattrade] Headless auto-login in cooldown ({rem:.0f}s remaining): {_GLOBAL_FT_AUTH_LAST_ERROR}"
                        )
                    return False
                try:
                    log.info("[Flattrade] Auto-authenticating via headless TOTP flow...")
                    self.complete_login()
                    return bool(self._token and self._token_date == _today_ist())
                except Exception as e_login:
                    err_str = str(e_login)
                    if _get_ft_auth_backoff_remaining() <= 0:
                        _record_ft_auth_failure(err_str)
                    log.warning(f"[Flattrade] Headless auto-login attempt failed: {err_str}")
                    return False
        return False

    def get_login_url(self) -> str:
        api_key = self._api_key or os.environ.get("FLATTRADE_API_KEY", "")
        return (
            f"https://auth.flattrade.in/?app_key={api_key}"
            if api_key
            else "https://wall.flattrade.in/"
        )

    # ── Headless Auto-Login (TOTP + REST Handshake) ──────────────────────

    def complete_login(self, **kwargs) -> UserProfile:
        """
        Executes a 100% headless automated login using User ID, Password, TOTP,
        API Key, and API Secret via Flattrade's auth API.
        Protected by in-process + cross-process locks and persisted auth backoff.
        """
        from config.paths import app_data_path
        from engine.file_lock import file_lock

        self._ensure_credentials()
        with _GLOBAL_FT_AUTH_LOCK, file_lock(app_data_path("flattrade_auth_login"), timeout_s=15.0):
            force_refresh = bool(kwargs.get("force_refresh", False))
            if not force_refresh and self._load_token():
                profile = self._user_profile or self.get_profile()
                _reset_auth_backoff()
                return profile
            rem = _get_ft_auth_backoff_remaining()
            if not force_refresh and rem > 0:
                raise RuntimeError(
                    f"Flattrade auto-login in cooldown ({rem:.0f}s remaining): {_GLOBAL_FT_AUTH_LAST_ERROR}"
                )
            try:
                return self._complete_login_locked(**kwargs)
            except Exception as e_login:
                _record_ft_auth_failure(str(e_login))
                raise

    def _complete_login_locked(self, **kwargs) -> UserProfile:
        user_id = (kwargs.get("user_id") or self.user_id).strip().upper()
        password = kwargs.get("password") or self._password
        totp_secret = kwargs.get("totp_secret") or self._totp_secret
        api_key = kwargs.get("api_key") or self._api_key
        api_secret = kwargs.get("api_secret") or self._api_secret

        if not all((user_id, password, api_key, api_secret)):
            raise RuntimeError(
                "Flattrade credentials incomplete. Required in .env: "
                "FLATTRADE_USER_ID, FLATTRADE_PASSWORD, FLATTRADE_API_KEY, FLATTRADE_API_SECRET."
            )

        factor2 = kwargs.get("two_fa", "")
        if not factor2 and totp_secret:
            try:
                import pyotp

                factor2 = pyotp.TOTP(totp_secret.strip()).now()
            except ImportError as exc:
                raise RuntimeError(
                    "pyotp is required for Flattrade TOTP login. Run: pip install pyotp"
                ) from exc
        if not factor2:
            raise RuntimeError(
                "Flattrade requires FLATTRADE_TOTP_SECRET to generate automated 2FA code."
            )

        auth_headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://auth.flattrade.in",
            "Referer": f"https://auth.flattrade.in/?app_key={api_key}",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }

        _orig_httpx_post = getattr(httpx.post, "__qualname__", "") == "post"
        _auth_post = (
            self._client.post
            if (_orig_httpx_post and type(httpx.post).__name__ == "function")
            else httpx.post
        )

        # Step 1: Request Session ID (SID)
        try:
            r_sid = _auth_post(f"{AUTH_API_BASE}/auth/session", headers=auth_headers, timeout=15.0)
            r_sid.raise_for_status()
            sid = r_sid.text.strip()
        except Exception as e:
            raise RuntimeError(f"Flattrade session initialization failed: {e}") from e

        # Step 2: Authenticate User & TOTP
        pwd_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()
        auth_payload = {
            "UserName": user_id,
            "Password": pwd_hash,
            "PAN_DOB": factor2,
            "App": "",
            "ClientID": "",
            "Key": "",
            "APIKey": api_key,
            "Sid": sid,
            "Rd": "",
            "Override": "Y",
            "Source": "AUTHPAGE",
        }

        try:
            r_auth = _auth_post(
                f"{AUTH_API_BASE}/ftauth", json=auth_payload, headers=auth_headers, timeout=25.0
            )
            r_auth.raise_for_status()
            auth_data = r_auth.json()
        except Exception as e:
            raise RuntimeError(f"Flattrade ftauth request failed: {e}") from e

        emsg = auth_data.get("emsg", "")
        redirect_url = auth_data.get("RedirectURL", "")
        if emsg:
            raise RuntimeError(f"Flattrade authentication rejected: {emsg}")
        if not redirect_url:
            raise RuntimeError(f"Flattrade returned empty redirect URL: {auth_data}")

        # Step 3: Extract authorization request_code from redirect URL
        parsed = urlparse(redirect_url)
        params = parse_qs(parsed.query)
        code = params.get("code", [None])[0] or params.get("request_code", [None])[0]
        if not code:
            raise RuntimeError(f"Flattrade auth code not found in redirect URL: {redirect_url}")

        # Step 4: Exchange request_code for session token
        token_hash = hashlib.sha256(f"{api_key}{code}{api_secret}".encode("utf-8")).hexdigest()
        token_payload = {
            "api_key": api_key,
            "request_code": code,
            "api_secret": token_hash,
        }

        try:
            r_token = _auth_post(
                f"{AUTH_API_BASE}/trade/apitoken",
                json=token_payload,
                headers=auth_headers,
                timeout=25.0,
            )
            r_token.raise_for_status()
            token_data = r_token.json()
        except Exception as e:
            raise RuntimeError(f"Flattrade token exchange failed: {e}") from e

        if token_data.get("stat") != "Ok" or not token_data.get("token"):
            err = token_data.get("emsg", token_data.get("error", "Unknown token error"))
            raise RuntimeError(f"Flattrade token exchange rejected: {err}")

        session_token = str(token_data["token"])
        self._token = session_token
        self._token_date = _today_ist()
        self.user_id = user_id
        self._user_profile = None
        profile = self.get_profile()
        self._save_token(
            token=session_token,
            user_id=user_id,
            account_id=self._account_id,
            name=profile.name,
            email=profile.email,
        )
        _reset_auth_backoff()
        log.info(f"[Flattrade] Automated TOTP login successful for user {user_id}")
        return profile

    def logout(self) -> None:
        self.stop_websocket()
        if self._token:
            try:
                self._post("Logout", {"uid": self.user_id})
            except Exception as e_suppressed:
                logger.debug(f"[brokers.flattrade] Non-fatal logout error: {e_suppressed}")
        self._token = ""
        self._token_date = ""
        self._token_updated_at: Optional[datetime] = None
        self._account_id = ""
        self._user_profile = None
        try:
            if self.token_file.exists():
                self.token_file.unlink()
        except OSError as e_suppressed:
            logger.debug(f"[brokers.flattrade] Non-fatal token file unlink error: {e_suppressed}")
        if hasattr(self, "_client") and self._client is not None:
            try:
                self._client.close()
            except Exception as e_suppressed:
                logger.debug(f"[brokers.flattrade] Non-fatal client close error: {e_suppressed}")

    def close(self) -> None:
        self.logout()

    # ── Wire Protocol ────────────────────────────────────────────────────

    def _post(self, endpoint: str, payload: dict[str, Any], *, authenticated: bool = True) -> Any:
        if authenticated and not self.is_authenticated():
            raise RuntimeError(
                "Flattrade session is missing or expired and auto-login is unavailable; "
                "please configure credentials in .env"
            )

        body = dict(payload)
        body.setdefault("uid", self.user_id)
        used_token = ""
        if authenticated:
            if not self._token:
                if not self._load_token():
                    raise PermissionError(
                        f"[Flattrade] Broker unauthenticated for {endpoint}. Please log in."
                    )
            used_token = self._token
        raw_body = _encode_jdata_form(body, used_token if authenticated else "")

        # Rate Governor pacing (fail-closed outside explicit ORDER priority to prevent 429 storms)
        gate = None
        try:
            from market.flattrade_rate_gate import FlattradeCallCategory, get_flattrade_rate_gate

            category = FlattradeCallCategory.SCANNER_QUOTE
            if endpoint in ("PlaceOrder", "ModifyOrder", "CancelOrder", "ExitSnoOrder"):
                category = FlattradeCallCategory.ORDER
            elif endpoint in (
                "GetPositions",
                "PositionBook",
                "OrderBook",
                "TradeBook",
                "SingleOrdHist",
                "Holdings",
                "Limits",
            ):
                category = FlattradeCallCategory.URGENT_QUOTE
            elif endpoint in ("GetQuotes", "Touchline"):
                category = FlattradeCallCategory.SCANNER_QUOTE
            elif endpoint in ("GetTPSeries", "TPSeries", "EODChartData"):
                category = FlattradeCallCategory.HISTORICAL
            elif endpoint in ("GetSecurityInfo", "SearchScrip", "GetOptionChain"):
                category = FlattradeCallCategory.DEPTH

            gate = get_flattrade_rate_gate()
            if category == FlattradeCallCategory.ORDER:
                gate_timeout = 5.0
            elif category == FlattradeCallCategory.URGENT_QUOTE:
                gate_timeout = 8.0
            elif category == FlattradeCallCategory.HISTORICAL:
                gate_timeout = 20.0
            elif category == FlattradeCallCategory.DEPTH:
                gate_timeout = 8.0
            else:
                gate_timeout = 12.0
            acquired = gate.acquire(category=category, timeout=gate_timeout)
        except Exception as e_gate:
            log.warning(f"[Flattrade] Rate gate error for {endpoint} (failing closed): {e_gate}")
            acquired = False
            category = None

        if not acquired:
            cat_lbl = category.name if category is not None else "RATE_GATE_UNAVAILABLE"
            msg = f"[Flattrade] Rate gate wait timed out/failed for {endpoint} ({cat_lbl})"
            log.warning(msg)
            raise TimeoutError(msg)

        is_order_mutation = endpoint in (
            "PlaceOrder",
            "ModifyOrder",
            "CancelOrder",
            "ExitSnoOrder",
            "Logout",
        )
        req_headers = {"Content-Type": "application/x-www-form-urlencoded"}
        response = None
        for attempt in range(2):
            try:
                response = self._client.post(
                    f"{self.api_url}{endpoint}",
                    content=raw_body,
                    headers=req_headers,
                )
            except (httpx.ConnectTimeout, httpx.ConnectError) as exc_conn:
                if not is_order_mutation and attempt == 0:
                    delay_s = _compute_jittered_backoff(
                        0.45, 1, max_sec=1.0, max_exp=0, jitter_frac=0.5
                    )
                    log.debug(
                        "[Flattrade] Transient connect failure on %s (%s); retrying once in %.2fs",
                        endpoint,
                        exc_conn,
                        delay_s,
                    )
                    time.sleep(delay_s)
                    continue
                raise
            if response.status_code == 429:
                retry_hint = _parse_retry_after_sec(response, min_sec=1.5, max_sec=65.0)
                if gate is not None:
                    gate.notify_rate_limited(retry_hint if retry_hint is not None else 4.0)
                break
            if not is_order_mutation and attempt == 0 and response.status_code in (502, 503, 504):
                delay_s = _compute_jittered_backoff(
                    0.45, 1, max_sec=1.2, max_exp=0, jitter_frac=0.5
                )
                log.debug(
                    "[Flattrade] Transient HTTP %s on %s; retrying once in %.2fs",
                    response.status_code,
                    endpoint,
                    delay_s,
                )
                time.sleep(delay_s)
                continue
            break
        assert response is not None
        if response.status_code < 400 and gate is not None and hasattr(gate, "record_success"):
            gate.record_success()
        if endpoint == "SearchScrip" and response.status_code == 404:
            return {"stat": "Ok", "values": []}

        def _retry_after_reauth(reason: str) -> dict[str, Any]:
            log.info(
                f"[Flattrade] Session expired during {endpoint} ({reason}). Reloading/re-authenticating and retrying once..."
            )
            with _GLOBAL_FT_AUTH_LOCK:
                if not self._token or self._token == used_token:
                    self._token = ""
                    if not (self._load_token() and self._token != used_token):
                        self.complete_login()
            body["uid"] = self.user_id
            retry_raw = _encode_jdata_form(body, self._token)
            r2 = self._client.post(
                f"{self.api_url}{endpoint}",
                content=retry_raw,
                headers=req_headers,
            )
            r2.raise_for_status()
            res2 = r2.json()
            if isinstance(res2, dict) and str(res2.get("stat", "")).lower() in ("ok", "success"):
                return res2
            msg2 = (
                res2.get("emsg") or res2.get("error")
                if isinstance(res2, dict)
                else type(res2).__name__
            )
            raise RuntimeError(f"Flattrade {endpoint} retry failed: {msg2}")

        if response.status_code == 401 and authenticated:
            if (
                self.user_id
                and self._password
                and self._totp_secret
                and self._api_key
                and self._api_secret
            ):
                return _retry_after_reauth("HTTP 401")
        response.raise_for_status()
        try:
            result = response.json()
        except ValueError as exc:
            raise RuntimeError(f"Flattrade returned invalid JSON for {endpoint}") from exc

        if isinstance(result, list):
            error_rows = [
                row
                for row in result
                if isinstance(row, dict)
                and str(row.get("stat", "Ok")).lower() not in ("ok", "success")
            ]
            if error_rows:
                result = error_rows[0]
            else:
                return result

        if not isinstance(result, dict):
            raise RuntimeError(f"Flattrade returned unexpected response type for {endpoint}")

        if str(result.get("stat", "")).lower() not in ("ok", "success"):
            message = result.get("emsg") or result.get("error") or "unknown broker error"
            if "session" in str(message).lower() or "invalid session" in str(message).lower():
                if (
                    authenticated
                    and self.user_id
                    and self._password
                    and self._totp_secret
                    and self._api_key
                    and self._api_secret
                ):
                    try:
                        return _retry_after_reauth(str(message))
                    except Exception as e_retry:
                        log.warning(
                            f"[Flattrade] Auto-retry after re-auth failed for {endpoint}: {e_retry}"
                        )
            raise RuntimeError(f"Flattrade {endpoint} failed: {message}")
        return result

    @staticmethod
    def _is_no_data_error(exc: Exception) -> bool:
        """Noren returns stat=Not_Ok with 'no data' when a book or chart range is empty."""
        return "no data" in str(exc).lower()

    @staticmethod
    def _rows(result: Any, *keys: str) -> list[dict[str, Any]]:
        """Normalize Noren's endpoint-dependent list/dict/JSON-string response shapes."""
        if isinstance(result, list):
            parsed: list[dict[str, Any]] = []
            for row in result:
                if isinstance(row, str):
                    try:
                        row = json.loads(row)
                    except ValueError:
                        continue
                if isinstance(row, dict) and str(row.get("stat", "Ok")).lower() in (
                    "ok",
                    "success",
                ):
                    parsed.append(row)
            return parsed
        if isinstance(result, dict):
            for key in keys:
                rows = result.get(key)
                if isinstance(rows, list):
                    if key == "exch_tsym" and any(
                        result.get(field) is not None for field in ("holdqty", "qty", "upldprc")
                    ):
                        return [result]
                    return [row for row in rows if isinstance(row, dict)]
            return [result] if result.get("tsym") or result.get("token") else []
        return []

    # ── Account ──────────────────────────────────────────────────────────

    def get_profile(self) -> UserProfile:
        if self._user_profile:
            return self._user_profile
        if not self.is_authenticated():
            raise RuntimeError("Flattrade broker not authenticated")
        try:
            res = self._post("UserDetails", {})
            self._account_id = str(res.get("actid") or self.user_id)
            self._user_profile = UserProfile(
                user_id=self.user_id,
                name=str(res.get("uname") or self.user_id),
                email=str(res.get("email") or ""),
                broker="FLATTRADE",
            )
            return self._user_profile
        except Exception:
            self._user_profile = UserProfile(self.user_id, self.user_id, "", "FLATTRADE")
            return self._user_profile

    def get_funds(self) -> Funds:
        result = self._post("Limits", {"actid": self.account_id})
        available = _num(result.get("cash", result.get("payin", result.get("cashavailable"))))
        used = _num(result.get("marginused", result.get("marginusedamount", 0)))
        return Funds(available_cash=available, used_margin=used, total_balance=available + used)

    def get_holdings(self) -> list[Holding]:
        try:
            result = self._post("Holdings", {"prd": "C", "actid": self.account_id})
        except RuntimeError as exc:
            if self._is_no_data_error(exc):
                return []
            raise
        rows = self._rows(result, "exch_tsym", "values", "holdings")
        holdings: list[Holding] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            contract = (
                (row.get("exch_tsym") or [{}])[0] if isinstance(row.get("exch_tsym"), list) else row
            )
            qty = _int(row.get("holdqty", row.get("qty", 0)))
            avg = _num(row.get("upldprc", row.get("avgprc", 0)))
            ltp = _num(row.get("lp", row.get("last_price", avg)))
            holdings.append(
                Holding(
                    symbol=_canonical_symbol(contract.get("tsym") or row.get("tsym")),
                    exchange=str(contract.get("exch") or "NSE"),
                    quantity=qty,
                    avg_price=avg,
                    last_price=ltp,
                    pnl=round((ltp - avg) * qty, 2),
                    pnl_pct=round(((ltp / avg) - 1) * 100, 4) if avg else 0.0,
                )
            )
        return holdings

    def get_positions(self) -> list[Position]:
        try:
            result = self._post("PositionBook", {"actid": self.account_id})
        except RuntimeError as exc:
            if self._is_no_data_error(exc):
                return []
            raise
        rows = self._rows(result, "values", "position", "positions")
        positions: list[Position] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            qty = _int(row.get("netqty", row.get("qty", 0)))
            positions.append(
                Position(
                    symbol=str(row.get("tsym") or ""),
                    exchange=str(row.get("exch") or "NSE"),
                    product=_REV_PRODUCT_MAP.get(
                        str(row.get("prd") or ""), str(row.get("prd") or "")
                    ),
                    quantity=qty,
                    avg_price=_num(row.get("netavgprc", row.get("avgprc", 0))),
                    last_price=_num(row.get("lp", row.get("lastprc", 0))),
                    pnl=_num(row.get("urmtom", 0)) + _num(row.get("rpnl", 0)),
                    instrument_type="CE"
                    if str(row.get("optt", "")).upper() == "CE"
                    else ("PE" if str(row.get("optt", "")).upper() == "PE" else "EQ"),
                    expiry=str(row.get("exd") or "") or None,
                    strike=_num(row.get("strprc"), 0) or None,
                    lot_size=_int(row.get("ls"), 1),
                )
            )
        return positions

    # ── Instruments & Quotes ─────────────────────────────────────────────

    def _resolve_instrument(self, instrument: str) -> dict[str, str]:
        exchange, symbol = instrument.split(":", 1) if ":" in instrument else ("NSE", instrument)
        key = f"{exchange.upper()}:{symbol.upper()}"
        with _CACHE_LOCK:
            cached = _FLATTRADE_RESOLVED_CACHE.get(key)
            if cached is not None:
                if isinstance(cached, tuple) and len(cached) == 2:
                    neg_ts, neg_val = cached
                    if neg_val is None and (time.time() - neg_ts) < 60.0:
                        raise RuntimeError(
                            f"Flattrade could not resolve instrument {instrument} (cached negative)"
                        )
                    _FLATTRADE_RESOLVED_CACHE.invalidate(key)
                else:
                    return cached
        if key in self._instrument_cache:
            with _CACHE_LOCK:
                _put_resolved_cache_locked(key, self._instrument_cache[key])
            return self._instrument_cache[key]

        # 1. Official Index SSOT: Map indices to exact exchange tokens instantly (0ms)
        from market.symbol_facade import _FLATTRADE_INDEX_REGISTRY, get_symbol_facade

        facade = get_symbol_facade()
        canonical = facade.to_canonical(symbol)
        if canonical in _FLATTRADE_INDEX_REGISTRY:
            resolved = dict(_FLATTRADE_INDEX_REGISTRY[canonical])
            with _CACHE_LOCK:
                _put_resolved_cache_locked(key, resolved)
            self._instrument_cache[key] = resolved
            return resolved

        # Derivative Contract resolution: route NSE/BSE options and futures to NFO/BFO
        req_exch = exchange.upper()
        deriv = None
        try:
            from market.instruments import parse_derivative_contract

            deriv = parse_derivative_contract(symbol)
            if deriv and (deriv.is_option or deriv.is_future):
                if req_exch in ("NSE", "NFO"):
                    req_exch = "NFO"
                elif req_exch in ("BSE", "BFO"):
                    req_exch = "BFO"
                elif req_exch == "MCX":
                    req_exch = "MCX"
                elif req_exch == "CDS":
                    req_exch = "CDS"
            else:
                req_exch = _EXCHANGE_MAP.get(req_exch, req_exch)
        except Exception:
            req_exch = _EXCHANGE_MAP.get(req_exch, req_exch)

        result = self._post(
            "SearchScrip",
            {
                "exch": req_exch,
                "stext": symbol.upper(),
            },
        )
        values = result.get("values") or []

        def _find_exact_match(rows: list[dict[str, Any]], *names: str) -> Optional[dict[str, Any]]:
            valid_targets: set[str] = set()
            valid_base: set[str] = set()
            for nm in names:
                u = str(nm or "").upper().strip()
                if not u:
                    continue
                b = u[:-3] if u.endswith("-EQ") else u
                valid_base.add(b)
                valid_targets.update({u, b, f"{b}-EQ"})
            for v in rows:
                tsym_u = str(v.get("tsym", "")).upper().strip()
                sym_u = str(v.get("symname", "")).upper().strip()
                cname_u = str(v.get("cname", "")).upper().strip()
                if tsym_u in valid_targets or sym_u in valid_base or cname_u in valid_base:
                    return v
            return None

        exact = _find_exact_match(values, symbol, canonical)
        if exact is None and deriv is not None and (deriv.is_option or deriv.is_future):
            exact = _match_flattrade_derivative_row(values, deriv)
            if exact is None:
                for q_stext in _build_flattrade_derivative_queries(deriv):
                    if q_stext.upper() == symbol.upper():
                        continue
                    try:
                        d_res = self._post(
                            "SearchScrip",
                            {"exch": req_exch, "stext": q_stext},
                        )
                        d_rows = d_res.get("values") or []
                        exact = _match_flattrade_derivative_row(d_rows, deriv)
                        if exact is not None:
                            break
                        if d_rows and not values:
                            values = d_rows
                    except Exception as exc_dr:
                        log.debug(
                            f"[Flattrade] Derivative SearchScrip failed for {q_stext}: {exc_dr}"
                        )
        if exact is None:
            _ft_aliases = {
                "LTIM": "LTM",
                "LTI": "LTM",
                "MINDTREE": "LTM",
                "CADILAHC": "ZYDUSLIFE",
                "MOTHERSUMI": "MOTHERSON",
                "SRTRANSFIN": "SHRIRAMFIN",
                "ADANITRANS": "ADANIENSOL",
                "IDFC": "IDFCFIRSTB",
                "MCDOWELL-N": "UNITDSPR",
            }
            sym_base = symbol.upper().removesuffix("-EQ").strip()
            alias_sym = _ft_aliases.get(sym_base) or (canonical if canonical != sym_base else None)
            if alias_sym and alias_sym != sym_base:
                try:
                    alias_res = self._post(
                        "SearchScrip",
                        {"exch": req_exch, "stext": alias_sym.upper()},
                    )
                    exact = _find_exact_match(
                        alias_res.get("values") or [], alias_sym, symbol, canonical
                    )
                except Exception as exc_al:
                    log.debug(f"[Flattrade] Alias SearchScrip failed for {alias_sym}: {exc_al}")
        if exact is None:
            with _CACHE_LOCK:
                _put_resolved_cache_locked(key, (time.time(), None))
            if not values:
                raise RuntimeError(f"Flattrade could not resolve instrument {instrument}")
            raise RuntimeError(
                f"Flattrade could not resolve exact instrument {instrument} "
                f"(rejected ambiguous candidates: {[str(v.get('tsym', '')) for v in values[:3]]})"
            )
        resolved = {
            "exch": str(exact.get("exch") or exchange.upper()),
            "token": str(exact.get("token") or ""),
            "tsym": str(exact.get("tsym") or symbol.upper()),
        }
        if not resolved["token"]:
            with _CACHE_LOCK:
                _put_resolved_cache_locked(key, (time.time(), None))
            raise RuntimeError(f"Flattrade instrument lookup omitted token for {instrument}")

        with _CACHE_LOCK:
            _put_resolved_cache_locked(key, resolved)

        lot_size = _int(exact.get("ls"), 0)
        tick_size = _num(exact.get("ti"), 0.0)
        if resolved["exch"] in {"NFO", "BFO"} and lot_size > 0 and tick_size > 0:
            try:
                from market.instrument_master import upsert_verified_contract

                upsert_verified_contract(
                    lookup_symbol=instrument,
                    provider="flattrade",
                    provider_symbol=resolved["tsym"],
                    provider_token=resolved["token"],
                    exchange=resolved["exch"],
                    segment="FNO",
                    lot_size=lot_size,
                    tick_size=tick_size,
                    expiry_date=str(exact.get("exd") or "") or None,
                )
            except Exception:
                log.warning("Could not persist verified Flattrade contract metadata", exc_info=True)
        with _CACHE_LOCK:
            inst_cache = getattr(self, "_instrument_cache", None)
            if inst_cache is None:
                inst_cache = {}
                self._instrument_cache = inst_cache
            inst_cache[key] = resolved
            tok = str(resolved["token"])
            exch_res = resolved["exch"]
            exch_tok = f"{exch_res}|{tok}"
            tok_map = getattr(self, "_token_map", None)
            if tok_map is None:
                tok_map = {}
                self._token_map = tok_map
            tok_map[exch_tok] = resolved["tsym"]
            tok_map.setdefault(tok, resolved["tsym"])
            try:
                canon_ws = facade.to_fyers(instrument) if deriv is None else key
            except Exception:
                canon_ws = key
            canon_map = getattr(self, "_canonical_token_map", None)
            if canon_map is None:
                canon_map = {}
                self._canonical_token_map = canon_map
            canon_map[exch_tok] = canon_ws
            canon_map.setdefault(tok, canon_ws)
        try:
            facade.register_token_symbol(tok, resolved["tsym"], exch_res, provider="flattrade")
        except Exception as e_reg:
            log.debug(f"[Flattrade] Token registration failed for {tok}: {e_reg}")
        return resolved

    def get_symbol_for_token(self, token: str, exch: Optional[str] = None) -> Optional[str]:
        """Reverse token resolution: returns trading symbol for a given exchange token."""
        if not token:
            return None
        tok_str = str(token).strip()
        with _CACHE_LOCK:
            tok_map = getattr(self, "_token_map", None) or {}
            if exch:
                k = f"{exch.upper()}|{tok_str}"
                if k in tok_map:
                    return tok_map[k]
            return tok_map.get(tok_str)

    def get_canonical_symbol_for_token(
        self, token: str, exch: Optional[str] = None
    ) -> Optional[str]:
        """Reverse token resolution returning canonical Fyers-format key for normalized streaming."""
        if not token:
            return None
        tok_str = str(token).strip()
        with _CACHE_LOCK:
            canon_map = getattr(self, "_canonical_token_map", None) or {}
            if exch:
                k = f"{exch.upper()}|{tok_str}"
                if k in canon_map:
                    return canon_map[k]
            return canon_map.get(tok_str)

    def get_quote(self, instruments: list[str] | str) -> dict[str, Quote]:
        if isinstance(instruments, str):
            instruments = [instruments]
        quotes: dict[str, Quote] = {}

        def _fetch_single(instrument: str) -> tuple[str, Optional[Quote]]:
            try:
                resolved = self._resolve_instrument(instrument)
                result = self._post(
                    "GetQuotes", {"exch": resolved["exch"], "token": resolved["token"]}
                )
                ltp = _num(result.get("lp"))
                close = _num(result.get("c"))
                change_pct = _num(result.get("pc"))
                change = ltp - close if close else 0.0
                q = Quote(
                    symbol=instrument,
                    last_price=ltp,
                    open=_num(result.get("o")),
                    high=_num(result.get("h")),
                    low=_num(result.get("l")),
                    close=close,
                    volume=_int(result.get("v")),
                    oi=_int(result.get("oi")) or None,
                    bid=_num(result.get("bp1")) or None,
                    ask=_num(result.get("sp1")) or None,
                    change=change,
                    change_pct=change_pct,
                    vwap=_num(result.get("ap")) or None,
                    upper_circuit=_num(result.get("uc")) or None,
                    lower_circuit=_num(result.get("lc")) or None,
                    provider="flattrade",
                    source="REST",
                    data_state="LIVE",
                    provider_symbol=resolved.get("tsym"),
                )
                return instrument, q
            except Exception as e_q:
                log.debug(f"[Flattrade] Quote fetch failed for {instrument}: {e_q}")
                return instrument, None

        if len(instruments) == 1:
            inst, q = _fetch_single(instruments[0])
            if q:
                quotes[inst] = q
            return quotes

        from concurrent.futures import as_completed

        # Cap concurrent submissions to 4 (broker pool) to respect Pi Connect 8 req/s ceiling.
        executor = self._get_rest_executor()
        futures = {executor.submit(_fetch_single, inst): inst for inst in instruments}
        for fut in as_completed(futures):
            inst, q = fut.result()
            if q:
                quotes[inst] = q
        return quotes

    def get_market_depth(self, symbol: str) -> dict[str, Any]:
        """Level 2 Market Depth (5-level Order Book) from Flattrade GetQuotes API."""
        if not symbol:
            return {
                "symbol": "",
                "bids": [],
                "asks": [],
                "spread": 0.0,
                "total_buy_qty": 0,
                "total_sell_qty": 0,
                "status": "UNAVAILABLE",
            }

        clean_sym = symbol.replace(".NS", "").strip()
        try:
            resolved = self._resolve_instrument(clean_sym)
            result = self._post("GetQuotes", {"exch": resolved["exch"], "token": resolved["token"]})
            bids = []
            asks = []
            tot_b = 0
            tot_s = 0

            for i in range(1, 6):
                bp = _num(result.get(f"bp{i}"))
                bq = _int(result.get(f"bq{i}"))
                bno = _int(result.get(f"bno{i}")) or 1
                if bp > 0 and bq > 0:
                    bids.append({"level": i, "price": bp, "quantity": bq, "orders": bno})
                    tot_b += bq

                sp = _num(result.get(f"sp{i}"))
                sq = _int(result.get(f"sq{i}"))
                sno = _int(result.get(f"sno{i}")) or 1
                if sp > 0 and sq > 0:
                    asks.append({"level": i, "price": sp, "quantity": sq, "orders": sno})
                    tot_s += sq

            spread = round(asks[0]["price"] - bids[0]["price"], 2) if (bids and asks) else 0.0

            try:
                from market.order_book import get_depth_book

                get_depth_book(symbol).batch_update(bids, asks)
                get_depth_book(clean_sym.split(":")[-1]).batch_update(bids, asks)
            except Exception as e_bridge:
                log.debug(f"[Flattrade] BisectDepthBook bridge notice: {e_bridge}")

            return {
                "symbol": symbol,
                "bids": bids,
                "asks": asks,
                "spread": spread,
                "total_buy_qty": tot_b,
                "total_sell_qty": tot_s,
                "status": "LIVE_L2",
            }
        except Exception as e:
            log.warning(f"[Flattrade] get_market_depth failed for {symbol}: {e}")
            return {
                "symbol": symbol,
                "bids": [],
                "asks": [],
                "spread": 0.0,
                "total_buy_qty": 0,
                "total_sell_qty": 0,
                "status": "UNAVAILABLE",
                "message": str(e),
            }

    def get_historical_data(
        self,
        symbol: str,
        exchange: str = "NSE",
        interval: str = "day",
        from_date=None,
        to_date=None,
    ) -> list[dict]:
        target = str(symbol) if ":" in str(symbol) else f"{exchange}:{symbol}"
        resolved = self._resolve_instrument(target)
        end_date = to_date or datetime.now(_IST)
        start_date = from_date or (end_date - timedelta(days=365))
        if interval.lower() in {"day", "1d", "d"}:
            endpoint = "EODChartData"
            eod_sym = (
                resolved["tsym"]
                if ":" in str(resolved["tsym"])
                else f"{resolved['exch']}:{resolved['tsym']}"
            )
            payload = {
                "sym": eod_sym,
                "from": str(int(start_date.timestamp())),
                "to": str(int(end_date.timestamp())),
            }
        else:
            endpoint = "TPSeries"
            _intrv_map = {
                "minute": "1",
                "1minute": "1",
                "1m": "1",
                "3minute": "3",
                "3m": "3",
                "5minute": "5",
                "5m": "5",
                "10minute": "10",
                "10m": "10",
                "15minute": "15",
                "15m": "15",
                "30minute": "30",
                "30m": "30",
                "60minute": "60",
                "60m": "60",
                "1h": "60",
            }
            norm_intv = interval.lower().strip()
            minutes = _intrv_map.get(
                norm_intv,
                norm_intv.replace("minute", "").replace("min", "").replace("m", "") or "5",
            )
            payload = {
                "exch": resolved["exch"],
                "token": resolved["token"],
                "st": str(int(start_date.timestamp())),
                "et": str(int(end_date.timestamp())),
                "intrv": minutes,
            }
        try:
            result = self._post(endpoint, payload)
        except RuntimeError as exc:
            if self._is_no_data_error(exc):
                return []
            raise
        rows = self._rows(result, "values", "data")
        candles = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            candles.append(
                {
                    "date": row.get("time") or row.get("ssboe"),
                    "open": _num(row.get("into")),
                    "high": _num(row.get("inth")),
                    "low": _num(row.get("intl")),
                    "close": _num(row.get("intc")),
                    "volume": _int(row.get("intv")),
                }
            )
        return list(reversed(candles))

    def _resolve_option_chain_spot(
        self,
        clean_sym: str,
        exch: str,
        prefix: str,
        *,
        fut_tsym: str = "",
        is_commodity: bool = False,
        is_currency: bool = False,
        is_bse: bool = False,
    ) -> float:
        """Resolve spot price for ATM anchor selection using WS RAM cache, broker quote, or LTP cache."""
        spot_price = 0.0
        quote_candidates = [f"{prefix}{clean_sym}"]
        if is_currency or is_commodity:
            if fut_tsym and fut_tsym != clean_sym:
                quote_candidates.append(f"{exch}:{fut_tsym}")
        elif not is_bse:
            if clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"):
                idx_alias = {
                    "NIFTY": "NSE:NIFTY50-INDEX",
                    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
                }.get(clean_sym, f"NSE:{clean_sym}-INDEX")
                quote_candidates.insert(0, idx_alias)
            else:
                quote_candidates.insert(0, f"NSE:{clean_sym}-EQ")
                if fut_tsym and fut_tsym != clean_sym:
                    quote_candidates.append(f"NFO:{fut_tsym}")

        unique_spot_syms = list(dict.fromkeys(quote_candidates))
        try:
            from market.websocket import ws_manager

            for q_sym in unique_spot_syms:
                tick = ws_manager.get_tick(q_sym)
                if tick and float(tick.get("ltp") or 0.0) > 0:
                    return float(tick["ltp"])
        except Exception as e_ws_spot:
            log.debug(f"[Flattrade] WS spot cache lookup skipped for {clean_sym}: {e_ws_spot}")

        for q_sym in unique_spot_syms:
            try:
                spot_q = self.get_quote([q_sym])
                q_obj = spot_q.get(q_sym) if spot_q else None
                if q_obj and getattr(q_obj, "last_price", 0.0) > 0:
                    return float(q_obj.last_price)
            except Exception as e_spot:
                log.debug(f"[Flattrade] Spot quote lookup failed for {q_sym}: {e_spot}")

        try:
            from market.quotes import get_ltp

            cached_ltp = get_ltp(
                f"NSE:{clean_sym}-EQ"
                if not (is_commodity or is_currency or is_bse)
                else f"{prefix}{clean_sym}"
            )
            if cached_ltp and float(cached_ltp) > 0:
                spot_price = float(cached_ltp)
        except Exception as e_cached_ltp:
            log.debug(f"[Flattrade] Cached LTP lookup skipped for {clean_sym}: {e_cached_ltp}")
        return spot_price

    def _resolve_option_chain_anchor_for_expiry(
        self, clean_sym: str, exch: str, target_exp_d: Any, spot_price: float
    ) -> str:
        """Resolve exact-expiry Noren option/future tsym anchor so GetOptionChain never returns a mismatched expiry."""
        cache_k = (exch, clean_sym, target_exp_d.isoformat())
        now_mono = time.monotonic()
        with _CACHE_LOCK:
            cached = _FLATTRADE_FUT_TSYM_CACHE.get(cache_k)
        if cached and (now_mono - cached[1]) < _FUT_TSYM_TTL_SEC:
            return cached[0]

        anchor_tsym = ""
        if spot_price > 0 and exch in ("NFO", "BFO"):
            try:
                from brokers.fyers import format_fyers_option_symbol
                from market.symbol_master import get_strike_step

                step = max(1.0, float(get_strike_step(clean_sym, spot=spot_price) or 50.0))
                atm_rounded = int(round(spot_price / step) * step)
                fyers_anchor = format_fyers_option_symbol(
                    clean_sym, target_exp_d, atm_rounded, "CE"
                )
                anchor_tsym = self._resolve_instrument(fyers_anchor).get("tsym", "")
            except Exception as exc_anc:
                log.debug(
                    f"[Flattrade] Fyers-format anchor lookup skipped for {clean_sym}: {exc_anc}"
                )

        if not anchor_tsym:
            date_compact = target_exp_d.strftime("%d%b%y").upper()
            date_spaced = target_exp_d.strftime("%d %b").upper()
            for q_text in (f"{clean_sym} {date_compact}", f"{clean_sym} {date_spaced}", clean_sym):
                try:
                    res = self._post("SearchScrip", {"exch": exch, "stext": q_text})
                    for row in res.get("values") or []:
                        if _extract_flattrade_option_expiry(row) == target_exp_d:
                            anchor_tsym = str(row.get("tsym") or "")
                            if anchor_tsym:
                                break
                    if anchor_tsym:
                        break
                except Exception as exc_ss:
                    log.debug(f"[Flattrade] Anchor SearchScrip skipped for {q_text}: {exc_ss}")

        if anchor_tsym:
            with _CACHE_LOCK:
                _FLATTRADE_FUT_TSYM_CACHE[cache_k] = (anchor_tsym, now_mono)
        return anchor_tsym

    def get_options_chain(
        self, underlying: str, expiry: Optional[str] = None
    ) -> list[OptionsContract]:
        from market.instruments import COMMODITY_SYMBOLS

        clean_sym = (
            underlying.upper()
            .replace("MCX:", "")
            .replace("CDS:", "")
            .replace("NFO:", "")
            .replace("NSE:", "")
            .replace("BSE:", "")
            .replace("BFO:", "")
            .strip()
        )
        is_commodity = clean_sym in COMMODITY_SYMBOLS or underlying.upper().startswith("MCX:")
        is_currency = clean_sym in (
            "USDINR",
            "EURINR",
            "GBPINR",
            "JPYINR",
        ) or underlying.upper().startswith("CDS:")
        is_bse = (
            clean_sym in ("SENSEX", "BANKEX")
            or underlying.upper().startswith("BSE:")
            or underlying.upper().startswith("BFO:")
        )

        exch = "MCX" if is_commodity else ("CDS" if is_currency else ("BFO" if is_bse else "NFO"))
        prefix = f"{exch}:" if is_commodity or is_currency else ("BSE:" if is_bse else "NSE:")
        target_exp_d = _parse_flattrade_exd(expiry)

        fut_tsym = clean_sym
        spot_price = 0.0
        if target_exp_d is not None:
            # Explicit expiry requested: resolve spot first, then bind GetOptionChain tsym strictly to that expiry
            spot_price = self._resolve_option_chain_spot(
                clean_sym,
                exch,
                prefix,
                is_commodity=is_commodity,
                is_currency=is_currency,
                is_bse=is_bse,
            )
            if spot_price <= 0:
                log.info(
                    f"[Flattrade] Skipping option chain for {clean_sym}: live spot quote unavailable."
                )
                return []
            anchor_tsym = self._resolve_option_chain_anchor_for_expiry(
                clean_sym, exch, target_exp_d, spot_price
            )
            if not anchor_tsym:
                log.info(
                    f"[Flattrade] Skipping option chain for {clean_sym} ({target_exp_d.isoformat()}): exact expiry anchor unavailable."
                )
                return []
            fut_tsym = anchor_tsym
        else:
            # Nearest/default chain: resolve front future anchor in one cached SearchScrip call.
            # Supports both NFO (NIFTY29DEC26F) and BFO (SENSEX26DECFUT / BANKEX26DECFUT) strictly
            # anchored to the exact root so NIFTY never silently picks NIFTYNXT50 and SENSEX never
            # picks SENSEX50.
            cache_k = (exch, clean_sym, _today_ist())
            now_mono = time.monotonic()
            with _CACHE_LOCK:
                cached_fut = _FLATTRADE_FUT_TSYM_CACHE.get(cache_k)
            if cached_fut and (now_mono - cached_fut[1]) < _FUT_TSYM_TTL_SEC:
                fut_tsym = cached_fut[0]
                if not fut_tsym:
                    return []
            else:
                fut_tsym = ""
                try:
                    search_res = self._post("SearchScrip", {"exch": exch, "stext": clean_sym})
                    vals = search_res.get("values", [])
                    pat = re.compile(rf"^{re.escape(clean_sym)}\d{{2}}[A-Z]{{3}}(?:\d{{2}}F|FUT)$")
                    matching_futures = [
                        v for v in vals if pat.match(str(v.get("tsym", "")).upper().strip())
                    ]
                    if matching_futures:
                        fut_tsym = str(matching_futures[0].get("tsym") or "").strip()
                        with _CACHE_LOCK:
                            _FLATTRADE_FUT_TSYM_CACHE[cache_k] = (fut_tsym, now_mono)
                except Exception as e_suppressed:
                    logger.debug(f"[brokers.flattrade] Option future search error: {e_suppressed}")
                if not fut_tsym:
                    with _CACHE_LOCK:
                        _FLATTRADE_FUT_TSYM_CACHE[cache_k] = ("", now_mono)
                    log.warning(
                        "[Flattrade] No exact-root future anchor found for %s on %s; skipping GetOptionChain to prevent wrong-underlying or 400 loop.",
                        clean_sym,
                        exch,
                    )
                    return []

            spot_price = self._resolve_option_chain_spot(
                clean_sym,
                exch,
                prefix,
                fut_tsym=fut_tsym,
                is_commodity=is_commodity,
                is_currency=is_currency,
                is_bse=is_bse,
            )
            if spot_price <= 0:
                log.info(
                    f"[Flattrade] Skipping option chain for {clean_sym}: live spot quote unavailable."
                )
                return []

        atm_strike = int(round(spot_price))

        payload: dict[str, Any] = {
            "exch": exch,
            "tsym": fut_tsym,
            "strprc": str(atm_strike),
            "cnt": "25",
        }
        if target_exp_d is not None:
            payload["exd"] = target_exp_d.strftime("%d-%b-%Y").upper()
        elif expiry:
            payload["exd"] = expiry
        neg_key = (exch, clean_sym, str(payload.get("exd") or "nearest"))
        now_neg = time.monotonic()
        with _CACHE_LOCK:
            neg_entry = _FLATTRADE_OC_NEG_CACHE.get(neg_key)
        if neg_entry and now_neg < neg_entry[0]:
            log.debug(
                "[Flattrade] Skipping GetOptionChain for %s (%s): negative-cached for %.0fs (%s)",
                clean_sym,
                exch,
                neg_entry[0] - now_neg,
                neg_entry[2],
            )
            return []

        try:
            result = self._post("GetOptionChain", payload)
        except httpx.HTTPStatusError as exc_http:
            status_code = exc_http.response.status_code if exc_http.response is not None else 0
            if 400 <= status_code < 500 and status_code not in (401, 408, 429):
                with _CACHE_LOCK:
                    prev_entry = _FLATTRADE_OC_NEG_CACHE.get(neg_key)
                    hits = (prev_entry[1] + 1) if prev_entry else 1
                    ttl = min(180.0 * (2 ** min(hits - 1, 3)), 900.0)
                    msg = f"HTTP {status_code} ({fut_tsym})"
                    _FLATTRADE_OC_NEG_CACHE[neg_key] = (time.monotonic() + ttl, hits, msg)
                log.warning(
                    "[Flattrade] GetOptionChain rejected %s (%s, tsym=%s) with HTTP %s; negative-cached %.0fs.",
                    clean_sym,
                    exch,
                    fut_tsym,
                    status_code,
                    ttl,
                )
                return []
            raise
        with _CACHE_LOCK:
            _FLATTRADE_OC_NEG_CACHE.pop(neg_key, None)
        rows = self._rows(result, "values")
        if not rows:
            return []

        # Batch pre-fetch live quotes for strikes closest to ATM without queueing deep-OTM tails.
        quote_candidates = [
            r
            for r in rows
            if isinstance(r, dict)
            and r.get("token")
            and not (_num(r.get("lp")) > 0 and _int(r.get("oi")) > 0)
        ]
        quote_candidates.sort(key=lambda r: abs(_num(r.get("strprc")) - atm_strike))
        # Cap at 16 ATM strikes (8 CE + 8 PE) with <=2 workers and strict 6s wall budget
        tokens_to_fetch = [r.get("token") for r in quote_candidates[:16] if r.get("token")]
        strike_quotes: dict[str, dict[str, Any]] = {}
        if tokens_to_fetch:
            import concurrent.futures

            quote_budget = 6.0
            try:
                from market.fyers_rate_gate import get_thread_rate_deadline

                tls_dl = get_thread_rate_deadline()
                if tls_dl is not None:
                    quote_budget = max(
                        0.25, min(quote_budget, float(tls_dl) - time.monotonic() - 0.5)
                    )
            except Exception as exc_dl:
                log.debug(f"[Flattrade] Strike-quote deadline check skipped: {exc_dl}")

            quote_deadline = time.monotonic() + quote_budget

            def _fetch_quote(tk: str) -> tuple[str, dict[str, Any]]:
                if time.monotonic() >= quote_deadline:
                    return tk, {}
                prev_dl = None
                set_dl = None
                try:
                    from market.fyers_rate_gate import set_thread_rate_deadline as _set_dl

                    set_dl = _set_dl
                    prev_dl = _set_dl(quote_deadline)
                except Exception:
                    set_dl = None
                try:
                    res = self._post("GetQuotes", {"exch": exch, "token": tk})
                    return tk, res if isinstance(res, dict) else {}
                except Exception as exc:
                    log.debug(f"[Flattrade] Option strike quote skipped for token {tk}: {exc}")
                    return tk, {}
                finally:
                    if set_dl is not None:
                        set_dl(prev_dl)

            sem = self._get_ocq_sem()

            def _fetch_quote_throttled(tk: str):
                with sem:
                    return _fetch_quote(tk)

            executor = self._get_rest_executor()
            futs = [executor.submit(_fetch_quote_throttled, tk) for tk in tokens_to_fetch]
            try:
                for fut in concurrent.futures.as_completed(futs, timeout=quote_budget):
                    try:
                        tk, q_data = fut.result()
                        strike_quotes[tk] = q_data
                    except Exception as exc_q:
                        log.debug(f"[Flattrade] Strike quote worker note: {exc_q}")
            except concurrent.futures.TimeoutError:
                for fut in futs:
                    if not fut.done():
                        fut.cancel()

        contracts: list[OptionsContract] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            opt = str(row.get("optt") or "").upper()
            if opt not in {"CE", "PE"}:
                continue
            actual_exp_d = _extract_flattrade_option_expiry(row)
            if (
                target_exp_d is not None
                and actual_exp_d is not None
                and actual_exp_d != target_exp_d
            ):
                # Never relabel a mismatched expiry contract with the caller's requested expiry
                continue
            row_expiry_str = (
                actual_exp_d.isoformat()
                if actual_exp_d is not None
                else (
                    target_exp_d.isoformat()
                    if target_exp_d is not None
                    else str(row.get("exd") or expiry or "")
                )
            )
            tk = str(row.get("token") or "")
            q_info = strike_quotes.get(tk, {})

            contracts.append(
                OptionsContract(
                    symbol=str(row.get("tsym") or ""),
                    underlying=clean_sym,
                    expiry=row_expiry_str,
                    strike=_num(row.get("strprc")),
                    option_type=opt,
                    last_price=_num(q_info.get("lp", row.get("lp"))),
                    oi=_int(q_info.get("oi", row.get("oi"))),
                    oi_change=_int(q_info.get("oich", row.get("oich"))),
                    volume=_int(q_info.get("v", row.get("v"))),
                    bid=_num(q_info.get("bp1", row.get("bp1"))) or None,
                    ask=_num(q_info.get("sp1", row.get("sp1"))) or None,
                    lot_size=_int(row.get("ls"), 1),
                    exchange=exch,
                )
            )
        return contracts

    # ── Orders & Execution ───────────────────────────────────────────────

    def place_order(self, order: OrderRequest) -> OrderResponse:
        prod_u = str(order.product or "").upper().strip()
        if prod_u in ("CO", "BO"):
            raise ValueError(
                f"Flattrade Pi Connect v2 does not permit {prod_u} orders under SEBI retail compliance."
            )
        exch_u = str(order.exchange or "").upper().strip()
        val_u = str(order.validity or "DAY").upper().strip()
        if exch_u == "MCX" and val_u == "IOC":
            raise ValueError(
                "Flattrade Pi Connect v2 blocks IOC validity on MCX commodity contracts."
            )
        resolved = self._resolve_instrument(f"{order.exchange}:{order.symbol}")
        payload: dict[str, Any] = {
            "actid": self.account_id,
            "exch": resolved["exch"],
            "tsym": resolved["tsym"],
            "qty": str(order.quantity),
            "prd": _PRODUCT_MAP.get(order.product.upper(), order.product),
            "trantype": order.transaction_type[:1].upper(),
            "prctyp": _ORDER_TYPE_MAP.get(order.order_type.upper(), order.order_type),
            "ret": order.validity.upper(),
            "remarks": order.tag or "chanakya-trade",
            "prc": str(order.price or 0),
            "trgprc": str(order.trigger_price or 0),
            "dscqty": "0",
            "ordersource": "API",
        }
        result = self._post("PlaceOrder", payload)
        order_id = str(result.get("norenordno") or result.get("result") or "")
        if not order_id:
            raise RuntimeError("Flattrade accepted the request without returning an order ID")
        return OrderResponse(
            order_id=order_id, status="OPEN", message="Order submitted to Flattrade"
        )

    def modify_order(
        self,
        order_id: str,
        quantity: Optional[int] = None,
        price: Optional[float] = None,
        trigger_price: Optional[float] = None,
        order_type: Optional[str] = None,
        qty: Optional[int] = None,
    ) -> OrderResponse:
        payload: dict[str, Any] = {"norenordno": order_id}
        eff_qty = quantity if quantity is not None else qty
        if eff_qty is not None:
            payload["qty"] = str(eff_qty)
        if price is not None:
            payload["prc"] = str(price)
        if trigger_price is not None:
            payload["trgprc"] = str(trigger_price)
        if order_type is not None:
            payload["prctyp"] = _ORDER_TYPE_MAP.get(order_type.upper(), order_type)
        result = self._post("ModifyOrder", payload)
        res_id = str(result.get("norenordno") or result.get("result") or order_id)
        return OrderResponse(order_id=res_id, status="OPEN", message="Order modified on Flattrade")

    def cancel_order(self, order_id: str) -> bool:
        result = self._post("CancelOrder", {"norenordno": order_id})
        return bool(result.get("result") or result.get("norenordno"))

    def get_orders(self) -> list[Order]:
        try:
            result = self._post("OrderBook", {"actid": self.account_id})
        except RuntimeError as exc:
            if self._is_no_data_error(exc):
                return []
            raise
        rows = self._rows(result, "values", "data")
        orders: list[Order] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            status = str(row.get("status") or "").upper()
            status_map = {
                "COMPLETE": "COMPLETE",
                "FILLED": "COMPLETE",
                "REJECTED": "REJECTED",
                "REJECT": "REJECTED",
                "CANCELLED": "CANCELLED",
                "CANCELED": "CANCELLED",
                "TRIGGER_PENDING": "TRIGGER_PENDING",
                "TRIGGER PENDING": "TRIGGER_PENDING",
                "PARTIALLY FILLED": "PARTIAL",
                "PARTIAL": "PARTIAL",
                "PENDING": "OPEN",
                "OPEN": "OPEN",
            }
            orders.append(
                Order(
                    order_id=str(row.get("norenordno") or ""),
                    symbol=str(row.get("tsym") or ""),
                    exchange=str(row.get("exch") or ""),
                    transaction_type="BUY" if str(row.get("trantype")) == "B" else "SELL",
                    quantity=_int(row.get("qty")),
                    order_type=str(row.get("prctyp") or ""),
                    product=str(row.get("prd") or ""),
                    status=status_map.get(status, status or "UNKNOWN"),
                    price=_num(row.get("prc")) or None,
                    average_price=_num(row.get("avgprc")) or None,
                    filled_quantity=_int(row.get("fillshares")),
                    placed_at=str(row.get("norentm") or row.get("ordenttm") or "") or None,
                    tag=row.get("remarks"),
                )
            )
        return orders

    def get_order_status(self, order_id: str) -> Optional[Order]:
        """Query Flattrade SingleOrdHist (falling back to OrderBook) for canonical Order status."""
        target = str(order_id or "").strip()
        if not target:
            return None
        status_map = {
            "COMPLETE": "COMPLETE",
            "FILLED": "COMPLETE",
            "REJECTED": "REJECTED",
            "REJECT": "REJECTED",
            "CANCELLED": "CANCELLED",
            "CANCELED": "CANCELLED",
            "TRIGGER_PENDING": "TRIGGER_PENDING",
            "TRIGGER PENDING": "TRIGGER_PENDING",
            "PARTIALLY FILLED": "PARTIAL",
            "PARTIAL": "PARTIAL",
            "PENDING": "OPEN",
            "OPEN": "OPEN",
        }
        try:
            result = self._post("SingleOrdHist", {"norenordno": target})
            rows = self._rows(result, "values", "data")
            if rows and isinstance(rows[0], dict):
                row = rows[0]
                raw_st = str(row.get("status") or "").upper()
                return Order(
                    order_id=str(row.get("norenordno") or target),
                    symbol=str(row.get("tsym") or ""),
                    exchange=str(row.get("exch") or ""),
                    transaction_type="BUY" if str(row.get("trantype")) == "B" else "SELL",
                    quantity=_int(row.get("qty")),
                    order_type=str(row.get("prctyp") or ""),
                    product=str(row.get("prd") or ""),
                    status=status_map.get(raw_st, raw_st or "UNKNOWN"),
                    price=_num(row.get("prc")) or None,
                    average_price=_num(row.get("avgprc")) or None,
                    filled_quantity=_int(row.get("fillshares")),
                    placed_at=str(row.get("norentm") or row.get("ordenttm") or "") or None,
                    tag=row.get("remarks"),
                )
        except Exception as exc_soh:
            log.debug(f"[Flattrade] SingleOrdHist fallback to OrderBook for {target}: {exc_soh}")
        for ord_obj in self.get_orders():
            if str(getattr(ord_obj, "order_id", "") or "").strip() == target:
                return ord_obj
        return None

    def get_trade_history(self) -> list[dict[str, Any]]:
        """Retrieve executed fill records from Flattrade TradeBook for reconciliation parity."""
        try:
            result = self._post("TradeBook", {"actid": self.account_id})
        except RuntimeError as exc:
            if self._is_no_data_error(exc):
                return []
            raise
        rows = self._rows(result, "values", "data")
        trades: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            trades.append(
                {
                    "order_id": str(row.get("norenordno") or ""),
                    "trade_id": str(row.get("flid") or row.get("exchordid") or ""),
                    "symbol": str(row.get("tsym") or ""),
                    "exchange": str(row.get("exch") or ""),
                    "transaction_type": "BUY" if str(row.get("trantype")) == "B" else "SELL",
                    "quantity": _int(row.get("flqty") or row.get("qty")),
                    "price": _num(row.get("flprc") or row.get("prc")),
                    "product": str(row.get("prd") or ""),
                    "filled_at": str(row.get("fltm") or row.get("norentm") or ""),
                    "provider": "flattrade",
                }
            )
        return trades

    # ── WebSocket Streaming ──────────────────────────────────────────────

    def _send_subscription_batches(
        self, ws: Any, tokens: list[str], task: str = "t", batch_size: int = 25
    ) -> None:
        """Noren protocol requires chunked subscriptions to prevent code 1008 policy violation."""
        if not ws or not tokens:
            return
        for i in range(0, len(tokens), batch_size):
            chunk = tokens[i : i + batch_size]
            payload = json.dumps({"t": task, "k": "#".join(chunk)})
            try:
                ws.send(payload)
            except Exception as e_send:
                logger.debug(f"[Flattrade] WebSocket {task} batch send error: {e_send}")
            if i + batch_size < len(tokens):
                time.sleep(0.04)

    def start_websocket(
        self,
        on_tick: Optional[Callable[[dict[str, Any]], None]] = None,
        on_order: Optional[Callable[[dict[str, Any]], None]] = None,
        on_quote: Optional[Callable[[dict[str, Any]], None]] = None,
        **kwargs: Any,
    ) -> None:
        """Start background WebSocket streaming if websocket-client is installed."""
        if not self.is_authenticated():
            log.warning("Flattrade WebSocket requested without active authentication.")
            return

        tick_handler = on_tick or on_quote

        try:
            import websocket
        except ImportError:
            log.info("websocket-client not installed; Flattrade WebSocket streaming disabled.")
            return

        def _on_message(ws, raw_message):
            try:
                msg = json.loads(raw_message)
                msg_type = msg.get("t", "")
                if msg_type in {"om", "omsg"} and on_order:
                    on_order(msg)
                elif msg_type in {"ak", "ck"}:
                    stat = str(msg.get("s", "")).upper()
                    if stat == "OK":
                        self._ws_connected = True
                        log.info("[Flattrade] WebSocket connection acknowledged and authenticated.")
                        sub_lock = getattr(self, "_sub_lock", None)
                        if sub_lock is not None:
                            with sub_lock:
                                subs_snap = sorted(self._subscriptions)
                                depth_subs_snap = sorted(
                                    getattr(self, "_depth_subscriptions", set())
                                )
                        else:
                            subs_snap = sorted(self._subscriptions)
                            depth_subs_snap = sorted(getattr(self, "_depth_subscriptions", set()))
                        if subs_snap:
                            self._send_subscription_batches(ws, subs_snap, task="t")
                        if depth_subs_snap:
                            self._send_subscription_batches(ws, depth_subs_snap, task="d")
                    else:
                        self._ws_connected = False
                        log.warning(
                            f"[Flattrade] WebSocket authentication rejected ({msg}). "
                            "Invalidating cached session token and closing socket."
                        )
                        self._token = ""
                        self._token_date = ""
                        try:
                            self.token_file.unlink(missing_ok=True)
                        except Exception as e_del:
                            logger.debug(f"[brokers.flattrade] Token unlink error: {e_del}")
                        try:
                            ws.close()
                        except Exception as e_cls:
                            logger.debug(f"[brokers.flattrade] WS close after ak reject: {e_cls}")
                elif (
                    msg_type in {"tk", "tf", "df", "dk"} or "lp" in msg or "ltp" in msg
                ) and tick_handler:
                    if "tk" in msg:
                        tk_s = str(msg["tk"])
                        ex_s = msg.get("e") or msg.get("exch")
                        if "ts" not in msg:
                            sym = self.get_symbol_for_token(tk_s, ex_s)
                            if sym:
                                msg["ts"] = sym
                        if "canonical_symbol" not in msg:
                            canon_sym = self.get_canonical_symbol_for_token(tk_s, ex_s)
                            if canon_sym:
                                msg["canonical_symbol"] = canon_sym
                    tick_handler(msg)
            except Exception as e_suppressed:
                logger.debug(f"[brokers.flattrade] WebSocket message error: {e_suppressed}")

        ws_attempt_state: dict[str, Any] = {"opened_at": 0.0, "gateway_err": False}

        def _on_error(ws, error):
            err_str = str(error)
            err_lower = err_str.lower()
            if any(
                sig in err_lower
                for sig in (
                    "502",
                    "521",
                    "503",
                    "bad gateway",
                    "cloudflare",
                    "timed out",
                    "refused",
                )
            ):
                ws_attempt_state["gateway_err"] = True
            _log_flattrade_ws_notice(error)

        _hb_stop = threading.Event()
        _hb_lock = threading.Lock()

        def _stop_heartbeat() -> None:
            _hb_stop.set()

        def _on_close(ws, close_status_code, close_msg):
            self._ws_connected = False
            _stop_heartbeat()
            log.info(f"[Flattrade] WebSocket closed: code={close_status_code}, msg={close_msg}")
            if close_status_code == 1008:
                log.warning(
                    "[Flattrade] WebSocket closed with code 1008 (policy violation / auth expired). "
                    "Invalidating session token and purging expired token from disk."
                )
                self._token = ""
                self._token_date = ""
                try:
                    self.token_file.unlink(missing_ok=True)
                except Exception as e_del:
                    logger.debug(f"[brokers.flattrade] Token unlink error: {e_del}")

        def _heartbeat_loop(ws) -> None:
            while not _hb_stop.wait(timeout=20.0) and not self._ws_stop.is_set():
                try:
                    if getattr(getattr(ws, "sock", None), "connected", False):
                        ws.send(json.dumps({"t": "h"}))
                except Exception:
                    break

        def _on_open(ws):
            ws_attempt_state["opened_at"] = time.monotonic()
            ws_attempt_state["gateway_err"] = False
            auth_msg = {
                "t": "a",
                "uid": self.user_id,
                "actid": self.account_id,
                "source": "API",
                "accesstoken": self._token,
            }
            ws.send(json.dumps(auth_msg))
            log.info("[Flattrade] WebSocket connection opened and authentication sent.")
            with _hb_lock:
                _hb_stop.clear()
                threading.Thread(
                    target=_heartbeat_loop, args=(ws,), daemon=True, name="flattrade-ws-hb"
                ).start()

        def _run():
            backoff = 3.0
            wake_evt = getattr(self, "_ws_wake", None)
            while not self._ws_stop.is_set():
                # Avoid opening/closing idle PiConnect WS sessions every 3s (code=1000 churn)
                # when no tick subscriptions are registered and no order stream handler is active.
                sub_lock = getattr(self, "_sub_lock", None)
                if sub_lock is not None:
                    with sub_lock:
                        has_subs = bool(
                            self._subscriptions or getattr(self, "_depth_subscriptions", None)
                        )
                else:
                    has_subs = bool(
                        self._subscriptions or getattr(self, "_depth_subscriptions", None)
                    )
                if not has_subs and on_order is None and os.environ.get("CHANAKYA_TESTING") != "1":
                    if wake_evt is not None:
                        wake_evt.clear()
                        wake_evt.wait(timeout=30.0)
                    elif self._ws_stop.wait(timeout=15.0):
                        break
                    continue

                if not self.is_authenticated():
                    self._ensure_credentials()
                    has_headless = bool(
                        self.user_id
                        and self._password
                        and self._totp_secret
                        and self._api_key
                        and self._api_secret
                    )
                    if not has_headless:
                        log.warning(
                            "[Flattrade] WebSocket paused: session unauthenticated and headless auto-login credentials not configured. "
                            "Awaiting interactive login before resuming streaming."
                        )
                        if self._ws_stop.wait(timeout=300.0):
                            break
                        continue

                    log.info(
                        f"[Flattrade] WebSocket waiting for authentication to recover (backoff={backoff:.1f}s)..."
                    )
                    if self._ws_stop.wait(timeout=backoff):
                        break
                    backoff = min(backoff * 1.5, 30.0)
                    if not self.is_authenticated():
                        continue
                ws_attempt_state["opened_at"] = 0.0
                ws_attempt_state["gateway_err"] = False
                try:
                    self._ws = websocket.WebSocketApp(
                        self.ws_url,
                        on_open=_on_open,
                        on_message=_on_message,
                        on_error=_on_error,
                        on_close=_on_close,
                    )
                    self._ws.run_forever()
                except Exception as e_ws:
                    logger.debug(f"[Flattrade] WebSocket loop notice: {e_ws}")
                finally:
                    _stop_heartbeat()
                if not self._ws_stop.is_set():
                    backoff = _compute_flattrade_ws_backoff(
                        backoff,
                        ws_attempt_state["opened_at"],
                        time.monotonic(),
                        bool(ws_attempt_state["gateway_err"]),
                    )
                    if bool(ws_attempt_state["gateway_err"]):
                        try:
                            from market.calendar import is_market_open

                            if not (is_market_open("NSE") or is_market_open("MCX")):
                                backoff = max(backoff, 120.0)
                        except Exception as exc_cal:
                            log.debug(f"[Flattrade] WS off-market check skipped: {exc_cal}")
                    log.debug(f"[Flattrade] WebSocket reconnect backoff waiting {backoff:.1f}s")
                    if self._ws_stop.wait(timeout=backoff):
                        break

        ws_lock = getattr(self, "_ws_lock", None)
        if ws_lock is not None:
            with ws_lock:
                if self._ws_thread and self._ws_thread.is_alive():
                    return
                self._ws_stop.clear()
                self._ws_thread = threading.Thread(target=_run, daemon=True)
                self._ws_thread.start()
        else:
            self._ws_stop.clear()
            self._ws_thread = threading.Thread(target=_run, daemon=True)
            self._ws_thread.start()

    def subscribe(self, instruments: list[str]) -> None:
        """Subscribe to real-time market data ticks over WebSocket."""
        tokens = []
        sub_lock = getattr(self, "_sub_lock", None)
        for instrument in instruments:
            try:
                resolved = self._resolve_instrument(instrument)
                token = f"{resolved['exch']}|{resolved['token']}"
                tokens.append(token)
                if sub_lock is not None:
                    with sub_lock:
                        self._subscriptions.add(token)
                else:
                    self._subscriptions.add(token)
            except Exception as e_sub:
                log.debug(f"[Flattrade] Resolve failed for subscription {instrument}: {e_sub}")
        ws_obj = self._ws
        if ws_obj and tokens:
            self._send_subscription_batches(ws_obj, tokens, task="t")
        if tokens:
            wake_evt = getattr(self, "_ws_wake", None)
            if wake_evt is not None:
                wake_evt.set()

    def unsubscribe(self, instruments: list[str]) -> None:
        """Unsubscribe from real-time market data ticks over WebSocket."""
        ws_obj = self._ws
        sub_lock = getattr(self, "_sub_lock", None)
        if ws_obj:
            tokens = []
            for instrument in instruments:
                try:
                    resolved = self._resolve_instrument(instrument)
                    token = f"{resolved['exch']}|{resolved['token']}"
                    tokens.append(token)
                    if sub_lock is not None:
                        with sub_lock:
                            self._subscriptions.discard(token)
                    else:
                        self._subscriptions.discard(token)
                except Exception as e_unsub:
                    log.debug(
                        f"[Flattrade] Unsubscribe resolution error for {instrument}: {e_unsub}"
                    )
            if tokens:
                self._send_subscription_batches(ws_obj, tokens, task="u")

    def subscribe_depth(self, instruments: list[str], max_symbols: int = 80) -> list[str]:
        """Subscribe to 5-level Noren depth updates (task='d') without consuming Fyers WS slots."""
        if not instruments:
            return []
        depth_subs = getattr(self, "_depth_subscriptions", None)
        if depth_subs is None:
            depth_subs = set()
            self._depth_subscriptions = depth_subs

        sub_lock = getattr(self, "_sub_lock", None)
        if sub_lock is not None:
            with sub_lock:
                already = set(depth_subs)
        else:
            already = set(depth_subs)

        remaining_cap = max(0, int(max_symbols) - len(already))
        if remaining_cap <= 0:
            return []

        new_tokens: list[str] = []
        subscribed_instruments: list[str] = []
        for instrument in dict.fromkeys(str(i).strip() for i in instruments if str(i).strip()):
            if len(new_tokens) >= remaining_cap:
                break
            try:
                resolved = self._resolve_instrument(instrument)
                token = f"{resolved['exch']}|{resolved['token']}"
                if token in already or token in new_tokens:
                    continue
                new_tokens.append(token)
                subscribed_instruments.append(instrument)
            except Exception as e_dsub:
                log.debug(f"[Flattrade] Resolve failed for depth sub {instrument}: {e_dsub}")

        if not new_tokens:
            return []

        if sub_lock is not None:
            with sub_lock:
                depth_subs.update(new_tokens)
        else:
            depth_subs.update(new_tokens)

        ws_obj = self._ws
        if ws_obj:
            self._send_subscription_batches(ws_obj, new_tokens, task="d")
        wake_evt = getattr(self, "_ws_wake", None)
        if wake_evt is not None:
            wake_evt.set()
        log.info(f"[Flattrade] Subscribed {len(new_tokens)} symbol(s) to 5-level Depth (task='d')")
        return subscribed_instruments

    def subscribe_websocket(self, instruments: list[str], on_tick: Optional[Any] = None) -> None:
        """Canonical streaming interface matching primary adapters: ensures WS started and subscribes."""
        ws_lock = getattr(self, "_ws_lock", None)
        if ws_lock is not None:
            with ws_lock:
                if (not self._ws_thread or not self._ws_thread.is_alive()) and on_tick is not None:
                    self.start_websocket(on_tick)
        else:
            if not self._ws_thread or not self._ws_thread.is_alive():
                if on_tick is not None:
                    self.start_websocket(on_tick)
        if instruments:
            self.subscribe(instruments)

    def stop_websocket(self) -> None:
        self._ws_connected = False
        self._ws_stop.set()
        wake_evt = getattr(self, "_ws_wake", None)
        if wake_evt is not None:
            wake_evt.set()
        ws_lock = getattr(self, "_ws_lock", None)
        if ws_lock is not None:
            with ws_lock:
                ws_obj = self._ws
                self._ws = None
        else:
            ws_obj = self._ws
            self._ws = None
        if ws_obj:
            try:
                ws_obj.close()
            except Exception as e_suppressed:
                logger.debug(f"[brokers.flattrade] WebSocket close error: {e_suppressed}")
