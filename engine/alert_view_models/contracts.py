"""
engine/alert_view_models/contracts.py — Expiry cycle calculations, sector shorthand, and timestamp elapsed formatters.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Optional

from config.constants import IST
from market.rule_schedule import expiry_weekday

logger = logging.getLogger("bot.alert_templates")


INDEX_EXPIRY_WEEKDAY: dict[str, int] = {
    "NIFTY": expiry_weekday("NSE", datetime.now(IST).date()),
    "SENSEX": expiry_weekday("BSE", datetime.now(IST).date()),
}


INDEX_SYMBOLS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"}


SHORT_SECTOR_MAP: dict[str, str] = {
    # Auto & Mobility
    "Automobiles & Mobility": "Auto",
    "Automobile and Auto Components": "Auto",
    "Automobile": "Auto",
    "Automobiles": "Auto",
    "Auto & Ancillaries": "Auto",
    "Auto": "Auto",
    # Banking & Financials
    "Banking & Financial Services": "Banks",
    "Banking": "Banks",
    "Banks": "Banks",
    "Capital Markets & Wealth": "Cap Mkts",
    "Capital Markets": "Cap Mkts",
    "Insurance & Protection": "Insurance",
    "Insurance": "Insurance",
    "Market Indices": "Index",
    "Private Banks": "Pvt Banks",
    "PSU Banks": "PSU Banks",
    "Financial Services": "Fin Serv",
    "Financial Services & Lending": "Finance",
    "Finance": "Finance",
    # IT & Technology
    "Information Technology": "IT",
    "IT, Software & Technology": "IT",
    "Fintech & Consumer Tech": "Fintech",
    "Fintech": "Fintech",
    "Technology": "IT",
    "IT": "IT",
    # Energy, Power & Utilities
    "Oil, Gas & Consumable Fuels": "Energy",
    "Oil & Gas": "Energy",
    "Energy, Power & Green Transition": "Energy",
    "Energy & Utilities": "Energy",
    "Energy": "Energy",
    "Power & Utilities": "Power",
    "Power": "Power",
    # FMCG, Consumption, Retail & Hospitality
    "Fast Moving Consumer Goods": "FMCG",
    "FMCG, Retail & Consumption": "Consumer",
    "FMCG": "FMCG",
    "Consumer Durables": "Durables",
    "Consumer Discretionary": "Consumer",
    "Consumer Cyclical": "Consumer",
    "Consumer Services": "Consumer",
    "Consumer Services & Retail": "Consumer",
    "Hotels, Resorts & Tourism": "Hotels",
    "Hotels & Resorts": "Hotels",
    "Hotels": "Hotels",
    "Hospitality": "Hotels",
    "Retail & E-Commerce": "Retail",
    "Retail": "Retail",
    # Pharma & Healthcare
    "Healthcare & Pharmaceuticals": "Pharma",
    "Pharma & Healthcare": "Pharma",
    "Pharmaceuticals": "Pharma",
    "Healthcare": "Pharma",
    "Pharma": "Pharma",
    # Metals & Mining
    "Metals & Mining": "Metals",
    "Metals": "Metals",
    "Metal": "Metals",
    # Defence & Aerospace
    "Defence & Aerospace": "Defence",
    "Defence": "Defence",
    # Infrastructure & Capital Goods
    "Infrastructure & Capital Goods": "Infra",
    "Infrastructure": "Infra",
    "Infra": "Infra",
    "Capital Goods": "Cap Goods",
    # Realty & Construction
    "Realty & Construction": "Realty",
    "Real Estate & Housing": "Realty",
    "Real Estate": "Realty",
    "Realty": "Realty",
    "Construction Materials": "Cement",
    "Cement": "Cement",
    # Chemicals & Agriculture
    "Specialty Chemicals & Agriculture": "Chemicals",
    "Chemicals": "Chemicals",
    # Telecom & Logistics
    "Telecommunication": "Telecom",
    "Telecom, Ports & Logistics": "Telecom",
    "Telecom, Media & Logistics": "Telecom",
    "Telecom": "Telecom",
    "Logistics": "Logistics",
    # Media
    "Media & Entertainment": "Media",
    "Media": "Media",
    # Textiles & Miscellaneous
    "Textiles & Apparel": "Textiles",
    "Textiles": "Textiles",
    "Aviation": "Aviation",
    # NSE Sector Indices & Standard Index Symbols
    "NIFTY BANK": "Banks",
    "BANKNIFTY": "Banks",
    "NIFTY FINANCIAL SERVICES": "Fin Serv",
    "FINNIFTY": "Fin Serv",
    "NIFTY AUTO": "Auto",
    "NIFTY IT": "IT",
    "NIFTY METAL": "Metals",
    "NIFTY PHARMA": "Pharma",
    "NIFTY FMCG": "FMCG",
    "NIFTY REALTY": "Realty",
    "NIFTY ENERGY": "Energy",
    "NIFTY INFRA": "Infra",
    "NIFTY COMMODITIES": "Commodities",
    "Commodities": "Commodities",
    "MCX Commodities": "Commodities",
    "Energy Commodities": "Energy",
    "Precious Metals": "Metals",
    "Base Metals": "Metals",
    "Industrial Base Metals": "Metals",
    "Agricultural Contracts": "Agri",
    "NIFTY PSE": "PSE",
    "NIFTY MEDIA": "Media",
    "NIFTY CONSUMPTION": "Consumer",
    "NIFTY HEALTHCARE": "Pharma",
    "NIFTY OIL & GAS": "Energy",
    "NIFTY MIDCAP SELECT": "Midcap",
    "MIDCPNIFTY": "Midcap",
    "NIFTY NEXT 50": "Next 50",
    "Broad Market": "Broad Mkt",
    "BROAD_MARKET": "Broad Mkt",
}


HOTEL_SYMBOLS: set[str] = {
    "THELEELA",
    "LEMONTREE",
    "INDIANHMT",
    "INDHOTEL",
    "CHALET",
    "EIHOTEL",
    "ORIENTHOT",
    "TAJGVK",
    "ROHLTD",
    "JUNIPER",
    "SAMHI",
}


RETAIL_SYMBOLS: set[str] = {
    "TRENT",
    "DMART",
    "VBL",
    "SHOPERSTOP",
    "ABFRL",
    "DEVYANI",
    "JUBLFOOD",
    "WESTLIFE",
    "SAPPHIRE",
    "BARBEQUE",
    "RESTCAFE",
}


FMCG_SYMBOLS: set[str] = {
    "HINDUNILVR",
    "ITC",
    "NESTLEIND",
    "BRITANNIA",
    "MARICO",
    "DABUR",
    "TATACONSUM",
    "COLPAL",
    "GODREJCP",
    "EMAMILTD",
    "PGHH",
    "RADICO",
}


def shorten_sector_name(sec: Optional[str], symbol: Optional[str] = None) -> str:
    """Returns clean institutional abbreviation for sector names (e.g. 'Automobiles & Mobility' -> 'Auto')."""
    if symbol:
        sym_clean = (
            str(symbol).upper().replace(".NS", "").replace("NSE:", "").replace("BSE:", "").strip()
        )
        if sym_clean in HOTEL_SYMBOLS:
            return "Hotels"
        if sym_clean in RETAIL_SYMBOLS:
            return "Retail"
        if sym_clean in FMCG_SYMBOLS:
            return "FMCG"

    if not sec or not isinstance(sec, str):
        return ""
    clean = sec.strip()
    if clean in SHORT_SECTOR_MAP:
        return SHORT_SECTOR_MAP[clean]
    clean_lower = clean.lower()
    for full, short in SHORT_SECTOR_MAP.items():
        if full.lower() == clean_lower:
            return short
    # Match on whole words / word boundaries to prevent short tokens (e.g. 'IT') matching inside
    # longer words like 'commodities' or 'utilities'. Prioritize longer key phrases first.
    for full, short in sorted(SHORT_SECTOR_MAP.items(), key=lambda x: len(x[0]), reverse=True):
        pattern = r"\b" + re.escape(full.lower()) + r"\b"
        if re.search(pattern, clean_lower):
            return short
    if " & " in clean:
        parts = clean.split(" & ")
        short_sub = shorten_sector_name(parts[0], symbol=symbol)
        if short_sub and short_sub != parts[0].strip():
            return short_sub
        return parts[0].strip()
    return clean


def get_last_thursday_of_month(year: int, month: int) -> date:
    """Compatibility wrapper for the effective-dated NSE monthly expiry resolver."""
    from market.calendar import get_monthly_expiry_for_month

    return get_monthly_expiry_for_month("NIFTY", year, month)


def resolve_expiry_cycle(
    contract: str = "",
    expiry_date: Optional[str | datetime | date] = None,
    expiry_type: Optional[str] = None,
    dte: Optional[int | float] = None,
    underlying: str = "NIFTY",
    as_of: Optional[datetime | date] = None,
) -> dict[str, Any]:
    """
    Resolves Indian F&O contract expiry cycle and institutional badge:
      - 0DTE / Today's Expiry
      - Current Weekly
      - Next Weekly
      - Current Monthly
      - Next Monthly
      - Far Monthly

    Handles NSE/BSE Index rules (Weekly/Monthly) vs Single-stock equities (Strictly Monthly).
    Parses dates from ISO 'YYYY-MM-DD', 'DD-Mon-YYYY', or contract name patterns.
    """
    if as_of is None:
        as_of_dt = datetime.now(IST)
        today = as_of_dt.date()
    elif isinstance(as_of, datetime):
        as_of_dt = as_of
        today = as_of.date()
    else:
        as_of_dt = datetime.combine(as_of, datetime.min.time())
        today = as_of

    und = (underlying or "NIFTY").upper().strip()
    is_index = und in INDEX_SYMBOLS

    dt: Optional[date] = None

    # 1. Parse from expiry_date if provided
    if expiry_date:
        if isinstance(expiry_date, datetime):
            dt = expiry_date.date()
        elif isinstance(expiry_date, date):
            dt = expiry_date
        elif isinstance(expiry_date, str):
            clean_exp = expiry_date.strip()
            for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d%b%Y", "%d-%B-%Y", "%Y/%m/%d"):
                try:
                    dt = datetime.strptime(clean_exp, fmt).date()
                    break
                except ValueError:
                    continue

    # 2. Extract from contract string if dt is still None
    if dt is None and contract:
        c_upper = contract.upper().strip()
        # Pattern A: e.g. "17-Sep-2026", "17SEP26", "17-09-2026", "17-Sep"
        m = re.search(r"\b(\d{1,2})[- ]?([A-Za-z]{3})[- ]?(\d{2,4})?\b", contract)
        if m:
            day_str, mon_str, yr_str = m.groups()
            month_map = {
                "JAN": 1,
                "FEB": 2,
                "MAR": 3,
                "APR": 4,
                "MAY": 5,
                "JUN": 6,
                "JUL": 7,
                "AUG": 8,
                "SEP": 9,
                "OCT": 10,
                "NOV": 11,
                "DEC": 12,
            }
            mon = month_map.get(mon_str.upper())
            if mon:
                try:
                    day = int(day_str)
                    if yr_str:
                        yr = int("20" + yr_str) if len(yr_str) == 2 else int(yr_str)
                    else:
                        yr = today.year
                    dt = date(yr, mon, day)
                except ValueError:
                    dt = None

        # Pattern B0: Broker YYYYMMDD format e.g. M&M202610272950PE, HAL202609294800PE, UNITDSPR202609291380PE
        if dt is None:
            m_yyyymmdd = re.search(
                r"([A-Za-z0-9_&]+?)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\d*(?:\.\d+)?(?:CE|PE)",
                c_upper,
            )
            if m_yyyymmdd:
                _, yyyy_str, mm_str, dd_str = m_yyyymmdd.groups()
                try:
                    dt = date(int(yyyy_str), int(mm_str), int(dd_str))
                except ValueError:
                    dt = None

        # Pattern B: NSE Weekly format e.g. NIFTY2691725000CE (YY + M + DD)
        # Only index options have weekly expiries; day must be valid 01-31
        if dt is None and is_index:
            m_weekly = re.search(
                r"([A-Za-z0-9_&]+?)(\d{2})([1-9OND])(0[1-9]|[12]\d|3[01])\d*(?:\.\d+)?(?:CE|PE)",
                c_upper,
            )
            if m_weekly:
                _sym, yy_str, m_code, dd_str = m_weekly.groups()
                mon_conv = {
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
                mon = mon_conv.get(m_code)
                if mon:
                    try:
                        yr = int("20" + yy_str)
                        day = int(dd_str)
                        dt = date(yr, mon, day)
                    except ValueError:
                        dt = None

        # Pattern C: NSE Monthly format e.g. RELIANCE26SEP3000PE or MCX CRUDEOIL26OCT8750CE
        if dt is None:
            m_monthly = re.search(r"[A-Z0-9_&]+(\d{2})([A-Z]{3})\d+(?:\.\d+)?(?:CE|PE)", c_upper)
            if m_monthly:
                yy_str, mon_str = m_monthly.groups()
                month_map = {
                    "JAN": 1,
                    "FEB": 2,
                    "MAR": 3,
                    "APR": 4,
                    "MAY": 5,
                    "JUN": 6,
                    "JUL": 7,
                    "AUG": 8,
                    "SEP": 9,
                    "OCT": 10,
                    "NOV": 11,
                    "DEC": 12,
                }
                mon = month_map.get(mon_str)
                if mon:
                    yr = int("20" + yy_str)
                    from market.instruments import COMMODITY_SYMBOLS

                    is_comm = und in COMMODITY_SYMBOLS or "MCX" in c_upper
                    if is_comm:
                        try:
                            from engine.greeks_manager import get_mcx_prompt_expiry_and_dte

                            exp_date_str, c_dte = get_mcx_prompt_expiry_and_dte(
                                und, as_of=date(yr, mon, 1)
                            )
                            dt = datetime.strptime(exp_date_str, "%Y-%m-%d").date()
                            if dte is None:
                                dte = max(0, (dt - today).days)
                        except Exception:
                            dt = None
                    if dt is None:
                        dt = _monthly_contract_expiry(yr, mon, und)

    # 3. Infer target expiry date if still None
    if dt is None:
        from market.instruments import COMMODITY_SYMBOLS

        is_comm = und in COMMODITY_SYMBOLS or "MCX" in (contract or "").upper()
        if is_comm:
            try:
                from engine.greeks_manager import get_mcx_prompt_expiry_and_dte

                exp_date_str, c_dte = get_mcx_prompt_expiry_and_dte(und, as_of=today)
                dt = datetime.strptime(exp_date_str, "%Y-%m-%d").date()
                if dte is None:
                    dte = c_dte
            except Exception:
                dt = None
        if dt is None:
            # If neither exact contract nor explicit expiry_date was provided,
            # suppress speculative calendar inferences to ensure honesty.
            if not contract and not expiry_date:
                dt = None
            elif und in ("NIFTY", "SENSEX"):
                target_weekday = INDEX_EXPIRY_WEEKDAY.get(und, 3)
                days_ahead = (target_weekday - today.weekday()) % 7
                if days_ahead == 0:
                    if as_of_dt.hour > 15 or (as_of_dt.hour == 15 and as_of_dt.minute >= 30):
                        days_ahead = 7
                dt = today + timedelta(days=days_ahead)
            else:
                cur_last_thu = _monthly_contract_expiry(today.year, today.month, und)
                if today <= cur_last_thu:
                    dt = cur_last_thu
                else:
                    next_m = 1 if today.month == 12 else today.month + 1
                    next_y = today.year + 1 if today.month == 12 else today.year
                    dt = _monthly_contract_expiry(next_y, next_m, und)

    # 4. Calculate DTE
    if dt is not None:
        calc_dte = (dt - today).days
        final_dte = int(dte) if dte is not None else calc_dte
    elif dte is not None:
        final_dte = int(dte)
    else:
        final_dte = None

    if dt is None and final_dte is None:
        return {
            "cycle": "",
            "expiry_date": "",
            "raw_date": "",
            "dte": None,
            "is_weekly": False,
            "is_monthly": False,
            "is_0dte": False,
            "badge": "",
        }

    # 5. Classify monthly vs weekly
    # Under SEBI regulations (effective Nov 2024), only NIFTY (NSE) and SENSEX (BSE) offer weekly options.
    # Equities and all other indices (MIDCPNIFTY, BANKNIFTY, FINNIFTY, BANKEX) trade strictly MONTHLY expiries.
    if not is_index or und not in ("NIFTY", "SENSEX"):
        is_monthly = True
        is_weekly = False
    else:
        norm_exp_type = (expiry_type or "").upper()
        if "WEEKLY" in norm_exp_type:
            is_weekly = True
            is_monthly = False
        elif "MONTHLY" in norm_exp_type:
            is_monthly = True
            is_weekly = False
        elif dt:
            # Check if last expiry of calendar month
            is_monthly = (dt + timedelta(days=7)).month != dt.month
            is_weekly = not is_monthly
        else:
            is_weekly = True
            is_monthly = False

    # 6. Determine cycle classification
    cycle_override = (expiry_type or "").upper()
    cycle: str = ""

    if final_dte == 0:
        cycle = "0DTE / Today's Expiry"
    elif final_dte < 0:
        cycle = "Expired"
    elif cycle_override in (
        "CURRENT_WEEKLY",
        "NEXT_WEEKLY",
        "CURRENT_MONTHLY",
        "NEXT_MONTHLY",
        "FAR_MONTHLY",
    ):
        cycle_name_map = {
            "CURRENT_WEEKLY": "Current Weekly",
            "NEXT_WEEKLY": "Next Weekly",
            "CURRENT_MONTHLY": "Current Monthly",
            "NEXT_MONTHLY": "Next Monthly",
            "FAR_MONTHLY": "Far Monthly",
        }
        cycle = cycle_name_map[cycle_override]
    elif is_weekly:
        if final_dte <= 7:
            cycle = "Current Weekly"
        elif 7 < final_dte <= 14:
            cycle = "Next Weekly"
        else:
            cycle = "Far Weekly"
    else:  # is_monthly
        month_diff = (dt.year - today.year) * 12 + (dt.month - today.month) if dt else 0
        if month_diff <= 0:
            if is_index and final_dte <= 7:
                cycle = "Current Weekly & Monthly"
            else:
                cycle = "Current Monthly"
        elif month_diff == 1:
            cycle = "Next Monthly"
        else:
            cycle = "Far Monthly"

    # 7. Construct crisp badge
    dt_str = dt.strftime("%d-%b-%Y") if dt else ""
    if final_dte == 0:
        badge = f"⚡ Today · {dt_str} (0DTE)" if dt_str else "⚡ Today (0DTE)"
    elif final_dte < 0:
        badge = f"Expired · {dt_str}" if dt_str else "Expired"
    else:
        dte_str = f" ({final_dte} DTE)" if final_dte is not None else ""
        badge = f"{dt_str}{dte_str}" if dt_str else f"{dt_str}"

    return {
        "cycle": cycle,
        "expiry_date": dt_str,
        "raw_date": dt.strftime("%Y-%m-%d") if dt else "",
        "dte": final_dte,
        "is_weekly": is_weekly,
        "is_monthly": is_monthly,
        "is_0dte": final_dte == 0,
        "badge": badge,
    }


def _parse_ts_to_dt(ts_str: Optional[str]) -> Optional[datetime]:
    """Parse various timestamp string formats into datetime."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    cleaned = ts_str.replace(" IST", "").strip()
    try:
        return datetime.fromisoformat(cleaned)
    except Exception as e_suppressed:
        logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%d-%m-%Y %H:%M:%S",
        "%d/%m/%Y %H:%M:%S",
        "%H:%M:%S",
    ):
        try:
            dt = datetime.strptime(cleaned, fmt)
            if fmt == "%H:%M:%S":
                from config.constants import now_ist

                now = now_ist()
                dt = dt.replace(year=now.year, month=now.month, day=now.day)
            return dt
        except ValueError:
            continue
    return None


