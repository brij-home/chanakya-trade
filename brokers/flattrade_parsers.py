"""Pure stateless parsing, symbol-matching, encoding, and depth helpers for Flattrade Pi Connect.

Extracted from `brokers/flattrade.py` so matching, expiry parsing, Noren 5-level book decoding,
jData escaping, and WebSocket backoff math are reusable and unit-testable without broker I/O.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any, Optional
from urllib.parse import quote

from config.env_flags import safe_float as _num, safe_int as _int

logger = logging.getLogger("brokers.flattrade")
log = logger

FLATTRADE_EMBEDDED_EXD_RE = re.compile(r"(\d{2}[A-Z]{3}\d{2})")


def log_flattrade_ws_notice(error: Any) -> None:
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


def parse_flattrade_exd(raw_exd: Any) -> Any:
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


def extract_flattrade_option_expiry(row: dict[str, Any]) -> Any:
    """Extract actual expiry date from a Flattrade GetOptionChain/SearchScrip row without trusting caller input."""
    exd_d = parse_flattrade_exd(row.get("exd"))
    if exd_d is not None:
        return exd_d
    tsym = str(row.get("tsym") or "").upper().strip()
    exch = str(row.get("exch") or "NSE").upper().strip()
    if tsym:
        # Try canonical Fyers/exchange derivative parser first so YYMMM+STRIKE symbols
        # (e.g. SENSEX26DEC82500CE) never mis-match embedded DDMMMYY (26DEC82 -> 1982-12-26).
        try:
            from market.instruments import parse_derivative_contract

            parsed = parse_derivative_contract(f"{exch}:{tsym}")
            if parsed and getattr(parsed, "expiry_date", None) is not None:
                return parsed.expiry_date
        except Exception as exc_pd:
            log.debug(f"[Flattrade] Derivative expiry parse skipped for {tsym}: {exc_pd}")
        m = FLATTRADE_EMBEDDED_EXD_RE.search(tsym)
        if m:
            parsed_d = parse_flattrade_exd(m.group(1))
            if parsed_d is not None and parsed_d.year >= 2020:
                return parsed_d
    dname = str(row.get("dname") or row.get("cname") or "").upper()
    if dname:
        m_dn = FLATTRADE_EMBEDDED_EXD_RE.search(dname.replace(" ", ""))
        if m_dn:
            return parse_flattrade_exd(m_dn.group(1))
    return None


def match_flattrade_derivative_row(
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
            row_exp = parse_flattrade_exd(v.get("exd"))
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
            row_exp = parse_flattrade_exd(v.get("exd"))
            if exp_d is not None and row_exp is not None and row_exp != exp_d:
                continue
            return v
    return None


def build_flattrade_derivative_queries(deriv: Any) -> list[str]:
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


def encode_jdata_form(body: dict[str, Any], token: str = "") -> str:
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


def compute_flattrade_ws_backoff(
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


def canonical_symbol(value: Any) -> str:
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
