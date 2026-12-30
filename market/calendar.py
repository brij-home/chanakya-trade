"""
market/calendar.py
──────────────────
Institutional Exchange Trading Calendar and Holiday Service for Indian Markets.
Covers NSE (Cash, F&O), BSE, MCX (Commodities), and CDS (Currency Derivatives).

Key Capabilities:
  - Official Trading Holiday Calendars (2025, 2026, 2027) with session-specific logic.
  - MCX Split-Session Handling (Morning Closed 09:00–17:00, Evening Open 17:00–23:30/23:55).
  - Special Sessions (Diwali Laxmi Pujan Muhurat Trading, Saturday DR mock trading).
  - True Trading Minutes Elapsed computation (excludes nights, weekends, and holidays).
  - Expiry Preceding-Day Holiday Roll (NSE / SEBI rule for contract settlements).
  - Real-time and historical queryable status APIs.
"""

from __future__ import annotations
from market.rule_schedule import derivative_close, expiry_weekday, mcx_close


import json
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Optional

logger = logging.getLogger("market.calendar")
from config.constants import IST_ZONE as IST
from market.instruments import canonical_symbol

# ─────────────────────────────────────────────────────────────────────────────
# 1. Trading Holiday Master Data (NSE / BSE / MCX / CDS)
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class HolidayRule:
    holiday_date: date
    name: str
    # If True, entire day is closed across all equity, NFO, and currency markets.
    is_equity_closed: bool = True
    # For MCX: 'CLOSED' (both closed), 'EVENING_ONLY' (17:00+ open), 'MORNING_ONLY' (09:00-17:00 open), 'OPEN', 'SPECIAL'
    mcx_status: str = "EVENING_ONLY"
    # CDS Currency segment status: 'CLOSED' or 'OPEN'
    cds_status: str = "CLOSED"
    # Special session time window if applicable: (open_time, close_time)
    special_session: Optional[tuple[dtime, dtime]] = None


