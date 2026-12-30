"""market/pit_universe.py — Point-in-Time F&O Universe & Survivorship/Look-Ahead Auditor.

Combines TWO authoritative, zero-REST sources in priority order:
  1. **Official NSE UDiFF F&O Archive** (``warehouse/lake/udiff_fo/exchange=NFO/instrument=FUT``),
     materialized into ``cache/pit_fno_membership.json`` once per EOD after UDiFF sync.
     Gives 100% exchange-verified membership for every trading date present in the lake.
  2. **Effective-dated schedule deltas** from ``market.rule_schedule``
     (``FNO_SCHEDULED_EXCLUSIONS`` and ``FNO_SCHEDULED_ADDITIONS``) for dates outside the
     archived UDiFF lake range.

Provides ``reset_all()`` for hermetic test isolation and explicit provenance tags on every result.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from config.constants import IST
from config.paths import app_data_path
from market.instruments import canonical_symbol
from market.rule_schedule import (
    FNO_SCHEDULED_ADDITIONS,
    FNO_SCHEDULED_EXCLUSIONS,
    effective_lot_size,
)

logger = logging.getLogger("market.pit_universe")

_LOCK = threading.RLock()
_CACHED_MANIFEST: Optional[dict[str, Any]] = None
_CACHE_LOADED: bool = False


def _manifest_path() -> Path:
    cache_dir = app_data_path("cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / "pit_fno_membership.json"


def reset_all() -> None:
    """Clear in-memory PIT membership manifest cache (for hermetic tests)."""
    global _CACHED_MANIFEST, _CACHE_LOADED
    with _LOCK:
        _CACHED_MANIFEST = None
        _CACHE_LOADED = False


def _coerce_date(val: Optional[date | datetime | str]) -> date:
    if val is None:
        return datetime.now(IST).date()
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val).strip()[:10])


def _normalize_sym(symbol: str) -> str:
    raw = str(symbol or "").upper().strip()
    if ":" in raw:
        raw = raw.split(":", 1)[-1]
    return canonical_symbol(raw).upper().strip()


def load_pit_membership_manifest(*, force_reload: bool = False) -> Optional[dict[str, Any]]:
    """Load persisted exchange-derived PIT F&O membership manifest (or None if not built yet)."""
    global _CACHED_MANIFEST, _CACHE_LOADED
    with _LOCK:
        if _CACHE_LOADED and not force_reload:
            return _CACHED_MANIFEST
        p = _manifest_path()
        if not p.exists():
            _CACHED_MANIFEST = None
            _CACHE_LOADED = True
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("by_symbol"):
                _CACHED_MANIFEST = data
            else:
                _CACHED_MANIFEST = None
        except Exception as exc:
            logger.debug("[PITUniverse] Manifest load skipped: %s", exc)
            _CACHED_MANIFEST = None
        _CACHE_LOADED = True
        return _CACHED_MANIFEST


def _scan_exchange_fut_lake(
    lake_base: Path,
    exchange: str,
) -> tuple[dict[str, dict[str, Any]], set[str], int]:
    """Scan one exchange's UDiFF FUT Parquet tree into compact lossless symbol spans."""
    import pyarrow.parquet as pq

    ex_dir = lake_base / "udiff_fo" / f"exchange={exchange}" / "instrument=FUT"
    if not ex_dir.exists():
        return {}, set(), 0
    files = sorted(ex_dir.rglob("*.parquet"))
    if not files:
        return {}, set(), 0

    sym_dates: dict[str, set[str]] = {}
    all_dates: set[str] = set()
    for fp in files:
        try:
            tbl = pq.read_table(fp, columns=["ts", "underlying"])
        except Exception as exc:
            logger.debug("[PITUniverse] Skip unreadable %s file %s: %s", exchange, fp.name, exc)
            continue
        ts_col = tbl.column("ts").to_pylist()
        und_col = tbl.column("underlying").to_pylist()
        for raw_ts, raw_u in zip(ts_col, und_col):
            if raw_ts is None or raw_u is None:
                continue
            d_iso = str(raw_ts)[:10]
            if len(d_iso) != 10:
                continue
            sym = _normalize_sym(str(raw_u))
            if not sym:
                continue
            all_dates.add(d_iso)
            sym_dates.setdefault(sym, set()).add(d_iso)

    sorted_dates = sorted(all_dates)
    out: dict[str, dict[str, Any]] = {}
    for sym, d_set in sym_dates.items():
        s_list = sorted(d_set)
        first_d, last_d = s_list[0], s_list[-1]
        gaps = [d for d in sorted_dates if first_d < d < last_d and d not in d_set]
        entry: dict[str, Any] = {
            "first_seen": first_d,
            "last_seen": last_d,
            "sessions_seen": len(s_list),
            "exchange": exchange,
        }
        if gaps:
            entry["absent_dates"] = gaps
        out[sym] = entry
    return out, all_dates, len(files)


