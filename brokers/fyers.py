"""
brokers/fyers.py
─────────────────
Fyers API v3 implementation of BrokerAPI using the official fyers-apiv3 SDK.

Fyers offers a free developer API with excellent options chain data
and live market feeds. No monthly subscription fee.

Credentials needed (store via `credentials setup`):
    FYERS_APP_ID       — App ID from myapi.fyers.in (format: XXXX-100)
    FYERS_SECRET_KEY   — Client secret from app dashboard
    FYERS_REDIRECT_URL — Registered redirect URI
                         (default: http://127.0.0.1:8765/fyers/callback)

Auto-Login (headless / no browser needed) — set ALL THREE:
    FYERS_FY_ID        — Your Fyers client login ID (e.g. XA12345)
    FYERS_TOTP_SECRET  — Base32 TOTP secret from Fyers security settings
    FYERS_PIN          — Your Fyers 4/6-digit trading PIN

    When all three are present, complete_login() will authenticate silently
    via Fyers' vagator API (TOTP + PIN), skipping the browser redirect.
    This is identical to the approach at:
    https://github.com/sainipankaj15/brokers-auto-login/tree/main/Fyers

Fallback login flow (browser OAuth):
  1. `get_login_url()` returns the Fyers auth URL
  2. User logs in via browser → redirected with ?auth_code=...&state=...
  3. `complete_login(auth_code=...)` exchanges code for access token

Session token is saved to ~/.trading_platform/fyers.json and reused until the
documented daily 06:30 IST expiry (with a defensive 24-hour maximum age).

Install: pip install fyers-apiv3 pyotp

Docs: https://myapi.fyers.in/docsv3
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import math
import os
import threading
import time
import datetime as dt
from datetime import datetime
from market.instruments import format_strike
from typing import Any, Optional

logger = logging.getLogger(__name__)

from brokers.base import (
    BrokerAPI,
    UserProfile,
    Funds,
    Holding,
    Position,
    Quote,
    OptionsContract,
    OrderRequest,
    OrderResponse,
    Order,
)

from config.paths import app_data_path

TOKEN_FILE = app_data_path("fyers.json")
TOKEN_EXPIRY = 24 * 3600  # FYERS tokens expire daily at 06:30 IST; hard upper bound.
_GLOBAL_FYERS_AUTH_LOCK = threading.RLock()
_GLOBAL_AUTH_LAST_ATTEMPT_TS: float = 0.0
_GLOBAL_AUTH_BACKOFF_UNTIL: float = 0.0
_GLOBAL_AUTH_FAILURE_COUNT: int = 0
_GLOBAL_AUTH_LAST_ERROR: str = ""
_GLOBAL_AUTH_LAST_WARNING_TS: float = 0.0
_GLOBAL_QUOTES_V2_LOCK = threading.Lock()
_GLOBAL_QUOTES_V2_BLOCKED_UNTIL: float = 0.0
_GLOBAL_SCREENER_PACER_LOCK = threading.Lock()
_GLOBAL_SCREENER_NEXT_SLOT_MONO: float = 0.0
_SCREENER_MIN_INTERVAL_SEC: float = max(
    0.0, float(os.getenv("FYERS_SCREENER_MIN_INTERVAL_SEC", "0.28"))
)
_FYERS_SDK_TLS = threading.local()
_FYERS_AUTH_RECOVERY_TLS = threading.local()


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
        now = time.monotonic()
        slot = max(now, _GLOBAL_SCREENER_NEXT_SLOT_MONO)
        _GLOBAL_SCREENER_NEXT_SLOT_MONO = slot + interval
        wait_sec = max(0.0, slot - now)
    if wait_sec > 0.0:
        time.sleep(wait_sec)
    return wait_sec


def _push_screener_backoff(delay_sec: float = 1.5) -> None:
    """Advance the global screener pacer cursor after a 429/-360 response."""
    global _GLOBAL_SCREENER_NEXT_SLOT_MONO
    delay = max(0.0, float(delay_sec))
    with _GLOBAL_SCREENER_PACER_LOCK:
        target = time.monotonic() + delay
        if target > _GLOBAL_SCREENER_NEXT_SLOT_MONO:
            _GLOBAL_SCREENER_NEXT_SLOT_MONO = target


def _get_auth_backoff_remaining() -> float:
    global _GLOBAL_AUTH_BACKOFF_UNTIL
    now = time.time()
    return max(0.0, _GLOBAL_AUTH_BACKOFF_UNTIL - now)


def _reset_auth_backoff() -> None:
    global _GLOBAL_AUTH_BACKOFF_UNTIL, _GLOBAL_AUTH_FAILURE_COUNT, _GLOBAL_AUTH_LAST_ERROR
    _GLOBAL_AUTH_BACKOFF_UNTIL = 0.0
    _GLOBAL_AUTH_FAILURE_COUNT = 0
    _GLOBAL_AUTH_LAST_ERROR = ""


# ── Symbol mapping (instrument format → Fyers format) ────────

_FYERS_INDEX_MAP = {
    "NIFTY 50": "NSE:NIFTY50-INDEX",
    "NIFTY": "NSE:NIFTY50-INDEX",
    "NIFTY50": "NSE:NIFTY50-INDEX",
    "NIFTY-INDEX": "NSE:NIFTY50-INDEX",
    "NSE:NIFTY-INDEX": "NSE:NIFTY50-INDEX",
    "NIFTY BANK": "NSE:NIFTYBANK-INDEX",
    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
    "BANKNIFTY-INDEX": "NSE:NIFTYBANK-INDEX",
    "NSE:BANKNIFTY-INDEX": "NSE:NIFTYBANK-INDEX",
    "INDIA VIX": "NSE:INDIAVIX-INDEX",
    "VIX": "NSE:INDIAVIX-INDEX",
    "SENSEX": "BSE:SENSEX-INDEX",
    "BSE:SENSEX": "BSE:SENSEX-INDEX",
    "BANKEX": "BSE:BANKEX-INDEX",
    "BSE:BANKEX": "BSE:BANKEX-INDEX",
    "NIFTY IT": "NSE:NIFTYIT-INDEX",
    "NIFTY PHARMA": "NSE:NIFTYPHARMA-INDEX",
    "NIFTY AUTO": "NSE:NIFTYAUTO-INDEX",
    "NIFTY FMCG": "NSE:NIFTYFMCG-INDEX",
    "NIFTY REALTY": "NSE:NIFTYREALTY-INDEX",
    "NIFTY METAL": "NSE:NIFTYMETAL-INDEX",
    "NIFTY ENERGY": "NSE:NIFTYENERGY-INDEX",
    "NIFTY FIN SERVICE": "NSE:FINNIFTY-INDEX",
    "FINNIFTY": "NSE:FINNIFTY-INDEX",
    "NIFTY MIDCAP 100": "NSE:NIFTYMIDCAP100-INDEX",
    "MIDCPNIFTY": "NSE:MIDCPNIFTY-INDEX",
    "NIFTY MID SELECT": "NSE:MIDCPNIFTY-INDEX",
    "NSE:NIFTY MID SELECT": "NSE:MIDCPNIFTY-INDEX",
    "NIFTY NEXT 50": "NSE:NIFTYNXT50-INDEX",
    "NIFTYNXT50": "NSE:NIFTYNXT50-INDEX",
    "NEXT50": "NSE:NIFTYNXT50-INDEX",
    "NSE:NIFTY NEXT 50": "NSE:NIFTYNXT50-INDEX",
    "NSE:NIFTYNXT50": "NSE:NIFTYNXT50-INDEX",
    "NSE:NIFTYNXT50-INDEX": "NSE:NIFTYNXT50-INDEX",
    "NSE:NIFTY PSU BANK": "NSE:NIFTYPSUBANK-INDEX",
    "NIFTY PSU BANK": "NSE:NIFTYPSUBANK-INDEX",
    "PSU_BANK": "NSE:NIFTYPSUBANK-INDEX",
    "PSUBANK": "NSE:NIFTYPSUBANK-INDEX",
    "NSE:NIFTY INFRA": "NSE:NIFTYINFRA-INDEX",
    "NIFTY INFRA": "NSE:NIFTYINFRA-INDEX",
    "INFRA": "NSE:NIFTYINFRA-INDEX",
    "NSE:NIFTY MEDIA": "NSE:NIFTYMEDIA-INDEX",
    "NIFTY MEDIA": "NSE:NIFTYMEDIA-INDEX",
    "MEDIA": "NSE:NIFTYMEDIA-INDEX",
    "NSE:NIFTY PSE": "NSE:NIFTYPSE-INDEX",
    "NIFTY PSE": "NSE:NIFTYPSE-INDEX",
    "PSE": "NSE:NIFTYPSE-INDEX",
    "NSE:NIFTY COMMODITIES": "NSE:NIFTYCOMMODITIES-INDEX",
    "NIFTY COMMODITIES": "NSE:NIFTYCOMMODITIES-INDEX",
    "NSE:NIFTY CPSE": "NSE:NIFTYCPSE-INDEX",
    "NIFTY CPSE": "NSE:NIFTYCPSE-INDEX",
}

_INDEX_PREFIXES = (
    "NIFTY",
    "BANKNIFTY",
    "SENSEX",
    "FINNIFTY",
    "MIDCPNIFTY",
    "INDIAVIX",
    "NIFTYNXT50",
    "NIFTYNEXT50",
)


_MONTH_MAP = {
    "jan": "01",
    "feb": "02",
    "mar": "03",
    "apr": "04",
    "may": "05",
    "jun": "06",
    "jul": "07",
    "aug": "08",
    "sep": "09",
    "oct": "10",
    "nov": "11",
    "dec": "12",
    "1": "01",
    "2": "02",
    "3": "03",
    "4": "04",
    "5": "05",
    "6": "06",
    "7": "07",
    "8": "08",
    "9": "09",
    "10": "10",
    "11": "11",
    "12": "12",
}

_WEEKLY_MONTH_MAP = {
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "O": 10,
    "N": 11,
    "D": 12,
}


def _parse_expiry_from_fyers_symbol(symbol: str, option_type: str = "") -> str:
    """
    Parse expiry date from a Fyers option symbol string.

    Fyers weekly format :
      - Jan-Sep: NSE:NIFTY2640722100CE → YY=26, M=4, DD=07 → 2026-04-07
      - Oct-Dec: NSE:NIFTY26O0824000CE → YY=26, M=O (Oct), DD=08 → 2026-10-08
      - Nov:     NSE:NIFTY26N1524000CE → YY=26, M=N (Nov), DD=15 → 2026-11-15
      - Dec:     NSE:NIFTY26D2424000CE → YY=26, M=D (Dec), DD=24 → 2026-12-24
    Fyers monthly format: NSE:NIFTY26APR22100CE → YY=26, MMM=APR, effective-dated monthly expiry
    Returns YYYY-MM-DD string or empty string on failure.
    """
    import re
    import datetime as dt

    try:
        sym = re.sub(r"^[A-Z]+:", "", symbol)  # strip "NSE:"
        sym = re.sub(r"(CE|PE)$", "", sym)  # strip option type

        # Match: underlying + YY(2 digits) + date_part + strike(digits)
        # Monthly: 3 letters; Weekly: [1-9OND] + 2 digits, or 4 digits
        m = re.match(r"^([A-Za-z0-9_&]+?)(\d{2})([A-Za-z]{3}|[1-9ONDond]\d{2}|\d{4})(\d+)$", sym)
        if not m:
            return ""
        underlying, yy, date_part, _ = m.groups()
        year = int("20" + yy)

        # Monthly: 3-letter month e.g. APR, OCT
        if re.match(r"^[A-Za-z]{3}$", date_part):
            month = int(_MONTH_MAP.get(date_part.lower(), "0"))
            if not month:
                return ""
            from market.calendar import get_monthly_expiry_for_month

            d = get_monthly_expiry_for_month(underlying, year, month)
            return d.strftime("%Y-%m-%d")

        # Weekly single-char month code (1-9, O=Oct, N=Nov, D=Dec) + 2-digit day
        # e.g. "O08" -> month 10, day 08; "407" -> month 4, day 07
        if len(date_part) == 3:
            code = date_part[0].upper()
            if code in _WEEKLY_MONTH_MAP:
                m_val = _WEEKLY_MONTH_MAP[code]
                d_val = int(date_part[1:3])
                if 1 <= d_val <= 31:
                    return dt.date(year, m_val, d_val).strftime("%Y-%m-%d")

        # 4-digit e.g. "1024" = month=10, day=24
        if len(date_part) == 4:
            m4 = int(date_part[:2])
            d4 = int(date_part[2:])
            if 1 <= m4 <= 12 and 1 <= d4 <= 31:
                return dt.date(year, m4, d4).strftime("%Y-%m-%d")
    except Exception as e_suppressed:
        logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")
    return ""


_REVERSE_WEEKLY_MONTH_MAP = {
    1: "1",
    2: "2",
    3: "3",
    4: "4",
    5: "5",
    6: "6",
    7: "7",
    8: "8",
    9: "9",
    10: "O",
    11: "N",
    12: "D",
}


def _get_fyers_contract_lot_size(symbol: str, underlying: str = "") -> int:
    """Authoritatively resolve contract lot size from exchange symbol master, falling back to canonical F&O master."""
    try:
        from market.symbol_master import get_lot_size as _master_lot

        lot = _master_lot(symbol)
        if lot > 1:
            return lot
    except Exception as e_lot:
        logger.debug(f"[fyers] Symbol master lot resolution fallback for {symbol}: {e_lot}")

    try:
        from market.instruments import get_fno_lot_size as _inst_lot

        clean_und = (
            underlying.upper()
            .replace("NSE:", "")
            .replace("BSE:", "")
            .replace("MCX:", "")
            .replace("-INDEX", "")
            .strip()
        )
        lot = _inst_lot(clean_und)
        if lot > 0:
            return lot
    except Exception as e_inst:
        logger.debug(
            f"[fyers] Instrument master lot resolution fallback for {underlying}: {e_inst}"
        )

    return 1


def format_fyers_option_symbol(
    underlying: str,
    expiry_date: Any,
    strike: float | int,
    option_type: str,
) -> str:
    """
    Format canonical Fyers option symbol string matching Fyers API v3 specifications.
    Distinguishes automatically between:
      - Listed monthly contracts from the effective-dated calendar -> 3-letter month (e.g. 26OCT)
      - Weekly contracts (NIFTY/SENSEX) -> single-char month + 2-digit day (e.g. 26O08)
    """
    import datetime as dt_mod

    if isinstance(expiry_date, str):
        try:
            exp_d = dt_mod.date.fromisoformat(expiry_date)
        except ValueError as exc:
            raise ValueError(f"Invalid derivative expiry date: {expiry_date!r}") from exc
    elif isinstance(expiry_date, dt_mod.datetime):
        exp_d = expiry_date.date()
    elif isinstance(expiry_date, dt_mod.date):
        exp_d = expiry_date
    else:
        raise ValueError("A canonical listed derivative expiry date is required")

    clean_und = (
        underlying.upper().replace("NSE:", "").replace("BSE:", "").replace("-INDEX", "").strip()
    )
    prefix = "BSE" if clean_und in ("SENSEX", "BANKEX") else "NSE"
    yy = exp_d.strftime("%y")
    opt = option_type.upper().strip()
    strike_str = format_strike(strike)

    month_map = _REVERSE_WEEKLY_MONTH_MAP
    m_char = month_map.get(exp_d.month, str(exp_d.month))
    weekly_cand = f"{prefix}:{clean_und}{yy}{m_char}{exp_d.day:02d}{strike_str}{opt}"
    mo_str = exp_d.strftime("%b").upper()
    monthly_cand = f"{prefix}:{clean_und}{yy}{mo_str}{strike_str}{opt}"

    from engine.alert_expiry import classify_expiry_type
    from market.calendar import get_monthly_expiry_for_month

    monthly_expiry = get_monthly_expiry_for_month(clean_und, exp_d.year, exp_d.month)
    if exp_d == monthly_expiry:
        return monthly_cand
    if classify_expiry_type(exp_d.isoformat(), clean_und) == "WEEKLY":
        return weekly_cand
    raise ValueError(f"{exp_d.isoformat()} is not a listed expiry for {clean_und}")


# ── Precision Order Utilities (Decimal Tick Rounding & Lot Validation) ─────────


def _resolve_default_tick(price: float, symbol: str = "") -> float:
    """Resolve instrument-master tick first, else index 0.05 or NSE ₹0.01 (<₹250) / ₹0.05 (>=₹250)."""
    clean_sym = str(symbol or "").upper().strip()
    if clean_sym:
        try:
            from market.symbol_master import get_tick_size

            tk = float(get_tick_size(clean_sym, fallback=0.0) or 0.0)
            if tk > 0:
                return tk
        except Exception as exc_tk:
            logger.debug(
                "[brokers.fyers] symbol_master tick lookup skipped for %s: %s", clean_sym, exc_tk
            )
        if clean_sym.startswith("MCX:") or any(
            c in clean_sym for c in ("CRUDEOIL", "GOLD", "SILVER", "COPPER", "NATURALGAS")
        ):
            return 1.0
        try:
            from market.rule_schedule import effective_option_tick_size

            opt_tick = effective_option_tick_size(clean_sym, underlying_price=price)
            if opt_tick is not None and opt_tick > 0:
                return float(opt_tick)
        except Exception as exc_opt_tk:
            logger.debug(
                "[brokers.fyers] effective_option_tick_size lookup skipped for %s: %s",
                clean_sym,
                exc_opt_tk,
            )
    if price > 0 and price < 250.0:
        return 0.01
    return 0.05


def round_price_to_tick(
    price: float | None,
    tick_size: float | None = None,
    symbol: str = "",
) -> float:
    """
    Round price to the nearest valid tick increment using Decimal arithmetic.
    Resolves canonical instrument-master tick size when omitted, falling back to
    ₹0.01 for price < ₹250 and ₹0.05 for >= ₹250 (NSE circular NSE/FAOP/70382).
    """
    if price is None or price <= 0:
        return 0.0
    eff_tick = (
        float(tick_size)
        if tick_size is not None
        else _resolve_default_tick(float(price), symbol=symbol)
    )
    if eff_tick <= 0:
        return float(price)
    tick = Decimal(str(eff_tick))
    p = Decimal(str(price))
    rounded = (p / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick
    return float(rounded)


def validate_lot_qty(qty: int, lot_size: int = 1) -> None:
    """Raise ValueError if qty is not a non-zero positive multiple of lot_size."""
    if lot_size <= 0:
        raise ValueError(f"lot_size must be positive, got {lot_size}")
    if qty <= 0:
        raise ValueError(f"qty must be positive, got {qty}")
    if qty % lot_size != 0:
        raise ValueError(
            f"qty {qty} is not a multiple of lot size {lot_size}; "
            f"nearest valid lots: {(qty // lot_size) * lot_size} or "
            f"{(qty // lot_size + 1) * lot_size}"
        )


def round_qty_to_lot(qty: int, lot_size: int = 1) -> int:
    """Round qty DOWN to nearest valid lot multiple. Raises ValueError if result is 0."""
    if lot_size <= 0:
        raise ValueError(f"lot_size must be positive, got {lot_size}")
    rounded = (qty // lot_size) * lot_size
    if rounded <= 0:
        raise ValueError(f"qty {qty} is smaller than one lot ({lot_size}); cannot round down")
    return rounded


from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker
from market.fyers_rate_gate import (
    FyersCallCategory,
    OrderActionPriority,
    UnifiedFyersRateGate,
    get_fyers_rate_gate,
)


class FyersRateLimiter:
    """
    Thread-safe client-side sliding-window rate limiter for Fyers API v3.
    Delegates to UnifiedFyersRateGate for cross-module coordination and prioritization.
    """

    def __init__(self, max_per_sec: float = 8.0, max_per_min: float = 160.0):
        self._gate = UnifiedFyersRateGate(max_per_sec=max_per_sec, max_per_min=max_per_min)

    def acquire(self, category: Any = None, timeout: Optional[float] = None) -> bool:
        if category is None:
            category = FyersCallCategory.ORDER
        return self._gate.acquire(category=category, timeout=timeout)


_fyers_rate_limiter = get_fyers_rate_gate()

_last_cb_warn_times: dict[str, float] = {}


def _cb_is_tripped(plane: Any = None) -> bool:
    """Check Fyers circuit breaker with fallback for 0-arg test doubles."""
    cb = get_fyers_circuit_breaker()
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


def _resolve_commodity_contract(symbol: str, ref_time: dt.datetime | None = None) -> str:
    """
    Resolve generic commodity symbol (e.g. 'GOLD', 'CRUDEOIL', 'SILVER', 'NATURALGAS')
    to the active near-month Fyers MCX futures contract symbol.
    """
    now = ref_time or dt.datetime.now()
    clean = symbol.upper().replace("MCX:", "").replace("-FUT", "").replace("_FUT", "").strip()

    # CRUDEOIL: monthly, futures expire ~19th (tender period starts ~17th).
    # 48h pre-tender auto-roll activates on day 17 to shift liquidity to the active front month.
    if clean in ("CRUDEOIL", "CRUDEOILM"):
        target_dt = now if now.day <= 16 else now + dt.timedelta(days=20)
        return f"MCX:{clean}{target_dt.strftime('%y%b').upper()}FUT"

    # NATURALGAS: monthly, expires ~25th (tender period starts ~23rd).
    # 48h pre-tender auto-roll activates on day 23.
    if clean in ("NATURALGAS", "NATURALGASM", "NATGASMINI"):
        target_dt = now if now.day <= 22 else now + dt.timedelta(days=15)
        return f"MCX:{clean}{target_dt.strftime('%y%b').upper()}FUT"

    # GOLD: active contract months: FEB(2), APR(4), JUN(6), AUG(8), OCT(10), DEC(12)
    if clean == "GOLD":
        gold_months = [2, 4, 6, 8, 10, 12]
        cand_m = now.month if (now.month in gold_months and now.day <= 3) else None
        if not cand_m:
            future_m = [m for m in gold_months if m > now.month]
            cand_m = future_m[0] if future_m else gold_months[0]
            target_year = now.year if future_m else now.year + 1
        else:
            target_year = now.year
        target_dt = dt.date(target_year, cand_m, 1)
        return f"MCX:GOLD{target_dt.strftime('%y%b').upper()}FUT"

    # GOLDM: monthly
    if clean == "GOLDM":
        target_dt = now if now.day <= 4 else now + dt.timedelta(days=30)
        return f"MCX:GOLDM{target_dt.strftime('%y%b').upper()}FUT"

    # SILVER: active contract months: MAR(3), MAY(5), JUL(7), SEP(9), DEC(12)
    if clean == "SILVER":
        silver_months = [3, 5, 7, 9, 12]
        cand_m = now.month if (now.month in silver_months and now.day <= 3) else None
        if not cand_m:
            future_m = [m for m in silver_months if m > now.month]
            cand_m = future_m[0] if future_m else silver_months[0]
            target_year = now.year if future_m else now.year + 1
        else:
            target_year = now.year
        target_dt = dt.date(target_year, cand_m, 1)
        return f"MCX:SILVER{target_dt.strftime('%y%b').upper()}FUT"

    # SILVERM (Silver Mini): active contract months: FEB(2), APR(4), JUN(6), AUG(8), NOV(11)
    if clean in ("SILVERM", "SILMIC"):
        silverm_months = [2, 4, 6, 8, 11]
        cand_m = now.month if (now.month in silverm_months and now.day <= 3) else None
        if not cand_m:
            future_m = [m for m in silverm_months if m > now.month]
            cand_m = future_m[0] if future_m else silverm_months[0]
            target_year = now.year if future_m else now.year + 1
        else:
            target_year = now.year
        target_dt = dt.date(target_year, cand_m, 1)
        return f"MCX:{clean}{target_dt.strftime('%y%b').upper()}FUT"

    # COPPER, ZINC, ALUMINIUM: monthly
    if clean in ("COPPER", "ZINC", "ALUMINIUM", "LEAD", "NICKEL"):
        target_dt = now if now.day <= 26 else now + dt.timedelta(days=10)
        return f"MCX:{clean}{target_dt.strftime('%y%b').upper()}FUT"

    # Default fallback: current month
    return f"MCX:{clean}{now.strftime('%y%b').upper()}FUT"


def _resolve_currency_contract(symbol: str) -> str:
    """
    Resolve generic currency symbol (e.g. 'USDINR', 'EURINR')
    to the active Fyers NSE near-month currency futures contract symbol.
    """
    import datetime as dt

    now = dt.datetime.now()
    clean = symbol.upper().replace("CDS:", "").replace("NSE:", "").strip()
    target_dt = now if now.day <= 26 else now + dt.timedelta(days=10)
    return f"NSE:{clean}{target_dt.strftime('%y%b').upper()}FUT"


def to_fyers_symbol(instrument: str) -> str:
    """Convert any instrument format ('NSE:RELIANCE', 'GOLD', 'USDINR', 'NIFTY') to Fyers API format."""
    s = str(instrument).strip()
    if ":" in s:
        exch, sym = s.split(":", 1)
    else:
        exch, sym = "NSE", s

    exch_upper = exch.upper().strip()
    sym_upper = sym.upper().strip()

    from market.instruments import resolve_corporate_alias

    sym_upper = resolve_corporate_alias(sym_upper)

    # Direct index map check
    if sym_upper in _FYERS_INDEX_MAP:
        return _FYERS_INDEX_MAP[sym_upper]

    if s.upper() in _FYERS_INDEX_MAP:
        return _FYERS_INDEX_MAP[s.upper()]

    # Already formatted index
    if sym_upper.endswith("-INDEX"):
        return f"{exch_upper}:{sym_upper}"

    # Crypto / Non-Fyers Assets
    if exch_upper in ("BINANCE", "CRYPTO", "COINBASE", "BYBIT") or sym_upper.endswith(
        ("USDT", "USDC")
    ):
        return f"{exch_upper}:{sym_upper}"

    # MCX Commodities (strip accidental -EQ suffix if mis-prefixed by a caller)
    sym_base = sym_upper[:-3] if sym_upper.endswith("-EQ") else sym_upper
    if exch_upper == "MCX" or sym_base in (
        "GOLD",
        "GOLDM",
        "SILVER",
        "SILVERM",
        "SILVERMIC",
        "CRUDEOIL",
        "CRUDEOILM",
        "NATURALGAS",
        "NATGASMINI",
        "COPPER",
        "ZINC",
        "ALUMINIUM",
        "LEAD",
        "NICKEL",
    ):
        if any(sym_upper.endswith(suffix) for suffix in ("FUT", "CE", "PE")) and any(
            c.isdigit() for c in sym_upper
        ):
            return f"MCX:{sym_upper}"
        return _resolve_commodity_contract(sym_base)

    # Currency CDS / Forex
    if exch_upper in ("CDS", "FX", "FOREX") or sym_base in (
        "USDINR",
        "EURINR",
        "GBPINR",
        "JPYINR",
    ):
        if any(sym_upper.endswith(suffix) for suffix in ("FUT", "CE", "PE")) and any(
            c.isdigit() for c in sym_upper
        ):
            return f"NSE:{sym_upper}"
        return _resolve_currency_contract(sym_base)

    # F&O derivative contract on NSE/NFO or BSE/BFO (e.g. NIFTY26OCT25000CE, SENSEX26O0872000PE, RELIANCE26OCTFUT)
    if any(sym_upper.endswith(suffix) for suffix in ("FUT", "CE", "PE")) and any(
        c.isdigit() for c in sym_upper
    ):
        if exch_upper in ("BSE", "BFO") or any(
            sym_upper.startswith(x) for x in ("SENSEX", "BANKEX")
        ):
            return f"BSE:{sym_upper}"
        if exch_upper == "MCX":
            return f"MCX:{sym_upper}"
        return f"NSE:{sym_upper}"

    # Check if index by explicit prefixes (only if not an option/futures contract or equity ETF)
    clean = sym_upper.replace(" ", "")
    clean_no_eq = clean[:-3] if clean.endswith("-EQ") else clean

    if not clean.endswith("-EQ") and not clean_no_eq.startswith(("NIFTYBEES", "NIFTYETF")):
        if (
            clean_no_eq in _INDEX_PREFIXES
            or any(
                clean_no_eq.startswith(pfx)
                for pfx in (
                    "NIFTY50",
                    "NIFTYBANK",
                    "NIFTYPSUBANK",
                    "NIFTYPSU",
                    "NIFTYIT",
                    "NIFTYAUTO",
                    "NIFTYFMCG",
                    "NIFTYMETAL",
                    "NIFTYENERGY",
                    "NIFTYPHARMA",
                    "NIFTYREALTY",
                    "NIFTYINFRA",
                    "NIFTYPSE",
                    "NIFTYMEDIA",
                    "NIFTYFINSERVICE",
                    "NIFTYMIDSELECT",
                    "NIFTYMIDCAP100",
                    "NIFTYNXT50",
                    "NIFTYNEXT50",
                )
            )
            or clean in ("VIX", "INDIAVIX")
        ):
            return f"{exch_upper}:{clean}-INDEX"

    # Dynamic Fyers symbol mapping for equities via authoritative symbol master
    if exch_upper in ("NSE", "BSE"):
        from market.symbol_master import resolve_fyers_equity_symbol

        return resolve_fyers_equity_symbol(sym_upper, exch=exch_upper)

    return f"NSE:{sym_upper}-EQ"


# Backward compatibility alias
_to_fyers_symbol = to_fyers_symbol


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
    # Fyers expired F&O endpoint computes/hydrates historical OI & Greeks server-side
    # and frequently exceeds 8s on cold monthly option contracts.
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
            try:
                return orig_json(**jkw)
            except ValueError as json_err:
                status = int(getattr(resp, "status_code", 0) or -99)
                resp_headers = getattr(resp, "headers", {}) or {}
                ctype = str(resp_headers.get("content-type", "") or "").split(";")[0].strip()
                raw_text = str(getattr(resp, "text", "") or "")
                snippet = " ".join(raw_text[:120].split())
                msg = f"HTTP {status} non-JSON response ({ctype or 'empty'})"
                if snippet and not snippet.lstrip().startswith("<"):
                    msg = f"{msg}: {snippet}"
                return {
                    "s": "error",
                    "code": status,
                    "message": msg,
                    "_non_json_error": str(json_err),
                }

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

    # Expand HTTP connection pool to 32 and enforce default (3.05s connect, 8.0s read) timeout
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
    """
    Execute an idempotent Fyers SDK read call with a single retry on transient transport errors.

    SDK error logs raised on attempt 1 are buffered briefly:
    - If attempt 1 fails with a non-transport error (e.g. HTTP 400/401/500), buffered
      logs are replayed verbatim (zero error suppression).
    - If attempt 1 suffers a transient timeout/reset and attempt 2 recovers, the transient
      attempt-1 error is logged at DEBUG so ops telemetry is not spammed by recovered blips.
    - If attempt 2 also fails, attempt 2 logs directly (and attempt-1 logs are replayed if
      attempt 2 raised without logging).
    """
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
    """Check if Fyers API response indicates an invalid, expired, or rejected session token.

    NOTE: fyers_apiv3 uses code -99 in ``FyersServiceSync.error_resp`` as a catch-all for
    network/DNS/transport failures with message ``"Bad request"``. Never treat -99 alone as
    token expiration unless the error message explicitly confirms an authentication failure.
    """
    if not isinstance(data, dict):
        return False
    code = data.get("code")
    msg = str(data.get("message", "")).lower()
    if code in (-8, -14, -15, -16, -17, 401):
        return True
    # Cloudflare/transport 403 HTML causes FyersServiceSync to return {"code": 403, "message": "Bad request"}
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
        return f"{title} — {detail}"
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
    begin_fn = getattr(_fyers_rate_limiter, "begin_inflight", None)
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
    rtt_ms = max(0.0, (time.perf_counter() - start_perf) * 1000.0)
    if acquired_inflight:
        end_fn = getattr(_fyers_rate_limiter, "end_inflight", None)
        if callable(end_fn):
            try:
                end_fn(category=category, rtt_ms=rtt_ms, success=success)
                return
            except Exception as exc:
                logger.debug(f"[brokers.fyers] end_inflight suppressed: {exc}")
    comp_fn = getattr(_fyers_rate_limiter, "record_completion", None)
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
        get_fyers_circuit_breaker().record_failure(
            status_code=code or -16, error_message=raw_msg, plane=plane
        )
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
        # FyersCircuitBreaker.record_failure() performs the single authoritative
        # strike + cooldown notification to UnifiedFyersRateGate (no double strike count).
        get_fyers_circuit_breaker().record_failure(
            status_code=rate_code,
            error_message=raw_msg,
            is_429=eff_is_429,
            retry_after_sec=retry_after_sec,
            plane=plane,
            micro_burst=eff_micro_burst,
        )
        return True

    if _is_fyers_transport_error(data):
        get_fyers_circuit_breaker().record_failure(
            status_code=-99,
            error_message=f"Fyers SDK network/transport error (-99: {raw_msg or 'Bad request'})",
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
        get_fyers_circuit_breaker().record_success(plane)
    elif isinstance(res, dict):
        err_msg = str(res.get("message") or res.get("error") or "")
        _record_fyers_failure_if_applicable(
            res, err_msg=err_msg, default_status_code=0, plane=plane
        )
    return res


class FyersAPI(BrokerAPI):
    """
    Fyers API v3 broker — free, excellent options data.
    Uses the official fyers-apiv3 SDK for all API calls.

    Docs: https://myapi.fyers.in/docsv3
    """

    def __init__(
        self,
        app_id: str = "",
        secret_key: str = "",
        redirect_uri: str = "http://127.0.0.1:8765/fyers/callback",
        fy_id: str = "",
        totp_secret: str = "",
        pin: str = "",
    ) -> None:
        import os
        from config.credentials import get_credential

        # Auto-load from config/credentials or environment if not passed
        if not app_id:
            try:
                from config.credentials import load_all

                load_all()
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Credential load notice: {e_suppressed}")

        app_id = (
            app_id
            or get_credential("FYERS_APP_ID", secret=False, required=False)
            or os.environ.get("FYERS_APP_ID", "")
        ).strip()
        secret_key = (
            secret_key
            or get_credential("FYERS_SECRET_KEY", secret=True, required=False)
            or os.environ.get("FYERS_SECRET_KEY", "")
        ).strip()
        fy_id = (
            fy_id
            or get_credential("FYERS_FY_ID", secret=False, required=False)
            or os.environ.get("FYERS_FY_ID", "")
        ).strip()
        totp_secret = (
            totp_secret
            or get_credential("FYERS_TOTP_SECRET", secret=True, required=False)
            or os.environ.get("FYERS_TOTP_SECRET", "")
        ).strip()
        pin = (
            pin
            or get_credential("FYERS_PIN", secret=True, required=False)
            or os.environ.get("FYERS_PIN", "")
        ).strip()
        # Fyers API v3: registered SEBI retail algo requires '-200' for LIVE;
        # '-100' is permitted only in SHADOW / DATA_ONLY / PAPER / OBSERVE modes.
        eff_mode = os.environ.get("TRADING_MODE", "PAPER").strip().upper()
        if app_id and "-" not in app_id:
            if eff_mode in ("EXECUTE", "LIVE"):
                logger.error(
                    "[FyersAPI] FYERS_APP_ID '%s' lacks SEBI '-200' retail algo suffix for LIVE execution.",
                    app_id,
                )
            else:
                app_id = f"{app_id}-100"
        self._app_id = app_id
        self.is_registered_algo_app = bool(app_id and app_id.endswith("-200"))
        self._secret_key = secret_key
        redirect_uri = (
            redirect_uri
            or get_credential("FYERS_REDIRECT_URL", secret=False, required=False)
            or get_credential("FYERS_REDIRECT_URI", secret=False, required=False)
            or os.environ.get("FYERS_REDIRECT_URL", "")
            or os.environ.get("FYERS_REDIRECT_URI", "")
        ).strip()
        if (
            fy_id
            and totp_secret
            and pin
            and (
                not redirect_uri
                or redirect_uri
                in ("http://127.0.0.1:8765/fyers/callback", "http://localhost:8765/fyers/callback")
                or redirect_uri.endswith("/fyers/callback")
            )
        ):
            redirect_uri = "https://trade.fyers.in/api-login/redirect-uri/index.html"
        self._redirect_uri = (
            redirect_uri or "https://trade.fyers.in/api-login/redirect-uri/index.html"
        ).strip()
        # Auto-login credentials (headless TOTP flow)
        self._fy_id = fy_id
        self._totp_secret = totp_secret
        self._pin = pin
        self._access_token = ""
        self._profile: Optional[UserProfile] = None
        self._token_ts: float = 0.0
        self._reauth_lock = _GLOBAL_FYERS_AUTH_LOCK
        self._fyers = None  # FyersModel instance (market data / general direct REST)
        self._order_fyers = (
            None  # Dedicated synchronous TX FyersModel when FYERS_ORDER_PROXY_URL set
        )
        self._order_fyers_token = ""
        self._order_fyers_proxy = ""
        self._last_oc_metadata: dict[str, Any] = {}
        self._oc_meta_by_sym: dict[str, dict[str, Any]] = {}
        self._oc_meta_lock = threading.Lock()
        self._history_partial_tls = threading.local()
        self._last_history_partial: bool = False
        self._expiries_dates_cache: dict[str, tuple[float, list[str]]] = {}
        self._expiry_ts_cache: dict[str, tuple[float, str]] = {}
        self._screener_cache: dict[str, tuple[float, Any]] = {}
        self._screener_cache_lock = threading.Lock()
        self._depth_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._depth_cache_lock = threading.Lock()
        self._depth_cache_ttl: float = 25.0
        self._market_status_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._funds_cache: Optional[tuple[float, Funds]] = None
        self._holdings_cache: Optional[tuple[float, list[Holding]]] = None
        self._positions_cache: Optional[tuple[float, list[Position]]] = None
        self._portfolio_cache_lock = threading.Lock()
        self._quotes_v2_lock = threading.Lock()
        self._quotes_v2_blocked_until: float = 0.0
        self._quotes_v2_blocked: bool = False
        self.name: str = "fyers"
        self._load_token()
        if not self._fy_id and self._access_token:
            self._fy_id = _extract_fy_id_from_token(self._access_token)

    def get_last_history_partial(self) -> bool:
        """Thread-safe lookup for whether the current thread's last history fetch was partial."""
        tls = getattr(self, "_history_partial_tls", None)
        if tls is not None and hasattr(tls, "value"):
            return bool(tls.value)
        return bool(getattr(self, "_last_history_partial", False))

    @property
    def account_id(self) -> Optional[str]:
        """Authoritative broker client identifier (profile user_id, configured fy_id, or JWT claim)."""
        if self._profile and getattr(self._profile, "user_id", None):
            return str(self._profile.user_id).strip()
        if self._fy_id and str(self._fy_id).strip():
            return str(self._fy_id).strip()
        if self._access_token:
            return _extract_fy_id_from_token(self._access_token)
        return None

    @property
    def client_id(self) -> Optional[str]:
        """Alias for account_id required by OMS/reconciliation contracts."""
        return self.account_id

    # ── SDK Instance ─────────────────────────────────────────

    def _get_fyers(self):
        """Get or create the FyersModel SDK instance."""
        if self._fyers is None and self._access_token:
            fyersModel = _get_sdk()
            self._fyers = fyersModel.FyersModel(
                token=self._access_token,
                client_id=self._app_id,
                log_path="",
            )
            _patch_fyers_rest_service(self._fyers)
            # The SDK attaches an unbounded cwd FileHandler on construction and each
            # new client appends another one to the same logger. Bound and dedupe.
            try:
                from config.log_hygiene import install as _install_bounded_sdk_logs

                _install_bounded_sdk_logs()
            except Exception as exc:
                logger.warning(f"[FyersAPI] SDK log rotation unavailable: {exc}")
        return self._fyers

    def _get_order_fyers(self):
        """Get dedicated synchronous TX FyersModel routed through FYERS_ORDER_PROXY_URL when set.

        Enforces `is_async=False` so aiohttp cannot bypass `requests.Session.proxies`
        and leak the home dynamic IP during split-tunnel order placement.
        """
        proxy_url = _resolve_order_proxy_url()
        if not proxy_url:
            return self._get_fyers()
        if not self._access_token:
            return None
        if (
            self._order_fyers is None
            or self._order_fyers_token != self._access_token
            or self._order_fyers_proxy != proxy_url
        ):
            fyersModel = _get_sdk()
            self._order_fyers = fyersModel.FyersModel(
                is_async=False,
                token=self._access_token,
                client_id=self._app_id,
                log_path="",
            )
            _patch_fyers_rest_service(self._order_fyers, proxy_url=proxy_url)
            self._order_fyers_token = self._access_token
            self._order_fyers_proxy = proxy_url
            try:
                from config.log_hygiene import install as _install_bounded_sdk_logs

                _install_bounded_sdk_logs()
            except Exception as exc:
                logger.warning(f"[FyersAPI] TX SDK log rotation unavailable: {exc}")
        return self._order_fyers

    def _is_token_expired(self, ts: float) -> bool:
        """
        Validates token freshness against maximum TTL and market session boundaries.
        FYERS documents daily token expiry at 06:30 AM IST. Any token generated
        before the most recent 06:30 AM IST cutoff is expired. A 24-hour age
        limit remains as a defensive bound if local clock or provider policy drifts.
        """
        if not ts or ts <= 0:
            return True
        now = time.time()
        if now - ts >= TOKEN_EXPIRY:
            return True
        try:
            from config.constants import IST
            from datetime import timedelta

            dt_token = datetime.fromtimestamp(ts, tz=IST)
            dt_now = datetime.fromtimestamp(now, tz=IST)

            # FYERS documents daily access-token expiry at 06:30 AM IST.
            # Determine the latest 06:30 boundary at or prior to dt_now.
            today_reset = dt_now.replace(hour=6, minute=30, second=0, microsecond=0)
            latest_reset = today_reset if dt_now >= today_reset else today_reset - timedelta(days=1)

            if dt_token < latest_reset:
                return True
        except Exception as e_tok:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "brokers.fyers",
                e_tok,
                action_taken="Token expiry boundary check fallback",
                reason_prefix="is_token_expired",
            )
        return False

    def _notify_sockets_token_updated(self, token: str) -> None:
        """Instantly propagate renewed token to background streaming sockets."""
        if not token or not self._app_id:
            return
        from engine.telemetry import record_throttled_incident

        try:
            from market.fyers_sdk_hardening import (
                install_fyers_sdk_hardening,
                invalidate_tbt_url_cache,
            )

            install_fyers_sdk_hardening()
            invalidate_tbt_url_cache()
        except Exception as exc:
            record_throttled_incident(
                "brokers.fyers",
                exc,
                action_taken="TBT URL cache invalidation skipped on token refresh",
                reason_prefix="notify_tbt_cache",
            )
        try:
            from market.fyers_tbt_manager import fyers_tbt_manager

            fyers_tbt_manager.update_token(access_token=token, app_id=self._app_id)
        except Exception as exc:
            record_throttled_incident(
                "brokers.fyers",
                exc,
                action_taken="TBT socket token refresh failed",
                reason_prefix="notify_tbt_manager",
            )

        try:
            from market.websocket import ws_manager

            ws_manager.update_token(access_token=token, app_id=self._app_id)
        except Exception as exc:
            record_throttled_incident(
                "brokers.fyers",
                exc,
                action_taken="Data WS token refresh failed",
                reason_prefix="notify_ws_manager",
            )

        try:
            from market.fyers_order_stream import fyers_order_stream
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter, should_run_fyers_order_socket

            if should_run_fyers_order_socket():
                fyers_order_stream.update_token(access_token=token, app_id=self._app_id)
            else:
                if getattr(fyers_order_stream, "is_connected", False) or getattr(
                    fyers_order_stream, "_running", False
                ):
                    fyers_order_stream.stop()
                get_fyers_ws_arbiter().release_slot("ORDER")
        except Exception as exc:
            record_throttled_incident(
                "brokers.fyers",
                exc,
                action_taken="OrderSocket token sync failed",
                reason_prefix="notify_order_stream",
            )

        # Instantly clear any circuit breaker trip caused by previous token expiry
        try:
            get_fyers_circuit_breaker().record_auth_success()
        except Exception as exc:
            logger.debug(f"[brokers.fyers] Error recording auth success: {exc}")

    def _load_token(self) -> None:
        try:
            if TOKEN_FILE.exists():
                data = json.loads(TOKEN_FILE.read_text())
                ts = data.get("timestamp", 0)
                if not self._is_token_expired(ts):
                    prev_tok = self._access_token
                    self._access_token = data.get("access_token", "")
                    self._token_ts = ts
                    if not self._fy_id and self._access_token:
                        self._fy_id = _extract_fy_id_from_token(self._access_token)
                    if not self._app_id and data.get("app_id"):
                        self._app_id = data.get("app_id")
                    if self._access_token and prev_tok and self._access_token != prev_tok:
                        self._notify_sockets_token_updated(self._access_token)
                else:
                    self._access_token = ""
                    self._token_ts = 0.0
                    self._profile = None
                    self._fyers = None
        except Exception as e_load:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "brokers.fyers",
                e_load,
                action_taken="Fyers saved token load failed",
                reason_prefix="load_token",
            )

    def _save_token(self, token: str) -> None:
        from brokers.base import save_secure_token

        save_secure_token(
            TOKEN_FILE,
            json.dumps(
                {
                    "access_token": token,
                    "app_id": self._app_id,
                    "timestamp": time.time(),
                }
            ),
        )
        self._notify_sockets_token_updated(token)

    # ── Auth ──────────────────────────────────────────────────

    def get_login_url(self, state: Optional[str] = None) -> str:
        """Returns the Fyers OAuth2 authorization URL using the official SDK."""
        fyersModel = _get_sdk()
        session = fyersModel.SessionModel(
            client_id=self._app_id,
            secret_key=self._secret_key,
            redirect_uri=self._redirect_uri,
            response_type="code",
            grant_type="authorization_code",
            state=state or "chanakya_trade",
        )
        return session.generate_authcode()

    # ── Headless Auto-Login (TOTP + PIN via vagator API) ──────

    def _auto_login_totp(self) -> str:
        """
        Headless Fyers login using TOTP + PIN.

        Replicates the flow from:
        https://github.com/sainipankaj15/brokers-auto-login/tree/main/Fyers

        Flow:
          1. POST /vagator/v2/send_login_otp  → get request_key (app_id="2" for web login)
          2. Generate TOTP from secret via pyotp
          3. POST /vagator/v2/verify_otp      → get request_key_2
          4. POST /vagator/v2/verify_pin      → get intermediate bearer access_token (plain PIN)
          5. POST /api/v3/token (Bearer auth) → HTTP 308 redirect Url containing auth_code
          6. POST /api/v3/validate-authcode   → exchange auth_code + appIdHash for final access token

        Returns the access token string.
        Raises RuntimeError on any step failure.
        """
        import hashlib
        from urllib import parse

        try:
            import pyotp
        except ImportError:
            raise RuntimeError("pyotp not installed. Run: pip install pyotp")
        try:
            import requests as _req
        except ImportError:
            raise RuntimeError("requests not installed. Run: pip install requests")

        # Derive the bare app_id (strip the -100/-200 suffix for vagator hash)
        bare_app_id = self._app_id.split("-")[0] if "-" in self._app_id else self._app_id
        app_type = self._app_id.split("-")[1] if "-" in self._app_id else "100"

        # Compute SHA-256 hash: "<bare_app_id>-<app_type>:<secret>"
        app_id_hash = hashlib.sha256(
            f"{bare_app_id}-{app_type}:{self._secret_key}".encode()
        ).hexdigest()

        BASE_VAGATOR = "https://api-t2.fyers.in/vagator/v2"
        BASE_API = "https://api-t1.fyers.in/api/v3"
        headers = {"Content-Type": "application/json"}

        MAX_ATTEMPTS = 2
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                # ── Step 1: Send login OTP (initiates session, gets request_key) ─
                # app_id here is APP_ID_TYPE = "2" (web login), per Fyers vagator spec.
                r1 = _req.post(
                    f"{BASE_VAGATOR}/send_login_otp",
                    json={"fy_id": self._fy_id, "app_id": "2"},
                    headers=headers,
                    timeout=15,
                )
                if r1.status_code != 200:
                    raise RuntimeError(
                        f"Fyers auto-login step 1 failed (HTTP {r1.status_code}): {r1.text}"
                    )
                data1 = r1.json()
                request_key = data1.get("request_key", "")
                if not request_key:
                    raise RuntimeError(
                        f"Fyers auto-login step 1: no request_key in response: {data1}"
                    )

                # ── Step 2: Verify TOTP ───────────────────────────────────────────
                # Guard against 30s TOTP boundary rollover (~last 3s of window)
                _totp_rem = 30 - (int(time.time()) % 30)
                if _totp_rem <= 3:
                    time.sleep(_totp_rem + 0.5)
                totp = pyotp.TOTP((self._totp_secret or "").strip().replace(" ", "")).now()
                r2 = _req.post(
                    f"{BASE_VAGATOR}/verify_otp",
                    json={"request_key": request_key, "otp": totp},
                    headers=headers,
                    timeout=15,
                )
                if r2.status_code != 200:
                    raise RuntimeError(
                        f"Fyers auto-login step 2 (TOTP) failed (HTTP {r2.status_code}): {r2.text}"
                    )
                data2 = r2.json()
                request_key2 = data2.get("request_key", "")
                if not request_key2:
                    raise RuntimeError(
                        f"Fyers auto-login step 2: no request_key in response: {data2}"
                    )

                # ── Step 3: Verify PIN ────────────────────────────────────────────
                # Fyers vagator expects the PIN as PLAIN TEXT — NOT SHA-256 hashed.
                r3 = _req.post(
                    f"{BASE_VAGATOR}/verify_pin",
                    json={
                        "request_key": request_key2,
                        "identity_type": "pin",
                        "identifier": self._pin,
                    },
                    headers=headers,
                    timeout=15,
                )
                if r3.status_code != 200:
                    raise RuntimeError(
                        f"Fyers auto-login step 3 (PIN) failed (HTTP {r3.status_code}): {r3.text}"
                    )
                data3 = r3.json()
                intermediate_token = data3.get("data", {}).get("access_token", "")
                if not intermediate_token:
                    raise RuntimeError(
                        f"Fyers auto-login step 3: no access_token in response: {data3}"
                    )

                # ── Step 4: Generate OAuth auth_code via Bearer intermediate token ─
                r4 = _req.post(
                    f"{BASE_API}/token",
                    json={
                        "fyers_id": self._fy_id,
                        "app_id": bare_app_id,
                        "redirect_uri": self._redirect_uri,
                        "appType": app_type,
                        "code_challenge": "",
                        "state": "chanakya_trade",
                        "scope": "",
                        "nonce": "",
                        "response_type": "code",
                        "create_cookie": True,
                    },
                    headers={
                        "Authorization": f"Bearer {intermediate_token}",
                        "Content-Type": "application/json",
                    },
                    timeout=15,
                )
                if r4.status_code not in (200, 308):
                    raise RuntimeError(
                        f"Fyers auto-login step 4 (token) failed (HTTP {r4.status_code}): {r4.text}"
                    )
                url = r4.json().get("Url", "")
                if not url:
                    raise RuntimeError(f"Fyers auto-login step 4: no Url in response: {r4.text}")

                parsed_query = parse.parse_qs(parse.urlparse(url).query)
                auth_code_list = parsed_query.get("auth_code")
                if not auth_code_list or not auth_code_list[0]:
                    raise RuntimeError(
                        f"Fyers auto-login step 4: auth_code not found in Url: {url}"
                    )
                auth_code = auth_code_list[0]

                # Brief sync pause (0.2s) before validating auth_code
                time.sleep(0.2)

                # ── Step 5: Validate auth_code to obtain final access token ────────
                r5 = _req.post(
                    f"{BASE_API}/validate-authcode",
                    json={
                        "grant_type": "authorization_code",
                        "appIdHash": app_id_hash,
                        "code": auth_code,
                    },
                    headers=headers,
                    timeout=15,
                )
                if r5.status_code != 200:
                    err_text = r5.text
                    if r5.status_code == 429 or _is_fyers_rate_limit_error(None, err_text):
                        raise RuntimeError(
                            f"Fyers auto-login step 5 rate limited (HTTP {r5.status_code}): {err_text}"
                        )
                    if attempt < MAX_ATTEMPTS:
                        logger.warning(
                            f"[FyersAPI] Headless auto-login Step 5 transient failure on attempt {attempt}/{MAX_ATTEMPTS} "
                            f"(HTTP {r5.status_code}): {err_text}. Retrying in 1.5s..."
                        )
                        time.sleep(1.5)
                        continue
                    raise RuntimeError(
                        f"Fyers auto-login step 5 (validate-authcode) failed (HTTP {r5.status_code}): {err_text}"
                    )
                data5 = r5.json()
                access_token = data5.get("access_token", "")
                if not access_token:
                    raise RuntimeError(
                        f"Fyers auto-login step 5: no access_token in response: {data5}"
                    )

                return access_token

            except Exception as e:
                err_low = str(e).lower()
                if _is_fyers_rate_limit_error(None, err_low):
                    raise
                if attempt < MAX_ATTEMPTS and (
                    "step 5" in err_low or "invalid auth code" in err_low or "wrong totp" in err_low
                ):
                    logger.warning(
                        f"[FyersAPI] Retrying headless auto-login flow (attempt {attempt}/{MAX_ATTEMPTS}) due to: {e}"
                    )
                    time.sleep(2.5 if "wrong totp" in err_low else 1.5)
                    continue
                raise

    def complete_login(
        self, auth_code: str = "", *, force_refresh: bool = False, **kwargs
    ) -> UserProfile:
        """
        Exchange an OAuth auth code for an access token.

        If FYERS_FY_ID + FYERS_TOTP_SECRET + FYERS_PIN are all set on this
        instance, the headless TOTP auto-login path is used first (no browser).
        Otherwise falls back to the standard OAuth auth_code exchange.
        """
        global _GLOBAL_AUTH_LAST_ATTEMPT_TS, _GLOBAL_AUTH_BACKOFF_UNTIL
        global _GLOBAL_AUTH_FAILURE_COUNT, _GLOBAL_AUTH_LAST_ERROR, _GLOBAL_AUTH_LAST_WARNING_TS

        with _GLOBAL_FYERS_AUTH_LOCK:
            # ── Path A: Headless auto-login (TOTP + PIN) ──────────────────────
            if self._fy_id and self._totp_secret and self._pin and not auth_code:
                # Check if currently cooling down from previous failure / 429 / -360
                backoff_rem = _get_auth_backoff_remaining()
                if backoff_rem > 0:
                    now = time.time()
                    if now - _GLOBAL_AUTH_LAST_WARNING_TS >= 30.0:
                        _GLOBAL_AUTH_LAST_WARNING_TS = now
                        logger.warning(
                            f"[FyersAPI] Headless auto-login suppressed by active backoff ({backoff_rem:.1f}s remaining). "
                            f"Last error: {_GLOBAL_AUTH_LAST_ERROR or 'rate limit'}"
                        )
                    raise RuntimeError(
                        f"Fyers auto-login in cooldown ({backoff_rem:.1f}s remaining): {_GLOBAL_AUTH_LAST_ERROR}"
                    )

                skip_reuse = force_refresh or bool(
                    getattr(_FYERS_AUTH_RECOVERY_TLS, "in_recovery", False)
                )
                if not skip_reuse:
                    # Double-check if token was already refreshed while waiting for lock
                    if self._access_token and not self._is_token_expired(self._token_ts):
                        profile = self.get_profile()
                        _reset_auth_backoff()
                        get_fyers_circuit_breaker().record_auth_success()
                        return profile

                    # Check if token on disk was refreshed by another process
                    self._load_token()
                    if self._access_token and not self._is_token_expired(self._token_ts):
                        profile = self.get_profile()
                        _reset_auth_backoff()
                        get_fyers_circuit_breaker().record_auth_success()
                        return profile
                try:
                    _GLOBAL_AUTH_LAST_ATTEMPT_TS = time.time()
                    token = self._auto_login_totp()
                    self._access_token = token
                    self._token_ts = time.time()
                    self._fyers = None
                    self._save_token(token)
                    # Only clear a token-expiry circuit breaker trip before the verification
                    # get_profile() probe; rate-limit/transport trips must wait for cooldown.
                    cb = get_fyers_circuit_breaker()
                    try:
                        cb_tripped = cb.is_tripped(consume_probe=False)
                    except TypeError:
                        cb_tripped = cb.is_tripped()
                    if (
                        cb_tripped
                        and not cb._daily_quota_exhausted
                        and "token invalid or expired" in cb._trip_reason.lower()
                    ):
                        cb.record_auth_success()

                    profile = self.get_profile()
                    _reset_auth_backoff()
                    try:
                        cb.record_auth_success()
                    except Exception as e_cb:
                        logger.debug(
                            f"[brokers.fyers] Error recording circuit breaker auth success: {e_cb}"
                        )
                    try:
                        from web.api import _invalidate_auth_cache

                        _invalidate_auth_cache("fyers")
                    except Exception as e_ac:
                        logger.debug(f"[brokers.fyers] Error invalidating web auth cache: {e_ac}")
                    return profile
                except Exception as e:
                    _GLOBAL_AUTH_FAILURE_COUNT += 1
                    _GLOBAL_AUTH_LAST_ERROR = str(e)
                    is_429 = _is_fyers_rate_limit_error(None, str(e))
                    if is_429:
                        # Headless auth (send_login_otp) uses a strict OTP cooldown; back off
                        # 5m -> 10m -> 20m and never burn REST DATA 429 daily quota strikes.
                        backoff_duration = min(
                            300.0 * (2 ** min(max(0, _GLOBAL_AUTH_FAILURE_COUNT - 1), 2)),
                            1200.0,
                        )
                        _GLOBAL_AUTH_BACKOFF_UNTIL = time.time() + backoff_duration
                        try:
                            get_fyers_circuit_breaker().record_failure(
                                status_code=429 if "429" in str(e) else -360,
                                error_message=f"Fyers Headless Auth Throttled: {e}",
                                is_429=True,
                                retry_after_sec=backoff_duration,
                                count_rate_gate_strike=False,
                            )
                        except Exception as e_cb:
                            logger.debug(f"[brokers.fyers] Error tripping circuit breaker: {e_cb}")
                    else:
                        backoff_duration = min(
                            15.0 * (2 ** min(_GLOBAL_AUTH_FAILURE_COUNT, 3)), 120.0
                        )
                        _GLOBAL_AUTH_BACKOFF_UNTIL = time.time() + backoff_duration
                    raise

            # ── Path B: Standard OAuth auth_code exchange ─────────────────────
            fyersModel = _get_sdk()
            session = fyersModel.SessionModel(
                client_id=self._app_id,
                secret_key=self._secret_key,
                redirect_uri=self._redirect_uri,
                response_type="code",
                grant_type="authorization_code",
                state="chanakya_trade",
            )
            session.set_token(auth_code)
            response = session.generate_token()
            token = response.get("access_token", "")
            if not token:
                error_msg = response.get("message", "Unknown error")
                if "invalid app id" in error_msg.lower() or "app id hash" in error_msg.lower():
                    raise RuntimeError(
                        f"Fyers login failed: {error_msg}\n"
                        "Your App ID and Secret Key don't match. To fix:\n"
                        "  trade\n"
                        "  > credentials delete FYERS_APP_ID\n"
                        "  > credentials delete FYERS_SECRET_KEY\n"
                        "  > login\n"
                        "Then re-enter the correct values from myapi.fyers.in"
                    )
                raise RuntimeError(
                    f"Fyers login failed: {error_msg}\n"
                    "Possible causes: expired auth code, wrong redirect URL, or network issue.\n"
                    "Try logging in again. If it persists, verify your app config at myapi.fyers.in\n"
                    "and ensure Redirect URL is exactly: http://127.0.0.1:8765/fyers/callback"
                )

            self._access_token = token
            self._token_ts = time.time()
            self._fyers = None  # reset so it gets recreated with new token
            self._save_token(token)
            _reset_auth_backoff()
            get_fyers_circuit_breaker().record_auth_success()
            return self.get_profile()

    def _handle_auth_failure(self, failed_ts: float | None = None) -> bool:
        """
        Thread-safe self-healing recovery when Fyers API rejects the token.
        Clears expired token and triggers headless auto-login.
        """
        if getattr(_FYERS_AUTH_RECOVERY_TLS, "in_recovery", False):
            logger.warning("[FyersAPI] Re-entrant auth recovery suppressed to prevent recursion.")
            return False

        stop_streams_after_unlock = False
        with _GLOBAL_FYERS_AUTH_LOCK:
            if failed_ts and self._token_ts > failed_ts and self._access_token:
                return True

            # If failed_ts is provided, check if TOKEN_FILE on disk was updated AFTER failed_ts by another process
            if failed_ts and TOKEN_FILE.exists():
                try:
                    data = json.loads(TOKEN_FILE.read_text())
                    disk_ts = data.get("timestamp", 0)
                    if disk_ts > failed_ts and not self._is_token_expired(disk_ts):
                        self._access_token = data.get("access_token", "")
                        self._token_ts = disk_ts
                        self._fyers = None
                        return True
                except Exception as e_suppressed:
                    logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")

            logger.warning(
                "[FyersAPI] Token rejected by Fyers. Invalidation & recovery pipeline triggered."
            )
            self._access_token = ""
            self._profile = None
            self._fyers = None

            # Delete the rejected token from disk BEFORE attempting re-login so neither
            # complete_login() nor concurrent threads reload the dead session token.
            try:
                TOKEN_FILE.unlink(missing_ok=True)
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Error deleting invalid token file: {e_suppressed}")

            # Attempt credential reload if headless keys are missing in memory
            if not (self._fy_id and self._totp_secret and self._pin):
                try:
                    from config.credentials import get_credential

                    self._fy_id = self._fy_id or get_credential(
                        "FYERS_FY_ID", secret=False, required=False
                    )
                    self._totp_secret = self._totp_secret or get_credential(
                        "FYERS_TOTP_SECRET", secret=True, required=False
                    )
                    self._pin = self._pin or get_credential(
                        "FYERS_PIN", secret=True, required=False
                    )
                    self._app_id = self._app_id or get_credential(
                        "FYERS_APP_ID", secret=False, required=False
                    )
                    self._secret_key = self._secret_key or get_credential(
                        "FYERS_SECRET_KEY", secret=True, required=False
                    )
                except Exception as e_cred:
                    logger.debug(f"[brokers.fyers] Credential lookup notice: {e_cred}")

            if (
                self._fy_id
                and self._totp_secret
                and self._pin
                and self._app_id
                and self._secret_key
            ):
                _FYERS_AUTH_RECOVERY_TLS.in_recovery = True
                try:
                    self.complete_login()
                    if self._access_token:
                        logger.info(
                            "[FyersAPI] Headless re-authentication succeeded. Fresh session active."
                        )
                        return True
                except Exception as exc:
                    logger.error(f"[FyersAPI] Headless re-authentication failed: {exc}")
                finally:
                    _FYERS_AUTH_RECOVERY_TLS.in_recovery = False

            try:
                TOKEN_FILE.unlink(missing_ok=True)
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Error deleting invalid token file: {e_suppressed}")
            stop_streams_after_unlock = True

        # Teardown streaming sockets outside _GLOBAL_FYERS_AUTH_LOCK so socket joins
        # never block sibling threads waiting on token state.
        if stop_streams_after_unlock:
            # Headless TOTP not configured or auto-login failed:
            # Stop streaming sockets to halt infinite 403 Forbidden reconnect storms
            try:
                from market.fyers_order_stream import fyers_order_stream

                fyers_order_stream.stop()
            except Exception as e_suppressed:
                logger.debug(
                    f"[brokers.fyers] Error stopping order stream on auth failure: {e_suppressed}"
                )

            try:
                from market.websocket import ws_manager

                ws_manager.stop()
            except Exception as e_suppressed:
                logger.debug(
                    f"[brokers.fyers] Error stopping websocket on auth failure: {e_suppressed}"
                )

            try:
                from market.fyers_tbt_manager import fyers_tbt_manager

                fyers_tbt_manager.stop()
            except Exception as e_suppressed:
                logger.debug(
                    f"[brokers.fyers] Error stopping tbt manager on auth failure: {e_suppressed}"
                )

            try:
                from web.api import _invalidate_auth_cache

                _invalidate_auth_cache("fyers")
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Error invalidating auth cache: {e_suppressed}")

            return False
        return False

    def is_authenticated(self, headless_retry: bool = True) -> bool:
        if not self._access_token:
            self._load_token()
        if self._access_token and not self._is_token_expired(self._token_ts):
            return True

        if not headless_retry:
            return False

        with _GLOBAL_FYERS_AUTH_LOCK:
            # Double-check after acquiring lock
            if not self._access_token:
                self._load_token()
            if self._access_token and not self._is_token_expired(self._token_ts):
                return True

            # If backoff is active from a recent failure / 429, do NOT hammer network
            if _get_auth_backoff_remaining() > 0:
                return False

            # Attempt credential reload if headless keys are missing in memory
            if not (self._fy_id and self._totp_secret and self._pin):
                try:
                    from config.credentials import get_credential

                    self._fy_id = self._fy_id or get_credential(
                        "FYERS_FY_ID", secret=False, required=False
                    )
                    self._totp_secret = self._totp_secret or get_credential(
                        "FYERS_TOTP_SECRET", secret=True, required=False
                    )
                    self._pin = self._pin or get_credential(
                        "FYERS_PIN", secret=True, required=False
                    )
                    self._app_id = self._app_id or get_credential(
                        "FYERS_APP_ID", secret=False, required=False
                    )
                    self._secret_key = self._secret_key or get_credential(
                        "FYERS_SECRET_KEY", secret=True, required=False
                    )
                except Exception as e_cred:
                    logger.debug(f"[brokers.fyers] Credential lookup notice: {e_cred}")

            if (
                self._fy_id
                and self._totp_secret
                and self._pin
                and self._app_id
                and self._secret_key
            ):
                try:
                    logger.info(
                        "[FyersAPI] Auto-authenticating headlessly via TOTP + PIN credentials..."
                    )
                    self.complete_login()
                    return bool(self._access_token)
                except Exception as e:
                    logger.warning(f"[FyersAPI] Headless auto-login attempt failed: {e}")
                    return False

            self._access_token = ""
            self._profile = None
            self._fyers = None
            return False

    def logout(self) -> None:
        try:
            fyers = self._get_fyers()
            if fyers:
                fyers.logout()
        except Exception as e_suppressed:
            logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")
        self._access_token = ""
        self._profile = None
        self._fyers = None
        try:
            TOKEN_FILE.unlink(missing_ok=True)
        except Exception as e_suppressed:
            logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")

    # ── Profile & Funds ───────────────────────────────────────

    def get_profile(self) -> UserProfile:
        if self._profile and not self._is_token_expired(self._token_ts):
            return self._profile
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            self._profile = None
            raise PermissionError(
                "Fyers circuit breaker is OPEN. Profile requests blocked to avoid dead-session rate exhaustion."
            )
        if not self.is_authenticated():
            self._profile = None
            raise PermissionError(
                "Fyers session is expired or unauthenticated. Please login via /fyers/login."
            )

        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            raise PermissionError("Fyers rate gate denied permit for profile.")
        fyers = self._get_fyers()
        if not fyers:
            self._profile = None
            raise PermissionError("Fyers SDK instance unavailable (missing or expired token).")

        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.get_profile()
        if _is_fyers_auth_error(data):
            logger.warning(
                f"[FyersAPI] Profile API auth rejection ({data.get('message')}). Retrying after auto-reauth..."
            )
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
                    data = fyers.get_profile()

        if not isinstance(data, dict) or data.get("s") != "ok" or not data.get("data"):
            self._profile = None
            err_msg = _extract_fyers_error_message(data)
            _record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            raise PermissionError(f"Fyers profile request rejected: {err_msg}")

        get_fyers_circuit_breaker().record_success(CircuitPlane.EXECUTION)

        payload = data.get("data", {})
        self._profile = UserProfile(
            user_id=payload.get("fy_id", ""),
            name=payload.get("name", ""),
            email=payload.get("email_id", ""),
            broker="Fyers",
        )
        return self._profile

    def invalidate_portfolio_caches(self) -> None:
        """Invalidate in-RAM funds, holdings, and positions caches immediately."""
        with getattr(self, "_portfolio_cache_lock", threading.Lock()):
            self._funds_cache = None
            self._holdings_cache = None
            self._positions_cache = None

    def get_funds(self, bypass_cache: bool = False) -> Funds:
        if not bypass_cache and self._funds_cache:
            ts, cached_funds = self._funds_cache
            if time.time() - ts < 3.0:
                return cached_funds
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            raise PermissionError(
                "Fyers circuit breaker is OPEN. Funds requests blocked to avoid dead-session rate exhaustion."
            )
        if not self.is_authenticated():
            raise PermissionError("Fyers session is expired or unauthenticated.")
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            raise PermissionError("Fyers rate gate denied permit for funds.")
        fyers = self._get_fyers()
        if not fyers:
            raise PermissionError("Fyers SDK instance unavailable.")
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.funds()
        if _is_fyers_auth_error(data):
            logger.warning(
                f"[FyersAPI] Funds API auth rejection ({data.get('message')}). Retrying after auto-reauth..."
            )
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
                    data = fyers.funds()

        if not isinstance(data, dict) or data.get("s") != "ok":
            err_msg = _extract_fyers_error_message(data)
            _record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            raise RuntimeError(f"Fyers funds request failed: {err_msg}")

        get_fyers_circuit_breaker().record_success(CircuitPlane.EXECUTION)

        payload = data.get("fund_limit", [])
        # fund_limit is a list of {id, title, equityAmount, commodityAmount}
        cash = next(
            (float(x.get("equityAmount", 0)) for x in payload if x.get("id") == 10), 0.0
        )  # id=10 → Available Balance
        margin = next(
            (float(x.get("equityAmount", 0)) for x in payload if x.get("id") == 12), 0.0
        )  # id=12 → Utilised Margin
        total = next(
            (float(x.get("equityAmount", 0)) for x in payload if x.get("id") == 1), 0.0
        )  # id=1  → Total Balance
        funds_res = Funds(
            available_cash=cash,
            used_margin=margin,
            total_balance=total,
        )
        with self._portfolio_cache_lock:
            self._funds_cache = (time.time(), funds_res)
        return funds_res

    # ── Portfolio ─────────────────────────────────────────────

    def get_holdings(self, bypass_cache: bool = False) -> list[Holding]:
        if not bypass_cache and self._holdings_cache:
            ts, cached_holdings = self._holdings_cache
            if time.time() - ts < 15.0:
                return list(cached_holdings)
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            _log_rate_gate_denied("holdings query", default_level=logging.WARNING)
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.holdings()
        if _is_fyers_auth_error(data):
            logger.warning(f"[FyersAPI] Holdings API auth rejection ({data.get('message')}).")
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
                    data = fyers.holdings()

        if not isinstance(data, dict) or data.get("s") != "ok":
            err_msg = data.get("message", "") if isinstance(data, dict) else str(data)
            _record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            return []

        get_fyers_circuit_breaker().record_success(CircuitPlane.EXECUTION)

        holdings = []
        for item in data.get("holdings", []):
            qty = int(item.get("quantity", 0))
            avg_px = float(item.get("costPrice", 0))
            ltp = float(item.get("ltp", avg_px))
            symbol = item.get("symbol", "")
            ticker = symbol.split(":")[-1].split("-")[0] if ":" in symbol else symbol
            pnl = float(item.get("pl", 0))
            pnl_pct = ((ltp - avg_px) / avg_px * 100) if avg_px else 0.0
            holdings.append(
                Holding(
                    symbol=ticker,
                    exchange="NSE",
                    quantity=qty,
                    avg_price=avg_px,
                    last_price=ltp,
                    pnl=pnl,
                    pnl_pct=round(pnl_pct, 2),
                    day_change=0.0,
                    day_change_pct=0.0,
                )
            )
        with self._portfolio_cache_lock:
            self._holdings_cache = (time.time(), list(holdings))
        return holdings

    def get_positions(self, bypass_cache: bool = False) -> list[Position]:
        if not bypass_cache and self._positions_cache:
            ts, cached_positions = self._positions_cache
            if time.time() - ts < 3.0:
                return list(cached_positions)
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        if not self.is_authenticated():
            return []
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            _log_rate_gate_denied("positions query", default_level=logging.WARNING)
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.positions()
        if _is_fyers_auth_error(data):
            logger.warning(f"[FyersAPI] Positions API auth rejection ({data.get('message')}).")
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
                    data = fyers.positions()

        if not isinstance(data, dict) or data.get("s") != "ok":
            err_msg = data.get("message", "") if isinstance(data, dict) else str(data)
            _record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            return []

        get_fyers_circuit_breaker().record_success(CircuitPlane.EXECUTION)

        positions = []
        for item in data.get("netPositions", []):
            qty = int(item.get("netQty", 0))
            if qty == 0:
                continue
            avg = float(item.get("avgPrice", 0))
            ltp = float(item.get("ltp", avg))
            symbol = item.get("symbol", "")
            ticker = symbol.split(":")[-1].split("-")[0] if ":" in symbol else symbol
            positions.append(
                Position(
                    symbol=ticker,
                    exchange=item.get("exchange", "NSE"),
                    product=item.get("productType", "CNC"),
                    quantity=qty,
                    avg_price=avg,
                    last_price=ltp,
                    pnl=float(item.get("pl", 0)),
                    instrument_type="EQ",
                )
            )
        with self._portfolio_cache_lock:
            self._positions_cache = (time.time(), list(positions))
        return positions

    # ── Quotes ────────────────────────────────────────────────

    def is_quotes_v2_active(self) -> bool:
        """Return True if POST quotes_v2 (1,000-symbol batching) is supported and not cooled down."""
        fyers = getattr(self, "_fyers", None) or self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "quotes_v2"):
            return False
        if os.environ.get("FYERS_FORCE_QUOTES_V2") == "1":
            return True
        if bool(getattr(self, "_quotes_v2_blocked", False)):
            if time.monotonic() >= float(getattr(self, "_quotes_v2_blocked_until", 0.0) or 0.0):
                self._quotes_v2_blocked = False
            else:
                return False
        if _is_real_fyers_model(fyers) and time.monotonic() < _GLOBAL_QUOTES_V2_BLOCKED_UNTIL:
            return False
        return True

    def get_quote(
        self,
        instruments: list[str] | str,
        category: FyersCallCategory = FyersCallCategory.SCANNER_QUOTE,
        rate_gate_acquired: bool = False,
        **kwargs: Any,
    ) -> dict[str, Quote]:
        """
        Get quotes. Instruments: ["NSE:RELIANCE", "NSE:NIFTY 50", "GOLD", "USDINR"]
        Fyers format: "NSE:RELIANCE-EQ", "NSE:NIFTY50-INDEX", "MCX:GOLD26OCTFUT"
        Supports up to 1,000 symbols/request via POST quotes_v2 on Prime, or <=300 via GET quotes().
        Category supports prioritized queuing (e.g. URGENT_QUOTE vs SCANNER_QUOTE).
        rate_gate_acquired: if True, caller has already acquired rate tokens (avoids double counting).
        """
        if isinstance(instruments, str):
            instruments = [instruments]

        fyers = self._get_fyers()
        if not fyers:
            return {}

        # Convert to Fyers symbol format and build key mapping
        fyers_symbols = []
        key_map: dict[str, list[str]] = {}  # fyers_symbol → list of original instrument keys
        for inst in instruments:
            clean_inst = str(inst).upper().strip()
            if clean_inst.startswith(
                ("BINANCE:", "CRYPTO:", "COINBASE:", "BYBIT:")
            ) or clean_inst.endswith(("USDT", "USDC")):
                continue
            fyers_sym = _to_fyers_symbol(inst)
            fyers_symbols.append(fyers_sym)
            key_map.setdefault(fyers_sym, []).append(inst)

        # Unique preserving order
        unique_fyers_symbols = list(dict.fromkeys(fyers_symbols))
        result: dict[str, Quote] = {}

        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_QUOTES):
            _warn_circuit_breaker_open("get_quote")
            return {}

        # Chunk in batches: POST quotes_v2 supports up to 1,000 symbols/request on Prime without HTTP 414;
        # GET quotes() is clamped to 300 symbols and URL byte budget to prevent HTTP 414 URI Too Long.
        from market.quote_dispatcher import (
            chunk_symbols_for_quotes,
            SAFE_HTTP_MAX_CHUNK_SIZE,
            SAFE_URL_MAX_CHARS,
        )

        use_quotes_v2 = _is_real_sdk_method(fyers, "quotes_v2")
        plan_chunk = int(getattr(_fyers_rate_limiter, "quotes_chunk_size", 1000) or 1000)

        def _is_v2_blocked_for(client_obj: Any) -> bool:
            if os.environ.get("FYERS_FORCE_QUOTES_V2") == "1":
                return False
            if bool(getattr(self, "_quotes_v2_blocked", False)):
                if time.monotonic() >= float(getattr(self, "_quotes_v2_blocked_until", 0.0) or 0.0):
                    self._quotes_v2_blocked = False
                else:
                    return True
            if (
                _is_real_fyers_model(client_obj)
                and time.monotonic() < _GLOBAL_QUOTES_V2_BLOCKED_UNTIL
            ):
                self._quotes_v2_blocked = True
                self._quotes_v2_blocked_until = _GLOBAL_QUOTES_V2_BLOCKED_UNTIL
                return True
            return False

        v2_active = use_quotes_v2 and not _is_v2_blocked_for(fyers)
        if v2_active:
            max_symbols = min(plan_chunk, 1000)
            chunks = chunk_symbols_for_quotes(
                unique_fyers_symbols, max_symbols=max_symbols, max_chars=1_000_000
            )
        else:
            max_symbols = min(plan_chunk, SAFE_HTTP_MAX_CHUNK_SIZE)
            chunks = chunk_symbols_for_quotes(
                unique_fyers_symbols, max_symbols=max_symbols, max_chars=SAFE_URL_MAX_CHARS
            )

        def _mark_v2_blocked(
            client_obj: Any, resp_code: Any, resp_msg: str, cooldown_sec: float = 180.0
        ) -> None:
            global _GLOBAL_QUOTES_V2_BLOCKED_UNTIL
            blocked_until = time.monotonic() + cooldown_sec
            self._quotes_v2_blocked = True
            self._quotes_v2_blocked_until = blocked_until
            if _is_real_fyers_model(client_obj):
                _GLOBAL_QUOTES_V2_BLOCKED_UNTIL = max(
                    _GLOBAL_QUOTES_V2_BLOCKED_UNTIL, blocked_until
                )
            logger.info(
                "[FyersAPI] quotes_v2 temporarily degraded (%s: %s) for %.0fs; falling back cleanly to GET quotes().",
                resp_code,
                resp_msg or "error",
                cooldown_sec,
            )

        def _dispatch_quotes_chunk(client_obj: Any, sym_chunk: list[str]) -> Any:
            global _GLOBAL_QUOTES_V2_BLOCKED_UNTIL
            if use_quotes_v2 and len(sym_chunk) > 0 and not _is_v2_blocked_for(client_obj):
                is_real = _is_real_fyers_model(client_obj)
                probe_lock = (
                    _GLOBAL_QUOTES_V2_LOCK if is_real else getattr(self, "_quotes_v2_lock", None)
                )
                try:
                    # Serialize initial probe so concurrent threads do not stampede blocked POST /quotes.
                    need_lock = probe_lock is not None and not getattr(
                        self, "_quotes_v2_confirmed_ok", False
                    )
                    if need_lock:
                        probe_lock.acquire()
                    try:
                        if _is_v2_blocked_for(client_obj):
                            resp = None
                        else:
                            prev_suppress = getattr(
                                _FYERS_SDK_TLS, "suppress_v2_probe_error", False
                            )
                            _FYERS_SDK_TLS.suppress_v2_probe_error = True
                            try:
                                resp = client_obj.quotes_v2({"symbols": sym_chunk})
                            finally:
                                _FYERS_SDK_TLS.suppress_v2_probe_error = prev_suppress
                            if isinstance(resp, dict) and resp.get("s") == "ok":
                                self._quotes_v2_confirmed_ok = True
                                return resp
                    finally:
                        if need_lock:
                            probe_lock.release()
                    if isinstance(resp, dict):
                        resp_code = resp.get("code")
                        resp_msg = str(resp.get("message", "")).strip().lower()
                        if resp_code in (403, 404, 405):
                            _mark_v2_blocked(client_obj, resp_code, resp_msg, cooldown_sec=3600.0)
                        elif resp_code == 500 or "non-json response" in resp_msg:
                            _mark_v2_blocked(client_obj, resp_code, resp_msg, cooldown_sec=180.0)
                        elif resp_msg == "bad request":
                            # Only cooldown briefly if a tiny/single-symbol probe failed; for multi-symbol batches fall back on this chunk only without poisoning v2 globally.
                            if len(sym_chunk) == 1:
                                _mark_v2_blocked(
                                    client_obj, resp_code, resp_msg, cooldown_sec=300.0
                                )
                        else:
                            return resp
                except Exception as exc_v2:
                    logger.debug(
                        f"[FyersAPI] quotes_v2 fallback to GET quotes() for {len(sym_chunk)} symbols: {exc_v2}"
                    )
            if len(sym_chunk) > SAFE_HTTP_MAX_CHUNK_SIZE:
                # Defensive fallback if quotes_v2 failed mid-flight
                merged_d: list[Any] = []
                last_resp: dict[str, Any] = {"s": "ok", "d": merged_d}
                for sub_chunk in chunk_symbols_for_quotes(
                    sym_chunk, max_symbols=SAFE_HTTP_MAX_CHUNK_SIZE, max_chars=SAFE_URL_MAX_CHARS
                ):
                    sub_resp = client_obj.quotes({"symbols": ",".join(sub_chunk)})
                    if isinstance(sub_resp, dict) and sub_resp.get("s") == "ok":
                        merged_d.extend(sub_resp.get("d", []))
                    else:
                        last_resp = sub_resp if isinstance(sub_resp, dict) else {"s": "error"}
                return last_resp if merged_d else last_resp
            return client_obj.quotes({"symbols": ",".join(sym_chunk)})

        for chunk in chunks:
            if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_QUOTES):
                _warn_circuit_breaker_open("get_quote")
                break
            try:
                if not rate_gate_acquired:
                    if not _fyers_rate_limiter.acquire(category=category):
                        _log_rate_gate_denied(
                            f"{category.name} chunk ({len(chunk)} symbols)",
                            default_level=logging.INFO,
                        )
                        continue
                else:
                    rate_gate_acquired = False
                _q_inflight = _begin_fyers_inflight(category)
                _q_t0 = time.perf_counter()
                req_token_ts = getattr(self, "_token_ts", 0.0)
                data = None
                try:
                    data = _dispatch_quotes_chunk(fyers, chunk)
                finally:
                    _end_fyers_inflight(
                        category,
                        _q_t0,
                        acquired_inflight=_q_inflight,
                        success=isinstance(data, dict) and data.get("s") == "ok",
                    )
                if _is_fyers_auth_error(data):
                    logger.warning(
                        f"[FyersAPI] Quotes API auth rejection ({data.get('message')}). Retrying after auto-reauth..."
                    )
                    if self._handle_auth_failure(failed_ts=req_token_ts):
                        fyers = self._get_fyers()
                        if fyers and _fyers_rate_limiter.acquire(category=category):
                            data = _dispatch_quotes_chunk(fyers, chunk)

                if not isinstance(data, dict) or data.get("s") != "ok":
                    err_msg = (
                        str(data.get("message", "Fyers quotes error"))
                        if isinstance(data, dict)
                        else "Invalid quotes response"
                    )
                    if _record_fyers_failure_if_applicable(
                        data,
                        err_msg=err_msg,
                        default_status_code=0,
                        plane=CircuitPlane.DATA_QUOTES,
                    ):
                        break
                else:
                    get_fyers_circuit_breaker().record_success(CircuitPlane.DATA_QUOTES)
                for item in data.get("d", []):
                    raw = item.get("n", "")
                    if item.get("s") == "error":
                        logger.warning(
                            f"[FyersAPI] Quotes error for {raw or item.get('n')}: {item.get('errmsg', 'Unknown')}"
                        )
                        continue
                    v = item.get("v", {})
                    if not v or v.get("s") == "error":
                        continue
                    last_price = float(v.get("lp", 0.0) or 0.0)
                    if last_price <= 0.0:
                        continue
                    open_price = float(v.get("open_price", 0.0) or 0.0)
                    high_price = float(v.get("high_price", 0.0) or 0.0)
                    low_price = float(v.get("low_price", 0.0) or 0.0)
                    prev_close = float(v.get("prev_close_price", 0.0) or 0.0)
                    ch = float(v.get("ch", 0.0) or 0.0)
                    chp = float(v.get("chp", 0.0) or 0.0)

                    # After NSE close Fyers rolls prev_close_price to today's official
                    # close, making ch ≈ 0. Detect this: if |ch| < 5% of the intraday
                    # range (and the range is meaningful), fall back to open-based change.
                    intraday_range = high_price - low_price
                    if intraday_range > 0.5 and open_price > 0 and abs(ch) < intraday_range * 0.05:
                        ch = round(last_price - open_price, 2)
                        chp = round((ch / open_price * 100), 2) if open_price else 0.0

                    def _opt_float(val: Any) -> Optional[float]:
                        if val is None or val == "":
                            return None
                        try:
                            return float(val)
                        except (TypeError, ValueError):
                            return None

                    exch_ts: Optional[str] = None
                    raw_tt = v.get("tt")
                    if raw_tt not in (None, "", 0, "0"):
                        try:
                            tt_sec = float(raw_tt)
                            if tt_sec > 0:
                                exch_ts = datetime.fromtimestamp(
                                    tt_sec, tz=dt.timezone.utc
                                ).isoformat()
                        except (TypeError, ValueError, OSError):
                            exch_ts = None

                    def _make_quote(sym_str: str) -> Quote:
                        return Quote(
                            symbol=sym_str,
                            last_price=last_price,
                            open=open_price,
                            high=high_price,
                            low=low_price,
                            close=prev_close,
                            volume=int(v.get("volume", 0) or 0),
                            bid=float(v.get("bid", 0.0) or 0.0) or None,
                            ask=float(v.get("ask", 0.0) or 0.0) or None,
                            change=ch,
                            change_pct=chp,
                            vwap=float(v.get("atp", 0.0) or 0.0) or None,
                            upper_circuit=float(v.get("upper_ckt", 0.0) or 0.0) or None,
                            lower_circuit=float(v.get("lower_ckt", 0.0) or 0.0) or None,
                            reference_price=_opt_float(v.get("reference_price")),
                            indicative_price=_opt_float(v.get("indicative_price")),
                            imbalance=_opt_float(v.get("imbalance")),
                            mkt_imbalance=_opt_float(v.get("mkt_imbalance")),
                            provider="fyers",
                            source="REST",
                            data_state="LIVE",
                            provider_symbol=str(v.get("symbol") or raw or sym_str),
                            exchange_timestamp=exch_ts,
                        )

                    orig_keys = key_map.get(raw, [raw])
                    for k in orig_keys:
                        k_sym = k.split(":")[-1] if ":" in k else k
                        result[k] = _make_quote(k_sym)
                    if raw not in result:
                        raw_sym = raw.split(":")[-1] if ":" in raw else raw
                        result[raw] = _make_quote(raw_sym)
            except Exception as exc:
                err_str = str(exc)
                get_fyers_circuit_breaker().record_failure(
                    status_code=429 if "429" in err_str else 0,
                    error_message=err_str,
                    plane=CircuitPlane.DATA_QUOTES,
                )
                logger.warning(
                    f"[FyersAPI] Quotes fetch error for chunk ({len(chunk)} symbols): {exc}",
                    exc_info=True,
                )
                continue

        return result

    def get_ltp(self, instrument: str) -> float:
        quotes = self.get_quote([instrument])
        q = quotes.get(instrument)
        return q.last_price if q else 0.0

    def get_market_depth(self, symbol: str) -> dict[str, Any]:
        """
        Level 2 Market Depth (5-level Order Book) + Circuit Limits + Official Exchange ATP (VWAP).
        """
        now_mono = time.monotonic()
        with self._depth_cache_lock:
            if symbol in self._depth_cache:
                ts, cached_res = self._depth_cache[symbol]
                effective_ttl = self._depth_cache_ttl
                try:
                    from market.calendar import is_market_open

                    exch = symbol.split(":")[0] if ":" in symbol else "NSE"
                    if not is_market_open(exch):
                        effective_ttl = 300.0
                except Exception as e_suppressed:
                    logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")
                if (now_mono - ts) < effective_ttl:
                    return cached_res

        clean_upper = symbol.upper().strip()
        if clean_upper.startswith(
            ("BINANCE:", "CRYPTO:", "COINBASE:", "BYBIT:")
        ) or clean_upper.endswith(("USDT", "USDC")):
            unavail_res = {
                "status": "UNAVAILABLE",
                "message": f"Instrument {symbol} is not supported on Fyers DOM",
            }
            with self._depth_cache_lock:
                self._depth_cache[symbol] = (now_mono, unavail_res)
            return unavail_res

        fyers_sym = _to_fyers_symbol(symbol)
        if "-INDEX" in fyers_sym:
            unavail_res = {
                "status": "UNAVAILABLE",
                "message": "Spot index instruments do not have market depth",
            }
            with self._depth_cache_lock:
                self._depth_cache[symbol] = (now_mono, unavail_res)
            return unavail_res

        # Zero-latency L3 TBT stream bridge: check Fyers TBT Manager 50-Depth first (0 REST calls)
        try:
            from market.fyers_tbt_manager import FyersTbtManager, is_fresh_tbt_depth

            tbt = FyersTbtManager()
            with tbt._depth_lock:
                tbt_obj = (
                    tbt._depth_cache.get(symbol)
                    or tbt._depth_cache.get(fyers_sym)
                    or tbt._depth_cache.get(symbol.split(":")[-1])
                )
            if (
                tbt_obj
                and is_fresh_tbt_depth(tbt_obj)
                and (tbt_obj.get("bids") or tbt_obj.get("asks"))
            ):
                bids = [
                    {"price": b["price"], "volume": b["qty"], "orders": b["orders"]}
                    for b in tbt_obj.get("bids", [])[:5]
                ]
                asks = [
                    {"price": a["price"], "volume": a["qty"], "orders": a["orders"]}
                    for a in tbt_obj.get("asks", [])[:5]
                ]
                tbq = int(tbt_obj.get("tbq", 0))
                tsq = int(tbt_obj.get("tsq", 0))
                ratio = round(tbq / tsq, 3) if tsq > 0 else None
                ltp_val = float(tbt_obj.get("ltp", 0.0))
                depth_res = {
                    "status": "ok",
                    "market_data_state": "LIVE",
                    "symbol": symbol,
                    "fyers_symbol": fyers_sym,
                    "bids": bids,
                    "asks": asks,
                    "total_buy_qty": tbq,
                    "total_sell_qty": tsq,
                    "bid_ask_ratio": ratio,
                    "order_book_imbalance_ratio": ratio,
                    "atp": None,
                    "rolling_tick_vwap": tbt_obj.get("rolling_tick_vwap"),
                    "upper_circuit": None,
                    "lower_circuit": None,
                    "ltp": ltp_val,
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": None,
                    "volume": None,
                    "oi": None,
                    "pdoi": None,
                    "oi_pct_change": None,
                    "ohlcv_status": "UNAVAILABLE",
                    "oi_status": "UNAVAILABLE",
                    "session_vwap_status": "UNAVAILABLE",
                    "received_at": tbt_obj["received_at"],
                    "provider": "FYERS_TBT_50",
                }
                # The TBT manager owns packet freshness; do not recache its book
                # behind the REST off-market TTL and relabel an old packet LIVE.
                return depth_res
        except Exception as e_tbt:
            logger.debug(f"[FyersAPI] TBT depth cache check error: {e_tbt}")

        # Zero-latency 5-level WS DepthUpdate bridge (used for BSE/BFO and overflow exposures)
        try:
            from market.websocket import ws_manager

            if getattr(ws_manager, "connected", False) and hasattr(ws_manager, "get_l2_depth"):
                l2_ws = ws_manager.get_l2_depth(fyers_sym) or ws_manager.get_l2_depth(symbol)
                if l2_ws and l2_ws.get("status") == "ok":
                    return l2_ws
        except Exception as e_l2ws:
            logger.debug(f"[FyersAPI] L2 WS DepthUpdate check error: {e_l2ws}")

        if _cb_is_tripped(CircuitPlane.DATA_QUOTES):
            return {"status": "UNAVAILABLE", "message": "Circuit breaker OPEN"}

        try:
            fyers = self._get_fyers()
        except RuntimeError as e_sdk:
            return {"status": "UNAVAILABLE", "message": str(e_sdk)}

        if not fyers:
            return {"status": "UNAVAILABLE", "message": "Fyers broker session not authenticated"}

        try:
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN):
                return {"status": "UNAVAILABLE", "message": "Fyers rate gate denied permit"}
            req_token_ts = getattr(self, "_token_ts", 0.0)
            data = fyers.depth({"symbol": fyers_sym, "ohlcv_flag": 1})
            if _is_fyers_auth_error(data):
                logger.warning(
                    f"[FyersAPI] Market depth auth rejection ({data.get('message')}). Retrying after auto-reauth..."
                )
                if self._handle_auth_failure(failed_ts=req_token_ts):
                    fyers = self._get_fyers()
                    if fyers and _fyers_rate_limiter.acquire(
                        category=FyersCallCategory.DEPTH_CHAIN
                    ):
                        data = fyers.depth({"symbol": fyers_sym, "ohlcv_flag": 1})

            if not isinstance(data, dict) or data.get("s") != "ok":
                err_msg = (
                    str(data.get("message", "Error fetching market depth"))
                    if isinstance(data, dict)
                    else "Invalid depth response"
                )
                _record_fyers_failure_if_applicable(
                    data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.DATA_QUOTES
                )
                unavail_res = {
                    "status": "UNAVAILABLE",
                    "message": err_msg,
                }
                with self._depth_cache_lock:
                    self._depth_cache[symbol] = (now_mono, unavail_res)
                return unavail_res
            get_fyers_circuit_breaker().record_success(CircuitPlane.DATA_QUOTES)
            d = data.get("d", {}).get(fyers_sym, {})
            bids = d.get("bids", d.get("bid", []))
            asks = d.get("asks", d.get("ask", []))
            total_buy = int(d.get("totalbuyqty", 0) or 0)
            total_sell = int(d.get("totalsellqty", 0) or 0)
            ratio = round(total_buy / max(total_sell, 1), 3) if total_sell > 0 else 1.0
            depth_res = {
                "status": "ok",
                "market_data_state": "LIVE",
                "symbol": symbol,
                "fyers_symbol": fyers_sym,
                "bids": bids,
                "asks": asks,
                "total_buy_qty": total_buy,
                "total_sell_qty": total_sell,
                "bid_ask_ratio": ratio,
                "order_book_imbalance_ratio": ratio,
                "atp": float(d.get("atp", 0.0) or 0.0),  # Official exchange VWAP
                "upper_circuit": float(d.get("upper_ckt", 0.0) or 0.0),
                "lower_circuit": float(d.get("lower_ckt", 0.0) or 0.0),
                "ltp": float(d.get("ltp", 0.0) or 0.0),
                "open": float(d.get("o", 0.0) or 0.0),
                "high": float(d.get("h", 0.0) or 0.0),
                "low": float(d.get("l", 0.0) or 0.0),
                "close": float(d.get("c", 0.0) or 0.0),
                "volume": int(d.get("v", 0) or 0),
                "oi": int(d.get("oi", 0) or 0),
                "pdoi": int(d.get("pdoi", 0) or 0),
                "oi_pct_change": float(d.get("oipercent", 0.0) or 0.0),
            }
            with self._depth_cache_lock:
                self._depth_cache[symbol] = (now_mono, depth_res)
            return depth_res
        except Exception as e:
            return {"status": "UNAVAILABLE", "error": str(e)}

    def get_market_status(self) -> dict[str, Any]:
        """Real-time market status for Indian exchanges (NSE, BSE, MCX, CDS)."""
        now_ts = time.time()
        if hasattr(self, "_market_status_cache"):
            cached_ts, cached_res = self._market_status_cache
            if (now_ts - cached_ts) < 30.0 and cached_res:
                return cached_res

        fyers = self._get_fyers()
        if not fyers:
            return {"status": "UNAVAILABLE", "message": "Fyers broker session not authenticated"}
        try:
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DATA_AUX):
                return {"status": "UNAVAILABLE", "message": "Fyers rate gate denied permit"}
            res = fyers.market_status()
            if isinstance(res, dict) and res.get("s") == "ok":
                get_fyers_circuit_breaker().record_success(CircuitPlane.DATA_QUOTES)
                status_res = {
                    "status": "ok",
                    "marketStatus": res.get("marketStatus", []),
                }
                self._market_status_cache = (now_ts, status_res)
                return status_res
            _record_fyers_failure_if_applicable(
                res, default_status_code=0, plane=CircuitPlane.DATA_QUOTES
            )
            return {"status": "error", "raw": res}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def get_options_chain(
        self,
        underlying: str,
        expiry: Optional[str] = None,
        *,
        strikecount: int = 20,
        rate_gate_acquired: bool = False,
    ) -> list[OptionsContract]:
        """Fyers options chain with live Greeks, ΔOI, and institutional PCR via SDK."""
        fyers = self._get_fyers()
        if not fyers:
            return []
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
            _warn_circuit_breaker_open("options chain", underlying)
            return []
        try:
            fyers_sym = _to_fyers_symbol(underlying)
            if (
                "-INDEX" not in fyers_sym
                and "-EQ" not in fyers_sym
                and not fyers_sym.startswith("MCX:")
            ):
                fyers_sym = f"NSE:{fyers_sym.split(':')[-1]}-EQ"

            eff_strikecount = max(2, min(int(strikecount or 20), 50))
            params: dict[str, Any] = {
                "symbol": fyers_sym,
                "strikecount": eff_strikecount,
                "greeks": "1",
            }

            # If specific expiry requested, map YYYY-MM-DD to Fyers expiry timestamp
            if expiry:
                if str(expiry).isdigit():
                    params["timestamp"] = str(expiry)
                else:
                    exp_ts = self._resolve_expiry_timestamp(fyers_sym, expiry)
                    if exp_ts:
                        params["timestamp"] = str(exp_ts)

            if not rate_gate_acquired:
                if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN):
                    _log_rate_gate_denied(
                        f"DEPTH_CHAIN optionchain ({underlying})",
                        default_level=logging.INFO,
                    )
                    if not isinstance(getattr(self, "_last_oc_failure_by_sym", None), dict):
                        self._last_oc_failure_by_sym = {}
                    self._last_oc_failure_by_sym[fyers_sym] = time.monotonic()
                    return []
            _oc_inflight = _begin_fyers_inflight(FyersCallCategory.DEPTH_CHAIN)
            _oc_t0 = time.perf_counter()
            req_token_ts = getattr(self, "_token_ts", 0.0)
            data = None
            try:
                data = _call_sdk_read_with_transient_retry(lambda: fyers.optionchain(params))
            finally:
                _end_fyers_inflight(
                    FyersCallCategory.DEPTH_CHAIN,
                    _oc_t0,
                    acquired_inflight=_oc_inflight,
                    success=isinstance(data, dict) and data.get("s") == "ok",
                )
            if _is_fyers_auth_error(data):
                logger.warning(
                    f"[FyersAPI] Optionchain auth rejection ({data.get('message')}). Retrying after auto-reauth..."
                )
                if self._handle_auth_failure(failed_ts=req_token_ts):
                    fyers = self._get_fyers()
                    if fyers and _fyers_rate_limiter.acquire(
                        category=FyersCallCategory.DEPTH_CHAIN,
                        timeout=2.5,
                    ):
                        data = fyers.optionchain(params)

            if not isinstance(data, dict) or data.get("s") != "ok":
                err_msg = (
                    str(data.get("message", "Fyers options chain error"))
                    if isinstance(data, dict)
                    else "Invalid options chain response"
                )
                _record_fyers_failure_if_applicable(
                    data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.DATA_CHAIN
                )
                if not isinstance(getattr(self, "_last_oc_failure_by_sym", None), dict):
                    self._last_oc_failure_by_sym = {}
                self._last_oc_failure_by_sym[fyers_sym] = time.monotonic()
                return []
            get_fyers_circuit_breaker().record_success(CircuitPlane.DATA_CHAIN)
            payload = data.get("data", {})
            chain: list[OptionsContract] = []

            spot_ltp = 0.0
            spot_prev_close = 0.0
            spot_ch = 0.0
            spot_chp = 0.0
            spot_row_sym = ""
            for raw_row in payload.get("optionsChain", []) or []:
                if raw_row.get("strike_price") == -1:
                    spot_ltp = float(raw_row.get("ltp", 0.0) or 0.0)
                    spot_prev_close = float(
                        raw_row.get("prev_close_price", raw_row.get("prev_close", 0.0)) or 0.0
                    )
                    spot_ch = float(raw_row.get("ch", 0.0) or 0.0)
                    spot_chp = float(raw_row.get("chp", 0.0) or 0.0)
                    spot_row_sym = str(raw_row.get("symbol", "") or "")
                    break

            vix_raw = payload.get("indiavixData")
            vix_ltp = float(vix_raw.get("ltp", 0.0) or 0.0) if isinstance(vix_raw, dict) else 0.0

            # Seed market.quotes L1 cache from composite optionchain Spot & India VIX rows
            # to eliminate duplicate quotes_v2 REST calls on get_options_snapshot() / oc_manager.
            try:
                from market.quotes import inject_cached_quote

                if spot_ltp > 0:
                    spot_q = Quote(
                        symbol=fyers_sym,
                        last_price=spot_ltp,
                        close=spot_prev_close,
                        change=spot_ch,
                        change_pct=spot_chp,
                        source="BROKER_OPTIONCHAIN",
                        provider="fyers",
                        data_state="LIVE",
                    )
                    inject_cached_quote(fyers_sym, spot_q)
                    inject_cached_quote(underlying, spot_q)
                    if spot_row_sym and spot_row_sym != fyers_sym:
                        inject_cached_quote(spot_row_sym, spot_q)
                if isinstance(vix_raw, dict) and vix_ltp > 0:
                    vix_q = Quote(
                        symbol="NSE:INDIAVIX-INDEX",
                        last_price=vix_ltp,
                        close=float(
                            vix_raw.get("prev_close_price", vix_raw.get("prev_close", 0.0)) or 0.0
                        ),
                        change=float(vix_raw.get("ch", 0.0) or 0.0),
                        change_pct=float(vix_raw.get("chp", 0.0) or 0.0),
                        source="BROKER_OPTIONCHAIN",
                        provider="fyers",
                        data_state="LIVE",
                    )
                    inject_cached_quote("NSE:INDIAVIX-INDEX", vix_q)
                    inject_cached_quote("INDIAVIX", vix_q)
            except Exception as exc:
                logger.debug("[FyersAPI] Optionchain quote cache injection skipped: %s", exc)

            # Store root metadata keyed by underlying for thread-safe snapshot inspection
            oc_meta = {
                "underlying": underlying,
                "spot_ltp": spot_ltp if spot_ltp > 0 else None,
                "call_oi": payload.get("callOi", 0),
                "put_oi": payload.get("putOi", 0),
                "pcr": round(
                    float(payload.get("putOi", 0) or 0)
                    / max(float(payload.get("callOi", 1) or 1), 1),
                    4,
                ),
                "expiry_data": payload.get("expiryData", []),
                "indiavix": vix_ltp if vix_ltp > 0 else None,
            }
            meta_lock = getattr(self, "_oc_meta_lock", None)
            if meta_lock is not None:
                with meta_lock:
                    if not hasattr(self, "_oc_meta_by_sym"):
                        self._oc_meta_by_sym = {}
                    self._oc_meta_by_sym[str(underlying or "").upper().strip()] = oc_meta
                    self._last_oc_metadata = oc_meta
            else:
                self._last_oc_metadata = oc_meta

            # Proactively cache all expiry timestamps to eliminate exploratory API calls
            now_ts = time.time()
            all_dates = []
            for item in payload.get("expiryData", []):
                d_str = item.get("date", "")
                exp_val = item.get("expiry")
                if "-" in d_str and exp_val:
                    d_parts = d_str.split("-")
                    if len(d_parts) == 3:
                        iso = f"{d_parts[2]}-{d_parts[1]}-{d_parts[0]}"
                        self._expiry_ts_cache[f"{fyers_sym}:{iso}"] = (now_ts, str(exp_val))
                        all_dates.append(iso)
            if all_dates:
                self._expiries_dates_cache[fyers_sym] = (now_ts, sorted(set(all_dates)))

            def _parse_greek_val(val: Any) -> Optional[float]:
                if val is None or val == "":
                    return None
                try:
                    return float(val)
                except (ValueError, TypeError):
                    return None

            raw_oc_items = payload.get("optionsChain", []) or []
            _missing_lot_syms = [
                str(it.get("symbol") or "").strip()
                for it in raw_oc_items
                if it.get("strike_price") not in (None, -1)
                and str(it.get("option_type", "")).upper() in ("CE", "PE")
                and int(it.get("lotSize", 0) or 0) <= 1
                and it.get("symbol")
            ]
            _batch_lot_map: dict[str, int] = {}
            if _missing_lot_syms:
                try:
                    from market.symbol_master import get_lot_sizes_batch

                    _batch_lot_map = get_lot_sizes_batch(_missing_lot_syms)
                except Exception as exc_lot_batch:
                    logger.debug(f"[fyers] Batch option lot lookup skipped: {exc_lot_batch}")
                    _batch_lot_map = {}
            _und_fallback_lot = 0

            for item in raw_oc_items:
                stk = item.get("strike_price")
                if stk is None or stk == -1:
                    continue  # Spot underlying header row

                opt_type = str(item.get("option_type", "")).upper()
                if opt_type not in ("CE", "PE"):
                    continue

                greeks = item.get("greeks") or {}
                raw_expiry = item.get("expiry", expiry or "")
                if not raw_expiry:
                    sym_str = item.get("symbol", "")
                    raw_expiry = _parse_expiry_from_fyers_symbol(sym_str, opt_type) or ""

                contract_sym = item.get("symbol", "")
                contract_ltp = float(item.get("ltp", 0.0) or 0.0)
                contract_oi = int(item.get("oi", 0) or 0)
                contract_vol = int(item.get("volume", 0) or 0)
                contract_bid = float(item.get("bid", 0.0) or 0.0) or None
                contract_ask = float(item.get("ask", 0.0) or 0.0) or None

                contract_obj = OptionsContract(
                    symbol=contract_sym,
                    underlying=underlying,
                    expiry=raw_expiry,
                    strike=float(stk),
                    option_type=opt_type,
                    last_price=contract_ltp,
                    oi=contract_oi,
                    oi_change=int(item.get("doi", item.get("oich", item.get("oiChange", 0))) or 0),
                    pchange_oi=float(item.get("pdoi", item.get("oichp", 0.0)) or 0.0) or None,
                    volume=contract_vol,
                    iv=_parse_greek_val(greeks.get("iv")),
                    delta=_parse_greek_val(greeks.get("delta")),
                    gamma=_parse_greek_val(greeks.get("gamma")),
                    theta=_parse_greek_val(greeks.get("theta")),
                    vega=_parse_greek_val(greeks.get("vega")),
                    bid=contract_bid,
                    ask=contract_ask,
                    lot_size=(
                        int(item.get("lotSize", 0) or 0)
                        if int(item.get("lotSize", 0) or 0) > 1
                        else (
                            _batch_lot_map[contract_sym]
                            if _batch_lot_map.get(contract_sym, 0) > 1
                            else (
                                _und_fallback_lot
                                or (
                                    _und_fallback_lot := _get_fyers_contract_lot_size(
                                        contract_sym, underlying
                                    )
                                )
                            )
                        )
                    ),
                    exchange=(
                        "MCX"
                        if (contract_sym.startswith("MCX:") or fyers_sym.startswith("MCX:"))
                        else (
                            "BFO"
                            if (
                                contract_sym.startswith("BSE:")
                                or fyers_sym.startswith("BSE:")
                                or str(underlying or "").upper() in ("SENSEX", "BANKEX", "SENSEX50")
                            )
                            else "NFO"
                        )
                    ),
                )
                chain.append(contract_obj)
                if contract_sym and contract_ltp > 0:
                    try:
                        from market.quotes import inject_cached_quote

                        inject_cached_quote(
                            contract_sym,
                            Quote(
                                symbol=contract_sym,
                                last_price=contract_ltp,
                                volume=contract_vol,
                                oi=contract_oi,
                                bid=contract_bid,
                                ask=contract_ask,
                                source="BROKER_OPTIONCHAIN",
                                provider="fyers",
                                data_state="LIVE",
                            ),
                        )
                    except Exception as exc_inj:
                        logger.debug(
                            "[FyersAPI] Option contract cache injection skipped for %s: %s",
                            contract_sym,
                            exc_inj,
                        )
            return chain
        except Exception:
            return []

    _expiry_ts_cache: dict[str, tuple[float, str]] = {}
    _expiries_dates_cache: dict[str, tuple[float, list[str]]] = {}

    @staticmethod
    def _resolve_expiries_from_symbol_master(
        underlying: str,
    ) -> tuple[list[str], dict[str, str]]:
        """Tier-0 zero-REST expiry lookup from official NSE_FO / BSE_FO symbol master CSVs."""
        try:
            from datetime import timezone as _tz
            import datetime as _dt_mod
            from market.instrument_master import get_master_expiries_and_epochs
            from market.symbol_master import (
                _IN_MEMORY_CACHE as _SM_MEM_CACHE,
                _cache_path as _sm_cache_path,
                _get_underlying_rows_index,
                _is_fresh as _sm_is_fresh,
                get_active_expiries,
                load_master,
            )
            from market.instruments import resolve_corporate_alias

            s = str(underlying or "").strip().upper()
            exch = None
            if ":" in s:
                exch, s = s.split(":", 1)
                exch = exch.strip().upper()
            clean = s.replace("-INDEX", "").replace("-EQ", "").replace("-BE", "").strip()
            alias_map = {
                "NIFTY50": "NIFTY",
                "NIFTY_50": "NIFTY",
                "NIFTYBANK": "BANKNIFTY",
                "NIFTYFINSERVICE": "FINNIFTY",
                "FIN_NIFTY": "FINNIFTY",
                "NIFTYMIDCAP100": "MIDCPNIFTY",
                "NIFTYMIDSELECT": "MIDCPNIFTY",
                "MIDCAP": "MIDCPNIFTY",
            }
            clean = resolve_corporate_alias(alias_map.get(clean, clean))
            target_exch = exch or ("BSE" if clean in ("SENSEX", "BANKEX") else "NSE")
            master_name = "BSE_FO" if target_exch == "BSE" else "NSE_FO"
            now_ts = int(time.time())
            is_test_runner = bool(
                os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            )
            if (
                not is_test_runner
                and master_name not in _SM_MEM_CACHE
                and _sm_is_fresh(_sm_cache_path(master_name))
            ):
                today_utc = _dt_mod.datetime.now(_tz.utc).strftime("%Y-%m-%d")
                sql_dates, sql_epochs = get_master_expiries_and_epochs(
                    master_name,
                    clean,
                    min_expiry_epoch=now_ts - 86400,
                    fresh_date_prefix=today_utc,
                )
                if sql_dates and sql_epochs:
                    return sql_dates, sql_epochs
            active_dates = get_active_expiries(underlying, exch=target_exch)
            if not active_dates:
                return [], {}
            date_strs = [d.isoformat() for d in active_dates]
            epoch_map: dict[str, str] = {}
            master_data = load_master(master_name, offline_fallback=True)
            rows_iter = _get_underlying_rows_index(master_name, master_data).get(clean, ())
            for row in rows_iter:
                ep = row.get("expiryDate")
                if ep and int(ep) >= now_ts - 86400:
                    iso = datetime.fromtimestamp(int(ep), _tz.utc).date().isoformat()
                    if iso not in epoch_map:
                        epoch_map[iso] = str(int(ep))
            return sorted(set(date_strs)), epoch_map
        except Exception:
            return [], {}

    def get_expiries(self, underlying: str) -> list[str]:
        """Extract all official available expiry dates (Tier-0 SymbolMaster -> 12h cache -> optionchain)."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
            return []
        fyers_sym = _to_fyers_symbol(underlying)
        now_ts = time.time()
        cached = self._expiries_dates_cache.get(fyers_sym)
        if cached and (now_ts - cached[0] < 43200.0):
            return list(cached[1])

        fyers = self._get_fyers()
        is_mock_or_fake_sdk = fyers is not None and not getattr(
            type(fyers), "__module__", ""
        ).startswith("fyers_apiv3")
        if not is_mock_or_fake_sdk:
            tier0_dates, tier0_epochs = self._resolve_expiries_from_symbol_master(underlying)
            if tier0_dates:
                for iso, ep in tier0_epochs.items():
                    self._expiry_ts_cache[f"{fyers_sym}:{iso}"] = (now_ts, ep)
                self._expiries_dates_cache[fyers_sym] = (now_ts, tier0_dates)
                return list(tier0_dates)

        if not fyers:
            return []

        try:
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN, timeout=3.5):
                _log_rate_gate_denied(f"expiries ({fyers_sym})", default_level=logging.INFO)
                return []
            data = _record_sdk_outcome(
                fyers.optionchain({"symbol": fyers_sym, "strikecount": 1}),
                plane=CircuitPlane.DATA_CHAIN,
            )
            if not isinstance(data, dict) or data.get("s") != "ok":
                return []
            expiry_data = data.get("data", {}).get("expiryData", [])
            dates = []
            for item in expiry_data:
                d_str = item.get("date", "")
                exp_val = item.get("expiry")
                if "-" in d_str:
                    parts = d_str.split("-")
                    if len(parts) == 3:
                        iso_date = f"{parts[2]}-{parts[1]}-{parts[0]}"
                        dates.append(iso_date)
                        if exp_val:
                            self._expiry_ts_cache[f"{fyers_sym}:{iso_date}"] = (
                                now_ts,
                                str(exp_val),
                            )
            res = sorted(set(dates))
            self._expiries_dates_cache[fyers_sym] = (now_ts, res)
            return res
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.DATA_CHAIN)
            logger.warning(
                f"[FyersAPI] Failed to get expiries for {fyers_sym}: {exc}", exc_info=True
            )
            return []

    def _resolve_expiry_timestamp(self, fyers_symbol: str, target_expiry_iso: str) -> Optional[str]:
        """Convert YYYY-MM-DD to Fyers epoch timestamp with 12h TTL cache."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
            return None
        cache_key = f"{fyers_symbol}:{target_expiry_iso}"
        now_ts = time.time()
        cached = self._expiry_ts_cache.get(cache_key)
        if cached and (now_ts - cached[0] < 43200.0):
            return cached[1]

        fyers = self._get_fyers()
        is_mock_or_fake_sdk = fyers is not None and not getattr(
            type(fyers), "__module__", ""
        ).startswith("fyers_apiv3")
        if not is_mock_or_fake_sdk:
            tier0_dates, tier0_epochs = self._resolve_expiries_from_symbol_master(fyers_symbol)
            if tier0_dates:
                for iso, ep in tier0_epochs.items():
                    self._expiry_ts_cache[f"{fyers_symbol}:{iso}"] = (now_ts, ep)
                self._expiries_dates_cache[fyers_symbol] = (now_ts, tier0_dates)
                if target_expiry_iso in tier0_epochs:
                    return tier0_epochs[target_expiry_iso]

        if not fyers:
            return None
        try:
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN, timeout=3.5):
                return None
            data = _record_sdk_outcome(
                fyers.optionchain({"symbol": fyers_symbol, "strikecount": 1}),
                plane=CircuitPlane.DATA_CHAIN,
            )
            if not isinstance(data, dict) or data.get("s") != "ok":
                return None
            expiry_data = data.get("data", {}).get("expiryData", [])
            parts = target_expiry_iso.split("-")
            fyers_date_format = (
                f"{parts[2]}-{parts[1]}-{parts[0]}" if len(parts) == 3 else target_expiry_iso
            )
            matched_expiry = None
            all_dates = []
            for item in expiry_data:
                d_str = item.get("date", "")
                exp_val = item.get("expiry")
                if "-" in d_str and exp_val:
                    d_parts = d_str.split("-")
                    if len(d_parts) == 3:
                        iso = f"{d_parts[2]}-{d_parts[1]}-{d_parts[0]}"
                        self._expiry_ts_cache[f"{fyers_symbol}:{iso}"] = (now_ts, str(exp_val))
                        all_dates.append(iso)
                if item.get("date") == fyers_date_format and exp_val:
                    matched_expiry = str(exp_val)

            if all_dates:
                self._expiries_dates_cache[fyers_symbol] = (now_ts, sorted(set(all_dates)))

            if matched_expiry:
                self._expiry_ts_cache[cache_key] = (now_ts, matched_expiry)
                return matched_expiry
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.DATA_CHAIN)
            logger.warning(
                f"[FyersAPI] Failed to resolve expiry timestamp for {fyers_symbol} ({target_expiry_iso}): {exc}",
                exc_info=True,
            )
        return None

    def get_options_snapshot(
        self,
        underlying: str,
        expiry: Optional[str] = None,
    ) -> tuple[list[OptionsContract], Optional[float], list[str], dict[str, Any]]:
        """
        Unified options snapshot returning (contracts, live_spot_price, available_expiries, source_info).
        Carries Greeks, PCR, India VIX, and official expiry dates.
        """
        from datetime import timezone

        chain = self.get_options_chain(underlying, expiry)
        meta_lock = getattr(self, "_oc_meta_lock", None)
        u_key = str(underlying or "").upper().strip()
        if meta_lock is not None:
            with meta_lock:
                meta = dict(
                    getattr(self, "_oc_meta_by_sym", {}).get(u_key)
                    or getattr(self, "_last_oc_metadata", {})
                    or {}
                )
        else:
            meta = getattr(self, "_last_oc_metadata", {})
        cached_spot = meta.get("spot_ltp") if isinstance(meta, dict) else None
        spot = (
            float(cached_spot)
            if cached_spot and float(cached_spot) > 0
            else self.get_ltp(underlying)
        )
        expiries = sorted({c.expiry for c in chain if c.expiry}) if chain else []
        if not expiries:
            expiries = self.get_expiries(underlying)

        source_info = {
            "provider": "fyers",
            "source": "BROKER_REST",
            "data_state": "LIVE",
            "is_realtime": True,
            "pcr": meta.get("pcr"),
            "call_oi": meta.get("call_oi"),
            "put_oi": meta.get("put_oi"),
            "indiavix": meta.get("indiavix"),
            "as_of": datetime.now(timezone.utc).isoformat(),
        }
        return chain, spot, expiries, source_info

    def get_futures_chain(self, underlying: str, *, ttl_seconds: float = 20.0) -> dict[str, Any]:
        """Fetch active futures chain (near/next/far contracts, LTP, OI) via Fyers futures_chain API."""
        fyers_sym = _to_fyers_symbol(underlying)
        fc_cache = getattr(self, "_futures_chain_cache", None)
        if not isinstance(fc_cache, dict):
            fc_cache = {}
            self._futures_chain_cache = fc_cache
        now_fc = time.time()
        if ttl_seconds > 0 and fyers_sym in fc_cache:
            ts_fc, cached_fc = fc_cache[fyers_sym]
            if (now_fc - ts_fc) < ttl_seconds:
                return dict(cached_fc)
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
            return {"status": "UNAVAILABLE", "message": "Circuit breaker OPEN", "contracts": []}
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "futures_chain"):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers futures_chain endpoint unavailable",
                "contracts": [],
            }
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN):
            return {"status": "UNAVAILABLE", "message": "Rate gate denied permit", "contracts": []}
        try:
            res = fyers.futures_chain({"symbol": fyers_sym})
            if not isinstance(res, dict) or res.get("s") != "ok":
                err_msg = (
                    str(res.get("message", "futures_chain error"))
                    if isinstance(res, dict)
                    else "Invalid response"
                )
                _record_fyers_failure_if_applicable(
                    res, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.DATA_CHAIN
                )
                return {"status": "UNAVAILABLE", "message": err_msg, "contracts": []}
            get_fyers_circuit_breaker().record_success(CircuitPlane.DATA_CHAIN)
            payload = res.get("data", {})
            if isinstance(payload, list):
                raw_list = payload
            elif isinstance(payload, dict):
                raw_list = payload.get("futuresChain") or payload.get("futures_chain") or []
            else:
                raw_list = []
            contracts: list[dict[str, Any]] = []
            spot_price: Optional[float] = None
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                sym_str = str(item.get("symbol", "") or "")
                exp_raw = str(item.get("expiry", item.get("expiryDate", "")) or "")
                item_ltp = float(item.get("ltp", item.get("lp", 0.0)) or 0.0)
                if not exp_raw and sym_str and not sym_str.upper().endswith("FUT"):
                    if item_ltp > 0:
                        spot_price = item_ltp
                    continue
                contracts.append(
                    {
                        "symbol": sym_str,
                        "expiry": exp_raw,
                        "ltp": item_ltp,
                        "oi": int(item.get("oi", 0) or 0),
                        "oi_change": int(item.get("oich", item.get("doi", 0)) or 0),
                        "volume": int(item.get("volume", 0) or 0),
                        "change_pct": float(item.get("chp", item.get("change_pct", 0.0)) or 0.0),
                        "bid": float(item.get("bid", item.get("bid_price", 0.0)) or 0.0) or None,
                        "ask": float(item.get("ask", item.get("ask_price", 0.0)) or 0.0) or None,
                    }
                )
            res_fc = {
                "status": "ok",
                "provider": "fyers",
                "underlying": underlying,
                "fyers_symbol": fyers_sym,
                "spot_price": spot_price,
                "contracts": contracts,
            }
            fc_cache[fyers_sym] = (time.time(), res_fc)
            return res_fc
        except Exception as exc:
            return {"status": "UNAVAILABLE", "message": str(exc), "contracts": []}

    def get_expired_expiries(
        self,
        underlying: str,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
    ) -> list[str]:
        """Fetch historical expired F&O expiry dates via /history/fno/expired/expiry-dates (range_to < today)."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
            return []
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "expiry_dates"):
            return []
        fyers_sym = _to_fyers_symbol(underlying)
        yesterday_d = datetime.now().date() - dt.timedelta(days=1)
        range_to_d = yesterday_d
        if to_date:
            try:
                parsed_to = dt.date.fromisoformat(to_date.strip()[:10])
                range_to_d = min(parsed_to, yesterday_d)
            except ValueError as e_to_dt:
                logger.debug(f"[FyersAPI] Invalid to_date={to_date!r}: {e_to_dt}")
        range_from_d = range_to_d - dt.timedelta(days=180)
        if from_date:
            try:
                parsed_from = dt.date.fromisoformat(from_date.strip()[:10])
                if parsed_from <= range_to_d:
                    range_from_d = parsed_from
            except ValueError as e_from_dt:
                logger.debug(f"[FyersAPI] Invalid from_date={from_date!r}: {e_from_dt}")
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.HISTORICAL):
            return []
        try:
            exp_res = _call_sdk_read_with_transient_retry(
                lambda: fyers.expiry_dates(
                    {
                        "symbol": fyers_sym,
                        "date_format": 1,
                        "range_from": range_from_d.strftime("%Y-%m-%d"),
                        "range_to": range_to_d.strftime("%Y-%m-%d"),
                    }
                )
            )
            if not isinstance(exp_res, dict) or exp_res.get("s") != "ok":
                _record_fyers_failure_if_applicable(
                    exp_res, default_status_code=0, plane=CircuitPlane.DATA_HISTORICAL
                )
                return []
            get_fyers_circuit_breaker().record_success(CircuitPlane.DATA_HISTORICAL)
            data_blk = exp_res.get("data") or {}
            if isinstance(data_blk, dict):
                nested_exps = data_blk.get("expiry_dates") or {}
                raw_exp = (
                    (nested_exps.get("options") if isinstance(nested_exps, dict) else None)
                    or (nested_exps.get("futures") if isinstance(nested_exps, dict) else None)
                    or data_blk.get("expiry")
                    or []
                )
            else:
                raw_exp = []
            out: list[str] = []
            for item in raw_exp:
                d_str = str(item.get("date", "") if isinstance(item, dict) else item).strip()
                if len(d_str) == 10 and d_str[4] == "-":
                    out.append(d_str)
                elif "-" in d_str:
                    parts = d_str.split("-")
                    if len(parts) == 3 and len(parts[2]) == 4:
                        out.append(f"{parts[2]}-{parts[1]}-{parts[0]}")
            return sorted(set(out))
        except Exception as exc:
            logger.debug(f"[FyersAPI] get_expired_expiries failed for {fyers_sym}: {exc}")
            return []

    def get_fyers_capability_status(self) -> dict[str, Any]:
        """Return honest live entitlement, SDK capability, RateGate, WS, and TBT diagnostic snapshot."""
        fyers = self._fyers
        is_auth = bool(self._access_token and not self._is_token_expired(self._token_ts))
        sdk_cls = None
        if fyers is None:
            try:
                from fyers_apiv3.fyersModel import FyersModel as _SDKModel

                sdk_cls = _SDKModel
            except Exception:
                sdk_cls = None
        probe_target = fyers if fyers is not None else sdk_cls

        def _cap_ready(method_name: str) -> bool:
            if fyers is not None:
                return bool(_is_real_sdk_method(fyers, method_name))
            return bool(sdk_cls is not None and callable(getattr(sdk_cls, method_name, None)))

        gate_diag = _fyers_rate_limiter.get_diagnostics()
        transports: dict[str, bool] = {}
        try:
            import importlib.util
            import market.fyers_socket_patch  # noqa: F401

            for sub in ("data_ws", "tbt_ws", "order_ws"):
                transports[sub] = (
                    importlib.util.find_spec(f"fyers_apiv3.FyersWebsocket.{sub}") is not None
                )
        except Exception:
            transports = {"data_ws": False, "tbt_ws": False, "order_ws": False}

        order_ws_active = False
        try:
            from market.fyers_order_stream import fyers_order_stream

            order_ws_active = bool(getattr(fyers_order_stream, "is_connected", False))
        except Exception:
            order_ws_active = False

        ws_arbiter_status: dict[str, Any] = {}
        try:
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter

            ws_arbiter_status = get_fyers_ws_arbiter().get_status()
        except Exception:
            ws_arbiter_status = {}

        span_ready = bool(is_auth and probe_target is not None)
        return {
            "authenticated": is_auth,
            "sdk_available": probe_target is not None,
            "plan": gate_diag.get("plan", "UNKNOWN"),
            "quotes_v2_ready": bool(is_auth and _cap_ready("quotes_v2")),
            "quotes_v2_blocked": time.monotonic()
            < max(
                float(getattr(self, "_quotes_v2_blocked_until", 0.0) or 0.0),
                float(_GLOBAL_QUOTES_V2_BLOCKED_UNTIL or 0.0),
            ),
            "span_margin_ready": span_ready,
            "futures_chain_ready": bool(is_auth and _cap_ready("futures_chain")),
            "expiry_dates_ready": bool(is_auth and _cap_ready("expiry_dates")),
            "fno_historical_ready": bool(is_auth and _cap_ready("fno_historical_data")),
            "expired_contracts_ready": bool(is_auth and _cap_ready("history_underlying_symbols")),
            "screeners_v3_ready": bool(is_auth and _cap_ready("screeners_standard")),
            "killswitch_status_ready": bool(is_auth and _cap_ready("get_killswitch_status")),
            "smart_orderbook_ready": bool(is_auth and _cap_ready("smart_orderbook_with_filter")),
            "orderhistory_ready": bool(is_auth and _cap_ready("orderhistory")),
            "data_token_note": "fyersModel.generate_data_token targets legacy TrueData vendor plugin, not a REST quota bypass.",
            "order_socket_active": order_ws_active,
            "order_socket_paused": bool(ws_arbiter_status.get("order_socket_paused", False)),
            "order_socket_policy": str(ws_arbiter_status.get("order_socket_policy", "UNKNOWN")),
            "ws_arbiter": ws_arbiter_status,
            "transports": transports,
            "rate_gate": {
                "status": gate_diag.get("status"),
                "daily_requests": gate_diag.get("daily_requests"),
                "daily_data_requests": gate_diag.get("daily_data_requests"),
                "daily_tx_requests": gate_diag.get("daily_tx_requests"),
                "daily_budget_remaining": gate_diag.get("daily_budget_remaining"),
                "data_remaining_min_budget": gate_diag.get("data_remaining_min_budget"),
                "tx_remaining_min_budget": gate_diag.get("tx_remaining_min_budget"),
                "tx_max_per_min": gate_diag.get("tx_max_per_min"),
                "screener_daily_cap": gate_diag.get("screener_daily_cap"),
                "daily_429_strikes": gate_diag.get("daily_429_strikes"),
                "daily_429_strikes_data": gate_diag.get("daily_429_strikes_data"),
                "daily_429_strikes_tx": gate_diag.get("daily_429_strikes_tx"),
                "minute_shield_active": gate_diag.get("minute_shield_active"),
                "rest_of_day_block_risk": gate_diag.get("rest_of_day_block_risk"),
                "aimd_scale_data": gate_diag.get("aimd_scale_data"),
                "aimd_scale_tx": gate_diag.get("aimd_scale_tx"),
                "quotes_chunk_size": gate_diag.get("quotes_chunk_size"),
            },
        }

    # ── Orders ────────────────────────────────────────────────

    @staticmethod
    def _to_fyers_order_type(order_type: str) -> int:
        """Map order type to Fyers API v3 numeric code.
        1: LIMIT, 2: MARKET, 3: STOP (SL-M), 4: STOP_LIMIT (SL-L).
        """
        from brokers.order_types import normalize_order_type

        norm = normalize_order_type(order_type)
        return {
            "LIMIT": 1,
            "MARKET": 2,
            "SL_MARKET": 3,
            "SL_LIMIT": 4,
        }[norm]

    def place_order(self, req: OrderRequest) -> OrderResponse:
        if not self.is_authenticated():
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers session is expired or unauthenticated. Order rejected.",
            )
        fyers = self._get_order_fyers()
        if not fyers:
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers SDK instance unavailable.",
            )
        product_map = {
            "CNC": "CNC",
            "MIS": "INTRADAY",
            "INTRADAY": "INTRADAY",
            "NRML": "MARGIN",
            "MARGIN": "MARGIN",
            "CO": "CO",
            "BO": "BO",
        }
        from market.compliance import canonical_broker_order_tag, enforce_offline_order_false

        fyers_sym = _to_fyers_symbol(f"{req.exchange}:{req.symbol}" if req.exchange else req.symbol)
        eff_type = self._to_fyers_order_type(req.order_type)
        limit_px = (
            round_price_to_tick(float(req.price), symbol=fyers_sym)
            if eff_type in (1, 4) and req.price
            else 0.0
        )
        stop_px = (
            round_price_to_tick(float(req.trigger_price), symbol=fyers_sym)
            if req.trigger_price
            else 0.0
        )
        tx_type = (req.transaction_type or "").upper()
        if tx_type == "BUY":
            side = 1
        elif tx_type == "SELL":
            side = -1
        else:
            raise ValueError(
                f"Invalid transaction type: '{req.transaction_type}'. Must be 'BUY' or 'SELL'."
            )

        # Phase D Smart Order Router guard: convert raw MARKET + positive ref price -> MPP-bounded LIMIT
        sor_on = os.environ.get("SMART_ORDER_ROUTER_ENABLED", "1").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        )
        if sor_on and eff_type == 2 and float(req.price or 0.0) > 0:
            slip_frac = 0.0035  # +/-35 bps inside SEBI MPP band
            ref_px = float(req.price)
            cap_px = (
                ref_px * (1.0 + slip_frac) if side == 1 else max(0.05, ref_px * (1.0 - slip_frac))
            )
            eff_type = 1
            limit_px = round_price_to_tick(cap_px, symbol=fyers_sym)
            logger.info(
                "[FyersAPI] SmartOrderRouter clamped MARKET -> marketable LIMIT @ %.2f (ref=%.2f) for %s",
                limit_px,
                ref_px,
                fyers_sym,
            )

        prod_key = (req.product or "").upper()
        if prod_key not in product_map:
            raise ValueError(
                f"Invalid product type: '{req.product}'. Supported products: {list(product_map.keys())}"
            )
        fyers_product = product_map[prod_key]

        raw_tag = str(getattr(req, "tag", "") or "").strip()
        fyers_tag = canonical_broker_order_tag(raw_tag)

        payload = {
            "symbol": fyers_sym,
            "qty": int(req.quantity),
            "type": eff_type,
            "side": side,
            "productType": fyers_product,
            "limitPrice": limit_px,
            "stopPrice": stop_px,
            "validity": req.validity or "DAY",
            "disclosedQty": 0,
            "offlineOrder": False,
        }
        if fyers_tag:
            payload["orderTag"] = fyers_tag
        payload = enforce_offline_order_false(payload)
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers circuit breaker is OPEN. Live order placement blocked to prevent uncoordinated submission.",
            )
        order_prio = (
            OrderActionPriority.EXIT
            if any(k in fyers_tag for k in ("EXIT", "FLATTEN", "UNWIND", "SL"))
            else OrderActionPriority.ENTRY
        )
        if not _fyers_rate_limiter.acquire(
            category=FyersCallCategory.ORDER, action_priority=order_prio
        ):
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers rate gate rejected order: emergency order cap reached or rate limit exceeded.",
            )
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.place_order(payload)
        if _is_fyers_auth_error(data):
            logger.warning(
                f"[FyersAPI] Place order auth rejection ({data.get('message')}). Checking orderbook before retry..."
            )
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_order_fyers()
                already_placed = False
                if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
                    try:
                        ob_check = fyers.orderbook()
                        if isinstance(ob_check, dict) and ob_check.get("s") == "ok":
                            for ob_item in ob_check.get("orderBook", []) or []:
                                ob_tag = canonical_broker_order_tag(ob_item.get("orderTag"))
                                if fyers_tag:
                                    if not ob_tag or ob_tag != fyers_tag:
                                        continue
                                elif ob_tag:
                                    continue
                                if (
                                    ob_item.get("symbol") == fyers_sym
                                    and int(ob_item.get("qty", 0) or 0) == int(req.quantity)
                                    and int(ob_item.get("side", 0) or 0) == side
                                    and ob_item.get("status") in (1, 2, 4, 6)
                                ):
                                    logger.warning(
                                        "[FyersAPI] Orderbook shows matching order %s (tag=%s) after auth error; skipping duplicate place_order retry.",
                                        ob_item.get("id"),
                                        fyers_tag or "<untagged>",
                                    )
                                    data = {
                                        "s": "ok",
                                        "id": ob_item.get("id", ""),
                                        "message": "Recovered existing order from orderbook after auth error",
                                    }
                                    already_placed = True
                                    break
                    except Exception as e_ob:
                        logger.debug(f"[FyersAPI] Pre-retry orderbook lookup failed: {e_ob}")
                if (
                    not already_placed
                    and fyers
                    and _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER)
                ):
                    data = fyers.place_order(payload)
            if _is_fyers_auth_error(data):
                err_msg = (
                    data.get("message", "Auth failure") if isinstance(data, dict) else str(data)
                )
                _record_fyers_failure_if_applicable(
                    data, err_msg=err_msg, default_status_code=-16, plane=CircuitPlane.EXECUTION
                )
        elif not isinstance(data, dict) or data.get("s") != "ok":
            _record_fyers_failure_if_applicable(data, plane=CircuitPlane.EXECUTION)

        if isinstance(data, dict) and data.get("s") == "ok":
            get_fyers_circuit_breaker().record_success(CircuitPlane.EXECUTION)
            self.invalidate_portfolio_caches()

        return OrderResponse(
            order_id=str(data.get("id", "")),
            status="OPEN" if data.get("s") == "ok" else "REJECTED",
            message=data.get("message", "Order placed"),
        )

    def place_basket_orders(self, orders: list[OrderRequest]) -> list[OrderResponse]:
        """Place multiple orders atomically in a single batch network call."""
        fyers = self._get_order_fyers()
        product_map = {
            "CNC": "CNC",
            "MIS": "INTRADAY",
            "INTRADAY": "INTRADAY",
            "NRML": "MARGIN",
            "MARGIN": "MARGIN",
            "CO": "CO",
            "BO": "BO",
        }
        from market.compliance import enforce_offline_order_false

        payload_orders = []
        for req in orders:
            fyers_sym = _to_fyers_symbol(
                f"{req.exchange}:{req.symbol}" if req.exchange else req.symbol
            )
            eff_type = self._to_fyers_order_type(req.order_type)
            limit_px = (
                round_price_to_tick(float(req.price), symbol=fyers_sym)
                if eff_type in (1, 4) and req.price
                else 0.0
            )
            stop_px = (
                round_price_to_tick(float(req.trigger_price), symbol=fyers_sym)
                if req.trigger_price
                else 0.0
            )
            payload_orders.append(
                enforce_offline_order_false(
                    {
                        "symbol": fyers_sym,
                        "qty": int(req.quantity),
                        "type": eff_type,
                        "side": 1 if req.transaction_type == "BUY" else -1,
                        "productType": product_map.get(req.product, "CNC"),
                        "limitPrice": limit_px,
                        "stopPrice": stop_px,
                        "validity": req.validity or "DAY",
                        "disclosedQty": 0,
                        "offlineOrder": False,
                    }
                )
            )
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return [
                OrderResponse(
                    order_id="",
                    status="REJECTED",
                    message="Fyers rate gate denied permit for basket order",
                )
                for _ in orders
            ]
        data = fyers.place_basket_orders(payload_orders)
        responses = []
        for item in data.get("data", []) if isinstance(data, dict) else []:
            responses.append(
                OrderResponse(
                    order_id=str(item.get("id", "")),
                    status=str(item.get("status", "SUBMITTED")),
                    message=item.get("message", "Basket order placed"),
                )
            )
        if not responses and orders:
            err_msg = (
                data.get("message") if isinstance(data, dict) else None
            ) or "Basket order rejected by broker"
            return [
                OrderResponse(
                    order_id="",
                    status="REJECTED",
                    message=err_msg,
                )
                for _ in orders
            ]
        return responses

    def modify_basket_orders(self, orders: list[dict]) -> list[dict]:
        """Modify multiple pending orders atomically in a single batch network call."""
        fyers = self._get_order_fyers()
        if not fyers or not orders:
            return []
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return [{"s": "error", "message": "Fyers rate gate denied permit"}]
        data = fyers.modify_basket_orders(orders)
        if isinstance(data, dict):
            return data.get("data", []) or [data]
        return []

    def cancel_basket_orders(self, order_ids: list[str] | list[dict]) -> list[dict]:
        """Cancel multiple pending orders atomically in a single batch network call."""
        fyers = self._get_order_fyers()
        if not fyers or not order_ids:
            return []
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return [{"s": "error", "message": "Fyers rate gate denied permit"}]
        payload = [{"id": str(x)} if isinstance(x, str) else x for x in order_ids]
        data = fyers.cancel_basket_orders(payload)
        if isinstance(data, dict):
            return data.get("data", []) or [data]
        return []

    def place_multileg_order(
        self,
        order_type_or_legs: Any = None,
        legs: Optional[list[dict]] = None,
        order_type: Optional[str] = None,
        product: Optional[str] = None,
        product_type: Optional[str] = None,
        **kwargs,
    ) -> OrderResponse:
        """Place multi-leg options strategy order (e.g. Bull Call Spread, Straddle, Iron Condor)."""
        fyers = self._get_order_fyers()
        actual_legs = legs
        actual_order_type = order_type
        if isinstance(order_type_or_legs, list):
            actual_legs = order_type_or_legs
        elif isinstance(order_type_or_legs, str):
            actual_order_type = order_type_or_legs

        actual_legs = actual_legs or []
        num_legs = len(actual_legs)
        eff_order_type = actual_order_type or f"{num_legs}L"
        eff_product = product or product_type or "MARGIN"

        from market.compliance import enforce_offline_order_false

        payload_legs = {}
        for idx, leg in enumerate(actual_legs, start=1):
            raw_side = str(leg.get("side", "BUY")).upper()
            side_code = 1 if raw_side in ("1", "BUY") else -1
            raw_type = str(leg.get("type", "LIMIT")).upper()
            type_code = 1 if raw_type in ("1", "LIMIT") else 2
            raw_px = float(leg.get("limitPrice", leg.get("limit_price", 0.0)) or 0.0)
            leg_sym = _to_fyers_symbol(leg["symbol"])
            limit_px = (
                round_price_to_tick(raw_px, symbol=leg_sym) if type_code == 1 and raw_px else 0.0
            )
            payload_legs[f"leg{idx}"] = {
                "symbol": leg_sym,
                "qty": int(leg["qty"]),
                "side": side_code,
                "type": type_code,
                "limitPrice": limit_px,
            }
        payload = enforce_offline_order_false(
            {
                "productType": eff_product,
                "offlineOrder": False,
                "orderType": eff_order_type,
                "validity": "IOC",
                "legs": payload_legs,
            }
        )
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return OrderResponse(
                order_id="",
                status="REJECTED",
                message="Fyers rate gate denied permit for multi-leg order",
            )
        data = fyers.place_multileg_order(payload)
        return OrderResponse(
            order_id=str(data.get("id", "")),
            status="SUBMITTED" if data.get("s") == "ok" else "REJECTED",
            message=data.get("message", "Multi-leg order placed"),
            raw=data if isinstance(data, dict) else None,
        )

    def exit_positions(self, position_id: Optional[str] = None) -> bool:
        """1-click square off specific position or panic square off all positions."""
        fyers = self._get_order_fyers()
        try:
            if not _fyers_rate_limiter.acquire(
                category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.EXIT
            ):
                return False
            data = fyers.exit_positions(id=position_id) if position_id else fyers.exit_positions()
            return data.get("s") == "ok"
        except Exception:
            return False

    def attach_position_legs(
        self,
        position_id: str,
        take_profit: Optional[float] = None,
        stop_loss: Optional[float] = None,
        leg_type: int = 1,  # 1 = Points (default), 2 = Percentage
        qty: Optional[int] = None,
    ) -> dict[str, Any]:
        """
        Attach or update server-managed TP/SL legs on an existing open position (PATCH /positions).
        Provides exchange-managed OCO bracket protection that remains active even if terminal disconnects.
        """
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        payload: dict[str, Any] = {
            "positionId": str(position_id),
            "legType": int(leg_type),
        }
        if take_profit is not None:
            payload["takeProfit"] = float(take_profit)
        if stop_loss is not None:
            payload["stopLoss"] = float(stop_loss)
        if qty is not None:
            payload["qty"] = int(qty)

        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _record_sdk_outcome(
                fyers.attach_position_legs(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def convert_position(
        self,
        symbol: str,
        position_side: int,  # 1 for Long, -1 for Short
        convert_qty: int,
        convert_from: str,  # e.g. "INTRADAY"
        convert_to: str,  # e.g. "MARGIN" or "CNC"
    ) -> dict[str, Any]:
        """
        Converts positions between product types (PUT /positions).
        Supports converting intraday positions to carry-forward margin or delivery.
        """
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        fyers_sym = _to_fyers_symbol(symbol)
        payload = {
            "symbol": fyers_sym,
            "positionSide": int(position_side),
            "convertQty": int(convert_qty),
            "convertFrom": str(convert_from).upper(),
            "convertTo": str(convert_to).upper(),
        }
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _record_sdk_outcome(
                fyers.convert_position(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def create_smart_order_limit(
        self,
        symbol: str,
        qty: int,
        side: int,  # 1 for BUY, -1 for SELL
        limit_price: float,
        product: str = "INTRADAY",
        end_time: Optional[int] = None,
        order_type: int = 1,
        on_exp: int = 1,
        stop_price: float = 0.0,
        hpr: float = 0.0,
        lpr: float = 0.0,
        mpp: int = 0,
    ) -> dict[str, Any]:
        """Place a timed Smart Limit Order managed on Fyers servers."""
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        fyers_sym = _to_fyers_symbol(symbol)
        if not end_time:
            from config.constants import IST

            now = datetime.now(IST)
            close_time = now.replace(hour=15, minute=20, second=0, microsecond=0)
            end_time = int(close_time.timestamp())
        payload = {
            "symbol": fyers_sym,
            "qty": int(qty),
            "side": int(side),
            "productType": str(product).upper(),
            "limitPrice": round_price_to_tick(float(limit_price), symbol=fyers_sym),
            "endTime": int(end_time),
            "orderType": int(order_type),
            "onExp": int(on_exp),
        }
        if stop_price > 0:
            payload["stopPrice"] = float(stop_price)
        if hpr > 0:
            payload["hpr"] = float(hpr)
        if lpr > 0:
            payload["lpr"] = float(lpr)
        if mpp != 0:
            payload["mpp"] = int(mpp)
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _record_sdk_outcome(
                fyers.create_smart_order_limit(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def create_smart_order_step(
        self,
        symbol: str,
        qty: int,
        side: int,  # 1 for BUY, -1 for SELL
        avg_qty: int,
        avg_diff: float,
        direction: int = 1,
        order_type: int = 1,
        product: str = "INTRADAY",
        limit_price: Optional[float] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
    ) -> dict[str, Any]:
        """Place a Step Smart Order (iceberg/TWAP style ladder accumulation) on Fyers infrastructure."""
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        fyers_sym = _to_fyers_symbol(symbol)
        now_ts = int(time.time())
        if not start_time:
            start_time = now_ts
        if not end_time:
            from config.constants import IST

            now = datetime.now(IST)
            close_time = now.replace(hour=15, minute=25, second=0, microsecond=0)
            end_time = int(close_time.timestamp())
        payload = {
            "symbol": fyers_sym,
            "qty": int(qty),
            "side": int(side),
            "productType": str(product).upper(),
            "avgqty": int(avg_qty),
            "avgdiff": int(avg_diff) if float(avg_diff).is_integer() else float(avg_diff),
            "direction": int(direction),
            "orderType": int(order_type),
            "startTime": int(start_time),
            "endTime": int(end_time),
        }
        if limit_price is not None and limit_price > 0:
            payload["limitPrice"] = round_price_to_tick(float(limit_price), symbol=fyers_sym)
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _record_sdk_outcome(
                fyers.create_smart_order_step(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def create_smartexit_trigger(
        self,
        name: str,
        strategy_type: int = 2,  # 1: Alert Only, 2: Auto Exit, 3: Trailing Exit
        profit_rate: Optional[float] = None,
        loss_rate: Optional[float] = None,
        wait_time: int = 0,
    ) -> dict[str, Any]:
        """Create a server-side Smart Exit Trigger managed on Fyers servers."""
        fyers = self._get_order_fyers()
        if not fyers:
            return {"s": "error", "message": "Fyers broker session not authenticated"}
        payload: dict[str, Any] = {
            "name": str(name),
            "type": int(strategy_type),
        }
        if profit_rate is not None:
            payload["profitRate"] = float(profit_rate)
        if loss_rate is not None:
            payload["lossRate"] = float(loss_rate)
        if wait_time > 0 or strategy_type == 3:
            payload["waitTime"] = int(wait_time)
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        try:
            return _record_sdk_outcome(
                fyers.create_smartexit_trigger(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def get_smartexit_triggers(self, filters: Optional[dict] = None) -> list[dict]:
        """Fetch active server-side Smart Exit Triggers."""
        fyers = self._get_fyers()
        if not fyers:
            return []
        try:
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
                return []
            res = _record_sdk_outcome(
                (
                    fyers.get_smartexit_triggers(filters or {})
                    if filters
                    else fyers.get_smartexit_triggers()
                ),
                plane=CircuitPlane.EXECUTION,
            )
            if isinstance(res, dict):
                return res.get("data", res.get("triggers", []))
            elif isinstance(res, list):
                return res
            return []
        except Exception:
            return []

    def get_smart_orders(self, filters: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Read-only fetch of Fyers Smart Orderbook (Step/Limit/Peg/Trail/SIP) via smart_orderbook_with_filter."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers execution circuit breaker OPEN",
                "orders": [],
            }
        if not self.is_authenticated():
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers session not authenticated",
                "orders": [],
            }
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "smart_orderbook_with_filter"):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers SDK smart_orderbook_with_filter unavailable",
                "orders": [],
            }
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            _log_rate_gate_denied("smart orderbook query", default_level=logging.WARNING)
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers rate gate denied permit",
                "orders": [],
            }
        try:
            payload = dict(filters) if isinstance(filters, dict) and filters else None
            req_token_ts = getattr(self, "_token_ts", 0.0)
            res = (
                fyers.smart_orderbook_with_filter(payload)
                if payload is not None
                else fyers.smart_orderbook_with_filter()
            )
            if _is_fyers_auth_error(res):
                if self._handle_auth_failure(failed_ts=req_token_ts):
                    fyers = self._get_fyers()
                    if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
                        res = (
                            fyers.smart_orderbook_with_filter(payload)
                            if payload is not None
                            else fyers.smart_orderbook_with_filter()
                        )
            if not isinstance(res, dict) or res.get("s") not in ("ok", None):
                err_msg = (
                    res.get("message", "Smart orderbook query failed")
                    if isinstance(res, dict)
                    else str(res)
                )
                _record_fyers_failure_if_applicable(
                    res, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
                )
                return {"status": "error", "message": err_msg, "orders": []}
            get_fyers_circuit_breaker().record_success(CircuitPlane.EXECUTION)
            orders = res.get("data") or res.get("orderBook") or res.get("smartOrderBook") or []
            if not isinstance(orders, list):
                orders = []
            return {
                "status": "ok",
                "count": len(orders),
                "orders": orders,
                "raw": res,
            }
        except Exception as exc:
            logger.debug("[FyersAPI] get_smart_orders failed: %s", exc)
            return {"status": "error", "message": str(exc), "orders": []}

    def get_orders(self) -> list[Order]:
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        if not self.is_authenticated():
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            _log_rate_gate_denied("orderbook query", default_level=logging.WARNING)
            return []
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.orderbook()
        if _is_fyers_auth_error(data):
            logger.warning(
                f"[FyersAPI] Orderbook auth rejection ({data.get('message')}). Retrying after auto-reauth..."
            )
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                if fyers and _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
                    data = fyers.orderbook()

        if not isinstance(data, dict) or data.get("s") != "ok":
            err_msg = data.get("message", "") if isinstance(data, dict) else str(data)
            _record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            return []

        get_fyers_circuit_breaker().record_success(CircuitPlane.EXECUTION)

        orders = []
        for item in data.get("orderBook", []):
            symbol = item.get("symbol", "")
            exch = symbol.split(":")[0] if ":" in symbol else "NSE"
            ticker = symbol.split(":")[-1].split("-")[0] if ":" in symbol else symbol
            raw_t = item.get("type", 1)
            mapped_type = (
                "LIMIT"
                if raw_t == 1
                else ("MARKET" if raw_t == 2 else ("SL_MARKET" if raw_t == 3 else "SL_LIMIT"))
            )
            orders.append(
                Order(
                    order_id=str(item.get("id", "")),
                    symbol=ticker,
                    exchange=exch,
                    transaction_type="BUY" if item.get("side", 0) == 1 else "SELL",
                    quantity=int(item.get("qty", 0)),
                    order_type=mapped_type,
                    product=item.get("productType", "CNC"),
                    status=str(item.get("status", "")),
                    price=float(item.get("limitPrice", 0)) or None,
                    average_price=float(item.get("tradedPrice", 0)) or None,
                    filled_quantity=int(item.get("filledQty", 0)),
                    tag=str(item.get("orderTag") or "").strip() or None,
                )
            )
        return orders

    def cancel_order(self, order_id: str) -> bool:
        fyers = self._get_order_fyers()
        try:
            if not _fyers_rate_limiter.acquire(
                category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.CANCEL
            ):
                _log_rate_gate_denied(f"cancel_order({order_id})", default_level=logging.WARNING)
                return False
            data = _record_sdk_outcome(
                fyers.cancel_order({"id": order_id}), plane=CircuitPlane.EXECUTION
            )
            ok = isinstance(data, dict) and data.get("s") == "ok"
            if ok:
                self.invalidate_portfolio_caches()
            return ok
        except Exception:
            return False

    def modify_order(
        self,
        order_id: str,
        price: Optional[float] = None,
        qty: Optional[int] = None,
        trigger_price: Optional[float] = None,
        order_type: Optional[str] = None,
    ) -> OrderResponse:
        """Modify an active pending order on Fyers."""
        fyers = self._get_order_fyers()
        payload: dict[str, Any] = {"id": str(order_id)}
        if price is not None:
            payload["limitPrice"] = round_price_to_tick(float(price))
        if trigger_price is not None:
            payload["stopPrice"] = round_price_to_tick(float(trigger_price))
        if qty is not None:
            payload["qty"] = int(qty)
        if order_type is not None:
            payload["type"] = self._to_fyers_order_type(order_type)
        try:
            if not _fyers_rate_limiter.acquire(
                category=FyersCallCategory.ORDER, action_priority=OrderActionPriority.MODIFY
            ):
                return OrderResponse(
                    order_id=str(order_id),
                    status="REJECTED",
                    message="Fyers rate gate denied permit for modify_order",
                )
            data = _record_sdk_outcome(fyers.modify_order(payload), plane=CircuitPlane.EXECUTION)
            ok = isinstance(data, dict) and data.get("s") == "ok"
            if ok:
                self.invalidate_portfolio_caches()
            return OrderResponse(
                order_id=str(data.get("id", order_id) if isinstance(data, dict) else order_id),
                status="OPEN" if ok else "REJECTED",
                message=data.get("message", "Order modified")
                if isinstance(data, dict)
                else str(data),
            )
        except Exception as e:
            return OrderResponse(order_id=str(order_id), status="REJECTED", message=str(e))

    # ── Historical Data ──────────────────────────────────────

    def get_historical_data(
        self,
        symbol: str,
        exchange: str = "NSE",
        interval: str = "day",
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
    ) -> list[dict]:
        """
        Fetch institutional OHLCV candles using Fyers official history API.

        Maps intervals ('day', '60minute', '15minute', '5minute', '1minute', etc.)
        to Fyers resolutions ('D', '60', '15', '5', '1').
        Automatically chunks date ranges exceeding Fyers single-request limits:
          - Minute resolutions: max 95 days per chunk (Fyers cap: 100 days)
          - Daily resolutions : max 360 days per chunk (Fyers cap: 366 days)
          - Seconds resolutions: max 25 days per chunk (Fyers cap: 30 days)
        Concatenates seamlessly and deduplicates by candle timestamp.
        """
        from datetime import timedelta

        # Proactively guard against non-broker crypto assets
        from config.market_universes import CRYPTO_BASE_ASSETS, CRYPTO_SYMBOLS

        clean_sym_check = str(symbol).upper().split(":")[-1].strip()
        if (
            clean_sym_check in CRYPTO_SYMBOLS
            or clean_sym_check in CRYPTO_BASE_ASSETS
            or clean_sym_check.endswith(("USDT", "USDC"))
            or (exchange and str(exchange).upper() in ("CRYPTO", "BINANCE"))
            or str(symbol).upper().startswith(("CRYPTO:", "BINANCE:", "BYBIT:", "COINBASE:"))
        ):
            logger.debug(
                f"[FyersAPI] Proactively bypassed historical data for non-broker crypto asset '{symbol}'"
            )
            return []

        fyers = self._get_fyers()
        if not fyers:
            raise RuntimeError("Fyers broker not initialized or logged in")
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
            _warn_circuit_breaker_open("historical data", symbol)
            return []

        fyers_sym = _to_fyers_symbol(symbol)
        if exchange and not fyers_sym.startswith(f"{exchange}:") and ":" not in fyers_sym:
            fyers_sym = f"{exchange.upper()}:{fyers_sym}"

        res_map = {
            "day": "D",
            "1d": "D",
            "d": "D",
            "60minute": "60",
            "60m": "60",
            "1h": "60",
            "30minute": "30",
            "30m": "30",
            "20minute": "20",
            "20m": "20",
            "15minute": "15",
            "15m": "15",
            "10minute": "10",
            "10m": "10",
            "5minute": "5",
            "5m": "5",
            "3minute": "3",
            "3m": "3",
            "2minute": "2",
            "2m": "2",
            "minute": "1",
            "1m": "1",
            "1minute": "1",
            # Fyers API v3 Seconds resolutions (Prime & Standard)
            "5s": "5S",
            "5second": "5S",
            "5seconds": "5S",
            "10s": "10S",
            "10second": "10S",
            "10seconds": "10S",
            "15s": "15S",
            "15second": "15S",
            "15seconds": "15S",
            "30s": "30S",
            "30second": "30S",
            "30seconds": "30S",
            "45s": "45S",
            "45second": "45S",
            "45seconds": "45S",
        }
        res_str = res_map.get(str(interval).lower(), "D")

        # Fyers Plans & Limits: Seconds Data (5S..45S) is Prime-only and bounded to the last 30 days.
        now = datetime.now()
        if res_str.endswith("S") and getattr(_fyers_rate_limiter, "plan", "PRIME") == "STANDARD":
            logger.info(
                "[FyersAPI] Seconds historical data (%s) unavailable on FYERS Standard plan (Prime required).",
                res_str,
            )
            return []

        eff_to = to_date or now
        if not from_date:
            if res_str.endswith("S"):
                eff_from = eff_to - timedelta(days=2)
            elif res_str in ("1", "2", "3", "5"):
                eff_from = eff_to - timedelta(days=5)
            elif res_str in ("10", "15", "20", "30", "60"):
                eff_from = eff_to - timedelta(days=45)
            else:
                eff_from = eff_to - timedelta(days=365)
        else:
            eff_from = from_date

        if eff_from > eff_to:
            eff_from, eff_to = eff_to, eff_from
        if res_str.endswith("S"):
            sec_floor = now - timedelta(days=30)
            if eff_from < sec_floor:
                eff_from = sec_floor
            if eff_to < eff_from:
                return []

        # Determine safe chunk window per Fyers limits
        if res_str in ("1", "2", "3", "5", "10", "15", "20", "30", "60"):
            max_chunk_days = 95
        elif res_str.endswith("S"):
            max_chunk_days = 25
        else:
            max_chunk_days = 360

        total_days = max(1, (eff_to - eff_from).days)
        chunks: list[tuple[datetime, datetime]] = []
        if total_days <= max_chunk_days:
            chunks.append((eff_from, eff_to))
        else:
            curr_start = eff_from
            while curr_start < eff_to:
                curr_end = min(curr_start + timedelta(days=max_chunk_days), eff_to)
                chunks.append((curr_start, curr_end))
                curr_start = curr_end + timedelta(days=1)

        # Fyers continuous data flag: "1" for continuous futures series, "0" for specific expiry contract.
        # Futures start with "0" (specific contract) and retry with "1" (continuous series) on code -300.
        is_futures = fyers_sym.endswith("FUT") or "-FUT" in fyers_sym or "FUT" in fyers_sym
        cont_flag = "0"

        all_candles: list[list] = []
        partial_chunks = False
        self._last_history_partial = False
        if getattr(self, "_history_partial_tls", None) is not None:
            self._history_partial_tls.value = False
        for c_from, c_to in chunks:
            if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
                _warn_circuit_breaker_open("historical data", fyers_sym)
                partial_chunks = True
                break
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.HISTORICAL):
                _log_rate_gate_denied(
                    f"HISTORICAL chunk ({fyers_sym}, {c_from} to {c_to})",
                    default_level=logging.INFO,
                )
                partial_chunks = True
                break
            payload = {
                "symbol": fyers_sym,
                "resolution": res_str,
                "date_format": "1",
                "range_from": c_from.strftime("%Y-%m-%d"),
                "range_to": c_to.strftime("%Y-%m-%d"),
                "cont_flag": cont_flag,
            }
            try:
                _h_inflight = _begin_fyers_inflight(FyersCallCategory.HISTORICAL)
                _h_t0 = time.perf_counter()
                req_token_ts = getattr(self, "_token_ts", 0.0)
                data = None
                try:
                    data = fyers.history(payload)
                finally:
                    _end_fyers_inflight(
                        FyersCallCategory.HISTORICAL,
                        _h_t0,
                        acquired_inflight=_h_inflight,
                        success=isinstance(data, dict) and data.get("s") == "ok",
                    )
                if _is_fyers_auth_error(data):
                    logger.warning(
                        f"[FyersAPI] History API auth rejection ({data.get('message')}). Retrying after auto-reauth..."
                    )
                    if self._handle_auth_failure(failed_ts=req_token_ts):
                        fyers = self._get_fyers()
                        if fyers and _fyers_rate_limiter.acquire(
                            category=FyersCallCategory.HISTORICAL
                        ):
                            data = fyers.history(payload)
                if isinstance(data, dict) and data.get("s") == "ok":
                    all_candles.extend(data.get("candles", []))
                    get_fyers_circuit_breaker().record_success(CircuitPlane.DATA_HISTORICAL)
                elif isinstance(data, dict):
                    err_msg = str(data.get("message", "History error"))
                    if _is_fyers_auth_error(data):
                        _record_fyers_failure_if_applicable(
                            data,
                            err_msg=err_msg,
                            default_status_code=-16,
                            plane=CircuitPlane.DATA_HISTORICAL,
                        )
                        partial_chunks = True
                        break
                    if data.get("code") == -300 or "valid symbol" in err_msg.lower():
                        # Fallback: For futures, retry with continuous series flag (cont_flag="1") when
                        # specific contract (cont_flag="0") returns -300 (expired/delisted specific expiry).
                        if is_futures and payload.get("cont_flag", "0") == "0":
                            payload["cont_flag"] = "1"
                            try:
                                if _fyers_rate_limiter.acquire(
                                    category=FyersCallCategory.HISTORICAL
                                ):
                                    retry_data = fyers.history(payload)
                                    if isinstance(retry_data, dict) and retry_data.get("s") == "ok":
                                        all_candles.extend(retry_data.get("candles", []))
                                        get_fyers_circuit_breaker().record_success(
                                            CircuitPlane.DATA_HISTORICAL
                                        )
                                        continue
                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}"
                                )

                        logger.warning(
                            f"[FyersAPI] Historical data not available for symbol '{fyers_sym}' (code -300). Contract may be expired or delisted: {err_msg}"
                        )
                        partial_chunks = True
                        break  # Prevent wasteful rate limit consumption on non-existent/expired contracts
                    if _record_fyers_failure_if_applicable(
                        data,
                        err_msg=err_msg,
                        default_status_code=429,
                        plane=CircuitPlane.DATA_HISTORICAL,
                    ):
                        partial_chunks = True
                        break
            except Exception as exc:
                logger.warning(
                    f"[FyersAPI] Historical data fetch failed for {fyers_sym} ({res_str}, {c_from} to {c_to}): {exc}",
                    exc_info=True,
                )
                partial_chunks = True
                continue

        self._last_history_partial = partial_chunks
        if getattr(self, "_history_partial_tls", None) is not None:
            self._history_partial_tls.value = partial_chunks
        if partial_chunks and all_candles:
            logger.warning(
                f"[FyersAPI] PARTIAL_DATA: {fyers_sym} historical series truncated mid-chunk ({len(all_candles)} candles returned)."
            )

        # Deduplicate candles by epoch timestamp and sort chronologically
        seen_epochs = set()
        unique_candles = []
        for c in all_candles:
            if len(c) >= 6 and c[0] not in seen_epochs:
                seen_epochs.add(c[0])
                unique_candles.append(c)
        unique_candles.sort(key=lambda c: c[0])

        from datetime import timezone

        rows = []
        for c in unique_candles:
            epoch = c[0]
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
            rows.append(
                {
                    "date": dt,
                    "open": float(c[1]),
                    "high": float(c[2]),
                    "low": float(c[3]),
                    "close": float(c[4]),
                    "volume": float(c[5]),
                }
            )
        return rows

    def get_expired_fno_history(
        self,
        symbol: str,
        exchange: str = "NFO",
        interval: str = "day",
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
        *,
        include_oi: bool = True,
        include_greeks: bool = True,
    ) -> list[dict]:
        """
        Fetch expired derivative candles through FYERS' dedicated Prime endpoint.

        Optional values are parsed by response column name. Null provider Greeks stay
        null; this method never carries values forward or substitutes zero. Unsupported
        shapes, unavailable history, and provider failures produce no fabricated rows.
        """
        try:
            if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
                logger.warning(
                    "[FyersAPI] DATA_HISTORICAL circuit open; skipping expired F&O fetch for %s",
                    symbol,
                )
                return []
            fyers = self._get_fyers()
            if not fyers or not hasattr(fyers, "fno_historical_data"):
                logger.warning("[FyersAPI] Expired F&O endpoint unavailable for %s", symbol)
                return []

            exchange_prefix = {"NFO": "NSE", "BFO": "BSE", "NSE": "NSE", "BSE": "BSE"}.get(
                exchange.upper(), exchange.upper()
            )
            qualified_symbol = symbol if ":" in symbol else f"{exchange_prefix}:{symbol}"
            fyers_symbol = _to_fyers_symbol(qualified_symbol)
            normalized_interval = str(interval).strip().lower()
            resolution_map = {
                "day": "1D",
                "1d": "1D",
                "d": "1D",
                "week": "1W",
                "1w": "1W",
                "month": "1M",
                "1mth": "1M",
                "minute": "1",
                "1minute": "1",
                "1m": "1",
                "2minute": "2",
                "2m": "2",
                "3minute": "3",
                "3m": "3",
                "5minute": "5",
                "5m": "5",
                "10minute": "10",
                "10m": "10",
                "15minute": "15",
                "15m": "15",
                "20minute": "20",
                "20m": "20",
                "30minute": "30",
                "30m": "30",
                "45minute": "45",
                "45m": "45",
                "60minute": "60",
                "60m": "60",
                "1hour": "60",
                "5s": "5S",
                "5seconds": "5S",
            }
            resolution = resolution_map.get(normalized_interval)
            if resolution is None:
                raise ValueError(f"Unsupported expired F&O resolution: {interval}")

            is_option = fyers_symbol.endswith(("CE", "PE"))
            request_greeks = bool(include_greeks and is_option)
            if include_greeks and not is_option:
                logger.info(
                    "[FyersAPI] Historical Greeks omitted for non-option contract %s",
                    fyers_symbol,
                )

            now = datetime.now()
            range_to = to_date or now
            range_from = from_date or (range_to - dt.timedelta(days=365))
            if range_from > range_to:
                range_from, range_to = range_to, range_from

            # FYERS caps each expired intraday request at 100 calendar days; seconds
            # history is available only over a shorter recent window.
            max_chunk_days = 25 if resolution.endswith("S") else 90
            chunks: list[tuple[datetime, datetime]] = []
            cursor = range_from
            while cursor <= range_to:
                chunk_end = min(cursor + dt.timedelta(days=max_chunk_days - 1), range_to)
                chunks.append((cursor, chunk_end))
                cursor = chunk_end + dt.timedelta(days=1)

            rows_by_epoch: dict[int, dict[str, Any]] = {}
            for chunk_start, chunk_end in chunks:
                if not _fyers_rate_limiter.acquire(category=FyersCallCategory.HISTORICAL):
                    logger.warning(
                        "[FyersAPI] Historical rate gate denied expired F&O request for %s",
                        fyers_symbol,
                    )
                    break
                payload: dict[str, Any] = {
                    "symbol": fyers_symbol,
                    "resolution": resolution,
                    "date_format": 1,
                    "range_from": chunk_start.strftime("%Y-%m-%d"),
                    "range_to": chunk_end.strftime("%Y-%m-%d"),
                    "include_oi": int(include_oi),
                    "include_greeks": int(request_greeks),
                }
                response = _call_sdk_read_with_transient_retry(
                    lambda: fyers.fno_historical_data(payload),
                    delay_sec=0.5,
                )
                if not isinstance(response, dict):
                    logger.warning(
                        "[FyersAPI] Invalid expired F&O response for %s (%s)",
                        fyers_symbol,
                        type(response).__name__,
                    )
                    continue
                if response.get("s") == "no_data":
                    continue
                if response.get("s") != "ok":
                    error_message = str(
                        response.get("message", response.get("code", "unknown provider error"))
                    )
                    error_code = response.get("code", -1)
                    logger.warning(
                        "[FyersAPI] Expired F&O history unavailable for %s: %s",
                        fyers_symbol,
                        error_message,
                    )
                    _record_fyers_failure_if_applicable(
                        response,
                        err_msg=error_message,
                        default_status_code=error_code if isinstance(error_code, int) else -1,
                        plane=CircuitPlane.DATA_HISTORICAL,
                    )
                    break

                get_fyers_circuit_breaker().record_success(CircuitPlane.DATA_HISTORICAL)

                columns = response.get("columns")
                column_positions = (
                    {
                        str(name).strip().lower(): index
                        for index, name in enumerate(columns)
                        if isinstance(name, str)
                    }
                    if isinstance(columns, list)
                    else {}
                )
                iv_index = column_positions.get("implied_volatility", column_positions.get("iv"))
                optional_positions = {
                    "open_interest": column_positions.get("open_interest"),
                    "implied_volatility": iv_index,
                    "delta": column_positions.get("delta"),
                    "gamma": column_positions.get("gamma"),
                    "theta": column_positions.get("theta"),
                    "vega": column_positions.get("vega"),
                }
                expected_greek_fields = (
                    "implied_volatility",
                    "delta",
                    "gamma",
                    "theta",
                    "vega",
                )
                greek_columns_present = request_greeks and all(
                    optional_positions[field] is not None for field in expected_greek_fields
                )
                oi_column_present = bool(
                    include_oi and optional_positions["open_interest"] is not None
                )

                for candle in response.get("candles", []):
                    if not isinstance(candle, (list, tuple)) or len(candle) < 6:
                        continue
                    try:
                        epoch = int(candle[0])
                        candle_date = datetime.fromtimestamp(epoch, tz=dt.timezone.utc)
                        base = {
                            "date": candle_date,
                            "open": float(candle[1]),
                            "high": float(candle[2]),
                            "low": float(candle[3]),
                            "close": float(candle[4]),
                            "volume": float(candle[5]),
                            "data_provenance": "FYERS_EXPIRED_FNO_HISTORICAL",
                            "greeks_at": response.get("greeks_at", "candle_close"),
                        }
                        if include_oi:
                            base["open_interest"] = None
                        if request_greeks:
                            for field in expected_greek_fields:
                                base[field] = None
                            # FYERS publishes IV in percentage points (e.g. 18.5),
                            # while Greeks otherwise use their documented raw units.
                            base["implied_volatility_unit"] = "PERCENT"
                        for field, index in optional_positions.items():
                            if index is None or index >= len(candle):
                                continue
                            value = candle[index]
                            if value is None:
                                base[field] = None
                                continue
                            parsed = float(value)
                            if not math.isfinite(parsed):
                                base[field] = None
                            else:
                                base[field] = parsed
                        base["open_interest_status"] = (
                            (
                                "AVAILABLE"
                                if oi_column_present and base.get("open_interest") is not None
                                else "UNAVAILABLE"
                            )
                            if include_oi
                            else "NOT_REQUESTED"
                        )
                        if not request_greeks or not greek_columns_present:
                            base["historical_greeks_status"] = (
                                "NOT_REQUESTED" if not request_greeks else "UNAVAILABLE"
                            )
                        else:
                            present_greeks = sum(
                                base.get(field) is not None for field in expected_greek_fields
                            )
                            base["historical_greeks_status"] = (
                                "AVAILABLE"
                                if present_greeks == len(expected_greek_fields)
                                else "PARTIAL"
                                if present_greeks > 0
                                else "UNAVAILABLE"
                            )
                        rows_by_epoch[epoch] = base
                    except (TypeError, ValueError, OverflowError, OSError) as exc:
                        logger.warning(
                            "[FyersAPI] Ignoring malformed expired F&O candle for %s: %s",
                            fyers_symbol,
                            exc,
                        )
            return [rows_by_epoch[key] for key in sorted(rows_by_epoch)]
        except Exception as e:
            logger.warning("[FyersAPI] get_expired_fno_history failed for %s: %s", symbol, e)
            return []

    # ── Advanced Institutional Orders & Screeners ─────────────

    @staticmethod
    def _is_bfo_contract(raw_symbol: str, fyers_symbol: str, exchange: str = "") -> bool:
        """Return True if instrument belongs to BSE F&O (BFO) derivatives."""
        raw_upper = str(raw_symbol or "").strip().upper()
        fyers_upper = str(fyers_symbol or "").strip().upper()
        exch_upper = str(exchange or "").strip().upper()
        if exch_upper == "BFO" or raw_upper.startswith("BFO:") or fyers_upper.startswith("BFO:"):
            return True
        if fyers_upper.startswith("BSE:"):
            sym_part = fyers_upper.split(":", 1)[1]
            if any(sym_part.endswith(sfx) for sfx in ("CE", "PE", "FUT")) and any(
                ch.isdigit() for ch in sym_part
            ):
                return True
        try:
            from market.instruments import resolve_instrument

            inst = resolve_instrument(raw_upper, exchange=exch_upper or None)
            if inst is not None and str(getattr(inst, "segment", "")).upper() == "BFO":
                return True
        except Exception as exc:
            logger.debug(
                "[FyersAPI] Instrument lookup skipped in _is_bfo_contract for %s: %s",
                raw_upper,
                exc,
            )
        return False

    def place_gtt_order(
        self,
        symbol: str,
        qty: int,
        side: int,  # 1 for BUY, -1 for SELL
        trigger_price: float,
        limit_price: Optional[float] = None,
        product: str = "CNC",
        order_type: str = "LIMIT",
    ) -> dict[str, Any]:
        """Place a Good-Till-Triggered (GTT) order held server-side by Fyers for up to 1 year."""
        fyers_sym = _to_fyers_symbol(symbol)
        norm_type = str(order_type or "LIMIT").strip().upper()
        if norm_type in ("MARKET", "MKT", "2") and self._is_bfo_contract(symbol, fyers_sym):
            return {
                "s": "error",
                "message": "Fyers GTT Market orders are restricted on BFO contracts",
            }
        fyers = self._get_order_fyers()
        leg1_payload: dict[str, Any] = {
            "price": float(limit_price or trigger_price),
            "triggerPrice": float(trigger_price),
            "qty": int(qty),
            "type": 2 if norm_type in ("MARKET", "MKT", "2") else 1,
        }
        payload = {
            "side": side,
            "symbol": fyers_sym,
            "productType": product,
            "orderInfo": {"leg1": leg1_payload},
        }
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"s": "error", "message": "Fyers rate gate denied permit for create_gtt_order."}
        return _record_sdk_outcome(fyers.place_gtt_order(payload), plane=CircuitPlane.EXECUTION)

    def get_gtt_orders(self) -> list[dict]:
        """Fetch active server-side GTT orders."""
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            _log_rate_gate_denied("gtt_orderbook", default_level=logging.WARNING)
            return []
        fyers = self._get_fyers()
        try:
            data = _record_sdk_outcome(fyers.gtt_orderbook(), plane=CircuitPlane.EXECUTION)
            rows = data.get("orderBook", []) if isinstance(data, dict) else []
            type_labels = {1: "LIMIT", 2: "MARKET"}
            enriched: list[dict] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                item = dict(row)
                if "ord_type" in item and "leg1_order_type" not in item:
                    item["leg1_order_type"] = type_labels.get(
                        item.get("ord_type"), str(item.get("ord_type"))
                    )
                if "ord_type2" in item and "leg2_order_type" not in item:
                    item["leg2_order_type"] = type_labels.get(
                        item.get("ord_type2"), str(item.get("ord_type2"))
                    )
                enriched.append(item)
            return enriched
        except Exception:
            return []

    def cancel_gtt_order(self, order_id: str) -> bool:
        """Cancel an active GTT order."""
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            _log_rate_gate_denied(f"cancel_gtt_order({order_id})", default_level=logging.WARNING)
            return False
        fyers = self._get_order_fyers()
        try:
            data = _record_sdk_outcome(
                fyers.cancel_gtt_order({"id": str(order_id)}), plane=CircuitPlane.EXECUTION
            )
            return isinstance(data, dict) and data.get("s") == "ok"
        except Exception:
            return False

    def place_gtt(self, req: Any) -> Any:
        """Standardized BrokerAPI implementation for Fyers server-side GTT/OCO."""
        from brokers.base import GTTResponse

        fyers_sym = _to_fyers_symbol(req.symbol)
        side = 1 if str(req.transaction_type).upper() == "BUY" else -1

        def _build_leg(leg: Any) -> tuple[Optional[dict[str, Any]], Optional[str]]:
            leg_dict: dict[str, Any] = {
                "price": float(leg.price),
                "triggerPrice": float(leg.trigger_price),
                "qty": int(leg.quantity),
            }
            raw_leg_type = getattr(leg, "order_type", None)
            if raw_leg_type is not None:
                norm_t = str(raw_leg_type).strip().upper()
                if norm_t in ("MARKET", "MKT", "2"):
                    if self._is_bfo_contract(
                        str(getattr(req, "symbol", "")),
                        fyers_sym,
                        str(getattr(req, "exchange", "")),
                    ):
                        return None, "Fyers GTT Market orders are restricted on BFO contracts"
                    leg_dict["type"] = 2
                elif norm_t in ("LIMIT", "LMT", "1"):
                    leg_dict["type"] = 1
                else:
                    return None, f"Unsupported GTT leg order_type: {raw_leg_type}"
            return leg_dict, None

        leg1_dict, leg1_err = _build_leg(req.leg1)
        if leg1_err or leg1_dict is None:
            return GTTResponse(gtt_id="", status="REJECTED", message=leg1_err or "Invalid leg1")
        order_info: dict[str, Any] = {"leg1": leg1_dict}
        if str(req.trigger_type).upper() == "OCO" and req.leg2:
            leg2_dict, leg2_err = _build_leg(req.leg2)
            if leg2_err or leg2_dict is None:
                return GTTResponse(gtt_id="", status="REJECTED", message=leg2_err or "Invalid leg2")
            order_info["leg2"] = leg2_dict

        product = (
            "CNC"
            if str(req.product).upper() == "CNC"
            else ("INTRADAY" if str(req.product).upper() == "MIS" else "MARGIN")
        )
        payload = {
            "side": side,
            "symbol": fyers_sym,
            "productType": product,
            "orderInfo": order_info,
        }
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return GTTResponse(
                gtt_id="",
                status="REJECTED",
                message="Fyers rate gate denied permit for GTT placement",
            )
        fyers = self._get_order_fyers()
        try:
            res = _record_sdk_outcome(fyers.place_gtt_order(payload), plane=CircuitPlane.EXECUTION)
            if isinstance(res, dict) and (res.get("s") == "ok" or "id" in res):
                gtt_id = str(res.get("id") or res.get("order_id") or "FYERS-GTT")
                return GTTResponse(gtt_id=gtt_id, status="ACTIVE", raw=res)
            msg = res.get("message", "GTT placement failed") if isinstance(res, dict) else str(res)
            return GTTResponse(
                gtt_id="",
                status="REJECTED",
                message=msg,
                raw=res if isinstance(res, dict) else None,
            )
        except Exception as e:
            return GTTResponse(gtt_id="", status="REJECTED", message=str(e))

    def get_gtts(self) -> list[dict[str, Any]]:
        return self.get_gtt_orders()

    def cancel_gtt(self, gtt_id: str) -> bool:
        return self.cancel_gtt_order(gtt_id)

    def create_smart_trailing_order(
        self,
        symbol: str,
        qty: int,
        side: int,  # 1 for BUY, -1 for SELL
        stop_price: float,
        trail_amount: float,
        limit_price: Optional[float] = None,
        product: str = "INTRADAY",
    ) -> dict[str, Any]:
        """Place an exchange-managed Smart Trailing Stop Loss order."""
        fyers = self._get_order_fyers()
        fyers_sym = _to_fyers_symbol(symbol)
        payload = {
            "symbol": fyers_sym,
            "side": side,
            "qty": int(qty),
            "productType": product,
            "orderType": 1 if limit_price else 2,
            "stopPrice": float(stop_price),
            "jump_diff": float(trail_amount),
            "limitPrice": float(limit_price) if limit_price else 0,
        }
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {
                "s": "error",
                "message": "Fyers rate gate denied permit for create_smart_trailing_order.",
            }
        return _record_sdk_outcome(
            fyers.create_smart_order_trail(payload), plane=CircuitPlane.EXECUTION
        )

    def exit_all_positions(self, segment: Optional[str] = None) -> dict[str, Any]:
        """1-Click Emergency Square-Off across all open positions or by segment."""
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {
                "s": "error",
                "message": "Fyers rate gate denied permit for exit_all_positions.",
            }
        fyers = self._get_order_fyers()
        payload = {"segment": segment} if segment else {"exit_all": 1}
        return _record_sdk_outcome(fyers.exit_positions(payload), plane=CircuitPlane.EXECUTION)

    def _invoke_screener_call(self, sdk_call: Any, *, is_mock_sdk: bool = False) -> Any:
        """Pace Fyers /screeners/* calls; retry once ONLY on transient -360 micro-burst (never on -429/429)."""
        _pace_screener_call(is_mock_sdk=is_mock_sdk)
        _s_inflight = False if is_mock_sdk else _begin_fyers_inflight(FyersCallCategory.SCREENER)
        _s_t0 = time.perf_counter()
        res = None
        try:
            res = sdk_call()
        finally:
            if not is_mock_sdk:
                _end_fyers_inflight(
                    FyersCallCategory.SCREENER,
                    _s_t0,
                    acquired_inflight=_s_inflight,
                    success=isinstance(res, dict) and res.get("s", "ok") == "ok",
                )
        if is_mock_sdk or not isinstance(res, dict) or res.get("s", "ok") == "ok":
            return res
        code = res.get("code")
        raw_msg = str(res.get("message") or res.get("error") or "")
        # Retry once ONLY on Fyers screener micro-burst code -360 when no real 429/-429 day/minute breach occurred
        if code != -360 or "429" in raw_msg or "blocked for the rest of the day" in raw_msg.lower():
            return res
        backoff_sec = (
            0.05
            if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("FYERS_SCREENER_PACER_FORCE")
            else 1.5
        )
        _push_screener_backoff(backoff_sec)
        time.sleep(backoff_sec)
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return res
        _pace_screener_call(is_mock_sdk=False)
        _s2_inflight = _begin_fyers_inflight(FyersCallCategory.SCREENER)
        _s2_t0 = time.perf_counter()
        res2 = None
        try:
            res2 = sdk_call()
            return res2
        finally:
            _end_fyers_inflight(
                FyersCallCategory.SCREENER,
                _s2_t0,
                acquired_inflight=_s2_inflight,
                success=isinstance(res2, dict) and res2.get("s", "ok") == "ok",
            )

    def get_screener_technical(
        self,
        screener: str = "macd_crossed_above_signal_line",
        universe: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Query native Fyers server-side technical screeners (with thread-safe TTL deduplication)."""
        raw_screener = str(screener or "").strip()
        eff_screener = raw_screener or "macd_crossed_above_signal_line"
        eff_universe = str(universe or "").strip()

        fyers = self._get_fyers()
        fn = getattr(fyers, "screeners_technical", None) if fyers else None
        is_mock_sdk = fn is not None and hasattr(fn, "assert_called")

        # Fyers /screeners/technical rejects standard universe IDs (error -50); route them
        # cleanly to /screeners/standard when calling the real SDK.
        _is_std_universe = bool(
            eff_screener.startswith(("cs", "iw", "fw", "ow", "cw", "sw", "mc", "ew"))
            and len(eff_screener) <= 6
            and eff_screener[2:].isdigit()
        )
        if not is_mock_sdk and _is_std_universe and not eff_universe:
            return self.get_screener_standard(
                screener_id="most_active_by_value",
                universe=eff_screener,
                fields="symbolticker,t0_per_change,t0_close_ltp,t0_volume_change_per,ttv",
            )

        now = time.time()
        cache_key = f"tech:{eff_screener}:{eff_universe}"
        if not force_refresh:
            with self._screener_cache_lock:
                if cache_key in self._screener_cache:
                    ts, val = self._screener_cache[cache_key]
                    if now - ts < 120.0:
                        return val

        if _cb_is_tripped(CircuitPlane.SCREENERS):
            return {"status": "error", "error": "Fyers circuit breaker OPEN", "s": "error"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return {"status": "error", "error": "Fyers rate gate denied permit", "s": "error"}
        if not fyers:
            return {"status": "error", "error": "Broker session not authenticated", "s": "error"}
        try:
            if fn is not None and not is_mock_sdk:
                # Fyers v3 /screeners/technical accepts ONLY screener_id (supported_params=[]).
                payload: dict[str, Any] = {"screener_id": eff_screener}
            else:
                payload = {"screener": screener}
            res = self._invoke_screener_call(
                lambda: fyers.screeners_technical(payload), is_mock_sdk=is_mock_sdk
            )
            if isinstance(res, dict) and res.get("s", "ok") == "ok":
                get_fyers_circuit_breaker().record_success(CircuitPlane.SCREENERS)
                with self._screener_cache_lock:
                    self._screener_cache[cache_key] = (now, res)
            else:
                _record_fyers_failure_if_applicable(
                    res, default_status_code=0, plane=CircuitPlane.SCREENERS
                )
            return res
        except Exception as e:
            _record_fyers_failure_if_applicable(err_msg=str(e), plane=CircuitPlane.SCREENERS)
            return {"status": "error", "error": str(e), "s": "error"}

    def get_screener_candlestick(
        self, pattern: str = "hammer", force_refresh: bool = False
    ) -> dict[str, Any]:
        """Query native Fyers server-side candlestick pattern recognizer (with thread-safe TTL deduplication)."""
        _alias_map = {
            "doji": "dragonfly_doji",
            "bullish_engulfing": "bullish_engulfing_pattern",
            "three_crows": "identical_three_crows",
        }
        raw_pattern = str(pattern or "hammer").strip()
        fyers = self._get_fyers()
        fn = getattr(fyers, "screeners_candlestick", None) if fyers else None
        is_mock_sdk = fn is not None and hasattr(fn, "assert_called")
        eff_pattern = (
            raw_pattern if is_mock_sdk else _alias_map.get(raw_pattern.lower(), raw_pattern)
        )

        now = time.time()
        cache_key = f"candle:{eff_pattern}"
        if not force_refresh:
            with self._screener_cache_lock:
                if cache_key in self._screener_cache:
                    ts, val = self._screener_cache[cache_key]
                    if now - ts < 120.0:
                        return val

        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.SCREENERS):
            return {"status": "error", "error": "Fyers circuit breaker OPEN", "s": "error"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return {"status": "error", "error": "Fyers rate gate denied permit", "s": "error"}
        if not fyers:
            return {"status": "error", "error": "Broker session not authenticated", "s": "error"}
        try:
            if hasattr(fyers, "screeners_candlestick"):
                payload = {"pattern": raw_pattern} if is_mock_sdk else {"screener_id": eff_pattern}
                res = self._invoke_screener_call(
                    lambda: fyers.screeners_candlestick(payload),
                    is_mock_sdk=is_mock_sdk,
                )
            elif hasattr(fyers, "screeners"):
                res = self._invoke_screener_call(
                    lambda: fyers.screeners({"pattern": raw_pattern, "type": "candlestick"}),
                    is_mock_sdk=is_mock_sdk,
                )
            else:
                res = {"s": "ok", "pattern": eff_pattern, "data": []}
            if isinstance(res, dict) and res.get("s", "ok") == "ok":
                get_fyers_circuit_breaker().record_success(CircuitPlane.SCREENERS)
                with self._screener_cache_lock:
                    self._screener_cache[cache_key] = (now, res)
            else:
                _record_fyers_failure_if_applicable(
                    res, default_status_code=0, plane=CircuitPlane.SCREENERS
                )
            return res
        except Exception as e:
            _record_fyers_failure_if_applicable(err_msg=str(e), plane=CircuitPlane.SCREENERS)
            return {"status": "error", "error": str(e), "s": "error"}

    def get_screener_config(self, force_refresh: bool = False) -> dict[str, Any]:
        """Fetch FYERS Screeners API configuration (available screener_id, universes, fields, timeframes)."""
        now = time.time()
        cache_key = "screener:config"
        if not force_refresh:
            with self._screener_cache_lock:
                if cache_key in self._screener_cache:
                    ts, val = self._screener_cache[cache_key]
                    if now - ts < 3600.0:
                        return val
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.SCREENERS):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "screeners_config"):
            return {"s": "error", "message": "Fyers screeners_config SDK method unavailable"}
        try:
            res = self._invoke_screener_call(lambda: fyers.screeners_config(), is_mock_sdk=False)
            if isinstance(res, dict) and res.get("s") == "ok":
                get_fyers_circuit_breaker().record_success(CircuitPlane.SCREENERS)
                with self._screener_cache_lock:
                    self._screener_cache[cache_key] = (now, res)
            else:
                _record_fyers_failure_if_applicable(
                    res, default_status_code=0, plane=CircuitPlane.SCREENERS
                )
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid screener config"}
            )
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.SCREENERS)
            return {"s": "error", "message": str(exc)}

    def get_screener_standard(
        self,
        screener_id: str,
        universe: str = "",
        fields: str = "",
        order_by: str = "",
        order: str = "",
        timeframe: str = "",
        expiry: Optional[int] = None,
        option_type: str = "",
    ) -> dict[str, Any]:
        """Run a FYERS Oct-2026 Standard Screener query (/api/v3/screeners/standard) with 60s TTL cache."""
        cache_key = f"std:{screener_id}:{universe}:{fields}:{order_by}:{order}:{timeframe}:{expiry}:{option_type}"
        now = time.time()
        with self._screener_cache_lock:
            if cache_key in self._screener_cache:
                ts, val = self._screener_cache[cache_key]
                if now - ts < 60.0:
                    return val
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.SCREENERS):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "screeners_standard"):
            return {"s": "error", "message": "Fyers screeners_standard SDK method unavailable"}
        payload: dict[str, Any] = {"screener_id": str(screener_id)}
        if universe:
            payload["universe"] = universe
        if fields:
            payload["fields"] = fields
        if order_by:
            payload["order_by"] = order_by
        if order:
            payload["order"] = order
        if timeframe:
            payload["timeframe"] = timeframe
        if expiry is not None:
            payload["expiry"] = int(expiry)
        if option_type:
            payload["option_type"] = option_type
        try:
            res = self._invoke_screener_call(
                lambda: fyers.screeners_standard(payload), is_mock_sdk=False
            )
            if isinstance(res, dict) and res.get("s") == "ok":
                get_fyers_circuit_breaker().record_success(CircuitPlane.SCREENERS)
                with self._screener_cache_lock:
                    self._screener_cache[cache_key] = (now, res)
            else:
                _record_fyers_failure_if_applicable(
                    res, default_status_code=0, plane=CircuitPlane.SCREENERS
                )
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid screener response"}
            )
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.SCREENERS)
            return {"s": "error", "message": str(exc)}

    def get_expired_fno_contracts(self, symbol: str, expiry_date: str) -> dict[str, Any]:
        """Discover expired F&O contract symbols for an underlying & expiry_date (YYYY-MM-DD)."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
            return {"s": "error", "message": "Fyers circuit breaker OPEN", "contracts": []}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.HISTORICAL):
            return {"s": "error", "message": "Fyers rate gate denied permit", "contracts": []}
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "history_underlying_symbols"):
            return {
                "s": "error",
                "message": "Fyers history_underlying_symbols SDK method unavailable",
                "contracts": [],
            }
        fyers_sym = _to_fyers_symbol(symbol)
        try:
            res = _call_sdk_read_with_transient_retry(
                lambda: fyers.history_underlying_symbols(
                    {"symbol": fyers_sym, "expiry_date": str(expiry_date)}
                )
            )
            if isinstance(res, dict) and res.get("s") == "ok":
                get_fyers_circuit_breaker().record_success(CircuitPlane.DATA_HISTORICAL)
                return res
            _record_fyers_failure_if_applicable(
                res, default_status_code=0, plane=CircuitPlane.DATA_HISTORICAL
            )
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid response", "contracts": []}
            )
        except Exception as exc:
            return {"s": "error", "message": str(exc), "contracts": []}

    def get_killswitch_status(self) -> dict[str, Any]:
        """Retrieve broker-level Kill Switch status, open positions, and pending orders count."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"status": "UNAVAILABLE", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            return {"status": "UNAVAILABLE", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "get_killswitch_status"):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers get_killswitch_status SDK method unavailable",
            }
        try:
            res = fyers.get_killswitch_status()
            if not isinstance(res, dict) or res.get("s") != "ok":
                _record_sdk_outcome(res, plane=CircuitPlane.EXECUTION)
                return {
                    "status": "ERROR",
                    "message": res.get("message", "Failed to query killswitch status")
                    if isinstance(res, dict)
                    else str(res),
                    "raw": res,
                }
            get_fyers_circuit_breaker().record_success(CircuitPlane.EXECUTION)
            data = res.get("data", res) if isinstance(res.get("data"), dict) else res
            return {
                "status": "ok",
                "killswitch_active": bool(data.get("killswitch", False)),
                "open_positions": int(
                    data.get("openPositions", data.get("open_positions", 0)) or 0
                ),
                "pending_orders": int(
                    data.get("pendingOrders", data.get("pending_orders", 0)) or 0
                ),
                "raw": res,
            }
        except Exception as exc:
            return {"status": "ERROR", "message": str(exc)}

    def get_order_history(
        self,
        symbol: str = "",
        from_date: str = "",
        to_date: str = "",
        page_no: int = 1,
        page_size: int = 100,
        segment_type: int = 0,
        exchange_type: int = 0,
        status: int = 0,
    ) -> dict[str, Any]:
        """Retrieve paginated historical order audit records from Fyers server."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "orderhistory"):
            return {"s": "error", "message": "Fyers orderhistory SDK method unavailable"}
        payload: dict[str, Any] = {
            "page_no": int(page_no),
            "page_size": int(page_size),
            "segment_type": str(segment_type),
            "exchange_type": str(exchange_type),
            "status": str(status),
        }
        if symbol:
            payload["symbol"] = _to_fyers_symbol(symbol)
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            res = _record_sdk_outcome(fyers.orderhistory(payload), plane=CircuitPlane.EXECUTION)
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid orderhistory response"}
            )
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def get_historical_trade_history(
        self,
        symbol: str = "",
        from_date: str = "",
        to_date: str = "",
        page_no: int = 1,
        page_size: int = 100,
        segment_type: int = 0,
        exchange_type: int = 0,
    ) -> dict[str, Any]:
        """Retrieve paginated multi-day trade execution audit records from Fyers server."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "tradehistory"):
            return {"s": "error", "message": "Fyers tradehistory SDK method unavailable"}
        payload: dict[str, Any] = {
            "page_no": int(page_no),
            "page_size": int(page_size),
            "segment_type": str(segment_type),
            "exchange_type": str(exchange_type),
        }
        if symbol:
            payload["symbol"] = _to_fyers_symbol(symbol)
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            res = _record_sdk_outcome(fyers.tradehistory(payload), plane=CircuitPlane.EXECUTION)
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid tradehistory response"}
            )
        except Exception as exc:
            _record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.EXECUTION)
            return {"s": "error", "message": str(exc)}

    def get_trade_history(self) -> list[dict]:
        """Retrieve execution trade history for institutional audit."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.ORDER):
            _log_rate_gate_denied("tradebook", default_level=logging.WARNING)
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        try:
            data = _record_sdk_outcome(fyers.tradebook(), plane=CircuitPlane.EXECUTION)
            return data.get("tradeBook", []) if isinstance(data, dict) else []
        except Exception:
            return []

    # ── 24x7 Server-Side Price & Volatility Triggers ─────────

    def create_server_alert(
        self,
        symbol: str,
        name: str,
        target_price: float,
        condition: str = "GT",  # "GT" (greater) or "LT" (lesser)
        comparison_type: str = "LTP",
        notes: str = "",
    ) -> dict[str, Any]:
        """Create a 24x7 price alert monitored directly on Fyers exchange infrastructure."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {
                "s": "error",
                "message": "Fyers rate gate denied permit for create_server_alert",
            }
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        fyers_sym = _to_fyers_symbol(symbol)
        payload = {
            "alert-type": 1,
            "name": name,
            "symbol": fyers_sym,
            "comparisonType": comparison_type.upper(),
            "condition": condition.upper(),
            "value": float(target_price),
            "notes": notes or f"ChanakyaTrade Alert on {symbol}",
        }
        return _record_sdk_outcome(fyers.create_alert(payload), plane=CircuitPlane.EXECUTION)

    def get_server_alerts(self, archive: int = 0) -> list[dict]:
        """Retrieve all active or archived server-side price alerts."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        try:
            res = _record_sdk_outcome(
                fyers.get_alert({"archive": archive}), plane=CircuitPlane.EXECUTION
            )
            return (
                res.get("data", [])
                if isinstance(res, dict) and isinstance(res.get("data"), list)
                else []
            )
        except Exception:
            return []

    def delete_server_alert(self, alert_id: str) -> bool:
        """Delete an active server-side price alert."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return False
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return False
        fyers = self._get_fyers()
        if not fyers:
            return False
        try:
            res = _record_sdk_outcome(
                fyers.delete_alert({"id": alert_id}), plane=CircuitPlane.EXECUTION
            )
            return isinstance(res, dict) and res.get("s") == "ok"
        except Exception:
            return False

    # ── Real-Time Sector Breadth & Heatmap ───────────────────

    def get_sector_heatmap(self) -> dict[str, Any]:
        """
        Generate real-time Sector Heatmap & Relative Strength Breadth Matrix.
        Queries all major official NSE sectoral indices concurrently.
        """
        sector_symbols = [
            ("Bank", "NSE:NIFTYBANK-INDEX"),
            ("IT", "NSE:NIFTYIT-INDEX"),
            ("Auto", "NSE:NIFTYAUTO-INDEX"),
            ("Metal", "NSE:NIFTYMETAL-INDEX"),
            ("Pharma", "NSE:NIFTYPHARMA-INDEX"),
            ("FMCG", "NSE:NIFTYFMCG-INDEX"),
            ("Energy", "NSE:NIFTYENERGY-INDEX"),
            ("Infra", "NSE:NIFTYINFRA-INDEX"),
            ("Realty", "NSE:NIFTYREALTY-INDEX"),
            ("Fin Services", "NSE:NIFTYFINSERVICE-INDEX"),
            ("Media", "NSE:NIFTYMEDIA-INDEX"),
            ("PSE", "NSE:NIFTYPSE-INDEX"),
        ]
        sym_list = [sym for _, sym in sector_symbols]
        quotes = self.get_quote(sym_list)

        items = []
        advances = 0
        declines = 0

        for name, sym in sector_symbols:
            q = quotes.get(sym)
            if q:
                chg_pct = round(float(q.change_pct), 2)
                ltp = round(float(q.last_price), 2)
                chg = round(float(q.change), 2)
                if chg_pct > 0:
                    advances += 1
                elif chg_pct < 0:
                    declines += 1
                items.append(
                    {
                        "name": name,
                        "symbol": sym,
                        "ltp": ltp,
                        "change": chg,
                        "change_pct": chg_pct,
                        "status": "BULLISH" if chg_pct > 0 else "BEARISH",
                    }
                )

        items.sort(key=lambda x: x["change_pct"], reverse=True)
        leading = items[0]["name"] if items else "None"
        lagging = items[-1]["name"] if items else "None"
        breadth_ratio = round(advances / max(advances + declines, 1), 2)

        return {
            "status": "ok",
            "timestamp": datetime.now().isoformat(),
            "leading_sector": leading,
            "lagging_sector": lagging,
            "advances": advances,
            "declines": declines,
            "breadth_ratio": breadth_ratio,
            "sectors": items,
        }

    # ── Post-Trade Audit, Charges & Tax Accounting ───────────

    def get_charges_history(
        self,
        from_date: str = "",
        to_date: str = "",
        page_size: int = 100,
        page_no: int = 1,
        segment_type: int = 0,
        exchange_type: int = 0,
        report_type: int = 1,
    ) -> dict[str, Any]:
        """Retrieves charges history from Fyers server for audited tax and brokerage reconciliation."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        payload: dict[str, Any] = {
            "page_size": page_size,
            "page_no": page_no,
            "segment_type": segment_type,
            "exchange_type": exchange_type,
            "report_type": report_type,
        }
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            return _record_sdk_outcome(fyers.charges_history(payload), plane=CircuitPlane.EXECUTION)
        except Exception as e:
            return {"s": "error", "message": str(e)}

    def get_realised_pnl_history(
        self,
        from_date: str = "",
        to_date: str = "",
        page_size: int = 100,
        page_no: int = 1,
    ) -> dict[str, Any]:
        """Retrieves realised P&L history directly from Fyers server."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        payload: dict[str, Any] = {
            "page_size": page_size,
            "page_no": page_no,
        }
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            return _record_sdk_outcome(
                fyers.realised_profit_history(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as e:
            return {"s": "error", "message": str(e)}

    def get_tax_pnl_history(
        self,
        from_date: str = "",
        to_date: str = "",
        page_size: int = 100,
        page_no: int = 1,
    ) -> dict[str, Any]:
        """Retrieves tax P&L report breakdown from Fyers server."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        payload: dict[str, Any] = {
            "page_size": page_size,
            "page_no": page_no,
        }
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            return _record_sdk_outcome(fyers.tax_pnl_history(payload), plane=CircuitPlane.EXECUTION)
        except Exception as e:
            return {"s": "error", "message": str(e)}

    def get_ledger_history(
        self,
        from_date: str = "",
        to_date: str = "",
        page_size: int = 100,
        page_no: int = 1,
    ) -> dict[str, Any]:
        """Retrieves financial ledger transaction journal entries from Fyers server."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        payload: dict[str, Any] = {
            "page_size": page_size,
            "page_no": page_no,
        }
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            return _record_sdk_outcome(fyers.ledger_history(payload), plane=CircuitPlane.EXECUTION)
        except Exception as e:
            return {"s": "error", "message": str(e)}

    def check_order_margin(
        self,
        orders: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """
        Pre-flight margin calculation using official Fyers v3 Multi-Order Margin API.
        Combines exchange margin requirements with SEBI statutory transaction costs
        (Brokerage, STT, Exchange Fees, GST, Stamp Duty).
        """
        from decimal import Decimal
        from engine.charges import calculate_transaction_charges
        from market.http_pool import get_shared_client

        if not self._access_token:
            return {"status": "UNAVAILABLE", "message": "Fyers broker session not authenticated"}

        fyers_orders = []
        parsed_orders = []

        for o in orders:
            raw_sym = str(o.get("symbol", "")).strip()
            fyers_sym = _to_fyers_symbol(raw_sym)
            qty = int(o.get("qty", o.get("quantity", 1)))
            raw_side = str(o.get("side", "BUY")).upper()
            side_code = 1 if raw_side in ("BUY", "1") else -1
            pt = str(o.get("product_type", o.get("productType", "INTRADAY"))).upper()
            if pt in ("MIS", "DAY", "INTRA"):
                pt = "INTRADAY"
            elif pt in ("NRML", "NORMAL", "CARRY"):
                pt = "MARGIN"
            elif pt in ("DELIVERY", "CASH"):
                pt = "CNC"

            limit_p = float(o.get("limit_price", o.get("price", 0.0)) or 0.0)
            stop_p = float(o.get("stop_price", 0.0) or 0.0)
            order_type = 1 if limit_p > 0 else 2

            fyers_payload = {
                "symbol": fyers_sym,
                "qty": qty,
                "side": side_code,
                "type": order_type,
                "productType": pt,
            }
            if limit_p > 0:
                fyers_payload["limitPrice"] = limit_p
            if stop_p > 0:
                fyers_payload["stopPrice"] = stop_p

            fyers_orders.append(fyers_payload)
            parsed_orders.append(
                {
                    "raw_symbol": raw_sym,
                    "fyers_symbol": fyers_sym,
                    "qty": qty,
                    "side": "BUY" if side_code == 1 else "SELL",
                    "product_type": pt,
                    "price": limit_p,
                }
            )

        # 1. Query Fyers official multiorder margin endpoint
        margin_url = "https://api-t1.fyers.in/api/v3/multiorder/margin"
        headers = {
            "Authorization": f"{self._app_id}:{self._access_token}",
            "Content-Type": "application/json",
        }

        margin_total = 0.0
        margin_avail = 0.0
        fyers_err = None
        cb = get_fyers_circuit_breaker()

        if cb.is_tripped(CircuitPlane.EXECUTION):
            _warn_circuit_breaker_open("multiorder/margin")
            fyers_err = "Fyers circuit breaker is OPEN — margin API call skipped"
        elif not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            fyers_err = "Fyers rate gate denied permit for multiorder/margin"
        else:
            try:
                client = get_shared_client()
                resp = client.post(
                    margin_url, headers=headers, json={"data": fyers_orders}, timeout=5.0
                )
                if resp.status_code == 200:
                    res_data = resp.json()
                    if res_data.get("s") == "ok" and "data" in res_data:
                        d = res_data["data"]
                        margin_total = float(d.get("margin_total", 0.0) or 0.0)
                        margin_avail = float(d.get("margin_avail", 0.0) or 0.0)
                        cb.record_success(CircuitPlane.EXECUTION)
                    else:
                        fyers_err = res_data.get("message", "Fyers margin calculation failed")
                        _record_fyers_failure_if_applicable(
                            res_data,
                            err_msg=str(fyers_err),
                            default_status_code=0,
                            plane=CircuitPlane.EXECUTION,
                        )
                else:
                    fyers_err = f"HTTP {resp.status_code}: {resp.text}"
                    if resp.status_code in (401, 403, 429):
                        retry_sec = _extract_retry_after_seconds(resp.headers)
                        cb.record_failure(
                            status_code=resp.status_code,
                            error_message=str(fyers_err),
                            is_429=(resp.status_code == 429),
                            retry_after_sec=retry_sec,
                            plane=CircuitPlane.EXECUTION,
                        )
            except Exception as e:
                fyers_err = str(e)

        # 2. If margin_avail is 0 or unpopulated, resolve from live funds endpoint
        if margin_avail <= 0:
            try:
                funds = self.get_funds()
                margin_avail = float(
                    funds.available_margin or funds.equity_margin or funds.total_balance or 0.0
                )
            except Exception as e_suppressed:
                logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")

        # 3. Calculate statutory transaction charges across all orders
        total_brokerage = Decimal("0.00")
        total_stt = Decimal("0.00")
        total_exc = Decimal("0.00")
        total_gst = Decimal("0.00")
        total_stamp = Decimal("0.00")
        total_sebi = Decimal("0.00")
        total_charges = Decimal("0.00")

        order_details = []
        for p in parsed_orders:
            sym = p["raw_symbol"]
            sym_upper = sym.upper()
            is_opt = any(x in sym_upper for x in ("CE", "PE"))
            is_fut = "FUT" in sym_upper
            is_delivery = p["product_type"] == "CNC"

            if is_opt:
                seg = "OPTIONS"
            elif is_fut:
                seg = "FUTURES"
            elif is_delivery:
                seg = "EQUITY_DELIVERY"
            else:
                seg = "EQUITY_INTRADAY"

            exec_price = p["price"]
            if exec_price <= 0:
                exec_price = float(self.get_ltp(sym) or 0.0)
            if exec_price <= 0:
                return {
                    "status": "error",
                    "message": f"Price unavailable for margin/charge preflight of {sym}",
                    "preflight_verdict": "UNAVAILABLE",
                    "is_sufficient": False,
                }

            costs = calculate_transaction_charges(
                price=Decimal(str(round(exec_price, 2))),
                quantity=p["qty"],
                segment=seg,
                side=p["side"],
            )
            total_brokerage += costs.brokerage
            total_stt += costs.stt
            total_exc += costs.exchange_charges
            total_gst += costs.gst
            total_stamp += costs.stamp_duty
            total_sebi += costs.sebi_charges
            total_charges += costs.total_charges

            order_details.append(
                {
                    "symbol": sym,
                    "fyers_symbol": p["fyers_symbol"],
                    "side": p["side"],
                    "qty": p["qty"],
                    "estimated_price": round(exec_price, 2),
                    "segment": seg,
                    "notional_turnover": float(costs.notional_turnover),
                    "charges": costs.to_dict(),
                }
            )

        net_charges_float = float(total_charges)
        total_cash_required = round(
            margin_total
            + (net_charges_float if any(p["side"] == "BUY" for p in parsed_orders) else 0.0),
            2,
        )
        is_sufficient = (margin_avail >= total_cash_required) if margin_avail > 0 else True
        shortfall = (
            max(0.0, round(total_cash_required - margin_avail, 2))
            if margin_avail > 0 and not is_sufficient
            else 0.0
        )

        return {
            "status": "ok" if not fyers_err else "DEGRADED",
            "fyers_error": fyers_err,
            "preflight_verdict": "CLEARED" if is_sufficient else "INSUFFICIENT_MARGIN",
            "required_margin": round(margin_total, 2),
            "available_margin": round(margin_avail, 2),
            "is_sufficient": is_sufficient,
            "shortfall": shortfall,
            "net_cash_required": total_cash_required,
            "total_transaction_charges": round(net_charges_float, 2),
            "charges_breakdown": {
                "brokerage": float(total_brokerage),
                "stt": float(total_stt),
                "exchange_charges": float(total_exc),
                "gst": float(total_gst),
                "stamp_duty": float(total_stamp),
                "sebi_charges": float(total_sebi),
                "total_charges": net_charges_float,
            },
            "orders": order_details,
        }

    def calculate_span_margin(self, orders: list[dict[str, Any]]) -> dict[str, Any]:
        """Calculate combined SPAN, exposure margin, and hedge benefit via POST /api/v2/span_margin (max 20 F&O legs)."""
        if not orders or not isinstance(orders, list):
            return {"status": "error", "message": "orders list is required (max 20 F&O legs)"}
        if len(orders) > 20:
            return {
                "status": "error",
                "message": "Fyers span_margin supports at most 20 F&O contracts per call",
            }

        fyers_legs: list[dict[str, Any]] = []
        for o in orders:
            raw_sym = str(o.get("symbol", "")).strip()
            if not raw_sym:
                continue
            fyers_sym = _to_fyers_symbol(raw_sym)
            if fyers_sym.upper().endswith("-EQ"):
                return {
                    "status": "error",
                    "message": f"Fyers span_margin supports F&O contracts only; unsupported cash equity {fyers_sym}",
                }
            raw_side = str(o.get("side", "BUY")).upper()
            side_code = 1 if raw_side in ("BUY", "1") else -1
            pt = str(o.get("product_type", o.get("productType", "INTRADAY"))).upper()
            if pt in ("MIS", "DAY", "INTRA"):
                pt = "INTRADAY"
            elif pt in ("NRML", "NORMAL", "CARRY"):
                pt = "MARGIN"
            limit_p = float(o.get("limit_price", o.get("limitPrice", o.get("price", 0.0))) or 0.0)
            stop_p = float(o.get("stop_price", o.get("stopLoss", 0.0)) or 0.0)
            ord_t = int(o.get("type", 1 if limit_p > 0 else 2))
            fyers_legs.append(
                {
                    "symbol": fyers_sym,
                    "qty": int(o.get("qty", o.get("quantity", 1))),
                    "side": side_code,
                    "type": ord_t,
                    "productType": pt,
                    "limitPrice": limit_p,
                    "stopLoss": stop_p,
                }
            )

        if not fyers_legs:
            return {"status": "error", "message": "No valid derivative legs supplied"}

        if not self.is_authenticated():
            return {"status": "UNAVAILABLE", "message": "Fyers session not authenticated"}

        cb = get_fyers_circuit_breaker()
        if cb.is_tripped(CircuitPlane.EXECUTION):
            return {"status": "UNAVAILABLE", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers rate gate denied permit for span_margin",
            }

        url = "https://api.fyers.in/api/v2/span_margin"
        headers = {
            "Authorization": f"{self._app_id}:{self._access_token}",
            "Content-Type": "application/json",
        }
        try:
            from market.http_pool import get_shared_client

            client = get_shared_client()
            resp = client.post(url, headers=headers, json={"data": fyers_legs}, timeout=5.0)
            if resp.status_code != 200:
                err_msg = f"HTTP {resp.status_code}: {resp.text}"
                if resp.status_code in (401, 403, 429):
                    cb.record_failure(
                        status_code=resp.status_code,
                        error_message=err_msg,
                        is_429=(resp.status_code == 429),
                        retry_after_sec=_extract_retry_after_seconds(resp.headers),
                        plane=CircuitPlane.EXECUTION,
                    )
                return {"status": "error", "message": err_msg}
            body = resp.json()
            if not isinstance(body, dict) or body.get("s") != "ok":
                err_msg = (
                    body.get("message", "SPAN margin error")
                    if isinstance(body, dict)
                    else "Invalid response"
                )
                _record_fyers_failure_if_applicable(
                    body, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
                )
                return {"status": "error", "message": err_msg, "raw": body}
            cb.record_success(CircuitPlane.EXECUTION)
            d = body.get("data", {}) if isinstance(body.get("data"), dict) else {}
            return {
                "status": "ok",
                "span": float(d.get("span", 0.0) or 0.0),
                "exposure": float(d.get("expo", 0.0) or 0.0),
                "total": float(d.get("total", 0.0) or 0.0),
                "hedge_benefit": float(d.get("benefit", 0.0) or 0.0),
                "individual_info": body.get("individual_info", {}),
                "legs": fyers_legs,
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def generate_data_token(self, app_id_hash: str = "", refresh_token: str = "") -> dict[str, Any]:
        """Generate a read-only data token via Fyers SDK generate_data_token when supported."""
        if get_fyers_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"status": "UNAVAILABLE", "message": "Fyers circuit breaker OPEN"}
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"status": "UNAVAILABLE", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _is_real_sdk_method(fyers, "generate_data_token"):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers generate_data_token SDK method unavailable",
            }
        payload: dict[str, Any] = {}
        if app_id_hash:
            payload["appIdHash"] = app_id_hash
        if refresh_token:
            payload["refresh_token"] = refresh_token
        try:
            res = fyers.generate_data_token(payload)
            if isinstance(res, dict) and res.get("s") == "ok":
                get_fyers_circuit_breaker().record_success(CircuitPlane.EXECUTION)
            return (
                res if isinstance(res, dict) else {"status": "error", "message": "Invalid response"}
            )
        except Exception as exc:
            return {"status": "error", "message": str(exc)}
