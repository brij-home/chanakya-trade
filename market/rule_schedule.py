"""Effective-dated exchange rules. Sources and regression fixtures are release contracts.

NSE FAOP/68685 (2025-06-23); BSE 20250617-11;
NSE FAOP/70382 (2025-09-23, stock option tick size eff. 2025-11-03);
NSE FAOP/74970 (2026-07-01, F&O pre-open session eff. 2026-09-07);
NSE FAOP/76657 (Circular 134/2026, 2026-09-30, stock F&O lot revisions eff. 2027-01-01);
NSE CAS modalities (2026-08-12); SEBI 23843/2026 / CAS 2.0 (effective 2026-12-07 & 2027-02-08);
BSE Notice 20260930-58 (SENSEX lot size 20 -> 25 for 2027-01-01+ / all Jan 2027+ expiries);
BSE Notice 20261231-44 (2026-12-31; SENSEX eff. 2027-01-15 for Mar 4, 2027+ remains 25, BANKEX eff. 2027-01-29 for Apr 2027+ remains 30);
BSE Notices 20261217-21 & 20261217-22 (eff. 2027-01-01 cash/options fees);
NSE/FAOP/77091 (Circ 145/2026, INOXWIND exit 2026-12-30);
NSE/FAOP/77541 (Circ 163/2026, GODFRYPHLP exit 2027-01-27);
NSE/FAOP/77862 (Circ 171/2026, 2026-12-09; 7 F&O stock additions eff. 2026-12-30);
NSE/FAOP/78078 (Circ 177/2026, 2026-12-18; BOSCHLTD 5:1 split + 3:1 bonus = 20x eff. 2026-12-23, Jan 2027+ lot 300);
NSE/FAOP/78126 (2026-12-22; NBCC exit after Feb 2027 expiry, eff. 2027-02-24);
NSE circular 2026-12-28 (7 F&O stock additions eff. 2027-01-27; lots circular due 2027-01-25);
NCL/BSE Clearing 15% additional exposure margin on top-10-client >20% MWPL stocks eff. 2027-01-01.
"""

from calendar import monthrange
from datetime import date, datetime, time, timedelta
from typing import Any, Optional


def expiry_weekday(exchange: str, as_of: date) -> int:
    bse = exchange.upper() in ("BSE", "BFO")
    if as_of >= date(2025, 9, 1):
        return 3 if bse else 1
    if bse and as_of >= date(2025, 1, 4):
        return 1
    return 4 if bse else 3


def monthly_expiry(year: int, month: int, exchange: str = "NSE") -> date:
    """Calendar candidate only; callers apply exchange holidays or listed master."""
    last = date(year, month, monthrange(year, month)[1])
    return last - timedelta(days=(last.weekday() - expiry_weekday(exchange, last)) % 7)


def is_expiring_index_contract(
    symbol: str,
    as_of: date,
    expiry_date: Optional[date] = None,
) -> bool:
    """Return True when ``symbol`` is a weekly/monthly expiring index contract on ``as_of``."""
    raw = (symbol or "").upper().split(":", 1)[-1].strip()
    root = raw
    for idx in ("BANKNIFTY", "MIDCPNIFTY", "FINNIFTY", "NIFTYNXT50", "BANKEX", "SENSEX", "NIFTY"):
        if raw.startswith(idx):
            root = idx
            break
    if root not in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
        return False
    if expiry_date is not None:
        return expiry_date == as_of
    exch = "BFO" if root in ("SENSEX", "BANKEX") else "NFO"
    if root in ("NIFTY", "SENSEX"):
        return as_of.weekday() == expiry_weekday(exch, as_of)
    return as_of == monthly_expiry(as_of.year, as_of.month, exchange=exch)


def derivative_close(as_of: date, *, expiring_index: bool = False) -> time:
    if as_of >= date(2026, 12, 7):
        return time(15, 30) if expiring_index else time(15, 45)
    return time(15, 40) if as_of >= date(2026, 8, 3) else time(15, 30)


def cash_continuous_close(as_of: date, *, cas_eligible: bool) -> time:
    if cas_eligible and date(2026, 8, 3) <= as_of < date(2026, 12, 7):
        return time(15, 15)
    return time(15, 30)


