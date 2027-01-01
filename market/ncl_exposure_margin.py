"""market/ncl_exposure_margin.py — Authoritative NCL 15% Additional Exposure Margin Registry.

Primary source (verified 2027-01-01):
  - NCL Circular ``NCL/CMPT/77998`` (Ref. ``0139/2026``, issued 16 Dec 2026, eff. 1 Jan 2027)
    ``https://nsearchives.nseindia.com/content/circulars/CMPT77998.zip`` (contains ``Annexure 1.xlsx``).
  - Rule: Additional 15% exposure margin applies to F&O securities where the top 10 clients
    collectively hold >20% of MWPL (3-month rolling review, updated monthly). When ASM also
    applies, clearing corporations charge the higher of ASM or 15% (non-cumulative).

Zero-Hardcoding & Honest-Gap Invariants:
  - Never hardcode the drifting monthly stock list inside Python source.
  - Missing or uninitialized cache returns explicit ``UNKNOWN`` (never ``NOT_LISTED``).
  - Network fetches are skipped automatically during pytest unless ``urlopen`` is patched.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import threading
import urllib.request
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Optional

from config.constants import IST, NSE_INDEX_OPTION_ROOTS, BSE_INDEX_OPTION_ROOTS
from config.paths import app_data_path
from market.instruments import canonical_symbol
from market.rule_schedule import (
    NCL_ADDITIONAL_EXPOSURE_MARGIN_EFFECTIVE_DATE,
    NCL_ADDITIONAL_EXPOSURE_MARGIN_PCT,
)

logger = logging.getLogger("market.ncl_exposure_margin")

DEFAULT_NCL_EXPOSURE_MARGIN_URL = "https://nsearchives.nseindia.com/content/circulars/CMPT77998.zip"
DEFAULT_NCL_CIRCULAR_REF = "NCL/CMPT/77998 (Circular 0139/2026)"

_LOCK = threading.RLock()
_INDEX_ROOTS: frozenset[str] = (
    NSE_INDEX_OPTION_ROOTS | BSE_INDEX_OPTION_ROOTS | frozenset({"NIFTYNXT50"})
)


@dataclass
class NclExposureMarginSnapshot:
    effective_date: str
    circular_ref: str
    symbols: list[str] = field(default_factory=list)
    isin_map: dict[str, str] = field(default_factory=dict)
    margin_pct: float = NCL_ADDITIONAL_EXPOSURE_MARGIN_PCT
    provenance: str = "NCL_OFFICIAL"  # "NCL_OFFICIAL" | "CACHED_OFFICIAL" | "EMPTY_DEFAULT"
    updated_at: str = ""

    def __post_init__(self) -> None:
        if not self.updated_at:
            self.updated_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_LATEST_SNAPSHOT: Optional[NclExposureMarginSnapshot] = None
_LATEST_DISK_MTIME: float = 0.0


def _cache_path():
    return app_data_path("cache") / "ncl_exposure_margin_latest.json"


def reset_all() -> None:
    """Clear in-memory snapshot for hermetic test isolation."""
    global _LATEST_SNAPSHOT, _LATEST_DISK_MTIME
    with _LOCK:
        _LATEST_SNAPSHOT = None
        _LATEST_DISK_MTIME = 0.0


def _load_persisted_snapshot() -> Optional[NclExposureMarginSnapshot]:
    path = _cache_path()
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return NclExposureMarginSnapshot(
            effective_date=str(raw.get("effective_date") or ""),
            circular_ref=str(raw.get("circular_ref") or ""),
            symbols=sorted({canonical_symbol(s).upper() for s in raw.get("symbols", []) if s}),
            isin_map={
                canonical_symbol(k).upper(): str(v).strip().upper()
                for k, v in (raw.get("isin_map") or {}).items()
                if k and v
            },
            margin_pct=float(raw.get("margin_pct") or NCL_ADDITIONAL_EXPOSURE_MARGIN_PCT),
            provenance="CACHED_OFFICIAL",
            updated_at=str(raw.get("updated_at") or ""),
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.debug("[NclMargin] Failed loading persisted snapshot: %s", exc)
        return None


def _save_persisted_snapshot(snap: NclExposureMarginSnapshot) -> None:
    from engine.storage.atomic_json import atomic_write_json

    try:
        atomic_write_json(_cache_path(), snap.to_dict(), indent=2, fsync=False)
    except OSError as exc:
        logger.debug("[NclMargin] Failed saving snapshot: %s", exc)


def _extract_underlying_symbol(symbol: str) -> str:
    clean = canonical_symbol(symbol).upper()
    for idx in _INDEX_ROOTS:
        if clean == idx or clean.startswith(idx):
            return idx
    m = re.match(r"^([A-Z0-9&-]+?)(?:\d{2}[A-Z]{3}|\d{2}[0-9A-Z]{3})", clean)
    return m.group(1) if m else clean


def parse_ncl_exposure_margin_xlsx(xlsx_bytes: bytes) -> tuple[list[str], dict[str, str]]:
    """Parse NCL Annexure ``.xlsx`` rows containing Symbol (and optional ISIN) columns."""
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    try:
        symbols: set[str] = set()
        isin_map: dict[str, str] = {}
        for ws in wb.worksheets:
            sym_idx: Optional[int] = None
            isin_idx: Optional[int] = None
            for row in ws.iter_rows(values_only=True):
                cells = [str(c).strip() if c is not None else "" for c in row]
                upper = [c.upper() for c in cells]
                if sym_idx is None:
                    for i, txt in enumerate(upper):
                        if txt in ("SYMBOL", "NSE SYMBOL", "SCRIP SYMBOL", "UNDERLYING"):
                            sym_idx = i
                        elif txt == "ISIN":
                            isin_idx = i
                    continue
                if sym_idx >= len(cells):
                    continue
                raw_sym = cells[sym_idx].upper().strip()
                if not raw_sym or not re.fullmatch(r"[A-Z0-9&-]+", raw_sym):
                    continue
                canon = canonical_symbol(raw_sym).upper()
                symbols.add(canon)
                if isin_idx is not None and isin_idx < len(cells) and cells[isin_idx]:
                    isin_map[canon] = cells[isin_idx].upper().strip()
        return sorted(symbols), isin_map
    finally:
        wb.close()


def parse_ncl_exposure_margin_csv(raw_text: str) -> tuple[list[str], dict[str, str]]:
    """Parse CSV variant of NCL additional exposure margin annexure."""
    if not raw_text or not raw_text.strip():
        return [], {}
    reader = csv.DictReader(io.StringIO(raw_text))
    if not reader.fieldnames:
        return [], {}
    norm = {f.strip().upper(): f for f in reader.fieldnames if f}
    sym_col = next(
        (norm[k] for k in ("SYMBOL", "NSE SYMBOL", "SCRIP SYMBOL", "UNDERLYING") if k in norm),
        None,
    )
    if not sym_col:
        return [], {}
    isin_col = norm.get("ISIN")
    symbols: set[str] = set()
    isin_map: dict[str, str] = {}
    for row in reader:
        raw_sym = str(row.get(sym_col) or "").upper().strip()
        if not raw_sym or not re.fullmatch(r"[A-Z0-9&-]+", raw_sym):
            continue
        canon = canonical_symbol(raw_sym).upper()
        symbols.add(canon)
        if isin_col and row.get(isin_col):
            isin_map[canon] = str(row[isin_col]).upper().strip()
    return sorted(symbols), isin_map


def parse_ncl_exposure_margin_zip(raw_bytes: bytes) -> tuple[list[str], dict[str, str]]:
    """Extract symbols from an official NCL ZIP package containing Annexure ``.xlsx`` or ``.csv``."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        xlsx_names = [n for n in zf.namelist() if n.lower().endswith(".xlsx")]
        for name in xlsx_names:
            syms, isins = parse_ncl_exposure_margin_xlsx(zf.read(name))
            if syms:
                return syms, isins
        csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        for name in csv_names:
            syms, isins = parse_ncl_exposure_margin_csv(
                zf.read(name).decode("utf-8", errors="replace")
            )
            if syms:
                return syms, isins
    return [], {}