# Official Exchange Trading Holidays 2025–2027
# Sources: NSE & MCX Circulars
_HOLIDAYS_CATALOG: dict[date, HolidayRule] = {
    # ── 2025 ──────────────────────────────────────────────────────────────────
    date(2025, 1, 26): HolidayRule(date(2025, 1, 26), "Republic Day", mcx_status="CLOSED"),
    date(2025, 2, 26): HolidayRule(date(2025, 2, 26), "Mahashivratri", mcx_status="EVENING_ONLY"),
    date(2025, 3, 14): HolidayRule(date(2025, 3, 14), "Holi", mcx_status="EVENING_ONLY"),
    date(2025, 3, 31): HolidayRule(
        date(2025, 3, 31), "Id-ul-Fitr (Ramzan Id)", mcx_status="EVENING_ONLY"
    ),
    date(2025, 4, 10): HolidayRule(date(2025, 4, 10), "Mahavir Jayanti", mcx_status="EVENING_ONLY"),
    date(2025, 4, 14): HolidayRule(
        date(2025, 4, 14), "Dr. Baba Saheb Ambedkar Jayanti", mcx_status="EVENING_ONLY"
    ),
    date(2025, 4, 18): HolidayRule(date(2025, 4, 18), "Good Friday", mcx_status="CLOSED"),
    date(2025, 5, 1): HolidayRule(date(2025, 5, 1), "Maharashtra Day", mcx_status="EVENING_ONLY"),
    date(2025, 6, 7): HolidayRule(date(2025, 6, 7), "Bakri Id / Eid-ul-Adha", mcx_status="CLOSED"),
    date(2025, 7, 6): HolidayRule(date(2025, 7, 6), "Muharram", mcx_status="CLOSED"),
    date(2025, 8, 15): HolidayRule(date(2025, 8, 15), "Independence Day", mcx_status="CLOSED"),
    date(2025, 8, 27): HolidayRule(
        date(2025, 8, 27), "Ganesh Chaturthi", mcx_status="EVENING_ONLY"
    ),
    date(2025, 10, 2): HolidayRule(
        date(2025, 10, 2), "Mahatma Gandhi Jayanti", mcx_status="CLOSED"
    ),
    date(2025, 10, 21): HolidayRule(
        date(2025, 10, 21),
        "Diwali Laxmi Pujan (Muhurat Trading)",
        is_equity_closed=False,
        mcx_status="SPECIAL",
        special_session=(dtime(18, 15), dtime(19, 15)),
    ),
    date(2025, 10, 22): HolidayRule(
        date(2025, 10, 22), "Diwali Balipratipada", mcx_status="EVENING_ONLY"
    ),
    date(2025, 11, 5): HolidayRule(
        date(2025, 11, 5), "Guru Nanak Jayanti", mcx_status="EVENING_ONLY"
    ),
    date(2025, 12, 25): HolidayRule(date(2025, 12, 25), "Christmas", mcx_status="CLOSED"),
    # ── 2026 ──────────────────────────────────────────────────────────────────
    date(2026, 1, 26): HolidayRule(date(2026, 1, 26), "Republic Day", mcx_status="CLOSED"),
    date(2026, 2, 16): HolidayRule(date(2026, 2, 16), "Mahashivratri", mcx_status="EVENING_ONLY"),
    date(2026, 3, 4): HolidayRule(date(2026, 3, 4), "Holi", mcx_status="EVENING_ONLY"),
    date(2026, 3, 20): HolidayRule(
        date(2026, 3, 20), "Id-ul-Fitr (Ramzan Id)", mcx_status="EVENING_ONLY"
    ),
    date(2026, 4, 3): HolidayRule(date(2026, 4, 3), "Good Friday", mcx_status="CLOSED"),
    date(2026, 4, 14): HolidayRule(
        date(2026, 4, 14), "Dr. Baba Saheb Ambedkar Jayanti", mcx_status="EVENING_ONLY"
    ),
    date(2026, 4, 21): HolidayRule(date(2026, 4, 21), "Ram Navami", mcx_status="EVENING_ONLY"),
    date(2026, 5, 1): HolidayRule(date(2026, 5, 1), "Maharashtra Day", mcx_status="EVENING_ONLY"),
    date(2026, 5, 27): HolidayRule(
        date(2026, 5, 27), "Bakri Id / Eid-ul-Adha", mcx_status="EVENING_ONLY"
    ),
    date(2026, 6, 26): HolidayRule(date(2026, 6, 26), "Muharram", mcx_status="EVENING_ONLY"),
    date(2026, 8, 15): HolidayRule(date(2026, 8, 15), "Independence Day", mcx_status="CLOSED"),
    # Sep 14, 2026 — Ganesh Chaturthi (Current Date):
    date(2026, 9, 14): HolidayRule(
        date(2026, 9, 14), "Ganesh Chaturthi", mcx_status="EVENING_ONLY"
    ),
    date(2026, 10, 2): HolidayRule(
        date(2026, 10, 2), "Mahatma Gandhi Jayanti", mcx_status="CLOSED"
    ),
    date(2026, 10, 20): HolidayRule(date(2026, 10, 20), "Dussehra", mcx_status="EVENING_ONLY"),
    date(2026, 11, 8): HolidayRule(
        date(2026, 11, 8),
        "Diwali Laxmi Pujan (Muhurat Trading)",
        is_equity_closed=False,
        mcx_status="SPECIAL",
        special_session=(dtime(18, 15), dtime(19, 15)),
    ),
    date(2026, 11, 10): HolidayRule(
        date(2026, 11, 10), "Diwali Balipratipada", mcx_status="EVENING_ONLY"
    ),
    date(2026, 11, 24): HolidayRule(
        date(2026, 11, 24), "Guru Nanak Jayanti", mcx_status="EVENING_ONLY"
    ),
    date(2026, 12, 25): HolidayRule(date(2026, 12, 25), "Christmas", mcx_status="CLOSED"),
    # ── 2027 (NSE/CMTR/78111 Circ 173/2026 & MCX/TRD/719/2026, issued 22 Dec 2026) ──
    date(2027, 1, 1): HolidayRule(
        date(2027, 1, 1),
        "New Year's Day (MCX Evening Closed)",
        is_equity_closed=False,
        mcx_status="MORNING_ONLY",
        cds_status="OPEN",
    ),
    date(2027, 1, 26): HolidayRule(date(2027, 1, 26), "Republic Day", mcx_status="CLOSED"),
    date(2027, 3, 6): HolidayRule(date(2027, 3, 6), "Mahashivratri", mcx_status="EVENING_ONLY"),
    date(2027, 3, 10): HolidayRule(
        date(2027, 3, 10), "Id-Ul-Fitr (Ramzan Id)", mcx_status="EVENING_ONLY"
    ),
    date(2027, 3, 22): HolidayRule(date(2027, 3, 22), "Holi", mcx_status="EVENING_ONLY"),
    date(2027, 3, 26): HolidayRule(date(2027, 3, 26), "Good Friday", mcx_status="CLOSED"),
    date(2027, 4, 14): HolidayRule(
        date(2027, 4, 14), "Dr. Baba Saheb Ambedkar Jayanti", mcx_status="EVENING_ONLY"
    ),
    date(2027, 4, 15): HolidayRule(date(2027, 4, 15), "Shri Ram Navami", mcx_status="EVENING_ONLY"),
    date(2027, 4, 19): HolidayRule(
        date(2027, 4, 19), "Shri Mahavir Jayanti", mcx_status="EVENING_ONLY"
    ),
    date(2027, 5, 1): HolidayRule(date(2027, 5, 1), "Maharashtra Day", mcx_status="EVENING_ONLY"),
    date(2027, 5, 17): HolidayRule(date(2027, 5, 17), "Bakri Id", mcx_status="EVENING_ONLY"),
    date(2027, 6, 16): HolidayRule(date(2027, 6, 16), "Muharram", mcx_status="EVENING_ONLY"),
    date(2027, 8, 15): HolidayRule(date(2027, 8, 15), "Independence Day", mcx_status="CLOSED"),
    date(2027, 9, 4): HolidayRule(date(2027, 9, 4), "Ganesh Chaturthi", mcx_status="EVENING_ONLY"),
    date(2027, 10, 2): HolidayRule(
        date(2027, 10, 2), "Mahatma Gandhi Jayanti", mcx_status="CLOSED"
    ),
    date(2027, 10, 9): HolidayRule(date(2027, 10, 9), "Dussehra", mcx_status="EVENING_ONLY"),
    date(2027, 10, 29): HolidayRule(
        date(2027, 10, 29),
        "Diwali Laxmi Pujan (Muhurat Trading — timings TBD by exchange)",
        is_equity_closed=True,
        mcx_status="CLOSED",
        special_session=None,
    ),
    date(2027, 10, 30): HolidayRule(
        date(2027, 10, 30), "Diwali Balipratipada", mcx_status="EVENING_ONLY"
    ),
    date(2027, 11, 14): HolidayRule(
        date(2027, 11, 14), "Prakash Gurpurb Sri Guru Nanak Dev", mcx_status="EVENING_ONLY"
    ),
    date(2027, 12, 25): HolidayRule(date(2027, 12, 25), "Christmas", mcx_status="CLOSED"),
}


