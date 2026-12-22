"""Symbol normalization, expiry parsing, lot resolution, and Decimal tick rounding for Fyers."""

from __future__ import annotations

import datetime as dt
import logging
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from config.constants import IST
from market.instruments import format_strike

logger = logging.getLogger("brokers.fyers")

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

_REVERSE_WEEKLY_MONTH_MAP = {v: k for k, v in _WEEKLY_MONTH_MAP.items()}


def _parse_expiry_from_fyers_symbol(symbol: str, option_type: str = "") -> str:
    """
    Parse expiry date from a Fyers option symbol string.

    Fyers weekly format :
      - Jan-Sep: NSE:NIFTY2640722100CE -> YY=26, M=4, DD=07 -> 2026-04-07
      - Oct-Dec: NSE:NIFTY26O0824000CE -> YY=26, M=O (Oct), DD=08 -> 2026-10-08
      - Nov:     NSE:NIFTY26N1524000CE -> YY=26, M=N (Nov), DD=15 -> 2026-11-15
      - Dec:     NSE:NIFTY26D2424000CE -> YY=26, M=D (Dec), DD=24 -> 2026-12-24
    Fyers monthly format: NSE:NIFTY26APR22100CE -> YY=26, MMM=APR, effective-dated monthly expiry
    Returns YYYY-MM-DD string or empty string on failure.
    """
    try:
        sym = re.sub(r"^[A-Z]+:", "", symbol)
        sym = re.sub(r"(CE|PE)$", "", sym)
        m = re.match(r"^([A-Za-z0-9_&]+?)(\d{2})([A-Za-z]{3}|[1-9ONDond]\d{2}|\d{4})(\d+)$", sym)
        if not m:
            return ""
        underlying, yy, date_part, _ = m.groups()
        year = int("20" + yy)

        if re.match(r"^[A-Za-z]{3}$", date_part):
            month = int(_MONTH_MAP.get(date_part.lower(), "0"))
            if not month:
                return ""
            from market.calendar import get_monthly_expiry_for_month

            d = get_monthly_expiry_for_month(underlying, year, month)
            return d.strftime("%Y-%m-%d")

        if len(date_part) == 3:
            code = date_part[0].upper()
            if code in _WEEKLY_MONTH_MAP:
                m_val = _WEEKLY_MONTH_MAP[code]
                d_val = int(date_part[1:3])
                if 1 <= d_val <= 31:
                    return dt.date(year, m_val, d_val).strftime("%Y-%m-%d")

        if len(date_part) == 4:
            m4 = int(date_part[:2])
            d4 = int(date_part[2:])
            if 1 <= m4 <= 12 and 1 <= d4 <= 31:
                return dt.date(year, m4, d4).strftime("%Y-%m-%d")
    except Exception as e_suppressed:
        logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")
    return ""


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
    """Format canonical Fyers option symbol string matching Fyers API v3 specifications."""
    if isinstance(expiry_date, str):
        try:
            exp_d = dt.date.fromisoformat(expiry_date)
        except ValueError as exc:
            raise ValueError(f"Invalid derivative expiry date: {expiry_date!r}") from exc
    elif isinstance(expiry_date, dt.datetime):
        exp_d = expiry_date.date()
    elif isinstance(expiry_date, dt.date):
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

    m_char = _REVERSE_WEEKLY_MONTH_MAP.get(exp_d.month, str(exp_d.month))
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


def _resolve_default_tick(price: float, symbol: str = "") -> float:
    """Resolve instrument-master tick first, else index 0.05 or NSE Rs0.01 (<Rs250) / Rs0.05 (>=Rs250)."""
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

            # Do NOT pass option premium `price` as `underlying_price` (NSE/FAOP/70382).
            opt_tick = effective_option_tick_size(clean_sym, underlying_price=None)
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
    """Round price to the nearest valid tick increment using Decimal arithmetic."""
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


