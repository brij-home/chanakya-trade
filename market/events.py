"""
market/events.py
────────────────
Market calendar: F&O expiry dates, earnings, RBI policy, corporate actions.
All data sourced from public endpoints (NSE, RBI websites).
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_path
from market.http_pool import get_nse_client
from market.single_flight_cache import SingleFlightCache

logger = logging.getLogger("market.events")

_EVENTS_CACHE = SingleFlightCache[Any](
    soft_ttl=900.0,
    hard_ttl=3600.0,
    max_size=128,
    name="market_events",
)
try:
    from engine.memory_guard import register_trim_callback

    register_trim_callback(_EVENTS_CACHE.invalidate)
except Exception as _mg_err:
    logger.debug(f"[market.events] memory_guard trim hook unavailable: {_mg_err}")


def clear_events_cache() -> None:
    """Evict in-memory event calendar caches for hermetic tests and memory pressure."""
    _EVENTS_CACHE.invalidate()
    _NEGATIVE_BACKOFF_UNTIL.clear()


def _events_persist_enabled() -> bool:
    return os.environ.get("CHANAKYA_TESTING") != "1" and "PYTEST_CURRENT_TEST" not in os.environ


def _event_cache_file(kind: str, session_date: Optional[date] = None) -> Path:
    d_str = (session_date or datetime.now(IST).date()).strftime("%Y%m%d")
    cache_dir = app_data_path("cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"events_{kind}_{d_str}.json"


def _read_disk_event_cache(
    kind: str, max_age_sec: float = 3600.0
) -> Optional[list[dict[str, Any]]]:
    try:
        path = _event_cache_file(kind)
        if not path.exists():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        ts = float(raw.get("ts", 0.0) or 0.0)
        if (time.time() - ts) > max_age_sec:
            return None
        items = raw.get("items")
        return items if isinstance(items, list) else None
    except Exception as e_rd:
        logger.debug(f"[market.events] Disk event cache read skipped ({kind}): {e_rd}")
        return None


def _write_disk_event_cache(kind: str, items: list[Any]) -> None:
    try:
        from engine.storage.atomic_json import atomic_write_json

        path = _event_cache_file(kind)
        payload = {
            "ts": time.time(),
            "items": [asdict(x) if hasattr(x, "__dataclass_fields__") else x for x in items],
        }
        atomic_write_json(path, payload, compact=True)
    except Exception as e_wr:
        logger.debug(f"[market.events] Disk event cache write skipped ({kind}): {e_wr}")


try:
    import feedparser

    _FEEDPARSER_AVAILABLE = True
except ImportError:
    _FEEDPARSER_AVAILABLE = False


# ── Result types ─────────────────────────────────────────────


@dataclass
class ExpiryDates:
    weekly: date  # nearest weekly expiry from the effective-dated exchange calendar
    monthly: date  # nearest monthly expiry from the effective-dated exchange calendar
    next_monthly: date  # following month's expiry


@dataclass
class EarningsEvent:
    symbol: str
    company: str
    date: str  # "YYYY-MM-DD"
    purpose: str  # "Quarterly Results", "Board Meeting" etc.
    published_at: Optional[str] = None
    first_seen_at: Optional[str] = None
    revision_id: Optional[str] = None
    source_entity: str = "NSE"


@dataclass
class RBIEvent:
    date: str
    event: str
    rate: Optional[float] = None  # repo rate after decision
    published_at: Optional[str] = None
    first_seen_at: Optional[str] = None
    revision_id: Optional[str] = None
    source_entity: str = "RBI"


@dataclass
class CorporateAction:
    symbol: str
    action: str  # "Dividend", "Bonus", "Split", "Rights"
    ex_date: str
    details: str
    published_at: Optional[str] = None
    first_seen_at: Optional[str] = None
    revision_id: Optional[str] = None
    source_entity: str = "NSE"


def filter_events_as_of(
    events: list[Any],
    as_of: datetime | str,
) -> list[Any]:
    """
    Filter events to prevent lookahead bias in backtest/replay.
    Only includes events whose first_seen_at (or published_at / date) is <= as_of.
    """
    if not events:
        return []

    from datetime import timezone

    if isinstance(as_of, str):
        try:
            as_of_dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
        except ValueError:
            as_of_dt = datetime.strptime(as_of[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    else:
        as_of_dt = as_of

    if as_of_dt.tzinfo is None:
        as_of_dt = as_of_dt.replace(tzinfo=timezone.utc)

    valid_events = []
    for ev in events:
        ts_str = getattr(ev, "first_seen_at", None) or getattr(ev, "published_at", None)
        if ts_str:
            try:
                ev_dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
                if ev_dt.tzinfo is None:
                    ev_dt = ev_dt.replace(tzinfo=timezone.utc)
                if ev_dt <= as_of_dt:
                    valid_events.append(ev)
                continue
            except Exception as e_ts:
                logger.debug(f"[market.events] Failed parsing ISO timestamp '{ts_str}': {e_ts}")

        d_str = getattr(ev, "date", None) or getattr(ev, "ex_date", None)
        if d_str:
            try:
                ev_d = datetime.strptime(str(d_str)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if ev_d <= as_of_dt:
                    valid_events.append(ev)
            except Exception as e_d:
                logger.debug(f"[market.events] Failed parsing date '{d_str}': {e_d}")
    return valid_events


# ── F&O Expiry Dates ─────────────────────────────────────────


def _last_thursday(year: int, month: int) -> date:
    """Compatibility name returning the effective-dated NSE monthly expiry."""
    from market.rule_schedule import monthly_expiry
    from market.calendar import get_adjusted_expiry_date

    return get_adjusted_expiry_date(monthly_expiry(year, month, "NSE"), "NFO")


def _next_thursday(from_date: date = None) -> date:
    """Compatibility name returning the next canonical NIFTY weekly expiry."""
    from market.calendar import get_nearest_weekly_expiry

    return get_nearest_weekly_expiry("NIFTY", ref_date=from_date or datetime.now(IST).date())


def get_expiry_dates() -> ExpiryDates:
    """
    Calculate current week/month/next-month F&O expiry dates through the
    effective-dated exchange calendar.
    """
    today = datetime.now(IST).date()
    year, month = today.year, today.month

    # Weekly NIFTY expiry; calendar resolver applies holidays and dated rules.
    from market.calendar import get_nearest_weekly_expiry

    weekly = get_nearest_weekly_expiry("NIFTY", ref_date=today)

    # Monthly NSE expiry from the same rule schedule.
    monthly = _monthly_contract_expiry(year, month)
    if monthly < today:
        # Current month already expired — move to next month
        nm = month + 1 if month < 12 else 1
        ny = year if month < 12 else year + 1
        monthly = _monthly_contract_expiry(ny, nm)

    # Next monthly
    if monthly.month == 12:
        nm2, ny2 = 1, monthly.year + 1
    else:
        nm2, ny2 = monthly.month + 1, monthly.year
    next_monthly = _monthly_contract_expiry(ny2, nm2)

    from market.calendar import get_adjusted_expiry_date

    return ExpiryDates(
        weekly=get_adjusted_expiry_date(weekly, "NFO"),
        monthly=get_adjusted_expiry_date(monthly, "NFO"),
        next_monthly=get_adjusted_expiry_date(next_monthly, "NFO"),
    )


# ── Earnings Calendar ─────────────────────────────────────────

NSE_CORP_CALENDAR_URL = "https://www.nseindia.com/api/event-calendar"
BSE_FORTHCOMING_RESULTS_URL = "https://api.bseindia.com/BseIndiaAPI/api/DownloadCSV1/w"
_NEGATIVE_BACKOFF_UNTIL: dict[str, float] = {}
_NEGATIVE_BACKOFF_SEC = 600.0


def _fetch_bse_forthcoming_results(today: date, max_cutoff: date) -> list[EarningsEvent]:
    """Fetch upcoming corporate results from BSE's public DownloadCSV1 feed."""
    import csv
    import io
    from market.http_pool import get_shared_client

    r = get_shared_client().get(
        BSE_FORTHCOMING_RESULTS_URL,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.bseindia.com/",
        },
        timeout=8.0,
    )
    r.raise_for_status()
    text = r.text or ""
    if not text.strip():
        return []

    events: list[EarningsEvent] = []
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("Security Name") or row.get("Symbol") or "").strip().upper()
        comp = str(row.get("Company name") or row.get("Company Name") or sym).strip()
        raw_dt = str(row.get("Result Date") or "").strip()
        if not sym or not raw_dt:
            continue
        ev_dt = None
        for fmt in ("%d %b %Y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                ev_dt = datetime.strptime(raw_dt, fmt).date()
                break
            except ValueError:
                continue
        if ev_dt is None or not (today <= ev_dt <= max_cutoff):
            continue
        events.append(
            EarningsEvent(
                symbol=sym,
                company=comp,
                date=ev_dt.isoformat(),
                purpose="Financial Results (BSE Filing)",
                source_entity="BSE",
            )
        )
    events.sort(key=lambda e: e.date)
    return events


def get_earnings_calendar(
    symbols: Optional[list[str]] = None,
    days: int = 14,
) -> list[EarningsEvent]:
    """
    Upcoming earnings / board meetings for watchlist symbols.

    Args:
        symbols: Filter to these symbols. None = all upcoming.
        days:    Look ahead this many days.
    """
    persist_ok = _events_persist_enabled()

    def _fetch_all_earnings() -> list[EarningsEvent]:
        if persist_ok:
            disk_items = _read_disk_event_cache("earnings", max_age_sec=3600.0)
            if disk_items is not None:
                return [EarningsEvent(**row) for row in disk_items]

        today = datetime.now(IST).date()
        max_cutoff = today + timedelta(days=max(days, 30))
        all_events: list[EarningsEvent] = []
        nse_err: Optional[Exception] = None

        # Primary: NSE corporate event-calendar (skip if 403/failed within backoff window)
        if time.time() >= _NEGATIVE_BACKOFF_UNTIL.get("nse_earnings", 0.0):
            try:
                session = get_nse_client()
                r = session.get(NSE_CORP_CALENDAR_URL, timeout=8)
                r.raise_for_status()
                data = r.json()
                for item in data:
                    sym = item.get("symbol", "")
                    ev_date = item.get("date", "")
                    purpose = item.get("purpose", "")
                    try:
                        ev_dt = datetime.strptime(ev_date, "%d-%b-%Y").date()
                        if today <= ev_dt <= max_cutoff:
                            all_events.append(
                                EarningsEvent(
                                    symbol=sym,
                                    company=item.get("company", sym),
                                    date=ev_dt.isoformat(),
                                    purpose=purpose,
                                    source_entity="NSE",
                                )
                            )
                    except (ValueError, TypeError):
                        continue
                all_events.sort(key=lambda e: e.date)
                if persist_ok and all_events:
                    _write_disk_event_cache("earnings", all_events)
                return all_events
            except Exception as e_earn:
                nse_err = e_earn
                _NEGATIVE_BACKOFF_UNTIL["nse_earnings"] = time.time() + _NEGATIVE_BACKOFF_SEC
                logger.debug(
                    "[market.events] NSE event-calendar unavailable (%s); falling back to BSE filings.",
                    e_earn,
                )

        # Authoritative fallback: BSE Forthcoming Results CSV
        try:
            bse_events = _fetch_bse_forthcoming_results(today, max_cutoff)
            if persist_ok and bse_events:
                _write_disk_event_cache("earnings", bse_events)
            return bse_events
        except Exception as e_bse:
            _NEGATIVE_BACKOFF_UNTIL["earnings_all"] = time.time() + _NEGATIVE_BACKOFF_SEC
            logger.debug("[market.events] BSE forthcoming results unavailable: %s", e_bse)
            if nse_err is not None:
                raise RuntimeError(
                    f"NSE/BSE earnings fetch unavailable: {nse_err}; BSE={e_bse}"
                ) from e_bse
            raise RuntimeError(f"BSE earnings fetch unavailable: {e_bse}") from e_bse

    if persist_ok:
        if time.time() < _NEGATIVE_BACKOFF_UNTIL.get("earnings_all", 0.0):
            all_events = []
        else:
            try:
                all_events = _EVENTS_CACHE.get_or_fetch_sync(
                    "earnings", _fetch_all_earnings, log_errors=False
                )
            except Exception as exc_sf:
                logger.debug("[market.events] Earnings calendar temporarily degraded: %s", exc_sf)
                all_events = []
    else:
        try:
            all_events = _fetch_all_earnings()
        except Exception:
            all_events = []

    today = datetime.now(IST).date()
    cutoff_iso = (today + timedelta(days=days)).isoformat()
    today_iso = today.isoformat()
    sym_set = {s.upper() for s in symbols} if symbols else None
    return [
        ev
        for ev in all_events
        if today_iso <= ev.date <= cutoff_iso and (sym_set is None or ev.symbol.upper() in sym_set)
    ]


# ── RBI Calendar ─────────────────────────────────────────────

RBI_RSS = "https://rbi.org.in/scripts/RSSFeedMonetary.aspx"

# Verified official RBI MPC meeting schedule (primary source: rbi.org.in FY 2026-27 calendar).
RBI_OFFICIAL_MPC_SCHEDULE: tuple[tuple[str, str], ...] = (
    ("2027-02-05", "RBI MPC Bi-Monthly Policy Resolution (Meeting: Feb 3-5, 2027; FY26-27 #6)"),
)


def _official_upcoming_rbi_events(today_iso: Optional[str] = None) -> list[RBIEvent]:
    """Return verified upcoming RBI MPC resolution dates not yet elapsed."""
    ref_iso = today_iso or datetime.now(IST).date().isoformat()
    out: list[RBIEvent] = []
    for d_iso, label in RBI_OFFICIAL_MPC_SCHEDULE:
        if d_iso >= ref_iso:
            out.append(
                RBIEvent(
                    date=d_iso,
                    event=label,
                    published_at="2026-12-29T00:00:00+00:00",
                    first_seen_at="2026-12-29T00:00:00+00:00",
                    source_entity="RBI_OFFICIAL_SCHEDULE",
                )
            )
    return out


def _parse_rss_pub_date(raw_pub: str) -> tuple[str, Optional[str]]:
    """Parse RSS RFC-822 or ISO published timestamp into (YYYY-MM-DD, ISO-8601 UTC)."""
    txt = str(raw_pub or "").strip()
    if not txt:
        return "", None
    try:
        from email.utils import parsedate_to_datetime
        from datetime import timezone

        dt = parsedate_to_datetime(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        iso_utc = dt.astimezone(timezone.utc).isoformat()
        return dt.date().isoformat(), iso_utc
    except Exception as exc_rfc:
        logger.debug("[market.events] RFC-822 pubDate parse fallback for %r: %s", txt, exc_rfc)
    try:
        from datetime import timezone

        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.date().isoformat(), dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return "", None


def get_rbi_calendar() -> list[RBIEvent]:
    """
    RBI Monetary Policy Committee upcoming dates.
    Merges live RBI RSS entries with verified official RBI FY 2026-27 MPC dates so
    event_risk_shield stays accurate even when RSS is empty or unreachable.
    """
    official = _official_upcoming_rbi_events()
    if not _FEEDPARSER_AVAILABLE:
        return official
    persist_ok = _events_persist_enabled()

    def _merge_with_official(rss_events: list[RBIEvent]) -> list[RBIEvent]:
        seen_dates = {e.date for e in rss_events if e.date}
        merged = list(rss_events)
        for ev in official:
            if ev.date not in seen_dates:
                merged.append(ev)
        merged.sort(key=lambda e: e.date or "9999-99-99")
        return merged

    def _fetch_rbi() -> list[RBIEvent]:
        if persist_ok:
            disk_items = _read_disk_event_cache("rbi", max_age_sec=3600.0)
            if disk_items is not None:
                return _merge_with_official([RBIEvent(**row) for row in disk_items])
        try:
            feed = feedparser.parse(RBI_RSS)
            events = []
            for entry in feed.entries[:15]:
                title = entry.get("title", "")
                if (
                    "monetary" in title.lower()
                    or "policy" in title.lower()
                    or "repo" in title.lower()
                ):
                    published = entry.get("published", "")
                    date_iso, pub_iso = _parse_rss_pub_date(published)
                    events.append(
                        RBIEvent(
                            date=date_iso,
                            event=title,
                            published_at=pub_iso,
                            first_seen_at=pub_iso,
                        )
                    )
            if events:
                if persist_ok:
                    _write_disk_event_cache("rbi", events)
                return _merge_with_official(events)
        except Exception as e_suppressed:
            logger.debug(f"[market.events] Non-fatal exception suppressed: {e_suppressed}")
            return official
        return official

    if persist_ok:
        try:
            return _EVENTS_CACHE.get_or_fetch_sync("rbi", _fetch_rbi)
        except Exception:
            return official
    try:
        return _fetch_rbi()
    except Exception:
        return official


# ── Corporate Actions ─────────────────────────────────────────

NSE_CORP_ACTIONS_URL = (
    "https://www.nseindia.com/api/corporates-corporateActions?index=equities&symbol={symbol}"
)


def get_corporate_actions(symbol: str, n: int = 5) -> list[CorporateAction]:
    """
    Recent dividends, splits, bonuses from NSE for a given symbol.
    """
    clean_sym = symbol.upper().strip()
    persist_ok = _events_persist_enabled()

    def _fetch_corp() -> list[CorporateAction]:
        if persist_ok:
            disk_items = _read_disk_event_cache(f"corp_{clean_sym}", max_age_sec=3600.0)
            if disk_items is not None:
                return [CorporateAction(**row) for row in disk_items]
        try:
            session = get_nse_client()
            r = session.get(
                NSE_CORP_ACTIONS_URL.format(symbol=clean_sym),
                timeout=8,
            )
            r.raise_for_status()
            data = r.json()
            actions = []
            for item in data[: max(n, 10)]:
                actions.append(
                    CorporateAction(
                        symbol=clean_sym,
                        action=item.get("subject", item.get("purpose", "Action")),
                        ex_date=item.get("exDate", item.get("ex_date", "")),
                        details=item.get("remarks", ""),
                    )
                )
            if persist_ok and actions:
                _write_disk_event_cache(f"corp_{clean_sym}", actions)
            return actions
        except Exception as e_corp:
            _NEGATIVE_BACKOFF_UNTIL[f"corp:{clean_sym}"] = time.time() + _NEGATIVE_BACKOFF_SEC
            raise RuntimeError(
                f"NSE corp actions unavailable for {clean_sym}: {e_corp}"
            ) from e_corp

    if persist_ok:
        if time.time() < _NEGATIVE_BACKOFF_UNTIL.get(f"corp:{clean_sym}", 0.0):
            res = []
        else:
            try:
                res = _EVENTS_CACHE.get_or_fetch_sync(
                    f"corp:{clean_sym}", _fetch_corp, log_errors=False
                )
            except Exception as exc_corp_sf:
                logger.debug(
                    "[market.events] Corp actions degraded for %s: %s",
                    clean_sym,
                    exc_corp_sf,
                )
                res = []
    else:
        try:
            res = _fetch_corp()
        except Exception:
            res = []
    return res[:n]


# ── Upcoming market events summary ────────────────────────────


def get_upcoming_events(days: int = 7) -> dict:
    """
    Combined summary of all upcoming market events.
    Used by morning brief.
    """
    expiries = get_expiry_dates()
    earnings = get_earnings_calendar(days=days)
    rbi = get_rbi_calendar()
    today = datetime.now(IST).date()

    return {
        "expiries": {
            "weekly": expiries.weekly.isoformat(),
            "monthly": expiries.monthly.isoformat(),
            "days_to_weekly": (expiries.weekly - today).days,
            "days_to_monthly": (expiries.monthly - today).days,
        },
        "earnings": [
            {"symbol": e.symbol, "date": e.date, "purpose": e.purpose} for e in earnings[:5]
        ],
        "rbi": [{"date": r.date, "event": r.event} for r in rbi[:2]],
    }


def _monthly_contract_expiry(year, month):
    from market.rule_schedule import monthly_expiry
    from market.calendar import get_adjusted_expiry_date

    return get_adjusted_expiry_date(monthly_expiry(year, month), "NFO")