def intraday_entry_cutoff(
    as_of: date,
    *,
    is_derivative: bool = True,
    expiring_index: bool = False,
) -> time:
    """
    Canonical intraday entry cutoff (15m runway before active segment close).
    Before Dec 7, 2026 (or for cash / expiring-index 0DTE), closes at 15:30 -> 15:15 cutoff.
    From Dec 7, 2026 onwards on non-expiring derivatives (15:45 close) -> 15:30 cutoff.
    """
    if not is_derivative:
        close_t = cash_continuous_close(as_of, cas_eligible=False)
    else:
        close_t = derivative_close(as_of, expiring_index=expiring_index)
    if close_t >= time(15, 45):
        return time(15, 30)
    return time(15, 15)


def intraday_squareoff_cutoff(
    as_of: date,
    *,
    is_derivative: bool = True,
    expiring_index: bool = False,
) -> time:
    """Canonical intraday MIS / EOD sweep square-off cutoff (15m prior to close)."""
    return intraday_entry_cutoff(
        as_of,
        is_derivative=is_derivative,
        expiring_index=expiring_index,
    )


def fyers_mis_auto_squareoff(
    as_of: date,
    *,
    is_derivative: bool = True,
    is_fno_stock: bool = False,
) -> time:
    """Fyers RMS MIS auto-square-off reference time in IST.

    Eff. Dec 7, 2026 (SEBI CAS 2.0 / Fyers parity):
      - `15:20 IST` uniformly for BOTH Equity / F&O stocks (updated from old `15:05 IST`)
        and F&O derivatives.
    Pre-Dec 7, 2026:
      - `15:05 IST` for Equity / F&O stocks; `15:15 IST` for index derivatives.
    """
    if as_of >= date(2026, 12, 7):
        return time(15, 20)
    if (not is_derivative) or is_fno_stock:
        return time(15, 5)
    return time(15, 15)


def bot_mis_squareoff_buffer_cutoff(
    as_of: date,
    *,
    is_derivative: bool = True,
    is_fno_stock: bool = False,
    buffer_minutes: int = 5,
) -> time:
    """Return internal bot MIS square-off trigger strictly ahead of Fyers auto-square-off."""
    rms_t = fyers_mis_auto_squareoff(
        as_of,
        is_derivative=is_derivative,
        is_fno_stock=is_fno_stock,
    )
    buf = max(1, int(buffer_minutes))
    return (datetime.combine(as_of, rms_t) - timedelta(minutes=buf)).time()


def resolve_sweep_squareoff_cutoff(
    as_of: date,
    *,
    symbol: str = "",
    exchange: str = "NSE",
    segment: str = "",
    product: str = "",
    contract_symbol: Optional[str] = None,
) -> time:
    """Resolve authoritative intraday square-off cutoff for EOD sweeps (MIS 15:15 buffer vs NRML F&O)."""
    exch = (exchange or "NSE").upper()
    if exch == "MCX":
        return time(23, 15)
    seg_u = str(segment or "").upper()
    is_deriv = exch in ("NFO", "BFO") or "FNO" in seg_u or bool(contract_symbol)
    if str(product or "").upper() == "MIS" and as_of >= date(2026, 12, 7):
        from engine.option_resolver import is_index_symbol

        return bot_mis_squareoff_buffer_cutoff(
            as_of,
            is_derivative=is_deriv,
            is_fno_stock=(is_deriv and not is_index_symbol(str(symbol or ""))),
        )
    return intraday_squareoff_cutoff(as_of, is_derivative=is_deriv)


def is_cas_window(ref_dt: datetime) -> bool:
    """True when ref_dt falls inside NSE/BSE Closing Auction Session (15:30-15:40 IST from 2026-12-07)."""
    d = ref_dt.date()
    t = ref_dt.time()
    if d >= date(2026, 12, 7):
        return time(15, 30) <= t < time(15, 40)
    return time(15, 15) <= t < time(15, 25)


def is_cas_full_window(ref_dt: datetime) -> bool:
    """True throughout CAS order entry AND matching (15:30-15:45 IST from 2026-12-07)."""
    d = ref_dt.date()
    t = ref_dt.time()
    if d >= date(2026, 12, 7):
        return time(15, 30) <= t < time(15, 45)
    return time(15, 15) <= t < time(15, 30)