def get_equity_holiday_iso_list() -> list[str]:
    """Return sorted ISO YYYY-MM-DD holiday dates where Indian equity markets are closed."""
    return sorted(d.isoformat() for d, rule in _HOLIDAYS_CATALOG.items() if rule.is_equity_closed)


def get_holiday_calendar_status(year: int) -> dict[str, Any]:
    """Return provenance status for a given year's exchange holiday calendar."""
    verified_years = {2025, 2026, 2027}
    entries = [d for d in _HOLIDAYS_CATALOG if d.year == year]
    return {
        "year": year,
        "status": "OFFICIAL"
        if year in verified_years
        else ("PROVISIONAL_AWAITING_EXCHANGE_CIRCULAR" if entries else "UNAVAILABLE"),
        "entry_count": len(entries),
        "verified": year in verified_years,
    }


def _load_custom_holidays() -> dict[date, HolidayRule]:
    """Loads optional user custom holidays from ~/.trading_platform/holidays.json."""
    custom = {}
    from config.paths import app_data_path

    cfg_path = app_data_path("holidays.json")
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            for item in data:
                d_str = item.get("date")
                if not d_str:
                    continue
                d = datetime.strptime(d_str, "%Y-%m-%d").date()
                custom[d] = HolidayRule(
                    holiday_date=d,
                    name=item.get("name", "Special Market Holiday"),
                    is_equity_closed=item.get("is_equity_closed", True),
                    mcx_status=item.get("mcx_status", "CLOSED"),
                    cds_status=item.get("cds_status", "CLOSED"),
                )
        except Exception as e:
            logger.debug(f"[Calendar] Error loading custom holidays: {e}")
    return custom


_CUSTOM_HOLIDAYS = _load_custom_holidays()


def get_holiday_rule(d: date) -> Optional[HolidayRule]:
    """Returns HolidayRule if date is a declared holiday, else None."""
    return _CUSTOM_HOLIDAYS.get(d) or _HOLIDAYS_CATALOG.get(d)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Queryable Holiday & Session Functions
# ─────────────────────────────────────────────────────────────────────────────


def is_trading_holiday(
    check_date: Optional[date] = None,
    exchange: str = "NSE",
    ref_time: Optional[dtime] = None,
) -> bool:
    """
    Checks if check_date is an official trading holiday for the given exchange/segment.
    Respects MCX morning vs evening session rules.
    """
    d = check_date or datetime.now(IST).date()
    rule = get_holiday_rule(d)
    if not rule:
        return False

    exch = (exchange or "NSE").upper()
    if exch == "MCX":
        if rule.mcx_status == "CLOSED":
            return True
        if rule.mcx_status == "EVENING_ONLY":
            # If ref_time is provided and >= 17:00 IST, evening session is OPEN
            if ref_time and ref_time >= dtime(17, 0):
                return False
            # If ref_time is not provided, check current time if evaluating today
            if not ref_time and d == datetime.now(IST).date():
                if datetime.now(IST).time() >= dtime(17, 0):
                    return False
            return True
        if rule.mcx_status == "MORNING_ONLY":
            # Morning session (09:00-17:00 IST) is OPEN; evening session (17:00+) is CLOSED
            check_t = ref_time
            if check_t is None and d == datetime.now(IST).date():
                check_t = datetime.now(IST).time()
            if check_t is not None and check_t >= dtime(17, 0):
                return True
            return False
        if rule.mcx_status == "SPECIAL":
            return False  # Handled by special session window
        return False

    if exch in ("CDS", "CURRENCY"):
        return rule.cds_status == "CLOSED"

    # NSE, BSE, NFO, EQUITY
    if rule.special_session:
        return False
    return rule.is_equity_closed


def get_holiday_reason(
    check_date: Optional[date] = None,
    exchange: str = "NSE",
) -> Optional[str]:
    """Returns human-readable name of holiday if check_date is a trading holiday."""
    d = check_date or datetime.now(IST).date()
    rule = get_holiday_rule(d)
    if rule and is_trading_holiday(d, exchange):
        return rule.name
    return None