def _format_call_time_and_elapsed(
    call_time_str: Optional[str], update_time_str: Optional[str] = None
) -> tuple[str, str]:
    """
    Returns (formatted_call_time, elapsed_duration_str).
    e.g. ("9:42 AM IST (Today)", " (⏱️ 1h 03m ago)") or ("11 Sep, 9:42 AM IST", " (⏱️ 45m ago)")
    """
    if not call_time_str or not isinstance(call_time_str, str):
        return ("", "")
    dt_call = _parse_ts_to_dt(call_time_str)
    if not dt_call:
        return (call_time_str.strip(), "")

    now_ist = datetime.now(IST).replace(tzinfo=None)
    dt_update = _parse_ts_to_dt(update_time_str) if update_time_str else now_ist
    # If update timestamp is missing or erroneously identical to call time, measure against current IST time
    if not dt_update or dt_update == dt_call:
        dt_update = now_ist

    same_day = (
        dt_call.year == dt_update.year
        and dt_call.month == dt_update.month
        and dt_call.day == dt_update.day
    )
    time_part = dt_call.strftime("%I:%M %p IST").lstrip("0")
    if same_day:
        formatted_call = f"{time_part} (Today)"
    else:
        formatted_call = f"{dt_call.strftime('%d %b')}, {time_part}"

    delta_seconds = int((dt_update - dt_call).total_seconds())
    if delta_seconds < 0:
        delta_seconds = 0

    if delta_seconds < 15:
        elapsed_str = " (⏱️ Just now)"
    elif delta_seconds < 60:
        elapsed_str = f" (⏱️ {delta_seconds}s ago)"
    elif delta_seconds < 3600:
        mins = delta_seconds // 60
        elapsed_str = f" (⏱️ {mins}m ago)"
    elif delta_seconds < 86400:
        hours = delta_seconds // 3600
        mins = (delta_seconds % 3600) // 60
        elapsed_str = f" (⏱️ {hours}h {mins:02d}m ago)" if mins else f" (⏱️ {hours}h ago)"
    else:
        days = delta_seconds // 86400
        hours = (delta_seconds % 86400) // 3600
        elapsed_str = f" (⏱️ {days}d {hours}h ago)" if hours else f" (⏱️ {days}d ago)"

    return (formatted_call, elapsed_str)