def record_ncl_exposure_margin_update(
    symbols: list[str],
    *,
    effective_date: Optional[str] = None,
    circular_ref: str = DEFAULT_NCL_CIRCULAR_REF,
    isin_map: Optional[dict[str, str]] = None,
    margin_pct: float = NCL_ADDITIONAL_EXPOSURE_MARGIN_PCT,
    source: str = "NCL_OFFICIAL",
) -> NclExposureMarginSnapshot:
    """Persist an authoritative NCL additional exposure margin snapshot."""
    global _LATEST_SNAPSHOT, _LATEST_DISK_MTIME
    eff_str = effective_date or NCL_ADDITIONAL_EXPOSURE_MARGIN_EFFECTIVE_DATE.isoformat()
    clean_syms = sorted({canonical_symbol(s).upper() for s in symbols if s})
    snap = NclExposureMarginSnapshot(
        effective_date=eff_str,
        circular_ref=circular_ref,
        symbols=clean_syms,
        isin_map={
            canonical_symbol(k).upper(): str(v).upper().strip()
            for k, v in (isin_map or {}).items()
            if k and v
        },
        margin_pct=float(margin_pct),
        provenance=source,
        updated_at=datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
    )
    with _LOCK:
        _LATEST_SNAPSHOT = snap
        _save_persisted_snapshot(snap)
        try:
            _LATEST_DISK_MTIME = _cache_path().stat().st_mtime if _cache_path().exists() else 0.0
        except OSError:
            _LATEST_DISK_MTIME = 0.0
    logger.info(
        "[NclMargin] Recorded %d securities for +%.1f%% exposure margin (%s, eff. %s)",
        len(clean_syms),
        snap.margin_pct,
        circular_ref,
        eff_str,
    )
    return snap