def is_cas_derivative_dispersion_window(ref_dt: datetime) -> bool:
    """
    True during post-Dec 7, 2026 CAS overlap/post-cash derivative tail (15:25-15:45 IST),
    when cash equities enter CAS close (15:30-15:40) while non-expiring derivatives continue trading until 15:45.
    """
    d = ref_dt.date()
    t = ref_dt.time()
    if d >= date(2026, 12, 7):
        return time(15, 25) <= t <= time(15, 45)
    return False


def closing_vwap_window(ref_dt: datetime, *, is_expiry: bool = False) -> bool:
    """True during expiry closing 30-min VWAP determination window (15:00-15:30 IST)."""
    if not is_expiry:
        return False
    t = ref_dt.time()
    return time(15, 0) <= t <= time(15, 30)


# Effective-dated Jan-2027+ lot size revisions (primary sources:
# NSE/FAOP/76657 Circular 134/2026 dated 2026-09-30, BSE Notice 20260930-58,
# verified verbatim against live Fyers NSE_FO/BSE_FO masters on 2026-12-21).
JAN_2027_LOT_REVISIONS: dict[str, int] = {
    "SENSEX": 25,
    "AMBUJACEM": 1350,
    "APOLLOHOSP": 75,
    "BHEL": 1250,
    "BLUESTARCO": 350,
    "BOSCHLTD": 300,  # NSE/FAOP/78078 (5:1 split + 3:1 bonus = 20x eff. 2026-12-23; Jan 2027+ lot 300, verified live NSE_FO.json)
    "CHOLAFIN": 300,
    "CROMPTON": 2325,
    "DABUR": 1375,
    "FORCEMOT": 30,
    "GODREJCP": 600,
    "HDFCBANK": 750,
    "ICICIGI": 350,
    "ICICILIFE": 1100,
    "IDEA": 36125,
    "INFY": 500,
    "IRFC": 6450,
    "ITC": 1975,
    "KPITTECH": 975,
    "NTPC": 1600,
    "NYKAA": 1575,
    "PATANJALI": 1450,
    "PAYTM": 325,
    "PFC": 1525,
    "PIIND": 225,
    "POLYCAB": 75,
    "RBLBANK": 1275,
    "RECLTD": 1675,
    "RVNL": 2525,
    "SWIGGY": 1925,
    "TATAELXSI": 175,
    "TCS": 250,
    "TMPV": 1750,
    "VEDL": 1975,
    "VOLTAS": 475,
    "WAAREEENER": 225,
}
JAN_2027_LOT_EFFECTIVE_DATE = date(2027, 1, 1)

# NCL / BSE Clearing monthly-reviewed 15% additional exposure margin rule
# for F&O securities where top 10 clients hold >20% of MWPL (eff. 2027-01-01).
# Do NOT hardcode the drifting monthly stock list; ingest via official NCL circular/file.
NCL_ADDITIONAL_EXPOSURE_MARGIN_EFFECTIVE_DATE = date(2027, 1, 1)
NCL_ADDITIONAL_EXPOSURE_MARGIN_PCT = 15.0

# Scheduled NSE single-stock F&O universe changes (primary exchange circulars verified 2027-01-01).
FNO_SCHEDULED_EXCLUSIONS: dict[str, dict[str, str]] = {
    "INOXWIND": {
        "effective_date": "2026-12-30",
        "circular": "NSE/FAOP/77091 (Circular 145/2026)",
    },
    "GODFRYPHLP": {
        "effective_date": "2027-01-27",
        "circular": "NSE/FAOP/77541 (Circular 163/2026)",
    },
    "NBCC": {
        "effective_date": "2027-02-24",
        "circular": "NSE/FAOP/78126 (2026-12-22; no Mar 2027+ series)",
    },
}

FNO_SCHEDULED_ADDITIONS: dict[str, dict[str, str]] = {
    sym: {
        "effective_date": "2027-01-27",
        "circular": "NSE F&O addition circular (2026-12-28); lot sizes due 2027-01-25",
    }
    for sym in ("GESHIP", "HSCL", "MEESHO", "OLAELEC", "THERMAX", "TMCV", "WELCORP")
}


