"""
market/fno_ban.py
─────────────────
Authoritative F&O Ban Period & Market Wide Position Limit (MWPL) Intelligence for Indian Markets.

Under SEBI and NSE Clearing (NCL) regulations:
  - Ban Invariant: Securities where derivative open interest exceeds 95% of MWPL are placed in the Ban Period.
  - No Fresh Exposure: Market participants are strictly prohibited from initiating fresh positions in banned securities.
    Only position unwinding / square-off is permitted. Any order that increases open interest will be rejected by exchange RMS.
  - Ban Exit: A security exits the ban period when its MWPL utilization drops below 80%.
  - Pre-Ban Squeeze: When MWPL is between 88% and 94.9%, short-covering velocity surges, creating explosive upside gamma.

Zero AI Hallucination Invariant:
  - If official MWPL data is unavailable, this service returns None / UNAVAILABLE.
  - It NEVER synthesizes fictitious MWPL percentages (such as 89.5% or 72.0%).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_path
from market.instruments import canonical_symbol

logger = logging.getLogger("market.fno_ban")

_CACHE_DIR = app_data_path("cache")
_BAN_CACHE_FILE = _CACHE_DIR / "fno_ban_latest.json"
_BAN_LOCK = threading.RLock()


@dataclass
class FnoBanSnapshot:
    as_of_date: str
    banned_symbols: list[str] = field(default_factory=list)
    mwpl_utilization: dict[str, float] = field(default_factory=dict)  # Symbol -> MWPL % (e.g. 91.5)
    mwpl_limits: dict[str, float] = field(
        default_factory=dict
    )  # Symbol -> official MWPL share limit
    provenance: str = "NSE_OFFICIAL"  # "NSE_OFFICIAL" | "CACHED_EOD" | "EMPTY_DEFAULT"
    updated_at: str = ""

    def __post_init__(self) -> None:
        if not self.updated_at:
            self.updated_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# In-memory singleton state
_LATEST_SNAPSHOT: Optional[FnoBanSnapshot] = None
_LATEST_DISK_MTIME: float = 0.0


def _load_persisted_snapshot() -> Optional[FnoBanSnapshot]:
    """Loads persisted F&O ban snapshot from disk."""
    if not _BAN_CACHE_FILE.exists():
        return None
    try:
        raw = json.loads(_BAN_CACHE_FILE.read_text(encoding="utf-8"))
        return FnoBanSnapshot(
            as_of_date=raw.get("as_of_date", ""),
            banned_symbols=[s.upper() for s in raw.get("banned_symbols", [])],
            mwpl_utilization={
                k.upper(): float(v) for k, v in raw.get("mwpl_utilization", {}).items()
            },
            mwpl_limits={k.upper(): float(v) for k, v in raw.get("mwpl_limits", {}).items()},
            provenance="CACHED_EOD",
            updated_at=raw.get("updated_at", ""),
        )
    except Exception as e:
        logger.debug(f"[FnoBan] Failed loading persisted ban cache: {e}")
        return None


def _save_persisted_snapshot(snapshot: FnoBanSnapshot) -> None:
    """Persists ban snapshot atomically to disk."""
    from engine.storage.atomic_json import atomic_write_json

    try:
        atomic_write_json(_BAN_CACHE_FILE, snapshot.to_dict(), indent=2, fsync=False)
    except Exception as e:
        logger.debug(f"[FnoBan] Failed saving ban cache: {e}")


def record_fno_ban_update(
    banned_symbols: list[str],
    mwpl_map: Optional[dict[str, float]] = None,
    as_of_date: Optional[str] = None,
    source: str = "NSE_OFFICIAL",
    mwpl_limits_map: Optional[dict[str, float]] = None,
) -> FnoBanSnapshot:
    """
    Records an authoritative update of F&O ban securities and MWPL utilization.
    Invoked daily after exchange circular publication or via administrative feeds.
    """
    global _LATEST_SNAPSHOT
    d_str = as_of_date or datetime.now(IST).strftime("%Y-%m-%d")
    clean_banned = sorted(list({canonical_symbol(s).upper() for s in banned_symbols if s}))
    clean_mwpl = (
        {canonical_symbol(k).upper(): float(v) for k, v in mwpl_map.items()} if mwpl_map else {}
    )
    existing_limits = dict(_LATEST_SNAPSHOT.mwpl_limits) if _LATEST_SNAPSHOT else {}
    if mwpl_limits_map:
        for k, v in mwpl_limits_map.items():
            if float(v) > 0:
                existing_limits[canonical_symbol(k).upper()] = float(v)

    with _BAN_LOCK:
        snapshot = FnoBanSnapshot(
            as_of_date=d_str,
            banned_symbols=clean_banned,
            mwpl_utilization=clean_mwpl,
            mwpl_limits=existing_limits,
            provenance=source,
            updated_at=datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        )
        _LATEST_SNAPSHOT = snapshot
        _save_persisted_snapshot(snapshot)

    logger.info(
        f"[FnoBan] Recorded F&O ban update for {d_str}: {len(clean_banned)} banned securities ({', '.join(clean_banned[:5])}...)"
    )
    return snapshot


def get_fno_ban_snapshot() -> FnoBanSnapshot:
    """Returns the current active F&O ban snapshot (auto-reloading when compute worker updates disk)."""
    global _LATEST_SNAPSHOT, _LATEST_DISK_MTIME
    with _BAN_LOCK:
        if _LATEST_SNAPSHOT is None:
            _LATEST_SNAPSHOT = _load_persisted_snapshot()
            try:
                _LATEST_DISK_MTIME = (
                    _BAN_CACHE_FILE.stat().st_mtime if _BAN_CACHE_FILE.exists() else 0.0
                )
            except OSError:
                _LATEST_DISK_MTIME = 0.0
            if _LATEST_SNAPSHOT is None:
                _LATEST_SNAPSHOT = FnoBanSnapshot(
                    as_of_date=datetime.now(IST).strftime("%Y-%m-%d"),
                    banned_symbols=[],
                    mwpl_utilization={},
                    provenance="EMPTY_DEFAULT",
                )
        elif _LATEST_SNAPSHOT.provenance == "CACHED_EOD" and _BAN_CACHE_FILE.exists():
            try:
                disk_mtime = _BAN_CACHE_FILE.stat().st_mtime
                if disk_mtime > _LATEST_DISK_MTIME:
                    reloaded = _load_persisted_snapshot()
                    if reloaded is not None:
                        _LATEST_SNAPSHOT = reloaded
                        _LATEST_DISK_MTIME = disk_mtime
            except OSError as exc:
                logger.debug("[FnoBan] Stat check skipped for %s: %s", _BAN_CACHE_FILE, exc)
        return _LATEST_SNAPSHOT


def get_fno_ban_list() -> set[str]:
    """Returns the set of canonical underlying symbols currently in the F&O ban period."""
    snap = get_fno_ban_snapshot()
    return set(snap.banned_symbols)


def is_in_fno_ban(symbol: str) -> bool:
    """
    Checks whether a symbol (underlying stock or derivative contract) is currently in the F&O ban period.
    Index derivatives (NIFTY, BANKNIFTY, etc.) are never subject to the single-stock F&O ban.
    """
    clean = canonical_symbol(symbol).upper()
    if clean in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
        return False

    # Extract underlying if contract symbol (e.g. SAIL26NOV120CE -> SAIL)
    underlying = clean
    for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
        if clean.startswith(idx):
            return False

    # Strip standard month codes and option strikes (support tickers with '&' or '-' like M&M, BAJAJ-AUTO)
    match = re.match(r"^([A-Z0-9&-]+?)(?:\d{2}[A-Z]{3}|\d{2}[0-9A-Z]{3})", clean)
    if match:
        underlying = match.group(1)

    ban_set = get_fno_ban_list()
    return underlying in ban_set


def get_fno_ban_status(
    symbol: str,
    *,
    session_date: Optional[str] = None,
) -> str:
    """Return explicit F&O ban status: 'BANNED' | 'NOT_BANNED' | 'UNKNOWN'.

    Unlike ``is_in_fno_ban()``, this distinguishes a verified empty official snapshot
    from an uninitialized ``EMPTY_DEFAULT`` or stale prior-session snapshot.
    Index derivatives always return ``NOT_BANNED``.
    """
    clean = canonical_symbol(symbol).upper()
    for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"):
        if clean == idx or clean.startswith(idx):
            return "NOT_BANNED"

    snap = get_fno_ban_snapshot()
    if snap.provenance == "EMPTY_DEFAULT":
        return "UNKNOWN"
    target_date = session_date or datetime.now(IST).strftime("%Y-%m-%d")
    if snap.as_of_date and snap.as_of_date != target_date:
        return "UNKNOWN"

    return "BANNED" if is_in_fno_ban(symbol) else "NOT_BANNED"


def get_mwpl_utilization(symbol: str) -> Optional[float]:
    """
    Returns the real reported Market Wide Position Limit (MWPL) utilization percentage for a symbol.
    Returns None if MWPL is unrecorded/unknown — never returns a hallucinated number.
    """
    clean = canonical_symbol(symbol).upper()
    snap = get_fno_ban_snapshot()
    return snap.mwpl_utilization.get(clean)


def compute_intraday_futeq_utilization(
    symbol: str,
    option_chain: list[Any],
    *,
    fut_oi: float = 0.0,
    mwpl_limit: float = 0.0,
    spot: float = 0.0,
) -> dict[str, Any]:
    """Compute SEBI Delta-based Future Equivalent (FutEq) OI and MWPL utilization %.

    Under SEBI's FutEq intraday MWPL rules, calls contribute |N(d1)| * OI, puts contribute
    |N(d1) - 1| * OI, and futures contribute 1.0 * OI, with early warning at 60% and ban at 95%.
    Returns explicit UNAVAILABLE status when option chain or MWPL denominator is missing.
    """
    import math

    clean = canonical_symbol(symbol).upper()
    if mwpl_limit <= 0 or not option_chain:
        return {
            "symbol": clean,
            "status": "UNAVAILABLE",
            "futeq_oi": None,
            "mwpl_utilization_pct": None,
            "warning_level": "UNKNOWN",
        }

    from config.constants import RISK_FREE_RATE

    total_futeq = max(0.0, float(fut_oi or 0.0))
    now_r = RISK_FREE_RATE

    for c in option_chain:
        if isinstance(c, dict):
            oi = float(c.get("oi", 0) or c.get("open_interest", 0) or 0)
            delta = c.get("delta")
            strike = float(c.get("strike", 0.0) or 0.0)
            iv = float(c.get("iv", 0.0) or 0.0)
            opt_type = str(c.get("option_type", "") or "").upper()
        else:
            oi = float(getattr(c, "oi", 0) or getattr(c, "open_interest", 0) or 0)
            delta = getattr(c, "delta", None)
            strike = float(getattr(c, "strike", 0.0) or 0.0)
            iv = float(getattr(c, "iv", 0.0) or 0.0)
            opt_type = str(getattr(c, "option_type", "") or "").upper()

        if oi <= 0 or opt_type not in ("CE", "PE"):
            continue

        abs_delta = None
        if delta is not None:
            try:
                d_val = float(delta)
                if math.isfinite(d_val) and abs(d_val) > 0:
                    abs_delta = min(1.0, abs(d_val))
            except (TypeError, ValueError):
                abs_delta = None

        if abs_delta is None and spot > 0 and strike > 0:
            # Never invent synthetic default sigma (0.25) or DTE (7d); require real option IV and finite DTE.
            raw_dte = c.get("dte") if isinstance(c, dict) else getattr(c, "dte", None)
            try:
                dte_days = float(raw_dte) if raw_dte is not None else None
            except (TypeError, ValueError):
                dte_days = None
            if iv > 0 and dte_days is not None and dte_days > 0:
                sigma = max(0.05, min(2.5, iv / 100.0))
                t_years = dte_days / 365.25
                d1 = (math.log(spot / strike) + (now_r + 0.5 * sigma * sigma) * t_years) / (
                    sigma * math.sqrt(t_years)
                )
                cdf_d1 = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
                abs_delta = cdf_d1 if opt_type == "CE" else abs(cdf_d1 - 1.0)

        if abs_delta is not None:
            total_futeq += oi * abs_delta

    util_pct = (total_futeq / float(mwpl_limit)) * 100.0
    if util_pct >= 95.0:
        warning_level = "BAN_PERIOD_RISK"
    elif util_pct >= 60.0:
        warning_level = "BAN_APPROACH_RISK"
    else:
        warning_level = "NORMAL"

    return {
        "symbol": clean,
        "status": "AVAILABLE",
        "futeq_oi": round(total_futeq, 1),
        "mwpl_limit": float(mwpl_limit),
        "mwpl_utilization_pct": round(util_pct, 2),
        "warning_level": warning_level,
    }


_INDEX_LIMIT_LOCK = threading.Lock()
_LATEST_INDEX_LIMITS: Optional[dict[str, Any]] = None


def _parse_nse_index_deriv_limit_csv(
    raw_text: str,
) -> tuple[Optional[str], dict[str, dict[str, Any]]]:
    """Parse NSE Index_deriv_position_limit_DDMMYYYY.csv (NSE/SURV/77682)."""
    import csv
    import io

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
                        "[FnOBan] Ignoring malformed index limit field %s=%r: %s",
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


def _parse_nse_secban_csv(raw_text: str) -> tuple[Optional[str], list[str]]:
    """Parse NSE official fo_secban.csv into (YYYY-MM-DD, [symbols])."""

    if not raw_text or not raw_text.strip():
        return None, []

    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    parsed_date: Optional[str] = None
    symbols: list[str] = []

    for idx, line in enumerate(lines):
        if idx == 0 and ("BAN" in line.upper() or "TRADE DATE" in line.upper()):
            m = re.search(r"(\d{2}-[A-Za-z]{3}-\d{4}|\d{4}-\d{2}-\d{2})", line)
            if m:
                raw_d = m.group(1)
                for fmt in ("%d-%b-%Y", "%Y-%m-%d"):
                    try:
                        parsed_date = datetime.strptime(raw_d, fmt).strftime("%Y-%m-%d")
                        break
                    except ValueError:
                        continue
            continue

        # Standard NSE fo_secban.csv rows: "<slno>,<symbol>" or "<symbol>"
        parts = [p.strip().strip('"').upper() for p in line.split(",") if p.strip()]
        if not parts:
            continue
        candidate = parts[-1] if parts[0].isdigit() and len(parts) >= 2 else parts[0]
        if (
            candidate
            and re.fullmatch(r"[A-Z0-9&-]+", candidate)
            and candidate not in ("SYMBOL", "NIL", "NONE")
        ):
            symbols.append(canonical_symbol(candidate).upper())

    return parsed_date, sorted(set(symbols))


def fetch_and_record_nse_fno_ban(
    url: str = "https://nsearchives.nseindia.com/content/fo/fo_secban.csv",
    timeout: float = 10.0,
) -> Optional[FnoBanSnapshot]:
    """Fetch NSE official F&O ban CSV and persist snapshot. Returns None if unavailable."""
    import os
    import urllib.request

    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    urlopen_unpatched = getattr(urllib.request.urlopen, "__module__", "") == "urllib.request"
    if is_test_runner and urlopen_unpatched:
        return None

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "text/csv,text/plain,*/*",
            "Referer": "https://www.nseindia.com/",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        as_of_date, banned = _parse_nse_secban_csv(raw)
        if as_of_date is None and not banned and "BAN" not in raw.upper():
            logger.warning("[FnoBan] Unexpected NSE F&O ban response; skipping overwrite.")
            return None
        existing = get_fno_ban_snapshot()
        return record_fno_ban_update(
            banned_symbols=banned,
            mwpl_map=dict(existing.mwpl_utilization) if existing else None,
            as_of_date=as_of_date,
            source="NSE_OFFICIAL",
        )
    except Exception as exc:
        logger.debug(f"[FnoBan] NSE official F&O ban fetch unavailable: {exc}")
        return None


def update_mwpl_utilization_for_symbol(symbol: str, utilization_pct: float) -> None:
    """Persist an observed intraday/official MWPL utilization % without fabricating ban status."""
    if utilization_pct < 0:
        return
    clean = canonical_symbol(symbol).upper()
    with _BAN_LOCK:
        snap = get_fno_ban_snapshot() if _LATEST_SNAPSHOT is None else _LATEST_SNAPSHOT
        if snap is None:
            snap = FnoBanSnapshot(
                as_of_date=datetime.now(IST).strftime("%Y-%m-%d"),
                banned_symbols=[],
                mwpl_utilization={},
                provenance="FUT_EQ_INTRADAY",
            )
        snap.mwpl_utilization[clean] = round(float(utilization_pct), 2)
        snap.updated_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        _save_persisted_snapshot(snap)


def _parse_nse_combineoi_csv_full(
    raw_text: str,
) -> tuple[Optional[str], dict[str, float], dict[str, float], list[str]]:
    """Parse NSE combined OI/MWPL CSV into (as_of_date, mwpl_limits, mwpl_util_pct, derived_banned)."""
    import csv
    import io

    if not raw_text or not raw_text.strip():
        return None, {}, {}, []

    reader = csv.DictReader(io.StringIO(raw_text))
    if not reader.fieldnames:
        return None, {}, {}, []

    norm_fields = {f.strip().upper(): f for f in reader.fieldnames if f}

    def _find_col(
        exact_candidates: tuple[str, ...], contains_all: tuple[str, ...] = ()
    ) -> Optional[str]:
        for k in exact_candidates:
            if k in norm_fields:
                return norm_fields[k]
        if contains_all:
            for k_up, raw_col in norm_fields.items():
                if all(tok in k_up for tok in contains_all):
                    return raw_col
        return None

    sym_col = _find_col(("NSE SYMBOL", "SYMBOL", "SCRIP"), ("SYMBOL",))
    mwpl_col = _find_col(("MWPL", "MWPL LIMIT", "MWPL_LIMIT"), ("MWPL",))
    futeq_col = _find_col(
        ("FUTURE EQUIVALENT OPEN INTEREST", "FUTEQ OI", "FUTEQ OPEN INTEREST", "FUTEQ_OI"),
        ("FUTEQ", "OI"),
    )
    oi_col = _find_col(("OPEN INTEREST", "COMBINED OI", "OI", "COMBINED_OI"), ("OPEN INTEREST",))
    next_limit_col = _find_col(("LIMIT FOR NEXT DAY", "NEXT DAY LIMIT"), ("NEXT DAY", "LIMIT"))
    date_col = _find_col(("DATE", "TRADE DATE"), ("DATE",))
    if not sym_col or not mwpl_col:
        return None, {}, {}, []

    limits: dict[str, float] = {}
    utilization: dict[str, float] = {}
    banned: list[str] = []
    parsed_date: Optional[str] = None
    for row in reader:
        sym_raw = str(row.get(sym_col) or "").strip().upper()
        if not sym_raw:
            continue
        clean = canonical_symbol(sym_raw).upper()
        try:
            mwpl_val = float(str(row.get(mwpl_col) or "").replace(",", "").strip())
        except ValueError:
            continue
        if mwpl_val <= 0:
            continue
        limits[clean] = mwpl_val

        # Prefer SEBI Future-Equivalent OI when present; fall back to raw combined OI.
        eff_oi: Optional[float] = None
        for col in (futeq_col, oi_col):
            if col and row.get(col):
                try:
                    eff_oi = float(str(row.get(col) or "").replace(",", "").strip())
                    break
                except ValueError as e_mwpl:
                    logger.debug(f"[FnOBan] Unparseable OI/MWPL value for {clean}: {e_mwpl}")

        if eff_oi is not None and eff_oi >= 0:
            pct = round((eff_oi / mwpl_val) * 100.0, 2)
            utilization[clean] = pct
            if pct >= 95.0:
                banned.append(clean)

        if next_limit_col and row.get(next_limit_col):
            next_lim = str(row.get(next_limit_col) or "").strip().upper()
            if "NO FRESH" in next_lim:
                banned.append(clean)

        if not parsed_date and date_col and row.get(date_col):
            raw_d = str(row[date_col]).strip()
            for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
                try:
                    parsed_date = datetime.strptime(raw_d, fmt).strftime("%Y-%m-%d")
                    break
                except ValueError:
                    continue

    return parsed_date, limits, utilization, sorted(set(banned))


def _parse_nse_combineoi_csv(raw_text: str) -> tuple[Optional[str], dict[str, float], list[str]]:
    """Parse NSE combined OI/MWPL CSV into (as_of_date, {symbol: mwpl_limit}, banned_symbols)."""
    parsed_date, limits, _utilization, derived_banned = _parse_nse_combineoi_csv_full(raw_text)
    return parsed_date, limits, derived_banned


def fetch_and_record_nse_mwpl_limits(
    ref_date: Optional[datetime] = None,
    timeout: float = 10.0,
    lookback_days: int = 4,
) -> Optional[FnoBanSnapshot]:
    """Fetch official NSE combined OI/MWPL zip/csv (with weekday lookback) to populate MWPL limits & utilization."""
    import io
    import os
    import urllib.request
    import zipfile
    from datetime import timedelta

    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    urlopen_unpatched = getattr(urllib.request.urlopen, "__module__", "") == "urllib.request"
    if is_test_runner and urlopen_unpatched:
        return None

    dt_ref = ref_date or datetime.now(IST)
    max_back = max(0, int(lookback_days))
    for offset in range(0, max_back + 1):
        cand_dt = dt_ref - timedelta(days=offset)
        if offset > 0 and cand_dt.weekday() >= 5:
            continue
        ddmmyyyy = cand_dt.strftime("%d%m%Y")
        url = f"https://nsearchives.nseindia.com/archives/nsccl/mwpl/combineoi_{ddmmyyyy}.zip"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept": "*/*",
                "Referer": "https://www.nseindia.com/",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
            raw_csv = ""
            if raw_bytes[:2] == b"PK":
                with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                    csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                    if csv_names:
                        raw_csv = zf.read(csv_names[0]).decode("utf-8", errors="replace")
            else:
                raw_csv = raw_bytes.decode("utf-8", errors="replace")

            as_of_date, limits, parsed_util, derived_banned = _parse_nse_combineoi_csv_full(raw_csv)
            if not limits:
                continue
            existing = get_fno_ban_snapshot()
            existing_date = str(getattr(existing, "as_of_date", "") or "")
            mwpl_date = str(as_of_date or cand_dt.strftime("%Y-%m-%d"))
            has_authoritative_ban = bool(
                existing is not None
                and (
                    existing.provenance == "NSE_OFFICIAL"
                    or (existing.provenance == "CACHED_EOD" and existing_date >= mwpl_date)
                )
            )
            chosen_banned = (
                list(existing.banned_symbols) if has_authoritative_ban else derived_banned
            )
            # Seed from existing cache only for symbols absent from fresh official combineoi CSV.
            merged_mwpl_util = (
                dict(existing.mwpl_utilization) if (existing and existing.mwpl_utilization) else {}
            )
            merged_mwpl_util.update(parsed_util)
            # Preserve a newer authoritative fo_secban.csv date rather than regressing to prior-EOD combineoi date.
            chosen_date = (
                existing_date
                if (has_authoritative_ban and existing_date >= mwpl_date)
                else mwpl_date
            )
            return record_fno_ban_update(
                banned_symbols=chosen_banned,
                mwpl_map=merged_mwpl_util,
                as_of_date=chosen_date,
                source="NSE_OFFICIAL"
                if parsed_util
                else (existing.provenance if has_authoritative_ban else "NSE_OFFICIAL"),
                mwpl_limits_map=limits,
            )
        except Exception as exc:
            logger.debug(
                "[FnoBan] NSE MWPL combined OI fetch unavailable for %s: %s",
                ddmmyyyy,
                exc,
            )
            continue
    return None


def update_intraday_futeq_for_symbol(
    symbol: str,
    option_chain: list[Any],
    *,
    spot: float = 0.0,
    fut_oi: float = 0.0,
) -> dict[str, Any]:
    """Compute intraday SEBI FutEq utilization using persisted official MWPL denominator."""
    clean = canonical_symbol(symbol).upper()
    snap = get_fno_ban_snapshot()
    mwpl_limit = float((snap.mwpl_limits or {}).get(clean, 0.0) or 0.0)
    res = compute_intraday_futeq_utilization(
        clean,
        option_chain,
        fut_oi=fut_oi,
        mwpl_limit=mwpl_limit,
        spot=spot,
    )
    if res.get("status") == "AVAILABLE" and res.get("mwpl_utilization_pct") is not None:
        update_mwpl_utilization_for_symbol(clean, float(res["mwpl_utilization_pct"]))
    return res


def evaluate_mwpl_risk_tier(
    symbol: str,
    *,
    futeq_util_pct: Optional[float] = None,
) -> dict[str, Any]:
    """Classify proactive pre-ban MWPL tier (WATCH >=MWPL_WATCH_PCT/60%, IMMINENT >=85%, BANNED >=95%)."""
    try:
        from config.quant_policy import MWPL_WATCH_PCT as _mwpl_watch_pct
    except Exception:
        _mwpl_watch_pct = 60.0
    clean = canonical_symbol(symbol).upper()
    if clean in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
        return {
            "symbol": clean,
            "tier": "INDEX_EXEMPT",
            "mwpl_utilization_pct": None,
            "lot_scale": 1.0,
            "allow_fresh_entry": True,
        }

    banned = is_in_fno_ban(clean)
    util = float(futeq_util_pct) if futeq_util_pct is not None else get_mwpl_utilization(clean)
    if banned or (util is not None and util >= 95.0):
        return {
            "symbol": clean,
            "tier": "BANNED",
            "mwpl_utilization_pct": util,
            "lot_scale": 0.0,
            "allow_fresh_entry": False,
        }
    if util is None:
        return {
            "symbol": clean,
            "tier": "UNAVAILABLE",
            "mwpl_utilization_pct": None,
            "lot_scale": 1.0,
            "allow_fresh_entry": True,
        }
    if util >= 85.0:
        return {
            "symbol": clean,
            "tier": "IMMINENT_BAN_RISK",
            "mwpl_utilization_pct": round(util, 2),
            "lot_scale": 0.50,
            "allow_fresh_entry": True,
        }
    if util >= _mwpl_watch_pct:
        return {
            "symbol": clean,
            "tier": "ELEVATED_MWPL_WATCH",
            "mwpl_utilization_pct": round(util, 2),
            "lot_scale": 0.75,
            "allow_fresh_entry": True,
        }
    return {
        "symbol": clean,
        "tier": "NORMAL",
        "mwpl_utilization_pct": round(util, 2),
        "lot_scale": 1.0,
        "allow_fresh_entry": True,
    }
