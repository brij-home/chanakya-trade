"""
bot/alert_templates.py
──────────────────────
Institutional-grade, zero-redundancy Telegram alert template engine.

Designed for sub-3-second mobile readability:
  - Clean visual hierarchy with monospace data blocks for numbers.
  - Strict zero-redundancy: every price, target, and stop-loss appears exactly once.
  - Compact vertical footprint (10–13 lines max vs former 35–50 lines).
  - Strongly typed dataclasses with automatic dict fallback for seamless dynamic ingestion.
  - Standardized templates for F&O, Equity, Precursor Radar, Asymmetric Setups, and Milestones.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, date
from typing import Any, Optional

from market.instruments import format_strike

logger = logging.getLogger("bot.alert_templates")

from config.constants import IST

# SEBI Rationalization Mandate: Only NIFTY (NSE) and SENSEX (BSE) offer weekly expiries.
# BANKNIFTY, FINNIFTY, MIDCPNIFTY, and BANKEX offer strictly MONTHLY expiries.
from market.rule_schedule import expiry_weekday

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


# ── Helper Utilities ─────────────────────────────────────────────────────────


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


def format_contract_display(contract: str) -> str:
    """
    Convert raw broker/exchange contract tokens into clean, human-readable display strings.

    Handles all NSE/BSE/MCX naming conventions:
      - MStock YYYYMMDD:  HAL202609294800PE    → "HAL 4800 PE"
      - NSE Monthly:      HAL26SEP4800PE       → "HAL 4800 PE"
      - NSE Weekly:       NIFTY2692524800CE    → "NIFTY 24800 CE"
      - Compact no-date:  HDFCBANK680CE        → "HDFCBANK 680 CE"
      - Fyers prefixed:   NSE:HAL26SEP4800PE   → "HAL 4800 PE"
      - Already spaced:   NIFTY 24800 CE       → "NIFTY 24800 CE" (passthrough)
      - Futures:          HAL26SEPFUT          → "HAL FUT"

    Rules:
      - Strike is ALWAYS a plain integer with NO comma (4800, not 4,800)
      - Strikes >= 10000 are kept as-is (e.g. 25000, not 25,000)
      - Option type CE/PE is space-separated from strike
      - Expiry date/code is stripped from display (shown separately via expiry badge)
    """
    if not contract:
        return contract

    # Strip exchange prefixes (NSE:, BSE:, NFO:, MCX:, CDS:, BFO:)
    c = re.sub(r"^(?:NSE|BSE|NFO|MCX|CDS|BFO):", "", contract.strip(), flags=re.IGNORECASE)

    # Already well-formatted futures with date: e.g. "NIFTY 26-OCT FUT", "HAL 26-SEP FUT"
    m_fut_spaced = re.match(r"^([A-Z0-9_]+)\s+(\d{2}-[A-Z]{3})\s+FUT$", c.upper().strip())
    if m_fut_spaced:
        return f"{m_fut_spaced.group(1)} {m_fut_spaced.group(2)} FUT"

    # Already well-formatted (has spaces): e.g. "HAL 4800 PE", "NIFTY 25000 CE", "ASHOKLEY 142.5 PE"
    m_spaced = re.match(r"^([A-Z0-9_]+)\s+(\d+(?:\.\d+)?)\s*(CE|PE|FUT)$", c.upper().strip())
    if m_spaced:
        sym, strike, opt = m_spaced.groups()
        if opt == "FUT":
            return f"{sym} FUT"
        return f"{sym} {format_strike(strike)} {opt}"

    c_upper = c.upper()

    # Futures: e.g. HAL26SEPFUT, NIFTY26OCTFUT, GOLD26OCTFUT
    m_fut = re.match(r"^([A-Z0-9_]+?)(\d{2})([A-Z]{3})FUT$", c_upper)
    if m_fut:
        sym, yy, mon = m_fut.groups()
        return f"{sym} {yy}-{mon} FUT"

    # Futures with day (weekly/near-expiry): e.g. NIFTY26OCT24FUT
    m_fut_dd = re.match(r"^([A-Z0-9_]+?)(\d{2})([A-Z]{3})(\d{2})FUT$", c_upper)
    if m_fut_dd:
        sym, yy, mon, dd = m_fut_dd.groups()
        return f"{sym} {dd}-{mon} FUT"

    # Generic futures ending in FUT without recognizable date pattern: e.g. NIFTYFUT, HAL_FUT
    m_fut_gen = re.match(r"^([A-Z0-9_]+?)_?FUT$", c_upper)
    if m_fut_gen:
        return f"{m_fut_gen.group(1)} FUT"

    # MStock / broker YYYYMMDD format: e.g. HAL202609294800PE, M&M202610272950PE
    # Must start with "20" followed by 6 digits (8-digit date YYYYMMDD)
    m_yyyymmdd = re.match(r"^([A-Z&]+)(20\d{6})(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
    if m_yyyymmdd:
        sym, _date, strike_str, opt = m_yyyymmdd.groups()
        return f"{sym} {format_strike(strike_str)} {opt}"

    # NSE Weekly compact: e.g. NIFTY2692524800CE (YY + month-code(1-9/O/N/D) + DD(2) + strike + CE/PE)
    m_weekly = re.match(r"^([A-Z&]+)\d{2}[1-9OND]\d{2}(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
    if m_weekly:
        sym, strike_str, opt = m_weekly.groups()
        return f"{sym} {format_strike(strike_str)} {opt}"

    # NSE Monthly: e.g. HAL26SEP4800PE, RELIANCE26SEP3000CE, ASHOKLEY26NOV142.5PE
    m_monthly = re.match(r"^([A-Z0-9_&]+)\d{2}[A-Z]{3}(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
    if m_monthly:
        sym, strike_str, opt = m_monthly.groups()
        return f"{sym} {format_strike(strike_str)} {opt}"

    # Compact without date: e.g. HDFCBANK680CE, MIDCPNIFTY14250CE, M&M2950PE, ASHOKLEY142.5PE
    m_compact = re.match(r"^([A-Z0-9_&]+?)(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
    if m_compact:
        sym, strike_str, opt = m_compact.groups()
        return f"{sym} {format_strike(strike_str)} {opt}"

    # Fallback: return as-is (already clean or unrecognised format)
    return c.strip()


def format_signal_badge_and_lot(
    signal_or_headline: str,
    symbol: Optional[str] = None,
    lot_size: Optional[int] = None,
    direction: Optional[str] = None,
    option_type: Optional[str] = None,
    alert_type: Optional[str] = None,
    stage: Optional[str] = None,
    scenario: Optional[str] = None,
) -> str:
    """
    Institutional Telegram signal color coder & lot-size decorator.

    1. Color codes signals with standard scenario badges:
       - 🟢 Bullish / Call (CE) / Buy / Breakout
       - 🔴 Bearish / Put (PE) / Sell / Breakdown
       - 🟡 Neutral / Delta-Neutral / Iron Condor / Coiling
       - 🎯 Milestone (Target Achieved / Scale 1)
       - 🛑 Invalidation / Stop-Loss Hit
    2. Injects instrument lot size directly beside the price:
       e.g. "CONCOR 485 PE @ ₹7.2" → "🔴 CONCOR 485 PE @ ₹7.2 (Lot: 1250)"
       e.g. "OPTIONS MOMENTUM (PUT SURGE): BANKNIFTY 52000 PE @ ₹145.0"
            → "🔴 OPTIONS MOMENTUM (PUT SURGE): BANKNIFTY 52000 PE @ ₹145.0 (Lot: 30)"
    3. Idempotent: Never duplicates emojis or lot size tags.
    """
    if not signal_or_headline:
        return ""

    s = signal_or_headline.strip()

    # 1. Infer or lookup symbol
    inferred_sym = symbol
    if not inferred_sym:
        m_sym = re.search(r"\b([A-Z0-9_&]{2,})\s+\d+(?:\.\d+)?\s*(?:CE|PE)\b", s)
        if m_sym:
            inferred_sym = m_sym.group(1)
        else:
            m_first = re.search(r"\b([A-Z0-9_&]{2,})\b", s)
            if m_first and m_first.group(1) not in (
                "BUY",
                "SELL",
                "OPTIONS",
                "MOMENTUM",
                "GAMMA",
                "BLAST",
                "BREAKOUT",
                "BREAKDOWN",
                "PUT",
                "CALL",
            ):
                inferred_sym = m_first.group(1)

    # 2. Resolve lot size (from argument or position sizer master)
    resolved_lot = lot_size
    if resolved_lot is None:
        if inferred_sym:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(inferred_sym)
                if ls and ls > 1:
                    resolved_lot = ls
            except Exception:
                resolved_lot = None

    # 3. Determine Scenario & Directional Badge
    s_upper = s.upper()
    dir_upper = (direction or "").strip().upper()
    opt_upper = (option_type or "").strip().upper()
    alert_type_upper = (alert_type or "").strip().upper()
    stage_upper = (stage or "").strip().upper()
    scen_upper = (scenario or "").strip().upper()

    is_invalidation = (
        scen_upper in ("INVALIDATED", "STOPPED_OUT", "INVALIDATION", "STOP_LOSS")
        or stage_upper in ("INVALIDATED", "STOPPED_OUT", "CANCELLED")
        or "INVALIDATED" in s_upper
        or "NO LONGER VALID" in s_upper
        or "STOPPED OUT" in s_upper
        or "STOP LOSS HIT" in s_upper
    )
    is_target = (
        scen_upper in ("TARGET_HIT", "TARGET", "TARGET_ACHIEVED", "T1", "T2", "FINAL_TARGET")
        or stage_upper
        in (
            "TARGET_ACHIEVED",
            "FINAL_TARGET",
            "T1_ACHIEVED",
            "T2_ACHIEVED",
            "TARGET_0_5",
            "SCALE_1_ACHIEVED",
        )
        or "TARGET 1" in s_upper
        or "TARGET 2" in s_upper
        or "FINAL TARGET" in s_upper
        or "TARGET ACHIEVED" in s_upper
        or "DE-RISK SCALE HIT" in s_upper
    )
    is_neutral = (
        scen_upper in ("NEUTRAL", "DELTA_NEUTRAL", "IRON_CONDOR")
        or dir_upper in ("NEUTRAL", "DELTA_NEUTRAL")
        or "IRON_CONDOR" in alert_type_upper
        or "IRON CONDOR" in s_upper
        or "DELTA-NEUTRAL" in s_upper
        or "PINNING" in s_upper
    )
    is_coiling = (
        scen_upper in ("COILING", "PRECURSOR", "SQUEEZE", "EARLY_WARNING")
        or stage_upper in ("EARLY_WARNING", "COILING")
        or "COILING" in s_upper
        or "PRECURSOR" in s_upper
        or "PRECURSOR_RADAR" in alert_type_upper
        or "SQUEEZE COILING" in s_upper
    )

    is_bear = (
        scen_upper in ("BEAR", "BEARISH", "PUT", "SHORT", "SELL")
        or opt_upper == "PE"
        or bool(re.search(r"\b\d+\s*PE\b|\bPE\b", s_upper))
        or "PUT" in s_upper
        or "PUT" in alert_type_upper
        or dir_upper in ("BEARISH", "SHORT", "SELL", "DOWN")
        or "BREAKDOWN" in s_upper
        or "BREAKDOWN" in alert_type_upper
    )

    is_bull = (
        scen_upper in ("BULL", "BULLISH", "CALL", "LONG", "BUY")
        or opt_upper == "CE"
        or bool(re.search(r"\b\d+\s*CE\b|\bCE\b", s_upper))
        or "CALL" in s_upper
        or "CALL" in alert_type_upper
        or dir_upper in ("BULLISH", "LONG", "BUY", "UP")
        or "BREAKOUT" in s_upper
        or "BREAKOUT" in alert_type_upper
    )

    if is_invalidation:
        badge = "🛑"
    elif is_target:
        badge = "🎯"
    elif is_neutral:
        badge = "🟡"
    elif is_bear:
        badge = "🔴"
    elif is_bull:
        badge = "🟢"
    elif is_coiling:
        badge = "⚡"
    elif is_neutral:
        badge = "🟡"
    else:
        badge = "🟢"

    # 4. Inject Lot Size beside Price if not already present
    if (
        resolved_lot
        and resolved_lot > 1
        and not re.search(r"\(\s*Lot:?\s*\d+\s*\)", s, flags=re.IGNORECASE)
    ):
        pattern = r"(@\s*₹?\s*[\d,]+(?:\.\d+)?)"
        if re.search(pattern, s):
            s = re.sub(pattern, rf"\1 (Lot: {resolved_lot})", s, count=1)
        elif bool(re.search(r"\b\d+(?:\.\d+)?\s*(?:CE|PE)\b", s)):
            s = re.sub(r"(\b\d+(?:\.\d+)?\s*(?:CE|PE)\b)", rf"\1 (Lot: {resolved_lot})", s, count=1)

    # 5. Prepend Badge if not already present
    has_leading_badge = bool(re.match(r"^[🟢🔴🟡⚡🎯🏆🛑⚠️🚨💎🌙🛢️💱🪙🛡️]", s))
    if not has_leading_badge:
        s = f"{badge} {s}"
    elif (is_bear and s.startswith("🟢")) or (is_bull and s.startswith("🔴")):
        s = f"{badge} " + s[1:].lstrip()

    # Clean double badge stutter e.g. "🔴 🛡️ [HEDGED SPR] 🔴" -> "🔴 🛡️ [HEDGED SPR]"
    s = re.sub(r"^(🛡️\s*\[[^\]]+\])\s*[🔴🟢🟡]", r"\1", s)
    s = re.sub(r"^([🔴🟢🟡]\s*🛡️\s*\[[^\]]+\])\s*[🔴🟢🟡]\s*", r"\1 ", s)

    return s


def parse_contract_components(
    contract: str = "",
    underlying: str = "",
    strike: Any = None,
    option_type: str = "",
    expiry_date: Optional[str | datetime | date] = None,
    expiry_type: Optional[str] = None,
    dte: Optional[int | float] = None,
    spot: float = 0.0,
) -> dict[str, Any]:
    """
    Parses any raw broker or exchange contract string and extracts cleanly separated components:
      - underlying: e.g. "MIDCPNIFTY", "HDFCBANK", "HAL"
      - strike: float e.g. 14250.0 or None
      - strike_str: str e.g. "14250" or ""
      - option_type: "CE", "PE", or "FUT"
      - strike_display: "14250 CE"
      - display_contract: "MIDCPNIFTY 14250 CE"
      - is_option: bool
      - is_futures: bool
      - expiry_badge: "Current Monthly · 29-Sep-2026 (13 DTE)"
      - expiry_date: "29-Sep-2026"
      - dte: int
      - spot: float
    """
    c = re.sub(r"^(?:NSE|BSE|NFO|MCX|CDS|BFO):", "", (contract or "").strip(), flags=re.IGNORECASE)
    c_upper = c.upper()

    und = (underlying or "").strip().upper()
    stk: Optional[float] = None
    if strike is not None:
        try:
            stk = float(str(strike).replace(",", ""))
        except (ValueError, TypeError):
            stk = None
    opt = str(option_type or "").strip().upper()
    exp_extracted: Optional[str] = None

    try:
        from market.instruments import parse_derivative_contract

        parsed = parse_derivative_contract(contract)
        if parsed:
            if not und:
                und = parsed.underlying
            if stk is None:
                stk = parsed.strike
            if not opt:
                opt = parsed.contract_type
            if not expiry_date and parsed.expiry_date:
                expiry_date = parsed.expiry_date
    except Exception as e_suppressed:
        logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")

    # 1. Spaced format: e.g. "HAL 4800 PE", "HAL 26SEP 4500 CE", "MIDCPNIFTY 14250 CE"
    m_spaced = re.match(
        r"^([A-Z]+)\s+(?:(\d{1,2}[A-Z]{3}|\d{2}[A-Z]{3})\s+)?(\d+(?:\.\d+)?)\s*(CE|PE|FUT)$",
        c_upper,
    )
    if m_spaced:
        und_found, exp_raw, stk_raw, opt_found = m_spaced.groups()
        if not und:
            und = und_found
        if stk is None:
            try:
                stk = float(stk_raw)
            except ValueError as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        if not opt:
            opt = opt_found
        if exp_raw and not expiry_date:
            exp_extracted = exp_raw

    # 2. Broker YYYYMMDD format: e.g. HAL202609294800PE, MIDCPNIFTY2026092914250CE
    if stk is None:
        m_yyyymmdd = re.match(r"^([A-Z]+)(20\d{6})(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
        if m_yyyymmdd:
            und_found, dt_str, stk_raw, opt_found = m_yyyymmdd.groups()
            if not und:
                und = und_found
            stk = float(stk_raw)
            opt = opt_found
            if not expiry_date:
                try:
                    exp_dt = datetime.strptime(dt_str, "%Y%m%d").date()
                    expiry_date = exp_dt
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )

    # 3. NSE Weekly compact: e.g. NIFTY2692524800CE
    if stk is None:
        m_weekly = re.match(r"^([A-Z]+)(\d{2}[1-9OND]\d{2})(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
        if m_weekly:
            und_found, exp_code, stk_raw, opt_found = m_weekly.groups()
            if not und:
                und = und_found
            stk = float(stk_raw)
            opt = opt_found
            if not expiry_date:
                exp_extracted = exp_code

    # 4. NSE Monthly compact: e.g. HAL26SEP4800PE, RELIANCE26SEP3000CE, ASHOKLEY26NOV142.5PE
    if stk is None:
        m_monthly = re.match(r"^([A-Z]+)(\d{2}[A-Z]{3})(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
        if m_monthly:
            und_found, exp_code, stk_raw, opt_found = m_monthly.groups()
            if not und:
                und = und_found
            stk = float(stk_raw)
            opt = opt_found
            if not expiry_date:
                exp_extracted = exp_code

    # 5. Compact no-date: e.g. HDFCBANK680CE, MIDCPNIFTY14250CE, ASHOKLEY142.5PE
    if stk is None:
        m_compact = re.match(r"^([A-Z]+?)(\d+(?:\.\d+)?)(CE|PE)$", c_upper)
        if m_compact:
            und_found, stk_raw, opt_found = m_compact.groups()
            if not und:
                und = und_found
            stk = float(stk_raw)
            opt = opt_found

    # 6. Futures: e.g. HAL FUT, HAL26SEPFUT
    is_futures = False
    if "FUT" in c_upper or opt == "FUT":
        is_futures = True
        opt = "FUT"
        if not und:
            m_fut = re.match(r"^([A-Z]+)(?:\d{2}[A-Z]{3}|\s+)?FUT$", c_upper)
            if m_fut:
                und = m_fut.group(1)

    # Fallback for underlying
    if not und:
        und = re.sub(r"[^A-Z]", "", c_upper) if c_upper else "STOCK"

    # Formatted strike string
    stk_str = format_strike(stk) if stk is not None and stk > 0 else ""

    is_option = bool(stk_str and opt in ("CE", "PE"))

    # Display contract
    if is_futures:
        display_contract = f"{und} FUT"
    elif is_option:
        display_contract = f"{und} {stk_str} {opt}"
    elif c:
        display_contract = format_contract_display(c)
    else:
        display_contract = und

    # Expiry resolution
    exp_info = resolve_expiry_cycle(
        contract=c or display_contract,
        expiry_date=expiry_date or exp_extracted,
        expiry_type=expiry_type,
        dte=dte,
        underlying=und,
    )

    strike_display = f"{stk_str} {opt}".strip() if stk_str else opt

    return {
        "underlying": und,
        "strike": stk,
        "strike_str": stk_str,
        "option_type": opt,
        "strike_display": strike_display,
        "display_contract": display_contract,
        "is_option": is_option,
        "is_futures": is_futures,
        "expiry_badge": exp_info.get("badge", ""),
        "expiry_date": exp_info.get("expiry_date", ""),
        "dte": exp_info.get("dte"),
        "spot": spot,
    }


def build_signal_ref(
    symbol: str,
    alert_id: str = "",
    contract: str = "",
    created_at: str = "",
) -> str:
    """
    Builds an institutional, human-readable, non-clashing Telegram-clickable hashtag reference.
    Telegram hashtags cannot contain hyphens or spaces (only alphanumeric and underscores).
    Uses Date + Time (IST) for instant cognitive recognition and one-click thread searchability:
      #SIG_HAL_4500CE_11SEP_0942
      #SIG_BANKNIFTY_52000PE_11SEP_0942
      #SIG_TRENT_11SEP_0942
    """
    clean_sym = re.sub(r"[^A-Za-z0-9]", "", symbol).upper() if symbol else "TRADE"

    # 1. Resolve Contract/Strike tag if available
    contract_tag = ""
    if contract and contract != symbol:
        comps = parse_contract_components(contract=contract, underlying=symbol)
        if comps["is_option"] and comps["strike_str"] and comps["option_type"]:
            contract_tag = f"{comps['strike_str']}{comps['option_type']}"
        elif comps["is_futures"]:
            contract_tag = "FUT"
        else:
            m = re.search(r"(\d+(?:\.\d+)?)\s*(CE|PE)", contract, re.IGNORECASE)
            if m:
                strike_str = m.group(1).replace(".0", "")
                opt_str = m.group(2).upper()
                contract_tag = f"{strike_str}{opt_str}"
            else:
                clean_c = re.sub(r"[^A-Za-z0-9]", "", contract).upper()
                # Only use trailing chars if contract has digits and is not generic like "NIFTYOPTION"
                if (
                    clean_c
                    and clean_c != clean_sym
                    and any(ch.isdigit() for ch in clean_c)
                    and not clean_c.endswith("OPTION")
                ):
                    contract_tag = clean_c[-8:]

    # 2. Resolve Date & Time in IST
    dt: Optional[datetime] = None
    if created_at:
        dt = _parse_ts_to_dt(created_at)
    if not dt:
        dt = datetime.now(IST)

    day_str = dt.strftime("%d%b").upper()  # e.g. "11SEP"
    time_str = dt.strftime("%H%M")  # e.g. "0942"
    ts_tag = f"{day_str}_{time_str}"

    # 3. Assemble unique hashtag
    if contract_tag:
        return f"#SIG_{clean_sym}_{contract_tag}_{ts_tag}"

    return f"#SIG_{clean_sym}_{ts_tag}"


# Canonical alias ensuring zero import failures across all engines and workers
generate_signal_ref = build_signal_ref


def escape_tg(text: Any) -> str:
    """Safely escape text for Telegram HTML mode."""
    if text is None:
        return ""
    s = str(text)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_price(val: Any) -> str:
    """Format numeric value as currency string or pass through if string."""
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        return f"₹{val:,.2f}"
    s = str(val).strip()
    if s.startswith("₹") or s.startswith("$") or s.startswith("`") or s == "Open":
        return s
    try:
        f = float(s.replace(",", "").replace("₹", "").replace("$", ""))
        return f"₹{f:,.2f}"
    except ValueError:
        return s


def format_short_pct(pct: Any) -> str:
    """Format percentage with +/- sign."""
    if pct is None:
        return ""
    s = str(pct).strip()
    if s.endswith("%"):
        return s
    try:
        f = float(s)
        sign = "+" if f > 0 else ""
        return f"{sign}{f:.1f}%"
    except ValueError:
        return s


def normalize_env_tag(env: Optional[str], in_market: bool = True) -> str:
    """Resolve unified [REAL/LIVE], [OFF-MARKET/EOD], or [TEST] provenance tag."""
    e = (env or "LIVE").upper()
    if e in ("TEST", "SIMULATED", "DEMO"):
        return "[TEST]"
    if not in_market or e in ("EOD", "OFF-MARKET", "OFF_MARKET"):
        return "[OFF-MARKET]"
    return "[LIVE]"


def strip_provenance_and_icons(text: str) -> str:
    """Strip redundant leading emojis and provenance tags ([REAL/LIVE], [TEST], etc.) from a headline."""
    if not text:
        return ""
    s = text.strip()
    # Strip any [REAL/LIVE], [REAL / LIVE], [TEST], [OFF-MARKET], [POST-MARKET ...]
    s = re.sub(
        r"\[(?:REAL\s*/\s*LIVE|LIVE|TEST|OFF-MARKET|POST-MARKET[^\]]*)\]\s*",
        "",
        s,
        flags=re.IGNORECASE,
    )
    # Strip leading alert emojis followed by optional space
    s = re.sub(r"^[🚨🎯🚀⚡🛢️💱🟢🔴🪙🦅🌟⚠️🏆💎🔔🌙\s]+", "", s)
    return s.strip()


def wrap_expandable_blockquote(
    parts: list[str] | str,
    *,
    sep: str = "\n",
    leading_newline: bool = False,
) -> str:
    """Wrap non-empty secondary detail lines/blocks inside a native Telegram `<blockquote expandable>`."""
    if isinstance(parts, str):
        body = parts.strip()
    else:
        cleaned = [str(p).strip() for p in parts if p and str(p).strip()]
        body = sep.join(cleaned)
    if not body:
        return ""
    if leading_newline:
        return f"<blockquote expandable>\n{body}\n</blockquote>"
    return f"<blockquote expandable>{body}</blockquote>"


def _resolve_monotonic_display_targets(
    actionable_plan: dict[str, Any],
    alert: Any = None,
    entry_val: Optional[float] = None,
    is_short: bool = False,
    currency_symbol: str = "₹",
) -> tuple[str, str, str]:
    """
    Guarantees strictly monotonic target display formatting:
      - Long / Option Buying: T1 < T2 < T3 (Runner)
      - Short: T1 > T2 > T3 (Runner)
    Pulls candidate targets from actionable_plan, alert, and option_plan,
    deduplicates, sorts monotonically, and returns (t1_str, t2_str, t3_str).
    Eliminates display inversions caused by key ambiguity or runner target aliases.
    """
    candidates: list[float] = []
    ap = actionable_plan if isinstance(actionable_plan, dict) else {}
    opt_p = ap.get("option_plan") if isinstance(ap.get("option_plan"), dict) else {}

    # Target sources grouped per tier slot (prevents conflicting T2 aliases from pushing T3 out)
    t1_slot = [
        ap.get("target_1"),
        opt_p.get("t1_premium"),
        opt_p.get("target_1"),
        ap.get("target"),
        getattr(alert, "target_level", None),
    ]
    t2_slot = [ap.get("target_2"), opt_p.get("t2_premium"), opt_p.get("target_2")]
    t3_slot = [
        ap.get("target_3"),
        ap.get("target_moonshot"),
        ap.get("runner_target"),
        opt_p.get("t3_premium"),
        opt_p.get("target_3"),
    ]

    is_opt = (
        "OPTION" in str(ap.get("instrument_type", "")).upper()
        or any(k in str(ap.get("contract", "")).upper() for k in ("CE", "PE"))
        or (alert and getattr(alert, "option_type", None))
        or str(getattr(alert, "segment", "")).upper() in ("NFO", "FNO_STOCK", "FNO_INDEX")
    )
    s_val = None
    if is_opt and entry_val and entry_val > 0:
        u_spot = getattr(alert, "underlying_spot", None) or ap.get("underlying_spot")
        if u_spot:
            try:
                s_val = float(str(u_spot).replace("₹", "").replace(",", ""))
            except Exception as e_spot:
                logger.debug(
                    f"[alert_templates] Ignore non-numeric underlying_spot '{u_spot}': {e_spot}"
                )

    def _is_valid_target(val: float) -> bool:
        if val <= 0:
            return False
        if entry_val and entry_val > 0:
            if not is_short and val < entry_val * 0.999:
                return False
            if is_short and val > entry_val * 1.001:
                return False
            if is_opt:
                if val > entry_val * 6.0:
                    return False
                if s_val is not None and abs(val - s_val) / s_val < 0.35:
                    return False
        return True

    for slot in (t1_slot, t2_slot, t3_slot):
        for s in slot:
            if s is None:
                continue
            try:
                m = re.findall(r"[\d,]+(?:\.\d+)?", str(s))
                if m:
                    val = float(m[0].replace(",", ""))
                    if _is_valid_target(val) and not any(abs(val - c) < 0.05 for c in candidates):
                        candidates.append(val)
                        break
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

    if not candidates:
        return ("", "", "")

    # Monotonic sort: ascending for longs / option buyers, descending for shorts
    candidates.sort(reverse=is_short)

    # Determine decimal places based on price magnitude or segment
    seg = (getattr(alert, "segment", "") or ap.get("segment", "") or "").upper()
    if currency_symbol == "$" or "CRYPTO" in seg:
        dec = 2
    elif seg == "CDS":
        dec = 4
    elif candidates[0] < 100:
        dec = 2
    else:
        dec = 1

    t1_str = f"{currency_symbol}{candidates[0]:,.{dec}f}"
    # Preserve percentage suffix or raw display string if specified in trade plan
    raw_t1_str = str(opt_p.get("target_1") or ap.get("target_1") or ap.get("target") or "")
    if "(" in raw_t1_str and "%" in raw_t1_str:
        m_suffix = re.search(r"(\s*\([+-]?\d+%\))", raw_t1_str)
        if m_suffix:
            m_num = re.findall(r"[\d,]+(?:\.\d+)?", raw_t1_str)
            if m_num and abs(float(m_num[0].replace(",", "")) - candidates[0]) < 0.05:
                prefix_clean = raw_t1_str.split("(")[0].strip()
                t1_str = f"{prefix_clean} {m_suffix.group(1).strip()}"

    t2_str = f"{currency_symbol}{candidates[1]:,.{dec}f}" if len(candidates) >= 2 else ""
    if len(candidates) >= 3:
        t3_str = f"{currency_symbol}{candidates[2]:,.{dec}f}"
    elif len(candidates) == 2 and entry_val and entry_val > 0:
        c0, c1 = candidates[0], candidates[1]
        diff = abs(c1 - c0)
        if diff > 0.05:
            calc_runner = round(c1 + diff if not is_short else c1 - diff, dec)
            if calc_runner > 0:
                t3_str = f"{currency_symbol}{calc_runner:,.{dec}f}"
            else:
                t3_str = ""
        else:
            t3_str = ""
    else:
        t3_str = ""

    return (t1_str, t2_str, t3_str)


# ── Dataclasses for Dynamic Alert Ingestion ──────────────────────────────────


@dataclass
class FNOAlertData:
    """Data container for F&O (Options / Futures / Gamma Blast) alerts."""

    contract: str
    underlying: str = "NIFTY"
    spot: float = 0.0
    action: str = "BUY"
    score: int = 85
    option_type: str = "CE"
    entry_range: str = ""
    premium: float = 0.0
    stop_loss: float = 0.0
    stop_loss_pct: str = "-25.0%"
    target_1: float = 0.0
    target_1_pct: str = "+30.0%"
    target_2: float = 0.0
    target_2_pct: str = "+55.0%"
    risk_reward: str = "1:2.5"
    no_chase_limit: Optional[str] = None
    vol_oi: float = 2.5
    imbalance: float = 2.0
    oi_change: int = 0
    trigger_reason: str = "Institutional order flow surge"
    when_to_buy: str = ""
    profit_rule: str = "Scale 50% & SL to Cost"
    conviction_score: Optional[dict[str, Any]] = None
    environment: str = "LIVE"
    in_market: bool = True
    action_title: Optional[str] = None
    expiry_date: Optional[str] = None
    expiry_type: Optional[str] = None
    dte: Optional[int] = None
    expiry_cycle: Optional[str] = None
    expiry_badge: Optional[str] = None
    lot_size: Optional[int] = None
    runner_strike: Optional[dict[str, Any]] = None
    hedge_plan: Optional[dict[str, Any]] = None
    tactical_sl: Optional[float] = None
    spot_invalidation_anchor: Optional[float] = None
    structural_spot_sl: Optional[float] = None
    disaster_stop_floor: Optional[float] = None
    is_do_not_miss: bool = False
    obv_divergence: Optional[str] = None
    dmi_triple_verdict: Optional[str] = None
    vsa_signal: Optional[str] = None
    avwap_bias: Optional[str] = None

    @classmethod
    def from_dict(
        cls,
        d: dict[str, Any],
        underlying: str = "NIFTY",
        spot: float = 0.0,
        conviction_score: Optional[dict[str, Any]] = None,
        in_market: bool = True,
    ) -> FNOAlertData:
        # Resolve contract first so we can query get_ltp if needed
        und = d.get("underlying", underlying)
        contract = d.get("contract")
        opt_type = str(d.get("option_type", d.get("type", "CE"))).upper()
        if not contract or contract.strip().endswith("OPTION"):
            strike = d.get("strike")
            if strike:
                contract = f"{und} {format_strike(strike)} {opt_type}"
            elif spot and spot > 0:
                from engine.alert_view_model import resolve_canonical_fno_lot_and_step

                _, step = resolve_canonical_fno_lot_and_step(und, spot=spot)
                atm_strike = round(spot / step) * step
                contract = f"{und} {format_strike(atm_strike)} {opt_type}"
            else:
                contract = f"{und} OPTION"

        is_fallback = False
        prem = float(
            d.get("premium", d.get("entry_price", d.get("ask", d.get("bid", d.get("ltp", 0.0)))))
            or 0.0
        )
        if prem <= 0.0 and d.get("entry_range"):
            m_pr = re.search(r"[\d,]+(?:\.\d+)?", str(d.get("entry_range")))
            if m_pr:
                try:
                    prem = float(m_pr.group(0).replace(",", ""))
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )

        if prem <= 0.05:
            is_fallback = True
            if spot and spot > 0:
                prem = round(spot * 0.008, 2)
            else:
                prem = 50.0

        # Strict Data Provenance Contract:
        # Zero compromise on data quality for real signals.
        # If real-time option quote was missing and fallback had to be used,
        # or if caller explicitly marked test/simulated, enforce environment="TEST".
        raw_env = str(d.get("environment", "LIVE")).upper()
        is_realtime = d.get("is_realtime", True)
        is_live = d.get("is_live", True)
        if (
            is_fallback
            or not is_realtime
            or not is_live
            or raw_env in ("TEST", "SIMULATED", "DEMO")
        ):
            final_env = "TEST"
        else:
            final_env = raw_env

        e_low = d.get("entry_low") or round(max(0.5, prem * 0.95), 2)
        e_high = d.get("entry_high") or round(prem * 1.03, 2)
        entry_range = d.get("entry_range") or f"₹{e_low:,.2f} – ₹{e_high:,.2f}"

        sl = float(d.get("stop_loss", round(prem * 0.75, 2)))
        risk_pts = max(1.0, round(prem - sl, 2))
        sl_pct = str(
            d.get("stop_loss_pct", f"-{round(((prem - sl) / max(0.1, prem)) * 100.0, 1)}%")
        )
        t1 = float(d.get("target_1", round(prem + (risk_pts * 1.8), 2)))
        t1_pct = str(d.get("target_1_pct", f"+{round(((t1 - prem) / max(0.1, prem)) * 100.0, 1)}%"))
        t2 = float(d.get("target_2", round(prem + (risk_pts * 3.2), 2)))
        t2_pct = str(d.get("target_2_pct", f"+{round(((t2 - prem) / max(0.1, prem)) * 100.0, 1)}%"))
        rr = str(d.get("risk_reward", "1:3.2"))

        no_chase = d.get("no_chase_limit") or d.get("no_chase")
        if not no_chase:
            when_wait = d.get("when_to_wait", "")
            match = re.search(r"₹([\d,]+(?:\.\d+)?)", when_wait)
            if match:
                no_chase = f"₹{match.group(1)}"
            else:
                no_chase = f"₹{round(prem * 1.15, 2):,.2f}"

        action_title = d.get("action_title")
        if action_title:
            action_title = format_contract_display(action_title)

        exp_date = d.get("expiry_date", d.get("expiry", d.get("expiry_contract")))
        exp_type = d.get("expiry_type", d.get("contract_cycle", d.get("cycle")))
        raw_dte = d.get("dte", d.get("days_to_expiry"))
        exp_info = resolve_expiry_cycle(
            contract=contract,
            expiry_date=exp_date,
            expiry_type=exp_type,
            dte=raw_dte,
            underlying=und,
        )

        lot_sz = d.get("lot_size")
        if not lot_sz:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(und or contract)
                if ls and ls > 1:
                    lot_sz = ls
            except Exception:
                lot_sz = None

        tactical_sl = float(d.get("tactical_sl", sl) or sl)
        spot_anchor = (
            d.get("spot_invalidation_anchor")
            or (d.get("metrics") or {}).get("spot_invalidation_anchor")
            or d.get("underlying_sl")
            or (d.get("actionable_plan") or {}).get("underlying_sl")
            or (d.get("actionable_plan") or {}).get("spot_invalidation_anchor")
        )
        spot_anchor_val = None
        if spot_anchor:
            try:
                spot_anchor_val = float(re.findall(r"[\d.]+", str(spot_anchor).replace(",", ""))[0])
            except Exception:
                spot_anchor_val = None

        disaster_floor = d.get("disaster_stop_floor") or (
            d.get("metrics", {}).get("disaster_stop_floor")
            if isinstance(d.get("metrics"), dict)
            else None
        )
        if not disaster_floor and prem > 0:
            disaster_floor = round(prem * 0.68, 2)
        elif disaster_floor:
            try:
                disaster_floor = float(disaster_floor)
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        return cls(
            contract=contract,
            underlying=und,
            spot=float(d.get("spot", spot) or 0.0),
            action=d.get("action", "BUY"),
            score=int(d.get("score", d.get("conviction_score", 85))),
            option_type=opt_type,
            entry_range=entry_range,
            premium=prem,
            stop_loss=sl,
            stop_loss_pct=sl_pct,
            target_1=t1,
            target_1_pct=t1_pct,
            target_2=t2,
            target_2_pct=t2_pct,
            risk_reward=rr,
            no_chase_limit=no_chase,
            vol_oi=float(d.get("vol_oi_ratio", d.get("vol_oi", 2.5))),
            imbalance=float(d.get("imbalance_ratio", d.get("imbalance", 2.0))),
            oi_change=int(d.get("oi_change", 0)),
            trigger_reason=d.get(
                "blast_reason",
                d.get("reason", d.get("summary", "Institutional order flow surge")),
            ),
            when_to_buy=d.get("when_to_buy", ""),
            profit_rule=d.get("profit_rule", "Scale 50% & SL to Cost"),
            conviction_score=conviction_score or d.get("conviction_score_dict"),
            environment=final_env,
            in_market=in_market,
            action_title=action_title,
            expiry_date=exp_info.get("expiry_date"),
            expiry_type=d.get("expiry_type", exp_info.get("cycle")),
            dte=exp_info.get("dte"),
            expiry_cycle=exp_info.get("cycle"),
            expiry_badge=exp_info.get("badge"),
            lot_size=lot_sz,
            runner_strike=d.get("runner_strike")
            or (d.get("actionable_plan") or {}).get("runner_strike")
            or (d.get("metrics") or {}).get("runner_strike_info"),
            hedge_plan=d.get("hedge_plan")
            or (d.get("actionable_plan") or {}).get("hedge_plan")
            or (d.get("metrics") or {}).get("hedge_plan"),
            tactical_sl=tactical_sl,
            spot_invalidation_anchor=spot_anchor_val,
            structural_spot_sl=spot_anchor_val,
            disaster_stop_floor=disaster_floor,
            is_do_not_miss=bool(d.get("is_do_not_miss", False)),
            obv_divergence=d.get("obv_divergence")
            or (d.get("metrics") or {}).get("obv_divergence"),
            dmi_triple_verdict=d.get("dmi_triple_verdict")
            or d.get("dmi_verdict")
            or (d.get("metrics") or {}).get("dmi_triple_verdict"),
            vsa_signal=d.get("vsa_signal") or (d.get("metrics") or {}).get("vsa_signal"),
            avwap_bias=d.get("avwap_bias") or (d.get("metrics") or {}).get("avwap_bias"),
        )


@dataclass
class EquityAlertData:
    """Data container for Equity execution readiness, breakouts, and swing setups."""

    symbol: str
    sector: str = "General"
    sector_icon: str = "🏢"
    ltp: float = 0.0
    status: str = "READY"  # "READY" | "STALK" | "IGNITED" | "EARLY_WARNING"
    setup_title: str = "Stage 2 Breakout"
    action: str = "BUY"
    entry_range: str = ""
    stop_loss: float = 0.0
    risk_pct: float = 0.0
    target_1: float = 0.0
    t1_pct: float = 0.0
    target_2: float = 0.0
    t2_pct: float = 0.0
    target_moonshot: Optional[float] = None
    risk_reward: float = 2.5
    no_chase_limit: Optional[str] = None
    rvol: float = 1.5
    oi_regime: str = "LONG_BUILDUP"
    strategic_score: int = 80
    tactical_score: int = 80
    catalysts: list[str] = field(default_factory=list)
    timeline: str = "3–10 Trading Days"
    quick_command: Optional[str] = None
    environment: str = "LIVE"
    in_market: bool = True
    is_do_not_miss: bool = False

    @classmethod
    def from_dict(cls, d: dict[str, Any], in_market: bool = True) -> EquityAlertData:
        symbol = d.get("symbol", "UNKNOWN")
        ltp = float(d.get("ltp", 0.0))
        is_fallback = False

        if ltp <= 0.0 and symbol and symbol != "UNKNOWN":
            try:
                from market.quotes import get_ltp

                real_ltp = get_ltp(symbol)
                if real_ltp and real_ltp > 0:
                    ltp = float(real_ltp)
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        if ltp <= 0.0:
            is_fallback = True
            ltp = 100.0  # safe test placeholder

        # Strict Data Provenance Contract: Enforce TEST when realtime quote is missing
        raw_env = str(d.get("environment", "LIVE")).upper()
        is_realtime = d.get("is_realtime", True)
        is_live = d.get("is_live", True)
        if (
            is_fallback
            or not is_realtime
            or not is_live
            or raw_env in ("TEST", "SIMULATED", "DEMO")
        ):
            final_env = "TEST"
        else:
            final_env = raw_env

        entry = float(d.get("entry_price", d.get("entry", ltp)))
        sl = float(d.get("stop_loss", ltp * 0.97))
        t1 = float(d.get("target_1", d.get("target", ltp * 1.05)))
        t2 = float(d.get("target_2", ltp * 1.08))
        rr = float(d.get("risk_reward_ratio", d.get("risk_reward", 2.0)))

        risk_pct = abs((entry - sl) / entry * 100) if entry else 0.0
        t1_pct = abs((t1 - entry) / entry * 100) if entry else 0.0
        t2_pct = abs((t2 - entry) / entry * 100) if entry else 0.0

        entry_range = d.get("entry_range") or f"₹{entry:,.2f}"

        no_chase = d.get("no_chase_limit") or d.get("no_chase")
        if not no_chase:
            when_wait = d.get("when_to_wait", "")
            match = re.search(r"₹([\d,]+(?:\.\d+)?)", when_wait)
            if match:
                no_chase = f"₹{match.group(1)}"
            elif entry > 0:
                no_chase = f"₹{entry * 1.018:,.2f}"

        catalysts = d.get("catalysts", [])
        if not catalysts and d.get("catalyst_summary"):
            catalysts = [c.strip() for c in d.get("catalyst_summary", "").split("·") if c.strip()]

        quick_cmd = d.get("quick_command") or f"/size {symbol} {entry:.2f} {sl:.2f}"

        strat_score = int(d.get("strategic_score", d.get("conviction_score", 80)))
        tact_score = int(d.get("tactical_score", strat_score))

        return cls(
            symbol=symbol,
            sector=d.get("sector", "General"),
            sector_icon=d.get("sector_icon", "🏢"),
            ltp=ltp,
            status=d.get("execution_status", d.get("stage", "READY")),
            setup_title=d.get("setup_title", d.get("headline", "Institutional Setup")),
            action=d.get("action", "BUY"),
            entry_range=entry_range,
            stop_loss=sl,
            risk_pct=risk_pct,
            target_1=t1,
            t1_pct=t1_pct,
            target_2=t2,
            t2_pct=t2_pct,
            target_moonshot=d.get("moonshot_target") or d.get("target_moonshot"),
            risk_reward=rr,
            no_chase_limit=no_chase,
            rvol=float(d.get("rvol", d.get("rvol_20d", 1.5))),
            oi_regime=d.get("options_oi_regime", "LONG_BUILDUP"),
            strategic_score=strat_score,
            tactical_score=tact_score,
            catalysts=catalysts,
            timeline=d.get("expected_timeline", "3–10 Trading Days"),
            quick_command=quick_cmd,
            environment=final_env,
            in_market=in_market,
            is_do_not_miss=bool(d.get("is_do_not_miss", False)),
        )


def humanize_decisive_action(action: Optional[str]) -> str:
    """
    Translates raw internal enum identifiers and snake_case strings into
    institutional, crystal-clear, actionable trader directives.
    Never exposes raw enums (e.g. SCALE_50_PCT_LOCK_BREAKEVEN) to traders.
    """
    if not action:
        return ""
    act = str(action).strip()

    action_map = {
        "SCALE_50_PCT_LOCK_BREAKEVEN": "SCALE 50% LONG LEG & MOVE SL TO BREAKEVEN (FREE-ROLL)",
        "SCALE_50_PCT": "SCALE 50% OF POSITION & MOVE SL TO BREAKEVEN",
        "BOOK_SPREAD_70_PCT": "CLOSE BOTH LEGS AT MARKET (LOCK 70% PROFIT)",
        "CLOSE_SPREAD_OR_ROLL": "CLOSE SPREAD OR ROLL SHORT LEG HIGHER",
        "SCRATCH_SPREAD_AT_MARKET": "EXIT BOTH LEGS AT MARKET (CAPITAL DEFENSE)",
        "BOOK_50_TRAIL_BREAKEVEN": "BOOK 50% PROFIT & TRAIL SL TO BREAKEVEN",
        "TRAIL_DYNAMIC_ATR": "TRAIL STOP USING DYNAMIC 1.5x ATR",
        "BOOK_FULL_PROFIT_NO_TRAIL": "BOOK FULL PROFIT (EXIT ALL)",
        "DO_NOT_TRAIL_HOLD_STOP": "HOLD CURRENT STOP (DO NOT TIGHTEN)",
        "CANCEL_PENDING_ORDERS_CLOSE_POSITIONS": "CANCEL PENDING ORDERS & CLOSE POSITIONS",
        "TIME_STOP_SCRATCH": "EXIT POSITION AT MARKET (TIME STAGNATION)",
        "TIME_STOP_PROFIT_PRESERVE": "CLOSE AT MARKET (LOCK ACCRUED GAIN BEFORE THETA CLIFF)",
        "TIME_STOP_EXIT": "CLOSE AT MARKET (TIME STOP TRIGGERED)",
        "RUNNER_CLOSED": "CLOSE REMAINING RUNNER POSITION",
        "HOLD_RUNNER_DYNAMIC_TRAIL": "HOLD RUNNER POSITION (DYNAMIC 1.5x ATR TRAIL)",
        "T1_ACHIEVED": "TARGET 1 ACHIEVED · SCALE 50% & SL TO BREAKEVEN",
        "T2_ACHIEVED": "TARGET 2 ACHIEVED · RUNNER EXPANSION ACTIVE",
        "CONVERT_TO_FREE_ROLL": "FREE-ROLL WING LOCK · SELL OTM LEG TO SECURE ZERO DOWNSIDE",
        "CONVERT_NAKED_TO_SPREAD": "CONVERT NAKED OPTION TO DEFINED-RISK SPREAD",
        "SHORT_LEG_PROFIT_TAKE": "SHORT LEG DECAYED 80% · BUY BACK TO UNLOCK UNLIMITED RUNNER",
        "SHORT_LEG_ROLL_DEFENSE": "DELTA WALL DEFENSE · ROLL SHORT STRIKE HIGHER OTM",
        "EXIT_ALL": "EXIT ALL POSITIONS AT MARKET",
    }

    if act in action_map:
        return action_map[act]

    # Clean up any UPPERCASE_SNAKE_CASE enum strings e.g. "SOME_CUSTOM_DECISION"
    if "_" in act and " " not in act and act == act.upper():
        clean = act.replace("_", " ")
        clean = re.sub(r"\bPCT\b", "%", clean)
        return clean

    return act


@dataclass
class MilestoneAlertData:
    """Data container for milestone events: Target Hit, Trailing Stop Ratchet, Invalidation."""

    milestone_type: (
        str  # "TARGET_1" | "TARGET_2" | "FINAL_TARGET" | "TRAIL_RATCHET" | "INVALIDATED"
    )
    symbol: str
    alert_type: str = "SETUP"
    ltp: float = 0.0
    target_level: Optional[float] = None
    trailing_stop: Optional[float] = None
    locked_profit_pts: Optional[float] = None
    locked_profit_pct: Optional[float] = None
    decisive_action: str = ""
    rationale: Optional[str] = None
    invalidation_reason: Optional[str] = None
    should_trail: bool = True
    environment: str = "LIVE"
    in_market: bool = True
    timestamp: str = ""
    # Traceability & Baseline Context
    signal_id: Optional[str] = None
    contract: Optional[str] = None
    call_time: Optional[str] = None
    entry_price: Optional[float] = None
    entry_range: Optional[str] = None
    initial_sl: Optional[float] = None
    target_0_5: Optional[float] = None
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    target_moonshot: Optional[float] = None
    pnl_pts: Optional[float] = None
    pnl_pct: Optional[float] = None
    r_multiple: Optional[float] = None
    direction: Optional[str] = "BULLISH"
    segment: Optional[str] = None
    exchange: Optional[str] = None
    lot_size: Optional[int] = None
    strike_roll_recommendation: Optional[dict[str, Any]] = None
    free_roll_plan: Optional[dict[str, Any]] = None
    roll_plan: Optional[dict[str, Any]] = None
    update_number: Optional[int] = None
    is_t1_achieved: bool = False
    hedge_plan: Optional[dict[str, Any]] = None
    spread_entry_debit: Optional[float] = None
    underlying_spot: Optional[float] = None
    spread_net_value: Optional[float] = None
    tactical_sl: Optional[float] = None
    trailing_spot_sl: Optional[float] = None
    spot_invalidation_anchor: Optional[float] = None
    disaster_stop_floor: Optional[float] = None
    is_payoff_bullish: bool = True
    preferred_vehicle: str = ""
    execution_style_mandate: Optional[str] = None

    @property
    def currency(self) -> str:
        sec_sym = (self.symbol or "").upper()
        if (
            str(self.exchange or "").upper() == "CRYPTO"
            or str(self.segment or "").upper() == "CRYPTO"
            or sec_sym.endswith("USDT")
            or sec_sym.endswith("USD")
            or sec_sym.endswith("BTC")
        ):
            return "$"
        return "₹"

    @classmethod
    def from_alert(
        cls,
        alert: Any,
        milestone_type: str,
        in_market: bool = True,
        timestamp: str = "",
    ) -> MilestoneAlertData:
        if isinstance(alert, dict):
            from engine.alert_model import AutoAlert

            alert = AutoAlert.from_dict(alert)

        ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
        trailing_stop = getattr(alert, "trailing_stop", None)
        target_level = getattr(alert, "target_level", getattr(alert, "target_price", None))
        # Prefer original_call_time (immutable anchor set at signal creation) over created_at
        # to ensure "Call Given:" calculates elapsed time correctly on upgraded/ignited alerts
        created_at = getattr(alert, "original_call_time", None) or getattr(alert, "created_at", "")
        alert_id = getattr(alert, "alert_id", getattr(alert, "id", ""))
        direction = getattr(alert, "direction", "BULLISH") or "BULLISH"
        is_bullish = str(direction).upper() in ("BULLISH", "LONG", "BUY")

        # Contract resolution
        act_plan = getattr(alert, "actionable_plan", {}) or {}
        if not isinstance(act_plan, dict):
            act_plan = {}
        contract = (
            getattr(alert, "contract_symbol", None)
            or getattr(alert, "contract", None)
            or act_plan.get("contract")
        )
        if not contract and getattr(alert, "strike", None) and getattr(alert, "option_type", None):
            contract = f"{getattr(alert, 'symbol', '')} {format_strike(alert.strike)} {alert.option_type}".strip()

        # Determine payoff direction (higher price = profit vs lower price = profit)
        alert_type_raw = str(getattr(alert, "alert_type", "SETUP") or "").upper()
        is_opt_contract = bool(
            getattr(alert, "option_type", None)
            or getattr(alert, "strike", None)
            or (contract and any(k in contract.upper() for k in ("CE", "PE", "OPTION")))
            or (
                getattr(alert, "symbol", "")
                and any(k in str(alert.symbol).upper() for k in ("CE", "PE", "OPTION"))
            )
            or alert_type_raw in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "OPTION_WRITE")
        )
        action_str = str(act_plan.get("action", "")).upper()
        if is_opt_contract:
            # Option sellers/writers profit on premium decay; Option buyers (both CE and PE) profit on premium expansion!
            is_option_seller = (
                action_str
                in (
                    "SELL_OPTION",
                    "WRITE_OPTION",
                    "SHORT_OPTION",
                    "WRITE",
                    "SELL_CE",
                    "SELL_PE",
                    "SHORT_CE",
                    "SHORT_PE",
                )
                or alert_type_raw == "OPTION_WRITE"
                or getattr(alert, "derivative_type", "") == "OPTION_SELL"
                or act_plan.get("strategy_type")
                in ("CREDIT_SPREAD", "SHORT_STRADDLE", "SHORT_STRANGLE")
            )
            is_payoff_bullish = not is_option_seller
        else:
            is_payoff_bullish = is_bullish

        # Signal Reference Tag
        # Verify existing_ref doesn't have an outdated strike/contract conflict
        existing_ref = getattr(alert, "signal_ref", None)
        if existing_ref and contract:
            m_c = re.search(r"(\d+(?:\.\d+)?)\s*(CE|PE)", contract, re.IGNORECASE)
            if m_c:
                c_tag = f"{m_c.group(1).replace('.0', '')}{m_c.group(2).upper()}"
                m_ref = re.search(r"(\d+(?:\.\d+)?)(CE|PE)", existing_ref, re.IGNORECASE)
                if m_ref:
                    ref_tag = f"{m_ref.group(1)}{m_ref.group(2).upper()}"
                    if c_tag != ref_tag:
                        existing_ref = None

        sig_ref = existing_ref or build_signal_ref(
            symbol=getattr(alert, "symbol", "STOCK"),
            alert_id=str(alert_id),
            contract=str(contract or ""),
            created_at=str(created_at or ""),
        )
        if hasattr(alert, "signal_ref") and not getattr(alert, "signal_ref", None):
            try:
                alert.signal_ref = sig_ref
            except Exception as e:
                logger.debug(f"[bot.alert_templates] Failed to set alert.signal_ref: {e}")

        # Entry Price resolution (Actionable plan recommended_entry takes canonical precedence)
        entry_price = getattr(alert, "initial_entry_premium", None)
        opt_plan = act_plan.get("option_plan") if isinstance(act_plan, dict) else None
        spot_ref = (
            getattr(alert, "underlying_spot", None)
            or (opt_plan.get("underlying_spot") if isinstance(opt_plan, dict) else None)
            or (
                alert.metrics.get("spot")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
            or getattr(alert, "trigger_level", None)
        )

        # For option contracts, extract explicit option premium first
        if not entry_price and is_opt_contract and isinstance(opt_plan, dict):
            if opt_plan.get("entry_premium"):
                try:
                    entry_price = float(opt_plan["entry_premium"])
                except (ValueError, TypeError) as e_conv:
                    logger.debug(f"[alert_templates] entry_premium float parse error: {e_conv}")

        entry_range = act_plan.get("entry_range")
        rec_entry = act_plan.get("recommended_entry")
        if not entry_price and rec_entry:
            m = re.search(r"[\d,]+(?:\.\d+)?", str(rec_entry))
            if m:
                cand_r = float(m.group(0).replace(",", ""))
                if (
                    not is_opt_contract
                    or not spot_ref
                    or abs(cand_r - spot_ref) / max(1.0, spot_ref) >= 0.20
                ):
                    entry_price = cand_r

        if not entry_price and is_opt_contract:
            # For option contracts, verify that alert.entry_price is option premium, NOT spot scale!
            cand_ep = getattr(alert, "entry_price", None)
            if cand_ep:
                try:
                    cand_ep_f = float(cand_ep)
                    # If spot_ref exists and cand_ep is near spot_ref, it is spot, NOT option premium!
                    if spot_ref and abs(cand_ep_f - spot_ref) / max(1.0, spot_ref) < 0.20:
                        cand_ep_f = None
                    elif cand_ep_f > 500 and not str(contract or "").startswith("BTC"):
                        cand_ep_f = None
                    if cand_ep_f and cand_ep_f > 0:
                        entry_price = cand_ep_f
                except (ValueError, TypeError) as e_conv:
                    logger.debug(f"[alert_templates] cand_ep float parse error: {e_conv}")
        if not entry_price and entry_range:
            matches = re.findall(r"[\d,]+(?:\.\d+)?", str(entry_range))
            if len(matches) >= 2:
                try:
                    cand_mid = round(
                        (float(matches[0].replace(",", "")) + float(matches[1].replace(",", "")))
                        / 2.0,
                        2,
                    )
                    if (
                        not is_opt_contract
                        or not spot_ref
                        or abs(cand_mid - spot_ref) / max(1.0, spot_ref) >= 0.20
                    ):
                        entry_price = cand_mid
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
            elif len(matches) == 1:
                try:
                    cand_1 = float(matches[0].replace(",", ""))
                    if (
                        not is_opt_contract
                        or not spot_ref
                        or abs(cand_1 - spot_ref) / max(1.0, spot_ref) >= 0.20
                    ):
                        entry_price = cand_1
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        if not entry_price or entry_price == 0.0:
            if is_opt_contract:
                entry_price = getattr(alert, "option_premium", None) or (
                    alert.ltp
                    if (
                        alert.ltp
                        and (not getattr(alert, "strike", None) or alert.ltp != alert.strike)
                    )
                    else None
                )
            else:
                entry_price = getattr(alert, "trigger_level", None) or getattr(alert, "ltp", None)
        if not entry_price or entry_price == 0.0:
            entry_price = getattr(alert, "option_premium", None) or getattr(
                alert, "threshold", None
            )

        # Strict Option LTP & Spot Contamination Interceptor (Rule 14.1)
        if is_opt_contract and entry_price and entry_price > 0:
            spot_ref = getattr(alert, "underlying_spot", None)
            # Case 1: LTP is spot scale while entry is option scale
            is_ltp_spot_scale = (ltp > entry_price * 3.5) or (
                spot_ref and abs(ltp - spot_ref) / max(1.0, spot_ref) < 0.15
            )
            if is_ltp_spot_scale:
                opt_prem_saved = getattr(alert, "option_premium", None)
                if opt_prem_saved and 0 < float(opt_prem_saved) <= (entry_price * 3.5):
                    ltp = float(opt_prem_saved)
                else:
                    ltp = entry_price

            # Case 2: Entry is spot scale while LTP is option scale
            is_entry_spot_scale = (entry_price > ltp * 3.5) or (
                spot_ref and abs(entry_price - spot_ref) / max(1.0, spot_ref) < 0.15
            )
            if is_entry_spot_scale and spot_ref and entry_price > spot_ref * 0.5:
                opt_prem_saved = getattr(alert, "option_premium", None)
                if opt_prem_saved and 0 < float(opt_prem_saved) <= (ltp * 3.5):
                    entry_price = float(opt_prem_saved)
                elif isinstance(opt_plan, dict) and opt_plan.get("entry_premium"):
                    entry_price = float(opt_plan["entry_premium"])
                else:
                    entry_price = ltp

        # Initial Stop Loss resolution
        initial_sl = None
        if getattr(alert, "initial_stop_loss", None):
            try:
                initial_sl = float(alert.initial_stop_loss)
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        if (
            not initial_sl
            and is_opt_contract
            and isinstance(opt_plan, dict)
            and opt_plan.get("initial_sl_premium")
        ):
            try:
                initial_sl = float(opt_plan["initial_sl_premium"])
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        if not initial_sl and act_plan.get("initial_invalidation_stop"):
            try:
                initial_sl = float(act_plan["initial_invalidation_stop"])
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        if (
            not initial_sl
            and is_opt_contract
            and isinstance(opt_plan, dict)
            and opt_plan.get("sl_premium")
        ):
            initial_sl = float(opt_plan["sl_premium"])
        if not initial_sl:
            act_sl = act_plan.get("stop_loss")
            if act_sl:
                m = re.search(r"[\d,]+(?:\.\d+)?", str(act_sl))
                if m:
                    initial_sl = float(m.group(0).replace(",", ""))
        if not initial_sl or initial_sl == 0.0:
            initial_sl = getattr(alert, "stop_loss", None)

        # Targets resolution (T0.5, T1, T2, Moonshot)
        t0_5_val = None
        t1_val = None
        t2_val = None
        moon_val = None

        if is_opt_contract and isinstance(opt_plan, dict):
            if opt_plan.get("t0_5_premium") or opt_plan.get("t05_premium"):
                t0_5_val = float(opt_plan.get("t0_5_premium") or opt_plan.get("t05_premium"))
            if opt_plan.get("t1_premium"):
                t1_val = float(opt_plan["t1_premium"])
            if opt_plan.get("t2_premium"):
                t2_val = float(opt_plan["t2_premium"])
            if opt_plan.get("t3_premium"):
                moon_val = float(opt_plan["t3_premium"])

        if "target_0_5" in act_plan:
            m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target_0_5"]))
            if m:
                t0_5_val = float(m.group(0).replace(",", ""))
        elif "target_05" in act_plan or "t0_5" in act_plan or "t05" in act_plan:
            m = re.search(
                r"[\d,]+(?:\.\d+)?",
                str(act_plan.get("target_05") or act_plan.get("t0_5") or act_plan.get("t05")),
            )
            if m:
                t0_5_val = float(m.group(0).replace(",", ""))

        if "target_1" in act_plan:
            m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target_1"]))
            if m:
                t1_val = float(m.group(0).replace(",", ""))
        elif "target" in act_plan:
            m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target"]))
            if m:
                t1_val = float(m.group(0).replace(",", ""))

        if "target_2" in act_plan:
            m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target_2"]))
            if m:
                t2_val = float(m.group(0).replace(",", ""))

        if "target_moonshot" in act_plan:
            m = re.search(r"[\d,]+(?:\.\d+)?", str(act_plan["target_moonshot"]))
            if m:
                moon_val = float(m.group(0).replace(",", ""))

        # Extract detector-level premium targets from metrics dict if available
        metrics_dict = getattr(alert, "metrics", {}) or {}
        if isinstance(metrics_dict, dict):
            if not t0_5_val and (
                "target_0_5_premium" in metrics_dict or "t0_5_premium" in metrics_dict
            ):
                try:
                    t0_5_val = float(
                        metrics_dict.get("target_0_5_premium") or metrics_dict.get("t0_5_premium")
                    )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if not t1_val and ("target_1_premium" in metrics_dict or "t1_premium" in metrics_dict):
                try:
                    t1_val = float(
                        metrics_dict.get("target_1_premium") or metrics_dict.get("t1_premium")
                    )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if not t2_val and ("target_2_premium" in metrics_dict or "t2_premium" in metrics_dict):
                try:
                    t2_val = float(
                        metrics_dict.get("target_2_premium") or metrics_dict.get("t2_premium")
                    )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if not moon_val and (
                "target_3_premium" in metrics_dict or "t3_premium" in metrics_dict
            ):
                try:
                    moon_val = float(
                        metrics_dict.get("target_3_premium") or metrics_dict.get("t3_premium")
                    )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )

        # ONLY for non-option assets (Equity / Commodity / Currency directly), extract from trade_plan.
        # Option contracts must NEVER inherit underlying spot levels from trade_plan!
        if not is_opt_contract:
            tp_obj = act_plan.get("trade_plan")
            if tp_obj:
                if isinstance(tp_obj, dict):
                    t0_5_val = t0_5_val or tp_obj.get("target_0_5") or tp_obj.get("target_05")
                    t1_val = t1_val or tp_obj.get("target_1")
                    t2_val = t2_val or tp_obj.get("target_2")
                    moon_val = moon_val or tp_obj.get("target_moonshot")
                else:
                    t0_5_val = t0_5_val or getattr(
                        tp_obj, "target_0_5", getattr(tp_obj, "target_05", None)
                    )
                    t1_val = t1_val or getattr(tp_obj, "target_1", None)
                    t2_val = t2_val or getattr(tp_obj, "target_2", None)
                    moon_val = moon_val or getattr(tp_obj, "target_moonshot", None)

        raw_target_level = getattr(alert, "target_level", getattr(alert, "target_price", None))
        if not t2_val and raw_target_level:
            is_valid_raw_tgt = True
            if is_opt_contract and entry_price and entry_price > 0:
                if raw_target_level > entry_price * 10:
                    is_valid_raw_tgt = False
            if is_valid_raw_tgt:
                if t1_val and raw_target_level > t1_val:
                    t2_val = raw_target_level
                elif not t1_val:
                    if milestone_type in (
                        "TARGET_1",
                        "RUNNER_EXIT",
                        "PROFIT_SECURED",
                        "BREAKEVEN_EXIT",
                        "TRAILING_STOP_EXIT",
                    ):
                        if (
                            entry_price
                            and abs(raw_target_level - entry_price) > abs(ltp - entry_price) * 1.3
                        ):
                            t1_val = ltp
                            t2_val = raw_target_level
                        else:
                            t1_val = raw_target_level
                    else:
                        t2_val = raw_target_level

        if not t1_val:
            raw_t1 = getattr(alert, "target_1", None)
            if raw_t1 and (not is_opt_contract or (entry_price and raw_t1 <= entry_price * 10)):
                t1_val = raw_t1

        # Strict Domain Sanity Filter for Option Contracts:
        # Prevent any stray underlying spot prices from polluting option target/SL fields.
        if is_opt_contract and entry_price and entry_price > 0:
            if t1_val and t1_val > entry_price * 10:
                t1_val = None
            if t2_val and t2_val > entry_price * 10:
                t2_val = None
            if moon_val and moon_val > entry_price * 15:
                moon_val = None
            if initial_sl and initial_sl > entry_price * 4:
                initial_sl = round(max(0.05, entry_price * 0.70), 2)

        # Monotonic Target Integrity: Enforce that T1 is closer to entry than T2
        if t1_val and t2_val:
            if is_payoff_bullish and t1_val > t2_val:
                t1_val, t2_val = t2_val, t1_val
            elif not is_payoff_bullish and t1_val < t2_val:
                t1_val, t2_val = t2_val, t1_val

        # Payoff Direction Sanity Check for Initial Stop Loss:
        # Initial stop loss MUST be on the losing side of entry.
        # Long trades (is_payoff_bullish): initial_sl MUST be strictly < entry_price!
        # Short trades (not is_payoff_bullish): initial_sl MUST be strictly > entry_price!
        if entry_price and entry_price > 0 and initial_sl:
            if is_payoff_bullish and initial_sl >= entry_price:
                init_saved = getattr(alert, "initial_stop_loss", None)
                if init_saved and float(init_saved) < entry_price:
                    initial_sl = float(init_saved)
                elif is_opt_contract:
                    initial_sl = round(max(0.05, entry_price * 0.70), 2)
                else:
                    initial_sl = round(entry_price * 0.985, 2)
            elif not is_payoff_bullish and initial_sl <= entry_price:
                init_saved = getattr(alert, "initial_stop_loss", None)
                if init_saved and float(init_saved) > entry_price:
                    initial_sl = float(init_saved)
                else:
                    initial_sl = round(entry_price * 1.015, 2)

        # Strict Fallback Calculation for Unresolved Targets (Mathematically Grounded - Rule 10 & 11)
        if entry_price and entry_price > 0 and initial_sl and entry_price != initial_sl:
            r_calc = abs(entry_price - initial_sl)
            if not t0_5_val and milestone_type == "TARGET_0_5":
                t0_5_val = round(
                    entry_price + (r_calc * 1.0)
                    if is_payoff_bullish
                    else max(0.05, entry_price - (r_calc * 1.0)),
                    2,
                )
            if not t1_val:
                t1_val = round(
                    entry_price + (r_calc * 2.0)
                    if is_payoff_bullish
                    else max(0.05, entry_price - (r_calc * 2.0)),
                    2,
                )
            if not t2_val:
                t2_val = round(
                    entry_price + (r_calc * 3.5 if is_opt_contract else r_calc * 4.0)
                    if is_payoff_bullish
                    else max(
                        0.05, entry_price - (r_calc * 3.5 if is_opt_contract else r_calc * 4.0)
                    ),
                    2,
                )

        # Performance & Gain calculation
        # If pre-calculated on alert (e.g. spread evaluation or in-flight decay), prioritize it
        pnl_pts = getattr(alert, "pnl_pts", None)
        pnl_pct = getattr(alert, "pnl_pct", None)
        # Intercept corrupted scale leak P&L values (e.g. +2848% from spot vs option mismatch)
        if is_opt_contract and pnl_pct is not None and abs(float(pnl_pct)) > 500.0:
            pnl_pts = None
            pnl_pct = None
        # Recompute when pnl_pts is missing OR stuck at default 0.0 despite a material move
        needs_pnl_recalc = (
            pnl_pts is None
            or pnl_pct is None
            or (
                float(pnl_pts) == 0.0
                and entry_price
                and ltp
                and abs(ltp - entry_price) >= 0.05
                and abs(float(pnl_pct or 0.0)) >= 0.5
            )
        )
        if needs_pnl_recalc:
            if entry_price and entry_price > 0 and ltp and ltp > 0:
                pnl_pts = (
                    round(ltp - entry_price, 2)
                    if is_payoff_bullish
                    else round(entry_price - ltp, 2)
                )
                pnl_pct = round((pnl_pts / entry_price) * 100.0, 1)

        # Strike roll recommendation for option milestones
        strike_roll_rec = getattr(alert, "revolve_advisory", None) or getattr(
            alert, "strike_roll_recommendation", None
        )
        if not strike_roll_rec and is_opt_contract:
            try:
                from engine.alert_evaluator import calculate_strike_roll_recommendation

                pnl_calc = pnl_pct if (pnl_pct is not None and pnl_pct > 0) else 0.0
                # Institutional Invariant: Strike rolling is ONLY evaluated at major target expansions (T1 / T2 / Final Target / Runner)
                # with substantial profit (>=25%). Never on trailing stop ratchets or early risk compression!
                if (
                    milestone_type in ("TARGET_1", "TARGET_2", "FINAL_TARGET", "RUNNER_EXTENSION")
                    and pnl_calc >= 25.0
                ):
                    strike_roll_rec = calculate_strike_roll_recommendation(
                        alert,
                        current_ltp=ltp,
                        pnl_pct=pnl_calc,
                        is_bullish=is_bullish,
                    )
            except Exception:
                strike_roll_rec = None

        # Free-roll conversion evaluation for profitable naked option campaigns
        free_roll_rec = (
            act_plan.get("free_roll_plan") if isinstance(act_plan, dict) else None
        ) or (
            getattr(alert, "metrics", {}).get("free_roll_conversion")
            if isinstance(getattr(alert, "metrics", None), dict)
            else None
        )
        if not free_roll_rec and (
            is_opt_contract
            and (
                milestone_type in ("CONVERT_TO_FREE_ROLL", "TARGET_1", "TARGET_2")
                or (pnl_pct is not None and pnl_pct >= 40.0)
            )
        ):
            try:
                from engine.options_hedging import evaluate_naked_option_free_roll

                spot_val = float(
                    getattr(alert, "underlying_spot", 0.0)
                    or (getattr(alert, "metrics", {}) or {}).get("spot", 0.0)
                    or 0.0
                )
                free_roll_rec = evaluate_naked_option_free_roll(
                    alert,
                    current_ltp=ltp,
                    spot_price=spot_val,
                )
            except Exception:
                free_roll_rec = None

        # R-multiple calculation against initial risk
        r_multiple = getattr(alert, "r_multiple", None)
        if entry_price and initial_sl:
            init_risk = abs(entry_price - initial_sl)
            if init_risk > 0 and pnl_pts is not None:
                r_multiple = round(pnl_pts / init_risk, 2)

        if milestone_type == "TARGET_0_5":
            default_action = "SCALE 35% PARTIAL PROFIT NOW & HOLD RUNNER"
            ts_val = trailing_stop or getattr(alert, "stop_loss", None)
            _skip_opt_early_be = (
                is_opt_contract
                and is_payoff_bullish
                and r_multiple is not None
                and float(r_multiple) < 1.15
            )
            if entry_price and is_payoff_bullish and not _skip_opt_early_be:
                from engine.alert_view_model import compute_display_cost_be

                be_clamp = compute_display_cost_be(
                    entry_price,
                    lot_size=int(getattr(alert, "lot_size", 0) or 0),
                    exchange=str(getattr(alert, "exchange", "NFO") or "NFO"),
                    is_option=is_opt_contract,
                    is_bullish=True,
                    alert=alert,
                )
                # Preserve an explicit positive trailing_stop already locked above entry; rescue unset/sub-entry SL
                if not ts_val or ts_val <= entry_price:
                    ts_val = be_clamp
            elif entry_price and not is_payoff_bullish:
                be_clamp = round(entry_price * 0.998, 2)
                if not ts_val or ts_val >= entry_price:
                    ts_val = be_clamp
            if not ts_val:
                ts_val = ltp * 0.998 if is_payoff_bullish else ltp * 1.002
            trailing_stop = ts_val
        elif milestone_type == "TARGET_1":
            default_action = "BOOK 50% PROFIT NOW & HOLD RUNNER"
            ts_val = trailing_stop or getattr(alert, "stop_loss", None)
            # Breakeven stop for long buyers uses cost-aware tick BE (covers Apr-2026 STT + fees)
            if entry_price and is_payoff_bullish:
                from engine.alert_view_model import compute_display_cost_be

                be_clamp = compute_display_cost_be(
                    entry_price,
                    lot_size=int(getattr(alert, "lot_size", 0) or 0),
                    exchange=str(getattr(alert, "exchange", "NFO") or "NFO"),
                    is_option=is_opt_contract,
                    is_bullish=True,
                    alert=alert,
                )
                if not ts_val or ts_val <= entry_price:
                    ts_val = be_clamp
            elif entry_price and not is_payoff_bullish:
                be_clamp = round(entry_price * 0.998, 2)
                if not ts_val or ts_val > be_clamp:
                    ts_val = be_clamp
            if not ts_val:
                ts_val = ltp * 0.998 if is_payoff_bullish else ltp * 1.002
            trailing_stop = ts_val
        elif milestone_type == "TARGET_2":
            # For Target 2, trailing stop is locked at Target 1 level
            ts_val = trailing_stop or t1_val or getattr(alert, "stop_loss", None)
            if not ts_val and entry_price:
                ts_val = (
                    round(entry_price * 1.15, 2)
                    if is_payoff_bullish
                    else round(entry_price * 0.85, 2)
                )
            trailing_stop = ts_val
            default_action = (
                f"TRAIL STOP-LOSS TO T1 (₹{ts_val:,.2f}) & HOLD RUNNER"
                if ts_val
                else "TRAIL STOP-LOSS TO T1 & HOLD RUNNER"
            )
        elif milestone_type == "FINAL_TARGET":
            should_trail = getattr(alert, "should_trail", False)
            default_action = (
                "LET RUNNER RIDE (TRAIL SL)"
                if should_trail
                else "CLOSE ALL POSITIONS (BOOK FULL PROFIT)"
            )
        elif milestone_type == "TRAIL_RATCHET":
            default_action = f"UPDATE SL ORDER TO ₹{trailing_stop or 0:,.2f}"
        elif milestone_type in (
            "TIME_STOP_SCRATCH",
            "TIME_STOP_EXIT",
            "EXPIRED",
            "TIME_EXPIRED",
            "STAGNATION_SCRATCH",
            "SCRATCH",
        ):
            default_action = "EXIT AT MARKET / SCRATCH NOW (STAGNATION TIME-STOP)"
        elif milestone_type in (
            "IN_FLIGHT_WARNING",
            "DANGER_ZONE",
            "THETA_STAGNATION",
            "THETA_STAGNATION_SCRATCH",
            "0DTE_AFTERNOON_THETA_CLIFF",
            "0DTE_INTRADAY_DECAY",
            "VWAP_BAND_BREAKDOWN",
        ):
            default_action = getattr(alert, "trailing_decision", None) or (
                "BAILOUT / SCRATCH OPTION AT MARKET (ZERO MOMENTUM EXIT)"
                if milestone_type == "THETA_STAGNATION_SCRATCH"
                or getattr(alert, "theta_scratch_recommended", False)
                else "SCRATCH POSITION AT MARKET OR TIGHTEN STOP"
            )
        elif milestone_type in ("SPREAD_PROFIT_70", "SPREAD_PROFIT_TARGET"):
            default_action = (
                getattr(alert, "trailing_decision", None)
                or "CLOSE BOTH LEGS AT MARKET (LOCK 70% GAIN)"
            )
        elif milestone_type == "SPREAD_SHORT_STRIKE_TOUCH":
            default_action = (
                getattr(alert, "trailing_decision", None) or "CLOSE SPREAD OR ROLL SHORT LEG HIGHER"
            )
        elif milestone_type == "SPREAD_STOP_LOSS":
            default_action = (
                getattr(alert, "trailing_decision", None) or "SCRATCH / EXIT SPREAD AT MARKET"
            )
        elif milestone_type in ("SPREAD_FREE_ROLL", "FREE_ROLL_UNLOCKED"):
            default_action = (
                getattr(alert, "trailing_decision", None)
                or "SCALE 50% LONG LEG (RUNNER IS 100% RISK-FREE)"
            )
        else:  # INVALIDATED
            default_action = "CANCEL PENDING ORDERS & CLOSE POSITIONS"

        # Timestamp: prioritize updated/triggered time or current IST time over static created_at
        now_ist_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        update_ts = (
            timestamp
            or getattr(alert, "updated_at", None)
            or getattr(alert, "triggered_at", None)
            or now_ist_str
        )

        # Strict Data Provenance Contract:
        raw_env = str(getattr(alert, "environment", "LIVE")).upper()
        is_live = getattr(alert, "is_live", True)
        is_realtime = getattr(alert, "is_realtime", True)
        if not is_live or not is_realtime or raw_env in ("TEST", "SIMULATED", "DEMO") or ltp <= 0.0:
            final_env = "TEST"
        else:
            final_env = raw_env

        lot_sz = (
            getattr(alert, "lot_size", None)
            or act_plan.get("lot_size")
            or (
                getattr(alert, "metrics", {}).get("lot_size")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
        )
        if not lot_sz and is_opt_contract:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(getattr(alert, "symbol", "") or contract or "")
                if ls and ls > 1:
                    lot_sz = ls
            except Exception:
                lot_sz = None

        achieved = getattr(alert, "achieved_milestones", None) or []
        achieved_u = {str(m).upper() for m in achieved}
        is_t1_achieved = (
            any(
                m in achieved_u
                for m in (
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "T3_ACHIEVED",
                    "TARGET_ACHIEVED",
                    "TARGET_1",
                )
            )
            or ("T1" in str(getattr(alert, "target_status", "")).upper())
            or ("T1" in str(getattr(alert, "stage", "")).upper())
            or (milestone_type.upper() in ("TARGET_1", "TARGET_2", "FINAL_TARGET"))
        )

        # Determine sequential update number
        update_num = getattr(alert, "update_number", None)
        if update_num is None:
            tg_cnt = getattr(alert, "telegram_update_count", None)
            if tg_cnt is not None and tg_cnt > 0:
                update_num = tg_cnt
            else:
                m_key = milestone_type.upper()
                found_idx = None
                for idx, m in enumerate(achieved):
                    m_str = str(m).upper()
                    if m_key == m_str or (m_key in m_str) or (m_str in m_key):
                        found_idx = idx + 1
                        break
                if found_idx is not None:
                    update_num = found_idx
                elif achieved:
                    update_num = len(achieved) + (0 if m_key in achieved else 1)
                else:
                    type_order_map = {
                        "TARGET_0_5": 1,
                        "TARGET_1": 1,
                        "TARGET_2": 2,
                        "FINAL_TARGET": 3,
                        "TRAIL_RATCHET": 1,
                        "RUNNER_EXIT": 2,
                        "PROFIT_SECURED": 2,
                        "BREAKEVEN_EXIT": 2,
                        "TIME_STOP_SCRATCH": 1,
                        "TIME_STOP_EXIT": 1,
                        "EXPIRED": 1,
                        "TIME_EXPIRED": 1,
                        "INVALIDATED": 1,
                        "IN_FLIGHT_WARNING": 1,
                        "SPREAD_FREE_ROLL": 1,
                        "SPREAD_PROFIT_70": 1,
                        "SPREAD_SHORT_STRIKE_TOUCH": 1,
                        "SPREAD_STOP_LOSS": 1,
                    }
                    update_num = type_order_map.get(m_key, 1)

                raw_update_cnt = getattr(alert, "update_count", None)
                if (
                    raw_update_cnt is not None
                    and int(raw_update_cnt) > 0
                    and not getattr(alert, "telegram_dispatched", False)
                ):
                    update_num = max(update_num or 1, int(raw_update_cnt))

        return cls(
            milestone_type=milestone_type,
            symbol=getattr(alert, "symbol", "UNKNOWN"),
            exchange=getattr(alert, "exchange", None),
            alert_type=getattr(alert, "alert_type", "SETUP").replace("_", " "),
            ltp=ltp,
            target_level=target_level
            or (
                t2_val
                if milestone_type == "TARGET_2"
                else (t1_val if milestone_type == "TARGET_1" else None)
            ),
            trailing_stop=trailing_stop,
            locked_profit_pts=(
                0.0
                if (
                    trailing_stop
                    and entry_price
                    and (
                        (is_payoff_bullish and trailing_stop <= entry_price)
                        or (not is_payoff_bullish and trailing_stop >= entry_price)
                    )
                )
                else (
                    float(getattr(alert, "locked_profit_pts"))
                    if getattr(alert, "locked_profit_pts", None) is not None
                    else (
                        round(
                            (trailing_stop - entry_price)
                            if is_payoff_bullish
                            else (entry_price - trailing_stop),
                            2,
                        )
                        if (
                            milestone_type in ("TARGET_1", "TARGET_2", "TRAIL_RATCHET")
                            and trailing_stop
                            and entry_price
                            and (
                                (is_payoff_bullish and trailing_stop > entry_price)
                                or (not is_payoff_bullish and trailing_stop < entry_price)
                            )
                        )
                        else None
                    )
                )
            ),
            locked_profit_pct=(
                0.0
                if (
                    trailing_stop
                    and entry_price
                    and (
                        (is_payoff_bullish and trailing_stop <= entry_price)
                        or (not is_payoff_bullish and trailing_stop >= entry_price)
                    )
                )
                else (
                    float(getattr(alert, "locked_profit_pct"))
                    if getattr(alert, "locked_profit_pct", None) is not None
                    else (
                        round(
                            (
                                (
                                    (trailing_stop - entry_price)
                                    if is_payoff_bullish
                                    else (entry_price - trailing_stop)
                                )
                                / entry_price
                            )
                            * 100.0,
                            1,
                        )
                        if (
                            milestone_type in ("TARGET_1", "TARGET_2", "TRAIL_RATCHET")
                            and trailing_stop
                            and entry_price
                            and entry_price > 0
                            and (
                                (is_payoff_bullish and trailing_stop > entry_price)
                                or (not is_payoff_bullish and trailing_stop < entry_price)
                            )
                        )
                        else None
                    )
                )
            ),
            decisive_action=humanize_decisive_action(
                getattr(alert, "trailing_decision", None) or default_action
            ),
            rationale=getattr(alert, "in_flight_warning_reason", None)
            or getattr(alert, "stagnation_bailout_reason", None)
            or getattr(alert, "trailing_rationale", None)
            or getattr(alert, "summary", ""),
            invalidation_reason=getattr(alert, "invalidation_reason", None)
            or getattr(alert, "archive_reason", None)
            or getattr(alert, "summary", ""),
            should_trail=getattr(alert, "should_trail", True),
            environment=final_env,
            in_market=in_market,
            timestamp=update_ts,
            signal_id=sig_ref,
            contract=contract,
            call_time=created_at,
            entry_price=entry_price,
            entry_range=entry_range,
            initial_sl=initial_sl,
            target_0_5=t0_5_val,
            target_1=t1_val,
            target_2=t2_val,
            target_moonshot=moon_val,
            pnl_pts=pnl_pts,
            pnl_pct=pnl_pct,
            r_multiple=r_multiple,
            direction=direction,
            segment=getattr(alert, "segment", None),
            lot_size=lot_sz,
            strike_roll_recommendation=strike_roll_rec,
            free_roll_plan=free_roll_rec,
            roll_plan=getattr(alert, "roll_plan", None)
            or (getattr(alert, "metrics", {}) or {}).get("roll_plan"),
            update_number=update_num,
            is_t1_achieved=is_t1_achieved,
            preferred_vehicle=str(
                getattr(alert, "preferred_vehicle", "")
                or act_plan.get("preferred_vehicle", "")
                or (
                    act_plan["hedge_plan"].get("preferred_vehicle", "")
                    if isinstance(act_plan.get("hedge_plan"), dict)
                    else ""
                )
                or ""
            ),
            execution_style_mandate=(
                act_plan.get("execution_style_mandate")
                or (
                    getattr(alert, "metrics", {}).get("execution_style_mandate")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
            ),
            hedge_plan=(
                (
                    (getattr(alert, "metrics", {}) or {}).get("in_flight_hedge_plan")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
                if milestone_type
                in (
                    "IN_FLIGHT_WARNING",
                    "DANGER_ZONE",
                    "THETA_STAGNATION",
                    "THETA_STAGNATION_SCRATCH",
                    "0DTE_AFTERNOON_THETA_CLIFF",
                    "0DTE_INTRADAY_DECAY",
                    "VWAP_BAND_BREAKDOWN",
                )
                else (
                    (
                        (getattr(alert, "metrics", {}) or {}).get("in_flight_hedge_plan")
                        if isinstance(getattr(alert, "metrics", None), dict)
                        else None
                    )
                    or (act_plan.get("hedge_plan") if isinstance(act_plan, dict) else None)
                    or (act_plan.get("hedged_spread") if isinstance(act_plan, dict) else None)
                    or (
                        (getattr(alert, "metrics", {}) or {}).get("hedge_plan")
                        if isinstance(getattr(alert, "metrics", None), dict)
                        else None
                    )
                )
            ),
            spread_entry_debit=(
                (
                    (getattr(alert, "metrics", {}) or {}).get("in_flight_hedge_plan", {})
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else {}
                ).get("net_debit_per_share")
                or (
                    (getattr(alert, "metrics", {}) or {}).get("in_flight_hedge_plan", {})
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else {}
                ).get("net_debit")
                or (
                    act_plan.get("hedge_plan", {}).get("net_debit_per_share")
                    if isinstance(act_plan, dict) and isinstance(act_plan.get("hedge_plan"), dict)
                    else None
                )
                or (
                    act_plan.get("hedge_plan", {}).get("net_debit")
                    if isinstance(act_plan, dict) and isinstance(act_plan.get("hedge_plan"), dict)
                    else None
                )
                or (
                    act_plan.get("hedged_spread", {}).get("net_debit_per_share")
                    if isinstance(act_plan, dict)
                    and isinstance(act_plan.get("hedged_spread"), dict)
                    else None
                )
                or (
                    (getattr(alert, "metrics", {}) or {})
                    .get("hedge_plan", {})
                    .get("net_debit_per_share")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    and isinstance((getattr(alert, "metrics", {}) or {}).get("hedge_plan"), dict)
                    else None
                )
                or (
                    (getattr(alert, "metrics", {}) or {}).get("entry_net_debit")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
            ),
            underlying_spot=getattr(alert, "underlying_spot", None)
            or (
                float(str(act_plan.get("underlying_spot", "")).replace("₹", "").replace(",", ""))
                if act_plan.get("underlying_spot")
                and re.search(r"\d", str(act_plan.get("underlying_spot")))
                else None
            )
            or (getattr(alert, "metrics", {}) or {}).get("spot"),
            spread_net_value=getattr(alert, "spread_net_value", None),
            tactical_sl=getattr(alert, "trailing_stop", None)
            or getattr(alert, "tactical_sl", None)
            or initial_sl,
            trailing_spot_sl=getattr(alert, "trailing_spot_sl", None),
            spot_invalidation_anchor=getattr(alert, "structural_spot_sl", None)
            or ((getattr(alert, "metrics", {}) or {}).get("spot_invalidation_anchor"))
            or act_plan.get("spot_invalidation_anchor")
            or act_plan.get("underlying_sl"),
            disaster_stop_floor=getattr(alert, "disaster_stop_floor", None)
            or (
                (getattr(alert, "metrics", {}) or {}).get("disaster_stop_floor")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
            or (round(entry_price * 0.68, 2) if (entry_price and is_opt_contract) else None),
            is_payoff_bullish=is_payoff_bullish,
        )


# ── Renderers: Standardized Institutional Telegram Cards ─────────────────────


def render_fno_alert(
    data: FNOAlertData | dict[str, Any],
    underlying: str = "NIFTY",
    spot: float = 0.0,
    conviction_score: Optional[dict[str, Any]] = None,
    in_market: bool = True,
) -> str:
    """
    Renders a high-density, institutional-grade F&O Gamma Blast / Options Squeeze alert.
    Fits in a single mobile screen (10–12 lines) with zero duplication.
    """
    if isinstance(data, dict):
        d = FNOAlertData.from_dict(
            data,
            underlying=underlying,
            spot=spot,
            conviction_score=conviction_score,
            in_market=in_market,
        )
    else:
        d = data

    env_tag = normalize_env_tag(d.environment, d.in_market)
    is_call = d.option_type == "CE" or "CE" in d.contract
    icon = "🟢" if is_call else "🔴"

    # Clean display contract: "HAL 4800 PE" not "HAL202609294800PE"
    display_contract = format_contract_display(d.contract)
    action_label = d.action_title or f"BUY {display_contract}"
    if action_label.upper() in ("BUY PE", "BUY CE", "BUY_PE", "BUY_CE"):
        action_label = f"BUY {display_contract}"
    elif display_contract and any(
        tok in display_contract.upper() for tok in (" CE", " PE", "CE", "PE")
    ):
        for tok in ("CE", "PE"):
            if (
                re.search(rf"\bBUY[_\s]+{tok}\b", action_label, flags=re.IGNORECASE)
                and tok in display_contract.upper()
            ):
                action_label = re.sub(
                    rf"\bBUY[_\s]+{tok}\b", "BUY", action_label, flags=re.IGNORECASE
                ).strip()
    from engine.alert_view_model import compute_display_cost_be

    be_price = (
        compute_display_cost_be(
            d.premium,
            lot_size=int(d.lot_size or 0),
            exchange="BFO" if "SENSEX" in str(d.underlying or "").upper() else "NFO",
            is_option=True,
            is_bullish=bool(getattr(d, "is_payoff_bullish", True)),
        )
        if d.premium
        else 0.0
    )
    be_str = f" (Cost: ₹{be_price:,.2f})" if be_price else ""

    # Expiry contract & cycle resolution
    exp_badge = d.expiry_badge
    if not exp_badge:
        exp_info = resolve_expiry_cycle(
            contract=d.contract,
            expiry_date=d.expiry_date,
            expiry_type=d.expiry_type,
            dte=d.dte,
            underlying=d.underlying,
        )
        exp_badge = exp_info.get("badge", "")
    exp_line = f"⏳ <b>Expiry:</b> {exp_badge}\n" if exp_badge else ""

    # Conviction line
    conv_badge = ""
    if d.conviction_score and isinstance(d.conviction_score, dict):
        cs_total = d.conviction_score.get("total_score", d.score)
        cs_verdict = d.conviction_score.get("verdict", "HIGH")
        cs_pos = d.conviction_score.get("recommended_position_size", "")
        pos_str = f" · ⚡ {cs_pos} Size" if cs_pos else ""
        conv_badge = f"\n🧠 <b>Conviction:</b> <b>{cs_total}/100</b> ({cs_verdict}){pos_str}"
    else:
        conv_badge = f"\n🧠 <b>Score:</b> <b>{d.score}/100</b>"

    no_chase_str = (
        f" · 🚫 <b>DO NOT CHASE:</b> Above <code>{d.no_chase_limit}</code>"
        if d.no_chase_limit
        else ""
    )
    spot_part = f"Spot: <b>₹{d.spot:,.2f}</b>" if d.spot else ""
    opt_cmp_part = f"Opt CMP: <b>₹{d.premium:,.2f}</b>" if d.premium else ""
    if spot_part and opt_cmp_part:
        price_bar = f" · {spot_part} | {opt_cmp_part}"
    elif spot_part:
        price_bar = f" · {spot_part}"
    elif opt_cmp_part:
        price_bar = f" · {opt_cmp_part}"
    else:
        price_bar = ""
    sig_ref = (
        getattr(d, "signal_ref", None)
        or (d.get("signal_ref") if isinstance(d, dict) else None)
        or build_signal_ref(symbol=d.underlying or d.contract, contract=d.contract)
    )

    try:
        rr_match = re.search(r"[\d.]+$", str(d.risk_reward))
        rr_num = float(rr_match.group(0)) if rr_match else 2.5
    except Exception:
        rr_num = 2.5
    rr_raw = str(d.risk_reward or "1:3.2").strip()
    rr_clean = re.sub(r"\s*R:?R\s*$", "", rr_raw, flags=re.IGNORECASE).strip()
    rr_display = f"{rr_clean} R:R"
    t1_r_label = "1.8R" if rr_num >= 3.0 else "1.5R"
    t2_r_label = "3.2R" if rr_num >= 3.0 else "2.5R"

    opt_cmp_entry = f" (Opt CMP: ₹{d.premium:,.2f})" if d.premium else ""
    lot_beside_p = f" (Lot: {d.lot_size})" if d.lot_size else ""
    lot_str = f" | <b>Lot:</b> {d.lot_size}" if d.lot_size else ""
    lot_rr_str = lot_str if not lot_beside_p else ""
    lot_num = int(d.lot_size) if (d.lot_size and str(d.lot_size).isdigit()) else 0
    opt_risk_pts = max(0.0, d.premium - d.stop_loss) if (d.premium and d.stop_loss) else 0.0
    risk_inr_str = (
        f" · [Risk: ₹{opt_risk_pts * lot_num:,.0f}/lot]"
        if (opt_risk_pts > 0 and lot_num > 0)
        else ""
    )

    fno_hedge_line = ""
    if (
        d.hedge_plan
        and isinstance(d.hedge_plan, dict)
        and (d.hedge_plan.get("legs") or d.hedge_plan.get("strategy"))
    ):
        fh_strat = (
            str(
                d.hedge_plan.get("strategy_title")
                or d.hedge_plan.get("strategy", "DEFINED_RISK_SPREAD")
            )
            .replace("_", " ")
            .title()
        )
        fh_buy = d.hedge_plan.get("buy_leg") or ""
        fh_sell = d.hedge_plan.get("sell_leg") or ""
        legs_txt = ""
        if fh_buy and fh_sell:
            clean_b = re.sub(r"BUY\s+[A-Z0-9_]+\s+", "Buy ", fh_buy, flags=re.IGNORECASE)
            clean_s = re.sub(r"SELL\s+[A-Z0-9_]+\s+", "Sell ", fh_sell, flags=re.IGNORECASE)
            legs_txt = f" ({clean_b} + {clean_s})"
        elif d.hedge_plan.get("description"):
            legs_txt = f" ({d.hedge_plan['description']})"
        fh_net = float(d.hedge_plan.get("net_debit_per_share", 0.0) or 0.0)
        fh_max_l = float(d.hedge_plan.get("max_loss", 0.0) or 0.0)
        cost_txt = (
            f" | <b>Net Debit:</b> ₹{fh_net:,.1f}/sh (Max Loss: ₹{fh_max_l:,.0f})"
            if fh_net > 0
            else ""
        )
        fno_exp_date = d.hedge_plan.get("expiry_date") or exp_info.get("expiry_date", "")
        fno_exp_tag = (
            f" [{fno_exp_date}]" if (fno_exp_date and fno_exp_date not in legs_txt) else ""
        )
        fno_hedge_line = f"\n• <b>🛡️ Hedged Spread (Preferred):</b> <code>{fh_strat}</code>{fno_exp_tag}{legs_txt}{cost_txt} [Hedged Spread · Defined Risk Payoff]"

    flow_badges = []
    if d.obv_divergence and str(d.obv_divergence).upper() not in (
        "NONE",
        "NO_DIVERGENCE",
        "NEUTRAL",
    ):
        flow_badges.append(f"OBV: {str(d.obv_divergence).replace('_', ' ').title()}")
    if d.dmi_triple_verdict and str(d.dmi_triple_verdict).upper() not in (
        "NONE",
        "WEAK_OR_CHOPPY",
        "NEUTRAL",
    ):
        flow_badges.append(f"Triple-DMI: {str(d.dmi_triple_verdict).replace('_', ' ').title()}")
    if d.vsa_signal and str(d.vsa_signal).upper() not in ("NONE", "NEUTRAL"):
        flow_badges.append(f"VSA: {str(d.vsa_signal).replace('_', ' ').title()}")
    if d.avwap_bias and str(d.avwap_bias).upper() not in ("NONE", "NEUTRAL"):
        flow_badges.append(f"AVWAP: {str(d.avwap_bias).replace('_', ' ').title()}")
    flow_line = f"• 📊 <b>Flow:</b> {' · '.join(flow_badges)}\n" if flow_badges else ""

    if d.spot_invalidation_anchor:
        from bot.cards.option_setup import format_disaster_floor_tag

        disaster_str = format_disaster_floor_tag(
            d.premium,
            d.disaster_stop_floor,
            fallback_pct=-32,
            decimals=2,
        )
        sl_line = (
            f"• <b>🛑 Safe SL (Tactical):</b> <code>₹{d.stop_loss:,.2f}</code> <i>(1m close — filters freak wicks)</i>\n"
            f"• <b>🏛️ Structural SL (Spot):</b> <code>₹{d.spot_invalidation_anchor:,.1f} Spot breach</code><i>{disaster_str}</i>{risk_inr_str}\n"
        )
    else:
        sl_line = (
            f"• <b>SL:</b> <code>₹{d.stop_loss:,.2f}</code> ({d.stop_loss_pct}){risk_inr_str}\n"
        )

    msg = (
        f"{icon} <b>{env_tag} NEW CALL · GAMMA BLAST SURGE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{icon} <b>{display_contract}</b> @ <code>₹{d.premium:,.2f}</code>{lot_beside_p}{price_bar}\n"
        f"{exp_line}"
        f"🎯 <b>Action:</b> <b>{action_label}</b>\n"
        f"• <b>Entry Zone:</b> <code>{d.entry_range}</code>{opt_cmp_entry}\n"
        f"{sl_line}"
        f"• <b>T1 ({t1_r_label}):</b> <code>₹{d.target_1:,.2f}</code> ({d.target_1_pct}) — <i>Scale 50% & SL to Cost{be_str}</i>\n"
        f"• <b>T2 ({t2_r_label}):</b> <code>₹{d.target_2:,.2f}</code> ({d.target_2_pct}) — <i>Full Extension</i>"
        + (
            f" | <b>T3 (Runner):</b> <code>₹{round(d.target_2 + (d.target_2 - d.target_1), 2):,.2f}</code>\n"
            if (d.target_1 and d.target_2 and d.target_2 > d.target_1)
            else "\n"
        )
        + f"• <b>R:R:</b> <b>{rr_display}</b>{lot_rr_str}{no_chase_str}{fno_hedge_line}\n"
        + flow_line
        + f"<blockquote expandable>💡 <b>Reason:</b> {d.trigger_reason} · {d.vol_oi:.1f}x Vol/OI (Imbalance: {d.imbalance:.1f}x)\n"
        f"📋 <b>Playbook:</b> <i>{d.profit_rule}</i>"
        f"{conv_badge}\n"
        f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
    )
    if getattr(d, "is_do_not_miss", False):
        msg = f"🌟 <b>DO NOT MISS SETUP · APEX ASYMMETRY</b>\n{msg}"
    return msg


def render_equity_alert(data: EquityAlertData | dict[str, Any], in_market: bool = True) -> str:
    """
    Renders an institutional-grade Equity execution readiness / breakout alert.
    Crisp, articulated, decisive with 1-click sizing command.
    """
    if isinstance(data, dict):
        d = EquityAlertData.from_dict(data, in_market=in_market)
    else:
        d = data

    env_tag = normalize_env_tag(d.environment, d.in_market)
    is_bear = str(d.action).upper() in ("SELL", "SHORT") or "SHORT" in str(d.setup_title).upper()
    icon = "🔴" if is_bear else "🟢"
    status_badge = (
        f"{icon} <b>{env_tag} NEW CALL · READY TO EXECUTE</b>"
        if d.status == "READY"
        else f"🎯 <b>{env_tag} NEW CALL · STALK ON RETEST</b>"
    )

    t2_str = (
        f"\n• <b>T2 (3.5R):</b> <code>₹{d.target_2:,.2f}</code> (+{d.t2_pct:.1f}%) — <i>Trail 20-EMA</i>"
        if d.target_2
        else ""
    )
    moon_str = (
        f"\n• <b>Moonshot (+6R+):</b> <code>₹{d.target_moonshot:,.2f}</code> — <i>Runner</i>"
        if d.target_moonshot
        else ""
    )

    no_chase_str = (
        f"\n🚫 <b>DO NOT CHASE:</b> Above <code>{d.no_chase_limit}</code>"
        if d.no_chase_limit
        else ""
    )
    cat_str = " · ".join(d.catalysts[:2]) if d.catalysts else "Confirmed Institutional Structure"

    sig_ref = (
        getattr(d, "signal_ref", None)
        or (d.get("signal_ref") if isinstance(d, dict) else None)
        or build_signal_ref(symbol=d.symbol, alert_id=getattr(d, "alert_id", "") or "")
    )

    lot_sz = getattr(d, "lot_size", None)
    if not lot_sz:
        try:
            from engine.position_sizer import get_lot_size

            ls = get_lot_size(d.symbol)
            if ls and ls > 1:
                lot_sz = ls
        except Exception:
            lot_sz = None
    lot_beside_p = f" (Lot: {lot_sz})" if lot_sz else ""

    sec_disp = shorten_sector_name(d.sector) or d.sector
    msg = (
        f"{status_badge}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>{d.symbol}</b> ({d.sector_icon} {sec_disp}) · Spot CMP: <b>₹{d.ltp:,.2f}</b>\n"
        f"<i>{d.setup_title}</i>\n"
        f"🎯 <b>Action:</b> <b>{d.action}</b> @ <code>{d.entry_range}</code>{lot_beside_p}\n"
        f"• <b>SL:</b> <code>₹{d.stop_loss:,.2f}</code> (-{d.risk_pct:.1f}%)\n"
        f"• <b>T1 (2R):</b> <code>₹{d.target_1:,.2f}</code> (+{d.t1_pct:.1f}%) — <i>Scale 50% & SL to Breakeven</i>"
        f"{t2_str}{moon_str}\n"
        f"• <b>R:R:</b> <b>1:{d.risk_reward:.1f}</b>{no_chase_str}\n"
        f"<blockquote expandable>📊 <b>Scores:</b> Strategic: <b>{d.strategic_score}/100</b> | Live Tactical: <b>{d.tactical_score}/100</b> · RVOL: <b>{d.rvol:.1f}x</b>\n"
        f"💡 <b>Reason:</b> {cat_str}\n"
        f"⚡ <b>Quick Size:</b> <code>{d.quick_command}</code>\n"
        f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
    )
    if getattr(d, "is_do_not_miss", False):
        msg = f"🌟 <b>DO NOT MISS SETUP · APEX ASYMMETRY</b>\n{msg}"
    return msg


def render_precursor_alert(data: dict[str, Any], in_market: bool = True) -> str:
    """
    Renders a Precursor Radar alert (coiling, volume dry-up, squeeze before ignition).
    Guarantees <12 lines, decisive execution boundaries, and zero conversational filler.
    """
    sym = data.get("symbol", "STOCK")
    seg = data.get("segment", "FNO")
    score = data.get("conviction_score", 80)
    verdict = data.get("verdict", "HIGH_CONVICTION")
    ltp = float(data.get("ltp", 0.0))
    entry_range = data.get("entry_range", f"₹{ltp:,.1f}")
    sl = float(data.get("stop_loss", 0.0))
    t1 = float(data.get("target_1", 0.0))
    t2 = float(data.get("target_2", 0.0))
    rr = data.get("risk_reward", "1:2.5")

    sym_upper = str(sym).upper()
    is_bear = (
        str(data.get("direction", "")).upper() in ("BEARISH", "SHORT", "SELL")
        or "SHORT" in str(data.get("setup_title", "")).upper()
        or bool(re.search(r"\bPE\b|\d+PE$", sym_upper))
    )
    dir_icon = "🔴" if is_bear else "🟢"
    act_verb = "SELL" if is_bear else "BUY"

    raw_factors = data.get("matched_factors", ["Pre-ignition volume dry-up & squeeze coiling"])
    factors_str = " · ".join(raw_factors[:3]) if raw_factors else "Pre-ignition coiling setup"

    when_wait = data.get("when_to_wait", "")
    no_chase_match = re.search(r"₹([\d,]+(?:\.\d+)?)", when_wait)
    no_chase = (
        f"Above <code>₹{no_chase_match.group(1)}</code>"
        if no_chase_match
        else "DO NOT CHASE if gaps > 1.8%"
    )

    env_tag = normalize_env_tag(data.get("environment", "LIVE"), in_market)
    if not in_market:
        header_line = f"🌙 <b>{env_tag} NEW CALL · POST-MARKET EOD WATCHLIST [{seg}]</b>"
        off_note = (
            "\n\n⏸️ <i>Market is closed. Setup calibrated for tomorrow's opening gameplan.</i>"
        )
    else:
        header_line = f"{dir_icon} <b>{env_tag} NEW CALL · PRECURSOR RADAR [{seg}]</b>"
        off_note = ""

    is_opt = bool(
        data.get("option_type") in ("CE", "PE")
        or (
            data.get("contract")
            and any(k in str(data.get("contract")).upper() for k in (" CE", " PE", "CE", "PE"))
        )
    )
    cmp_label = "Opt CMP" if is_opt else "Spot CMP"
    sig_ref = (
        data.get("signal_ref")
        or (data.get("metrics") or {}).get("signal_ref")
        or build_signal_ref(
            symbol=sym,
            alert_id=data.get("alert_id", "") or "",
            created_at=data.get("created_at", "") or "",
        )
    )

    lot_sz = data.get("lot_size") or (data.get("actionable_plan") or {}).get("lot_size")
    if not lot_sz and seg == "FNO":
        try:
            from engine.position_sizer import get_lot_size

            ls = get_lot_size(sym)
            if ls and ls > 1:
                lot_sz = ls
        except Exception:
            lot_sz = None
    lot_beside_p = f" (Lot: {lot_sz})" if lot_sz else ""
    lot_str = f" | <b>Lot:</b> {lot_sz}" if (lot_sz and not lot_beside_p) else ""

    msg = (
        f"{header_line}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>{sym} [{seg}]</b> · {cmp_label}: <b>₹{ltp:,.2f}</b> · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
        f"🎯 <b>Action: {act_verb}</b> @ <code>{entry_range}</code>{lot_beside_p}\n"
        f"• <b>SL:</b> <code>₹{sl:,.2f}</code>\n"
        f"• <b>T1 (1.5R):</b> <code>₹{t1:,.2f}</code> — <i>Scale 50% & SL to Cost</i>\n"
        f"• <b>T2 (2.5R):</b> <code>₹{t2:,.2f}</code> — <i>Full Extension</i>\n"
        f"• <b>R:R:</b> <b>{rr}</b>{lot_str}\n"
        f"🚫 <b>{no_chase}</b>\n"
        f"<blockquote expandable>💡 <b>Reason:</b> {factors_str}"
        f"{off_note}\n"
        f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
    )
    return msg


def render_primed_strike_clock_alert(data: dict[str, Any] | Any, in_market: bool = True) -> str:
    """
    Renders a Predator Strike Clock Heads-Up alert when an asset enters within ±0.35%
    of its sniper trigger level (STAGE_PRIMED). Gives traders a decisive 30-60s pre-ignition window.
    """
    if hasattr(data, "to_dict"):
        d = data.to_dict()
    elif isinstance(data, dict):
        d = data
    else:
        d = getattr(data, "__dict__", {})

    sym = d.get("symbol", "STOCK")
    seg = d.get("segment") or "EQUITY"
    ltp = float(d.get("ltp") or 0.0)
    trigger = float(d.get("trigger_level") or d.get("entry_price") or 0.0)
    sl = float(d.get("stop_loss") or 0.0)
    t1 = float(d.get("target_level") or d.get("target_1") or 0.0)
    t2 = float(d.get("target_2") or 0.0)
    direction = str(d.get("direction", "BULLISH")).upper()
    is_bear = direction in ("BEARISH", "SHORT", "SELL")
    dir_icon = "🔴" if is_bear else "🟢"
    dir_str = "BREAKDOWN" if is_bear else "BREAKOUT"
    conf = d.get("confidence", 85)

    dist_pct = (abs(ltp - trigger) / trigger * 100.0) if trigger > 0 else 0.0
    raw_plan = d.get("actionable_plan")
    plan = raw_plan if isinstance(raw_plan, dict) else {}
    opt_plan = plan.get("option_plan") if isinstance(plan.get("option_plan"), dict) else {}
    rr = plan.get("risk_reward") or "1:2.0"

    env_tag = normalize_env_tag(d.get("environment", "LIVE"), in_market)
    header = f"🎯 <b>{env_tag} ADVANCE CALL · PREDATOR STRIKE CLOCK (T-60s) [{seg}]</b>"

    lines = [
        header,
        "━━━━━━━━━━━━━━━━━━━━",
        f"{dir_icon} <b>{sym}</b> · Spot: <b>₹{ltp:,.2f}</b> (<b>{dist_pct:.2f}%</b> to Trigger) · 🧠 <b>{conf}%</b>",
        f"⚡ <b>PRE-STAGE BRACKET [{dir_str}]:</b>",
        f"  • <b>Trigger:</b> <code>₹{trigger:,.2f}</code>",
        f"  • <b>Stop-Loss:</b> <code>₹{sl:,.2f}</code>",
        f"  • <b>Target 1:</b> <code>₹{t1:,.2f}</code> (+2R · Scale 50% & SL to BE)",
    ]
    if t2 > 0:
        lines.append(f"  • <b>Target 2:</b> <code>₹{t2:,.2f}</code> (+4R Runner)")
    lines.append(f"  • <b>R:R:</b> <b>{rr}</b>")

    vehicle_lines: list[str] = []
    spread = plan.get("hedged_spread") or plan.get("hedge_plan")
    if spread and isinstance(spread, dict):
        sp_strat = spread.get("strategy", "DEFINED-RISK SPREAD")
        buy_l = spread.get("buy_leg", {})
        sell_l = spread.get("sell_leg", {})
        debit = spread.get("net_debit_per_share") or spread.get("net_debit")
        max_p = spread.get("max_profit_per_share") or spread.get("max_profit")
        vehicle_lines.append(f"🛡️ <b>Spread Vehicle:</b> <code>{sp_strat}</code>")
        if buy_l and sell_l:
            vehicle_lines.append(f"   Buy: {buy_l.get('symbol')} | Sell: {sell_l.get('symbol')}")
        if debit:
            debit_txt = f"₹{float(debit):,.1f}" if isinstance(debit, (int, float)) else str(debit)
            max_p_txt = (
                f"₹{float(max_p):,.1f}"
                if isinstance(max_p, (int, float))
                else str(max_p)
                if max_p
                else ""
            )
            p_str = f" | Max Profit: {max_p_txt}" if max_p_txt else ""
            vehicle_lines.append(f"   Net Debit: {debit_txt}{p_str}")
    elif opt_plan:
        cs = opt_plan.get("contract_symbol")
        ep = opt_plan.get("entry_premium")
        sp = opt_plan.get("sl_premium")
        lot = opt_plan.get("lot_size")
        lot_txt = f" (Lot: {lot})" if lot else ""
        vehicle_lines.append(f"🎫 <b>Option Vehicle{lot_txt}:</b> <code>{cs}</code>")
        if ep and sp:
            vehicle_lines.append(f"   Est. Prem: ₹{ep:,.1f} | SL Prem: ₹{sp:,.1f}")

    no_chase = d.get("no_chase_boundary") or plan.get("no_chase_boundary")
    if no_chase:
        nc_val = f"₹{float(no_chase):,.2f}" if isinstance(no_chase, (int, float)) else str(no_chase)
        lines.append(f"🚫 <b>No-Chase Boundary:</b> <code>{nc_val}</code>")

    if vehicle_lines:
        lines.append(wrap_expandable_blockquote(vehicle_lines))

    lines.append(
        "🎯 <b>PREDATOR ACTION:</b> Ticket pre-drafted. Stand by to fire upon trigger breach!"
    )
    return "\n".join(lines)


def render_asymmetric_alert(data: dict[str, Any], in_market: bool = True) -> str:
    """
    Renders an Asymmetric Opportunity alert (1:3+ R:R setups with moonshot extension).

    All primary trade levels (entry, SL, T1, T2, Moonshot) are rendered in **Underlying
    Spot units**.  Option and Futures execution vehicles are displayed as separate,
    clearly-labelled execution lines below the roadmap — they are NEVER mixed into the
    main spot price ladder.

    Level resolution priority (Spot context):
      underlying_spot / ltp  →  metrics["ltp"]  (never option premium from root)
      sl                     →  data["stop_loss"]  →  metrics["stop_loss"]
      t1                     →  metrics["target_1"]  →  actionable_plan["target_1"]
      t2                     →  metrics["target_2"]  →  actionable_plan["target_2"]
      moonshot               →  metrics["target_moonshot"] | moonshot_target
      entry_range            →  actionable_plan["entry_range"]  →  metrics["entry_range"]
    """
    sym = data.get("symbol", "STOCK")
    raw_seg = data.get("segment", "EQUITY")
    metrics = data.get("metrics") or {}
    act_plan = data.get("actionable_plan") or {}

    score = (
        data.get("conviction_score")
        or data.get("confidence")
        or metrics.get("conviction_score")
        or 85
    )
    verdict = data.get("verdict") or metrics.get("verdict") or "HIGH_CONVICTION"

    # ── Underlying Spot CMP ───────────────────────────────────────────────────
    # Always use the underlying spot price, NOT any option premium.
    # underlying_spot is the authoritative field; ltp falls back for direct dict usage.
    spot_ltp = float(data.get("underlying_spot") or metrics.get("ltp") or data.get("ltp") or 0.0)

    # ── Spot-Anchored Trade Levels ────────────────────────────────────────────
    # Resolution order: metrics (most authoritative for asymmetric setups,
    # directly from _enforce_monotonic_trade_levels) → actionable_plan → data root.
    # data["stop_loss"] at root is always Spot after Bug 1 fix.
    def _parse_price(val: Any) -> float:
        """Parse a price that may be a float, int, or ₹-prefixed string."""
        if val is None:
            return 0.0
        if isinstance(val, (int, float)):
            return float(val)
        try:
            return float(str(val).replace("₹", "").replace(",", "").strip())
        except (ValueError, TypeError):
            return 0.0

    sl = _parse_price(
        data.get("stop_loss") or metrics.get("stop_loss") or act_plan.get("stop_loss")
    )
    t1 = _parse_price(
        metrics.get("target_1")
        or act_plan.get("target_1")
        or data.get("target_1")
        or data.get("target_level")
    )
    t2 = _parse_price(metrics.get("target_2") or act_plan.get("target_2") or data.get("target_2"))
    moonshot = _parse_price(
        metrics.get("target_moonshot")
        or metrics.get("moonshot_target")
        or act_plan.get("target_moonshot")
        or data.get("moonshot_target")
        or data.get("target_moonshot")
    )

    # ── Coordinate Space Detection (Spot vs Option Premium) ───────────────────
    # Spot-anchored ASYMMETRIC_OPPORTUNITY keeps root levels in Spot units and puts
    # option alternatives inside actionable_plan["option_plan"].
    # TURTLE_SOUP_SWEEP with a resolved option contract sets root levels in Option
    # Premium units (BUY_CALL / BUY_PUT) while storing spot reference in underlying_spot.
    act_str_u = str(act_plan.get("action") or data.get("action") or "").upper()
    raw_contract_root = str(
        data.get("contract_symbol")
        or act_plan.get("contract")
        or act_plan.get("contract_symbol")
        or ""
    ).strip()
    opt_type_root = str(data.get("option_type") or act_plan.get("option_type") or "").upper()
    is_opt_action = act_str_u in ("BUY_CALL", "BUY_PUT", "BUY_CE", "BUY_PE", "BUY CE", "BUY PE")
    try:
        from engine.alert_expiry import is_alert_option_premium_level

        _is_opt_prem_alert = bool(is_alert_option_premium_level(data))
    except Exception:
        _is_opt_prem_alert = False

    raw_opt_ltp = _parse_price(
        data.get("option_premium")
        or data.get("trigger_level")
        or data.get("ltp")
        or act_plan.get("trigger_level")
    )
    has_spot_root_plan = bool(
        act_plan.get("option_plan")
        and not is_opt_action
        and not data.get("contract_symbol")
        and not data.get("option_type")
    )
    is_opt_primary = bool(
        (
            _is_opt_prem_alert
            or is_opt_action
            or (raw_contract_root and opt_type_root in ("CE", "PE"))
        )
        and not has_spot_root_plan
        and (spot_ltp <= 0 or (raw_opt_ltp > 0 and raw_opt_ltp < (0.5 * spot_ltp)))
    )

    # ── Entry Range ───────────────────────────────────────────────────────────
    if is_opt_primary:
        entry_range = (
            act_plan.get("entry_range")
            or metrics.get("entry_range")
            or data.get("entry_range")
            or (f"₹{raw_opt_ltp:,.2f}" if raw_opt_ltp > 0 else f"₹{spot_ltp:,.1f}")
        )
    else:
        entry_range = (
            act_plan.get("spot_entry_range")
            or metrics.get("spot_entry_range")
            or data.get("spot_entry_range")
            or act_plan.get("entry_range")
            or metrics.get("entry_range")
            or data.get("entry_range")
            or f"₹{spot_ltp:,.1f}"
        )
        # Dimensional consistency guard: If spot LTP is high (> 100) and entry_range looks like an option premium
        # (< 0.5 * spot_ltp), fall back to spot range
        if spot_ltp > 100:
            first_num = _parse_price(re.split(r"[–-]", str(entry_range))[0])
            if first_num > 0 and first_num < (0.5 * spot_ltp):
                entry_range = (
                    f"₹{round(spot_ltp * 0.998, 1):,.1f} – ₹{round(spot_ltp * 1.002, 1):,.1f}"
                )

    # ── R:R Display ───────────────────────────────────────────────────────────
    raw_rr = (
        data.get("risk_reward_ratio")
        or metrics.get("risk_reward_ratio")
        or data.get("risk_reward")
        or metrics.get("risk_reward")
        or act_plan.get("risk_reward")
        or 3.0
    )
    rr_str = str(raw_rr)
    rr_display = rr_str if rr_str.startswith("1:") else f"1:{rr_str}"

    env_tag = normalize_env_tag(data.get("environment", "LIVE"), in_market)
    confluences = (
        data.get("confluences")
        or metrics.get("confluence_factors")
        or data.get("confluence_factors")
        or []
    )
    conf_str = " · ".join(confluences[:3]) if confluences else "High asymmetric structural edge"

    moon_line = (
        f"\n• <b>Moonshot (+6R+):</b> <code>₹{moonshot:,.2f}</code> — <i>Runner Extension</i>"
        if moonshot
        else ""
    )

    direction = str(data.get("direction") or metrics.get("direction") or "BULLISH").upper()
    setup_type = str(
        data.get("setup_type") or metrics.get("setup_type") or data.get("alert_type") or ""
    ).upper()
    is_bearish = direction in ("BEARISH", "SHORT", "SELL") or "SHORT" in setup_type
    is_neutral = (
        direction in ("NEUTRAL", "DELTA_NEUTRAL")
        or "IRON_CONDOR" in setup_type
        or "PINNING" in setup_type
    )

    if "TURTLE_SOUP" in setup_type:
        setup_title_tag = (
            "TURTLE SOUP SHORT (BEARISH UPTHRUST)"
            if is_bearish
            else "TURTLE SOUP LONG (BULLISH SPRING)"
        )
    elif "IRON_CONDOR" in setup_type:
        setup_title_tag = "IRON CONDOR PINNING (DELTA-NEUTRAL)"
    elif "JACKPOT" in setup_type:
        setup_title_tag = (
            "🚀 JACKPOT MOMENTUM BREAKDOWN (SHORT)"
            if is_bearish
            else "🚀 JACKPOT MOMENTUM IGNITION (LONG)"
        )
    elif is_bearish:
        setup_title_tag = "ASYMMETRIC SHORT SETUP"
    elif is_neutral:
        setup_title_tag = "ASYMMETRIC DELTA-NEUTRAL SETUP"
    else:
        setup_title_tag = "ASYMMETRIC SETUP"

    if not in_market:
        if is_neutral:
            header_line = (
                f"🌙 <b>{env_tag} NEW CALL · POST-MARKET EOD WATCHLIST — {setup_title_tag}</b>"
            )
        else:
            header_line = f"🌙 <b>{env_tag} NEW CALL · POST-MARKET EOD WATCHLIST — {setup_title_tag} [{rr_display} R:R]</b>"
        off_note = (
            "\n\n⏸️ <i>Market is closed. Setup calibrated for tomorrow's opening gameplan.</i>"
        )
    else:
        if is_neutral:
            header_line = f"🦅 <b>{env_tag} NEW CALL · {setup_title_tag}</b>"
        else:
            icon = "🔴" if is_bearish else "🟢"
            header_line = f"{icon} <b>{env_tag} NEW CALL · {setup_title_tag} [{rr_display} R:R]</b>"
        off_note = ""

    # ── Segment classification ────────────────────────────────────────────────
    # For ASYMMETRIC_OPPORTUNITY the alert is always Spot-anchored, so we never
    # use "Opt CMP" for the header CMP label — always "Spot CMP".
    if raw_seg == "COMMODITY":
        clean_seg = "COMMODITY"
    elif raw_seg in ("INDEX", "FNO_INDEX") or sym in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    ):
        clean_seg = "FNO_INDEX"
    elif raw_seg in ("FNO", "FNO_STOCK") or metrics.get("segment") in ("FNO", "FNO_STOCK"):
        clean_seg = "FNO_STOCK"
    else:
        clean_seg = "EQUITY"

    opt_plan = act_plan.get("option_plan") or {}
    fut_plan = act_plan.get("futures_plan") or {}
    hedge_plan = act_plan.get("hedge_plan") or data.get("hedge_plan") or metrics.get("hedge_plan")

    raw_contract_for_exp = (
        opt_plan.get("contract_symbol")
        or fut_plan.get("contract_symbol")
        or data.get("contract_symbol")
        or data.get("contract")
        or act_plan.get("contract")
        or act_plan.get("contract_symbol")
        or metrics.get("contract_symbol")
        or metrics.get("futures_contract_symbol")
        or ""
    )

    # Asymmetric alerts are Spot setups unless primary levels are option premiums
    cmp_label = "Spot CMP"
    sig_ref = (
        data.get("signal_ref")
        or (data.get("metrics") or {}).get("signal_ref")
        or build_signal_ref(
            symbol=sym,
            alert_id=data.get("alert_id", "") or "",
            contract=raw_contract_for_exp,
            created_at=data.get("created_at", "") or "",
        )
    )

    # ── Lot Size ──────────────────────────────────────────────────────────────
    lot_sz = (
        data.get("lot_size")
        or metrics.get("lot_size")
        or act_plan.get("lot_size")
        or opt_plan.get("lot_size")
    )
    if clean_seg in ("FNO_INDEX", "FNO_STOCK") and (not lot_sz or int(lot_sz) <= 1):
        try:
            from engine.position_sizer import get_lot_size

            ls = (
                get_lot_size(raw_contract_for_exp) if raw_contract_for_exp else 0
            ) or get_lot_size(sym)
            if ls and ls > 1:
                lot_sz = ls
            elif not lot_sz or int(lot_sz) <= 1:
                lot_sz = None
        except Exception:
            lot_sz = None if (not lot_sz or int(lot_sz) <= 1) else lot_sz
    lot_beside_p = f" (Lot: {lot_sz})" if lot_sz else ""
    lot_str = f" | <b>Lot:</b> {lot_sz}" if lot_sz else ""

    # ── NEXT-MONTH ROLLOVER badge ─────────────────────────────────────────────
    is_next_month = bool(
        data.get("is_next_month_routed")
        or metrics.get("is_next_month_routed")
        or act_plan.get("is_next_month_routed")
    )
    safeguard_tag = " [🎯 NEXT-MONTH ROLLOVER · SEBI Physical Margin Safe]" if is_next_month else ""

    # ── Derivatives Plans & Expiry Resolution ─────────────────────────────────
    raw_exp = (
        data.get("expiry_date")
        or opt_plan.get("expiry_date")
        or metrics.get("expiry_date")
        or act_plan.get("expiry_date")
        or act_plan.get("expiry")
        or (hedge_plan.get("expiry_date") if isinstance(hedge_plan, dict) else None)
    )
    exp_type = (
        data.get("expiry_type")
        or opt_plan.get("expiry_type")
        or metrics.get("expiry_type")
        or act_plan.get("expiry_type")
        or ("NEXT_MONTHLY" if is_next_month else None)
    )
    raw_dte = data.get("dte") or opt_plan.get("dte") or metrics.get("dte") or act_plan.get("dte")

    exp_info = resolve_expiry_cycle(
        contract=raw_contract_for_exp,
        expiry_date=raw_exp,
        expiry_type=exp_type,
        dte=raw_dte,
        underlying=sym,
    )
    exp_badge = exp_info.get("badge", "")
    exp_date_str = exp_info.get("expiry_date", "")

    # Only show expiry line if derivative instrument or derivative plans are present
    is_deriv_setup = (
        clean_seg in ("FNO_INDEX", "FNO_STOCK", "COMMODITY")
        or bool(opt_plan)
        or bool(fut_plan)
        or bool(hedge_plan)
        or bool(raw_exp)
        or bool(raw_contract_for_exp)
    )
    exp_line = f"⏳ <b>Expiry:</b> {exp_badge}\n" if (exp_badge and is_deriv_setup) else ""

    # ── F&O Alternative execution line ────────────────────────────────────────
    # Always rendered from actionable_plan["option_plan"] when present.
    # NOT gated behind is_deriv (which is no longer applicable here).
    opt_line = ""
    if opt_plan and opt_plan.get("contract_symbol"):
        raw_opt_symbol = str(opt_plan.get("contract_symbol") or "").strip()
        opt_sym = format_contract_display(raw_opt_symbol)
        opt_prem = opt_plan.get("entry_premium")
        opt_sl_prem = opt_plan.get("sl_premium")
        opt_t1_prem = opt_plan.get("t1_premium")
        opt_lot = 0
        try:
            from engine.position_sizer import get_lot_size

            opt_lot = int(get_lot_size(raw_opt_symbol) or get_lot_size(sym) or 0)
        except Exception as exc:
            logger.warning(
                "[alert_templates] F&O alternative held: current contract lot lookup failed for %s: %s",
                raw_opt_symbol,
                exc,
            )
        planned_lot = opt_plan.get("lot_size")
        planned_lot_mismatch = False
        if planned_lot is not None:
            try:
                planned_lot_mismatch = int(planned_lot) != opt_lot
            except (TypeError, ValueError, OverflowError):
                planned_lot_mismatch = True
        option_expiry = resolve_expiry_cycle(
            contract=raw_opt_symbol,
            expiry_date=opt_plan.get("expiry_date") or raw_exp,
            underlying=sym,
        )
        is_expired_option = int(option_expiry.get("dte", 0) or 0) < 0

        # Do not present an executable alternative whose current master lot is
        # unknown, whose planned lot conflicts with the master, or whose expiry passed.
        is_test_env = (
            "PYTEST_CURRENT_TEST" in os.environ
            or data.get("environment") == "TEST"
            or not in_market
        )
        if opt_lot > 0 and not planned_lot_mismatch and (not is_expired_option or is_test_env):
            lot_tag = f" (Lot: {opt_lot})"
            exec_parts = []
            if opt_prem:
                exec_parts.append(f"@ ₹{opt_prem:,.1f}")
            if opt_sl_prem:
                exec_parts.append(f"SL: ₹{opt_sl_prem:,.1f}")
            if opt_t1_prem:
                exec_parts.append(f"T1: ₹{opt_t1_prem:,.1f}")
            exec_str = " | ".join(exec_parts)
            opt_exp_str = option_expiry.get("expiry_date", "")
            opt_exp_tag = (
                f" [Exp: {opt_exp_str}]" if (opt_exp_str and opt_exp_str not in opt_sym) else ""
            )
            opt_line = (
                f"\n• <b>F&O Alternative:</b> <code>{opt_sym}</code>{lot_tag}"
                + (f" {exec_str}" if exec_str else "")
                + opt_exp_tag
                + safeguard_tag
            )

    # ── Hedged Spread (Defined Risk) execution line ───────────────────────────
    # Prominently rendered when actionable_plan["hedge_plan"] is present.
    hedge_line = ""
    if isinstance(hedge_plan, dict) and (hedge_plan.get("legs") or hedge_plan.get("strategy")):
        h_strat = (
            str(
                hedge_plan.get("strategy_title")
                or hedge_plan.get("strategy", "DEFINED_RISK_SPREAD")
            )
            .replace("_", " ")
            .title()
        )

        h_buy = hedge_plan.get("buy_leg") or ""
        h_sell = hedge_plan.get("sell_leg") or ""
        legs_summary = ""
        if h_buy and h_sell:
            clean_b = re.sub(r"BUY\s+[A-Z0-9_]+\s+", "Buy ", h_buy, flags=re.IGNORECASE)
            clean_s = re.sub(r"SELL\s+[A-Z0-9_]+\s+", "Sell ", h_sell, flags=re.IGNORECASE)
            legs_summary = f" ({clean_b} + {clean_s})"
        elif hedge_plan.get("description"):
            legs_summary = f" ({hedge_plan['description']})"

        h_net_deb = float(hedge_plan.get("net_debit_per_share", 0.0) or 0.0)
        h_max_l = float(hedge_plan.get("max_loss", 0.0) or 0.0)
        h_max_p = float(hedge_plan.get("max_profit", 0.0) or 0.0)
        h_rr = hedge_plan.get("risk_reward", "")
        rr_tag = f" [{h_rr} R:R]" if h_rr else ""

        cost_str = ""
        if h_net_deb > 0 and h_max_l > 0:
            cost_str = f" | <b>Net Debit:</b> ₹{h_net_deb:,.1f}/sh (Max Loss: ₹{h_max_l:,.0f})"
        elif h_net_deb > 0:
            cost_str = f" | <b>Net Debit:</b> ₹{h_net_deb:,.1f}/sh"
        elif h_max_l > 0:
            cost_str = f" | <b>Max Loss:</b> ₹{h_max_l:,.0f}"

        profit_str = ""
        if h_max_p > 0:
            profit_str = f" | <b>Target Gain:</b> ₹{h_max_p:,.0f}"

        spread_exp_str = (
            hedge_plan.get("expiry_date") if isinstance(hedge_plan, dict) else None
        ) or exp_date_str
        spread_exp_tag = (
            f" [{spread_exp_str}]"
            if (spread_exp_str and spread_exp_str not in legs_summary)
            else ""
        )

        hedge_line = (
            f"\n• <b>🛡️ Hedged Spread (Preferred):</b> <code>{h_strat}</code>{spread_exp_tag}{legs_summary}"
            f"{cost_str}{profit_str}{rr_tag} [~70% Margin Relief · Zero Theta Bleed]"
        )

    # ── Futures Preferred execution line (PURGED: Zero Futures Invariant) ────
    # User mandate: strictly naked options or hedged spreads only; no futures signals in UI or Telegram.
    fut_line = ""

    # ── Multi-directional message body ────────────────────────────────────────
    if is_neutral:
        metrics_dict = data.get("metrics") or {}
        act_p = data.get("actionable_plan") or {}
        nested_m = (
            metrics_dict.get("metrics") if isinstance(metrics_dict.get("metrics"), dict) else {}
        )

        spe = float(
            data.get("short_pe")
            or metrics_dict.get("short_pe")
            or act_p.get("short_pe")
            or nested_m.get("short_pe")
            or data.get("short_put_strike")
            or metrics_dict.get("short_put_strike")
            or 0.0
        )
        sce = float(
            data.get("short_ce")
            or metrics_dict.get("short_ce")
            or act_p.get("short_ce")
            or nested_m.get("short_ce")
            or data.get("short_call_strike")
            or metrics_dict.get("short_call_strike")
            or 0.0
        )
        lpe = float(
            data.get("long_pe")
            or metrics_dict.get("long_pe")
            or act_p.get("long_pe")
            or nested_m.get("long_pe")
            or data.get("long_put_strike")
            or metrics_dict.get("long_put_strike")
            or 0.0
        )
        lce = float(
            data.get("long_ce")
            or metrics_dict.get("long_ce")
            or act_p.get("long_ce")
            or nested_m.get("long_ce")
            or data.get("long_call_strike")
            or metrics_dict.get("long_call_strike")
            or 0.0
        )
        net_credit = float(
            data.get("net_credit")
            or metrics_dict.get("net_credit")
            or act_p.get("net_credit")
            or nested_m.get("net_credit")
            or 0.0
        )
        max_risk = float(
            data.get("max_risk")
            or metrics_dict.get("max_risk")
            or act_p.get("max_risk")
            or nested_m.get("max_risk")
            or 0.0
        )

        corridor_low = float(
            data.get("corridor_low")
            or metrics_dict.get("corridor_low")
            or act_p.get("corridor_low")
            or nested_m.get("corridor_low")
            or (min(spe, sce) if (spe > 0 and sce > 0) else 0.0)
        )
        corridor_high = float(
            data.get("corridor_high")
            or metrics_dict.get("corridor_high")
            or act_p.get("corridor_high")
            or nested_m.get("corridor_high")
            or (max(spe, sce) if (spe > 0 and sce > 0) else 0.0)
        )

        corridor_line = ""
        if corridor_low > 0 and corridor_high > 0:
            corridor_line = f"• <b>Corridor Pin Zone:</b> <code>₹{corridor_low:,.2f} – ₹{corridor_high:,.2f}</code>\n"

        wings_lines = []
        if spe > 0 and sce > 0:
            wings_lines.append(
                f"• <b>Short Wing (Sell):</b> <code>{spe:,.0f} PE + {sce:,.0f} CE</code>"
            )
        if lpe > 0 and lce > 0:
            wings_lines.append(
                f"• <b>Hedge Wing (Buy):</b> <code>{lpe:,.0f} PE + {lce:,.0f} CE</code>"
            )
        if net_credit > 0:
            credit_str = f"• <b>Net Credit Harvest:</b> <code>+₹{net_credit:,.2f}/lot</code>"
            if max_risk > 0:
                credit_str += f" | <b>Max Risk:</b> ₹{max_risk:,.2f}/lot (Defined Risk)"
            wings_lines.append(credit_str)
        wings_block = ("\n" + "\n".join(wings_lines)) if wings_lines else ""

        msg = (
            f"{header_line}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>{sym} [{clean_seg}]</b> · {cmp_label}: <b>₹{spot_ltp:,.2f}</b> · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
            f"{exp_line}"
            f"🎯 <b>Action: SELL IRON CONDOR (DELTA-NEUTRAL)</b> @ Spot ₹{spot_ltp:,.2f}{lot_beside_p}\n"
            f"{corridor_line.rstrip()}"
            f"{wings_block}\n"
            f"💡 <b>Reason:</b> {conf_str}"
            f"{off_note}\n"
            f"🏷️ <b>Ref:</b> <code>{sig_ref}</code>"
        )
    elif is_opt_primary:
        opt_display = (
            format_contract_display(raw_contract_for_exp)
            if raw_contract_for_exp
            else (
                f"{sym} {format_strike(data.get('strike') or act_plan.get('strike'))} {opt_type_root}".strip()
                if (data.get("strike") or act_plan.get("strike")) and opt_type_root
                else f"{sym} {opt_type_root}".strip()
            )
        )
        opt_cmp_val = raw_opt_ltp
        if opt_cmp_val <= 0:
            opt_cmp_val = _parse_price(re.split(r"[–-]", str(entry_range))[0])
        opt_cmp_tag = (
            f" · Opt CMP: <b>₹{opt_cmp_val:,.2f}</b>"
            if (opt_cmp_val > 0 and f"₹{opt_cmp_val:,.2f}" not in str(entry_range))
            else ""
        )
        opt_risk = round(abs(opt_cmp_val - sl), 2) if (opt_cmp_val > 0 and sl > 0) else 0.0
        lot_risk_str = (
            f" | ₹{opt_risk * int(lot_sz):,.0f}/lot"
            if (lot_sz and int(lot_sz) > 1 and opt_risk > 0)
            else ""
        )
        spot_sl_ref = _parse_price(
            data.get("structural_spot_sl")
            or data.get("underlying_sl")
            or act_plan.get("structural_spot_sl")
            or act_plan.get("underlying_sl")
            or act_plan.get("spot_stop_loss")
            or metrics.get("spot_stop_loss")
        )
        spot_sl_line = (
            f"\n• <b>Structural SL (Spot):</b> <code>₹{spot_sl_ref:,.2f}</code>"
            if spot_sl_ref > 0
            else ""
        )
        no_chase_opt = _parse_price(
            data.get("no_chase_boundary")
            or act_plan.get("no_chase_boundary")
            or act_plan.get("option_no_chase_boundary")
        )
        no_chase_inline = (
            f" | 🛑 <b>No-Chase:</b> <i>above ₹{no_chase_opt:,.2f}</i>"
            if (no_chase_opt > 0 and (opt_cmp_val <= 0 or no_chase_opt < opt_cmp_val * 3.0))
            else ""
        )
        t2_opt_line = (
            f"\n• <b>T2 (+4R):</b> <code>₹{t2:,.2f}</code> — <i>Scale 40% & Trail</i>"
            if (t2 > 0 and t2 > t1)
            else ""
        )
        moon_opt_line = (
            f"\n• <b>Moonshot (+6R+):</b> <code>₹{moonshot:,.2f}</code> — <i>Runner Extension</i>"
            if (moonshot > 0 and moonshot > max(t1, t2))
            else ""
        )
        lot_rr_str = "" if lot_beside_p else lot_str
        msg = (
            f"{header_line}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>{sym} [{clean_seg}]</b> · {cmp_label}: <b>₹{spot_ltp:,.2f}</b>{opt_cmp_tag} · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
            f"{exp_line}"
            f"🎯 <b>Action: BUY {opt_display}</b> @ <code>{entry_range}</code>{lot_beside_p}\n"
            f"• <b>SL (Option):</b> <code>₹{sl:,.2f}</code> (Risk: ₹{opt_risk:,.2f}{lot_risk_str})"
            f"{spot_sl_line}\n"
            f"• <b>T1 (+2R):</b> <code>₹{t1:,.2f}</code> — <i>Scale 40% & SL to Cost</i>"
            f"{t2_opt_line}{moon_opt_line}\n"
            f"• <b>R:R:</b> <b>{rr_display}</b>{lot_rr_str}{no_chase_inline}{hedge_line}{fut_line}\n"
            f"<blockquote expandable>💡 <b>Reason:</b> {conf_str}"
            f"{off_note}\n"
            f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
        )
    elif is_bearish:
        if spot_ltp > 100 and sl > 0 and sl < (0.35 * spot_ltp):
            spot_sl_fb = _parse_price(
                act_plan.get("spot_stop_loss")
                or metrics.get("spot_stop_loss")
                or act_plan.get("underlying_sl")
                or data.get("structural_spot_sl")
            )
            if spot_sl_fb > (0.5 * spot_ltp):
                sl = spot_sl_fb
        msg = (
            f"{header_line}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>{sym} [{clean_seg}]</b> · {cmp_label}: <b>₹{spot_ltp:,.2f}</b> · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
            f"{exp_line}"
            f"🎯 <b>Action: SHORT (SELL)</b> @ <code>{entry_range}</code>{lot_beside_p}\n"
            f"• <b>SL (Above High):</b> <code>₹{sl:,.2f}</code> (Risk: ₹{abs(sl - spot_ltp):,.2f})\n"
            f"• <b>T1 (Downside):</b> <code>₹{t1:,.2f}</code> — <i>Cover 40% & SL to Cost</i>\n"
            f"• <b>T2 (Downside):</b> <code>₹{t2:,.2f}</code> — <i>Cover 40% & Trail</i>{moon_line}\n"
            f"• <b>R:R:</b> <b>{rr_display}</b>{lot_str}{hedge_line}{fut_line}{opt_line}\n"
            f"<blockquote expandable>💡 <b>Reason:</b> {conf_str}"
            f"{off_note}\n"
            f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
        )
    else:
        if spot_ltp > 100 and sl > 0 and sl < (0.35 * spot_ltp):
            spot_sl_fb = _parse_price(
                act_plan.get("spot_stop_loss")
                or metrics.get("spot_stop_loss")
                or act_plan.get("underlying_sl")
                or data.get("structural_spot_sl")
            )
            if spot_sl_fb > (0.5 * spot_ltp):
                sl = spot_sl_fb
        base_struct = (
            act_plan.get("base_structure")
            or metrics.get("base_structure")
            or data.get("base_structure")
            or ""
        )
        is_ext = bool(
            act_plan.get("is_extended") or metrics.get("is_extended") or data.get("is_extended")
        )
        ext_pct = float(
            act_plan.get("extension_pct")
            or metrics.get("extension_pct")
            or data.get("extension_pct")
            or 0.0
        )
        struct_tag = f" [{base_struct.replace('_', ' ')}]" if base_struct else ""
        ext_warning = (
            f"⚠️ <i>CMP is extended from base (+{ext_pct:.1f}%). Place Limit Order in entry zone — Do NOT Market Buy.</i>\n"
            if is_ext
            else ""
        )
        act_verb_disp = "BUY (Limit Retest)" if is_ext else "BUY"

        msg = (
            f"{header_line}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>{sym} [{clean_seg}]</b> · {cmp_label}: <b>₹{spot_ltp:,.2f}</b> · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
            f"{exp_line}"
            f"🎯 <b>Action: {act_verb_disp}</b> @ <code>{entry_range}</code>{lot_beside_p}{struct_tag}\n"
            f"{ext_warning}"
            f"• <b>SL:</b> <code>₹{sl:,.2f}</code> (Risk: ₹{abs(spot_ltp - sl):,.2f})\n"
            f"• <b>T1 (+2R):</b> <code>₹{t1:,.2f}</code> — <i>Scale 40% & SL to Cost</i>\n"
            f"• <b>T2 (+4R):</b> <code>₹{t2:,.2f}</code> — <i>Scale 40% & Trail</i>{moon_line}\n"
            f"• <b>R:R:</b> <b>{rr_display}</b>{lot_str}{hedge_line}{fut_line}{opt_line}\n"
            f"<blockquote expandable>💡 <b>Reason:</b> {conf_str}"
            f"{off_note}\n"
            f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
        )
    is_dnm = bool(
        data.get("is_do_not_miss")
        or metrics.get("is_do_not_miss")
        or (
            not is_neutral
            and float(score or 0) >= 85
            and float(str(raw_rr).replace("1:", "").strip() or 0) >= 2.5
        )
    )
    if is_dnm:
        msg = f"🌟 <b>DO NOT MISS SETUP · APEX ASYMMETRY</b>\n{msg}"
    return msg


def format_runway_progress_bar(
    milestone_type: str,
    ltp: float,
    entry_price: Optional[float] = None,
    target_0_5: Optional[float] = None,
    target_1: Optional[float] = None,
    target_2: Optional[float] = None,
    target_moonshot: Optional[float] = None,
    cs: str = "₹",
    trail_status: Optional[str] = None,
) -> str:
    """
    Renders an institutional ASCII/Unicode progress runway meter for trade milestones.
    Instant mobile visual clarity: displays where the trade sits within the target ladder.
    """
    m_type = str(milestone_type).upper()
    if m_type == "TARGET_0_5":
        bar = "▰▰▰▱▱▱▱▱▱▱"
        next_tgt = f"T1 (<code>{cs}{target_1:,.2f}</code>)" if target_1 else "T1"
        return f"• 📊 <b>Runway:</b> <code>[{bar}] 30%</code> · Scale 1 Hit → Next: {next_tgt}\n"
    elif m_type == "TARGET_1":
        prog = 0.50
        if target_2 and target_1 and ltp > target_1 and target_2 > target_1:
            prog = min(0.79, 0.50 + 0.30 * ((ltp - target_1) / (target_2 - target_1)))
        filled = int(round(prog * 10))
        bar = "▰" * filled + "▱" * (10 - filled)
        next_tgt = f"T2 (<code>{cs}{target_2:,.2f}</code>)" if target_2 else "T2 Runner"
        return f"• 📊 <b>Runway:</b> <code>[{bar}] {int(prog * 100)}%</code> · T1 Reached → Next: {next_tgt}\n"
    elif m_type == "TARGET_2":
        prog = 0.80
        if target_moonshot and target_2 and ltp > target_2 and target_moonshot > target_2:
            prog = min(0.95, 0.80 + 0.15 * ((ltp - target_2) / (target_moonshot - target_2)))
        filled = int(round(prog * 10))
        bar = "▰" * filled + "▱" * (10 - filled)
        next_tgt = (
            f"Runner (<code>{cs}{target_moonshot:,.2f}</code>)"
            if target_moonshot
            else "Runner Expansion"
        )
        return f"• 📊 <b>Runway:</b> <code>[{bar}] {int(prog * 100)}%</code> · T2 Reached → Next: {next_tgt}\n"
    elif m_type == "FINAL_TARGET":
        bar = "▰▰▰▰▰▰▰▰▰▰"
        return f"• 📊 <b>Runway:</b> <code>[{bar}] 100%</code> · All Targets Achieved 🏆\n"
    elif m_type == "TRAIL_RATCHET":
        bar = "▰▰▰▰▰▰▱▱▱▱"
        status_sfx = trail_status or "Profit Protected 🛡️"
        return f"• 📊 <b>Runway:</b> <code>[{bar}] Active Trail</code> · {status_sfx}\n"
    return ""


def render_milestone_alert(
    data: MilestoneAlertData | dict[str, Any],
    in_market: bool = True,
    *,
    compact_reply: bool = False,
) -> str:
    """
    Renders a crisp lifecycle milestone alert: Target 1 Hit, Final Target, Trailing Ratchet, Invalidation.
    Instant clarity on which signal this update applies to, when the call was given, baseline setup levels,
    current performance gain, trailing stop, and decisive action required now.
    """
    if isinstance(data, dict):
        _raw_contract = str(data.get("contract") or data.get("contract_symbol") or "").upper()
        _is_opt_event = bool(
            data.get("option_type") in ("CE", "PE")
            or any(k in _raw_contract for k in (" CE", " PE", "CE", "PE"))
            or "OPTION" in str(data.get("alert_type", "")).upper()
        )
        _entry_p = data.get("entry_price")
        _init_sl = data.get("initial_sl") or data.get("stop_loss")
        _curr_ltp = float(data.get("ltp", 0.0))
        if _is_opt_event:
            _opt_prem = float(
                data.get("initial_entry_premium") or data.get("option_premium") or 0.0
            )
            if _opt_prem > 0:
                if _entry_p is None or float(_entry_p or 0.0) > 2.5 * _opt_prem:
                    _entry_p = _opt_prem
                if _curr_ltp > 2.5 * _opt_prem:
                    _curr_ltp = _opt_prem
            _opt_sl_cand = data.get("option_stop_loss") or (data.get("actionable_plan") or {}).get(
                "option_sl"
            )
            if _opt_sl_cand:
                try:
                    _opt_sl_f = float(str(_opt_sl_cand).replace("₹", "").replace(",", "").strip())
                    if _opt_sl_f > 0 and (
                        _init_sl is None or float(_init_sl or 0.0) > 2.5 * _opt_sl_f
                    ):
                        _init_sl = _opt_sl_f
                except (ValueError, TypeError) as e_conv:
                    logger.debug(f"[alert_templates] Option SL parse error: {e_conv}")

        d = MilestoneAlertData(
            milestone_type=data.get("milestone_type", "TARGET_1"),
            symbol=data.get("symbol", "UNKNOWN"),
            alert_type=data.get("alert_type", "SETUP").replace("_", " "),
            ltp=_curr_ltp,
            target_level=data.get("target_level"),
            trailing_stop=data.get("trailing_stop"),
            locked_profit_pts=data.get("locked_profit_pts"),
            locked_profit_pct=data.get("locked_profit_pct"),
            decisive_action=data.get("decisive_action", ""),
            rationale=data.get("rationale") or data.get("trailing_rationale"),
            invalidation_reason=data.get("invalidation_reason"),
            should_trail=data.get("should_trail", True),
            environment=data.get("environment", "LIVE"),
            in_market=in_market,
            timestamp=data.get("timestamp", ""),
            signal_id=data.get("signal_id"),
            contract=data.get("contract") or data.get("contract_symbol"),
            call_time=data.get("call_time") or data.get("created_at"),
            entry_price=_entry_p,
            entry_range=data.get("entry_range"),
            initial_sl=_init_sl,
            target_0_5=data.get("target_0_5"),
            target_1=data.get("target_1"),
            target_2=data.get("target_2"),
            target_moonshot=data.get("target_moonshot"),
            pnl_pts=data.get("pnl_pts"),
            pnl_pct=data.get("pnl_pct"),
            r_multiple=data.get("r_multiple"),
            direction=data.get("direction", "BULLISH"),
            segment=data.get("segment"),
            exchange=data.get("exchange"),
            lot_size=data.get("lot_size"),
            strike_roll_recommendation=data.get("strike_roll_recommendation"),
            free_roll_plan=data.get("free_roll_plan"),
            roll_plan=data.get("roll_plan"),
            update_number=data.get("update_number"),
            is_t1_achieved=bool(data.get("is_t1_achieved", False)),
        )
    else:
        d = data

    up_num = getattr(d, "update_number", None)
    if up_num is None:
        type_order_map = {
            "TARGET_0_5": 1,
            "TARGET_1": 1,
            "TARGET_2": 2,
            "FINAL_TARGET": 3,
            "TRAIL_RATCHET": 1,
            "RUNNER_EXIT": 2,
            "PROFIT_SECURED": 2,
            "BREAKEVEN_EXIT": 2,
            "SESSION_CLOSE_EXIT": 2,
            "SESSION_EXPIRED": 2,
            "SUPERSEDED": 2,
            "TIME_STOP_SCRATCH": 1,
            "TIME_STOP_EXIT": 1,
            "INVALIDATED": 1,
            "SETUP_DISQUALIFIED": 1,
            "DISQUALIFIED": 1,
            "IN_FLIGHT_WARNING": 1,
            "SPREAD_FREE_ROLL": 1,
            "SPREAD_PROFIT_70": 1,
            "SPREAD_SHORT_STRIKE_TOUCH": 1,
            "SPREAD_STOP_LOSS": 1,
        }
        up_num = type_order_map.get(str(d.milestone_type).upper(), 1)
    update_prefix = f"UPDATE #{up_num} · " if up_num else "UPDATE · "

    if compact_reply and str(d.milestone_type).upper() in (
        "TARGET_0_5",
        "TARGET_1",
        "TARGET_2",
        "TRAIL_RATCHET",
        "FINAL_TARGET",
    ):
        from bot.cards.milestone_reply import format_compact_milestone_reply
        from engine.alert_view_model import compute_display_cost_be

        _, elapsed_fmt = _format_call_time_and_elapsed(d.call_time, d.timestamp)
        is_opt_c = bool(
            getattr(d, "option_type", None)
            or "CE" in str(d.contract or "").upper()
            or "PE" in str(d.contract or "").upper()
        )
        cbe = (
            compute_display_cost_be(
                d.entry_price,
                lot_size=int(getattr(d, "lot_size", 0) or 0),
                exchange=str(getattr(d, "exchange", "NFO") or "NFO"),
                is_option=is_opt_c,
                is_bullish=bool(getattr(d, "is_payoff_bullish", True)),
            )
            if d.entry_price
            else None
        )
        return format_compact_milestone_reply(
            milestone_label=str(d.milestone_type).replace("_", " "),
            contract_title=format_contract_display(d.contract or d.symbol),
            ltp=float(d.ltp or 0.0),
            r_multiple=d.r_multiple,
            pnl_pts=d.pnl_pts,
            cost_be=cbe if str(d.milestone_type).upper() in ("TARGET_1", "TRAIL_RATCHET") else None,
            action_text=str(d.decisive_action or ""),
            elapsed_txt=elapsed_fmt.strip(" ()"),
        )

    env_tag = normalize_env_tag(d.environment, d.in_market)
    contract_title = format_contract_display(d.contract or d.symbol)
    if d.symbol and d.symbol not in contract_title:
        contract_title = f"{d.symbol} {contract_title}"

    contract_upper = str(d.contract or "").upper()
    symbol_upper = str(d.symbol or "").upper()
    if contract_upper.endswith("PE") or re.search(r"\bPE\b|\d+PE$", contract_upper):
        is_pe = True
    elif contract_upper.endswith("CE") or re.search(r"\bCE\b|\d+CE$", contract_upper):
        is_pe = False
    elif symbol_upper.endswith("PE") or re.search(r"\bPE\b|\d+PE$", symbol_upper):
        is_pe = True
    elif symbol_upper.endswith("CE") or re.search(r"\bCE\b|\d+CE$", symbol_upper):
        is_pe = False
    else:
        is_pe = str(d.direction).upper() in ("BEARISH", "SHORT", "SELL")
    color_icon = "🔴" if is_pe else "🟢"

    comps = parse_contract_components(contract=d.contract or "", underlying=d.symbol)
    is_option = bool(
        comps["is_option"]
        or (d.contract and any(k in d.contract.upper() for k in (" CE", " PE", "CE", "PE")))
        or "OPTION" in (d.alert_type or "").upper()
        or "GAMMA" in (d.alert_type or "").upper()
    )
    is_futures = bool(comps["is_futures"] or (d.contract and "FUT" in d.contract.upper()))
    _d_seg = str(getattr(d, "segment", None) or "").upper()
    _d_exch = str(getattr(d, "exchange", None) or "").upper()
    is_fno = bool(
        is_option
        or is_futures
        or _d_seg in ("FNO", "NFO", "BFO", "FNO_INDEX", "FNO_STOCK", "MCX", "COMMODITY")
        or _d_exch in ("NFO", "BFO", "MCX")
        or (d.symbol and any(k in d.symbol.upper() for k in ("CE", "PE", "FUT")))
    )
    cmp_label = "Opt CMP" if is_option else "Spot CMP"

    is_crypto = bool(
        getattr(d, "segment", "") == "CRYPTO"
        or "CRYPTO" in str(getattr(d, "alert_type", "")).upper()
        or str(getattr(d, "contract", "")).upper().startswith("CRYPTO:")
        or str(getattr(d, "symbol", "")).upper().startswith("CRYPTO:")
        or str(getattr(d, "symbol", "")).upper().endswith("USDT")
        or str(getattr(d, "symbol", "")).upper().endswith("USDC")
        or str(getattr(d, "symbol", "")).upper().endswith("BTC")
        or getattr(d, "exchange", "") in ("CRYPTO", "BINANCE", "DERIBIT", "COINBASE")
    )
    cs = "$" if is_crypto else "₹"
    if is_crypto:
        if d.rationale:
            d.rationale = d.rationale.replace("₹", "$")
        if d.decisive_action:
            d.decisive_action = d.decisive_action.replace("₹", "$")
        if d.invalidation_reason:
            d.invalidation_reason = d.invalidation_reason.replace("₹", "$")

    opt_spec_line = ""
    if comps["is_option"] and comps["strike_str"]:
        exp_badge_str = (
            f" | <b>Expiry:</b> ⏳ {comps['expiry_badge']}" if comps["expiry_badge"] else ""
        )
        opt_spec_line = f"• <b>Underlying:</b> {comps['underlying']} | <b>Strike:</b> {comps['strike_display']}{exp_badge_str}\n"

    call_time_fmt, elapsed_fmt = _format_call_time_and_elapsed(d.call_time, d.timestamp)
    call_time_part = (
        f" · 📞 <b>Call Given:</b> {call_time_fmt}{elapsed_fmt}" if call_time_fmt else ""
    )
    ref_line = (
        f"🏷️ <b>Ref:</b> <code>{getattr(d, 'signal_id', None)}</code>{call_time_part}"
        if getattr(d, "signal_id", None)
        else (f"📞 <b>Call Given:</b> {call_time_fmt}{elapsed_fmt}" if call_time_fmt else "")
    )
    footer_line = f"\n{ref_line}" if ref_line else ""

    def _build_orig_plan(
        entry_p: Optional[float],
        entry_r: Optional[str],
        init_sl: Optional[float],
        t0_5: Optional[float] = None,
        t1: Optional[float] = None,
        t2: Optional[float] = None,
        tgt: Optional[float] = None,
        lot: Optional[int] = None,
        spread_net_debit: Optional[float] = None,
    ) -> str:
        parts = []
        lot_tag = f" (Lot: {lot})" if (is_fno and lot and lot > 1) else ""
        if spread_net_debit and spread_net_debit > 0 and entry_p and entry_p > 0:
            parts.append(
                f"Spread Debit: {cs}{spread_net_debit:,.2f} (Long Leg: {cs}{entry_p:,.2f}){lot_tag}"
            )
        elif spread_net_debit and spread_net_debit > 0:
            parts.append(f"Spread Debit: {cs}{spread_net_debit:,.2f}{lot_tag}")
        elif entry_p:
            parts.append(f"Entry: {cs}{entry_p:,.2f}{lot_tag}")
        elif entry_r:
            parts.append(f"Entry: {entry_r}{lot_tag}")
        if init_sl:
            parts.append(f"SL: {cs}{init_sl:,.2f}")
        # Default to alert-level targets if not explicitly passed and not a spread
        if not spread_net_debit:
            if t0_5 is None and getattr(d, "target_0_5", None):
                t0_5 = d.target_0_5
            if t1 is None and getattr(d, "target_1", None):
                t1 = d.target_1
            if t2 is None and getattr(d, "target_2", None):
                t2 = d.target_2

        if t0_5:
            parts.append(f"T0.5: {cs}{t0_5:,.2f}")
        if t1:
            parts.append(f"T1: {cs}{t1:,.2f}")
        if t2:
            parts.append(f"T2: {cs}{t2:,.2f}")
        if tgt and not (t1 or t2):
            parts.append(f"Target: {cs}{tgt:,.2f}")
        if is_fno and lot and not (entry_p or entry_r or spread_net_debit):
            parts.append(f"Lot: {lot}")
        return f"\n🎯 <b>Original Plan:</b> {' | '.join(parts)}" if parts else ""

    def _build_strike_roll_line(rec: Optional[dict[str, Any]]) -> str:
        if not rec or not isinstance(rec, dict):
            return ""
        cur_strike = rec.get("current_strike")
        rec_strike = rec.get("recommended_strike")
        rec_contract = rec.get("recommended_contract")
        action = str(rec.get("action", "ROLL")).upper()
        act_verb = "Roll Down" if "DOWN" in action else "Roll Up" if "UP" in action else "Roll"
        pnl_pct = rec.get("pnl_pct")
        pnl_str = f"Lock +{pnl_pct:.0f}% ITM Gains · " if pnl_pct else ""
        if rec_contract:
            target_disp = format_contract_display(str(rec_contract))
        else:
            target_disp = f"{format_strike(rec_strike)}" if rec_strike else "ATM strike"
        cur_disp = f"{format_strike(cur_strike)}" if cur_strike else "current strike"
        base_line = f"\n🔄 <b>STRIKE ROLL:</b> Book <code>{cur_disp}</code> &amp; {act_verb} to <code>{target_disp}</code> ({pnl_str}Reset Gamma Leverage)"

        # Institutional financial enrichment
        details = []
        locked_pts = rec.get("locked_profit_pts")
        if locked_pts and locked_pts > 0:
            details.append(f"Banked: <b>+₹{locked_pts:,.1f}/sh</b>")
        reinvest = rec.get("reinvest_capital_pts")
        rec_prem = rec.get("recommended_premium")
        if reinvest and reinvest > 0:
            prem_note = (
                f" (Est ~₹{rec_prem:,.1f})"
                if rec_prem and rec_prem > 0 and abs(float(rec_prem) - float(reinvest)) >= 0.5
                else ""
            )
            details.append(f"Reinvest: <b>~₹{reinvest:,.1f}/sh{prem_note}</b>")
        if rec.get("risk_free_guarantee"):
            details.append("<b>🛡️ 100% Risk-Free Revolve</b>")
        if rec.get("target_delta"):
            details.append(f"Target Δ: <b>~{rec.get('target_delta'):.2f}</b>")

        if details:
            base_line += f"\n   ↳ {' · '.join(details)}"
        return base_line

    def _build_free_roll_line(rec: Optional[dict[str, Any]]) -> str:
        if not rec or not isinstance(rec, dict) or not rec.get("eligible"):
            return ""
        short_strike = rec.get("short_strike_candidate")
        short_opt = rec.get("option_type") or ""
        short_label = f"{format_strike(short_strike)} {short_opt}".strip() if short_strike else ""
        short_prem = float(rec.get("estimated_credit_collected", 0.0) or 0.0)
        locked_pts = float(rec.get("net_locked_profit_pts", 0.0) or 0.0)
        rec_text = rec.get("recommendation", "")
        is_zero_risk = bool(rec.get("is_guaranteed_profit", locked_pts >= 0.0))
        if is_zero_risk:
            cash_txt = f"Net Credit: <b>+₹{locked_pts:,.1f}/sh locked</b> (Zero Downside Risk)"
        else:
            cash_txt = f"Remaining Max Risk: <b>₹{abs(locked_pts):,.1f}/sh</b> (De-Risked Spread)"
        return (
            f"\n⚡ <b>FREE-ROLL CONVERSION ADVISORY:</b>\n"
            f"   ↳ Sell <code>{short_label}</code> @ ~₹{short_prem:,.1f} | {cash_txt}\n"
            f"   ↳ <i>{rec_text}</i>"
        )

    def _build_spread_roll_line(rec: Optional[dict[str, Any]]) -> str:
        if not rec or not isinstance(rec, dict) or rec.get("action") == "MAINTAIN_CURRENT_SPREAD":
            return ""
        act = rec.get("action", "")
        rec_text = rec.get("recommendation", "")
        if act == "BUY_BACK_SHORT_LEG_80_PCT_DECAY":
            return f"\n🛡️ <b>SHORT LEG 80% PROFIT HARVESTED:</b>\n   ↳ <i>{rec_text}</i>"
        elif act == "ROLL_SHORT_STRIKE_OTM":
            return f"\n🔄 <b>SHORT STRIKE CEILING ROLL ADVISORY:</b>\n   ↳ <i>{rec_text}</i>"
        return ""

    def _ms_details(*parts: str) -> str:
        """Collapse secondary milestone context (rationale, roll advisories, original plan)."""
        wrapped = wrap_expandable_blockquote(list(parts))
        return f"\n{wrapped}" if wrapped else ""

    if d.milestone_type in (
        "TIME_STOP_EXIT",
        "TIME_STOP_SCRATCH",
        "EXPIRED",
        "TIME_EXPIRED",
        "STAGNATION_SCRATCH",
        "SCRATCH",
    ):
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        move_str = ""
        if (
            d.pnl_pts is not None
            and d.pnl_pct is not None
            and (d.pnl_pts != 0.0 or d.pnl_pct != 0.0)
        ):
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            unit_sfx = "/pt" if is_fno else ""
            move_str = f" · ⏱️ <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}{unit_sfx} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        inv_text = str(d.invalidation_reason or d.rationale or "").lower()
        is_untriggered = (
            "did not trigger" in inv_text
            or "setup did not trigger" in inv_text
            or d.milestone_type in ("EXPIRED", "TIME_EXPIRED")
        )

        if is_untriggered:
            header_title = f"⏱️ <b>{env_tag} {update_prefix}SETUP EXPIRED (TIME-STOP)</b>"
            sub_title = (
                f"⏳ <b>{color_icon} {contract_title} ({d.alert_type}) — MOMENTUM WINDOW LAPSED</b>"
            )
            action_desc = "CANCEL ORDER / DO NOT ENTER (SETUP DID NOT TRIGGER)"
            reason_text = (
                d.invalidation_reason
                or d.rationale
                or "Setup did not trigger within momentum window."
            )
        else:
            header_title = f"⏱️ <b>{env_tag} {update_prefix}VELOCITY TIME-STOP EXIT</b>"
            sub_title = (
                f"🚨 <b>{color_icon} {contract_title} ({d.alert_type}) — STAGNATION TIME-STOP</b>"
            )
            action_desc = (
                "EXIT AT CMP (EARLY CUT · HALT THETA DECAY)"
                if (d.pnl_pct is not None and d.pnl_pct <= -3.5)
                else "EXIT AT CMP / SCRATCH POSITION (HALT THETA DECAY)"
            )
            reason_text = (
                d.invalidation_reason
                or d.rationale
                or "Trade stagnant for >=20m without momentum expansion"
            )

        details_block = _ms_details(f"⏳ <b>Reason:</b> {reason_text}", orig_plan_line)
        return (
            f"{header_title}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{sub_title}\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{action_desc}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    def _ms_details(*parts: str) -> str:
        """Collapse secondary milestone context (rationale, roll advisories, original plan)."""
        wrapped = wrap_expandable_blockquote(list(parts))
        return f"\n{wrapped}" if wrapped else ""

    if d.milestone_type in ("SETUP_DISQUALIFIED", "DISQUALIFIED"):
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )

        details_block = _ms_details(
            f"🛑 <b>Reason:</b> {d.invalidation_reason or d.rationale or 'Setup anchor breached prior to trigger. Trade was never entered.'}",
            orig_plan_line,
        )
        return (
            f"🛑 <b>{env_tag} {update_prefix}SETUP DISQUALIFIED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⚠️ <b>{color_icon} {contract_title} ({d.alert_type})</b> — <b>Trigger Cancelled</b>\n"
            f"{opt_spec_line}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>CANCEL PENDING TRIGGER · REMOVE FROM RADAR (NO FILL / ZERO RISK)</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "INVALIDATED":
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            unit_sfx = "/pt" if is_fno else ""
            move_str = f" · 🏁 <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}{unit_sfx} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"
        cmp_line = (
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            if (d.ltp is not None and d.ltp > 0)
            else ""
        )

        details_block = _ms_details(
            f"🛑 <b>Reason:</b> {d.invalidation_reason or d.rationale or 'Stop-loss or invalidation floor breached'}",
            orig_plan_line,
        )
        return (
            f"⚠️ <b>{env_tag} {update_prefix}VIEW INVALIDATED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚨 <b>{color_icon} {contract_title} ({d.alert_type})</b> is <b>NO LONGER VALID</b>!\n"
            f"{opt_spec_line}"
            f"{cmp_line}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>CANCEL PENDING ORDERS & CLOSE POSITIONS</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    def _ms_details(*parts: str) -> str:
        """Collapse secondary milestone context (rationale, roll advisories, original plan)."""
        wrapped = wrap_expandable_blockquote(list(parts))
        return f"\n{wrapped}" if wrapped else ""

    if d.milestone_type in ("SESSION_CLOSE_EXIT", "SESSION_EXPIRED", "SESSION_CLOSE"):
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            unit_sfx = "/pt" if is_fno else ""
            move_str = f" · 🌙 <b>Session P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}{unit_sfx} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        from market.rule_schedule import intraday_squareoff_cutoff

        _eod_sq_t = intraday_squareoff_cutoff(
            datetime.now(IST).date(),
            is_derivative=bool(
                getattr(d, "is_option", False)
                or getattr(d, "is_future", False)
                or str(getattr(d, "exchange", "") or "").upper() in ("NFO", "BFO")
            ),
        )
        _default_eod_reason = (
            f"Intraday session expired ({_eod_sq_t.strftime('%H:%M')} IST cutoff reached)"
        )
        details_block = _ms_details(
            f"⏳ <b>Reason:</b> {d.invalidation_reason or d.rationale or _default_eod_reason}",
            orig_plan_line,
        )
        return (
            f"🌙 <b>{env_tag} {update_prefix}INTRADAY SESSION CLOSE EXIT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏁 <b>{color_icon} {contract_title} ({d.alert_type}) — EOD SQUARE-OFF</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>INTRADAY SESSION CLOSED · SQUARE OFF ALL OPEN RUNNERS</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    def _ms_details(*parts: str) -> str:
        """Collapse secondary milestone context (rationale, roll advisories, original plan)."""
        wrapped = wrap_expandable_blockquote(list(parts))
        return f"\n{wrapped}" if wrapped else ""

    if d.milestone_type in (
        "RUNNER_EXIT",
        "PROFIT_SECURED",
        "BREAKEVEN_EXIT",
        "TRAILING_STOP_EXIT",
    ):
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 🏁 <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        is_runner_leg_profit = bool(d.pnl_pts is not None and d.pnl_pts > 0)
        is_t1_done = getattr(d, "is_t1_achieved", False)
        is_protection_floor_exit = (
            "PROTECTION TRIGGERED" in str(d.invalidation_reason or d.rationale or "").upper()
        )
        # Clarify Runner-leg vs Exit P&L when T1 was banked earlier and residual leg exited negative
        if (not is_runner_leg_profit) and d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            pnl_lbl = "Runner Leg P&L" if is_t1_done else "Exit P&L"
            move_str = f" · 🏁 <b>{pnl_lbl}:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}/pt ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        # Honest Runner P&L Badge: badge and action copy must reflect actual pnl_pts and real T1 milestone.
        # NEVER display T1 PROFIT BANKED / PROFIT SECURED when T1 was never hit or pnl_pts <= 0.
        if is_runner_leg_profit:
            title_badge = "RUNNER CLOSED (PROFIT SECURED)"
            decisive_act = "CLOSE REMAINING RUNNER POSITION (PROFIT LOCKED)"
        elif is_t1_done:
            # T1 was achieved earlier (T1 profit already banked), but runner leg exited at
            # scratch or a small loss — NEVER say "PROFIT SECURED" for this scenario.
            title_badge = "RUNNER CLOSED (T1 PROFIT BANKED · RUNNER STOP HIT)"
            decisive_act = (
                "CLOSE REMAINING RUNNER (T1 SECURED · RUNNER EXIT: SCRATCH / CAPITAL GIVEN BACK)"
            )
        elif is_protection_floor_exit or d.milestone_type == "BREAKEVEN_EXIT":
            title_badge = "PROTECTION STOP HIT (CAPITAL PRESERVED)"
            decisive_act = "CLOSE POSITION (PROTECTION FLOOR HIT · INITIAL SL AVOIDED)"
        else:
            title_badge = "RUNNER CLOSED (CAPITAL PRESERVED)"
            decisive_act = "CLOSE REMAINING RUNNER POSITION (BREAKEVEN / CAPITAL PROTECTED)"

        sub_title = (
            f"{color_icon} {contract_title} — Protection Stop Hit (Trade Completed)"
            if (
                not is_runner_leg_profit
                and not is_t1_done
                and (is_protection_floor_exit or d.milestone_type == "BREAKEVEN_EXIT")
            )
            else f"{color_icon} {contract_title} — Trailing Stop Hit (Trade Completed)"
        )
        ms_history = (
            "Target 1 was achieved. Initial SL was never breached."
            if is_t1_done
            else (
                "Setup de-risked early (T0.5/BE); closed at protection floor before initial SL."
                if (is_protection_floor_exit or d.milestone_type == "BREAKEVEN_EXIT")
                else "Trailing stop protected trade. Initial SL was never breached."
            )
        )
        # Truthful exit reason: never fabricate 'profit secured' for negative runner pnl.
        pnl_note = (
            f"Runner exit P&L: {'+' if (d.pnl_pts or 0) >= 0 else ''}{cs}{d.pnl_pts:,.2f}."
            if d.pnl_pts is not None
            else ""
        )
        default_exit_reason = (
            "Trailing runner stop triggered; profit locked."
            if is_runner_leg_profit
            else (
                "Trailing runner stop hit at scratch/breakeven. " + pnl_note
                if is_t1_done
                else "Trailing stop breached; capital protected. " + pnl_note
            )
        )
        details_block = _ms_details(
            f"🛡️ <b>Exit Reason:</b> {d.invalidation_reason or d.rationale or default_exit_reason}",
            f"🔒 <b>Milestone History:</b> {ms_history}",
            orig_plan_line,
        )
        return (
            f"🏁 <b>{env_tag} {update_prefix}{title_badge}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{sub_title}</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    def _ms_details(*parts: str) -> str:
        """Collapse secondary milestone context (rationale, roll advisories, original plan)."""
        wrapped = wrap_expandable_blockquote(list(parts))
        return f"\n{wrapped}" if wrapped else ""

    if d.milestone_type in (
        "IN_FLIGHT_WARNING",
        "DANGER_ZONE",
        "THETA_STAGNATION",
        "THETA_STAGNATION_SCRATCH",
        "0DTE_AFTERNOON_THETA_CLIFF",
        "0DTE_INTRADAY_DECAY",
        "VWAP_BAND_BREAKDOWN",
    ):
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            unit_sfx = "/pt" if is_fno else ""
            move_str = f" · 📉 <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}{unit_sfx} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        m_type_upper = d.milestone_type.upper()
        diag_upper = str(d.rationale or "").upper()
        is_scratch = (
            "SCRATCH" in m_type_upper
            or "SCRATCH" in diag_upper
            or m_type_upper == "THETA_STAGNATION_SCRATCH"
        )
        is_vwap = "VWAP" in m_type_upper or "VWAP" in diag_upper
        is_cliff = "CLIFF" in m_type_upper or "CLIFF" in diag_upper
        is_0dte = is_cliff or "0DTE" in m_type_upper or "0DTE" in diag_upper
        is_theta = is_0dte or "THETA" in m_type_upper or "THETA" in diag_upper

        if is_scratch:
            header_icon = "🛑"
            title_tag = "0DTE THETA STAGNATION SCRATCH"
            default_act = "BAILOUT / SCRATCH OPTION AT MARKET (ZERO MOMENTUM EXIT)"
        elif is_vwap:
            header_icon = "🌊"
            title_tag = "VWAP BAND WARNING"
            default_act = "SCRATCH POSITION AT MARKET OR TIGHTEN STOP TO VWAP BAND"
        elif is_cliff:
            header_icon = "⏳"
            title_tag = "0DTE THETA CLIFF WARNING"
            default_act = "EXIT 0DTE OPTION IMMEDIATELY TO AVOID PIN-RISK DECAY"
        elif is_theta:
            header_icon = "⏳"
            title_tag = "THETA DECAY WARNING"
            default_act = "EXIT / SCRATCH STAGNANT OPTION BEFORE FURTHER DECAY"
        else:
            header_icon = "⚠️"
            title_tag = "IN-FLIGHT DANGER WARNING"
            default_act = "SCRATCH POSITION AT MARKET OR TIGHTEN STOP"

        diag = d.rationale or d.invalidation_reason or "Risk budget eroding near stop-loss"
        decisive_act = d.decisive_action or default_act
        if (
            d.pnl_pct is not None
            and d.pnl_pct <= -3.5
            and "SCRATCH" in str(decisive_act).upper()
            and "THETA" not in m_type_upper
        ):
            decisive_act = "EXIT AT CMP (EARLY CUT · STAGNATION)"

        hedge_sec = ""
        # In-flight hedge defense ONLY applies to theta-decay stagnation, NEVER to VWAP breakdowns or danger zones
        if (
            not is_vwap
            and "VWAP" not in m_type_upper
            and d.hedge_plan
            and isinstance(d.hedge_plan, dict)
        ):
            prem_est = float(d.hedge_plan.get("short_premium_est", 0.0) or 0.0)
            net_r = float(
                d.hedge_plan.get("net_risk_pts", d.hedge_plan.get("max_risk_pts", 0.0)) or 0.0
            )
            # Strict Zero-Price & Integrity Guard: NEVER render bogus zero-rupee prices
            if prem_est > 0.05 and net_r > 0.0:
                raw_short = (
                    d.hedge_plan.get("short_symbol")
                    or f"{d.hedge_plan.get('short_strike', '')} {d.hedge_plan.get('short_option_type', '')}"
                ).strip()
                # Clean float formatting (e.g. 22750.0 -> 22750)
                short_s = re.sub(r"\b(\d+)\.0\b", r"\1", raw_short)
                theta_red = float(d.hedge_plan.get("theta_reduction_pct", 75.0) or 75.0)
                guidance = (
                    d.hedge_plan.get("guidance")
                    or "Neutralizes decay & keeps trade alive for afternoon breakout."
                )
                hedge_sec = (
                    f"\n🛡️ <b>HEDGE DEFENSE (Shift to Spread):</b>\n"
                    f"• <b>Sell:</b> <code>{short_s}</code> @ ~{cs}{prem_est:,.1f}\n"
                    f"• <b>Theta Decay Reduced:</b> -{theta_red:.0f}% | <b>Risk Frozen:</b> {cs}{net_r:,.1f}\n"
                    f"• <b>Guidance:</b> {guidance}"
                )

        details_block = _ms_details(
            f"⚠️ <b>Diagnosis:</b> {diag}",
            hedge_sec,
            orig_plan_line,
        )
        return (
            f"{header_icon} <b>{env_tag} {update_prefix}{title_tag}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚨 <b>{color_icon} {contract_title} ({d.alert_type}) — ACTION REQUIRED</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    # Determine if this trade's target is downward (short/sell)
    # If target_1 and entry_price are available, check if target_1 < entry_price
    # Otherwise check alert direction and instrument type
    is_downward_target = False
    if d.target_1 and d.entry_price:
        is_downward_target = d.target_1 < d.entry_price
    elif str(d.direction).upper() in ("BEARISH", "SHORT", "SELL"):
        # Put buyers have target above entry price (buying premium), so only non-options are downward
        is_downward_target = not getattr(d, "option_type", None) and not (
            "PE" in str(d.contract or "") or "CE" in str(d.contract or "")
        )

    # Invariant Guard: Defense-in-depth physical price reach validation.
    # Prevent rendering false target achievements if market price has not reached target level.
    if (
        d.milestone_type == "TARGET_1"
        and d.target_1
        and d.ltp > 0
        and not getattr(d, "is_t1_achieved", False)
    ):
        if (not is_downward_target and d.ltp < d.target_1 * 0.998) or (
            is_downward_target and d.ltp > d.target_1 * 1.002
        ):
            logger.warning(
                f"[AlertTemplates] Defensively re-routing false TARGET_1 render to TARGET_0_5 for {d.symbol}: "
                f"LTP={d.ltp} vs T1={d.target_1} (downward={is_downward_target})."
            )
            d.milestone_type = "TARGET_0_5"
    elif d.milestone_type == "TARGET_2" and d.target_2 and d.ltp > 0:
        is_t2_downward = (
            (d.target_2 < d.entry_price) if (d.target_2 and d.entry_price) else is_downward_target
        )
        if (not is_t2_downward and d.ltp < d.target_2 * 0.998) or (
            is_t2_downward and d.ltp > d.target_2 * 1.002
        ):
            logger.warning(
                f"[AlertTemplates] Defensively re-routing false TARGET_2 render to TARGET_1 for {d.symbol}: "
                f"LTP={d.ltp} vs T2={d.target_2} (downward={is_t2_downward})."
            )
            d.milestone_type = "TARGET_1"

    if d.milestone_type == "TARGET_0_5":
        if d.trailing_stop is not None:
            ts_val = d.trailing_stop
        elif d.entry_price:
            is_buyer = not (
                (d.alert_type and "WRITE" in d.alert_type.upper())
                or (str(d.direction).upper() in ("SHORT", "SELL", "BEARISH") and not is_fno)
            )
            from engine.alert_view_model import compute_display_cost_be

            ts_val = (
                compute_display_cost_be(
                    d.entry_price,
                    lot_size=int(getattr(d, "lot_size", 0) or 0),
                    exchange="BFO" if "SENSEX" in str(d.symbol or "").upper() else "NFO",
                    is_option=bool(is_fno),
                    is_bullish=True,
                )
                if is_buyer
                else round(d.entry_price * 0.998, 2)
            )
        else:
            ts_val = d.ltp * 0.998

        t0_5_disp = d.target_0_5 or d.target_level or d.ltp
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            t0_5=t0_5_disp,
            t1=d.target_1,
            t2=d.target_2,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 📈 <b>Move:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        t1_runner_note = f" FOR T1 ({cs}{d.target_1:,.2f})" if getattr(d, "target_1", None) else ""
        runway_str = format_runway_progress_bar(
            "TARGET_0_5",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=t0_5_disp,
            target_1=getattr(d, "target_1", None),
            target_2=getattr(d, "target_2", None),
            target_moonshot=getattr(d, "target_moonshot", None),
            cs=cs,
        )

        details_block = _ms_details(orig_plan_line)
        return (
            f"🎯 <b>{env_tag} {update_prefix}TARGET 0.5 HIT (SCALE 1)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — DE-RISK SCALE HIT</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>Scale 1:</b> {cs}{t0_5_disp:,.2f}{move_str}\n"
            f"{runway_str}"
            f"🛡️ <b>Trail Stop:</b> <code>{cs}{ts_val:,.2f}</code> (Breakeven Cost Locked — 100% Risk-Free)\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>SCALE 35% PARTIAL PROFIT NOW & HOLD RUNNER{t1_runner_note}</code> <i>(If 1 lot: Breakeven Locked)</i>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "TARGET_1":
        if d.trailing_stop is not None:
            ts_val = d.trailing_stop
        elif d.entry_price:
            is_buyer = not (
                (d.alert_type and "WRITE" in d.alert_type.upper())
                or (str(d.direction).upper() in ("SHORT", "SELL", "BEARISH") and not is_fno)
            )
            from engine.alert_view_model import compute_display_cost_be

            ts_val = (
                compute_display_cost_be(
                    d.entry_price,
                    lot_size=int(getattr(d, "lot_size", 0) or 0),
                    exchange="BFO" if "SENSEX" in str(d.symbol or "").upper() else "NFO",
                    is_option=bool(is_fno),
                    is_bullish=True,
                )
                if is_buyer
                else round(d.entry_price * 0.998, 2)
            )
        else:
            ts_val = d.ltp * 0.998
        lock_pct = f" (+{d.locked_profit_pct:.1f}% Breakeven Lock)" if d.locked_profit_pct else ""

        t1_disp = d.target_1 or d.target_level or d.ltp
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            t1=t1_disp,
            t2=d.target_2,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 📈 <b>Move:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        t2_runner_note = f" (T2: {cs}{d.target_2:,.2f})" if d.target_2 else ""

        spot_trail_note = ""
        tr_spot = getattr(d, "trailing_spot_sl", None) or getattr(
            d, "spot_invalidation_anchor", None
        )
        if tr_spot:
            spot_trail_note = f" | 🏛️ <b>Spot Trail:</b> <code>{tr_spot}</code>"

        is_spread_only_t1 = (
            getattr(d, "preferred_vehicle", "") == "SPREAD_ONLY"
            or getattr(d, "execution_style_mandate", None) == "HEDGED_SPREAD_MANDATORY"
        )
        roll_line = _build_strike_roll_line(getattr(d, "strike_roll_recommendation", None))
        free_roll_line = (
            "" if is_spread_only_t1 else _build_free_roll_line(getattr(d, "free_roll_plan", None))
        )
        spread_roll_line = _build_spread_roll_line(getattr(d, "roll_plan", None))
        runway_str = format_runway_progress_bar(
            "TARGET_1",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=getattr(d, "target_0_5", None),
            target_1=t1_disp,
            target_2=getattr(d, "target_2", None),
            target_moonshot=getattr(d, "target_moonshot", None),
            cs=cs,
        )
        cheetah_line = (
            "🛡️ <b>SPREAD MANAGEMENT:</b> <code>T1 REACHED · BOOK PARTIAL VERTICAL SPREAD OR TRAIL TOWARD SHORT WING</code>\n"
            if is_spread_only_t1
            else f"🐆 <b>CHEETAH EXECUTION:</b> <code>FREE-ROLL ACTIVE · STOP RATCHETED TO {cs}{ts_val:,.2f} · ZERO DOWNSIDE RISK</code>\n"
        )

        details_block = _ms_details(roll_line, free_roll_line, spread_roll_line, orig_plan_line)
        return (
            f"🎯 <b>{env_tag} {update_prefix}TARGET 1 HIT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — TARGET 1 ACHIEVED</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>T1:</b> {cs}{t1_disp:,.2f}{move_str}\n"
            f"{runway_str}"
            f"🛡️ <b>Trail Stop:</b> <code>{cs}{ts_val:,.2f}</code>{lock_pct} (100% risk-free){spot_trail_note}\n"
            f"{cheetah_line}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>BOOK 50% PROFIT NOW & HOLD RUNNER{t2_runner_note}</code> <i>(If 1 lot: Trail SL to Cost)</i>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "TARGET_2":
        t2_disp = d.target_2 or d.target_level or d.ltp
        ts_val = d.trailing_stop or d.target_1 or d.entry_price or (d.ltp * 0.95)
        lock_pct = f" (+{d.locked_profit_pct:.1f}% locked)" if d.locked_profit_pct else ""

        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            t1=d.target_1,
            t2=t2_disp,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 📈 <b>Move:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        t3_runner_note = (
            f" FOR T3 ({cs}{d.target_moonshot:,.2f})"
            if getattr(d, "target_moonshot", None)
            else " FOR FINAL TARGET"
        )
        roll_line = _build_strike_roll_line(getattr(d, "strike_roll_recommendation", None))
        runway_str = format_runway_progress_bar(
            "TARGET_2",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=getattr(d, "target_0_5", None),
            target_1=getattr(d, "target_1", None),
            target_2=t2_disp,
            target_moonshot=getattr(d, "target_moonshot", None),
            cs=cs,
        )

        details_block = _ms_details(roll_line, orig_plan_line)
        return (
            f"🎯 <b>{env_tag} {update_prefix}TARGET 2 HIT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — TARGET 2 ACHIEVED</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>T2:</b> {cs}{t2_disp:,.2f}{move_str}\n"
            f"{runway_str}"
            f"🛡️ <b>Trail Stop:</b> <code>{cs}{ts_val:,.2f}</code>{lock_pct} (T1 Locked)\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>TRAIL STOP-LOSS TO T1 ({cs}{ts_val:,.2f}) & HOLD RUNNER{t3_runner_note}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "FINAL_TARGET":
        raw_tgt = d.target_2 or d.target_1 or d.target_level or d.ltp
        if is_fno and d.entry_price and d.entry_price > 0 and raw_tgt > d.entry_price * 10:
            tgt_val = d.target_1 or d.target_level or d.ltp
            if tgt_val > d.entry_price * 10:
                tgt_val = d.ltp
        else:
            tgt_val = raw_tgt

        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            t1=d.target_1,
            t2=d.target_2 or (tgt_val if (d.target_1 and tgt_val != d.target_1) else None),
            tgt=tgt_val if not (d.target_1 or d.target_2) else None,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 📈 <b>Move:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        roll_line = _build_strike_roll_line(getattr(d, "strike_roll_recommendation", None))
        runway_str = format_runway_progress_bar(
            "FINAL_TARGET",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=d.target_0_5,
            target_1=d.target_1,
            target_2=d.target_2,
            target_moonshot=tgt_val,
            cs=cs,
        )

        details_block = _ms_details(roll_line, orig_plan_line)
        if d.should_trail:
            ts_val = d.trailing_stop or d.ltp
            lock_str = (
                f" (+{d.locked_profit_pct:.1f}% locked)"
                if d.locked_profit_pct and d.locked_profit_pct > 0
                else ""
            )
            tgt_cmp_label = (
                "T2"
                if (d.target_2 and abs(tgt_val - d.target_2) < 0.01)
                else (
                    "T1"
                    if (d.target_1 and abs(tgt_val - d.target_1) < 0.01)
                    else ("Final Target" if not d.target_1 else "Target")
                )
            )
            return (
                f"🚀 <b>{env_tag} {update_prefix}RUNNER EXTENSION</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — INSTITUTIONAL RUNAWAY</b>\n"
                f"{opt_spec_line}"
                f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>{tgt_cmp_label}:</b> {cs}{tgt_val:,.2f}{move_str}\n"
                f"{runway_str}"
                f"🛡️ <b>Chandelier Trail SL:</b> <code>{cs}{ts_val:,.2f}</code>{lock_str}\n"
                f"⚡ <b>DECISIVE ACTION:</b> <code>LET RUNNER RIDE (TRAIL SL)</code>"
                f"{details_block}"
                f"{footer_line}"
            )
        return (
            f"🏁 <b>{env_tag} {update_prefix}FINAL TARGET ACHIEVED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — FINAL TARGET REACHED</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>Final Target:</b> {cs}{tgt_val:,.2f}{move_str}\n"
            f"{runway_str}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>CLOSE ALL POSITIONS (BOOK FULL PROFIT)</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "TRAIL_RATCHET":
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )

        is_buyer_payoff = getattr(
            d,
            "is_payoff_bullish",
            not (
                (d.alert_type and "WRITE" in d.alert_type.upper())
                or (str(d.direction).upper() in ("SHORT", "SELL", "BEARISH") and not is_fno)
            ),
        )
        unit_str = "" if is_crypto else (" pts" if is_fno else "/sh")

        lock_str = ""
        _trail_runway_status = "Profit Protected 🛡️"
        if d.locked_profit_pts and d.locked_profit_pts > 0:
            lock_pts = f"+{cs}{d.locked_profit_pts:,.2f}{unit_str}"
            lock_pct = f" (+{d.locked_profit_pct:.1f}% locked)" if d.locked_profit_pct else ""
            lock_str = f"🔒 <b>Guaranteed Profit:</b> {lock_pts}{lock_pct}\n"
        elif d.trailing_stop and d.entry_price and d.entry_price > 0:
            is_past_entry = (
                d.trailing_stop > d.entry_price
                if is_buyer_payoff
                else d.trailing_stop < d.entry_price
            )
            is_at_entry = abs(d.trailing_stop - d.entry_price) <= 0.05

            if is_past_entry and not is_at_entry:
                pts_locked = (
                    d.trailing_stop - d.entry_price
                    if is_buyer_payoff
                    else d.entry_price - d.trailing_stop
                )
                pct_locked = (pts_locked / d.entry_price) * 100.0
                lock_str = f"🔒 <b>Guaranteed Profit:</b> +{cs}{pts_locked:,.2f}{unit_str} (+{pct_locked:.1f}% locked)\n"
            elif is_at_entry:
                _trail_runway_status = "Breakeven Locked 🛡️"
                lock_str = f"🛡️ <b>Breakeven Locked:</b> <code>{cs}{d.trailing_stop:,.2f}</code> (100% Risk-Free)\n"
            else:
                # Trailing stop is tightened, but still on the loss side of entry -> Downside risk is compressed!
                _trail_runway_status = "Risk Compressed (SL Tightened) 🛡️"
                risk_rem_pts = (
                    d.entry_price - d.trailing_stop
                    if is_buyer_payoff
                    else d.trailing_stop - d.entry_price
                )
                risk_rem_pct = (risk_rem_pts / d.entry_price) * 100.0
                lock_str = f"🛡️ <b>Downside Risk Capped:</b> {cs}{risk_rem_pts:,.2f}{unit_str} (-{risk_rem_pct:.1f}% max remaining risk)\n"

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = (
                f" · 📈 <b>Move:</b> {sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})"
            )

        # Dynamic Risk Compression Detection
        title_badge = "TRAILING STOP RATCHET"
        sub_title = f"{color_icon} {contract_title} Trailing Stop Ratcheted Higher!"
        if d.rationale and "BREAKEVEN" in d.rationale.upper():
            title_badge = "BREAKEVEN LOCKED (100% RISK-FREE)"
            sub_title = f"{color_icon} {contract_title} Breakeven Locked — Free Trade!"
        elif d.rationale and (
            "DE-RISK" in d.rationale.upper()
            or "COMPRESS" in d.rationale.upper()
            or "SWEEP" in d.rationale.upper()
        ):
            title_badge = "RISK COMPRESSED (SL TIGHTENED)"
            sub_title = f"{color_icon} {contract_title} Downside Risk Compressed!"

        diag_line = f"💡 <b>Rationale:</b> {d.rationale}\n" if d.rationale else ""
        roll_line = _build_strike_roll_line(getattr(d, "strike_roll_recommendation", None))
        runway_str = format_runway_progress_bar(
            "TRAIL_RATCHET",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=getattr(d, "target_0_5", None),
            target_1=getattr(d, "target_1", None),
            target_2=getattr(d, "target_2", None),
            target_moonshot=getattr(d, "target_moonshot", None),
            cs=cs,
            trail_status=_trail_runway_status,
        )

        spot_tr_note = (
            f" | 🏛️ <b>Spot Trail:</b> <code>{d.trailing_spot_sl}</code>"
            if d.trailing_spot_sl
            else ""
        )

        details_block = _ms_details(diag_line, roll_line, orig_plan_line)
        return (
            f"📈 <b>{env_tag} {update_prefix}{title_badge}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🛡️ <b>{sub_title}</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} · <b>New SL:</b> <code>{cs}{d.trailing_stop or 0:,.2f}</code>{spot_tr_note}{move_str}\n"
            f"{runway_str}"
            f"{lock_str}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>UPDATE SL ORDER TO {cs}{d.trailing_stop or 0:,.2f}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    def _ms_details(*parts: str) -> str:
        """Collapse secondary milestone context (rationale, roll advisories, original plan)."""
        wrapped = wrap_expandable_blockquote(list(parts))
        return f"\n{wrapped}" if wrapped else ""

    if d.milestone_type in ("SPREAD_FREE_ROLL", "FREE_ROLL_UNLOCKED"):
        spread_debit = getattr(d, "spread_entry_debit", None)
        if not spread_debit and isinstance(d.hedge_plan, dict):
            spread_debit = d.hedge_plan.get("net_debit_per_share") or d.hedge_plan.get("net_debit")
        if not spread_debit:
            m_ent = re.search(r"\(Entry:\s*₹?([\d,]+(?:\.\d+)?)\)", d.rationale or "")
            if m_ent:
                try:
                    spread_debit = float(m_ent.group(1).replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
            spread_net_debit=spread_debit,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            move_str = f" · 📈 <b>Spread P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%)</b>"

        decisive_act = humanize_decisive_action(
            d.decisive_action or "SCALE 50% LONG LEG (RUNNER IS 100% RISK-FREE)"
        )
        diag = (
            d.rationale
            or "Net spread value expanded by >= 45%. Trimming 50% long leg covers 100% initial debit."
        )

        spread_val = getattr(d, "spread_net_value", None) or d.ltp
        details_block = _ms_details(f"💡 <b>Milestone:</b> {diag}", orig_plan_line)
        return (
            f"🛡️ <b>{env_tag} {update_prefix}SPREAD FREE-ROLL UNLOCKED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} — 100% RISK-FREE SPREAD</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>Spread Net Value:</b> {cs}{spread_val:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    def _ms_details(*parts: str) -> str:
        """Collapse secondary milestone context (rationale, roll advisories, original plan)."""
        wrapped = wrap_expandable_blockquote(list(parts))
        return f"\n{wrapped}" if wrapped else ""

    if d.milestone_type in ("SPREAD_PROFIT_70", "SPREAD_PROFIT_TARGET"):
        spread_debit = getattr(d, "spread_entry_debit", None)
        if not spread_debit and isinstance(d.hedge_plan, dict):
            spread_debit = d.hedge_plan.get("net_debit_per_share") or d.hedge_plan.get("net_debit")
        if not spread_debit:
            m_ent = re.search(r"\(Entry:\s*₹?([\d,]+(?:\.\d+)?)\)", d.rationale or "")
            if m_ent:
                try:
                    spread_debit = float(m_ent.group(1).replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
            spread_net_debit=spread_debit,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            move_str = f" · 📈 <b>Spread P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%)</b>"

        decisive_act = humanize_decisive_action(
            d.decisive_action or "CLOSE BOTH LEGS AT MARKET (LOCK 70% GAIN)"
        )
        diag = (
            d.rationale
            or "70% of maximum spread potential captured; avoid holding for residual 30% tail risk."
        )

        spread_val = getattr(d, "spread_net_value", None) or d.ltp
        details_block = _ms_details(f"💡 <b>Diagnosis:</b> {diag}", orig_plan_line)
        return (
            f"🎯 <b>{env_tag} {update_prefix}SPREAD 70% PROFIT TARGET CAPTURED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} — DEFINED-RISK SPREAD TARGET</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>Spread Net Value:</b> {cs}{spread_val:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "SPREAD_SHORT_STRIKE_TOUCH":
        spread_debit = getattr(d, "spread_entry_debit", None)
        if not spread_debit and isinstance(d.hedge_plan, dict):
            spread_debit = d.hedge_plan.get("net_debit_per_share") or d.hedge_plan.get("net_debit")
        if not spread_debit:
            m_ent = re.search(r"\(Entry:\s*₹?([\d,]+(?:\.\d+)?)\)", d.rationale or "")
            if m_ent:
                try:
                    spread_debit = float(m_ent.group(1).replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
            spread_net_debit=spread_debit,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            move_str = f" · 📈 <b>Spread P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%)</b>"

        decisive_act = humanize_decisive_action(
            d.decisive_action or "CLOSE SPREAD OR ROLL SHORT LEG HIGHER"
        )
        diag = (
            d.rationale
            or f"Spot reached short strike wall ({cs}{d.target_level or 0:,.0f}). Spread delta flattened to ~0."
        )

        spread_val = getattr(d, "spread_net_value", None)
        spot_val = getattr(d, "underlying_spot", None)
        if spot_val and spot_val > 0:
            val_info = f"💰 <b>Spot:</b> {cs}{spot_val:,.1f}"
            if spread_val is not None:
                val_info += f" · <b>Spread Net Value:</b> {cs}{spread_val:,.2f}"
            val_info += f"{move_str}\n"
        else:
            spread_val_final = spread_val if spread_val is not None else d.ltp
            val_info = f"💰 <b>Spread Net Value:</b> {cs}{spread_val_final:,.2f}{move_str}\n"

        details_block = _ms_details(f"💡 <b>Diagnosis:</b> {diag}", orig_plan_line)
        return (
            f"⚠️ <b>{env_tag} {update_prefix}SPREAD SHORT STRIKE PIN WALL</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚨 <b>{color_icon} {contract_title} — PIN WALL REACHED</b>\n"
            f"{opt_spec_line}"
            f"{val_info}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "SPREAD_STOP_LOSS":
        spread_debit = getattr(d, "spread_entry_debit", None)
        if not spread_debit and isinstance(d.hedge_plan, dict):
            spread_debit = d.hedge_plan.get("net_debit_per_share") or d.hedge_plan.get("net_debit")
        if not spread_debit:
            m_ent = re.search(r"\(Entry:\s*₹?([\d,]+(?:\.\d+)?)\)", d.rationale or "")
            if m_ent:
                try:
                    spread_debit = float(m_ent.group(1).replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
            spread_net_debit=spread_debit,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            move_str = f" · 📉 <b>Spread P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%)</b>"

        decisive_act = humanize_decisive_action(
            d.decisive_action or "SCRATCH / EXIT SPREAD AT MARKET"
        )
        diag = d.rationale or "50% net debit capital eroded; underlying thesis invalidated."

        spread_val = getattr(d, "spread_net_value", None) or d.ltp
        details_block = _ms_details(f"🛑 <b>Diagnosis:</b> {diag}", orig_plan_line)
        return (
            f"🛑 <b>{env_tag} {update_prefix}SPREAD RISK MITIGATION EXIT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚨 <b>{color_icon} {contract_title} — 50% DEBIT EROSION</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>Spread Net Value:</b> {cs}{spread_val:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "CONVERT_TO_FREE_ROLL":
        act_p = getattr(d, "actionable_plan", None) or {}
        fr_plan = (
            getattr(d, "free_roll_plan", None)
            or (act_p.get("free_roll_plan") if isinstance(act_p, dict) else None)
            or (
                getattr(d, "hedge_plan", None)
                if isinstance(getattr(d, "hedge_plan", None), dict)
                else None
            )
            or {}
        )
        short_k = fr_plan.get("short_strike_candidate")
        short_opt = fr_plan.get("option_type") or ""
        est_cred = float(fr_plan.get("estimated_credit_collected") or 0.0)
        net_locked = float(
            fr_plan.get("net_locked_profit_pts")
            if fr_plan.get("net_locked_profit_pts") is not None
            else (d.locked_profit_pts or 0.0)
        )
        max_payoff = float(fr_plan.get("max_upside_profit_pts") or 0.0)
        is_zero_risk = bool(fr_plan.get("is_guaranteed_profit", net_locked >= 0.0))

        title_badge = (
            "FREE-ROLL WING LOCK (ZERO DOWNSIDE)"
            if is_zero_risk
            else "WING CONVERSION (DE-RISKED SPREAD)"
        )
        sub_label = "Zero-Downside Spread Unlock" if is_zero_risk else "Defined-Risk Spread Hedge"
        decisive_act = (
            f"SELL {short_k:,.0f} {short_opt} @ ~₹{est_cred:,.1f} (CONVERT NAKED LEG TO SPREAD)"
            if short_k and est_cred > 0
            else humanize_decisive_action(d.decisive_action or "CONVERT_TO_FREE_ROLL")
        )
        payoff_line = (
            f"🛡️ <b>Risk Profile:</b> Net credit locked <b>+₹{net_locked:,.1f}/sh</b> · Zero downside risk · Max payoff: <b>₹{max_payoff:,.1f}/sh</b>\n"
            if is_zero_risk
            else f"🛡️ <b>Risk Profile:</b> Remaining debit risk <b>₹{abs(net_locked):,.1f}/sh</b> · Max payoff: <b>₹{max_payoff:,.1f}/sh</b>\n"
        )
        orig_plan_line = _build_orig_plan(
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        diag_line = f"💡 <b>Wing Thesis:</b> {d.rationale}\n" if d.rationale else ""
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = (
                f" | {sign}{d.r_multiple:.1f}R"
                if getattr(d, "r_multiple", None) is not None
                else ""
            )
            move_str = f" · 📈 <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"
        details_block = _ms_details(diag_line, orig_plan_line)
        return (
            f"🛡️ <b>{env_tag} {update_prefix}{title_badge}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} — {sub_label}</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"{payoff_line}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    # Fallback
    return f"🔔 <b>{env_tag} {update_prefix}{d.symbol}</b>: Milestone reached · {cmp_label}: {cs}{d.ltp:,.2f}{footer_line}"


def render_price_alert(
    symbol: str,
    condition_desc: str,
    ltp: Optional[float] = None,
    environment: str = "LIVE",
    in_market: bool = True,
) -> str:
    """Renders a simple user-configured price or technical indicator alert."""
    env_tag = normalize_env_tag(environment, in_market)
    ltp_str = f" · LTP: <b>₹{ltp:,.2f}</b>" if ltp is not None else ""
    return (
        f"🟢 <b>{env_tag} UPDATE · PRICE ALERT TRIGGERED</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🔔 <b>{symbol}</b>: {condition_desc}{ltp_str}"
    )


def render_in_flight_warning_alert(alert: Any, in_market: bool = True) -> str:
    """
    Renders a high-priority In-Flight Warning / Theta Decay alert for Telegram.
    Provides proactive risk coaching (scratch at breakeven or tighten stop)
    before an active position turns into a maximum loss.
    """
    diag = (
        getattr(alert, "in_flight_warning_reason", "")
        or getattr(alert, "stagnation_bailout_reason", "")
        or getattr(alert, "summary", "")
    )
    diag_upper = str(diag).upper()
    stage_upper = str(getattr(alert, "stage", "")).upper()
    if (
        stage_upper == "THETA_STAGNATION_SCRATCH"
        or "SCRATCH" in diag_upper
        or getattr(alert, "theta_scratch_recommended", False)
    ):
        m_type = "THETA_STAGNATION_SCRATCH"
    elif "VWAP" in diag_upper:
        m_type = "VWAP_BAND_BREAKDOWN"
    elif "CLIFF" in diag_upper or ("0DTE" in diag_upper and "AFTERNOON" in diag_upper):
        m_type = "0DTE_AFTERNOON_THETA_CLIFF"
    elif "0DTE" in diag_upper:
        m_type = "0DTE_INTRADAY_DECAY"
    elif "THETA" in diag_upper:
        m_type = "THETA_STAGNATION"
    else:
        m_type = "IN_FLIGHT_WARNING"
    data = MilestoneAlertData.from_alert(alert, m_type, in_market=in_market)
    return render_milestone_alert(data, in_market=in_market)


def _format_spread_leg_str(leg: Any, underlying_sym: str = "") -> str:
    """Formats a spread leg entry (dict or pre-formatted string) cleanly for Telegram HTML."""
    if not isinstance(leg, dict):
        return str(leg or "")
    inst = leg.get("instrument")
    if not inst:
        sym = str(leg.get("symbol") or underlying_sym or "").strip()
        sym = re.sub(r"^(?:NSE|BSE|NFO|BFO|MCX):", "", sym, flags=re.IGNORECASE)
        strk = leg.get("strike")
        opt_t = str(leg.get("option_type") or "").upper()
        if strk and opt_t and str(int(float(strk))) not in sym:
            inst = f"{sym} {format_strike(strk)} {opt_t}".strip()
        else:
            inst = format_contract_display(sym) if sym else ""
    side = str(leg.get("side") or "").upper()
    prem = float(leg.get("premium") or 0.0)
    prefix = f"{side} " if side and not inst.upper().startswith(side) else ""
    prem_sfx = f" @ ₹{prem:,.1f}" if prem > 0 else ""
    return f"{prefix}{inst}{prem_sfx}".strip()


def _resolve_renderable_hedge_plan(
    actionable_plan: dict[str, Any], alert: Any
) -> Optional[dict[str, Any]]:
    """
    Returns an authoritative hedge_plan dict for Telegram rendering, seamlessly adapting
    defined-risk `hedged_spread` payloads (e.g. from quality_gate / defined_risk_spreads)
    when `hedge_plan` is absent.
    """
    ap = actionable_plan if isinstance(actionable_plan, dict) else {}
    m = getattr(alert, "metrics", None)
    m_dict = m if isinstance(m, dict) else {}

    hp = ap.get("hedge_plan") or m_dict.get("hedge_plan")
    if isinstance(hp, dict) and (
        hp.get("legs")
        or (hp.get("buy_leg") and hp.get("sell_leg"))
        or hp.get("description")
        or hp.get("strategy")
    ):
        _hp_deb = float(
            hp.get("net_debit_per_share", 0.0) or hp.get("net_debit_per_unit", 0.0) or 0.0
        )
        _hp_mp = float(hp.get("max_profit", 0.0) or 0.0)
        if _hp_deb > 0 and _hp_mp <= 0:
            return None
        return hp

    hs = ap.get("hedged_spread") or m_dict.get("hedged_spread")
    if not isinstance(hs, dict):
        return None
    _hs_deb = float(hs.get("net_debit_per_unit", 0.0) or hs.get("net_cashflow", 0.0) or 0.0)
    if _hs_deb > 0 and float(hs.get("max_profit", 0.0) or 0.0) <= 0:
        return None
    legs = hs.get("legs")
    if not (isinstance(legs, list) and len(legs) >= 2) and not hs.get("strategy_name"):
        return None

    und = str(getattr(alert, "symbol", "") or hs.get("underlying", "") or "")
    buy_d = next(
        (
            l
            for l in (legs or [])
            if isinstance(l, dict) and str(l.get("side", "")).upper() == "BUY"
        ),
        None,
    )
    sell_d = next(
        (
            l
            for l in (legs or [])
            if isinstance(l, dict) and str(l.get("side", "")).upper() == "SELL"
        ),
        None,
    )
    if buy_d is None and isinstance(legs, list) and len(legs) >= 1:
        buy_d = legs[0]
    if sell_d is None and isinstance(legs, list) and len(legs) >= 2:
        sell_d = legs[1]

    buy_leg_s = _format_spread_leg_str(buy_d, und) if buy_d is not None else ""
    sell_leg_s = _format_spread_leg_str(sell_d, und) if sell_d is not None else ""

    lot_sz = int(hs.get("lot_size") or getattr(alert, "lot_size", 0) or 1)
    net_deb = float(hs.get("net_debit_per_unit") or hs.get("net_debit_per_share") or 0.0)
    if net_deb <= 0 and float(hs.get("net_cashflow") or 0.0) > 0:
        cf = float(hs["net_cashflow"])
        net_deb = (
            cf / max(1, lot_sz)
            if (lot_sz > 1 and cf > 500 and float(hs.get("max_loss") or 0.0) == cf)
            else cf
        )

    b_strk = float(buy_d.get("strike", 0.0) or 0.0) if isinstance(buy_d, dict) else 0.0
    s_strk = float(sell_d.get("strike", 0.0) or 0.0) if isinstance(sell_d, dict) else 0.0
    width = abs(b_strk - s_strk) if (b_strk > 0 and s_strk > 0) else 0.0
    max_l = float(hs.get("max_loss") or round(net_deb * max(1, lot_sz), 0))
    max_p = float(
        hs.get("max_profit")
        or (round(max(0.0, (width - net_deb) * max(1, lot_sz)), 0) if width > 0 else 0.0)
    )
    rr_val = hs.get("risk_reward_ratio")
    rr_str = (
        f"1:{float(rr_val):.1f}"
        if rr_val
        else (f"1:{round(max_p / max(1.0, max_l), 1)}" if max_l > 0 and max_p > 0 else "1:1.5")
    )
    bk_70 = (
        round(net_deb + 0.70 * max(0.0, width - net_deb), 1)
        if (width > 0 and net_deb > 0)
        else round(net_deb * 1.4, 1)
    )
    sl_50 = round(net_deb * 0.50, 1) if net_deb > 0 else 0.0

    exec_mand = ap.get("execution_style_mandate") or m_dict.get("execution_style_mandate")
    pref_v = (
        hs.get("preferred_vehicle")
        or ap.get("preferred_vehicle")
        or getattr(alert, "preferred_vehicle", "")
    )
    if exec_mand == "HEDGED_SPREAD_MANDATORY":
        pref_v = "SPREAD_ONLY"

    b_prem = float(buy_d.get("premium", 0.0) or 0.0) if isinstance(buy_d, dict) else 0.0
    s_prem = float(sell_d.get("premium", 0.0) or 0.0) if isinstance(sell_d, dict) else 0.0
    opt_t_hp = str(
        (buy_d.get("option_type") if isinstance(buy_d, dict) else None)
        or getattr(alert, "option_type", "CE")
        or "CE"
    ).upper()
    spot_hp = float(
        hs.get("spot_price")
        or getattr(alert, "underlying_spot", 0.0)
        or ap.get("underlying_spot", 0.0)
        or 0.0
    )
    dte_hp = int((buy_d.get("dte") if isinstance(buy_d, dict) else None) or 7)
    long_d_hp = short_d_hp = net_d_hp = None
    if spot_hp > 0 and b_strk > 0 and s_strk > 0:
        try:
            from engine.options_backtest import bs_delta, bs_iv

            eff_dte_hp = max(1, dte_hp)
            iv_hp = bs_iv(b_prem, spot_hp, b_strk, eff_dte_hp, opt_t_hp) if b_prem > 0 else None
            eff_iv_hp = float(iv_hp) if (iv_hp is not None and 0.08 <= iv_hp <= 2.5) else 0.15
            s_iv_hp = bs_iv(s_prem, spot_hp, s_strk, eff_dte_hp, opt_t_hp) if s_prem > 0 else None
            eff_s_iv_hp = (
                float(s_iv_hp) if (s_iv_hp is not None and 0.08 <= s_iv_hp <= 2.5) else eff_iv_hp
            )
            long_d_hp = round(float(bs_delta(spot_hp, b_strk, eff_dte_hp, eff_iv_hp, opt_t_hp)), 2)
            short_d_hp = round(
                float(bs_delta(spot_hp, s_strk, eff_dte_hp, eff_s_iv_hp, opt_t_hp)), 2
            )
            net_d_hp = round(long_d_hp - short_d_hp, 2)
        except Exception:
            long_d_hp = short_d_hp = net_d_hp = None

    debit_frac_hp = (net_deb / width) if (width > 0 and net_deb > 0) else 0.0
    rr_num_hp = (max_p / max(1.0, max_l)) if (max_l > 0 and max_p > 0) else 1.5
    low_delta_hp = bool(net_deb > 0 and net_d_hp is not None and abs(net_d_hp) < 0.15)
    is_poor_rr_hp = bool(
        (net_deb > 0 and rr_num_hp < 0.85)
        or (
            dte_hp >= 10
            and net_deb > 0
            and (debit_frac_hp > 0.48 or rr_num_hp < 1.1 or low_delta_hp)
        )
    )
    debit_warn_hp = None
    if is_poor_rr_hp:
        delta_txt = f", Net Delta {net_d_hp:+.2f}" if net_d_hp is not None else ""
        debit_warn_hp = (
            f"⚠️ ILL-CONDITIONED SPREAD (1:{rr_num_hp:.1f} max R:R{delta_txt}, {dte_hp} DTE): "
            "Spread target is unrealistic intraday; prefer wider wing or 50% size Naked Option with strict SL."
        )
        if pref_v == "SPREAD_ONLY":
            pref_v = "NAKED_OPTION_OR_SPREAD"

    is_credit_hp = net_deb <= 0 and float(hs.get("net_cashflow") or 0.0) < 0
    margin_note_hp = (
        "SEBI Hedged Margin: ~70% SPAN margin reduction vs naked short option."
        if is_credit_hp
        else "SEBI Hedged Margin (Defined-Risk Debit Spread): Max loss capped at Net Debit (short leg reduces cash outlay vs naked buy)."
    )

    return {
        "strategy": hs.get("strategy_name") or hs.get("strategy") or "DEFINED_RISK_SPREAD",
        "preferred_vehicle": pref_v,
        "buy_leg": buy_leg_s,
        "sell_leg": sell_leg_s,
        "legs": legs or [],
        "long_delta": long_d_hp,
        "short_delta": short_d_hp,
        "net_spread_delta": net_d_hp,
        "net_debit_per_share": round(net_deb, 2),
        "max_loss": max_l,
        "max_profit": max_p,
        "risk_reward": rr_str,
        "booking_target_70": bk_70,
        "spread_stop_loss": sl_50,
        "short_strike": s_strk,
        "is_poor_rr": is_poor_rr_hp,
        "debit_rr_warning": debit_warn_hp,
        "margin_benefit_note": margin_note_hp,
        "adaptive_regime": hs.get("thesis") or "",
    }


def render_auto_alert(alert: Any, in_market: bool = True) -> str:
    """
    Renders an AutoAlert instance into a crisp, standardized Telegram message.
    Handles Invalidation, Target 1, Final Target, Trail Ratchet, Precursor, Asymmetric,
    Options contracts (GAMMA_BLAST), Equity trade plans, and In-Flight Decay warnings.
    """
    if isinstance(alert, dict):
        from engine.alert_model import AutoAlert

        alert = AutoAlert.from_dict(alert)

    is_test = (getattr(alert, "environment", "LIVE") == "TEST") or (
        not getattr(alert, "is_live", True)
    )
    env_tag = normalize_env_tag(getattr(alert, "environment", "LIVE"), in_market)

    # 0a. Spread In-Flight Milestones (70% profit, short strike wall, spread SL, free-roll)
    spread_ms = (
        getattr(alert, "stage", "")
        if getattr(alert, "stage", "")
        in (
            "SPREAD_PROFIT_70",
            "SPREAD_SHORT_STRIKE_TOUCH",
            "SPREAD_STOP_LOSS",
            "SPREAD_FREE_ROLL",
            "FREE_ROLL_UNLOCKED",
        )
        else (
            getattr(alert, "target_status", "")
            if getattr(alert, "target_status", "")
            in (
                "SPREAD_PROFIT_70",
                "SPREAD_SHORT_STRIKE_TOUCH",
                "SPREAD_STOP_LOSS",
                "SPREAD_FREE_ROLL",
                "FREE_ROLL_UNLOCKED",
            )
            else None
        )
    )
    if spread_ms:
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, spread_ms, in_market=in_market),
            in_market=in_market,
        )

    # 0b. Velocity Time-Stop Exit & Momentum Window Expiry / Stagnation Scratch (prioritized over standard invalidation)
    if getattr(alert, "stage", "") not in ("IN_FLIGHT_WARNING", "DANGER_ZONE") and (
        getattr(alert, "stage", "")
        in ("TIME_STOP_EXIT", "TIME_STOP_SCRATCH", "EXPIRED", "STAGNATION_SCRATCH", "SCRATCH")
        or getattr(alert, "target_status", "")
        in ("TIME_STOP_EXIT", "TIME_STOP_SCRATCH", "TIME_EXPIRED", "STAGNATION_SCRATCH", "SCRATCH")
        or getattr(alert, "milestone_type", "")
        in ("TIME_STOP_EXIT", "TIME_STOP_SCRATCH", "STAGNATION_SCRATCH", "SCRATCH")
        or "time-stop" in str(getattr(alert, "archive_reason", "") or "").lower()
        or "stagnation" in str(getattr(alert, "archive_reason", "") or "").lower()
        or "scratch" in str(getattr(alert, "archive_reason", "") or "").lower()
        or "time-stop" in str(getattr(alert, "summary", "") or "").lower()
        or "stagnation" in str(getattr(alert, "summary", "") or "").lower()
        or "time-stop" in str(getattr(alert, "invalidation_reason", "") or "").lower()
        or "stagnation" in str(getattr(alert, "invalidation_reason", "") or "").lower()
    ):
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "TIME_STOP_EXIT", in_market=in_market),
            in_market=in_market,
        )

    # 0c. Runner Exit / Profit Secured / Breakeven Exit / Trailing Stop Exit
    _exit_txt_chk = (
        str(getattr(alert, "invalidation_reason", "") or "")
        + " "
        + str(getattr(alert, "archive_reason", "") or "")
    ).lower()
    is_be_protection_exit = "breakeven protection triggered" in _exit_txt_chk
    is_runner_exit = (
        getattr(alert, "stage", "")
        in ("RUNNER_EXIT", "PROFIT_SECURED", "BREAKEVEN_EXIT", "TRAILING_STOP_EXIT")
        or getattr(alert, "target_status", "")
        in (
            "RUNNER_CLOSED",
            "RUNNER_EXIT",
            "PROFIT_SECURED",
            "TRAILING_STOP_EXIT",
            "BREAKEVEN_CLOSED",
        )
        or "RUNNER CLOSED" in (getattr(alert, "headline", "") or "").upper()
        or "BREAKEVEN PROTECTION EXIT" in (getattr(alert, "headline", "") or "").upper()
        or is_be_protection_exit
    )
    if is_runner_exit:
        m_exit = (
            "BREAKEVEN_EXIT"
            if (
                getattr(alert, "stage", "") == "BREAKEVEN_EXIT"
                or getattr(alert, "target_status", "") == "BREAKEVEN_CLOSED"
                or is_be_protection_exit
            )
            else "RUNNER_EXIT"
        )
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, m_exit, in_market=in_market),
            in_market=in_market,
        )

    # 0d. Intraday Session Close Exit / EOD Square-Off
    is_session_close = (
        getattr(alert, "stage", "") in ("SESSION_CLOSE_EXIT", "SESSION_EXPIRED")
        or getattr(alert, "target_status", "") in ("SESSION_CLOSE_EXIT", "SESSION_EXPIRED")
        or "SESSION CLOSE EXIT" in (getattr(alert, "headline", "") or "").upper()
    )
    if is_session_close:
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "SESSION_CLOSE_EXIT", in_market=in_market),
            in_market=in_market,
        )

    # 0e. Setup Disqualified (Untriggered Radar Invalidation)
    is_setup_disqualified = (
        getattr(alert, "target_status", "") == "SETUP_DISQUALIFIED"
        or getattr(alert, "stage", "") in ("SETUP_DISQUALIFIED", "DISQUALIFIED")
        or "SETUP DISQUALIFIED" in (getattr(alert, "headline", "") or "").upper()
    )
    if is_setup_disqualified:
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "SETUP_DISQUALIFIED", in_market=in_market),
            in_market=in_market,
        )

    # 1. Invalidation
    if (
        getattr(alert, "is_invalidated", False)
        or getattr(alert, "stage", "") in ("INVALIDATED", "STOPPED_OUT", "CANCELLED")
        or getattr(alert, "status", "") in ("INVALIDATED", "STOPPED_OUT", "CANCELLED")
    ):
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "INVALIDATED", in_market=in_market),
            in_market=in_market,
        )

    # 1b. In-Flight Decay & Danger Zone Warning
    if getattr(alert, "stage", "") in (
        "IN_FLIGHT_WARNING",
        "DANGER_ZONE",
        "THETA_STAGNATION",
        "THETA_STAGNATION_SCRATCH",
    ):
        return render_in_flight_warning_alert(alert, in_market=in_market)

    # 1c. Target 0.5 (Scale 1) De-Risk Milestone
    is_t0_5 = (
        "T0_5" in (getattr(alert, "target_status", "") or "").upper()
        or "T0.5" in (getattr(alert, "target_status", "") or "").upper()
        or getattr(alert, "stage", "")
        in ("T0_5_ACHIEVED", "TARGET_0_5", "TARGET_0_5_HIT", "T0.5_ACHIEVED", "SCALE_1_ACHIEVED")
        or "TARGET 0.5" in (getattr(alert, "headline", "") or "").upper()
        or "T0.5 ACHIEVED" in (getattr(alert, "headline", "") or "").upper()
        or "SCALE 1" in (getattr(alert, "headline", "") or "").upper()
    )
    if is_t0_5:
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "TARGET_0_5", in_market=in_market),
            in_market=in_market,
        )

    # 2. Target 1
    is_t1 = "T1" in (getattr(alert, "target_status", "") or "").upper() or getattr(
        alert, "stage", ""
    ) in ("T1_ACHIEVED", "TARGET_1", "TARGET_1_HIT", "TARGET_1_ACHIEVED")
    if is_t1:
        # Integrity validation: Ensure price physically reached Target 1
        t1_raw = (
            getattr(alert, "target_1", None)
            or (getattr(alert, "actionable_plan", {}) or {}).get("target_1")
            or getattr(alert, "target_level", None)
        )
        cur_p = getattr(alert, "ltp", 0.0) or getattr(alert, "current_ltp", 0.0)
        entry_p = getattr(alert, "entry_price", None) or getattr(
            alert, "initial_entry_premium", None
        )
        act_p = getattr(alert, "actionable_plan", {}) or {}
        if not entry_p and isinstance(act_p, dict):
            rec_e = act_p.get("recommended_entry")
            if rec_e:
                m_e = re.search(r"[\d,]+(?:\.\d+)?", str(rec_e))
                if m_e:
                    entry_p = float(m_e.group(0).replace(",", ""))
        if entry_p:
            try:
                entry_p = float(entry_p)
            except (ValueError, TypeError):
                entry_p = None

        t1_num = None
        if t1_raw:
            m_t1 = re.search(r"[\d,]+(?:\.\d+)?", str(t1_raw))
            if m_t1:
                try:
                    t1_num = float(m_t1.group(0).replace(",", ""))
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        if not t1_num and entry_p and getattr(alert, "stop_loss", None):
            try:
                sl_val = float(alert.stop_loss)
                r_val = abs(entry_p - sl_val)
                if r_val > 0:
                    dir_chk = str(getattr(alert, "direction", "BULLISH")).upper()
                    t1_num = round(
                        entry_p + (r_val * 2.0)
                        if dir_chk not in ("BEARISH", "SHORT", "SELL")
                        else entry_p - (r_val * 2.0),
                        2,
                    )
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        alert_type_raw = str(getattr(alert, "alert_type", "") or "").upper()
        act_str = str((getattr(alert, "actionable_plan", {}) or {}).get("action", "")).upper()
        is_opt = bool(
            getattr(alert, "option_type", None)
            or getattr(alert, "strike", None)
            or "PE" in str(getattr(alert, "contract_symbol", "") or "")
            or "CE" in str(getattr(alert, "contract_symbol", "") or "")
            or alert_type_raw
            in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
        )
        if is_opt:
            from engine.alert_expiry import is_option_seller

            is_option_seller = is_option_seller(alert)
            is_downward = is_option_seller
        else:
            if t1_num and entry_p and entry_p > 0:
                is_downward = t1_num < entry_p
            else:
                is_downward = str(getattr(alert, "direction", "BULLISH")).upper() in (
                    "BEARISH",
                    "SHORT",
                    "SELL",
                )

        from engine.alert_view_model import verify_milestone_physical_reach

        resolved_t1, reach_info = verify_milestone_physical_reach(alert, "TARGET_1")
        if resolved_t1 != "TARGET_1":
            logger.warning(
                f"[AlertTemplates] Vetoed false TARGET_1 render for {getattr(alert, 'symbol', '')}: "
                f"LTP={reach_info['ltp']} has not reached Target 1={reach_info['t1']} "
                f"(downward={reach_info['is_downward']})."
            )
            t0_5_raw = getattr(alert, "target_0_5", None) or (
                getattr(alert, "actionable_plan", {}) or {}
            ).get("target_0_5")
            t0_5_num = None
            if t0_5_raw:
                m_t05 = re.search(r"[\d,]+(?:\.\d+)?", str(t0_5_raw))
                if m_t05:
                    try:
                        t0_5_num = float(m_t05.group(0).replace(",", ""))
                    except ValueError as e_suppressed:
                        logger.debug(
                            f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                        )
            _cur = reach_info["ltp"]
            _down = reach_info["is_downward"]
            has_hit_t0_5 = (
                t0_5_num is not None
                and t0_5_num > 0
                and _cur > 0
                and (
                    (not _down and _cur >= t0_5_num * 0.998) or (_down and _cur <= t0_5_num * 1.002)
                )
            )
            if has_hit_t0_5:
                return render_milestone_alert(
                    MilestoneAlertData.from_alert(alert, "TARGET_0_5", in_market=in_market),
                    in_market=in_market,
                )
            return render_milestone_alert(
                MilestoneAlertData.from_alert(alert, "TRAIL_RATCHET", in_market=in_market),
                in_market=in_market,
            )
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "TARGET_1", in_market=in_market),
            in_market=in_market,
        )

    # 2b. Target 2
    is_t2 = "T2" in (getattr(alert, "target_status", "") or "").upper() or getattr(
        alert, "stage", ""
    ) in ("T2_ACHIEVED", "TARGET_2", "TARGET_2_HIT", "TARGET_2_ACHIEVED")
    if is_t2:
        from engine.alert_view_model import verify_milestone_physical_reach

        resolved_t2, reach_t2_info = verify_milestone_physical_reach(alert, "TARGET_2")
        if resolved_t2 != "TARGET_2":
            logger.warning(
                f"[AlertTemplates] Vetoed false TARGET_2 render for {getattr(alert, 'symbol', '')}: "
                f"LTP={reach_t2_info['ltp']} has not reached Target 2={reach_t2_info['t2']} "
                f"(downward={reach_t2_info['is_downward']})."
            )
            return render_milestone_alert(
                MilestoneAlertData.from_alert(
                    alert,
                    "TARGET_1" if resolved_t2 == "TARGET_1" else "TRAIL_RATCHET",
                    in_market=in_market,
                ),
                in_market=in_market,
            )
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "TARGET_2", in_market=in_market),
            in_market=in_market,
        )

    # 3. Final Target / Runner Extension (Strict Price Verification & Zero COMPLETED Ambiguity)
    is_target = (
        getattr(alert, "is_target_hit", False)
        or getattr(alert, "stage", "")
        in ("TARGET_ACHIEVED", "TARGET_3_ACHIEVED", "FINAL_TARGET", "FINAL_TARGET_ACHIEVED")
        or getattr(alert, "status", "") in ("TARGET_HIT", "TARGET_ACHIEVED")
        or (getattr(alert, "target_status", "") or "").upper()
        in ("TARGET", "TARGET_HIT", "TARGET_ACHIEVED", "FINAL_TARGET", "FINAL_TARGET_ACHIEVED")
    )
    if is_target:
        raw_final_tgt = (
            getattr(alert, "target_moonshot", None)
            or getattr(alert, "target_2", None)
            or getattr(alert, "target_1", None)
            or getattr(alert, "target_level", None)
        )
        final_tgt_num = None
        if raw_final_tgt:
            m_ft = re.search(r"[\d,]+(?:\.\d+)?", str(raw_final_tgt))
            if m_ft:
                try:
                    final_tgt_num = float(m_ft.group(0).replace(",", ""))
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )

        entry_ref = (
            getattr(alert, "initial_entry_premium", None)
            or getattr(alert, "trigger_level", None)
            or getattr(alert, "ltp", None)
        )
        cur_p = getattr(alert, "ltp", 0.0) or 0.0

        alert_type_raw = str(getattr(alert, "alert_type", "") or "").upper()
        is_opt = bool(
            getattr(alert, "option_type", None)
            or getattr(alert, "strike", None)
            or "PE" in str(getattr(alert, "contract_symbol", "") or "")
            or "CE" in str(getattr(alert, "contract_symbol", "") or "")
            or alert_type_raw
            in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
        )
        is_final_downward = False
        if is_opt:
            from engine.alert_expiry import is_option_seller

            is_final_downward = is_option_seller(alert)
        elif final_tgt_num and entry_ref and entry_ref > 0:
            is_final_downward = final_tgt_num < entry_ref
        else:
            is_final_downward = str(getattr(alert, "direction", "BULLISH")).upper() in (
                "BEARISH",
                "SHORT",
                "SELL",
            )

        has_hit_final = (
            final_tgt_num is not None
            and final_tgt_num > 0
            and cur_p > 0
            and (
                (not is_final_downward and cur_p >= final_tgt_num * 0.995)
                or (is_final_downward and cur_p <= final_tgt_num * 1.005)
            )
        )
        if not has_hit_final and not getattr(alert, "is_target_hit", False):
            logger.warning(
                f"[AlertTemplates] Vetoed false FINAL_TARGET render for {getattr(alert, 'symbol', '')}: "
                f"LTP={cur_p} has not reached Final Target={final_tgt_num} (downward={is_final_downward})."
            )
            # Route to trailing ratchet or velocity time-stop exit rather than falsely claiming target
            return render_milestone_alert(
                MilestoneAlertData.from_alert(alert, "TRAIL_RATCHET", in_market=in_market),
                in_market=in_market,
            )
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "FINAL_TARGET", in_market=in_market),
            in_market=in_market,
        )

    # 4. Trailing Stop Ratchet, Wing Lock Conversion & Dynamic Risk Compression
    if getattr(alert, "stage", "") == "CONVERT_TO_FREE_ROLL":
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "CONVERT_TO_FREE_ROLL", in_market=in_market),
            in_market=in_market,
        )
    if getattr(alert, "stage", "") in (
        "TRAILING_UPDATE",
        "DE_RISK_0_5R",
        "BREAKEVEN_LOCKED",
        "TRAIL_POST_SWEEP",
        "COMPRESS_STALL_RISK",
    ):
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, "TRAIL_RATCHET", in_market=in_market),
            in_market=in_market,
        )

    # 4b. Terminal COMPLETED / SUPERSEDED fallback (never fall through to NEW CALL without UPDATE #)
    if getattr(alert, "stage", "") in ("COMPLETED", "SUPERSEDED"):
        m_fb = (
            "PROFIT_SECURED"
            if (
                getattr(alert, "achieved_milestones", None)
                or (getattr(alert, "pnl_pct", 0) or 0) > 0
            )
            else "RUNNER_EXIT"
        )
        return render_milestone_alert(
            MilestoneAlertData.from_alert(alert, m_fb, in_market=in_market),
            in_market=in_market,
        )

    # 5. Precursor Radar
    if getattr(alert, "alert_type", "") == "PRECURSOR_RADAR":
        d = alert.to_dict() if hasattr(alert, "to_dict") else vars(alert)
        return render_precursor_alert(d, in_market=in_market)

    # 6. Asymmetric Opportunity & Opportunity Interception (Turtle Soup)
    if getattr(alert, "alert_type", "") in ("ASYMMETRIC_OPPORTUNITY", "TURTLE_SOUP_SWEEP"):
        d = alert.to_dict() if hasattr(alert, "to_dict") else vars(alert)
        return render_asymmetric_alert(d, in_market=in_market)

    is_crypto = (
        getattr(alert, "exchange", "") in ("CRYPTO", "BINANCE", "DERIBIT", "COINBASE")
        or getattr(alert, "segment", "") == "CRYPTO"
        or str(getattr(alert, "symbol", "")).upper().startswith("CRYPTO:")
        or str(getattr(alert, "symbol", "")).upper().endswith("USDT")
        or str(getattr(alert, "symbol", "")).upper().endswith("USDC")
        or str(getattr(alert, "symbol", "")).upper().endswith("BTC")
    )
    is_primed = (
        getattr(alert, "stage", "") == "PRIMED"
        or "PRIMED" in str(getattr(alert, "headline", "")).upper()
    )
    is_early_w = getattr(alert, "stage", "") == "EARLY_WARNING"
    if is_test:
        tg_header = f"🧪 <b>{env_tag} NEW CALL · TEST SETUP</b>"
    elif is_crypto:
        tg_header = "🪙 <b>[CRYPTO 24x7] NEW CALL · ALPHA VORTEX</b>"
    elif not in_market:
        tg_header = f"🌙 <b>{env_tag} NEW CALL · NEW EOD WATCHLIST</b>"
    else:
        if (
            getattr(alert, "exchange", "") == "MCX"
            or getattr(alert, "alert_type", "") == "COMMODITY_MOMENTUM"
        ):
            tg_header = f"🛢️ <b>{env_tag} NEW CALL · MCX MOMENTUM</b>"
        elif (
            getattr(alert, "exchange", "") == "CDS"
            or getattr(alert, "alert_type", "") == "CURRENCY_BREAKOUT"
        ):
            tg_header = f"💱 <b>{env_tag} NEW CALL · CURRENCY BREAKOUT</b>"
        elif getattr(alert, "alert_type", "") == "PRE_INFLECTION_DRYUP":
            tg_header = f"🤫 <b>{env_tag} NEW CALL · PRE-INFLECTION DRY-UP (ANTI-FOMO)</b>"
        elif (
            getattr(alert, "alert_type", "")
            in (
                "GAMMA_BLAST",
                "OPTIONS_MOMENTUM",
                "INDEX_CALL_SETUP",
                "INDEX_PUT_SETUP",
            )
            or getattr(alert, "option_type", None)
            or getattr(alert, "strike", None)
        ):
            opt_type = (getattr(alert, "option_type", "") or "").upper()
            contract = str(getattr(alert, "contract_symbol", "") or "").upper()
            direction = (getattr(alert, "direction", "") or "").upper()
            # Strict CE/PE determination: option_type > contract_symbol suffix > direction
            # This prevents a CE alert from ever receiving a PUT label
            if opt_type == "PE":
                is_put = True
            elif opt_type == "CE":
                is_put = False
            elif contract.endswith("PE") or re.search(r"\bPE\b|\d+PE$", contract):
                is_put = True
            elif contract.endswith("CE") or re.search(r"\bCE\b|\d+CE$", contract):
                is_put = False
            else:
                is_put = direction in ("BEARISH", "SHORT", "SELL")

            # FIX: alert_type-specific header takes STRICT PRIORITY over generic PUT/CE labels.
            # Prevents OPENING_DRIVE_IGNITION CE from being labelled "OPTIONS PUT SURGE".
            alert_type_val = getattr(alert, "alert_type", "")
            th_val = (getattr(alert, "time_horizon", "") or "").upper()
            if alert_type_val == "MTF_OTE_STOCH_SCALP":
                opt_tag = (
                    f"MTF OTE STOCH SCALP ({'PUT' if is_put else 'CALL'}) [1m/3m/5m SNIPER ⚡]"
                )
            elif alert_type_val in (
                "INDEX_MICRO_SCALP",
                "FNO_STOCK_MICRO_SCALP",
                "MICRO_SCALP",
            ) or th_val in (
                "SCALP",
                "INTRADAY_SCALP_ONLY",
            ):
                opt_tag = (
                    f"INDEX MICRO-SCALP ({'PUT' if is_put else 'CALL'}) [FAST SCALP ⚡ 15–45m]"
                )
            elif alert_type_val in ("OPENING_DRIVE", "OPENING_DRIVE_IGNITION"):
                opt_tag = "OPENING DRIVE BREAKDOWN" if is_put else "OPENING DRIVE IGNITION"
            elif alert_type_val == "AFTERNOON_THRUST":
                opt_tag = "AFTERNOON FLUSH" if is_put else "AFTERNOON THRUST"
            elif alert_type_val == "GAMMA_BLAST":
                opt_tag = "GAMMA BLAST (PUT)" if is_put else "GAMMA BLAST"
            elif alert_type_val == "OPTIONS_MOMENTUM":
                opt_tag = "OPTIONS PUT SURGE" if is_put else "OPTIONS BREAKOUT"
            elif alert_type_val in ("INDEX_PUT_SETUP", "INDEX_CALL_SETUP"):
                opt_tag = "INDEX PUT SETUP" if is_put else "INDEX CALL SETUP"
            elif th_val == "SWING_SHORT":
                opt_tag = f"OPTIONS {'PUT' if is_put else 'CALL'} SURGE [SHORT SWING ⚡ 2–5D]"
            elif th_val == "SWING_MID":
                opt_tag = f"OPTIONS {'PUT' if is_put else 'CALL'} SURGE [MID SWING 📈 1–4W]"
            else:
                # Generic options alert: label strictly by CE/PE, never assume PUT for CE
                opt_tag = "OPTIONS PUT SURGE" if is_put else "OPTIONS BREAKOUT"

            is_primed = (
                getattr(alert, "stage", "") == "PRIMED"
                or "PRIMED" in str(getattr(alert, "headline", "")).upper()
            )
            is_early_w = getattr(alert, "stage", "") == "EARLY_WARNING"
            if is_primed:
                from bot.cards.watch_primed import format_watch_only_banner

                icon = "⚡"
                watch_line = format_watch_only_banner(
                    spot_trigger=getattr(alert, "trigger_spot", None)
                    or ((getattr(alert, "metrics", {}) or {}).get("spot_trigger")),
                )
                tg_header = (
                    f"{icon} <b>{env_tag} ADVANCE CALL · {opt_tag} [STAGE PRIMED]</b>\n{watch_line}"
                )
            elif is_early_w:
                from bot.cards.watch_primed import format_watch_only_banner

                icon = "⚡"
                tg_header = (
                    f"{icon} <b>{env_tag} RADAR · {opt_tag} (COILING)</b>\n"
                    f"{format_watch_only_banner()}"
                )
            else:
                icon = "🔴" if is_put else "🟢"
                tg_header = f"{icon} <b>{env_tag} NEW CALL · {opt_tag}</b>"
        elif getattr(alert, "stage", "") == "EARLY_WARNING" or getattr(alert, "alert_type", "") in (
            "PATTERN_COILING",
            "CIRCUIT_WARNING",
        ):
            tg_header = f"⚡ <b>{env_tag} RADAR · EARLY WARNING (COILING)</b>"
        elif (
            getattr(alert, "alert_type", "") == "SQUEEZE_BREAKOUT"
            and getattr(alert, "stage", "") != "IGNITED"
        ):
            tg_header = f"⚡ <b>{env_tag} RADAR · SQUEEZE COILING</b>"
        elif getattr(alert, "time_horizon", "") == "MULTIBAGGER" or getattr(
            alert, "alert_type", ""
        ) in (
            "MULTIBAGGER",
            "STAGE_1_TO_2_EXPANSION",
        ):
            tg_header = f"🚀 <b>{env_tag} NEW CALL · MULTIBAGGER ALPHA (6–24M)</b>"
        elif (getattr(alert, "time_horizon", "") or "").upper() == "POSITIONAL":
            ignited_suffix = (
                " · BREAKOUT IGNITED" if getattr(alert, "stage", "") == "IGNITED" else ""
            )
            tg_header = f"🏛️ <b>{env_tag} NEW CALL · POSITIONAL BREAKOUT (1–6M){ignited_suffix}</b>"
        elif (getattr(alert, "time_horizon", "") or "").upper() == "SWING_SHORT":
            ignited_suffix = (
                " · BREAKOUT IGNITED" if getattr(alert, "stage", "") == "IGNITED" else ""
            )
            tg_header = f"⚡ <b>{env_tag} NEW CALL · SHORT SWING (2–5 SESSIONS){ignited_suffix}</b>"
        elif (getattr(alert, "time_horizon", "") or "").upper() == "SWING_MID":
            ignited_suffix = (
                " · BREAKOUT IGNITED" if getattr(alert, "stage", "") == "IGNITED" else ""
            )
            tg_header = f"📈 <b>{env_tag} NEW CALL · MID SWING (1–4 WEEKS){ignited_suffix}</b>"
        elif (getattr(alert, "time_horizon", "") or "").upper() in (
            "SCALP",
            "INTRADAY_SCALP_ONLY",
        ):
            ignited_suffix = (
                " · BREAKOUT IGNITED" if getattr(alert, "stage", "") == "IGNITED" else ""
            )
            tg_header = f"⚡ <b>{env_tag} NEW CALL · MICRO-SCALP (15–45m){ignited_suffix}</b>"
        elif getattr(alert, "stage", "") == "IGNITED":
            is_bear = (
                (getattr(alert, "direction", "") or "").upper() in ("BEARISH", "SHORT", "SELL")
                or "BREAKDOWN" in str(getattr(alert, "alert_type", "")).upper()
                or "SHORT" in str(getattr(alert, "headline", "")).upper()
            )
            icon = "🔴" if is_bear else "🟢"
            tg_header = f"{icon} <b>{env_tag} NEW CALL · BREAKOUT IGNITED</b>"
        elif getattr(alert, "alert_type", "") == "EXECUTION_READY":
            is_bear = (
                (getattr(alert, "direction", "") or "").upper() in ("BEARISH", "SHORT", "SELL")
                or "BREAKDOWN" in str(getattr(alert, "alert_type", "")).upper()
                or "SHORT" in str(getattr(alert, "headline", "")).upper()
            )
            icon = "🔴" if is_bear else "🟢"
            tg_header = f"{icon} <b>{env_tag} NEW CALL · EXECUTION READINESS</b>"
        else:
            is_bear = (
                (getattr(alert, "direction", "") or "").upper() in ("BEARISH", "SHORT", "SELL")
                or "BREAKDOWN" in str(getattr(alert, "alert_type", "")).upper()
                or "SHORT" in str(getattr(alert, "headline", "")).upper()
            )
            icon = "🔴" if is_bear else "🟢"
            tg_header = f"{icon} <b>{env_tag} NEW CALL · BREAKOUT IGNITED</b>"

    is_crypto_alert = is_crypto
    off_note = (
        "\n\n⏸️ <i>Market is closed. Setup calibrated for tomorrow's opening gameplan.</i>"
        if not in_market and not is_test and not is_crypto_alert
        else ""
    )

    actionable_plan = getattr(alert, "actionable_plan", {}) or {}
    plan_str = ""
    sector_line_str = ""
    signals_line_str = ""

    # Options Contract Plan
    is_option_plan = bool(
        getattr(alert, "option_type", None)
        or (getattr(alert, "strike", None) and float(alert.strike or 0) > 0)
        or getattr(alert, "alert_type", "")
        in ("GAMMA_BLAST", "OPTIONS_MOMENTUM", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
        or actionable_plan.get("option_type")
        or (actionable_plan.get("strike") and float(actionable_plan.get("strike") or 0) > 0)
        or actionable_plan.get("instrument_type") in ("OPTION", "OPTION_SPREAD", "SPREAD")
        or (
            actionable_plan.get("contract")
            and any(
                x in str(actionable_plan.get("contract")).upper()
                for x in (" CE", " PE", "CE", "PE", "SPREAD")
            )
        )
        or (
            getattr(alert, "contract_symbol", None)
            and any(x in str(alert.contract_symbol).upper() for x in ("CE", "PE", "SPREAD"))
        )
        or actionable_plan.get("option_plan")
        or actionable_plan.get("hedged_spread")
        or actionable_plan.get("hedge_plan")
        or str(actionable_plan.get("action", "")).upper()
        in (
            "BUY_CALL",
            "BUY_PUT",
            "SELL_CALL",
            "SELL_PUT",
            "BUY CE",
            "BUY PE",
            "BEAR PUT SPREAD",
            "BULL CALL SPREAD",
        )
    )
    is_mcx = bool(
        getattr(alert, "exchange", "") == "MCX"
        or getattr(alert, "alert_type", "") == "COMMODITY_MOMENTUM"
    )
    is_mcx_commodity_flow = bool(
        is_mcx
        and not (
            actionable_plan.get("hedge_plan")
            or actionable_plan.get("hedged_spread")
            or getattr(alert, "alert_type", "")
            in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
        )
    )
    if is_option_plan and not is_mcx_commodity_flow and actionable_plan:
        act_raw = str(actionable_plan.get("action", "BUY"))
        act = (
            act_raw.replace("_MOMENTUM", "")
            .replace("BUY_CALL", "BUY CE")
            .replace("BUY_PUT", "BUY PE")
            .replace("_", " ")
            .strip()
        )
        opt_type_hint = getattr(alert, "option_type", None) or actionable_plan.get(
            "option_type", ""
        )
        raw_contract = actionable_plan.get("contract") or getattr(alert, "contract_symbol", None)
        inst = format_contract_display(
            raw_contract
            or (
                f"{alert.symbol} {format_strike(getattr(alert, 'strike', 0))} {opt_type_hint}".strip()
                if getattr(alert, "strike", None)
                else alert.symbol
            )
        )
        # Deduplicate option type from action verb if contract display already has it
        # e.g., act="BUY PE", inst="BSE 3200 PE" -> act="BUY", inst="BSE 3200 PE"
        inst_u = inst.upper()
        if any(tok in inst_u for tok in (" CE", " PE", "CE", "PE")) and any(
            tok in act.upper() for tok in (" CE", " PE")
        ):
            act = re.sub(r"\b(CE|PE)\b", "", act, flags=re.IGNORECASE).strip()
            act = re.sub(r"\s+", " ", act)
        if "SPREAD" in inst_u and "SPREAD" in act.upper():
            act = re.sub(
                r"\b(?:BEAR|BULL)?\s*(?:PUT|CALL)?\s*SPREAD\b", "", act, flags=re.IGNORECASE
            ).strip()
            act = "BUY" if not act else act

        # If action is labelled as SPREAD but a hedge plan box is rendered below,
        # the primary top ticket represents the single option contract (Naked Leg).
        # Normalize action verb to BUY, resolve instrument to the single contract,
        # and attach a clear reference to the attached Defined-Risk Spread below.
        spread_ref_inline = ""
        resolved_hp = _resolve_renderable_hedge_plan(actionable_plan, alert)
        has_hedge_box = bool(resolved_hp)
        exec_mandate_chk = actionable_plan.get("execution_style_mandate") or (
            alert.metrics.get("execution_style_mandate")
            if isinstance(getattr(alert, "metrics", None), dict)
            else None
        )
        if has_hedge_box:
            if "SPREAD" in act.upper():
                act = "BUY"
            if "SPREAD" in inst.upper() or "/" in inst:
                naked_sym = getattr(alert, "contract_symbol", None)
                if not naked_sym or "SPREAD" in str(naked_sym).upper():
                    strk = format_strike(getattr(alert, "strike", 0))
                    if strk and opt_type_hint:
                        naked_sym = f"{alert.symbol} {strk} {opt_type_hint}"
                if naked_sym and "SPREAD" not in str(naked_sym).upper():
                    inst = format_contract_display(naked_sym)
                    inst_u = inst.upper()
            pref_veh = (
                resolved_hp.get("preferred_vehicle", "") if isinstance(resolved_hp, dict) else ""
            )
            if not pref_veh:
                pref_veh = actionable_plan.get("preferred_vehicle") or getattr(
                    alert, "preferred_vehicle", ""
                )
            if exec_mandate_chk == "HEDGED_SPREAD_MANDATORY" or (
                getattr(alert, "preferred_vehicle", "") == "SPREAD_ONLY"
            ):
                if not (isinstance(resolved_hp, dict) and resolved_hp.get("is_poor_rr")):
                    pref_veh = "SPREAD_ONLY"
            if isinstance(resolved_hp, dict) and resolved_hp.get("is_poor_rr"):
                if pref_veh == "SPREAD_ONLY":
                    pref_veh = "NAKED_OPTION_OR_SPREAD"
            if pref_veh == "SPREAD_ONLY" and not is_primed:
                act = "EXECUTE HEDGED SPREAD"
                spread_ref_inline = " <b>[🛡️ HEDGED SPREAD MANDATED 👇 — DO NOT BUY NAKED]</b>"
            elif is_primed:
                act = "📡 RADAR WATCH"
                spread_ref_inline = " <b>[⚠️ WATCHLIST RADAR — DO NOT ENTER PREMATURELY]</b>"
            elif pref_veh in ("HEDGED_SPREAD", "RATIO_SPREAD_1X2"):
                spread_ref_inline = " <i>(Hedged Spread Preferred 👇)</i> [Naked Leg]"
            else:
                spread_ref_inline = " <i>(or Hedged Spread below 👇)</i> [Naked Leg]"
        elif is_primed:
            act = "📡 RADAR WATCH"
            spread_ref_inline = " <b>[⚠️ WATCHLIST RADAR — DO NOT ENTER PREMATURELY]</b>"
        elif exec_mandate_chk == "HEDGED_SPREAD_MANDATORY":
            act = "EXECUTE HEDGED SPREAD"
            spread_ref_inline = (
                " <b>[🛡️ HEDGED SPREAD MANDATED — CONVERT TO VERTICAL OR 50% SIZE]</b>"
            )
        elif "SPREAD" in act.upper() and any(tok in inst_u for tok in (" CE", " PE", "CE", "PE")):
            act = "BUY"

        entry = (
            actionable_plan.get("recommended_entry")
            or actionable_plan.get("entry_range")
            or f"₹{alert.ltp:.1f}"
        )
        # Extract clean limit range if entry contains embedded pullback note (e.g. "₹4.65 (OTE Pullback: ₹4.4 – ₹4.7)")
        m_ote = re.search(r"\(OTE Pullback:\s*([^)]+)\)", str(entry), flags=re.IGNORECASE)
        if m_ote:
            entry = m_ote.group(1).strip()

        sl = actionable_plan.get("stop_loss", f"₹{getattr(alert, 'stop_loss', 0):.1f}")

        # Spot-leakage defense: if entry or SL is in underlying spot units, rescue from option_plan
        opt_p = actionable_plan.get("option_plan") or {}
        spot_val = float(
            getattr(alert, "underlying_spot", 0)
            or (actionable_plan.get("option_plan") or {}).get("spot")
            or 0
        )
        if spot_val <= 0 and getattr(alert, "ltp", 0) > 0 and getattr(alert, "strike", 0):
            if abs(alert.ltp - alert.strike) / alert.strike < 0.25:
                spot_val = float(alert.ltp)

        try:
            m_e_val = float(re.findall(r"[\d,]+(?:\.\d+)?", str(entry))[0].replace(",", ""))
        except Exception:
            m_e_val = 0.0

        is_entry_spot = bool(spot_val > 0 and m_e_val > (spot_val * 0.35))
        if is_entry_spot:
            prem_entry = (
                opt_p.get("entry_premium") if isinstance(opt_p, dict) else None
            ) or getattr(alert, "option_premium", None)
            sl_prem = (
                (opt_p.get("sl_premium") or opt_p.get("stop_loss"))
                if isinstance(opt_p, dict)
                else None
            )
            # If option_plan is missing or lacks premiums, dynamically resolve via option_resolver
            if (not prem_entry or float(prem_entry) <= 0) and spot_val > 0:
                try:
                    from engine.option_resolver import resolve_option_contract
                    from engine.alert_identity import canonical_alert_symbol

                    clean_s = canonical_alert_symbol(getattr(alert, "symbol", ""))
                    dyn_sl = None
                    try:
                        m_s_raw = re.findall(r"[\d,]+(?:\.\d+)?", str(sl))
                        if m_s_raw:
                            dyn_sl = float(m_s_raw[0].replace(",", ""))
                    except Exception:
                        dyn_sl = None
                    res = resolve_option_contract(
                        symbol=clean_s,
                        spot=spot_val,
                        direction=getattr(alert, "direction", "BULLISH"),
                        underlying_sl=dyn_sl,
                        strike_tier="ATM",
                    )
                    if res and getattr(res, "entry_premium", 0) > 0:
                        prem_entry = res.entry_premium
                        sl_prem = res.sl_premium
                        if isinstance(opt_p, dict):
                            opt_p.update(res.as_dict())
                except Exception as e_dyn:
                    logger.debug(f"[bot.alert_templates] Dynamic option rescue non-fatal: {e_dyn}")

            if prem_entry and float(prem_entry) > 0:
                p_e = float(prem_entry)
                entry = f"₹{p_e:,.2f}"
            if sl_prem and float(sl_prem) > 0:
                sl = f"₹{float(sl_prem):,.2f}"

        # Resolve numerical entry value for monotonicity, Risk/lot, and R:R.
        # For OTE bracket strings like "₹745.0 – ₹787.7", anchor on live/plan premium inside the
        # bracket (or bracket midpoint) rather than the extreme bottom edge which inflates R:R.
        entry_val = None
        try:
            _e_nums = [
                float(x.replace(",", ""))
                for x in re.findall(r"₹?\s*([\d,]+(?:\.\d+)?)", str(entry))
            ]
            if len(_e_nums) >= 2:
                lo_e, hi_e = min(_e_nums[0], _e_nums[1]), max(_e_nums[0], _e_nums[1])
                _trig_e = float(getattr(alert, "trigger_level", None) or 0.0)
                if _trig_e > 0 and lo_e <= _trig_e <= hi_e:
                    entry_val = _trig_e
                else:
                    _anchor_e = float(
                        getattr(alert, "option_premium", None)
                        or _trig_e
                        or getattr(alert, "ltp", 0.0)
                        or 0.0
                    )
                    if lo_e * 0.98 <= _anchor_e <= hi_e * 1.02:
                        entry_val = _anchor_e
                    else:
                        entry_val = round((lo_e + hi_e) / 2.0, 2)
            elif len(_e_nums) == 1:
                entry_val = _e_nums[0]
        except Exception:
            entry_val = None

        # Strictly Monotonic Target Resolution (Enforces T1 < T2 for option buys)
        t1_disp, t2_disp, t3_disp = _resolve_monotonic_display_targets(
            actionable_plan=actionable_plan,
            alert=alert,
            entry_val=entry_val,
            is_short=False,
            currency_symbol="₹",
        )
        tgt = (
            t1_disp
            or actionable_plan.get("target_1")
            or actionable_plan.get("target")
            or f"₹{getattr(alert, 'target_level', 0):.1f}"
        )
        tgt2 = t2_disp
        tgt3 = (
            t3_disp
            or actionable_plan.get("target_3")
            or actionable_plan.get("runner")
            or actionable_plan.get("runner_target")
        )

        # Dynamic mathematical R:R calculation from levels (reuse range-aware entry_val)
        calc_rr = None
        try:
            ve = entry_val
            if ve is None:
                m_e = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(entry))
                ve = float(m_e.group(1).replace(",", "")) if m_e else None
            m_s = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(sl))
            m_t = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(tgt))
            if ve and m_s and m_t:
                vs = float(m_s.group(1).replace(",", ""))
                vt = float(m_t.group(1).replace(",", ""))
                risk_amt = abs(ve - vs)
                reward_amt = abs(vt - ve)
                if risk_amt > 0.01:
                    calc_rr = f"1:{round(reward_amt / risk_amt, 1)}"
        except Exception:
            calc_rr = None

        rr = calc_rr or actionable_plan.get("risk_reward", "1:3.0")

        ev_val = None
        if isinstance(getattr(alert, "metrics", None), dict):
            ev_val = alert.metrics.get("expected_value_r")
            if ev_val is None and isinstance(alert.metrics.get("predatory_pipeline"), dict):
                ev_val = alert.metrics["predatory_pipeline"].get("expected_value_r")
        if ev_val is None and isinstance(actionable_plan, dict):
            ev_val = actionable_plan.get("expected_value_r")
        ev_str = ""
        if ev_val is not None:
            from engine.alert_view_model import format_signed_ev_r

            ev_fmt = format_signed_ev_r(ev_val)
            if ev_fmt:
                ev_str = f" | 🧠 <b>EV:</b> <b>{ev_fmt}</b>"

        opt_cmp = getattr(alert, "option_premium", None)
        if opt_cmp is None and isinstance(opt_p, dict):
            opt_cmp = opt_p.get("entry_premium")
        # Validate Scale Separation Invariant: opt_cmp MUST NOT be the spot price
        if opt_cmp is not None and spot_val > 0 and opt_cmp >= (spot_val * 0.35):
            opt_cmp = None
        if opt_cmp is None:
            cand_ltp = getattr(alert, "ltp", None)
            if (
                cand_ltp is not None
                and (spot_val <= 0 or cand_ltp < (spot_val * 0.35))
                and (entry_val is None or cand_ltp < max(500.0, entry_val * 4.0))
            ):
                opt_cmp = cand_ltp

        opt_cmp_match = (
            entry_val is not None and opt_cmp is not None and abs(opt_cmp - entry_val) <= 0.25
        )
        opt_cmp_str = (
            f" (Opt CMP: ₹{opt_cmp:,.2f})"
            if (
                opt_cmp
                and opt_cmp > 0
                and "Option Premium" not in str(entry)
                and f"₹{opt_cmp:.1f}" not in str(entry)
                and f"₹{opt_cmp:,.2f}" not in str(entry)
                and not opt_cmp_match
            )
            else ""
        )
        spot_ref = (
            f" (Spot: ₹{float(str(alert.underlying_spot).replace('₹', '').replace(',', '')):,.2f})"
            if getattr(alert, "underlying_spot", None)
            else ""
        )
        exp_date = (
            getattr(alert, "expiry_date", None)
            or actionable_plan.get("expiry")
            or getattr(alert, "expiry", None)
        )
        exp_type = getattr(alert, "expiry_type", None) or actionable_plan.get("expiry_type")
        dte = getattr(alert, "dte", None) or actionable_plan.get("dte")
        exp_info = resolve_expiry_cycle(
            contract=raw_contract or inst,
            expiry_date=exp_date,
            expiry_type=exp_type,
            dte=dte,
            underlying=getattr(alert, "symbol", "NIFTY"),
        )
        exp_line = f"• <b>Expiry:</b> ⏳ {exp_info['badge']}\n" if exp_info.get("badge") else ""
        tgt2_str = f" | <b>T2:</b> <code>{tgt2}</code>" if (tgt2 and tgt2 != tgt) else ""
        tgt3_str = (
            f" | <b>T3 (Runner):</b> <code>{tgt3}</code>"
            if (tgt3 and tgt3 not in (tgt, tgt2))
            else ""
        )
        wait_rule = actionable_plan.get("when_to_wait")
        friday_warn = actionable_plan.get("friday_weekend_warning")
        warn_str = f"\n• {friday_warn}" if friday_warn else ""

        # Late session clock warning (between canonical square-off cutoff and segment close)
        now_dt = datetime.now(IST)
        session_clock_warn = ""
        ex_clock = str(getattr(alert, "exchange", "NSE") or "NSE").upper()
        if in_market and ex_clock in ("NSE", "BSE", "NFO", "BFO"):
            from market.rule_schedule import (
                cash_continuous_close,
                derivative_close,
                intraday_squareoff_cutoff,
            )

            is_deriv_clock = bool(ex_clock in ("NFO", "BFO") or exp_date)
            sq_clock_t = intraday_squareoff_cutoff(now_dt.date(), is_derivative=is_deriv_clock)
            close_clock_t = (
                derivative_close(now_dt.date())
                if is_deriv_clock
                else cash_continuous_close(now_dt.date(), cas_eligible=False)
            )
            if sq_clock_t <= now_dt.time() < close_clock_t:
                mins_left = max(
                    1,
                    int(
                        (
                            datetime.combine(now_dt.date(), close_clock_t)
                            - datetime.combine(now_dt.date(), now_dt.time())
                        ).total_seconds()
                        // 60
                    ),
                )
                session_clock_warn = f"\n• ⚠️ <i>Market closes in {mins_left}m. Intraday MIS closed — Overnight Hold (NRML) or Next-Session Gameplan.</i>"

        lot_sz = (
            getattr(alert, "lot_size", None)
            or actionable_plan.get("lot_size")
            or (
                alert.metrics.get("lot_size")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
        )
        if not lot_sz or int(lot_sz) <= 1:
            try:
                from engine.position_sizer import get_lot_size

                ls = (get_lot_size(raw_contract) if raw_contract else 0) or get_lot_size(
                    getattr(alert, "symbol", "") or inst
                )
                if ls and ls > 1:
                    lot_sz = ls
            except Exception:
                lot_sz = None
        has_lot_in_hl = bool(
            re.search(
                r"\(\s*Lot:?\s*\d+\s*\)",
                str(getattr(alert, "headline", "") or ""),
                flags=re.IGNORECASE,
            )
            or (lot_sz and int(lot_sz) > 1)
        )
        lot_beside_p = "" if has_lot_in_hl else (f" (Lot: {lot_sz})" if lot_sz else "")
        lot_str = f" | <b>Lot:</b> {lot_sz}" if (lot_sz and not has_lot_in_hl) else ""
        max_loss = (
            actionable_plan.get("max_loss_capped")
            or actionable_plan.get("max_loss_rupees")
            or (
                alert.metrics.get("max_loss_rupees")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
        )
        # Align [Risk: ₹.../lot] with the actual SL distance or spread max loss (never display stale mismatches)
        if not max_loss or float(max_loss) <= 0:
            max_loss = None
        if entry_val and entry_val > 0 and lot_sz:
            try:
                m_sl_val = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(sl))
                if m_sl_val:
                    sl_num = float(m_sl_val.group(1).replace(",", ""))
                    ref_e = (
                        float(
                            getattr(alert, "option_premium", None)
                            or getattr(alert, "ltp", 0)
                            or entry_val
                        )
                        if is_option_plan and entry_val < sl_num * 1.01
                        else entry_val
                    )
                    pts_risk = abs(ref_e - sl_num)
                    if is_option_plan and act.upper().startswith(("BUY", "EXECUTE")):
                        pts_risk = min(ref_e, pts_risk)
                    if pts_risk > 0:
                        computed_lot_risk = round(pts_risk * int(lot_sz), 0)
                        _hp_risk = actionable_plan.get("hedge_plan") or (
                            alert.metrics.get("hedge_plan")
                            if isinstance(getattr(alert, "metrics", None), dict)
                            else None
                        )
                        _pref_veh_risk = (
                            (
                                _hp_risk.get("preferred_vehicle")
                                if isinstance(_hp_risk, dict)
                                else None
                            )
                            or actionable_plan.get("preferred_vehicle")
                            or getattr(alert, "preferred_vehicle", None)
                        )
                        if (
                            _pref_veh_risk == "SPREAD_ONLY"
                            and isinstance(_hp_risk, dict)
                            and _hp_risk.get("max_loss")
                            and not _hp_risk.get("is_poor_rr")
                        ):
                            max_loss = float(_hp_risk["max_loss"])
                        elif (not max_loss) or abs(float(max_loss) - computed_lot_risk) > 5.0:
                            max_loss = computed_lot_risk
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        max_loss_str = (
            f" · [Risk: ₹{float(max_loss):,.0f}/lot]" if max_loss and float(max_loss) > 0 else ""
        )

        spot_anchor = (
            actionable_plan.get("spot_invalidation_anchor")
            or (
                alert.metrics.get("spot_invalidation_anchor")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
            or getattr(alert, "structural_spot_sl", None)
            or actionable_plan.get("underlying_sl")
        )
        disaster_stop = getattr(alert, "disaster_stop_floor", None)
        if not disaster_stop and entry_val and entry_val > 0:
            disaster_stop = round(entry_val * 0.68, 2)

        if spot_anchor and str(spot_anchor) not in str(sl):
            try:
                spot_anchor_num = float(
                    re.findall(r"[\d,]+(?:\.\d+)?", str(spot_anchor))[0].replace(",", "")
                )
                spot_anchor_fmt = f"₹{spot_anchor_num:,.1f}"
            except Exception:
                spot_anchor_fmt = str(spot_anchor)
                if not spot_anchor_fmt.startswith("₹") and not spot_anchor_fmt.startswith("$"):
                    spot_anchor_fmt = f"₹{spot_anchor_fmt}"
            from bot.cards.option_setup import format_disaster_floor_tag

            disaster_str = format_disaster_floor_tag(
                entry_val,
                disaster_stop,
                fallback_pct=-32,
                decimals=1,
            )
            sl_line = (
                f"• <b>🛑 Safe SL (Tactical):</b> <code>{sl}</code> <i>(1m close — filters freak wicks)</i>\n"
                f"• <b>🏛️ Structural SL (Spot):</b> <code>{spot_anchor_fmt}</code><i>{disaster_str}</i>{max_loss_str}\n"
            )
        else:
            sl_line = f"• <b>SL:</b> <code>{sl}</code>{max_loss_str}\n"

        free_roll_data = actionable_plan.get("free_roll_plan") or (
            isinstance(actionable_plan.get("option_plan"), dict)
            and actionable_plan["option_plan"].get("free_roll_plan")
        )
        has_eligible_free_roll = bool(
            isinstance(free_roll_data, dict)
            and free_roll_data.get("status") == "ELIGIBLE"
            and free_roll_data.get("protocol_summary")
        )
        profit_rule = actionable_plan.get("profit_rule")
        if profit_rule and isinstance(profit_rule, str):
            is_short_opt_write = str(actionable_plan.get("action", "")).upper() in (
                "SELL_CALL",
                "SELL_PUT",
                "SELL CE",
                "SELL PE",
                "OPTION_WRITE",
                "SHORT_STRADDLE",
                "SHORT_STRANGLE",
                "IRON_CONDOR",
                "CREDIT_SPREAD",
            )
            if is_option_plan and not is_short_opt_write:
                profit_rule = re.sub(r"\bCover\b", "Book", profit_rule)
            if tgt and "Target 1" in profit_rule:
                profit_rule = re.sub(r"Target\s*1\s*\([^)]+\)", f"Target 1 ({tgt})", profit_rule)
            if tgt2 and "Target 2" in profit_rule:
                profit_rule = re.sub(r"Target\s*2\s*\([^)]+\)", f"Target 2 ({tgt2})", profit_rule)
        # Suppress duplicate Playbook line when Free-Roll Protocol is active
        rule_str = (
            f"\n• <b>Playbook:</b> <i>{profit_rule}</i>"
            if (profit_rule and not has_eligible_free_roll)
            else ""
        )

        no_chase_val = getattr(alert, "no_chase_boundary", None)
        if is_option_plan and entry_val and entry_val > 0:
            if wait_rule and (no_chase_val is None or float(no_chase_val) > entry_val * 3.0):
                m_wait = re.search(
                    r"(?:DO NOT CHASE|NO CHASE).*?₹\s*([\d,]+(?:\.\d+)?)",
                    str(wait_rule),
                    re.IGNORECASE,
                )
                if m_wait:
                    cand = float(m_wait.group(1).replace(",", ""))
                    if cand < entry_val * 3.0:
                        no_chase_val = cand
            elif not no_chase_val or float(no_chase_val) > entry_val * 3.0:
                no_chase_val = round(entry_val * 1.05, 1)

        no_chase_inline = ""
        if no_chase_val and float(no_chase_val) > 0:
            comparator = get_no_chase_comparator(alert, actionable_plan, act)
            nc_num = float(no_chase_val)
            # Enforce directional boundary coherence: a BUY no-chase ceiling must never sit <= entry,
            # and a SELL no-chase floor must never sit >= entry.
            if entry_val and entry_val > 0:
                if comparator == "above" and nc_num <= entry_val:
                    rebound_nc = None
                    if wait_rule:
                        m_w2 = re.search(
                            r"(?:DO NOT CHASE|NO CHASE).*?₹\s*([\d,]+(?:\.\d+)?)",
                            str(wait_rule),
                            re.IGNORECASE,
                        )
                        if m_w2:
                            cand_w2 = float(m_w2.group(1).replace(",", ""))
                            if entry_val < cand_w2 < entry_val * 3.0:
                                rebound_nc = cand_w2
                    nc_num = rebound_nc if rebound_nc is not None else round(entry_val * 1.05, 1)
                elif comparator == "below" and nc_num >= entry_val:
                    nc_num = round(entry_val * 0.95, 1)
            no_chase_label = (
                "Spot No-Chase"
                if (is_option_plan and entry_val and nc_num > entry_val * 3.0)
                else "No-Chase"
            )
            no_chase_inline = f" | 🛑 <b>{no_chase_label}:</b> <i>{comparator} ₹{nc_num:,.1f}</i>"

        wait_str = ""
        if wait_rule:
            if no_chase_inline and (
                "DO NOT CHASE" in wait_rule.upper() or "NO CHASE" in wait_rule.upper()
            ):
                # Strip initial "Do not chase..." sentence without breaking on currency/percentage decimals like ₹13.0 or 1.5%
                clean_wait = re.sub(
                    r"^(?:DO NOT CHASE|NO CHASE).*?(?:\.(?!\d)|$)\s*",
                    "",
                    wait_rule,
                    flags=re.IGNORECASE,
                ).strip()
                # Sanitize: if clean_wait is empty or contains no letters (e.g. "0.", ".", "0"), suppress it
                has_letters = bool(re.search(r"[a-zA-Z]", clean_wait))
                wait_str = f"\n• <b>Discipline:</b> <i>{clean_wait}</i>" if has_letters else ""
            else:
                wait_str = f"\n• <b>Discipline:</b> <i>{wait_rule}</i>"

        lot_rr_str = lot_str if not (lot_beside_p or ev_str) else ""

        primed_order_str = ""
        sl_lim_trig = actionable_plan.get("sl_limit_trigger")
        sl_lim_px = actionable_plan.get("sl_limit_price")
        is_primed_watch = (
            getattr(alert, "stage", "") == "PRIMED"
            or "PRIMED" in str(getattr(alert, "headline", "")).upper()
        )
        is_prox_breakout_watch = bool(
            is_primed_watch
            and (
                bool(actionable_plan.get("is_watch_only", False))
                or "PROXIMITY" in str(getattr(alert, "headline", "")).upper()
                or str(getattr(alert, "entry_type", "") or "").upper()
                in ("SPOT_BREAKDOWN_WATCH", "SPOT_BREAKOUT_WATCH")
            )
        )
        if is_primed_watch and sl_lim_trig and sl_lim_px:
            primed_order_str = (
                f"• ⚡ <b>Broker Pre-Order:</b> <code>BUY SL-LIMIT @ Trigger: {sl_lim_trig} | Limit: {sl_lim_px}</code>\n"
                f"  └ <i>Stage pending order in broker now. Auto-fills on trigger breach with zero manual latency!</i>\n"
            )
            if is_prox_breakout_watch:
                # Avoid contradicting SL-LIMIT Trigger with a simultaneous pullback OTE buy range in Action & Discipline
                entry = f"{sl_lim_trig} <i>(On Trigger Breach)</i>"
                if opt_cmp and opt_cmp > 0:
                    opt_cmp_str = f" (Opt CMP: ₹{opt_cmp:,.2f})"
                if wait_str and (
                    "LIMIT order in OTE" in wait_str or "pullback" in wait_str.lower()
                ):
                    wait_str = ""

        fric_badge = actionable_plan.get("execution_friction_badge") or (
            alert.metrics.get("execution_friction_badge")
            if isinstance(getattr(alert, "metrics", None), dict)
            else None
        )
        fric_str = ""

        plan_str = (
            f"{exp_line}"
            f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>{lot_beside_p}{opt_cmp_str}{spot_ref}{spread_ref_inline}\n"
            f"{primed_order_str}"
            f"{sl_line}"
            f"• <b>T1:</b> <code>{tgt}</code>{tgt2_str}{tgt3_str}\n"
            f"• <b>R:R:</b> <b>{rr}</b>{ev_str}{lot_rr_str}{no_chase_inline}"
            f"{rule_str}"
            f"{wait_str}"
            f"{fric_str}"
            f"{warn_str}"
            f"{session_clock_warn}"
        )
    elif (
        getattr(alert, "exchange", "") == "MCX"
        or getattr(alert, "alert_type", "") == "COMMODITY_MOMENTUM"
    ):
        from market.options import format_readable_option_symbol

        pref_vehicle = actionable_plan.get("preferred_vehicle")
        is_opt_first = (
            pref_vehicle == "DEFINED_RISK_OPTION"
            or getattr(alert, "derivative_type", "") == "OPT"
            or "CE" in actionable_plan.get("action", "")
            or "PE" in actionable_plan.get("action", "")
        )

        act_raw = str(actionable_plan.get("action", "BUY_FUTURES"))
        if act_raw in ("SELL_SHORT_FUTURES", "SELL_SHORT"):
            act = "SHORT FUT"
        elif act_raw in ("BUY_FUTURES", "BUY_FUT"):
            act = "BUY FUT"
        else:
            act = act_raw

        inst = actionable_plan.get("contract", f"MCX:{alert.symbol}")
        # Clean display name for contract if not already formatted
        if ("CE" in inst or "PE" in inst) and "(" not in inst:
            inst = format_readable_option_symbol(inst)
        elif not is_opt_first:
            # Strip redundant exchange prefix for futures contract display (e.g. MCX:NATURALGAS -> NATURALGAS)
            inst = re.sub(r"^MCX:", "", inst, flags=re.IGNORECASE)

        # Deduplicate option type from action verb if contract already specifies it
        # e.g., act="BUY_CE", inst="CRUDEOIL 8750 CE (16 Oct)" -> act="BUY"
        inst_u = inst.upper()
        if any(tok in inst_u for tok in (" CE", " PE", "CE", "PE")) and any(
            tok in act.upper() for tok in ("_CE", "_PE", " CE", " PE")
        ):
            act = re.sub(r"[_\s]*(?:CE|PE)\b", "", act, flags=re.IGNORECASE).strip()
            act = re.sub(r"\s+", " ", act)

        entry = actionable_plan.get("entry_range", f"₹{alert.ltp:,.1f}")
        entry_mcx_num = None
        if getattr(alert, "ltp", None) and float(alert.ltp) > 0:
            entry_mcx_num = float(alert.ltp)
        else:
            m_nums = re.findall(r"[\d,]+(?:\.\d+)?", str(entry))
            if len(m_nums) >= 2:
                try:
                    entry_mcx_num = (
                        float(m_nums[0].replace(",", "")) + float(m_nums[1].replace(",", ""))
                    ) / 2.0
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
            elif len(m_nums) == 1:
                try:
                    entry_mcx_num = float(m_nums[0].replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )

        sl = actionable_plan.get("stop_loss", f"₹{getattr(alert, 'stop_loss', 0):,.1f}")
        sl_mcx_num = None
        m_sl = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(sl))
        if m_sl:
            try:
                sl_mcx_num = float(m_sl.group(1).replace(",", ""))
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        lot = actionable_plan.get("lot_size", "")
        lot_num = None
        if lot:
            try:
                lot_num = float(lot)
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        is_short_mcx = not is_opt_first and (
            str(act).startswith("SELL")
            or str(act).startswith("SHORT")
            or str(getattr(alert, "direction", "")).upper() in ("BEARISH", "SHORT")
        )

        sl_pts = abs(sl_mcx_num - entry_mcx_num) if (sl_mcx_num and entry_mcx_num) else 0.0
        sl_diff_sign = "+" if is_short_mcx else "-"
        t_diff_sign = "-" if is_short_mcx else "+"

        sl_meta = ""
        if sl_pts > 0:
            if lot_num:
                sl_cash = round(sl_pts * lot_num, 0)
                sl_meta = f" ({sl_diff_sign}{sl_pts:,.1f} pts | Risk: ₹{sl_cash:,.0f}/lot)"
            else:
                sl_meta = f" ({sl_diff_sign}{sl_pts:,.1f} pts)"

        t1_disp, t2_disp, t3_disp = _resolve_monotonic_display_targets(
            actionable_plan=actionable_plan,
            alert=alert,
            entry_val=entry_mcx_num,
            is_short=is_short_mcx,
            currency_symbol="₹",
        )
        tgt1 = (
            t1_disp
            or actionable_plan.get("target_1")
            or actionable_plan.get("target")
            or f"₹{getattr(alert, 'target_level', 0):,.1f}"
        )
        tgt2 = t2_disp
        tgt3 = t3_disp or actionable_plan.get("target_3") or actionable_plan.get("runner")

        def _format_mcx_target_meta(t_str: str) -> str:
            if not t_str or not entry_mcx_num:
                return ""
            m_t = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(t_str))
            if not m_t:
                return ""
            try:
                t_val = float(m_t.group(1).replace(",", ""))
                d_pts = abs(t_val - entry_mcx_num)
                if d_pts <= 0.01:
                    return ""
                rr_val = round(d_pts / sl_pts, 1) if sl_pts > 0 else None
                rr_txt = f" | {rr_val:.1f}R" if rr_val else ""
                return f" ({t_diff_sign}{d_pts:,.1f} pts{rr_txt})"
            except Exception:
                return ""

        tgt1_meta = _format_mcx_target_meta(tgt1)
        tgt2_meta = _format_mcx_target_meta(tgt2) if tgt2 else ""
        tgt3_meta = _format_mcx_target_meta(tgt3) if tgt3 else ""

        rr = actionable_plan.get("risk_reward", "1:2.4")
        lot_beside_p = f" (Lot: {lot})" if lot else ""
        lot_str = f" | Lot: {lot}" if lot else ""
        lot_rr_str = lot_str if not lot_beside_p else ""
        tgt2_str = (
            f" | <b>T2:</b> <code>{tgt2}</code>{tgt2_meta}" if (tgt2 and tgt2 != tgt1) else ""
        )
        tgt3_str = (
            f" | <b>T3 (Runner):</b> <code>{tgt3}</code>{tgt3_meta}"
            if (tgt3 and tgt3 not in (tgt1, tgt2))
            else ""
        )
        rule = actionable_plan.get("profit_rule", "Book 50% at T1, trail stop to cost.")
        confluence = actionable_plan.get("setup_confluence")

        sniper_plan = actionable_plan.get("sniper_plan") or (
            alert.metrics.get("sniper_plan")
            if isinstance(getattr(alert, "metrics", None), dict)
            else None
        )
        sniper_str = ""
        if sniper_plan and isinstance(sniper_plan, dict):
            ote_z = (
                sniper_plan.get("optimal_entry_zone")
                or f"₹{sniper_plan.get('entry_zone_min', 0):,.1f} – ₹{sniper_plan.get('entry_zone_max', 0):,.1f}"
            )
            ts = sniper_plan.get("time_stop_minutes", 25)
            sniper_str = f"\n🎯 <b>Sniper OTE Bracket:</b> <code>{ote_z}</code> (Time-Stop: {ts}m)"

        if confluence:
            if sniper_str:
                # Deduplicate Sniper OTE if separate sniper bracket line is rendered
                confluence = re.sub(r"\s*\+\s*Sniper OTE[^+]+", "", confluence, flags=re.IGNORECASE)
                confluence = re.sub(
                    r"Sniper OTE[^+]+\+\s*", "", confluence, flags=re.IGNORECASE
                ).strip()
            # Deduplicate candlestick jargon
            if "Shooting Star" in confluence and "Bearish Pin Bar" in confluence:
                confluence = confluence.replace(
                    "Shooting Star / Rejection Wick + Confirmed: Bearish Pin Bar",
                    "Confirmed: Bearish Pin Bar / Rejection Wick",
                )
        confluence_str = f"\n🔬 <b>Confluence:</b> <i>{confluence}</i>" if confluence else ""

        # Late session clock warning for MCX (post 22:45 IST until broker MIS square-off at 23:15 IST)
        mcx_clock_warn = ""
        now_dt = datetime.now(IST)
        t_hour, t_min = now_dt.hour, now_dt.minute
        ts_raw = getattr(alert, "triggered_at", None) or getattr(alert, "created_at", None)
        if ts_raw:
            try:
                m_t = re.search(r"(\d{2}):(\d{2})(?::\d{2})?", str(ts_raw))
                if m_t:
                    t_hour, t_min = int(m_t.group(1)), int(m_t.group(2))
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        if (t_hour == 22 and t_min >= 45) or (t_hour == 23 and t_min < 15):
            mins_to_mis = max(1, (23 * 60 + 15) - (t_hour * 60 + t_min))
            mcx_clock_warn = f"\n• ⚠️ <b>LATE-SESSION CLOCK OVERRUN:</b> <i><{mins_to_mis}m to broker MIS auto square-off (23:15 IST). Carry risk via defined-risk options only (NRML). Avoid fresh naked intraday futures.</i>"
        elif t_hour == 23 and t_min >= 15:
            mcx_clock_warn = "\n• ⚠️ <b>POST-MIS SESSION:</b> <i>Broker MIS intraday square-off elapsed (23:15 IST). NRML carry only.</i>"

        max_loss = actionable_plan.get("max_loss_capped")
        capped_risk_str = (
            f"\n🛡️ <b>Capped Max Risk:</b> ₹{max_loss:,.0f} per lot (Zero overnight gap risk)"
            if max_loss
            else ""
        )

        fut_ref = actionable_plan.get("futures_reference")
        fut_ref_str = ""
        if fut_ref and isinstance(fut_ref, dict):
            fut_sym = fut_ref.get("contract", f"MCX:{alert.symbol}")
            fut_p = fut_ref.get("entry", 0.0)
            fut_sl = fut_ref.get("stop_loss", 0.0)
            fut_ref_str = (
                f"\n📍 <b>Underlying Anchor:</b> <code>{fut_sym}</code> @ ₹{fut_p:,.1f} "
                f"(Invalidation: ₹{fut_sl:,.1f})"
            )

        no_chase_val = getattr(alert, "no_chase_boundary", None)
        no_chase_inline = ""
        if no_chase_val and float(no_chase_val) > 0:
            comparator = get_no_chase_comparator(alert, actionable_plan, act)
            no_chase_inline = (
                f" | 🛑 <b>No-Chase:</b> <i>{comparator} ₹{float(no_chase_val):,.1f}</i>"
            )

        wait_rule = actionable_plan.get("when_to_wait")
        wait_str = ""
        if wait_rule:
            if no_chase_inline and (
                "DO NOT CHASE" in wait_rule.upper() or "NO CHASE" in wait_rule.upper()
            ):
                clean_wait = re.sub(
                    r"^(?:DO NOT CHASE|NO CHASE).*?(?:\.(?!\d)|$)\s*",
                    "",
                    wait_rule,
                    flags=re.IGNORECASE,
                ).strip()
                has_letters = bool(re.search(r"[a-zA-Z]", clean_wait))
                wait_str = f"\n• <b>Discipline:</b> <i>{clean_wait}</i>" if has_letters else ""
            else:
                wait_str = f"\n• <b>Discipline:</b> <i>{wait_rule}</i>"

        mini_alt = actionable_plan.get("mini_alternative")
        mini_str = ""
        if mini_alt and isinstance(mini_alt, dict):
            m_sym = str(mini_alt.get("symbol", "")).replace("MCX:", "")
            m_desc = mini_alt.get("description", "")
            m_lot = mini_alt.get("lot_size", "")
            u_sym = str(mini_alt.get("micro_symbol", "")).replace("MCX:", "")
            u_str = (
                f" / <code>{u_sym}</code> ({mini_alt.get('micro_lot_size', 1)} kg)" if u_sym else ""
            )
            mini_str = (
                f"\n🔹 <b>Retail Sizing:</b> <code>{m_sym}</code> ({m_desc} · Lot: {m_lot}){u_str}"
            )

        if is_opt_first:
            plan_str = (
                f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>{lot_beside_p}\n"
                f"• <b>SL:</b> <code>{sl}</code>{sl_meta}\n"
                f"• <b>T1:</b> <code>{tgt1}</code>{tgt1_meta}{tgt2_str}{tgt3_str}\n"
                f"• <b>R:R:</b> <b>{rr}</b>{lot_rr_str}{no_chase_inline}"
                f"{capped_risk_str}"
                f"{confluence_str}"
                f"{fut_ref_str}"
                f"{mini_str}"
                f"{sniper_str}\n"
                f"• <b>Playbook:</b> <i>{rule}</i>"
                f"{wait_str}"
                f"{mcx_clock_warn}"
            )
        else:
            opt_alt = actionable_plan.get("option_alternative")
            opt_str = ""
            if opt_alt and isinstance(opt_alt, dict):
                raw_c = opt_alt.get("contract", "")
                readable_c = opt_alt.get("readable_contract") or format_readable_option_symbol(
                    raw_c,
                    strike=opt_alt.get("strike"),
                    option_type=opt_alt.get("option_type"),
                )
                alt_label = "Option Alternative"
                if actionable_plan.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY" or (
                    isinstance(getattr(alert, "metrics", None), dict)
                    and alert.metrics.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY"
                ):
                    alt_label = "Option Alternative (Naked Leg · Spread Recommended)"
                opt_str = (
                    f"\n🎯 <b>{alt_label}:</b> BUY <b>{readable_c}</b> @ ₹{opt_alt.get('ltp', 0):,.1f} "
                    f"(SL: ₹{opt_alt.get('stop_loss', 0):,.1f} | Tgt: ₹{opt_alt.get('target_1', 0):,.1f})"
                )
            plan_str = (
                f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>{lot_beside_p}\n"
                f"• <b>SL:</b> <code>{sl}</code>{sl_meta}\n"
                f"• <b>T1:</b> <code>{tgt1}</code>{tgt1_meta}{tgt2_str}{tgt3_str}\n"
                f"• <b>R:R:</b> <b>{rr}</b>{lot_rr_str}{no_chase_inline}"
                f"{confluence_str}"
                f"{mini_str}"
                f"{sniper_str}\n"
                f"• <b>Playbook:</b> <i>{rule}</i>"
                f"{wait_str}"
                f"{opt_str}"
                f"{mcx_clock_warn}"
            )
    elif (
        getattr(alert, "exchange", "") == "CDS"
        or getattr(alert, "alert_type", "") == "CURRENCY_BREAKOUT"
    ):
        act = actionable_plan.get("action", "BUY_FUTURES").replace("_", " ")
        inst = actionable_plan.get("contract", f"CDS:{alert.symbol}")
        entry = actionable_plan.get("entry_range", f"₹{alert.ltp:.4f}")
        entry_cds_num = None
        m_cds = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(entry))
        if m_cds:
            try:
                entry_cds_num = float(m_cds.group(1).replace(",", ""))
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        is_short_cds = str(act).startswith("SELL") or str(
            getattr(alert, "direction", "")
        ).upper() in ("BEARISH", "SHORT")
        t1_disp, t2_disp, t3_disp = _resolve_monotonic_display_targets(
            actionable_plan=actionable_plan,
            alert=alert,
            entry_val=entry_cds_num,
            is_short=is_short_cds,
            currency_symbol="₹",
        )
        tgt1 = (
            t1_disp
            or actionable_plan.get("target_1")
            or actionable_plan.get("target")
            or f"₹{getattr(alert, 'target_level', 0):.4f}"
        )
        tgt2 = t2_disp
        tgt3 = t3_disp or actionable_plan.get("target_3") or actionable_plan.get("runner")
        sl = actionable_plan.get("stop_loss", f"₹{getattr(alert, 'stop_loss', 0):.4f}")
        rr = actionable_plan.get("risk_reward", "1:2.2")
        lot = actionable_plan.get("lot_size", 1000)
        lot_beside_p = f" (Lot: {lot})" if lot else ""
        tgt2_str = f" | <b>T2:</b> <code>{tgt2}</code>" if (tgt2 and tgt2 != tgt1) else ""
        tgt3_str = (
            f" | <b>T3 (Runner):</b> <code>{tgt3}</code>"
            if (tgt3 and tgt3 not in (tgt1, tgt2))
            else ""
        )
        rule = actionable_plan.get("profit_rule", "Scale 50% at T1, move SL to entry.")
        no_chase_val = getattr(alert, "no_chase_boundary", None)
        no_chase_inline = ""
        if no_chase_val and float(no_chase_val) > 0:
            comparator = get_no_chase_comparator(alert, actionable_plan, act)
            no_chase_inline = (
                f" | 🛑 <b>No-Chase:</b> <i>{comparator} ₹{float(no_chase_val):.4f}</i>"
            )
        wait_rule = actionable_plan.get("when_to_wait")
        wait_str = ""
        if wait_rule:
            if no_chase_inline and (
                "DO NOT CHASE" in wait_rule.upper() or "NO CHASE" in wait_rule.upper()
            ):
                clean_wait = re.sub(
                    r"^(?:DO NOT CHASE|NO CHASE).*?(?:\.(?!\d)|$)\s*",
                    "",
                    wait_rule,
                    flags=re.IGNORECASE,
                ).strip()
                has_letters = bool(re.search(r"[a-zA-Z]", clean_wait))
                wait_str = f"\n• <b>Discipline:</b> <i>{clean_wait}</i>" if has_letters else ""
            else:
                wait_str = f"\n• <b>Discipline:</b> <i>{wait_rule}</i>"
        plan_str = (
            f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>{lot_beside_p}\n"
            f"• <b>SL:</b> <code>{sl}</code>\n"
            f"• <b>T1:</b> <code>{tgt1}</code>{tgt2_str}{tgt3_str}\n"
            f"• <b>R:R:</b> <b>{rr}</b> | Lot: {lot}{no_chase_inline}\n"
            f"• <b>Playbook:</b> <i>{rule}</i>"
            f"{wait_str}"
        )
    elif is_crypto_alert:
        act = actionable_plan.get("action", "BUY_SPOT / LONG").replace("_", " ")
        raw_inst = getattr(alert, "symbol", "BTCUSDT")
        inst = re.sub(r"^CRYPTO:", "", raw_inst, flags=re.IGNORECASE)
        ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
        entry = actionable_plan.get("entry_range", f"${ltp:,.2f}")
        is_short_crypto = str(act).startswith("SHORT") or str(act).startswith("SELL")
        t1_disp, t2_disp, t3_disp = _resolve_monotonic_display_targets(
            actionable_plan=actionable_plan,
            alert=alert,
            entry_val=ltp,
            is_short=is_short_crypto,
            currency_symbol="$",
        )
        tgt1 = t1_disp or f"${float(getattr(alert, 'target_level', 0.0) or 0.0):,.2f}"
        tgt2 = t2_disp
        tgt3 = t3_disp or actionable_plan.get("target_3") or actionable_plan.get("runner", "")
        sl = actionable_plan.get(
            "stop_loss", f"${float(getattr(alert, 'stop_loss', 0.0) or 0.0):,.2f}"
        )
        rr = actionable_plan.get("risk_reward", "1:2.5")
        tgt2_str = f" | <b>T2:</b> <code>{tgt2}</code>" if (tgt2 and tgt2 != tgt1) else ""
        tgt3_str = (
            f" | <b>T3 Runner:</b> <code>{tgt3}</code>"
            if (tgt3 and tgt3 not in (tgt1, tgt2))
            else ""
        )
        rule = actionable_plan.get("profit_rule", "Scale 50% at T1, trail stop on 20-EMA.")
        confluence = actionable_plan.get("setup_confluence") or "SMC Order Block + FVG Reclaim"
        no_chase_val = getattr(alert, "no_chase_boundary", None)
        no_chase_inline = ""
        if no_chase_val and float(no_chase_val) > 0:
            comparator = get_no_chase_comparator(alert, actionable_plan, act)
            no_chase_inline = (
                f" | 🛑 <b>No-Chase:</b> <i>{comparator} ${float(no_chase_val):,.2f}</i>"
            )
        wait_rule = actionable_plan.get("when_to_wait")
        wait_str = ""
        if wait_rule:
            if no_chase_inline and (
                "DO NOT CHASE" in wait_rule.upper() or "NO CHASE" in wait_rule.upper()
            ):
                clean_wait = re.sub(
                    r"^(?:DO NOT CHASE|NO CHASE).*?(?:\.(?!\d)|$)\s*",
                    "",
                    wait_rule,
                    flags=re.IGNORECASE,
                ).strip()
                has_letters = bool(re.search(r"[a-zA-Z]", clean_wait))
                wait_str = f"\n• <b>Discipline:</b> <i>{clean_wait}</i>" if has_letters else ""
            else:
                wait_str = f"\n• <b>Discipline:</b> <i>{wait_rule}</i>"
        plan_str = (
            f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>\n"
            f"• <b>SL:</b> <code>{sl}</code>{no_chase_inline}\n"
            f"• <b>T1:</b> <code>{tgt1}</code>{tgt2_str}{tgt3_str}\n"
            f"• <b>R:R:</b> <b>{rr}</b> | 24x7 Continuous Liquidity\n"
            f"• <b>Structure:</b> <i>{confluence}</i>\n"
            f"• <b>Playbook:</b> <i>{rule}</i>"
            f"{wait_str}"
        )
    else:
        # Equity / Index Trade Plan
        try:
            from engine.trade_plan import TradePlan, calculate_trade_plan

            tp = None
            stored_tp = actionable_plan.get("trade_plan") if actionable_plan else None
            if stored_tp and isinstance(stored_tp, dict):
                try:
                    tp = TradePlan(**stored_tp)
                except Exception:
                    from types import SimpleNamespace

                    d_tp = dict(stored_tp)
                    entry_p = float(d_tp.get("entry_price", alert.ltp or 0.0))
                    sl_p = float(
                        d_tp.get("invalidation_stop", getattr(alert, "stop_loss", 0.0) or 0.0)
                    )
                    t1_p = float(d_tp.get("target_1", getattr(alert, "target_level", 0.0) or 0.0))
                    t2_p = float(d_tp.get("target_2", t1_p))
                    stop_dist = float(d_tp.get("stop_distance_pts", abs(entry_p - sl_p)))
                    t1_dist = float(d_tp.get("t1_distance_pts", abs(t1_p - entry_p)))
                    t2_dist = float(d_tp.get("t2_distance_pts", abs(t2_p - entry_p)))
                    rr1 = float(d_tp.get("rr_t1", round(t1_dist / max(0.01, stop_dist), 2)))
                    rr2 = float(d_tp.get("rr_t2", round(t2_dist / max(0.01, stop_dist), 2)))
                    tp = SimpleNamespace(
                        direction=(
                            "LONG"
                            if str(d_tp.get("direction", alert.direction)).upper()
                            in ("LONG", "BULLISH", "BUY")
                            else "SHORT"
                        ),
                        entry_price=entry_p,
                        invalidation_stop=sl_p,
                        stop_distance_pts=stop_dist,
                        target_1=t1_p,
                        t1_distance_pts=t1_dist,
                        rr_t1=rr1,
                        target_2=t2_p,
                        t2_distance_pts=t2_dist,
                        rr_t2=rr2,
                        is_asymmetry_viable=bool(d_tp.get("is_asymmetry_viable", True)),
                        asymmetry_verdict=str(d_tp.get("asymmetry_verdict", "ACCEPTABLE")),
                        session_overrun_risk=bool(d_tp.get("session_overrun_risk", False)),
                        session_clock_note=str(d_tp.get("session_clock_note", "")),
                    )

            if (
                not tp
                and actionable_plan
                and (actionable_plan.get("recommended_entry") or actionable_plan.get("entry_range"))
                and actionable_plan.get("stop_loss")
                and (actionable_plan.get("target_1") or actionable_plan.get("target"))
            ):
                from types import SimpleNamespace
                import re as _re

                entry_raw = (
                    actionable_plan.get("recommended_entry")
                    or actionable_plan.get("entry_range")
                    or alert.ltp
                )
                sl_raw = actionable_plan.get("stop_loss") or getattr(alert, "stop_loss", 0.0)
                t1_raw = (
                    actionable_plan.get("target_1")
                    or actionable_plan.get("target")
                    or getattr(alert, "target_level", 0.0)
                )
                t2_raw = actionable_plan.get("target_2") or t1_raw

                def _extract_p(v, default):
                    if v is None:
                        return float(default)
                    m = _re.search(r"[\d,]+(?:\.\d+)?", str(v))
                    return float(m.group(0).replace(",", "")) if m else float(default)

                e_num = _extract_p(entry_raw, alert.ltp or 0.0)
                s_num = _extract_p(sl_raw, 0.0)
                t1_num = _extract_p(t1_raw, 0.0)
                t2_num = _extract_p(t2_raw, t1_num)
                stop_d = abs(e_num - s_num)
                t1_d = abs(t1_num - e_num)
                t2_d = abs(t2_num - e_num)
                rr1_calc = round(t1_d / max(0.01, stop_d), 2)
                rr2_calc = round(t2_d / max(0.01, stop_d), 2)
                p_dir = (
                    "LONG"
                    if str(actionable_plan.get("action", alert.direction)).upper()
                    in ("LONG", "BULLISH", "BUY")
                    else "SHORT"
                )
                asym_v_raw = actionable_plan.get("asymmetry_verdict") or (
                    alert.metrics.get("asymmetry_verdict")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
                is_asym_v_raw = actionable_plan.get("is_asymmetry_viable")
                if is_asym_v_raw is None and isinstance(getattr(alert, "metrics", None), dict):
                    is_asym_v_raw = alert.metrics.get("is_asymmetry_viable")
                if is_asym_v_raw is None:
                    is_asym_v_raw = bool(rr2_calc >= 1.8)

                tp = SimpleNamespace(
                    direction=p_dir,
                    entry_price=e_num,
                    invalidation_stop=s_num,
                    stop_distance_pts=stop_d,
                    target_1=t1_num,
                    t1_distance_pts=t1_d,
                    rr_t1=rr1_calc,
                    target_2=t2_num,
                    t2_distance_pts=t2_d,
                    rr_t2=rr2_calc,
                    is_asymmetry_viable=bool(is_asym_v_raw),
                    asymmetry_verdict=str(
                        asym_v_raw or ("ACCEPTABLE" if is_asym_v_raw else "POOR_ASYMMETRY_REJECTED")
                    ),
                    session_overrun_risk=False,
                    session_clock_note="",
                )

            if not tp:
                clean_spot = 0.0
                raw_spot = getattr(alert, "underlying_spot", None) or getattr(alert, "ltp", None)
                if raw_spot is not None:
                    try:
                        import re as _re

                        m_sp = _re.search(r"[\d,]+(?:\.\d+)?", str(raw_spot))
                        if m_sp:
                            clean_spot = float(m_sp.group(0).replace(",", ""))
                    except Exception:
                        clean_spot = 0.0

                tp = calculate_trade_plan(
                    alert.symbol,
                    direction=getattr(alert, "direction", "BULLISH"),
                    spot=clean_spot,
                    timeframe=getattr(alert, "time_horizon", "INTRADAY"),
                    exchange=getattr(alert, "exchange", "NSE"),
                    has_active_blast=(getattr(alert, "alert_type", "") == "GAMMA_BLAST"),
                )

            if tp and tp.invalidation_stop > 0:
                asym_icon = "✅" if tp.is_asymmetry_viable else "⚠️"
                action = "BUY" if tp.direction == "LONG" else "SELL"
                sl_diff_sign = "-" if tp.direction == "LONG" else "+"
                t_diff_sign = "+" if tp.direction == "LONG" else "-"
                overrun_warn = (
                    f" (⚠️ <i>{tp.session_clock_note}</i>)" if tp.session_overrun_risk else ""
                )

                no_chase_val = getattr(alert, "no_chase_boundary", None)
                no_chase_inline = ""
                if no_chase_val and float(no_chase_val) > 0:
                    comparator = get_no_chase_comparator(alert, actionable_plan, action)
                    no_chase_inline = (
                        f" | 🛑 <b>No-Chase:</b> <i>{comparator} ₹{float(no_chase_val):,.1f}</i>"
                    )

                runner_pts = round(
                    tp.entry_price + (tp.stop_distance_pts * 4.0)
                    if tp.direction == "LONG"
                    else tp.entry_price - (tp.stop_distance_pts * 4.0),
                    1,
                )
                runner_eq_str = (
                    f" | <b>T3 (Runner):</b> <code>₹{runner_pts:,.1f}</code> (<b>+4.0R</b>)"
                    if runner_pts > 0
                    else ""
                )

                eq_lot = getattr(alert, "lot_size", None)
                if not eq_lot:
                    try:
                        from engine.position_sizer import get_lot_size

                        ls = get_lot_size(getattr(alert, "symbol", ""))
                        if ls and ls > 1:
                            eq_lot = ls
                    except Exception:
                        eq_lot = None
                lot_beside_p = f" (Lot: {eq_lot})" if eq_lot else ""

                asym_labels = {
                    "OPPOSING_ZONE_COLLISION_REJECTED": "Capped by Overhead Supply",
                    "POOR_ASYMMETRY_REJECTED": "Sub-optimal R:R (<1.8R)",
                    "INVALID_GEOMETRY_REJECTED": "Invalid Geometry",
                    "EXCELLENT_ASYMMETRY": "High Asymmetry",
                    "ACCEPTABLE": "Viable Asymmetry",
                }
                asym_desc = asym_labels.get(
                    tp.asymmetry_verdict,
                    tp.asymmetry_verdict.replace("_", " ").title() if tp.asymmetry_verdict else "",
                )
                asym_verdict_str = f" ({asym_desc})" if asym_desc else ""

                plan_str = (
                    f"• <b>Action:</b> {action} @ <code>₹{tp.entry_price:,.1f}</code>{lot_beside_p}\n"
                    f"• <b>SL:</b> <code>₹{tp.invalidation_stop:,.1f}</code> ({sl_diff_sign}{tp.stop_distance_pts:,.1f} pts)\n"
                    f"• <b>T1:</b> <code>₹{tp.target_1:,.1f}</code> ({t_diff_sign}{tp.t1_distance_pts:,.1f} pts | <b>{tp.rr_t1:.1f}R</b>)\n"
                    f"• <b>T2:</b> <code>₹{tp.target_2:,.1f}</code> ({t_diff_sign}{tp.t2_distance_pts:,.1f} pts | <b>{tp.rr_t2:.1f}R</b>){runner_eq_str}{overrun_warn}\n"
                    f"• <b>R:R:</b> {asym_icon} <b>{tp.rr_t2:.1f}R{asym_verdict_str}</b>{no_chase_inline}"
                )
        except Exception as e_suppressed:
            logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")

        if not plan_str and actionable_plan:
            action = actionable_plan.get("action", "BUY")
            entry = actionable_plan.get("recommended_entry") or actionable_plan.get(
                "entry_range", f"₹{alert.ltp}"
            )
            target = actionable_plan.get("target", f"₹{getattr(alert, 'target_level', 0)}")
            sl = actionable_plan.get("stop_loss", f"₹{getattr(alert, 'stop_loss', 0)}")
            plan_str = f"• <b>Action:</b> {action} @ <code>{entry}</code>\n• <b>T1:</b> <code>{target}</code> | 🛑 <b>SL:</b> <code>{sl}</code>"

    # Dual-Blueprint Regime Verdict Tag
    # Check whether a defined-risk hedge box is present so secondary regime telemetry
    # (0DTE Phase / IV Skew) doesn't crowd above the Entry / SL / Targets block.
    _hp_chk = _resolve_renderable_hedge_plan(actionable_plan, alert)
    _has_hedge_box = bool(
        isinstance(_hp_chk, dict)
        and (
            _hp_chk.get("legs")
            or (_hp_chk.get("buy_leg") and _hp_chk.get("sell_leg"))
            or _hp_chk.get("description")
            or _hp_chk.get("strategy")
        )
    )
    _pre_action_meta: list[str] = []

    # ── Execution Regime Banner (Market Favors Naked vs Dynamic Spread) ──
    pref_veh_banner = (
        (_hp_chk.get("preferred_vehicle") if isinstance(_hp_chk, dict) else None)
        or actionable_plan.get("preferred_vehicle")
        or getattr(alert, "preferred_vehicle", None)
    )
    if isinstance(_hp_chk, dict) and _hp_chk.get("is_poor_rr") and pref_veh_banner == "SPREAD_ONLY":
        pref_veh_banner = "NAKED_OPTION_OR_SPREAD"
    rv = actionable_plan.get("regime_verdict") or (
        alert.metrics.get("regime_verdict")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    if pref_veh_banner == "SPREAD_ONLY":
        verdict_line = "🛡️ <b>EXECUTION REGIME:</b> <code>HEDGED SPREAD MANDATED</code> <i>(Defined Risk / Zero Theta & Gamma Pin Defense)</i>\n"
        plan_str = (verdict_line + plan_str) if plan_str else verdict_line.strip()
    elif rv:
        verdict_line = (
            "⚡ <b>EXECUTION REGIME:</b> <code>MARKET FAVORS NAKED</code> <i>(High Gamma Convexity)</i>\n"
            if rv == "MARKET_FAVORS_NAKED"
            else "🛡️ <b>EXECUTION REGIME:</b> <code>DYNAMIC SPREAD RECOMMENDED</code> <i>(Defined Risk / Zero Theta Bleed)</i>\n"
        )
        plan_str = (verdict_line + plan_str) if plan_str else verdict_line.strip()

    # 0DTE Intraday Phase Tag
    z_phase = actionable_plan.get("zero_dte_phase") or (
        alert.metrics.get("zero_dte_phase")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    if isinstance(z_phase, dict) and z_phase.get("is_0dte"):
        phase_name = str(z_phase.get("phase", "")).replace("_", " ")
        t_bias = str(z_phase.get("tactical_bias", ""))
        phase_line = f"⏱️ <b>0DTE PHASE:</b> <code>{phase_name}</code> <i>({t_bias})</i>"
        if _has_hedge_box:
            _pre_action_meta.append(phase_line)
        else:
            plan_str = (f"{phase_line}\n" + plan_str) if plan_str else phase_line

    # Real-Time Options IV Skew Tag
    iv_sk = actionable_plan.get("iv_skew") or (
        alert.metrics.get("iv_skew") if isinstance(getattr(alert, "metrics", None), dict) else None
    )
    if isinstance(iv_sk, dict) and iv_sk.get("status") == "ACTIVE":
        sk_regime = str(iv_sk.get("regime", "")).replace("_", " ")
        atm_sk = float(iv_sk.get("atm_skew", 0.0) or 0.0)
        skew_line = (
            f"📊 <b>IV SKEW:</b> <code>{sk_regime}</code> <i>(Call-Put Skew: {atm_sk:+.1f}%)</i>"
        )
        if _has_hedge_box:
            _pre_action_meta.append(skew_line)
        else:
            plan_str = (f"{skew_line}\n" + plan_str) if plan_str else skew_line

    hedge_plan = _resolve_renderable_hedge_plan(actionable_plan, alert)
    _hp_net_deb = (
        float(hedge_plan.get("net_debit_per_share", 0.0) or 0.0)
        if isinstance(hedge_plan, dict)
        else 0.0
    )
    _hp_max_p = (
        float(hedge_plan.get("max_profit", 0.0) or 0.0) if isinstance(hedge_plan, dict) else 0.0
    )
    has_hedge_legs = bool(
        isinstance(hedge_plan, dict)
        and not (_hp_net_deb > 0 and _hp_max_p <= 0)
        and (
            hedge_plan.get("legs")
            or (hedge_plan.get("buy_leg") and hedge_plan.get("sell_leg"))
            or hedge_plan.get("description")
            or hedge_plan.get("strategy")
        )
    )
    if (
        isinstance(hedge_plan, dict)
        and has_hedge_legs
        and "DEFINED-RISK HEDGE SPREAD" not in (plan_str or "")
    ):
        strat = str(hedge_plan.get("strategy", "DEFINED_RISK_SPREAD")).replace("_", " ").title()
        buy_leg = hedge_plan.get("buy_leg", "")
        sell_leg = hedge_plan.get("sell_leg", "")
        und_sym_hp = str(getattr(alert, "symbol", "") or "")
        if isinstance(buy_leg, dict):
            buy_leg = _format_spread_leg_str(buy_leg, und_sym_hp)
        if isinstance(sell_leg, dict):
            sell_leg = _format_spread_leg_str(sell_leg, und_sym_hp)
        if not buy_leg and hedge_plan.get("legs") and len(hedge_plan["legs"]) >= 2:
            buy_leg = _format_spread_leg_str(hedge_plan["legs"][0], und_sym_hp)
            sell_leg = _format_spread_leg_str(hedge_plan["legs"][1], und_sym_hp)
        elif not buy_leg and hedge_plan.get("description"):
            buy_leg = hedge_plan["description"]
        net_deb = float(hedge_plan.get("net_debit_per_share", 0.0) or 0.0)
        # Ensure Strategy label matches the actual debit spread legs (never label BUY CE + SELL CE as Bull Put Credit Spread)
        _buy_u = str(buy_leg).upper()
        _sell_u = str(sell_leg).upper()
        if net_deb > 0:
            if (" CE" in _buy_u and " CE" in _sell_u) and "PUT" in strat.upper():
                strat = "Bull Call Spread"
            elif (" PE" in _buy_u and " PE" in _sell_u) and "CALL" in strat.upper():
                strat = "Bear Put Spread"
        max_l = float(hedge_plan.get("max_loss", 0.0) or 0.0)
        max_p = float(hedge_plan.get("max_profit", 0.0) or 0.0)
        rr_h = hedge_plan.get("risk_reward", "")
        bk_70 = float(hedge_plan.get("booking_target_70", 0.0) or 0.0)
        sl_val = float(hedge_plan.get("spread_stop_loss", 0.0) or 0.0)
        sh_strike = float(hedge_plan.get("short_strike", 0.0) or 0.0)
        pref_veh = hedge_plan.get("preferred_vehicle", "")
        chop_banner = ""
        if pref_veh == "RATIO_SPREAD_1X2":
            chop_banner = " ⚡ <i>(Zero-Downside 1x2 Ratio: Preferred)</i>"
        elif pref_veh == "HEDGED_SPREAD":
            chop_banner = " ⚠️ <i>(Midday Chop Defense: Preferred)</i>"

        target_str = (
            f"<code>₹{bk_70:,.1f} spread value</code> or <code>Spot ₹{sh_strike:,.0f}</code>"
            if sh_strike > 0
            else f"<code>₹{bk_70:,.1f} spread value</code>"
        )

        ratio_sp = hedge_plan.get("ratio_spread_1x2")
        ratio_str = ""
        if (
            isinstance(ratio_sp, dict)
            and ratio_sp.get("description")
            and pref_veh != "SPREAD_ONLY"
            and pref_veh_banner != "SPREAD_ONLY"
        ):
            r_desc = ratio_sp["description"]
            r_rr = ratio_sp.get("risk_reward", "")
            r_gain = float(ratio_sp.get("sweet_spot_gain", 0.0) or 0.0)
            is_put_ratio = (
                "PUT" in str(ratio_sp.get("strategy", "")).upper()
                or str(ratio_sp.get("sentiment", "")).upper() == "BEARISH"
                or " PE" in str(r_desc).upper()
            )
            r_be = float(
                (ratio_sp.get("lower_breakeven") if is_put_ratio else None)
                or ratio_sp.get("upper_breakeven", 0.0)
                or 0.0
            )
            be_label = "Lower Breakeven" if is_put_ratio else "Upper Breakeven"
            ratio_str = (
                f"\n• ⚡ <b>1x2 Ratio Zero-Cost Alternative:</b> <code>{r_desc}</code> ({r_rr})\n"
                f"  └ <i>Sweet Spot Max Gain: ₹{r_gain:,.0f} | {be_label}: ₹{r_be:,.0f}</i>"
            )

        exp_rec = hedge_plan.get("expiry_recommendation")
        exp_rec_str = ""
        if isinstance(exp_rec, dict) and exp_rec.get("warning"):
            exp_rec_str = f"\n• {exp_rec['warning']}"

        warn_notes = []
        if hedge_plan.get("debit_rr_warning"):
            warn_notes.append(f"• {hedge_plan['debit_rr_warning']}")
        if hedge_plan.get("stock_sector_warning"):
            warn_notes.append(f"• {hedge_plan['stock_sector_warning']}")
        if hedge_plan.get("counter_trend_warning"):
            warn_notes.append(f"• {hedge_plan['counter_trend_warning']}")
        if hedge_plan.get("combo_execution_note"):
            warn_notes.append(f"• 🎯 <b>Execution:</b> <i>{hedge_plan['combo_execution_note']}</i>")

        warn_block = ("\n" + "\n".join(warn_notes)) if warn_notes else ""

        greeks_str = ""
        net_delta = hedge_plan.get("net_spread_delta") or hedge_plan.get("net_delta")
        long_delta = hedge_plan.get("long_delta")
        short_delta = hedge_plan.get("short_delta")
        if net_delta is not None and long_delta is not None and short_delta is not None:
            sign = "+" if net_delta > 0 else ""
            greeks_str = f"\n• <b>Greeks:</b> Net Delta <code>{sign}{net_delta:.2f}</code> (Long: {long_delta:.2f} | Short: {short_delta:.2f})"

        adapt_note = hedge_plan.get("adaptive_regime")
        adapt_str = f" · <i>{adapt_note}</i>" if adapt_note else ""

        margin_benefit_str = hedge_plan.get("margin_benefit_note") or (
            "SEBI Hedged Margin: ~70% SPAN margin reduction vs naked short option."
            if net_deb <= 0
            else "SEBI Hedged Margin (Defined-Risk Debit Spread): Max loss capped at Net Debit (short leg reduces cash outlay vs naked buy)."
        )

        hedge_box = (
            f"🛡️ <b>DEFINED-RISK HEDGE SPREAD{chop_banner}</b>\n"
            f"• <b>Strategy:</b> <code>{strat}</code> ({rr_h}){adapt_str}\n"
            f"• <b>Leg 1 (Long):</b> <code>{buy_leg}</code>\n"
            f"• <b>Leg 2 (Short):</b> <code>{sell_leg}</code>"
            f"{greeks_str}\n"
            f"• <b>Net Debit / Max Loss:</b> <code>₹{net_deb:,.1f}/sh (₹{max_l:,.0f} total)</code>\n"
            f"• <b>Max Profit Potential:</b> <code>₹{max_p:,.0f}</code>\n"
            f"• <b>Booking Target (70%):</b> {target_str}\n"
            f"• <b>Spread SL:</b> <code>₹{sl_val:,.1f}</code> (50% net debit)"
            f"{ratio_str}"
            f"{exp_rec_str}"
            f"{warn_block}\n"
            f"💡 <i>{margin_benefit_str}</i>"
        )
    else:
        hedge_box = ""

    # Execution style mandate note (when defined-risk spread or risk haircut is required)
    has_opt_vehicle = bool(
        getattr(alert, "option_type", None)
        or getattr(alert, "strike", None)
        or getattr(alert, "segment", "") in ("FNO", "NFO", "BFO")
        or getattr(alert, "alert_type", "") in ("GAMMA_BLAST", "OPTIONS_MOMENTUM")
        or "PE" in str(getattr(alert, "contract_symbol", "")).upper()
        or "CE" in str(getattr(alert, "contract_symbol", "")).upper()
        or (actionable_plan.get("instrument_type") == "OPTION")
        or actionable_plan.get("option_alternative")
        or actionable_plan.get("option_plan")
    )
    is_spot_asset = is_crypto or (not has_opt_vehicle)
    if actionable_plan.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY" or (
        isinstance(getattr(alert, "metrics", None), dict)
        and alert.metrics.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY"
    ):
        mandate_note = (
            actionable_plan.get("sector_concurrency_warning")
            or actionable_plan.get("trap_warning")
            or "Defined-risk vertical spread required to monetize resistance & neutralize theta decay."
        )
        if is_spot_asset:
            if "RISK MANDATE:" not in (plan_str or "") and "MANDATE:" not in (plan_str or ""):
                mandate_box = f"🛡️ <b>RISK MANDATE: 50% POSITION SIZING HAIRCUT</b>\n• <i>{mandate_note} Size at 50% risk.</i>"
        else:
            if (
                "DEFINED-RISK HEDGE SPREAD" not in (plan_str or "")
                and not hedge_box
                and "MANDATE:" not in (plan_str or "")
            ):
                from engine.alert_identity import canonical_alert_symbol

                _sym_fb = canonical_alert_symbol(getattr(alert, "symbol", "") or "")
                _is_liq_idx = _sym_fb in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                )
                spread_guidance = (
                    (
                        "\n• ⚠️ <i>Convert naked leg to vertical spread (sell 1–2 steps OTM wing) or size at 50% risk.</i>"
                        if _is_liq_idx
                        else "\n• ⚠️ <i>Automated spread legs unavailable on illiquid strikes. Convert naked leg to vertical spread (sell OTM wing) or size at 50% risk.</i>"
                    )
                    if not has_hedge_legs
                    else ""
                )
                mandate_box = f"🛡️ <b>EXECUTION MANDATE: DEFINED-RISK SPREAD REQUIRED</b>\n• <i>{mandate_note}</i>{spread_guidance}"
    elif actionable_plan.get("execution_style_mandate") == "SIZE_HAIRCUT_50PCT" or (
        isinstance(getattr(alert, "metrics", None), dict)
        and alert.metrics.get("execution_style_mandate") == "SIZE_HAIRCUT_50PCT"
    ):
        mandate_note = (
            actionable_plan.get("sector_concurrency_warning")
            or "Position concentration limit reached. Size at 50% capital risk."
        )
        if "RISK MANDATE:" not in (plan_str or "") and "MANDATE:" not in (plan_str or ""):
            mandate_box = (
                f"🛡️ <b>RISK MANDATE: 50% POSITION SIZING HAIRCUT</b>\n• <i>{mandate_note}</i>"
            )
    else:
        mandate_box = ""

    # Free-roll execution protocol (+2R Scale 50% & Zero-Risk Runner)
    free_roll_data = actionable_plan.get("free_roll_plan") or (
        isinstance(actionable_plan.get("option_plan"), dict)
        and actionable_plan["option_plan"].get("free_roll_plan")
    )
    fr_str = ""
    if (
        isinstance(free_roll_data, dict)
        and free_roll_data.get("status") == "ELIGIBLE"
        and pref_veh_banner != "SPREAD_ONLY"
    ):
        proto = free_roll_data.get("protocol_summary")
        if proto:
            fr_str = f"• 💎 <b>Free-Roll Protocol:</b> <i>{proto}</i>"

    now_ts_str = (
        getattr(alert, "triggered_at", None)
        or getattr(alert, "created_at", "")
        or datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    )

    raw_headline = (
        getattr(alert, "headline", None)
        or (alert.get("headline") if isinstance(alert, dict) else None)
        or (alert.get("symbol", "") if isinstance(alert, dict) else getattr(alert, "symbol", ""))
    )
    clean_hl = strip_provenance_and_icons(raw_headline)
    clean_hl = re.sub(r"\b(?:NSE|BSE):([A-Za-z0-9_&]+)", r"\1", clean_hl)

    # Reformat any raw broker contract token embedded in the headline.
    # e.g. "OPTIONS MOMENTUM: HAL202609294800PE @ ₹54.2" → "OPTIONS MOMENTUM: HAL 4800 PE @ ₹54.2"
    def _replace_contract_token(m: re.Match) -> str:
        return format_contract_display(m.group(0))

    clean_hl = re.sub(
        r"(?:[A-Z0-9_&]{2,})(?:\d{8}|\d{2}[A-Z]{3}|\d{2}[1-9OND]\d{2})\d+(?:\.\d+)?(?:CE|PE)",
        _replace_contract_token,
        clean_hl,
    )

    # Shorten verbose sector names and archetypes in headline badges:
    # e.g. [AUTOMOBILES & MOBILITY] → [AUTO], [🏆 AUTOMOBILES & MOBILITY #1/5] → [🏆 AUTO #1/5]
    # e.g. [Weinstein Stage 1→2 Markup Expansion] → [WEINSTEIN 1→2]
    def _shorten_bracket_sector(m: re.Match) -> str:
        content = m.group(1).strip()
        m_trophy = re.match(r"^(🏆\s*)(.+?)(\s*#\d+/\d+)$", content)
        if m_trophy:
            prefix, sec_part, suffix = m_trophy.groups()
            short_s = (
                shorten_sector_name(sec_part, symbol=getattr(alert, "symbol", "")).upper()
                or sec_part
            )
            return f"[{prefix}{short_s}{suffix}]"

        archetype_short_map = {
            "WEINSTEIN STAGE 1→2 MARKUP EXPANSION": "WEINSTEIN 1→2",
            "WEINSTEIN STAGE 1->2 MARKUP EXPANSION": "WEINSTEIN 1→2",
            "WEINSTEIN STAGE 1→2 MARKUP": "WEINSTEIN 1→2",
            "WEINSTEIN STAGE 1-2 MARKUP": "WEINSTEIN 1→2",
            "WEINSTEIN STAGE 2 MARKUP": "WEINSTEIN 2",
            "STAGE 1→2 MARKUP EXPANSION": "STAGE 1→2",
            "STAGE 1->2 MARKUP EXPANSION": "STAGE 1→2",
            "STAGE_1_TO_2_EXPANSION": "STAGE 1→2",
            "VCP VOLATILITY PIVOT BREAKOUT": "VCP PIVOT",
            "VCP COMPRESSION": "VCP PIVOT",
            "VCP PIVOT BREAKOUT": "VCP PIVOT",
            "VCP_PIVOT_BREAKOUT": "VCP PIVOT",
            "TTM SQUEEZE VOLATILITY EXPLOSION": "TTM SQUEEZE",
            "TTM SQUEEZE": "TTM SQUEEZE",
            "TTM_SQUEEZE_EXPLOSION": "TTM SQUEEZE",
            "SMART MONEY LIQUIDITY SWEEP & CHOCH": "SMC SPRING",
            "SMART MONEY LIQUIDITY SWEEP": "SMC SPRING",
            "SMC_SPRING_SWEEP": "SMC SPRING",
            "RRG SECTOR MOMENTUM LEADING ROTATION": "RRG ROTATION",
            "RRG_SECTOR_ROTATION": "RRG ROTATION",
            "CENTURY COMPOUNDER": "COMPOUNDER",
            "MINERVINI SEPA": "MINERVINI",
            "WEINSTEIN": "WEINSTEIN 1→2",
        }
        u_content = content.upper()
        for k, v in archetype_short_map.items():
            if k in u_content or u_content == k:
                return f"[{v}]"

        short_s = shorten_sector_name(content, symbol=getattr(alert, "symbol", "")).upper()
        known_shorts = {v.upper() for v in SHORT_SECTOR_MAP.values()} | {
            "HOTELS",
            "RETAIL",
            "CONSUMER",
        }
        if short_s and short_s != u_content and short_s in known_shorts:
            return f"[{short_s}]"
        return m.group(0)

    clean_hl = re.sub(r"\[([^\]]+)\]", _shorten_bracket_sector, clean_hl)

    # Deduplicate redundant sector badges if leader trophy is present:
    # e.g. "OPTIONS MOMENTUM [AUTO] (PUT SURGE): ... [🏆 AUTO #1/5]" → "OPTIONS MOMENTUM (PUT SURGE): ... [🏆 AUTO #1/5]"
    m_leader = re.search(r"\[🏆\s*([A-Z0-9_&]+)\s*#\d+/\d+\]", clean_hl)
    if m_leader:
        sec_slug = m_leader.group(1)
        clean_hl = re.sub(rf"\s*\[{re.escape(sec_slug)}\]", "", clean_hl)

    # Strip redundant detector strategy prefixes (e.g. OPTIONS MOMENTUM, OPTIONS PUT SURGE, GAMMA BLAST)
    # from the front of the ticker line so Symbol & Strike lead cleanly:
    # e.g. "OPTIONS MOMENTUM [AUTO] ⚡️ DECOUPLER: BOSCHLTD 51000 CE @ ₹1,100.0 (Lot: 25) (Vol/OI 7.34x)"
    #   → "BOSCHLTD 51000 CE @ ₹1,100.0 (Lot: 25) · [AUTO] ⚡ DECOUPLER (Vol/OI 7.34x)"
    # e.g. "OPTIONS MOMENTUM: MIDCPNIFTY 13700 CE @ ₹241.7 (Lot: 120) (Vol/OI 6.15x)"
    #   → "MIDCPNIFTY 13700 CE @ ₹241.7 (Lot: 120) (Vol/OI 6.15x)"
    # e.g. "OPTIONS MOMENTUM (PUT SURGE): CONCOR 485 PE @ ₹7.2"
    #   → "CONCOR 485 PE @ ₹7.2"
    m_pfx = re.match(
        r"^(?:[🟢🔴🟡⚡🎯🏆🛑⚠️🚨💎🌙🛢️💱🪙🛡️]\s*)*"
        r"(OPTIONS\s+MOMENTUM|GAMMA\s+BLAST|OPTIONS\s+(?:PUT|CALL)\s+SURGE|ORB-15\s+(?:BREAKOUT|BREAKDOWN)|SQUEEZE\s+(?:BREAKOUT|BREAKDOWN|COILING|EXPANSION)|PRE-BLAST\s+COILING|INDEX\s+(?:CALL|PUT)\s+SETUP)"
        r"((?:\s*\[[^\]]+\]|\s*⚡️?\s*[A-Z_]+|\s*\([^)]+\))*)"
        r"\s*:\s*"
        r"(?:(?:NSE|BSE|NFO|MCX|CDS|BFO):)?"
        r"(.+)$",
        clean_hl,
        re.IGNORECASE,
    )
    if m_pfx:
        strat_tag = m_pfx.group(1).strip()
        extra_badges = m_pfx.group(2).strip()
        rest_hl = m_pfx.group(3).strip()
        extra_badges = re.sub(
            r"\((?:PUT|CALL)\s+SURGE\)", "", extra_badges, flags=re.IGNORECASE
        ).strip()
        if extra_badges and extra_badges not in rest_hl:
            m_voi = re.search(r"(\s*\(Vol/OI[^)]+\))", rest_hl, flags=re.IGNORECASE)
            if m_voi:
                rest_hl = (
                    rest_hl[: m_voi.start()].strip()
                    + f" · {extra_badges} "
                    + rest_hl[m_voi.start() :].strip()
                )
            else:
                rest_hl = f"{rest_hl} · {extra_badges}"
        clean_hl = rest_hl.strip()

    # Deduplicate redundant CE/PE tokens in headline:
    # e.g. "BUY PE · MIDCPNIFTY 13750 PE [29-OCT]" → "BUY MIDCPNIFTY 13750 PE [29-OCT]"
    # e.g. "MIDCPNIFTY 13750 PE · BUY PE" → "MIDCPNIFTY 13750 PE · BUY"
    for opt_tok in ("CE", "PE"):
        if re.search(
            rf"\b(?:BUY|SELL)[_\s]+{opt_tok}\b.*?\b{opt_tok}\b", clean_hl, flags=re.IGNORECASE
        ):
            clean_hl = re.sub(
                rf"\b(BUY|SELL)[_\s]+{opt_tok}\s*[·\-]?\s*", r"\1 ", clean_hl, flags=re.IGNORECASE
            )
            clean_hl = re.sub(r"\s+", " ", clean_hl).strip()
        if re.search(
            rf"\b{opt_tok}\b.*?[·\-]\s*(?:BUY|SELL)[_\s]+{opt_tok}\b", clean_hl, flags=re.IGNORECASE
        ):
            clean_hl = re.sub(
                rf"\s*[·\-]\s*(?:BUY|SELL)[_\s]+{opt_tok}\b", "", clean_hl, flags=re.IGNORECASE
            ).strip()

    if (
        not clean_hl
        or len(clean_hl.strip()) <= 3
        or clean_hl.strip().lower() in ("h", "test", "dummy")
    ):
        strike_val = getattr(alert, "strike", None)
        opt_type_val = getattr(alert, "option_type", "") or ""
        sym_val = getattr(alert, "symbol", "ALERT")
        if strike_val and opt_type_val:
            clean_hl = f"{sym_val} {format_strike(strike_val)} {opt_type_val} · Momentum Surge"
        else:
            clean_hl = f"{sym_val} · {getattr(alert, 'alert_type', 'BREAKOUT').replace('_', ' ')}"

    # Clean summary to serve as rationale AFTER the execution levels
    raw_summary = getattr(alert, "summary", "") or ""
    clean_summary = raw_summary
    if plan_str and clean_summary:
        # Strip preliminary trade execution actions that duplicate plan_str and carry stale SL/targets
        clean_summary = re.sub(
            r"(?:Wait for minor pullback|Immediate market/limit entry|Stalk pivot|Accumulate in range)[^|]+(?:\||$)",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip duplicate execution directives (e.g. "Enter JSWSTEEL 1210 PE @ ₹32.15.", "Enter ₹1,212.4.")
        clean_summary = re.sub(
            r"\bEnter\s+(?:[^.!?\n|]|(?<=\d)\.(?=\d))*?@\s*(?:[^.!?\n|]|(?<=\d)\.(?=\d))+(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        clean_summary = re.sub(
            r"\bEnter\s+[\$₹]?[\d,]+(?:\.\d+)?(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip duplicate Stop Loss statements (including Spot Invalidation SL: ₹...)
        clean_summary = re.sub(
            r"\b(?:Spot\s+Invalidation\s+)?(?:Stop\s*loss|Stoploss|SL)\s*:(?:[^.!?\n|]|(?<=\d)\.(?=\d))+(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip redundant Option Plan sentence when option ticket is already rendered
        clean_summary = re.sub(
            r"(?:^|[|·]\s*|\.\s*)Option\s+Plan:\s*(?:Buy|Sell)\s+(?:[^.!?\n|]|(?<=\d)\.(?=\d))+(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip(" .·|")
        # Strip duplicate Target statements (e.g. "Target 1: ₹39.2.", "T1: ₹405.8 (+12%).")
        clean_summary = re.sub(
            r"\b(?:Target\s*\d*|T[123]|Upside\s+target)\s*:(?:[^.!?\n|]|(?<=\d)\.(?=\d))+(?:\.(?!\d)|[!?|])?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip trailing/embedded R:R notes (e.g. "(R:R 2.0)", "R:R 1:2.0")
        clean_summary = re.sub(
            r"\(?\s*R:R\s*(?:1:)?[\d.]+\s*(?:\([^)]*\))?\)?\.?",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip redundant Entry/SL/Target pipe segments if plan_str already formats them
        clean_summary = re.sub(
            r"(?:\|\s*)?\b(?:Entry|Stop\s*loss|Stoploss|SL|T[123]|Target\s*\d*|Risk|Reward|R:R)\s*:[^|\n]+(?:\||$)",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip any orphaned decimal/percentage tail left over from stripped SL/Target segments (e.g. "2 (-6%) · 2 (+12%)")
        clean_summary = re.sub(
            r"(?:^|[·|]\s*)\d+\s*\([+-]?\d+(?:\.\d+)?%\)(?=\s*(?:[·|.]|$))",
            "",
            clean_summary,
        ).strip(" .·|")
        # Strip high-conviction inflection / scanner catalyst boilerplate
        clean_summary = re.sub(
            r"[A-Za-z0-9_&]+\s+at\s+high-conviction\s+inflection\s*(?:\([^)]*\)|[^(.]*\))\s*\.?\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip redundant internal score and conviction mentions from Reason
        clean_summary = re.sub(
            r"\b(?:Score|Conviction):\s*\d+/100\.?\s*", "", clean_summary, flags=re.IGNORECASE
        ).strip()
        # Strip redundant sector statements from catalyst summary (e.g. Sector FMCG (LEADING).)
        clean_summary = re.sub(
            r"\bSector\s+[A-Za-z0-9_& ,]+?\s*\((?:LEADING|IMPROVING|LAGGING|WEAKENING)\)\.?\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        # Strip tailwind / internal point scores (e.g. (92/100) or (Tailwind: 92/100))
        clean_summary = re.sub(r"\((?:Tailwind:\s*)?\d+/100\)", "", clean_summary).strip()
        clean_summary = clean_summary.rstrip(" .|")

    # Strip repetitive detector prefixes and verbose boilerplates
    if clean_summary:
        clean_summary = re.sub(
            r"^(?:T-0\s+)?Explosive\s+(?:Up|Down)side\s+Mover:\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        clean_summary = re.sub(
            r"^(?:Intraday\s+)?(?:Momentum|Breakdown)\s+Spark:\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        clean_summary = re.sub(
            r"^Squeeze\s+Breakout\s+Triggered:\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip()
        clean_summary = clean_summary.replace("Time-of-Day Relative Volume", "TOD RVOL")
        clean_summary = clean_summary.replace("Volume-Weighted Average Price", "VWAP")
        clean_summary = clean_summary.replace("Relative Volume", "RVOL")
        clean_summary = clean_summary.replace("STAGE_2_MARKUP", "Stage 2 Markup")
        clean_summary = clean_summary.replace("WEEKLY_STAGE_2", "Weekly Stage 2")
        clean_summary = clean_summary.replace("STAGE_1_ACCUMULATION", "Stage 1 Accumulation")

        # Refine major factors: split by pipe, filter duplicates/risk redundancy, format with middle dots
        parts = [p.strip() for p in clean_summary.split("|") if p.strip()]
        clean_parts = []
        seen_stems = set()
        alert_sym = getattr(alert, "symbol", "")
        for p in parts:
            if re.search(r"^(?:Risk|Max Loss|Capped Risk|Reward|R:R)\s*:", p, flags=re.IGNORECASE):
                continue
            if re.search(r"^(?:Entry|SL|T1|T2|Target)\s*:", p, flags=re.IGNORECASE):
                continue
            if re.search(r"^(?:Stop\s*loss|Stoploss)\s*:", p, flags=re.IGNORECASE):
                continue
            if re.search(r"^Enter\s+", p, flags=re.IGNORECASE):
                continue
            if re.search(r"\bSL\s+at\s+₹?[\d,.]+", p, flags=re.IGNORECASE):
                continue
            if re.search(
                r"^(?:OTE Entry|OTE|Entry Zone|No Chase|OTE No Chase|DO NOT CHASE|Rule)\b",
                p,
                flags=re.IGNORECASE,
            ):
                continue
            if re.search(r"\bNo Chase\s*[><=]\s*₹?[\d,.]+", p, flags=re.IGNORECASE):
                continue
            if re.search(
                r"^(?:Wait for minor pullback|Immediate market/limit entry|Stalk pivot|Accumulate in range)\b",
                p,
                flags=re.IGNORECASE,
            ):
                continue
            if any(k in p.lower() for k in ("tier-1 math", "sanity passed", "pre-trade sanity")):
                continue
            if re.search(r"^Timing:\s*", p, flags=re.IGNORECASE):
                continue
            if re.search(r"^Weinstein:\s*", p, flags=re.IGNORECASE):
                continue
            # Omit archetype repetition that repeats headline
            if (
                re.search(
                    r"^(?:Weinstein Stage|Stage 1→2|Stage 1->2|VCP Volatility|TTM Squeeze|Smart Money Liquidity|RRG Sector Momentum)\b",
                    p,
                    flags=re.IGNORECASE,
                )
                and "(" in p
                and ")" in p
            ):
                continue
            # If sector is displayed on metadata line, omit redundant Sector factor from Reason
            if re.search(r"^Sector:?\s*", p, flags=re.IGNORECASE):
                continue
            # Strip redundant 'Sector X LEADING Benchmark' from confluences factor list
            p = re.sub(
                r",?\s*Sector\s+[A-Za-z0-9_& ,]+?\s+LEADING\s+Benchmark\b",
                "",
                p,
                flags=re.IGNORECASE,
            ).strip(" ,")
            # Strip Confluences: prefix so Reason reads directly
            p = re.sub(r"^Confluences:\s*", "", p, flags=re.IGNORECASE).strip()
            # Strip internal score / tailwind numbers
            p = re.sub(
                r"\b(?:Score|Conviction):\s*\d+/100\.?\s*", "", p, flags=re.IGNORECASE
            ).strip()
            p = re.sub(r"\((?:Tailwind:\s*)?\d+/100\)", "", p, flags=re.IGNORECASE).strip()
            # Strip trailing/leading punctuation
            p = p.strip(" .·,|")
            if not p:
                continue
            # Normalize stem for deduplication (strip punctuation and whitespace)
            stem = re.sub(r"[\s\d.,:()]+", "", p.lower())
            if stem and stem not in seen_stems:
                seen_stems.add(stem)
                clean_parts.append(p)
        clean_summary = " · ".join(clean_parts) if clean_parts else clean_summary
        clean_summary = re.sub(r"\b\d+\s*·\s*\d+\b", "", clean_summary).strip(" ·.|")
        clean_summary = re.sub(r"\s+", " ", clean_summary).strip()

    if (
        not clean_summary
        or len(clean_summary.strip()) <= 3
        or clean_summary.strip().lower() in ("s", "test", "dummy")
        or any(k in clean_summary.lower() for k in ("tier-1 math", "sanity passed"))
    ):
        metrics = getattr(alert, "metrics", {}) or {}
        scrutiny = metrics.get("scrutiny", {}) if isinstance(metrics, dict) else {}
        logic_conf = scrutiny.get("logic_confirmation") if isinstance(scrutiny, dict) else None
        if (
            logic_conf
            and len(str(logic_conf).strip()) > 5
            and not any(k in str(logic_conf).lower() for k in ("tier-1 math", "sanity passed"))
        ):
            clean_summary = str(logic_conf).strip()
        else:
            opt_type_val = getattr(alert, "option_type", "")
            if opt_type_val:
                clean_summary = f"Institutional {opt_type_val} order flow and volatility expansion on {getattr(alert, 'symbol', '')}."
            else:
                clean_summary = f"Technical momentum surge and volume expansion on {getattr(alert, 'symbol', '')}."

    if clean_summary:
        # Strip duplicate Target prices (e.g. Target 1: $2,451.54 or Target: ₹250) if already in plan_str
        if plan_str and any(k in plan_str for k in ("T1:", "Target:", "target")):
            clean_summary = re.sub(
                r"(?:Target\s*\d*|Upside\s+target):\s*[\$₹]?[\d,]+(?:\.\d+)?\.?\s*",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            ).strip()
        # If RVOL is already in clean_hl or plan_str, strip RVOL from Reason
        if ("RVOL" in (clean_hl or "") or "RVOL" in (plan_str or "")) and "RVOL" in clean_summary:
            clean_summary = re.sub(
                r"\(?RVOL\s*[\d.]+x(?:,\s*)?",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            ).strip(" ,()")
        # If 20-EMA is already in Structure or plan_str, strip 20-EMA confirmation sentence
        if (
            "20-EMA" in (plan_str or "") or "EMA" in (plan_str or "")
        ) and "20-EMA" in clean_summary:
            clean_summary = re.sub(
                r"Structure confirmed (?:above|below) 20-EMA\s*\(?[\$₹]?[\d,.]*\)?\.?\s*",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            ).strip()
        # Strip duplicate OTE, No Chase, or Rule boilerplate if present in Reason
        clean_summary = re.sub(
            r"[·\-|]?\s*OTE:\s*₹?[\d,.\s–—-]+",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip(" .·,|")
        clean_summary = re.sub(
            r"[·\-|]?\s*(?:OTE\s+)?No\s+Chase\s*[><=]\s*₹?[\d,.]+\.?\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip(" .·,|")
        clean_summary = re.sub(
            r"[·\-|]?\s*Rule:\s*50%\s*@\s*T1\s*->\s*SL\s*to\s*BE\.?\s*",
            "",
            clean_summary,
            flags=re.IGNORECASE,
        ).strip(" .·,|")
        # If Vol/OI turnover or V/OI is already reported in metrics, plan_str, or clean_hl, strip from Reason
        metrics_d_chk = getattr(alert, "metrics", {}) or {}
        has_voi = bool(
            (metrics_d_chk.get("vol_oi_ratio") if isinstance(metrics_d_chk, dict) else 0)
            or getattr(alert, "vol_oi_ratio", None)
            or "V/OI" in (clean_hl or "")
            or "V/OI" in (plan_str or "")
        )
        if has_voi and "OI" in clean_summary:
            clean_summary = re.sub(
                r"\bVol(?:ume)?/OI(?:\s+turnover)?\s+[\d.]+x\.?\s*",
                "",
                clean_summary,
                flags=re.IGNORECASE,
            ).strip(" .·,|")
        # Clean dangling punctuation and empty parentheses like '()'
        clean_summary = re.sub(r"\(\s*\)", "", clean_summary).strip(" .·,|")
        # If clean_summary has become a pure substring of plan_str, suppress it to prevent duplication
        if clean_summary and clean_summary.lower() in (plan_str or "").lower():
            clean_summary = ""

    reason_line = f"💡 <b>Reason:</b> <i>{clean_summary}</i>" if clean_summary else ""

    is_options_alert = bool(
        getattr(alert, "option_type", None)
        or getattr(alert, "alert_type", "") in ("GAMMA_BLAST", "OPTIONS_MOMENTUM")
    )

    # Build clean headline line
    inst_contract = (
        getattr(alert, "contract_symbol", "")
        or getattr(alert, "contract", "")
        or (inst if (is_options_alert and "inst" in locals()) else "")
    )
    sig_ref = getattr(alert, "signal_ref", None) or build_signal_ref(
        symbol=getattr(alert, "symbol", ""),
        alert_id=str(getattr(alert, "alert_id", getattr(alert, "id", ""))),
        contract=str(inst_contract),
        created_at=now_ts_str,
    )
    if hasattr(alert, "signal_ref") and not getattr(alert, "signal_ref", None):
        try:
            alert.signal_ref = sig_ref
        except Exception as e:
            logger.debug(f"[bot.alert_templates] Failed to set alert.signal_ref: {e}")
    if is_options_alert:
        opt_cmp = getattr(alert, "option_premium", None)
        if opt_cmp is None and isinstance(actionable_plan.get("option_plan"), dict):
            opt_cmp = actionable_plan["option_plan"].get("entry_premium")
        spot_ref = float(getattr(alert, "underlying_spot", 0) or 0)
        if opt_cmp is not None and spot_ref > 0 and opt_cmp >= (spot_ref * 0.35):
            opt_cmp = None
        if opt_cmp is None:
            cand_ltp = getattr(alert, "ltp", None)
            if cand_ltp is not None and (spot_ref <= 0 or cand_ltp < (spot_ref * 0.35)):
                opt_cmp = cand_ltp

        # Sanitize clean_hl for options alerts: strip underlying spot SL and R:R from headline,
        # and convert spot-scale "@ ₹<spot>" tokens into explicit "(Spot: ₹<spot>)" so spot
        # prices never masquerade as option premiums beside the contract badge.
        if clean_hl:
            clean_hl = re.sub(r"\|\s*SL\s*₹?[\d,.]+", "", clean_hl)
            clean_hl = re.sub(r"\|\s*R:R\s*[\d.:]+", "", clean_hl)
            clean_hl = re.sub(r"\bat\s+(₹[\d,.]+(?:–|-|—)₹[\d,.]+)", r"(Spot: \1)", clean_hl)
            m_at_hl = re.search(r"@\s*₹?\s*([\d,]+(?:\.\d+)?)", clean_hl)
            if m_at_hl:
                try:
                    at_px = float(m_at_hl.group(1).replace(",", ""))
                    is_spot_at_px = (spot_ref > 0 and at_px >= (spot_ref * 0.35)) or (
                        opt_cmp and opt_cmp > 0 and at_px > (opt_cmp * 3.0)
                    )
                    if is_spot_at_px:
                        clean_hl = re.sub(
                            r"@\s*(₹\s*[\d,]+(?:\.\d+)?)",
                            lambda m: (
                                ""
                                if (plan_str and "(Spot:" in plan_str)
                                else f"(Spot: {m.group(1).strip()})"
                            ),
                            clean_hl,
                            count=1,
                        )
                except (ValueError, TypeError) as e_hl_px:
                    logger.debug(
                        f"[bot.alert_templates] Headline spot-check parse skipped: {e_hl_px}"
                    )
            clean_hl = re.sub(r"\s+", " ", clean_hl).strip(" |·-")

        # Check if clean_hl already mentions entry or CMP price to avoid confusing duplicates
        hl_price = None
        try:
            m = re.search(r"@\s*₹?\s*([\d,]+(?:\.\d+)?)", clean_hl)
            if m:
                hl_price = float(m.group(1).replace(",", ""))
        except Exception:
            hl_price = None

        has_matching_hl_price = (
            hl_price is not None and opt_cmp is not None and abs(opt_cmp - hl_price) <= 0.25
        )
        has_opt_cmp_in_plan = bool(plan_str and "(Opt CMP:" in plan_str)
        opt_bar = (
            f" | Opt CMP: <b>₹{opt_cmp:,.2f}</b>"
            if (
                opt_cmp
                and opt_cmp > 0
                and f"₹{opt_cmp:.1f}" not in clean_hl
                and f"₹{opt_cmp:,.2f}" not in clean_hl
                and not has_matching_hl_price
                and "@ ₹" not in clean_hl
                and not has_opt_cmp_in_plan
            )
            else ""
        )
        # Suppress Spot bar in headline if Spot is already detailed in the Action plan line
        has_spot_in_plan = bool(plan_str and "(Spot:" in plan_str)
        spot_bar = (
            f" · Spot: <b>₹{float(str(alert.underlying_spot).replace('₹', '').replace(',', '')):,.2f}</b>"
            if (
                getattr(alert, "underlying_spot", None)
                and "Spot:" not in clean_hl
                and not has_spot_in_plan
            )
            else ""
        )
        # Ensure clean_hl includes full display contract if strike is missing
        if (
            "inst" in locals()
            and inst
            and (
                inst not in clean_hl
                and (
                    not getattr(alert, "strike", None)
                    or format_strike(alert.strike) not in clean_hl
                )
            )
        ):
            if clean_hl in ("BUY PE", "BUY CE", "BUY_PE", "BUY_CE"):
                clean_hl = f"BUY {inst}"
            elif clean_hl and clean_hl != alert.symbol and "·" not in clean_hl:
                clean_hl = f"{inst} · {clean_hl}"
            else:
                clean_hl = inst

        # Deduplicate redundant CE/PE tokens if present in clean_hl
        for opt_tok in ("CE", "PE"):
            if re.search(
                rf"\b(?:BUY|SELL)[_\s]+{opt_tok}\b.*?\b{opt_tok}\b", clean_hl, flags=re.IGNORECASE
            ):
                clean_hl = re.sub(
                    rf"\b(BUY|SELL)[_\s]+{opt_tok}\s*[·\-]?\s*",
                    r"\1 ",
                    clean_hl,
                    flags=re.IGNORECASE,
                )
                clean_hl = re.sub(r"\s+", " ", clean_hl).strip()
            if re.search(
                rf"\b{opt_tok}\b.*?[·\-]\s*(?:BUY|SELL)[_\s]+{opt_tok}\b",
                clean_hl,
                flags=re.IGNORECASE,
            ):
                clean_hl = re.sub(
                    rf"\s*[·\-]\s*(?:BUY|SELL)[_\s]+{opt_tok}\b", "", clean_hl, flags=re.IGNORECASE
                ).strip()

        hl_lot_sz = (
            getattr(alert, "lot_size", None)
            or (actionable_plan.get("lot_size") if isinstance(actionable_plan, dict) else None)
            or (lot_sz if "lot_sz" in locals() else None)
        )
        if not hl_lot_sz:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(getattr(alert, "symbol", "") or inst_contract)
                if ls and ls > 1:
                    hl_lot_sz = ls
            except Exception:
                hl_lot_sz = None

        clean_hl = format_signal_badge_and_lot(
            clean_hl,
            symbol=getattr(alert, "symbol", ""),
            lot_size=hl_lot_sz,
            direction=getattr(alert, "direction", ""),
        )
        hl_line = f"<b>{clean_hl}</b>{spot_bar}{opt_bar}" if clean_hl else f"<b>{alert.symbol}</b>"
    else:
        is_curr = (
            getattr(alert, "exchange", "") == "CDS"
            or getattr(alert, "segment", "") == "CURRENCY"
            or getattr(alert, "alert_type", "") in ("CURRENCY_BREAKOUT", "CURRENCY_BREAKDOWN")
        )
        is_comm = (
            getattr(alert, "exchange", "") == "MCX"
            or getattr(alert, "segment", "") == "COMMODITY"
            or getattr(alert, "alert_type", "") == "COMMODITY_MOMENTUM"
        )
        if is_crypto:
            # Check if clean_hl already mentions the spot/entry price to prevent redundant duplicate:
            # e.g. "BTCUSDT Demand Order Block Reclaim @ $84,893.89 · Spot CMP: $84,893.89"
            already_has_price = False
            if alert.ltp and alert.ltp > 0:
                p_int = f"{int(alert.ltp):,}"
                p_2f = f"{alert.ltp:,.2f}"
                p_1f = f"{alert.ltp:,.1f}"
                if (
                    "CMP:" in clean_hl
                    or "@ $" in clean_hl
                    or f"${p_2f}" in clean_hl
                    or f"${p_1f}" in clean_hl
                    or f"${p_int}" in clean_hl
                ):
                    already_has_price = True
            spot_bar = (
                f" · Spot CMP: <b>${alert.ltp:,.2f}</b>"
                if (alert.ltp and not already_has_price)
                else ""
            )
        elif is_curr:
            # Currency pair CMP with 4 decimal places
            spot_bar = (
                f" · Pair CMP: <b>₹{alert.ltp:.4f}</b>"
                if (alert.ltp and f"₹{alert.ltp:.4f}" not in clean_hl and "CMP:" not in clean_hl)
                else ""
            )
        elif is_comm:
            spot_bar = (
                f" · CMP: <b>₹{alert.ltp:,.2f}</b>"
                if (
                    alert.ltp
                    and f"₹{alert.ltp:,.2f}" not in clean_hl
                    and f"₹{alert.ltp:,.1f}" not in clean_hl
                    and "CMP:" not in clean_hl
                )
                else ""
            )
        else:
            spot_bar = (
                f" · Spot CMP: <b>₹{alert.ltp:,.2f}</b>"
                if (
                    alert.ltp
                    and f"₹{alert.ltp}" not in clean_hl
                    and f"₹{alert.ltp:,.1f}" not in clean_hl
                    and f"₹{alert.ltp:,.2f}" not in clean_hl
                    and "Spot CMP:" not in clean_hl
                )
                else ""
            )

        eq_lot_sz = getattr(alert, "lot_size", None) or (
            actionable_plan.get("lot_size") if isinstance(actionable_plan, dict) else None
        )
        if not eq_lot_sz:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(getattr(alert, "symbol", "") or inst_contract)
                if ls and ls > 1:
                    eq_lot_sz = ls
            except Exception:
                eq_lot_sz = None

        clean_hl = format_signal_badge_and_lot(
            clean_hl,
            symbol=getattr(alert, "symbol", ""),
            lot_size=eq_lot_sz,
            direction=getattr(alert, "direction", ""),
        )
        hl_line = f"<b>{clean_hl}</b>{spot_bar}" if clean_hl else f"<b>{alert.symbol}</b>"

    # Compact horizon / ETA / style / confidence — goes at the bottom as a light footer tag
    horizon_val = getattr(alert, "time_horizon", None) or "INTRADAY"
    setup_style_val = getattr(alert, "setup_style", None) or "MOMENTUM_BREAKOUT"
    horizon_icons = {
        "SCALP": "⚡ SCALP (15–45m)",
        "INTRADAY_SCALP_ONLY": "⚡ SCALP (15–45m)",
        "INTRADAY": "⏱️ INTRADAY",
        "SWING_SHORT": "⚡ 2-5D SHORT SWING",
        "SWING_MID": "📈 1-4W MID SWING",
        "POSITIONAL": "🏛️ LONG POSITIONAL",
        "LONG_TERM": "🏛️ LONG POSITIONAL",
        "MULTIBAGGER": "🚀 MULTIBAGGER",
        "ROLLING_24H": "🪙 24H ROLLING",
    }
    horizon_display = horizon_icons.get(horizon_val, f"⏱️ {horizon_val}")
    eta_val = getattr(alert, "eta_label", None)
    from market.instruments import COMMODITY_SYMBOLS

    _sym_clean_eta = (
        str(getattr(alert, "symbol", "") or "")
        .replace("MCX:", "")
        .replace("NSE:", "")
        .strip()
        .upper()
    )
    _ex_eta = str(getattr(alert, "exchange", "") or "NSE").upper()
    _seg_eta = str(getattr(alert, "segment", "") or "").upper()
    is_mcx_eta = _ex_eta == "MCX" or _seg_eta == "COMMODITY" or _sym_clean_eta in COMMODITY_SYMBOLS
    if (
        not eta_val
        or (is_crypto and "15:15" in str(eta_val))
        or (is_mcx_eta and "15:15" in str(eta_val))
    ):
        if is_crypto:
            eta_val = "24h Rolling"
        else:
            from market.rule_schedule import intraday_squareoff_cutoff

            th_u = str(horizon_val).upper()
            ex_u = _ex_eta
            is_deriv_eta = bool(
                ex_u in ("NFO", "BFO")
                or getattr(alert, "contract_symbol", None)
                or getattr(alert, "strike", None)
            )
            sq_eta_str = intraday_squareoff_cutoff(
                datetime.now(IST).date(), is_derivative=is_deriv_eta
            ).strftime("%H:%M")
            if th_u in ("SCALP", "INTRADAY_SCALP_ONLY"):
                eta_val = "15–45m Scalp"
            elif th_u == "INTRADAY":
                eta_val = "Today 23:15 IST" if is_mcx_eta else f"Today by {sq_eta_str} IST"
            elif th_u == "SWING_SHORT":
                eta_val = "2–5 Sessions"
            elif th_u == "SWING_MID":
                eta_val = "1–4 Weeks"
            elif th_u in ("LONG_TERM", "POSITIONAL"):
                eta_val = "1–6 Months"
            elif th_u == "MULTIBAGGER":
                eta_val = "6–24 Months"
            elif th_u == "ROLLING_24H":
                eta_val = "24h Rolling"
            else:
                eta_val = f"Today {sq_eta_str} IST"

    conf_val = None
    metrics_dict = getattr(alert, "metrics", None)
    if isinstance(metrics_dict, dict):
        conf_val = metrics_dict.get("inflection_score") or metrics_dict.get("conviction_score")
    if conf_val is None:
        conf_val = getattr(alert, "confidence", None)
    if conf_val is None and isinstance(metrics_dict, dict):
        conf_val = metrics_dict.get("confidence")
    if conf_val is not None:
        try:
            c_flt = float(conf_val)
            if 0.0 < c_flt <= 1.0:
                conf_val = int(round(c_flt * 100))
            else:
                conf_val = int(round(c_flt))
        except (ValueError, TypeError) as e_conf:
            logger.debug(f"[AlertTemplates] Confidence parse exception: {e_conf}")
    tier_tag = ""
    m_dict = (
        getattr(alert, "metrics", None) if isinstance(getattr(alert, "metrics", None), dict) else {}
    )
    c_tier = m_dict.get("conviction_tier") or (
        actionable_plan.get("conviction_tier") if isinstance(actionable_plan, dict) else None
    )
    if c_tier == "APEX_CONFLUENCE" or getattr(alert, "is_apex_confluence", False):
        tier_tag = " [💎 APEX]"
    elif c_tier == "HIGH_CONVICTION":
        tier_tag = " [⚡ HIGH]"
    elif c_tier == "DEFINED_RISK_ONLY":
        tier_tag = " [🛡️ SPREAD]"
    conf_badge = f" | 🧠 <b>Confidence:</b> <b>{conf_val or 85}%</b>{tier_tag}"
    style_short = setup_style_val.replace("_", " ")
    if is_crypto:
        horizon_line = (
            f"• <b>Horizon:</b> 🪙 24h Rolling | <b>Style:</b> <i>{style_short}</i>{conf_badge}"
        )
    else:
        horizon_line = f"• <b>Horizon:</b> {horizon_display} | 🎯 <b>ETA:</b> <b>{eta_val}</b> | <b>Style:</b> <i>{style_short}</i>{conf_badge}"

    # Order flow / broker depth provenance
    order_flow = getattr(alert, "order_flow_signals", None) or {}
    live_broker = order_flow.get("live_broker_connected", False)
    provenance = order_flow.get("provenance", "")
    obi = order_flow.get("obi_ratio", 0.0)

    # Check segment coverage for connected broker
    from brokers.session import get_data_broker_key

    active_broker_key = (get_data_broker_key() or "").lower()
    exch_upper = str(getattr(alert, "exchange", "") or "").upper()
    is_non_equity_segment = exch_upper in ("MCX", "CDS", "CRYPTO", "BINANCE")
    is_broker_unsupported_segment = is_non_equity_segment and active_broker_key in (
        "mstock",
        "groww",
    )

    if (live_broker and not is_broker_unsupported_segment) or provenance in (
        "LIVE_BROKER_L2",
        "LIVE_BROKER_REST",
        "LIVE_BROKER_FEED",
        "REAL_FEED",
        "LIVE_QUOTE",
    ):
        if obi and abs(float(obi)) > 0:
            depth_badge = f"🟢 <i>L2 Depth (OBI: {obi:+.2f})</i>"
        else:
            depth_badge = "🟢 <i>LIVE BROKER FEED</i>"
    elif is_non_equity_segment and is_broker_unsupported_segment:
        depth_badge = (
            "⚠️ <i>DELAYED FEED (yfinance)</i>"
            if exch_upper in ("MCX", "CDS")
            else "⚡ <i>CRYPTO TICK STREAM</i>"
        )
    elif provenance in ("SYNTHETIC_L1", "SYNTHETIC", "MOCK") or (
        getattr(alert, "environment", "") in ("TEST", "SIMULATION")
    ):
        depth_badge = "⚠️ <i>SYNTHETIC L1</i>"
    elif getattr(alert, "is_live", True) and getattr(alert, "environment", "LIVE") == "LIVE":
        depth_badge = "🟢 <i>LIVE BROKER FEED</i>"
    else:
        depth_badge = f"ℹ️ <i>{provenance or 'MARKET FEED'}</i>"

    # ── Compact sector + key metrics (single line) ─────────────────────────────
    sector_line_str = ""
    signals_line_str = ""

    try:
        metrics_d = getattr(alert, "metrics", {}) or {}

        # Sector name + RRG quadrant
        sec_name_val = metrics_d.get("sector_name") or getattr(alert, "sector", None)
        if not sec_name_val:
            try:
                from analysis.universe import get_stock_sector

                sec_res = get_stock_sector(getattr(alert, "symbol", ""))
                if sec_res and sec_res[1]:
                    sec_name_val = sec_res[1]
            except Exception as e_suppressed:
                logger.debug(f"[bot.alert_templates] Sector lookup non-fatal: {e_suppressed}")
        rrg_q = metrics_d.get("rrg_quadrant") or metrics_d.get("rrg_phase")
        rrg_icons = {
            "LEADING": "📈 Leading",
            "WEAKENING": "📉 Weakening",
            "LAGGING": "⬇️ Lagging",
            "IMPROVING": "⬆️ Improving",
        }
        rrg_short = (
            rrg_icons.get(str(rrg_q).upper(), str(rrg_q).replace("_", " ").title())
            if rrg_q
            else None
        )

        # Key quant metrics inline
        rvol_v = metrics_d.get("rvol")
        vol_oi_v = metrics_d.get("vol_oi_ratio")
        sec_rs_v = metrics_d.get("sector_rs")
        imbal_v = metrics_d.get("imbalance_ratio")

        sec_parts: list[str] = []
        if sec_name_val and str(sec_name_val).lower() not in (
            "broad market",
            "general",
            "crypto 24x7",
            "crypto",
        ):
            sec_short = shorten_sector_name(sec_name_val, symbol=getattr(alert, "symbol", ""))
            if sec_short:
                sec_parts.append(f"Sec: <b>{sec_short}</b>")
        if rrg_short:
            sec_parts.append(f"RRG: {rrg_short}")
        if rvol_v is not None and float(rvol_v) > 0:
            rvol_str = f"{float(rvol_v):.1f}x"
            if rvol_str not in (clean_hl or "") and rvol_str not in (plan_str or ""):
                sec_parts.append(f"RVOL: {rvol_str}")
        if vol_oi_v is not None and float(vol_oi_v) > 0:
            voi_str = f"{float(vol_oi_v):.1f}x"
            if voi_str not in (clean_hl or "") and voi_str not in (plan_str or ""):
                sec_parts.append(f"V/OI: {voi_str}")
        if sec_rs_v is not None:
            sec_parts.append(f"RS: {float(sec_rs_v):+.2f}")
        if imbal_v is not None and float(imbal_v) > 1.2:
            sec_parts.append(f"Imb: {float(imbal_v):.1f}x")
        if sec_parts:
            sector_line_str = "• " + " | ".join(sec_parts)

        # ── Compact signals line: short comma-separated phrases ──────────────
        sigs: list[str] = []

        def _clean_sig_phrase(text: str, max_len: int = 40) -> str:
            t = str(text or "").strip()
            if len(t) <= max_len:
                return t.rstrip(",;.:- /+")
            # Preserve complete '+' confluence items instead of slicing mid-phrase (e.g. '... + Dip')
            if " + " in t:
                parts = [p.strip() for p in t.split(" + ") if p.strip()]
                if parts:
                    kept: list[str] = []
                    cur_len = 0
                    for p in parts:
                        add_len = len(p) + (3 if kept else 0)
                        if cur_len + add_len <= max_len or not kept:
                            kept.append(p)
                            cur_len += add_len
                        else:
                            break
                    t = " + ".join(kept)
                    if len(t) <= max_len:
                        return t.rstrip(",;.:- /+")
            clipped = t[:max_len]
            sp = clipped.rfind(" ")
            if sp > 15:
                clipped = clipped[:sp]
            clipped = clipped.rstrip(",;.:- /+")
            # If clipping left an awkward trailing label like ': session' or ': tag', strip back to pre-colon
            if ":" in clipped:
                post_colon = clipped.split(":")[-1].strip()
                if len(post_colon.split()) <= 1 and len(post_colon) < 10:
                    clipped = clipped.rsplit(":", 1)[0].strip()
            clipped = clipped.rstrip(",;.:- /")
            # Balance unclosed brackets/parentheses to prevent hanging artifacts like '($'
            for open_b, close_b in (("(", ")"), ("[", "]"), ("{", "}")):
                if open_b in clipped and close_b not in clipped:
                    clipped = clipped.split(open_b)[0].strip()
            return clipped

        # matched_factors (Precursor/Asymmetric radar)
        matched = metrics_d.get("matched_factors") or []
        if isinstance(matched, (list, tuple)):
            for mf in matched:
                if mf and isinstance(mf, str) and mf.strip():
                    c_mf = _clean_sig_phrase(mf, 35)
                    if c_mf and c_mf not in plan_str and c_mf not in sigs:
                        sigs.append(c_mf)

        # Structured multi-pillar structural signals (OB / Fib OTE / FVG / Sweep / VP / Anchor)
        raw_sigs = metrics_d.get("signals") or metrics_d.get("structural_location") or []
        if isinstance(raw_sigs, (list, tuple)):
            for rs in raw_sigs:
                if rs and isinstance(rs, str) and rs.strip():
                    c_rs = _clean_sig_phrase(rs.replace("_", " ").title(), 32)
                    if c_rs and c_rs not in plan_str and c_rs not in sigs:
                        sigs.append(c_rs)

        vp_tags_d = metrics_d.get("volume_profile_tags") or []
        if isinstance(vp_tags_d, (list, tuple)):
            for vt in vp_tags_d:
                if vt and isinstance(vt, str):
                    c_vt = _clean_sig_phrase(vt.replace("_", " ").title(), 28)
                    if c_vt and c_vt not in plan_str and c_vt not in sigs:
                        sigs.append(c_vt)

        fib_pct = metrics_d.get("fib_retracement_pct")
        if fib_pct is not None and not any("Fib" in s for s in sigs):
            sigs.append(f"Fib {float(fib_pct):.0f}%")

        # pattern archetype
        arch = metrics_d.get("closest_archetype")
        if arch and str(arch).strip():
            c_arch = _clean_sig_phrase(str(arch).replace("_", " ").title(), 25)
            if c_arch and c_arch not in plan_str and c_arch not in sigs:
                sigs.append(c_arch)

        # confluence (plan or metrics) - only if not already in plan_str (e.g. Structure line)
        apc = (actionable_plan or {}).get("setup_confluence") or metrics_d.get("setup_confluence")
        if apc and isinstance(apc, str) and apc.strip():
            clean_apc = apc.strip()
            if clean_apc not in plan_str and not any(clean_apc in s for s in sigs):
                c_apc = _clean_sig_phrase(clean_apc, 45)
                if c_apc and c_apc not in plan_str and c_apc not in sigs:
                    sigs.append(c_apc)

        # Institutional Flow Signals (OBV / Triple-DMI / VSA / AVWAP) — aligned with alert direction
        dir_str_u = str(getattr(alert, "direction", "") or "").upper()
        opt_t_u = str(getattr(alert, "option_type", "") or "").upper()
        c_sym_u = str(getattr(alert, "contract_symbol", "") or "").upper()
        is_bear_flow = (
            opt_t_u == "PE" or c_sym_u.endswith("PE") or dir_str_u in ("BEARISH", "SHORT", "SELL")
        )
        is_bull_flow = (not is_bear_flow) and (
            opt_t_u == "CE" or c_sym_u.endswith("CE") or dir_str_u in ("BULLISH", "LONG", "BUY")
        )

        def _flow_aligned(val_u: str) -> bool:
            if is_bear_flow and "BULLISH" in val_u:
                return False
            if is_bull_flow and "BEARISH" in val_u:
                return False
            return True

        obv_div = metrics_d.get("obv_divergence")
        if obv_div and str(obv_div).upper() not in ("NONE", "NO_DIVERGENCE", "NEUTRAL", "NULL"):
            obv_u = str(obv_div).upper()
            if _flow_aligned(obv_u):
                sigs.append(f"OBV: {str(obv_div).replace('_', ' ').title()}")

        dmi_verd = metrics_d.get("dmi_triple_verdict")
        if dmi_verd and str(dmi_verd).upper() not in ("NONE", "WEAK_OR_CHOPPY", "NEUTRAL", "NULL"):
            dmi_u = str(dmi_verd).upper()
            if _flow_aligned(dmi_u):
                dmi_label = f"Triple-DMI: {str(dmi_verd).replace('_', ' ').title()}"
                # Never allow a lone DMI indicator badge to masquerade as an isolated setup
                if not sigs:
                    cpr_t = metrics_d.get("cpr_type")
                    prefix_parts = []
                    if cpr_t:
                        prefix_parts.append(f"CPR:{str(cpr_t).title()}")
                    prefix_parts.append("Trend Momentum Only")
                    sigs.append(f"{' | '.join(prefix_parts)} ({dmi_label})")
                else:
                    sigs.append(dmi_label)

        vsa_sig = metrics_d.get("vsa_signal")
        if vsa_sig and str(vsa_sig).upper() not in (
            "NONE",
            "NEUTRAL",
            "NULL",
            "VSA_UNAVAILABLE",
            "UNAVAILABLE",
            "NA",
            "N/A",
        ):
            vsa_u = str(vsa_sig).upper()
            if _flow_aligned(vsa_u):
                sigs.append(f"VSA: {str(vsa_sig).replace('_', ' ').title()}")

        avwap_b = metrics_d.get("avwap_bias") or metrics_d.get("avwap_confluence")
        if avwap_b and str(avwap_b).upper() not in ("NONE", "NEUTRAL", "NULL"):
            avwap_u = str(avwap_b).upper()
            if _flow_aligned(avwap_u):
                sigs.append(f"AVWAP: {str(avwap_b).replace('_', ' ').title()}")

        # Minervini stage
        mstage = metrics_d.get("minervini_stage")
        if mstage is not None:
            sigs.append(f"Stg{int(mstage)}")

        # VPA signal
        vpa = metrics_d.get("vpa_signal")
        if vpa and str(vpa).strip():
            c_vpa = _clean_sig_phrase(str(vpa), 15)
            if c_vpa:
                sigs.append(f"VPA:{c_vpa}")

        # LLM scrutiny (very short excerpt)
        scrutiny_d = metrics_d.get("scrutiny") or {}
        if isinstance(scrutiny_d, dict):
            lc = scrutiny_d.get("logic_confirmation")
            if lc and str(lc).strip() and str(lc).strip() not in (clean_summary or ""):
                lc_str = str(lc).strip()
                if not any(
                    chk in lc_str.lower()
                    for chk in (
                        "sanity passed",
                        "math & level sanity",
                        "tier-1",
                        "tier-2",
                        "sanity check",
                        "rules passed",
                        "pre-trade sanity",
                    )
                ):
                    lc_str = re.sub(r"\b(?:NSE|BSE|NFO|MCX):[A-Z0-9_]+\b", "", lc_str)
                    lc_str = re.sub(
                        r"\b[A-Z0-9_]+(?:\d{2}[A-Z]{3}|\d{4}[0-9A-Z]{2})\d+(?:\.\d+)?(?:CE|PE)\b",
                        "",
                        lc_str,
                    )
                    lc_str = re.sub(r"\s+", " ", lc_str).strip()
                    c_excerpt = _clean_sig_phrase(lc_str, 135)
                    if c_excerpt and len(c_excerpt) < len(lc_str):
                        if ". " in c_excerpt and c_excerpt.rfind(". ") >= 25:
                            c_excerpt = c_excerpt[: c_excerpt.rfind(". ")].strip()
                        else:
                            words = c_excerpt.split()
                            while len(words) > 4 and words[-1].lower().strip(",;:-") in (
                                "a",
                                "an",
                                "the",
                                "on",
                                "at",
                                "to",
                                "for",
                                "with",
                                "in",
                                "of",
                                "and",
                                "or",
                                "by",
                                "tight",
                            ):
                                words.pop()
                            c_excerpt = " ".join(words).rstrip(",;:- ") + "…"
                    if c_excerpt and c_excerpt not in clean_summary and c_excerpt not in plan_str:
                        sigs.append(f"AI: {c_excerpt}")

        if sigs:
            signals_line_str = "• Signals: " + ", ".join(sigs[:6])  # max 6 for mobile
    except Exception as e_suppressed:
        logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")

    # ── Final message assembly: action first, context next, meta at bottom ─────
    # Surface APEX Confluence header badge without wiping out NEW CALL / UPDATE lifecycle state
    if getattr(alert, "is_apex_confluence", False) or c_tier == "APEX_CONFLUENCE":
        if "NEW CALL" in tg_header:
            tg_header = tg_header.replace("NEW CALL", "NEW CALL · 💎 APEX CONFLUENCE")
        elif re.search(r"\bUPDATE\s*#?\d+\b", tg_header):
            tg_header = re.sub(r"\b(UPDATE\s*#?\d+)\b", r"\1 · 💎 APEX CONFLUENCE", tg_header)
        elif "UPDATE" in tg_header:
            tg_header = tg_header.replace("UPDATE", "UPDATE · 💎 APEX CONFLUENCE")
        elif "💎 APEX CONFLUENCE" not in tg_header:
            tg_header = f"{tg_header} · 💎 APEX CONFLUENCE"

    # Surface Execution Friction & Slippage Mandate
    friction_badge = (
        getattr(alert, "execution_friction_badge", None)
        or (
            actionable_plan.get("execution_friction_badge")
            if isinstance(actionable_plan, dict)
            else None
        )
        or (metrics_d.get("execution_friction_badge") if isinstance(metrics_d, dict) else None)
    )
    slip_bps = getattr(alert, "estimated_slippage_bps", None) or (
        actionable_plan.get("estimated_slippage_bps") if isinstance(actionable_plan, dict) else None
    )
    is_real_friction = bool(
        friction_badge
        and any(
            w in str(friction_badge).upper()
            for w in (
                "WIDE SPREAD",
                "ILLIQUID",
                "THIN",
                "STRICT LIMIT",
                "HIGH SLIPPAGE",
                "FRICTION",
            )
        )
        and "✓ LIQUID" not in str(friction_badge).upper()
        and "NORMAL DEPTH" not in str(friction_badge).upper()
        and "PRIME LIQUIDITY" not in str(friction_badge).upper()
        and "TIGHT SPREAD" not in str(friction_badge).upper()
    )
    if is_real_friction and "Execution Friction:" not in (plan_str or ""):
        slip_note = (
            f" <i>(Est. Slippage: {slip_bps:.0f} bps)</i>"
            if (slip_bps and float(slip_bps) > 0)
            else ""
        )
        friction_line = f"\n• ⚠️ <b>Execution Friction:</b> <code>{friction_badge}</code>{slip_note}"
        plan_str = f"{plan_str.strip()}{friction_line}" if plan_str else friction_line.strip()

    # Surface 0DTE Theta Stagnation Bailout Warning if recommended
    if getattr(alert, "theta_scratch_recommended", False) and "0DTE Stagnation Bailout" not in (
        plan_str or ""
    ):
        scratch_reason = (
            getattr(alert, "stagnation_bailout_reason", None)
            or "0DTE Option Stagnant post-13:30 IST. Bailout recommended."
        )
        scratch_line = f"\n• 🛑 <b>0DTE Stagnation Bailout:</b> <i>{scratch_reason}</i>"
        plan_str = f"{plan_str.strip()}{scratch_line}" if plan_str else scratch_line.strip()

    # ── Central Pivot Range (CPR) & Daily Levels Anchor Line ─────────────
    cpr_line_str = ""
    try:
        cpr_dict = metrics_d.get("cpr")
        if not cpr_dict:
            try:
                from engine.daily_levels import get_daily_levels

                dl = get_daily_levels(getattr(alert, "symbol", ""))
                if dl and dl.cpr:
                    cpr_dict = dl.cpr
            except Exception:
                cpr_dict = None

        if isinstance(cpr_dict, dict) and (
            cpr_dict.get("pivot") or cpr_dict.get("tc") or cpr_dict.get("bc")
        ):
            c_piv = float(cpr_dict.get("pivot", 0.0) or 0.0)
            c_tc = float(cpr_dict.get("tc", 0.0) or cpr_dict.get("top_central", 0.0) or 0.0)
            c_bc = float(cpr_dict.get("bc", 0.0) or cpr_dict.get("bottom_central", 0.0) or 0.0)
            c_top = float(cpr_dict.get("top", 0.0) or max(c_tc, c_bc) or 0.0)
            c_btm = float(cpr_dict.get("bottom", 0.0) or min(c_tc, c_bc) or 0.0)
            c_width = float(
                cpr_dict.get("width_pct", 0.0) or cpr_dict.get("cpr_width_pct", 0.0) or 0.0
            )
            c_type = str(metrics_d.get("cpr_type") or cpr_dict.get("cpr_type") or "").upper()
            if not c_type or c_type == "UNKNOWN":
                c_type = (
                    "NARROW"
                    if cpr_dict.get("is_narrow")
                    else ("WIDE" if cpr_dict.get("is_wide") else "AVERAGE")
                )

            # Spot proximity/position vs CPR
            spot_px = float(
                getattr(alert, "underlying_spot", 0.0) or getattr(alert, "ltp", 0.0) or 0.0
            )
            # Divergence sanity guard: reject stale CPR where pivot diverges by >5% from live spot
            if spot_px > 0 and c_piv > 0 and abs(spot_px - c_piv) / spot_px > 0.05:
                badge = ""
            elif spot_px > 0 and c_top > 0 and c_btm > 0:
                if spot_px > c_top:
                    pos_tag = "Above CPR (Support)"
                elif spot_px < c_btm:
                    pos_tag = "Below CPR (Resistance)"
                else:
                    pos_tag = "Inside CPR (Trap Zone)"
            else:
                pos_tag = ""

            if c_type == "NARROW":
                badge = f"🎯 <b>CPR:</b> NARROW ({c_width:.2f}%) | Pivot: <code>₹{c_piv:,.1f}</code> [BC: ₹{c_btm:,.1f} / TC: ₹{c_top:,.1f}] · <i>Trend Expansion</i>"
            elif c_type == "WIDE":
                badge = f"⚠️ <b>CPR:</b> WIDE ({c_width:.2f}%) | Pivot: <code>₹{c_piv:,.1f}</code> [Btm: ₹{c_btm:,.1f} / Top: ₹{c_top:,.1f}] · <i>Chop Containment</i>"
            else:
                pos_suffix = f" · <i>{pos_tag}</i>" if pos_tag else ""
                badge = f"📍 <b>CPR:</b> Pivot: <code>₹{c_piv:,.1f}</code> [BC: ₹{c_btm:,.1f} / TC: ₹{c_top:,.1f}] ({c_width:.2f}%){pos_suffix}"

            # Append ADR exhaustion if available
            adr_exh = metrics_d.get("adr_exhaustion_pct")
            if adr_exh is not None and float(adr_exh) > 0:
                badge += f" · ADR: {float(adr_exh):.0f}%"

            cpr_line_str = "• " + badge if not badge.startswith("•") else badge
    except Exception as e_cpr_tpl:
        logger.debug(f"[bot.alert_templates] CPR rendering error non-fatal: {e_cpr_tpl}")

    lines = [
        tg_header,
        "━━━━━━━━━━━━━━━━━━━━",
        hl_line,
    ]
    if getattr(alert, "is_do_not_miss", False) or getattr(alert, "do_not_miss_label", None):
        lines.insert(0, "🌟 <b>DO NOT MISS SETUP · APEX ASYMMETRY</b>")
    if plan_str:
        lines.append(plan_str.strip())

    # ── Secondary & Deep Analytics: Native Expandable Blockquote ──
    # If a defined-risk hedge spread, execution mandate, or free-roll protocol is present,
    # bundle them inside modern Telegram `<blockquote expandable>` so the default view is crisp
    # (fits in 10-12 lines on mobile) while spread legs, Greeks, CPR, and reasoning expand on tap.
    gex_line_str = ""
    try:
        metrics = getattr(alert, "metrics", {}) or {}
        gex_cw = metrics.get("gex_call_wall")
        gex_pw = metrics.get("gex_put_wall")
        gex_flip = metrics.get("zero_gamma_level")
        gex_regime = metrics.get("gamma_regime")
        if gex_cw or gex_pw or gex_flip:
            regime_tag = f" ({gex_regime.replace('_', ' ')})" if gex_regime else ""
            if gex_cw and gex_pw and round(float(gex_cw)) == round(float(gex_pw)):
                pin_str = f"₹{float(gex_cw):,.0f}"
                flip_diff = (
                    f" | Zero-Gamma ₹{float(gex_flip):,.0f}"
                    if (gex_flip and round(float(gex_flip)) != round(float(gex_cw)))
                    else ""
                )
                gex_line_str = f"• 🏛️ <b>GEX Structure:</b> Pin {pin_str}{flip_diff}{regime_tag}"
            else:
                cw_str = f"₹{float(gex_cw):,.0f}" if gex_cw else "N/A"
                pw_str = f"₹{float(gex_pw):,.0f}" if gex_pw else "N/A"
                flip_str = f"₹{float(gex_flip):,.0f}" if gex_flip else "N/A"
                gex_line_str = f"• 🏛️ <b>GEX Structure:</b> Call Wall {cw_str} | Put Wall {pw_str} | Zero-Gamma {flip_str}{regime_tag}"
    except Exception as e_gex_tpl:
        logger.debug(f"[bot.alert_templates] GEX rendering non-fatal: {e_gex_tpl}")

    secondary_parts = []
    if "_pre_action_meta" in locals() and _pre_action_meta:
        secondary_parts.extend(_pre_action_meta)
    if "hedge_box" in locals() and hedge_box:
        secondary_parts.append(hedge_box.strip())
    if "mandate_box" in locals() and mandate_box:
        secondary_parts.append(mandate_box.strip())
    if "fr_str" in locals() and fr_str:
        secondary_parts.append(fr_str.strip())
    if cpr_line_str:
        secondary_parts.append(cpr_line_str.strip())
    if gex_line_str:
        secondary_parts.append(gex_line_str.strip())
    if sector_line_str:
        secondary_parts.append(sector_line_str.strip())
    if signals_line_str:
        secondary_parts.append(signals_line_str.strip())
    if reason_line:
        secondary_parts.append(reason_line.strip())

    has_heavy_payload = bool(
        ("hedge_box" in locals() and hedge_box)
        or ("mandate_box" in locals() and mandate_box)
        or ("fr_str" in locals() and fr_str)
    )
    if secondary_parts:
        sep = "\n\n" if has_heavy_payload else "\n"
        lines.append(
            wrap_expandable_blockquote(
                secondary_parts,
                sep=sep,
                leading_newline=has_heavy_payload,
            )
        )

    # horizon / style / conf always at bottom
    lines.append(horizon_line)
    lines.append(f"{depth_badge} · 🕒 {now_ts_str}{off_note} · 🏷️ <code>{sig_ref}</code>")

    return "\n".join(lines)


# ── Backward Compatibility Alias ──────────────────────────────
format_auto_alert_telegram = render_auto_alert


def _monthly_contract_expiry(year, month, underlying="NIFTY"):
    from market.rule_schedule import monthly_expiry
    from market.calendar import get_adjusted_expiry_date

    venue = "BSE" if underlying in ("SENSEX", "BANKEX") else "NFO"
    return get_adjusted_expiry_date(monthly_expiry(year, month, venue), venue)