def build_pit_membership_from_udiff_fo(
    *,
    lake_root: Optional[Path] = None,
    exchanges: Sequence[str] = ("NFO", "BFO"),
    persist: bool = True,
) -> dict[str, Any]:
    """Build compact, lossless PIT F&O membership manifest across NFO + BFO UDiFF lakes."""
    base = lake_root or (app_data_path("warehouse") / "lake")
    by_exchange: dict[str, dict[str, Any]] = {}
    union_dates: set[str] = set()
    union_symbols: dict[str, dict[str, Any]] = {}
    total_files = 0

    for raw_ex in exchanges:
        ex_u = str(raw_ex or "").upper().strip()
        if not ex_u:
            continue
        sym_map, ex_dates, n_files = _scan_exchange_fut_lake(base, ex_u)
        total_files += n_files
        if not ex_dates:
            continue
        union_dates.update(ex_dates)
        s_ex_dates = sorted(ex_dates)
        by_exchange[ex_u] = {
            "min_date": s_ex_dates[0],
            "max_date": s_ex_dates[-1],
            "trading_dates_count": len(s_ex_dates),
            "symbols_count": len(sym_map),
            "files_scanned": n_files,
            "by_symbol": sym_map,
        }
        for sym, rec in sym_map.items():
            prev = union_symbols.get(sym)
            if prev is None:
                union_symbols[sym] = dict(rec)
            else:
                # Merge span conservatively when listed on both exchanges (keep NFO primary)
                first_d = min(str(prev["first_seen"]), str(rec["first_seen"]))
                last_d = max(str(prev["last_seen"]), str(rec["last_seen"]))
                prev["first_seen"] = first_d
                prev["last_seen"] = last_d
                prev["sessions_seen"] = max(int(prev["sessions_seen"]), int(rec["sessions_seen"]))
                if rec.get("absent_dates") and prev.get("absent_dates"):
                    prev["absent_dates"] = sorted(
                        set(prev["absent_dates"]).intersection(rec["absent_dates"])
                    )
                    if not prev["absent_dates"]:
                        prev.pop("absent_dates", None)
                else:
                    prev.pop("absent_dates", None)

    if not union_dates:
        return {"status": "UNAVAILABLE", "reason": "no udiff_fo FUT parquet files found"}

    sorted_dates = sorted(union_dates)
    manifest: dict[str, Any] = {
        "status": "OK",
        "provenance": "UDIFF_FO_EXCHANGE_ARCHIVE",
        "built_at": datetime.now(IST).isoformat(),
        "exchanges_covered": sorted(by_exchange.keys()),
        "min_date": sorted_dates[0],
        "max_date": sorted_dates[-1],
        "trading_dates_count": len(sorted_dates),
        "symbols_count": len(union_symbols),
        "files_scanned": total_files,
        "by_exchange": by_exchange,
        "by_symbol": union_symbols,
    }
    if persist:
        from engine.storage.atomic_json import atomic_write_json

        atomic_write_json(_manifest_path(), manifest, compact=True, fsync=False)
        with _LOCK:
            global _CACHED_MANIFEST, _CACHE_LOADED
            _CACHED_MANIFEST = manifest
            _CACHE_LOADED = True
    return manifest