def get_scheduled_fno_universe_events(as_of: Optional[date] = None) -> dict[str, Any]:
    """Return active/upcoming scheduled NSE F&O additions and exclusions relative to ``as_of``."""
    from config.constants import IST

    ref = as_of or datetime.now(IST).date()
    exclusions = []
    for sym, meta in sorted(FNO_SCHEDULED_EXCLUSIONS.items()):
        eff = date.fromisoformat(meta["effective_date"])
        exclusions.append(
            {
                "symbol": sym,
                "effective_date": meta["effective_date"],
                "days_remaining": (eff - ref).days,
                "status": "EFFECTIVE" if ref >= eff else "UPCOMING",
                "circular": meta["circular"],
            }
        )
    additions = []
    for sym, meta in sorted(FNO_SCHEDULED_ADDITIONS.items()):
        eff = date.fromisoformat(meta["effective_date"])
        additions.append(
            {
                "symbol": sym,
                "effective_date": meta["effective_date"],
                "days_remaining": (eff - ref).days,
                "status": "EFFECTIVE" if ref >= eff else "UPCOMING",
                "circular": meta["circular"],
            }
        )
    return {"as_of": ref.isoformat(), "exclusions": exclusions, "additions": additions}


def effective_lot_size(
    symbol: str,
    expiry_date: Optional[date | str] = None,
    default_lot: int = 1,
) -> int:
    """Effective-dated contract lot size transitions for Jan 2027+ expiries.

    Covers BSE Notice 20260930-58 (`SENSEX` 20 -> 25) and NSE/FAOP/76657
    (`35` single-stock F&O lot revisions, verified vs live 2026-12-21 exchange masters).
    Dec 2026 and earlier expiries retain their pre-revision `default_lot`.
    """
    eff_exp: Optional[date] = None
    if isinstance(expiry_date, datetime):
        eff_exp = expiry_date.date()
    elif isinstance(expiry_date, date):
        eff_exp = expiry_date
    elif isinstance(expiry_date, str) and expiry_date.strip():
        try:
            eff_exp = date.fromisoformat(expiry_date.strip()[:10])
        except ValueError:
            eff_exp = None

    clean = (symbol or "").upper().split(":", 1)[-1].strip()
    is_sensex = clean in ("SENSEX", "BSESN", "^BSESN", "BSE SENSEX") or (
        clean.startswith("SENSEX")
        and not clean.startswith("SENSEX50")
        and len(clean) > 6
        and clean[6].isdigit()
    )
    if is_sensex:
        if eff_exp is not None and eff_exp >= JAN_2027_LOT_EFFECTIVE_DATE:
            return JAN_2027_LOT_REVISIONS["SENSEX"]
        return 20
    if eff_exp is not None and eff_exp >= JAN_2027_LOT_EFFECTIVE_DATE:
        if clean in JAN_2027_LOT_REVISIONS:
            return JAN_2027_LOT_REVISIONS[clean]
        for rev_sym, rev_lot in JAN_2027_LOT_REVISIONS.items():
            if rev_sym == "SENSEX":
                continue
            if (
                clean.startswith(rev_sym)
                and len(clean) > len(rev_sym)
                and clean[len(rev_sym)].isdigit()
            ):
                return rev_lot
    return int(default_lot or 1)


def is_cas_order_transition_active(as_of: date) -> bool:
    """SEBI Oct 15, 2026 Phase 2 CAS Limit/Iceberg CTS-to-CAS carry-over rules go live 2027-02-08."""
    return as_of >= date(2027, 2, 8)


def cas_phase(ref_dt: datetime) -> str:
    """Return granular NSE/BSE Closing Auction Session phase at ``ref_dt``."""
    d = ref_dt.date()
    t = ref_dt.time()
    if d >= date(2026, 12, 7):
        if time(15, 30) <= t < time(15, 31):
            return "CAS_REF_PRICE_TRANSITION"
        if time(15, 31) <= t < time(15, 36):
            return "CAS_ORDER_ENTRY_ALL"
        if time(15, 36) <= t < time(15, 40):
            return "CAS_ORDER_ENTRY_LIMIT_ONLY"
        if time(15, 40) <= t < time(15, 45):
            return "CAS_MATCHING"
        if time(15, 50) <= t <= time(16, 0):
            return "POST_CLOSE"
        return "NONE"
    if time(15, 15) <= t < time(15, 25):
        return "CAS_ACTIVE"
    if time(15, 25) <= t < time(15, 30):
        return "CAS_MATCHING"
    return "NONE"