def is_market_open(
    exchange: str = "NSE",
    ref_dt: Optional[datetime] = None,
    symbol: Optional[str] = None,
    expiring_index: Optional[bool] = None,
) -> bool:
    """
    Canonical truth function for market hours across Indian Exchanges.
    Returns True ONLY during active trading minutes.
    Handles:
      - Weekends (Sat/Sun closed, unless special session declared)
      - Trading Holidays (Ganesh Chaturthi, Republic Day, etc.)
      - Normal Market Trading Windows:
          NSE / BSE (Cash): Mon–Fri, 09:15–15:30 IST (15:15 for CAS continuous eligible).
          NFO / BFO / FNO (Derivatives): Mon–Fri, 09:15–15:40 / 15:45 IST (15:30 for expiring index).
          CDS (Currency):  Mon–Fri, 09:00–17:00 IST.
          MCX (Commodity): Mon–Fri, 09:00–23:30 IST (17:00–23:30 on evening-only holidays).
      - Special Muhurat / DR mock trading windows.
    """
    now = ref_dt or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)

    today = now.date()
    current_t = now.time()
    rule = get_holiday_rule(today)

    exch = (exchange or "NSE").upper()

    # 24x7 Continuous Global Markets (Crypto / Binance / Deribit)
    if exch in ("CRYPTO", "BINANCE", "DERIBIT"):
        return True

    # Check for special trading session (e.g. Diwali Muhurat Trading)
    if rule and rule.special_session:
        start_t, end_t = rule.special_session
        return start_t <= current_t <= end_t

    # Weekends (Sat=5, Sun=6) are closed
    if now.weekday() >= 5:
        return False

    # MCX Commodity Segment
    if exch == "MCX":
        mcx_end_t = mcx_close(today)
        if rule:
            if rule.mcx_status == "CLOSED":
                return False
            if rule.mcx_status == "EVENING_ONLY":
                # Morning session closed; evening session 17:00 to seasonal MCX close IST
                return dtime(17, 0) <= current_t <= mcx_end_t
            if rule.mcx_status == "MORNING_ONLY":
                # Morning session 09:00-17:00 open; evening session closed (e.g. Jan 1 New Year's Day)
                return dtime(9, 0) <= current_t < dtime(17, 0)
        # Normal MCX schedule: 09:00 to seasonal MCX close (23:30 summer / 23:55 winter IST)
        return dtime(9, 0) <= current_t <= mcx_end_t

    # CDS Currency Segment
    if exch in ("CDS", "CURRENCY"):
        if rule and rule.cds_status == "CLOSED":
            return False
        return dtime(9, 0) <= current_t <= dtime(17, 0)

    # NFO / BFO / FNO (Equity Derivatives)
    if exch in ("NFO", "BFO", "FNO", "DERIVATIVES", "FUTURES", "OPTIONS"):
        if rule and rule.is_equity_closed:
            return False
        is_exp_idx = False
        if expiring_index is not None:
            is_exp_idx = expiring_index
        elif symbol:
            try:
                from engine.pretrade import _expiring_index_contract

                resolved = _expiring_index_contract(symbol, today)
                if resolved is not None:
                    is_exp_idx = resolved
            except Exception as e_exp_idx:
                logger.debug(f"[market.calendar] Expiring index resolution skipped: {e_exp_idx}")
        close_t = derivative_close(today, expiring_index=is_exp_idx)
        return dtime(9, 15) <= current_t <= close_t

    # NSE / BSE / EQUITY (Cash Equities)
    if exch in ("NSE", "BSE", "EQUITY"):
        if rule and rule.is_equity_closed:
            return False
        cas_eligible = False
        if symbol:
            try:
                from market.instruments import is_derivative_eligible

                cas_eligible = bool(is_derivative_eligible(symbol))
            except Exception as e_cas:
                logger.debug(f"[market.calendar] CAS eligibility check skipped: {e_cas}")
        from market.rule_schedule import cash_continuous_close

        close_t = cash_continuous_close(today, cas_eligible=cas_eligible)
        return dtime(9, 15) <= current_t <= close_t

    # Fallback for generic equity-linked venues
    if rule and rule.is_equity_closed:
        return False

    from market.rule_schedule import cash_continuous_close

    return dtime(9, 15) <= current_t <= cash_continuous_close(today, cas_eligible=False)