def get_ncl_exposure_margin_snapshot() -> NclExposureMarginSnapshot:
    """Return active snapshot (auto-reloading when compute worker refreshes disk)."""
    global _LATEST_SNAPSHOT, _LATEST_DISK_MTIME
    path = _cache_path()
    with _LOCK:
        if _LATEST_SNAPSHOT is None:
            _LATEST_SNAPSHOT = _load_persisted_snapshot()
            try:
                _LATEST_DISK_MTIME = path.stat().st_mtime if path.exists() else 0.0
            except OSError:
                _LATEST_DISK_MTIME = 0.0
            if _LATEST_SNAPSHOT is None:
                _LATEST_SNAPSHOT = NclExposureMarginSnapshot(
                    effective_date="",
                    circular_ref="",
                    symbols=[],
                    provenance="EMPTY_DEFAULT",
                )
        elif _LATEST_SNAPSHOT.provenance == "CACHED_OFFICIAL" and path.exists():
            try:
                disk_mtime = path.stat().st_mtime
                if disk_mtime > _LATEST_DISK_MTIME:
                    reloaded = _load_persisted_snapshot()
                    if reloaded is not None:
                        _LATEST_SNAPSHOT = reloaded
                        _LATEST_DISK_MTIME = disk_mtime
            except OSError as exc:
                logger.debug("[NclMargin] Stat check skipped for %s: %s", path, exc)
        return _LATEST_SNAPSHOT