def fno_preopen_phase(
    ref_dt: datetime,
    *,
    instrument_type: str = "FUT",
    is_next_month_final_5d: bool = False,
) -> dict[str, Any]:
    """Return effective-dated F&O Pre-Open session status (09:00-09:15 IST).

    Per NSE/FAOP/74970 (dated 2026-07-01, effective 2026-09-07) and aligned BSE BFO rules:
      - Eligible: Current-month Futures (M1), and Next-month Futures (M2) in final 5 trading days.
      - Excluded: Options (CE/PE), calendar spreads, and far-month futures.
      - From 2026-09-07:
          * 09:00-09:05 IST: ORDER_ENTRY_MARKET_AND_LIMIT
          * 09:05-09:10 IST: ORDER_ENTRY_LIMIT_ONLY (random close 09:08-09:10; no new/mod Market orders)
          * 09:10-09:12 IST: MATCHING
          * 09:12-09:15 IST: BUFFER
      - Pre-2026-09-07 (post Dec 2025 F&O pre-open rollout): 09:00-09:08 order entry, 09:08-09:12 matching.
    """
    itype = (instrument_type or "").upper().strip()
    is_opt = itype in ("OPT", "OPTION", "OPTIONS", "CE", "PE", "SPREAD")
    is_fut = itype in ("FUT", "FUTURE", "FUTURES")
    d = ref_dt.date()
    t = ref_dt.time()

    if is_opt or not is_fut:
        return {
            "in_window": time(9, 0) <= t < time(9, 15),
            "eligible": False,
            "phase": "INELIGIBLE_OPTION_OR_SPREAD",
            "allow_market_orders": False,
            "allow_limit_orders": False,
        }

    if d < date(2025, 12, 8):
        return {
            "in_window": False,
            "eligible": False,
            "phase": "PRE_LAUNCH",
            "allow_market_orders": False,
            "allow_limit_orders": False,
        }

    if not (time(9, 0) <= t < time(9, 15)):
        return {
            "in_window": False,
            "eligible": True,
            "phase": "OUTSIDE_PREOPEN",
            "allow_market_orders": False,
            "allow_limit_orders": False,
        }

    if d >= date(2026, 9, 7):
        if t < time(9, 5):
            return {
                "in_window": True,
                "eligible": True,
                "phase": "ORDER_ENTRY_MARKET_AND_LIMIT",
                "allow_market_orders": True,
                "allow_limit_orders": True,
                "next_month_eligible": is_next_month_final_5d,
            }
        if t < time(9, 10):
            return {
                "in_window": True,
                "eligible": True,
                "phase": "ORDER_ENTRY_LIMIT_ONLY",
                "allow_market_orders": False,
                "allow_limit_orders": True,
                "random_closure_active": t >= time(9, 8),
                "next_month_eligible": is_next_month_final_5d,
            }
        if t < time(9, 12):
            return {
                "in_window": True,
                "eligible": True,
                "phase": "MATCHING",
                "allow_market_orders": False,
                "allow_limit_orders": False,
            }
        return {
            "in_window": True,
            "eligible": True,
            "phase": "BUFFER",
            "allow_market_orders": False,
            "allow_limit_orders": False,
        }

    # Legacy Dec 2025 - Sep 6, 2026 structure
    if t < time(9, 8):
        return {
            "in_window": True,
            "eligible": True,
            "phase": "ORDER_ENTRY_LEGACY",
            "allow_market_orders": True,
            "allow_limit_orders": True,
        }
    if t < time(9, 12):
        return {
            "in_window": True,
            "eligible": True,
            "phase": "MATCHING",
            "allow_market_orders": False,
            "allow_limit_orders": False,
        }
    return {
        "in_window": True,
        "eligible": True,
        "phase": "BUFFER",
        "allow_market_orders": False,
        "allow_limit_orders": False,
    }


