"""market/ncl_index_limits.py — Official NSE index derivative FutEq position limits (NSE/SURV/77682).

Extracted from ``market/fno_ban.py`` to keep both modules concise (<800 lines) and single-purpose.
"""

from __future__ import annotations

import csv
import io
import logging
import threading
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from market.instruments import canonical_symbol

logger = logging.getLogger("market.ncl_index_limits")

_INDEX_LIMIT_LOCK = threading.Lock()
_LATEST_INDEX_LIMITS: Optional[dict[str, Any]] = None


def reset_all() -> None:
    """Clear in-memory index position limit state for hermetic test isolation."""
    global _LATEST_INDEX_LIMITS
    with _INDEX_LIMIT_LOCK:
        _LATEST_INDEX_LIMITS = None


def _parse_nse_index_deriv_limit_csv(
    raw_text: str,
) -> tuple[Optional[str], dict[str, dict[str, Any]]]:
    """Parse NSE Index_deriv_position_limit_DDMMYYYY.csv (NSE/SURV/77682)."""
    if not raw_text or not raw_text.strip():
        return None, {}
    reader = csv.DictReader(io.StringIO(raw_text))
    if not reader.fieldnames:
        return None, {}
    norm = {f.strip().upper(): f for f in reader.fieldnames if f}
    sym_col = next((norm[k] for k in ("SYMBOL", "INDEX", "INDEX SYMBOL") if k in norm), None)
    if not sym_col:
        return None, {}

    intraday_net_col = next(
        (
            norm[k]
            for k in ("INTRADAY NET LIMIT", "INTRADAY_NET_LIMIT", "NET INTRADAY")
            if k in norm
        ),
        None,
    )
    eod_net_col = next(
        (norm[k] for k in ("EOD NET LIMIT", "EOD_NET_LIMIT", "NET EOD") if k in norm),
        None,
    )
    gross_col = next(
        (norm[k] for k in ("GROSS LIMIT", "GROSS_LIMIT", "INTRADAY GROSS LIMIT") if k in norm),
        None,
    )
    date_col = next((norm[k] for k in ("DATE", "TRADE DATE", "TRADING DATE") if k in norm), None)

    parsed_date: Optional[str] = None
    limits: dict[str, dict[str, Any]] = {}
    for row in reader:
        sym = canonical_symbol(str(row.get(sym_col) or "")).upper()
        if not sym:
            continue
        rec: dict[str, Any] = {
            "intraday_net_cr": None,
            "eod_net_cr": None,
            "gross_cr": None,
        }
        for key, col in (
            ("intraday_net_cr", intraday_net_col),
            ("eod_net_cr", eod_net_col),
            ("gross_cr", gross_col),
        ):
            if col and row.get(col):
                try:
                    rec[key] = float(str(row[col]).replace(",", "").strip())
                except ValueError as exc:
                    logger.debug(
                        "[IndexLimits] Ignoring malformed index limit field %s=%r: %s",
                        key,
                        row.get(col),
                        exc,
                    )
        limits[sym] = rec
        if not parsed_date and date_col and row.get(date_col):
            raw_d = str(row[date_col]).strip()
            for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
                try:
                    parsed_date = datetime.strptime(raw_d, fmt).strftime("%Y-%m-%d")
                    break
                except ValueError:
                    continue
    return parsed_date, limits


def record_index_deriv_position_limits(
    limits_by_index: dict[str, dict[str, Any]],
    *,
    as_of_date: Optional[str] = None,
    source: str = "NSE_SURV_77682",
) -> dict[str, Any]:
    """Persist official NSE index derivative FutEq limits without fabricating live usage."""
    global _LATEST_INDEX_LIMITS
    d_str = as_of_date or datetime.now(IST).strftime("%Y-%m-%d")
    snap = {
        "as_of_date": d_str,
        "provenance": source,
        "limits": {
            canonical_symbol(k).upper(): dict(v) for k, v in (limits_by_index or {}).items()
        },
        "updated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
    }
    with _INDEX_LIMIT_LOCK:
        _LATEST_INDEX_LIMITS = snap
    return dict(snap)


def evaluate_index_position_limit_status(
    symbol: str,
    *,
    futeq_net_cr: Optional[float] = None,
    futeq_gross_cr: Optional[float] = None,
    session_date: Optional[str] = None,
) -> dict[str, Any]:
    """Evaluate client/desk FutEq index position limit status ('UNDER_LIMIT' | 'BREACH' | 'UNKNOWN')."""
    clean = canonical_symbol(symbol).upper()
    with _INDEX_LIMIT_LOCK:
        snap = dict(_LATEST_INDEX_LIMITS) if _LATEST_INDEX_LIMITS else None
    intraday_cap = 5000.0
    gross_cap = 10000.0
    if snap and snap.get("as_of_date") == (session_date or datetime.now(IST).strftime("%Y-%m-%d")):
        idx_rec = (snap.get("limits") or {}).get(clean)
        if isinstance(idx_rec, dict):
            intraday_cap = float(idx_rec.get("intraday_net_cr") or intraday_cap)
            gross_cap = float(idx_rec.get("gross_cr") or gross_cap)
    if futeq_net_cr is None or futeq_gross_cr is None:
        return {
            "symbol": clean,
            "status": "UNKNOWN",
            "intraday_net_cap_cr": intraday_cap,
            "gross_cap_cr": gross_cap,
        }
    breached = abs(float(futeq_net_cr)) > intraday_cap or float(futeq_gross_cr) > gross_cap
    return {
        "symbol": clean,
        "status": "BREACH" if breached else "UNDER_LIMIT",
        "futeq_net_cr": float(futeq_net_cr),
        "futeq_gross_cr": float(futeq_gross_cr),
        "intraday_net_cap_cr": intraday_cap,
        "gross_cap_cr": gross_cap,
    }