def fetch_and_record_ncl_exposure_margin(
    url: Optional[str] = None,
    *,
    effective_date: Optional[str] = None,
    circular_ref: Optional[str] = None,
    timeout: float = 15.0,
) -> Optional[NclExposureMarginSnapshot]:
    """Fetch official NCL additional exposure margin circular ZIP/CSV and persist it."""
    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    urlopen_unpatched = getattr(urllib.request.urlopen, "__module__", "") == "urllib.request"
    if is_test_runner and urlopen_unpatched:
        return None

    target_url = (
        url
        or os.environ.get("NCL_EXPOSURE_MARGIN_URL", "").strip()
        or DEFAULT_NCL_EXPOSURE_MARGIN_URL
    )
    target_ref = (
        circular_ref
        or os.environ.get("NCL_EXPOSURE_MARGIN_CIRCULAR", "").strip()
        or DEFAULT_NCL_CIRCULAR_REF
    )
    req = urllib.request.Request(
        target_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "*/*",
            "Referer": "https://www.nseindia.com/",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
        if raw_bytes[:2] == b"PK":
            syms, isins = parse_ncl_exposure_margin_zip(raw_bytes)
        else:
            syms, isins = parse_ncl_exposure_margin_csv(raw_bytes.decode("utf-8", errors="replace"))
        if not syms:
            logger.warning(
                "[NclMargin] No securities parsed from %s; preserving prior cache.", target_url
            )
            return None
        return record_ncl_exposure_margin_update(
            syms,
            effective_date=effective_date
            or NCL_ADDITIONAL_EXPOSURE_MARGIN_EFFECTIVE_DATE.isoformat(),
            circular_ref=target_ref,
            isin_map=isins,
            source="NCL_OFFICIAL",
        )
    except Exception as exc:
        logger.warning("[NclMargin] Official NCL exposure margin fetch unavailable: %s", exc)
        return None


def get_ncl_exposure_margin_advisory(
    symbol: str,
    *,
    as_of: Optional[date] = None,
) -> dict[str, Any]:
    """Return non-blocking NCL +15% additional exposure margin advisory for ``symbol``."""
    ref_d = as_of or datetime.now(IST).date()
    underlying = _extract_underlying_symbol(symbol)
    if underlying in _INDEX_ROOTS:
        return {
            "symbol": underlying,
            "status": "INDEX_EXEMPT",
            "additional_margin_pct": 0.0,
            "effective_date": None,
            "circular_ref": None,
            "provenance": "RULE_SCHEDULE",
            "non_cumulative_with_asm": True,
        }
    if ref_d < NCL_ADDITIONAL_EXPOSURE_MARGIN_EFFECTIVE_DATE:
        return {
            "symbol": underlying,
            "status": "PRE_EFFECTIVE",
            "additional_margin_pct": 0.0,
            "effective_date": NCL_ADDITIONAL_EXPOSURE_MARGIN_EFFECTIVE_DATE.isoformat(),
            "circular_ref": None,
            "provenance": "RULE_SCHEDULE",
            "non_cumulative_with_asm": True,
        }

    snap = get_ncl_exposure_margin_snapshot()
    if snap.provenance == "EMPTY_DEFAULT" or not snap.symbols:
        return {
            "symbol": underlying,
            "status": "UNKNOWN",
            "additional_margin_pct": None,
            "effective_date": snap.effective_date or None,
            "circular_ref": snap.circular_ref or None,
            "provenance": snap.provenance,
            "non_cumulative_with_asm": True,
        }

    # Warn if snapshot is >45 days past its effective_date (monthly rolling list needs refresh).
    is_stale = False
    if snap.effective_date:
        try:
            eff_d = date.fromisoformat(snap.effective_date[:10])
            is_stale = (ref_d - eff_d).days > 45
        except ValueError:
            is_stale = False

    if is_stale:
        return {
            "symbol": underlying,
            "status": "UNKNOWN",
            "additional_margin_pct": None,
            "effective_date": snap.effective_date,
            "circular_ref": snap.circular_ref,
            "provenance": "STALE_SNAPSHOT",
            "non_cumulative_with_asm": True,
        }

    listed = underlying in set(snap.symbols)
    return {
        "symbol": underlying,
        "status": "ACTIVE_15PCT" if listed else "NOT_LISTED",
        "additional_margin_pct": snap.margin_pct if listed else 0.0,
        "effective_date": snap.effective_date,
        "circular_ref": snap.circular_ref,
        "provenance": snap.provenance,
        "non_cumulative_with_asm": True,
    }