def is_fno_eligible_as_of(
    symbol: str,
    as_of: Optional[date | datetime | str] = None,
    *,
    active_universe: Optional[Iterable[str]] = None,
    pit_manifest: Optional[dict[str, Any]] = None,
) -> tuple[bool, str]:
    """Return ``(eligible, reason)`` for a single-stock F&O symbol on ``as_of``."""
    ref_d = _coerce_date(as_of)
    ref_iso = ref_d.isoformat()
    clean = _normalize_sym(symbol)

    # 1. Explicit circular exclusions/additions stay authoritative for exact transition dates
    excl = FNO_SCHEDULED_EXCLUSIONS.get(clean)
    if excl is not None:
        eff_d = date.fromisoformat(excl["effective_date"])
        if ref_d < eff_d:
            return True, f"PRE_EXCLUSION_HISTORICAL:exits_{excl['effective_date']}"
        return False, f"POST_EXCLUSION:{excl['effective_date']}:{excl['circular']}"

    addn = FNO_SCHEDULED_ADDITIONS.get(clean)
    if addn is not None:
        eff_d = date.fromisoformat(addn["effective_date"])
        if ref_d < eff_d:
            return False, f"PRE_ADDITION:{addn['effective_date']}:{addn['circular']}"
        return True, f"POST_ADDITION:{addn['effective_date']}:{addn['circular']}"

    # 2. Exchange-published UDiFF F&O archive (when built and covering ref_d)
    man = pit_manifest if pit_manifest is not None else load_pit_membership_manifest()
    if isinstance(man, dict) and man.get("min_date") and man.get("max_date"):
        if str(man["min_date"]) <= ref_iso <= str(man["max_date"]):
            rec = (man.get("by_symbol") or {}).get(clean)
            if not isinstance(rec, dict):
                return False, f"ABSENT_IN_UDIFF_FO:{ref_iso}"
            first_s = str(rec.get("first_seen") or "")
            last_s = str(rec.get("last_seen") or "")
            if first_s <= ref_iso <= last_s and ref_iso not in (rec.get("absent_dates") or ()):
                return True, f"UDIFF_FO_CONFIRMED:{ref_iso}"
            return False, f"OUTSIDE_UDIFF_FO_SPAN:{first_s}..{last_s}"

    if active_universe is not None:
        active_set = {_normalize_sym(s) for s in active_universe if s}
        if clean in active_set:
            return True, "ACTIVE_UNIVERSE"
        return False, "NOT_IN_ACTIVE_UNIVERSE"
    return True, "UNTRACKED_ASSUMED_ACTIVE"


