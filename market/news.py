"""
market/news.py
──────────────
News fetching from multiple sources:
  1. NewsAPI.org       — global + Indian business news by keyword/ticker
  2. RSS feeds         — ET Markets, MoneyControl, Business Standard, Hindu BL
  3. NSE announcements — corporate filings via NSE public API

All functions return a list of NewsItem dicts:
    { title, source, url, published, summary }
"""

from __future__ import annotations

import logging

logger = logging.getLogger("market.news")

import os
from dataclasses import dataclass
from typing import Optional
from datetime import datetime, timezone


from market.http_pool import get_nse_client

try:
    import feedparser

    _FEEDPARSER_AVAILABLE = True
except ImportError:
    _FEEDPARSER_AVAILABLE = False


# ── NewsItem ─────────────────────────────────────────────────


@dataclass
class NewsItem:
    title: str
    source: str
    url: str
    published: str  # ISO datetime string
    summary: str = ""
    published_at: Optional[str] = None
    first_seen_at: Optional[str] = None
    revision_id: Optional[str] = None
    source_entity: str = ""

    def __post_init__(self):
        if not self.published_at and self.published:
            self.published_at = self.published
        if not self.source_entity and self.source:
            self.source_entity = self.source


def filter_news_as_of(
    items: list[NewsItem],
    as_of: datetime | str,
) -> list[NewsItem]:
    """
    Filter news items to prevent lookahead bias in backtest/replay.
    Only includes items whose first_seen_at (or published_at / published) is <= as_of.
    """
    if not items:
        return []

    if isinstance(as_of, str):
        try:
            as_of_dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
        except ValueError:
            as_of_dt = datetime.strptime(as_of[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    else:
        as_of_dt = as_of

    if as_of_dt.tzinfo is None:
        as_of_dt = as_of_dt.replace(tzinfo=timezone.utc)

    valid_items = []
    for item in items:
        ts_str = (
            getattr(item, "first_seen_at", None)
            or getattr(item, "published_at", None)
            or getattr(item, "published", None)
        )
        if ts_str:
            try:
                item_dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
                if item_dt.tzinfo is None:
                    item_dt = item_dt.replace(tzinfo=timezone.utc)
                if item_dt <= as_of_dt:
                    valid_items.append(item)
            except Exception as e_ts:
                logger.debug(f"[market.news] Failed parsing timestamp '{ts_str}': {e_ts}")
    return valid_items


# ── RSS feed definitions ──────────────────────────────────────

RSS_FEEDS = {
    "ET Markets": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "ET Stocks": "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms",
    "MoneyControl": "https://www.moneycontrol.com/rss/latestnews.xml",
    "Business Standard": "https://www.business-standard.com/rss/markets-106.rss",
    "Hindu BL": "https://www.thehindubusinessline.com/markets/?service=rss",
    "LiveMint Markets": "https://www.livemint.com/rss/markets",
}

NSE_ANNOUNCEMENTS_URL = (
    "https://www.nseindia.com/api/corporate-announcements?index=equities&symbol={symbol}"
)

NEWSAPI_ENDPOINT = "https://newsapi.org/v2/everything"


# ── RSS helper ────────────────────────────────────────────────


def get_rss_feed(url: str, source: str = "RSS", n: int = 10) -> list[NewsItem]:
    """
    Parse any RSS feed and return the latest n items.
    Gracefully returns empty list on failure.
    """
    if not _FEEDPARSER_AVAILABLE:
        return []
    try:
        feed = feedparser.parse(url)
        items = []
        for entry in feed.entries[:n]:
            published = entry.get("published", entry.get("updated", ""))
            # Normalise to ISO string
            if hasattr(entry, "published_parsed") and entry.published_parsed:
                dt = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
                published = dt.isoformat()
            items.append(
                NewsItem(
                    title=entry.get("title", "").strip(),
                    source=source,
                    url=entry.get("link", ""),
                    published=published,
                    summary=_strip_html(entry.get("summary", "")),
                )
            )
        return items
    except Exception:
        return []


def _strip_html(text: str) -> str:
    """Remove HTML tags from summary text."""
    import re

    return re.sub(r"<[^>]+>", "", text).strip()[:400]


# ── NewsAPI ───────────────────────────────────────────────────


def get_stock_news(symbol: str, n: int = 10) -> list[NewsItem]:
    """
    Latest news for a stock symbol via NewsAPI.org.
    Falls back to RSS if API key not set or NewsAPI is disabled.

    Toggle: set NEWSAPI_ENABLED=0 in env to disable NewsAPI.
    Default: enabled if key is available.

    Args:
        symbol: NSE symbol e.g. "RELIANCE", "HDFCBANK"
        n:      Number of articles (max 100 per call on free tier)
    """
    # Check if NewsAPI is disabled
    if os.environ.get("NEWSAPI_ENABLED", "1") == "0":
        return _rss_fallback(symbol, n)

    # Skip interactive prompts in batch mode (multi-agent pipeline)
    if os.environ.get("_CLI_BATCH_MODE"):
        from config.credentials import _kr_get

        api_key = _kr_get("NEWSAPI_KEY") or os.environ.get("NEWSAPI_KEY", "")
    else:
        from config.credentials import get_credential

        api_key = get_credential("NEWSAPI_KEY", "NewsAPI.org Key", secret=True, required=False)

    if api_key:
        result = _newsapi_fetch(
            query=f"{symbol} stock India NSE",
            api_key=api_key,
            n=n,
        )
        if result:
            return result

    # Fallback to RSS
    return _rss_fallback(symbol, n)


def _rss_fallback(symbol: str, n: int = 10) -> list[NewsItem]:
    """Fallback: scan RSS feeds for symbol mentions."""
    all_items = get_rss_feed(RSS_FEEDS["ET Markets"], "ET Markets", 50)
    matched = [i for i in all_items if symbol.upper() in i.title.upper()]
    return matched[:n] or all_items[:n]


def get_market_news(n: int = 20) -> list[NewsItem]:
    """
    Broad Indian market headlines from ET + MoneyControl RSS feeds.
    Returns merged, deduplicated, sorted by recency.
    """
    items: list[NewsItem] = []
    for source, url in list(RSS_FEEDS.items())[:3]:  # top 3 feeds
        items.extend(get_rss_feed(url, source, n=10))

    # Deduplicate by title similarity
    seen: set[str] = set()
    unique: list[NewsItem] = []
    for item in items:
        key = item.title[:60].lower()
        if key not in seen:
            seen.add(key)
            unique.append(item)

    # Sort descending by published (best-effort — string sort works for ISO dates)
    unique.sort(key=lambda x: x.published, reverse=True)
    return unique[:n]


def _newsapi_fetch(query: str, api_key: str, n: int = 10) -> list[NewsItem]:
    """Fetch from NewsAPI.org /everything endpoint."""
    from market.http_pool import get_shared_client

    try:
        r = get_shared_client().get(
            NEWSAPI_ENDPOINT,
            params={
                "q": query,
                "language": "en",
                "sortBy": "publishedAt",
                "pageSize": min(n, 100),
                "apiKey": api_key,
            },
            timeout=8,
        )
        r.raise_for_status()
        articles = r.json().get("articles", [])
        return [
            NewsItem(
                title=a.get("title", "").strip(),
                source=a.get("source", {}).get("name", "NewsAPI"),
                url=a.get("url", ""),
                published=a.get("publishedAt", ""),
                summary=(a.get("description") or "")[:400],
            )
            for a in articles
            if a.get("title") and "[Removed]" not in a.get("title", "")
        ]
    except Exception:
        return []


# ── NSE Corporate Announcements ───────────────────────────────


def get_nse_announcements(symbol: str, n: int = 5) -> list[NewsItem]:
    """
    Recent corporate announcements from NSE for a symbol.
    Public endpoint — no auth needed.
    """
    try:
        session = get_nse_client()
        r = session.get(
            NSE_ANNOUNCEMENTS_URL.format(symbol=symbol.upper()),
            timeout=8,
        )
        r.raise_for_status()
        data = r.json()
        items = []
        for ann in data[:n]:
            items.append(
                NewsItem(
                    title=ann.get("subject", ann.get("desc", "Announcement")),
                    source="NSE",
                    url="https://www.nseindia.com/companies-listing/corporate-filings-announcements",
                    published=ann.get("an_dt", ""),
                    summary=ann.get("attchmntText", "")[:400],
                )
            )
        return items
    except Exception:
        return []