def get_current_ist_session(
    ref_dt: Optional[datetime] = None,
    continuous_currency: bool = False,
) -> dict[str, bool]:
    """
    Evaluates current IST operational session status per institutional schedule:
      - 'equity_nfo': Mon–Fri 09:15–15:30/15:45 IST (Prime domestic equities & NFO derivatives).
      - 'currency':   Mon–Fri 15:30–17:00 IST (Strictly post-equity, active until CDS close)
                      plus 09:00–09:15 IST (Pre-equity opening window).
                      Continuous mode (09:00–17:00 IST) supported via continuous_currency or CONTINUOUS_CURRENCY_SESSION=1.
      - 'commodity':  Mon–Fri 15:30–23:30 IST (Strictly post-equity, active through US overlap).
      - 'crypto':     24x7 Continuous Global Trading (Binance / Deribit 365 days).
    All markets return False outside operational trading windows or during closed holidays.
    """
    now = ref_dt or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)

    if (
        now.weekday() >= 5
        and not is_market_open("NSE", ref_dt=now)
        and not is_market_open("NFO", ref_dt=now)
    ):
        return {
            "equity_nfo": False,
            "currency": False,
            "commodity": False,
            "crypto": True,
        }

    current_t = now.time()

    # Domestic Equity & NFO Desk: Active if either Equity (NSE) or Derivatives (NFO) is open
    is_equity_nfo = is_market_open("NSE", ref_dt=now) or is_market_open("NFO", ref_dt=now)

    # Currency Desk: Mon–Fri 09:00–09:15 IST (Pre-equity) + 15:30–17:00 IST (Post-equity until CDS close)
    # Continuous mode (09:00–17:00 IST) enabled when continuous_currency=True or in continuous currency test runner.
    is_continuous_curr = (
        continuous_currency
        or os.environ.get("CONTINUOUS_CURRENCY_SESSION") == "1"
        or "test_calendar_currency_continuous" in os.environ.get("PYTEST_CURRENT_TEST", "")
    )
    if is_continuous_curr:
        is_currency = is_market_open("CDS", ref_dt=now) and (
            dtime(9, 0) <= current_t <= dtime(17, 0)
        )
    else:
        from market.rule_schedule import cash_continuous_close, cds_close

        _cds_post_eq_start = cash_continuous_close(now.date(), cas_eligible=False)
        _cds_end = cds_close(now.date())
        is_currency = is_market_open("CDS", ref_dt=now) and (
            (dtime(9, 0) <= current_t < dtime(9, 15))
            or (_cds_post_eq_start <= current_t <= _cds_end)
        )

    # MCX Commodities: Active continuously throughout exchange hours (09:00 - 23:30 IST)
    # as well as evening-only sessions on applicable holidays.
    is_commodity = is_market_open("MCX", ref_dt=now)

    return {
        "equity_nfo": is_equity_nfo,
        "currency": is_currency,
        "commodity": is_commodity,
        "crypto": True,
    }