def _resolve_commodity_contract(symbol: str, ref_time: dt.datetime | None = None) -> str:
    """Resolve generic commodity symbol to active near-month Fyers MCX futures contract symbol."""
    now = ref_time or dt.datetime.now(IST)
    clean = symbol.upper().replace("MCX:", "").replace("-FUT", "").replace("_FUT", "").strip()

    if clean in ("CRUDEOIL", "CRUDEOILM"):
        target_dt = now if now.day <= 16 else now + dt.timedelta(days=20)
        return f"MCX:{clean}{target_dt.strftime('%y%b').upper()}FUT"

    if clean in ("NATURALGAS", "NATURALGASM", "NATGASMINI"):
        target_dt = now if now.day <= 22 else now + dt.timedelta(days=15)
        return f"MCX:{clean}{target_dt.strftime('%y%b').upper()}FUT"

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

    if clean == "GOLDM":
        target_dt = now if now.day <= 4 else now + dt.timedelta(days=30)
        return f"MCX:GOLDM{target_dt.strftime('%y%b').upper()}FUT"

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

    if clean in ("COPPER", "ZINC", "ALUMINIUM", "LEAD", "NICKEL"):
        target_dt = now if now.day <= 26 else now + dt.timedelta(days=10)
        return f"MCX:{clean}{target_dt.strftime('%y%b').upper()}FUT"

    return f"MCX:{clean}{now.strftime('%y%b').upper()}FUT"


def _resolve_currency_contract(symbol: str) -> str:
    """Resolve generic currency symbol to active Fyers NSE near-month currency futures contract."""
    now = dt.datetime.now(IST)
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

    if sym_upper in _FYERS_INDEX_MAP:
        return _FYERS_INDEX_MAP[sym_upper]

    if s.upper() in _FYERS_INDEX_MAP:
        return _FYERS_INDEX_MAP[s.upper()]

    if sym_upper.endswith("-INDEX"):
        return f"{exch_upper}:{sym_upper}"

    if exch_upper in ("BINANCE", "CRYPTO", "COINBASE", "BYBIT") or sym_upper.endswith(
        ("USDT", "USDC")
    ):
        return f"{exch_upper}:{sym_upper}"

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

    # Flattrade Noren derivative tsyms (e.g. NIFTY29DEC26P25350 / NIFTY29DEC26F) must never
    # fall through to resolve_fyers_equity_symbol() and gain a bogus '-EQ' cash suffix.
    if re.match(r"^[A-Z0-9&-]+?\d{2}[A-Z]{3}\d{2}(?:[CP]\d+(?:\.\d+)?|F)$", sym_upper):
        _noren_venue = "BSE" if sym_upper.startswith(("SENSEX", "BANKEX")) else exch_upper
        if _noren_venue in ("NFO", "NSE"):
            _noren_venue = "NSE"
        elif _noren_venue in ("BFO", "BSE"):
            _noren_venue = "BSE"
        return f"{_noren_venue}:{sym_upper}"

    if any(sym_upper.endswith(suffix) for suffix in ("FUT", "CE", "PE")) and any(
        c.isdigit() for c in sym_upper
    ):
        _nse_only_roots = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")
        _bse_only_roots = ("SENSEX", "BANKEX")
        if any(
            sym_upper.startswith(r) and len(sym_upper) > len(r) and sym_upper[len(r)].isdigit()
            for r in _nse_only_roots
        ):
            return f"NSE:{sym_upper}"
        if exch_upper in ("BSE", "BFO") or any(sym_upper.startswith(x) for x in _bse_only_roots):
            return f"BSE:{sym_upper}"
        if exch_upper == "MCX":
            return f"MCX:{sym_upper}"
        return f"NSE:{sym_upper}"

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

    if exch_upper in ("NSE", "BSE"):
        from market.symbol_master import resolve_fyers_equity_symbol

        return resolve_fyers_equity_symbol(sym_upper, exch=exch_upper)

    return f"NSE:{sym_upper}-EQ"


_to_fyers_symbol = to_fyers_symbol