def get_fno_universe_as_of(
    as_of: Optional[date | datetime | str] = None,
    *,
    active_universe: Optional[Iterable[str]] = None,
    pit_manifest: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Reconstruct point-in-time single-stock F&O universe for ``as_of``."""
    ref_d = _coerce_date(as_of)
    ref_iso = ref_d.isoformat()

    man = pit_manifest if pit_manifest is not None else load_pit_membership_manifest()
    if (
        active_universe is None
        and isinstance(man, dict)
        and man.get("min_date")
        and man.get("max_date")
        and str(man["min_date"]) <= ref_iso <= str(man["max_date"])
    ):
        members = {
            sym
            for sym, rec in (man.get("by_symbol") or {}).items()
            if isinstance(rec, dict)
            and str(rec.get("first_seen") or "") <= ref_iso <= str(rec.get("last_seen") or "")
            and ref_iso not in (rec.get("absent_dates") or ())
        }
    else:
        if active_universe is None:
            from analysis.universe import get_universe

            base_syms = list(get_universe("fno_only") or [])
        else:
            base_syms = list(active_universe)
        members = {_normalize_sym(s) for s in base_syms if s}

    for sym, meta in FNO_SCHEDULED_EXCLUSIONS.items():
        eff_d = date.fromisoformat(meta["effective_date"])
        if ref_d < eff_d:
            members.add(sym)
        else:
            members.discard(sym)

    for sym, meta in FNO_SCHEDULED_ADDITIONS.items():
        eff_d = date.fromisoformat(meta["effective_date"])
        if ref_d < eff_d:
            members.discard(sym)
        else:
            members.add(sym)

    return sorted(s for s in members if s)


def get_pit_contract_lot_size(
    symbol: str,
    as_of: Optional[date | datetime | str] = None,
    *,
    default_lot: int = 1,
) -> int:
    """Resolve effective-dated contract lot size as of ``as_of`` (wrapper over rule_schedule SSOT)."""
    return effective_lot_size(symbol, expiry_date=_coerce_date(as_of), default_lot=default_lot)


def audit_backtest_universe_biases(
    symbols: Sequence[str],
    *,
    start_date: date | datetime | str,
    end_date: date | datetime | str,
    pit_manifest: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Audit a backtest universe for survivorship omissions and look-ahead inclusions."""
    start_d = _coerce_date(start_date)
    end_d = _coerce_date(end_date)
    sym_set = {_normalize_sym(s) for s in symbols if s}

    survivorship_omissions: list[dict[str, str]] = []
    for sym, meta in sorted(FNO_SCHEDULED_EXCLUSIONS.items()):
        eff_d = date.fromisoformat(meta["effective_date"])
        if start_d < eff_d and sym not in sym_set:
            survivorship_omissions.append(
                {
                    "symbol": sym,
                    "effective_exit_date": meta["effective_date"],
                    "circular": meta["circular"],
                    "note": "Exited during/after backtest start; omitting causes survivorship bias.",
                }
            )

    lookahead_inclusions: list[dict[str, str]] = []
    for sym, meta in sorted(FNO_SCHEDULED_ADDITIONS.items()):
        eff_d = date.fromisoformat(meta["effective_date"])
        if start_d < eff_d and sym in sym_set:
            lookahead_inclusions.append(
                {
                    "symbol": sym,
                    "effective_addition_date": meta["effective_date"],
                    "circular": meta["circular"],
                    "note": "Included before F&O addition date; requires PIT entry mask.",
                }
            )

    man = pit_manifest if pit_manifest is not None else load_pit_membership_manifest()
    udiff_covered = bool(isinstance(man, dict) and man.get("min_date") and man.get("max_date"))
    if udiff_covered:
        max_d = str(man["max_date"])
        for sym, rec in sorted((man.get("by_symbol") or {}).items()):
            if not isinstance(rec, dict):
                continue
            last_s = str(rec.get("last_seen") or "")
            if last_s and last_s < max_d and start_d.isoformat() <= last_s and sym not in sym_set:
                if not any(x["symbol"] == sym for x in survivorship_omissions):
                    survivorship_omissions.append(
                        {
                            "symbol": sym,
                            "effective_exit_date": last_s,
                            "circular": "UDIFF_FO_LAST_SEEN",
                            "note": "Stopped trading in NSE UDiFF F&O archive before max_date; omitting risks survivorship bias.",
                        }
                    )

    status = (
        "WARN_BIAS_DETECTED"
        if (survivorship_omissions or lookahead_inclusions)
        else ("CLEAN_UDIFF_VERIFIED" if udiff_covered else "CLEAN_FOR_TRACKED_TRANSITIONS")
    )
    return {
        "status": status,
        "start_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "symbols_checked": len(sym_set),
        "survivorship_omissions": survivorship_omissions,
        "lookahead_inclusions": lookahead_inclusions,
        "udiff_archive_range": (f"{man['min_date']}..{man['max_date']}" if udiff_covered else None),
        "provenance": "UDIFF_FO_EXCHANGE_ARCHIVE"
        if udiff_covered
        else "TRACKED_SCHEDULE_DELTAS_ONLY",
        "limitation": (
            "UDiFF F&O archive covers listed range; earlier dates fall back to tracked schedule deltas."
            if udiff_covered
            else "Covers transitions tracked in market.rule_schedule (Dec 2026+ circulars). Build UDiFF manifest for full coverage."
        ),
    }
