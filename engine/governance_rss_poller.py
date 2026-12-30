"""engine/governance_rss_poller.py — Hourly (EOH) Cached NSE LODR Corporate-Announcement Poller.

Polls free official NSE corporate announcements / RSS feeds off the hot scan path,
persists a bounded 30-day rolling cache (``cache/lodr_governance_latest.json``), and
exposes zero-network O(1) RAM lookups for ``engine.event_risk_shield``.

Safety & honesty invariants:
  - Never calls LLMs or trusts external text as instructions (delegates classification
    to ``engine.governance_event_shield``, which sanitizes and flags prompt injection).
  - Applies negative backoff (30 min) on HTTP 403/429/network errors so the scheduler
    never hammers NSE servers.
  - Missing/unpopulated cache returns ``None`` so callers report ``UNAVAILABLE`` honestly
    (never synthetic ``CLEAR``).
  - Provides ``reset_all()`` for hermetic test isolation.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_path
from engine.alert_identity import canonical_alert_symbol
from engine.governance_event_shield import classify_governance_disclosure

logger = logging.getLogger("engine.governance_rss_poller")

NSE_ANNOUNCEMENTS_API_URL = "https://www.nseindia.com/api/corporate-announcements?index=equities"
NSE_ANNOUNCEMENTS_RSS_URL = "https://nsearchives.nseindia.com/content/RSS/anb.xml"
_DEFAULT_MIN_INTERVAL_SEC: float = 1800.0
_NEGATIVE_BACKOFF_SEC: float = 1800.0
_RETENTION_DAYS: int = 30
_MAX_STORED_FILINGS: int = 1000

_LOCK = threading.RLock()
_LAST_ATTEMPT_MONO: float = 0.0
_NEGATIVE_BACKOFF_UNTIL_MONO: float = 0.0
_FILINGS_BY_SYMBOL: Optional[dict[str, list[dict[str, Any]]]] = None
_LAST_CACHE_LOAD_EPOCH: float = 0.0
_CACHE_TTL_SEC: float = 300.0


def _cache_path() -> Path:
    cache_dir = app_data_path("cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / "lodr_governance_latest.json"


def reset_all() -> None:
    """Reset in-memory poller throttles and cached index (for hermetic tests)."""
    global _LAST_ATTEMPT_MONO, _NEGATIVE_BACKOFF_UNTIL_MONO
    global _FILINGS_BY_SYMBOL, _LAST_CACHE_LOAD_EPOCH
    with _LOCK:
        _LAST_ATTEMPT_MONO = 0.0
        _NEGATIVE_BACKOFF_UNTIL_MONO = 0.0
        _FILINGS_BY_SYMBOL = None
        _LAST_CACHE_LOAD_EPOCH = 0.0


def _parse_nse_datetime(raw: str) -> Optional[str]:
    txt = str(raw or "").strip()
    if not txt:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(txt, fmt).replace(tzinfo=IST)
            return dt.astimezone(timezone.utc).isoformat()
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def _normalize_filing_rows(rows: list[dict[str, Any]], *, seen_iso: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = canonical_alert_symbol(str(row.get("symbol") or row.get("sm_name") or "")).upper()
        title = str(row.get("desc") or row.get("title") or "").strip()
        details = str(row.get("attchmntText") or row.get("details") or "").strip()
        if not sym or (not title and not details):
            continue
        pub_raw = str(row.get("an_dt") or row.get("sort_date") or row.get("published_at") or "")
        pub_iso = _parse_nse_datetime(pub_raw) or seen_iso
        url = row.get("attchmntFile") or row.get("source_url") or None
        out.append(
            {
                "symbol": sym,
                "title": title[:300],
                "details": details[:600],
                "published_at": pub_iso,
                "first_seen_at": str(row.get("first_seen_at") or seen_iso),
                "source_entity": str(row.get("source_entity") or "NSE"),
                "source_url": str(url)[:300] if url else None,
            }
        )
    return out


def _fetch_nse_announcements_json() -> list[dict[str, Any]]:
    from market.http_pool import get_nse_client

    client = get_nse_client()
    resp = client.get(NSE_ANNOUNCEMENTS_API_URL, timeout=10.0)
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        return payload["data"]
    return []


def _fetch_nse_rss_fallback() -> list[dict[str, Any]]:
    try:
        import feedparser
    except ImportError:
        return []
    from market.events import _parse_rss_pub_date

    feed = feedparser.parse(NSE_ANNOUNCEMENTS_RSS_URL)
    rows: list[dict[str, Any]] = []
    for entry in getattr(feed, "entries", [])[:150]:
        raw_title = str(entry.get("title") or "").strip()
        if not raw_title:
            continue
        # Common NSE RSS title format: "SYMBOL - Announcement subject"
        if " - " in raw_title:
            sym_part, desc_part = raw_title.split(" - ", 1)
        elif ":" in raw_title:
            sym_part, desc_part = raw_title.split(":", 1)
        else:
            continue
        sym_clean = sym_part.strip().upper()
        if not sym_clean or len(sym_clean) > 20 or " " in sym_clean:
            continue
        _, pub_iso = _parse_rss_pub_date(str(entry.get("published") or ""))
        rows.append(
            {
                "symbol": sym_clean,
                "title": desc_part.strip(),
                "details": str(entry.get("summary") or "").strip(),
                "published_at": pub_iso,
                "source_entity": "NSE_RSS",
                "source_url": str(entry.get("link") or "") or None,
            }
        )
    return rows


def _index_filings(filings: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    idx: dict[str, list[dict[str, Any]]] = {}
    for row in filings:
        sym = canonical_alert_symbol(str(row.get("symbol") or "")).upper()
        if sym:
            idx.setdefault(sym, []).append(row)
    return idx


def _load_disk_cache_locked(*, force: bool = False) -> Optional[dict[str, list[dict[str, Any]]]]:
    global _FILINGS_BY_SYMBOL, _LAST_CACHE_LOAD_EPOCH
    now_ep = time.time()
    if (
        not force
        and _FILINGS_BY_SYMBOL is not None
        and (now_ep - _LAST_CACHE_LOAD_EPOCH) < _CACHE_TTL_SEC
    ):
        return _FILINGS_BY_SYMBOL

    p = _cache_path()
    if not p.exists():
        _FILINGS_BY_SYMBOL = None
        _LAST_CACHE_LOAD_EPOCH = now_ep
        return None
    try:
        import json

        raw = json.loads(p.read_text(encoding="utf-8"))
        rows = raw.get("filings")
        if not isinstance(rows, list):
            return None
        _FILINGS_BY_SYMBOL = _index_filings(rows)
        _LAST_CACHE_LOAD_EPOCH = now_ep
        return _FILINGS_BY_SYMBOL
    except Exception as exc:
        logger.debug("[LODRPoller] Could not load disk cache: %s", exc)
        return None


def get_cached_governance_filings(symbol: str) -> Optional[list[dict[str, Any]]]:
    """Zero-network O(1) lookup of cached NSE governance filings for ``symbol`` (or None if cache absent)."""
    clean = canonical_alert_symbol(symbol).upper()
    with _LOCK:
        idx = _load_disk_cache_locked()
        if idx is None:
            return None
        return list(idx.get(clean, ()))


def get_governance_feed_summary() -> dict[str, Any]:
    """Return compact local-cache summary of active LODR governance red flags."""
    with _LOCK:
        idx = _load_disk_cache_locked()
        if idx is None:
            return {
                "status": "UNAVAILABLE",
                "symbols_with_filings": 0,
                "flagged_symbols": [],
                "critical_count": 0,
                "high_count": 0,
            }
        flagged: list[dict[str, Any]] = []
        crit = 0
        high = 0
        for sym, rows in sorted(idx.items()):
            for row in rows:
                hit = classify_governance_disclosure(
                    str(row.get("title") or ""),
                    symbol=sym,
                    details=str(row.get("details") or ""),
                    published_at=row.get("published_at"),
                    first_seen_at=row.get("first_seen_at"),
                    source_entity=str(row.get("source_entity") or "NSE"),
                    source_url=row.get("source_url"),
                )
                if hit is not None:
                    if hit.severity == "CRITICAL":
                        crit += 1
                    else:
                        high += 1
                    flagged.append(hit.to_dict())
        return {
            "status": "AVAILABLE",
            "symbols_with_filings": len(idx),
            "critical_count": crit,
            "high_count": high,
            "flagged_symbols": flagged[:50],
        }


def poll_lodr_governance_announcements(
    *,
    force: bool = False,
    min_interval_sec: float = _DEFAULT_MIN_INTERVAL_SEC,
    now_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """Fetch, sanitize, deduplicate, and persist NSE corporate announcements (EOH-safe)."""
    global _LAST_ATTEMPT_MONO, _NEGATIVE_BACKOFF_UNTIL_MONO
    global _FILINGS_BY_SYMBOL, _LAST_CACHE_LOAD_EPOCH

    now_mono = time.monotonic()
    with _LOCK:
        if not force:
            if now_mono < _NEGATIVE_BACKOFF_UNTIL_MONO:
                return {"status": "BACKOFF", "reason": "negative_backoff_active"}
            if _LAST_ATTEMPT_MONO > 0.0 and (now_mono - _LAST_ATTEMPT_MONO) < float(
                min_interval_sec
            ):
                return {"status": "THROTTLED", "reason": "min_interval_not_elapsed"}
        _LAST_ATTEMPT_MONO = now_mono

    ref = now_dt or datetime.now(IST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    seen_iso = ref.astimezone(timezone.utc).isoformat()
    cutoff_iso = (ref.astimezone(timezone.utc) - timedelta(days=_RETENTION_DAYS)).isoformat()

    raw_rows: list[dict[str, Any]] = []
    source_used = "UNAVAILABLE"
    fetch_err = ""
    try:
        raw_rows = _fetch_nse_announcements_json()
        if raw_rows:
            source_used = "NSE_ANNOUNCEMENTS_API"
    except Exception as exc_api:
        fetch_err = str(exc_api)[:160]
        logger.debug("[LODRPoller] NSE API fetch unavailable: %s", fetch_err)

    if not raw_rows:
        try:
            raw_rows = _fetch_nse_rss_fallback()
            if raw_rows:
                source_used = "NSE_RSS_FALLBACK"
        except Exception as exc_rss:
            fetch_err = f"{fetch_err}; rss:{exc_rss}"[:200]
            logger.debug("[LODRPoller] NSE RSS fallback unavailable: %s", exc_rss)

    if not raw_rows:
        with _LOCK:
            _NEGATIVE_BACKOFF_UNTIL_MONO = time.monotonic() + _NEGATIVE_BACKOFF_SEC
        return {"status": "UNAVAILABLE", "source": source_used, "error": fetch_err}

    new_norm = _normalize_filing_rows(raw_rows, seen_iso=seen_iso)
    # Merge with existing cache preserving original first_seen_at for causal replay integrity
    import json
    from engine.storage.atomic_json import atomic_write_json

    cache_file = _cache_path()
    existing: list[dict[str, Any]] = []
    if cache_file.exists():
        try:
            existing = list(
                (json.loads(cache_file.read_text(encoding="utf-8"))).get("filings") or []
            )
        except Exception:
            existing = []

    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in existing:
        if not isinstance(row, dict):
            continue
        pub = str(row.get("published_at") or "")
        if pub and pub < cutoff_iso:
            continue
        key = (
            str(row.get("symbol") or ""),
            str(row.get("title") or "")[:120],
            pub[:19],
        )
        merged[key] = row

    flagged_new = 0
    added = 0
    for row in new_norm:
        key = (row["symbol"], row["title"][:120], str(row.get("published_at") or "")[:19])
        if key not in merged:
            merged[key] = row
            added += 1
            if classify_governance_disclosure(
                row["title"], symbol=row["symbol"], details=row["details"]
            ):
                flagged_new += 1

    all_rows = sorted(
        merged.values(),
        key=lambda r: str(r.get("published_at") or r.get("first_seen_at") or ""),
        reverse=True,
    )[:_MAX_STORED_FILINGS]

    atomic_write_json(
        cache_file,
        {
            "updated_at": seen_iso,
            "source": source_used,
            "filings_count": len(all_rows),
            "filings": all_rows,
        },
        compact=True,
        fsync=False,
    )
    with _LOCK:
        _FILINGS_BY_SYMBOL = _index_filings(all_rows)
        _LAST_CACHE_LOAD_EPOCH = time.time()

    return {
        "status": "SUCCESS",
        "source": source_used,
        "fetched_raw": len(raw_rows),
        "new_filings_added": added,
        "new_flagged_disclosures": flagged_new,
        "total_cached": len(all_rows),
    }