def get_no_chase_comparator(
    alert: Any,
    actionable_plan: Optional[dict[str, Any]] = None,
    action_str: str = "",
) -> str:
    """
    Returns 'above' or 'below' for the no-chase limit boundary.
    - If buying (Long equity, Long futures, BUY CE, BUY PE, or target > entry): comparator is 'above'
      (trader should not chase if price/premium surges above the ceiling).
    - If selling / shorting (Short equity, Short futures, SELL CE, SELL PE, or target < entry): comparator is 'below'
      (trader should not chase if price drops below the floor).
    """
    plan = (
        actionable_plan
        if actionable_plan is not None
        else getattr(alert, "actionable_plan", {}) or {}
    )
    act = (action_str or plan.get("action") or "").strip().upper()

    # 1. Check explicit action verb
    if act.startswith("BUY") or "LONG" in act:
        return "above"
    if act.startswith("SELL") or "SHORT" in act:
        return "below"

    # 2. Check if option contract is being traded (defaults to long option)
    if getattr(alert, "option_type", None) or getattr(alert, "alert_type", "") in (
        "OPTIONS_MOMENTUM",
        "GAMMA_BLAST",
    ):
        return "above"

    # 3. Check target vs trigger/entry levels
    tgt = getattr(alert, "target_level", 0.0) or 0.0
    trig = getattr(alert, "trigger_level", 0.0) or getattr(alert, "ltp", 0.0) or 0.0
    if tgt > 0 and trig > 0 and tgt != trig:
        return "above" if tgt > trig else "below"

    # 4. Fallback to alert direction
    dir_val = str(getattr(alert, "direction", "BULLISH")).upper()
    return "above" if dir_val in ("BULLISH", "LONG", "BUY") else "below"


def _monthly_contract_expiry(year, month, underlying="NIFTY"):
    from market.rule_schedule import monthly_expiry
    from market.calendar import get_adjusted_expiry_date

    venue = "BSE" if underlying in ("SENSEX", "BANKEX") else "NFO"
    return get_adjusted_expiry_date(monthly_expiry(year, month, venue), venue)