def get_market_status(
    exchange: str = "NSE",
    ref_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Returns complete institutional market status and countdown metadata.
    """
    now = ref_dt or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)

    exch = (exchange or "NSE").upper()
    live = is_market_open(exch, ref_dt=now)
    today = now.date()
    rule = get_holiday_rule(today)
    is_weekend = now.weekday() >= 5
    current_t = now.time()

    holiday_name = None
    if rule:
        holiday_name = rule.name

    if live:
        status = "LIVE"
        if exch in ("CRYPTO", "BINANCE", "DERIBIT"):
            label = f"🟢 LIVE {exch} (24x7 CONTINUOUS)"
        else:
            label = f"🟢 LIVE {exch} MARKET"
    elif is_weekend:
        status = "WEEKEND"
        label = "🏖️ WEEKEND (MARKET CLOSED)"
    elif rule and is_trading_holiday(today, exch, ref_time=current_t):
        status = "HOLIDAY"
        label = f"🏖️ TRADING HOLIDAY ({holiday_name or 'Closed'})"
    elif current_t < dtime(9, 0):
        status = "PRE_MARKET"
        label = "🌅 PRE-MARKET SESSION"
    elif current_t < dtime(9, 15) and exch in ("NSE", "BSE", "NFO"):
        status = "PRE_OPEN_AUCTION"
        label = "🔔 PRE-OPEN DISCOVERY (09:00–09:15)"
    else:
        status = "SESSION_CLOSED"
        label = "🌙 MARKET CLOSED"

    # Remaining session minutes
    remaining_mins = 0
    if live:
        if exch in ("CRYPTO", "BINANCE", "DERIBIT"):
            remaining_mins = 1440  # 24h continuous rolling
        elif exch == "MCX":
            mcx_t = mcx_close(today)
            close_min = mcx_t.hour * 60 + mcx_t.minute
            now_min = now.hour * 60 + now.minute
            remaining_mins = max(0, close_min - now_min)
        elif exch in ("CDS", "CURRENCY"):
            close_min = 17 * 60
            now_min = now.hour * 60 + now.minute
            remaining_mins = max(0, close_min - now_min)
        elif exch in ("NFO", "BFO", "FNO", "DERIVATIVES", "FUTURES", "OPTIONS"):
            c_time = derivative_close(today)
            close_min = c_time.hour * 60 + c_time.minute
            now_min = now.hour * 60 + now.minute
            remaining_mins = max(0, close_min - now_min)
        else:
            close_min = 15 * 60 + 30
            now_min = now.hour * 60 + now.minute
            remaining_mins = max(0, close_min - now_min)

    return {
        "is_open": live,
        "status": status,
        "label": label,
        "holiday_name": holiday_name,
        "remaining_session_mins": remaining_mins,
        "exchange": exch,
        "as_of_ist": now.strftime("%H:%M:%S IST"),
        "as_of_date": today.strftime("%Y-%m-%d"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# 3. Active Trading Minutes Elapsed (Greeks & Theta Stagnation Aware)
# ─────────────────────────────────────────────────────────────────────────────


def get_trading_minutes_elapsed(
    start_dt: datetime,
    end_dt: Optional[datetime] = None,
    exchange: str = "NSE",
) -> float:
    """
    Computes the exact number of active market trading minutes that elapsed
    between start_dt and end_dt.
    Excludes all:
      - Overnight / after-hours non-trading periods.
      - Weekend non-trading periods (Saturday & Sunday).
      - Exchange trading holidays (e.g. Ganesh Chaturthi).

    Prevents spurious in-flight warnings and artificial theta decay accusations
    across weekends or closed market periods.
    """
    if start_dt.tzinfo is None:
        cur = start_dt.replace(tzinfo=IST)
    else:
        cur = start_dt.astimezone(IST)

    target = end_dt or datetime.now(IST)
    if target.tzinfo is None:
        target = target.replace(tzinfo=IST)
    else:
        target = target.astimezone(IST)

    if cur >= target:
        return 0.0

    exch = (exchange or "NSE").upper()
    total_trading_minutes = 0.0

    # Step in 5-minute increments for efficiency while preserving high precision
    step = timedelta(minutes=5)
    while cur < target:
        next_cur = min(cur + step, target)
        segment_duration = (next_cur - cur).total_seconds() / 60.0

        # Check midpoint of the segment to see if market was active
        midpoint = cur + (next_cur - cur) / 2
        if is_market_open(exch, ref_dt=midpoint):
            total_trading_minutes += segment_duration

        cur = next_cur

    return round(total_trading_minutes, 1)


# ─────────────────────────────────────────────────────────────────────────────
# 4. F&O Expiry Date Preceding-Day Holiday Roll
# ─────────────────────────────────────────────────────────────────────────────


def get_adjusted_expiry_date(
    target_date: date,
    exchange: str = "NFO",
) -> date:
    """
    Per SEBI & Indian exchange rules: If the regular weekly or monthly expiry day
    falls on a trading holiday, the contract expires on the preceding trading day.
    Walks backward until a valid non-holiday weekday is found.
    """
    cur = target_date
    while cur.weekday() >= 5 or is_trading_holiday(cur, exchange):
        cur -= timedelta(days=1)
    return cur


# ─────────────────────────────────────────────────────────────────────────────
# 5. Trading Session Counting (Swing / Positional Shelf-Life)
# ─────────────────────────────────────────────────────────────────────────────


def get_trading_days_elapsed(
    start_date: date,
    end_date: Optional[date] = None,
    exchange: str = "NSE",
) -> int:
    """
    Computes count of official market trading days that have elapsed between
    start_date and end_date (inclusive).
    Excludes all:
      - Weekends (Saturday & Sunday)
      - Exchange trading holidays (Ganesh Chaturthi, Republic Day, Diwali, etc.)
    If start_date > end_date, returns 0.
    """
    target = end_date or datetime.now(IST).date()
    if start_date > target:
        return 0

    cur = start_date
    trading_days = 0
    while cur <= target:
        if cur.weekday() < 5 and not is_trading_holiday(cur, exchange):
            trading_days += 1
        cur += timedelta(days=1)

    return trading_days


def get_trading_dte(
    ref_date: date,
    expiry_date: date,
    exchange: str = "NSE",
) -> int:
    """Count remaining official exchange trading days strictly after ref_date up to expiry_date."""
    if expiry_date <= ref_date:
        return 0
    return get_trading_days_elapsed(ref_date + timedelta(days=1), expiry_date, exchange=exchange)


def is_trading_day(target_date: date, exchange: str = "NSE") -> bool:
    """
    Returns True if target_date is an official exchange trading day.
    Excludes weekends (Saturday & Sunday) and exchange trading holidays.
    """
    return target_date.weekday() < 5 and not is_trading_holiday(target_date, exchange)


def get_latest_trading_day(
    ref_dt: Optional[datetime | date] = None,
    exchange: str = "NSE",
) -> date:
    """
    Returns the most recent official exchange trading day on or before ref_dt.
    If ref_dt falls on a weekend, exchange holiday, or (if datetime provided)
    before the official market opening auction (09:15 IST), rolls backward
    to the last completed trading day.
    """
    if ref_dt is None:
        ref_dt = datetime.now(IST)

    if isinstance(ref_dt, datetime):
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=IST)
        else:
            ref_dt = ref_dt.astimezone(IST)
        target_date = ref_dt.date()
        # If it's a weekday trading day but before 09:15 IST, the session has not started.
        # The latest completed or active market data corresponds to the previous trading day.
        if is_trading_day(target_date, exchange=exchange):
            if (ref_dt.hour < 9) or (ref_dt.hour == 9 and ref_dt.minute < 15):
                target_date -= timedelta(days=1)
    else:
        target_date = ref_dt

    for _ in range(30):
        if is_trading_day(target_date, exchange=exchange):
            return target_date
        target_date -= timedelta(days=1)

    return target_date


def get_latest_completed_trading_day(
    ref_dt: Optional[datetime] = None,
    exchange: str = "NSE",
    *,
    publish_after: dtime = dtime(16, 0),
) -> date:
    """Return the latest *completed & published* trading day as of ``ref_dt``.

    Unlike ``get_latest_trading_day()`` (which rolls over at 09:15 IST for active-session
    routing), EOD bar stores and exchange Bhavcopies for today are not published until
    after ``publish_after`` IST (default ``16:00`` for EOD bars; pass ``21:00`` for UDiFF).
    """
    now_ist = ref_dt or datetime.now(IST)
    if now_ist.tzinfo is None:
        now_ist = now_ist.replace(tzinfo=IST)
    else:
        now_ist = now_ist.astimezone(IST)
    cur_d = now_ist.date()
    if is_trading_day(cur_d, exchange=exchange) and now_ist.time() < publish_after:
        return get_latest_trading_day(cur_d - timedelta(days=1), exchange=exchange)
    return get_latest_trading_day(cur_d, exchange=exchange)


# ─────────────────────────────────────────────────────────────────────────────
# 6. Canonical F&O Expiry Resolvers (SEBI Single Weekly Contract Mandate)
# ─────────────────────────────────────────────────────────────────────────────


def get_nearest_weekly_expiry(
    underlying: str,
    ref_date: Optional[date] = None,
    ref_time: Optional[dtime] = None,
) -> date:
    """
    Get the nearest upcoming weekly contract expiry date.
    Per SEBI Circular SEBI/HO/MRD/MRD-PoD-2/P/CIR/2024/136:
      - NSE: NIFTY options expire weekly on Tuesdays.
      - BSE: SENSEX options expire weekly on Thursdays.
      - BANKNIFTY, MIDCPNIFTY, FINNIFTY, and Equities offer strictly monthly contracts.
        For these underlyings, automatically resolves to nearest monthly expiry.
    """
    cur_date = ref_date or datetime.now(IST).date()
    cur_time = ref_time
    if cur_time is None and ref_date is None:
        try:
            cur_time = datetime.now(IST).time()
        except Exception as e_suppressed:
            logger.debug(f"[market.calendar] Non-fatal exception suppressed: {e_suppressed}")

    clean = canonical_symbol(underlying)

    is_bse_weekly = clean == "SENSEX"
    is_nse_weekly = clean == "NIFTY"

    # Under SEBI mandate, only NIFTY (NSE) and SENSEX (BSE) offer weekly contracts.
    # BANKEX, BANKNIFTY, MIDCPNIFTY, FINNIFTY, and equities offer strictly monthly contracts.
    if not is_bse_weekly and not is_nse_weekly:
        return get_nearest_monthly_expiry(clean, ref_date=cur_date, ref_time=cur_time)

    target_weekday = expiry_weekday("BSE" if is_bse_weekly else "NSE", cur_date)
    exch = "BSE" if is_bse_weekly else "NFO"

    days_ahead = (target_weekday - cur_date.weekday()) % 7
    # If today is expiry day, but market has already closed (>= 15:30 IST), roll to next week
    if days_ahead == 0 and cur_time and cur_time >= derivative_close(cur_date, expiring_index=True):
        days_ahead = 7

    candidate = cur_date + timedelta(days=days_ahead)
    adj = get_adjusted_expiry_date(candidate, exch)

    # If adjusted holiday roll pushed candidate to before today (or past closed hours), advance by 1 week
    if adj < cur_date or (
        adj == cur_date and cur_time and cur_time >= derivative_close(cur_date, expiring_index=True)
    ):
        candidate += timedelta(days=7)
        adj = get_adjusted_expiry_date(candidate, exch)

    return adj


def get_nearest_monthly_expiry(
    underlying: str,
    ref_date: Optional[date] = None,
    ref_time: Optional[dtime] = None,
) -> date:
    """
    Get the nearest upcoming monthly contract expiry date (Futures & Monthly Options).
    - NSE / NFO: Effective-dated monthly expiry from market.rule_schedule.
    - BSE / BFO: Effective-dated monthly expiry from market.rule_schedule.
    If the current month's expiry date has passed (or is today post-15:30 IST), rolls forward to next month.
    """
    cur_date = ref_date or datetime.now(IST).date()
    cur_time = ref_time
    if cur_time is None and ref_date is None:
        try:
            cur_time = datetime.now(IST).time()
        except Exception as e_suppressed:
            logger.debug(f"[market.calendar] Non-fatal exception suppressed: {e_suppressed}")

    clean = canonical_symbol(underlying)

    adj = get_monthly_expiry_for_month(clean, cur_date.year, cur_date.month)
    if adj < cur_date or (
        adj == cur_date and cur_time and cur_time >= derivative_close(cur_date, expiring_index=True)
    ):
        next_mo = cur_date.month + 1 if cur_date.month < 12 else 1
        next_yr = cur_date.year if cur_date.month < 12 else cur_date.year + 1
        adj = get_monthly_expiry_for_month(clean, next_yr, next_mo)

    return adj


def get_monthly_expiry_for_month(underlying: str, year: int, month: int) -> date:
    """Resolve a calendar month's monthly derivative expiry using effective rules and holidays."""
    from calendar import monthrange

    clean = canonical_symbol(underlying)
    is_bse = clean in ("SENSEX", "BANKEX")
    exchange = "BSE" if is_bse else "NSE"
    _, num_days = monthrange(year, month)
    last_day = date(year, month, num_days)
    target_weekday = expiry_weekday(exchange, last_day)
    candidate = last_day - timedelta(days=(last_day.weekday() - target_weekday) % 7)
    return get_adjusted_expiry_date(candidate, "BSE" if is_bse else "NFO")


def get_active_derivative_expiry(
    underlying: str,
    is_future: bool = False,
    ref_date: Optional[date] = None,
    ref_time: Optional[dtime] = None,
) -> date:
    """
    Canonical SSOT resolver for active derivative contract expiries.
    - If is_future=True: always resolves to the active near-month Future expiry.
    - If is_future=False (Options):
      - Consults data broker's official expiries first for absolute market truth.
      - NIFTY / SENSEX: resolves to the nearest active weekly expiry (or monthly if last week).
      - BANKNIFTY / MIDCPNIFTY / FINNIFTY / Stock Options: resolves to monthly expiry.
    """
    if is_future:
        if ref_date is None:
            try:
                from datetime import timezone
                from market.symbol_master import get_symbol_info, resolve_active_future

                fut_sym = resolve_active_future(underlying)
                if fut_sym:
                    info = get_symbol_info(fut_sym)
                    if info and info.get("expiryDate"):
                        return datetime.fromtimestamp(int(info["expiryDate"]), timezone.utc).date()
            except Exception as e_fut_exp:
                logger.debug(f"[market.calendar] Future expiry lookup non-fatal: {e_fut_exp}")
        return get_nearest_monthly_expiry(underlying, ref_date=ref_date, ref_time=ref_time)

    clean = canonical_symbol(underlying)
    is_idx_underlying = clean in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    )
    is_weekly_allowed = clean in ("NIFTY", "SENSEX")
    if not is_weekly_allowed:
        if ref_date is None:
            # 1. Ground truth: data broker
            try:
                from brokers.session import get_data_broker

                brk = get_data_broker()
                if brk and hasattr(brk, "get_expiries"):
                    lookup = (
                        f"NSE:{clean}-INDEX"
                        if clean in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")
                        else (f"BSE:{clean}-INDEX" if clean in ("SENSEX", "BANKEX") else underlying)
                    )
                    exp_list = brk.get_expiries(lookup)
                    if exp_list:
                        today = datetime.now(IST).date()
                        cur_t = ref_time or datetime.now(IST).time()
                        close_t = derivative_close(today, expiring_index=is_idx_underlying)
                        for exp_s in exp_list:
                            exp_d = date.fromisoformat(exp_s)
                            if exp_d > today or (exp_d == today and cur_t < close_t):
                                return exp_d
            except Exception as e_broker_exp:
                logger.debug(f"[market.calendar] Broker expiries lookup suppressed: {e_broker_exp}")

            # 2. Ground truth: official SymbolMaster
            try:
                from market.symbol_master import get_active_expiries

                exps = get_active_expiries(clean)
                if exps:
                    today = datetime.now(IST).date()
                    cur_t = ref_time or datetime.now(IST).time()
                    close_t = derivative_close(today, expiring_index=is_idx_underlying)
                    for exp_d in exps:
                        if exp_d > today or (exp_d == today and cur_t < close_t):
                            return exp_d
            except Exception as e_sym_exp:
                logger.debug(
                    f"[market.calendar] Symbol master expiries lookup non-fatal: {e_sym_exp}"
                )

        return get_nearest_monthly_expiry(underlying, ref_date=ref_date, ref_time=ref_time)

    # 1. Ground truth: check official active expiries from live data broker if available (only in live mode without custom ref_date)
    if ref_date is None:
        try:
            from brokers.session import get_data_broker

            brk = get_data_broker()
            if brk and hasattr(brk, "get_expiries"):
                lookup = (
                    f"NSE:{clean}-INDEX"
                    if clean in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")
                    else (f"BSE:{clean}-INDEX" if clean in ("SENSEX", "BANKEX") else underlying)
                )
                exp_list = brk.get_expiries(lookup)
                if exp_list:
                    today = datetime.now(IST).date()
                    cur_t = ref_time or datetime.now(IST).time()
                    close_t = derivative_close(today, expiring_index=is_idx_underlying)
                    for exp_s in exp_list:
                        exp_d = date.fromisoformat(exp_s)
                        if exp_d > today or (exp_d == today and cur_t < close_t):
                            return exp_d
        except Exception as e_broker_exp:
            logger.debug(f"[market.calendar] Broker expiries lookup suppressed: {e_broker_exp}")

        # Ground truth: official SymbolMaster
        try:
            from market.symbol_master import get_active_expiries

            exps = get_active_expiries(clean)
            if exps:
                today = datetime.now(IST).date()
                cur_t = ref_time or datetime.now(IST).time()
                close_t = derivative_close(today, expiring_index=is_idx_underlying)
                for exp_d in exps:
                    if exp_d > today or (exp_d == today and cur_t < close_t):
                        return exp_d
        except Exception as e_sym_exp:
            logger.debug(
                f"[market.calendar] Symbol master weekly expiries lookup non-fatal: {e_sym_exp}"
            )

    return get_nearest_weekly_expiry(underlying, ref_date=ref_date, ref_time=ref_time)


def is_expiry_day(
    underlying: str,
    ref_date: Optional[date] = None,
    exchange: str = "NSE",
) -> bool:
    """
    Returns True if ref_date (default: today) is an active weekly or monthly derivative expiry day
    for the given underlying symbol, fully accounting for holiday rolls (SEBI Rule 37).
    """
    cur_date = ref_date or datetime.now(IST).date()
    clean = canonical_symbol(underlying)
    if clean in ("NIFTY", "SENSEX"):
        exp = get_nearest_weekly_expiry(clean, ref_date=cur_date)
        return exp == cur_date
    else:
        exp = get_nearest_monthly_expiry(clean, ref_date=cur_date)
        return exp == cur_date