def effective_option_tick_size(
    symbol: str,
    *,
    underlying_price: Optional[float] = None,
    master_tick: Optional[float] = None,
    as_of: Optional[date] = None,
) -> Optional[float]:
    """Resolve minimum tick size for option contracts.

    Always prioritizes verified canonical symbol-master ``master_tick > 0``.
    When ``master_tick`` is unavailable:
      - Index options (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, NIFTYNXT50, SENSEX, BANKEX): ₹0.05.
      - Stock options from 2025-11-03 (NSE/FAOP/70382): ₹0.01 if underlying_price < ₹250, else ₹0.05.
      - Missing both ``master_tick`` and ``underlying_price`` for stock options returns ``None``
        (never silently assumes ₹0.05).
    """
    if master_tick is not None and float(master_tick) > 0:
        return round(float(master_tick), 4)

    clean = (symbol or "").upper().split(":", 1)[-1].strip()
    for idx in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "NIFTY", "SENSEX", "BANKEX"):
        if clean.startswith(idx):
            return 0.05

    if as_of is not None and as_of < date(2025, 11, 3):
        return 0.05

    if underlying_price is None or float(underlying_price) <= 0:
        return None
    return 0.01 if float(underlying_price) < 250.0 else 0.05


def _is_us_dst_active(d: date) -> bool:
    """Return True when US Eastern Daylight Time applies (2nd Sun in Mar to 1st Sun in Nov)."""
    # 2nd Sunday in March:
    mar_1 = date(d.year, 3, 1)
    first_sun_mar = 1 + (6 - mar_1.weekday()) % 7
    second_sun_mar = date(d.year, 3, first_sun_mar + 7)
    # 1st Sunday in November:
    nov_1 = date(d.year, 11, 1)
    first_sun_nov = 1 + (6 - nov_1.weekday()) % 7
    first_sun_nov_d = date(d.year, 11, first_sun_nov)
    return second_sun_mar <= d < first_sun_nov_d


def mcx_close(d: Optional[date] = None) -> time:
    """Return authoritative MCX non-agri evening session close in IST.

    Matches official MCX circulars synchronized to US DST transitions:
      - Summer (US DST active, ~Mar 2nd Sun to Nov 1st Sun): 23:30 IST
      - Winter (US Standard Time, ~Nov early to Mar early, e.g. Nov 2, 2026 - Mar 12, 2027): 23:55 IST
    """
    if d is None:
        from config.constants import IST

        ref_d = datetime.now(IST).date()
    else:
        ref_d = d
    return time(23, 30) if _is_us_dst_active(ref_d) else time(23, 55)


def cds_close(d: Optional[date] = None) -> time:
    """Return authoritative NSE/BSE currency derivatives close in IST (17:00 IST)."""
    _ = d
    return time(17, 0)


def resolve_active_market_phase(
    ref_dt: datetime,
    *,
    vwap_active: bool = False,
    cas_active: bool = False,
) -> str:
    """Return canonical active market phase honoring weekends and exchange HolidayRule."""
    from market.calendar import get_holiday_rule

    today = ref_dt.date()
    if today.weekday() >= 5:
        return "CLOSED_WEEKEND"
    hhmm = ref_dt.hour * 100 + ref_dt.minute
    mcx_close_t = mcx_close(today)
    mcx_close_hhmm = mcx_close_t.hour * 100 + mcx_close_t.minute
    hol_rule = get_holiday_rule(today)
    eq_closed_holiday = bool(hol_rule and hol_rule.is_equity_closed)
    mcx_status = hol_rule.mcx_status if hol_rule else "OPEN"
    mcx_open_now = (
        mcx_status == "OPEN"
        or (mcx_status == "MORNING_ONLY" and 900 <= hhmm < 1700)
        or (mcx_status == "EVENING_ONLY" and 1700 <= hhmm < mcx_close_hhmm)
    )
    if eq_closed_holiday:
        return "MCX_ONLY" if (mcx_open_now and 900 <= hhmm < mcx_close_hhmm) else "CLOSED_HOLIDAY"
    cash_close = cash_continuous_close(today, cas_eligible=True)
    deriv_non_exp_close = derivative_close(today, expiring_index=False)
    if hhmm < 900:
        return "PRE_MARKET"
    if 900 <= hhmm < 915:
        return "PRE_OPEN"
    if vwap_active:
        return "EXPIRY_VWAP"
    if hhmm < (cash_close.hour * 100 + cash_close.minute):
        return "CASH_CONTINUOUS"
    if cas_active:
        return "CAS_AUCTION"
    if hhmm < (deriv_non_exp_close.hour * 100 + deriv_non_exp_close.minute):
        return "DERIV_TAIL"
    if hhmm < mcx_close_hhmm and mcx_open_now:
        return "MCX_ONLY"
    return "CLOSED"
