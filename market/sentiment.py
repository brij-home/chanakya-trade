"""
market/sentiment.py
───────────────────
Market sentiment indicators:
  - FII / DII daily activity from NSE
  - News sentiment scoring (keyword-based, Claude-enhanced)
  - Market breadth (advance/decline)
"""

from __future__ import annotations
import logging

logger = logging.getLogger("market.sentiment")


import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from market.http_pool import get_nse_client
from market.news import NewsItem
from market.single_flight_cache import SingleFlightCache


# ── FII / DII Data ───────────────────────────────────────────


@dataclass
class FIIDIIData:
    date: str
    fii_buy: float  # INR crore
    fii_sell: float
    fii_net: float  # positive = buying, negative = selling
    dii_buy: float
    dii_sell: float
    dii_net: float
    verdict: str  # "FII_BUYING" | "FII_SELLING" | "NEUTRAL"


NSE_FIIDII_URL = "https://www.nseindia.com/api/fiidiiTradeReact"


def get_fii_dii_data(days: int = 5, use_cache: bool = True) -> list[FIIDIIData]:
    """
    FII / DII buy-sell activity from NSE (last N trading days) with persistent caching.

    NSE API returns a flat list with separate entries for FII and DII
    per date. We group them into one record per date.
    """
    cache_key = f"fii_dii_data_{days}"
    if use_cache:
        try:
            from engine.analysis_cache import analysis_cache

            cached = analysis_cache.get_macro(cache_key)
            if cached and isinstance(cached, list) and len(cached) > 0:
                return [FIIDIIData(**item) for item in cached]
        except Exception as e_suppressed:
            logger.debug(f"[market.sentiment] Non-fatal exception suppressed: {e_suppressed}")

    try:
        import os

        session = get_nse_client()
        # In automated test environments, avoid hitting live NSE endpoints unless explicitly mocked
        if os.environ.get("CHANAKYA_TESTING") == "1" and not hasattr(session, "assert_called"):
            return []
        r = session.get(NSE_FIIDII_URL, timeout=8)
        r.raise_for_status()
        data = r.json()

        if not isinstance(data, list):
            return []

        # Group by date — API returns separate FII and DII entries
        by_date: dict[str, dict] = {}
        for item in data:
            dt = item.get("date", "")
            category = item.get("category", "").upper()
            buy_val = float(item.get("buyValue", 0))
            sell_val = float(item.get("sellValue", 0))
            net_val = float(item.get("netValue", 0))

            if dt not in by_date:
                by_date[dt] = {
                    "fii_buy": 0,
                    "fii_sell": 0,
                    "fii_net": 0,
                    "dii_buy": 0,
                    "dii_sell": 0,
                    "dii_net": 0,
                }

            if "FII" in category or "FPI" in category:
                by_date[dt]["fii_buy"] = buy_val
                by_date[dt]["fii_sell"] = sell_val
                by_date[dt]["fii_net"] = net_val
            elif "DII" in category:
                by_date[dt]["dii_buy"] = buy_val
                by_date[dt]["dii_sell"] = sell_val
                by_date[dt]["dii_net"] = net_val

        result = []
        # Sort by date descending so [0] is always the most recent day
        sorted_dates = sorted(by_date.keys(), reverse=True)
        for dt in sorted_dates[:days]:
            vals = by_date[dt]
            fii_net = vals["fii_net"]
            verdict = (
                "FII_BUYING" if fii_net > 500 else "FII_SELLING" if fii_net < -500 else "NEUTRAL"
            )
            result.append(
                FIIDIIData(
                    date=dt,
                    fii_buy=vals["fii_buy"],
                    fii_sell=vals["fii_sell"],
                    fii_net=fii_net,
                    dii_buy=vals["dii_buy"],
                    dii_sell=vals["dii_sell"],
                    dii_net=vals["dii_net"],
                    verdict=verdict,
                )
            )

        # Save to persistent cache (30-min TTL)
        try:
            from engine.analysis_cache import analysis_cache

            analysis_cache.save_macro(
                cache_key,
                [
                    {
                        "date": d.date,
                        "fii_buy": d.fii_buy,
                        "fii_sell": d.fii_sell,
                        "fii_net": d.fii_net,
                        "dii_buy": d.dii_buy,
                        "dii_sell": d.dii_sell,
                        "dii_net": d.dii_net,
                        "verdict": d.verdict,
                    }
                    for d in result
                ],
                ttl_minutes=30,
            )
        except Exception as e_suppressed:
            logger.debug(f"[market.sentiment] Non-fatal exception suppressed: {e_suppressed}")

        return result

    except Exception:
        # Fallback to expired cache if available before returning empty list
        try:
            from engine.analysis_cache import analysis_cache

            with analysis_cache._get_conn() as conn:
                row = conn.execute(
                    "SELECT data_json FROM macro_cache WHERE cache_key = ?", (cache_key,)
                ).fetchone()
                if row:
                    import json

                    return [FIIDIIData(**item) for item in json.loads(row["data_json"])]
        except Exception as e_suppressed:
            logger.debug(f"[market.sentiment] Non-fatal exception suppressed: {e_suppressed}")
        return []


# ── News Sentiment ────────────────────────────────────────────

BULLISH_WORDS = {
    "surge",
    "rally",
    "gain",
    "jump",
    "rise",
    "high",
    "record",
    "strong",
    "beat",
    "outperform",
    "upgrade",
    "buy",
    "positive",
    "growth",
    "profit",
    "upside",
    "bull",
    "breakout",
    "momentum",
    "recovery",
    "boom",
}

BEARISH_WORDS = {
    "fall",
    "drop",
    "crash",
    "slump",
    "decline",
    "low",
    "weak",
    "loss",
    "miss",
    "underperform",
    "downgrade",
    "sell",
    "negative",
    "concern",
    "downside",
    "bear",
    "breakdown",
    "pressure",
    "recession",
    "crisis",
    "war",
    "inflation",
    "rate hike",
    "debt",
}


def score_headline(title: str) -> tuple[str, float]:
    """
    Simple keyword-based sentiment scoring for a headline.
    Returns (verdict, score) where score is -1.0 to +1.0.
    """
    words = set(re.sub(r"[^a-z\s]", "", title.lower()).split())
    bull = len(words & BULLISH_WORDS)
    bear = len(words & BEARISH_WORDS)
    total = bull + bear
    if total == 0:
        return "NEUTRAL", 0.0
    score = (bull - bear) / total
    verdict = "BULLISH" if score > 0.2 else "BEARISH" if score < -0.2 else "NEUTRAL"
    return verdict, round(score, 2)


def score_news_batch(items: list[NewsItem]) -> dict:
    """
    Aggregate sentiment across a list of news items.

    Returns:
        {
          "overall": "BULLISH" | "BEARISH" | "NEUTRAL",
          "score":   float (-1.0 to 1.0),
          "bullish_count": int,
          "bearish_count": int,
          "neutral_count": int,
          "items": [ {title, verdict, score}, ... ]
        }
    """
    scored = []
    for item in items:
        verdict, score = score_headline(item.title)
        scored.append(
            {
                "title": item.title,
                "source": item.source,
                "verdict": verdict,
                "score": score,
            }
        )

    bullish = sum(1 for s in scored if s["verdict"] == "BULLISH")
    bearish = sum(1 for s in scored if s["verdict"] == "BEARISH")
    neutral = sum(1 for s in scored if s["verdict"] == "NEUTRAL")

    avg_score = sum(s["score"] for s in scored) / len(scored) if scored else 0.0
    overall = "BULLISH" if avg_score > 0.1 else "BEARISH" if avg_score < -0.1 else "NEUTRAL"

    return {
        "overall": overall,
        "score": round(avg_score, 3),
        "bullish_count": bullish,
        "bearish_count": bearish,
        "neutral_count": neutral,
        "items": scored,
    }


# ── Market Breadth (Advance / Decline) ───────────────────────


@dataclass
class MarketBreadth:
    advances: int
    declines: int
    unchanged: int
    ad_ratio: float  # advances / declines
    verdict: str  # "BROAD_RALLY" | "BROAD_DECLINE" | "MIXED" | "INTRADAY_LIQUIDATION" | "INTRADAY_EXPANSION"
    above_vwap: int = 0
    below_vwap: int = 0
    vwap_ratio: float = 0.0
    intraday_verdict: str = "UNAVAILABLE"


_BREADTH_CACHE: MarketBreadth | None = None
_BREADTH_CACHE_TS: float = 0.0
_BREADTH_LOCK = threading.Lock()
_BREADTH_TTL: float = 60.0


def get_market_breadth(use_cache: bool = True, force_refresh: bool = False) -> MarketBreadth:
    """
    Advance/Decline ratio from NSE with thread-safe 60s in-memory and persistent caching.
    Prioritizes real-time In-RAM MarketMatrix rolling breadth (spot vs VWAP & Open) to
    eliminate the morning gap-up distortion trap.
    """
    global _BREADTH_CACHE, _BREADTH_CACHE_TS
    now = time.time()

    # 1. First priority: Check real-time In-RAM MarketMatrix for live rolling breadth
    try:
        from engine.market_matrix import get_market_matrix

        mm = get_market_matrix()
        ib = mm.get_intraday_breadth()
        if ib.get("total_symbols", 0) >= 15:
            # We have live in-RAM streaming ticks!
            # Map intraday verdict cleanly with Advance/Decline sanity
            raw_verdict = ib.get("verdict", "INTRADAY_CHOP")
            ad_ratio_val = float(ib.get("ad_ratio", 0.0) or ib.get("open_ratio", 0.0))
            if (
                raw_verdict == "INTRADAY_LIQUIDATION" and ad_ratio_val <= 0.75
            ) or ad_ratio_val <= 0.60:
                eff_verdict = "BROAD_DECLINE"
            elif (
                raw_verdict == "INTRADAY_EXPANSION" and ad_ratio_val >= 1.25
            ) or ad_ratio_val >= 1.60:
                eff_verdict = "BROAD_RALLY"
            else:
                eff_verdict = "MIXED"

            mb = MarketBreadth(
                advances=int(ib.get("advances", 0) or ib.get("above_open", 0)),
                declines=int(ib.get("declines", 0) or ib.get("below_open", 0)),
                unchanged=int(ib.get("unchanged", 0)),
                ad_ratio=ad_ratio_val,
                verdict=eff_verdict,
                above_vwap=int(ib.get("above_vwap", 0)),
                below_vwap=int(ib.get("below_vwap", 0)),
                vwap_ratio=float(ib.get("vwap_ratio", 0.0)),
                intraday_verdict=raw_verdict,
            )
            with _BREADTH_LOCK:
                _BREADTH_CACHE = mb
                _BREADTH_CACHE_TS = now
            return mb
    except Exception as e_mm:
        logger.debug(f"[market.sentiment] MarketMatrix breadth query non-fatal: {e_mm}")

    if use_cache and not force_refresh:
        with _BREADTH_LOCK:
            if _BREADTH_CACHE is not None and (now - _BREADTH_CACHE_TS) < _BREADTH_TTL:
                return _BREADTH_CACHE

        try:
            from engine.analysis_cache import analysis_cache

            cached = analysis_cache.get_macro("market_breadth_nifty500")
            if cached and isinstance(cached, dict):
                mb = MarketBreadth(
                    advances=int(cached.get("advances", 0)),
                    declines=int(cached.get("declines", 0)),
                    unchanged=int(cached.get("unchanged", 0)),
                    ad_ratio=float(cached.get("ad_ratio", 0.0)),
                    verdict=str(cached.get("verdict", "UNAVAILABLE")),
                )
                with _BREADTH_LOCK:
                    _BREADTH_CACHE = mb
                    _BREADTH_CACHE_TS = now
                return mb
        except Exception as e_suppressed:
            logger.debug(f"[market.sentiment] Non-fatal exception suppressed: {e_suppressed}")

    with _BREADTH_LOCK:
        if use_cache and not force_refresh:
            if _BREADTH_CACHE is not None and (time.time() - _BREADTH_CACHE_TS) < _BREADTH_TTL:
                return _BREADTH_CACHE

        try:
            session = get_nse_client()
            r = session.get(
                "https://www.nseindia.com/api/allIndices",
                timeout=8,
            )
            r.raise_for_status()
            # Parse NIFTY 500 advances/declines
            data = r.json().get("data", [])
            nifty500 = next((d for d in data if "500" in d.get("index", "")), None)
            if nifty500:
                adv = int(nifty500.get("advances", 0))
                dec = int(nifty500.get("declines", 0))
                unch = int(nifty500.get("unchanged", 0))
                mb = _build_breadth(adv, dec, unch)
                _BREADTH_CACHE = mb
                _BREADTH_CACHE_TS = time.time()
                try:
                    from engine.analysis_cache import analysis_cache

                    analysis_cache.set_macro(
                        "market_breadth_nifty500",
                        {
                            "advances": mb.advances,
                            "declines": mb.declines,
                            "unchanged": mb.unchanged,
                            "ad_ratio": mb.ad_ratio,
                            "verdict": mb.verdict,
                        },
                        ttl=int(_BREADTH_TTL),
                    )
                except Exception as e_suppressed:
                    logger.debug(
                        f"[market.sentiment] Non-fatal exception suppressed: {e_suppressed}"
                    )
                return mb
        except Exception:
            if _BREADTH_CACHE is not None and _BREADTH_CACHE.verdict != "UNAVAILABLE":
                return _BREADTH_CACHE

        # No mock data — cache unavailability briefly so blocked NSE requests don't stampede threads
        unavail = MarketBreadth(
            advances=0, declines=0, unchanged=0, ad_ratio=0.0, verdict="UNAVAILABLE"
        )
        _BREADTH_CACHE = unavail
        _BREADTH_CACHE_TS = time.time()
        return unavail


def _build_breadth(adv: int, dec: int, unch: int) -> MarketBreadth:
    ratio = adv / max(dec, 1)
    verdict = "BROAD_RALLY" if ratio > 2.0 else "BROAD_DECLINE" if ratio < 0.5 else "MIXED"
    return MarketBreadth(
        advances=adv,
        declines=dec,
        unchanged=unch,
        ad_ratio=round(ratio, 2),
        verdict=verdict,
    )


# ── Unified Sentiment Signal (#172) ──────────────────────────────


@dataclass
class SentimentSignal:
    """
    Aggregated India market sentiment for a symbol (#172).

    Combines FII/DII flows, news sentiment, bulk deals, and market
    breadth into a single weighted directional signal.
    """

    symbol: str
    overall_signal: str  # "BULLISH" | "NEUTRAL" | "BEARISH"
    confidence: int  # 0-100
    breakdown: dict[str, str]  # {"fii_dii": "BULLISH", "news": "NEUTRAL", ...}
    key_driver: str  # Most influential component
    sources: list[str]  # Data points used in scoring
    score: float  # -1.0 to +1.0 (raw weighted sum)


# Component weights
_COMPONENT_WEIGHTS = {
    "fii_dii": 0.30,
    "news": 0.25,
    "bulk_deals": 0.25,
    "breadth": 0.20,
}


def _fii_dii_signal(days: int = 5) -> tuple[str, float, list[str]]:
    """
    FII net flows over last N days.

    Returns (signal, score, sources_used).
    Bullish: cumulative FII net > +2000 Cr · Bearish: < -2000 Cr.
    """
    try:
        flows = get_fii_dii_data(days=days)
    except Exception:
        return "NEUTRAL", 0.0, []

    if not flows:
        return "NEUTRAL", 0.0, []

    cum_fii_net = sum(f.fii_net for f in flows)
    sources = [
        f"FII net {days}d: ₹{cum_fii_net:+,.0f} Cr (DII: ₹{sum(f.dii_net for f in flows):+,.0f} Cr)"
    ]

    if cum_fii_net > 2000:
        return "BULLISH", 1.0, sources
    if cum_fii_net > 500:
        return "BULLISH", 0.5, sources
    if cum_fii_net < -2000:
        return "BEARISH", -1.0, sources
    if cum_fii_net < -500:
        return "BEARISH", -0.5, sources
    return "NEUTRAL", 0.0, sources


def _news_signal(symbol: str) -> tuple[str, float, list[str]]:
    """
    News sentiment for the symbol.

    Returns (signal, score, sources_used).
    Uses keyword scoring from score_news_batch().
    """
    try:
        from market.news import get_stock_news

        items = get_stock_news(symbol, n=10)
    except Exception:
        return "NEUTRAL", 0.0, []

    if not items:
        return "NEUTRAL", 0.0, []

    result = score_news_batch(items)
    # score_news_batch returns: "overall", "score", "bullish_count", "bearish_count", "neutral_count"
    verdict = result.get("overall", "NEUTRAL")
    bull_count = result.get("bullish_count", 0)
    bear_count = result.get("bearish_count", 0)
    total = bull_count + bear_count + result.get("neutral_count", 0)

    bull_pct = bull_count / max(total, 1)
    bear_pct = bear_count / max(total, 1)

    sources = [
        f"News: {total} articles — {bull_pct * 100:.0f}% bullish, {bear_pct * 100:.0f}% bearish"
    ]

    if verdict == "BULLISH":
        score = 0.5 + 0.5 * max(0.0, bull_pct - bear_pct)
        return "BULLISH", min(1.0, score), sources
    if verdict == "BEARISH":
        score = -(0.5 + 0.5 * max(0.0, bear_pct - bull_pct))
        return "BEARISH", max(-1.0, score), sources
    return "NEUTRAL", 0.0, sources


def _bulk_deals_signal(symbol: str, days: int = 10) -> tuple[str, float, list[str]]:
    """
    Bulk/block deal direction for the symbol.

    Returns (signal, score, sources_used).
    Net institutional buying (BUY qty > SELL qty) → BULLISH.
    """
    try:
        from market.bulk_deals import get_bulk_deals

        deals = get_bulk_deals(days=days, symbol=symbol)
    except Exception:
        return "NEUTRAL", 0.0, []

    if not deals:
        return "NEUTRAL", 0.0, []

    buy_qty = sum(d.quantity for d in deals if d.deal_type == "BUY")
    sell_qty = sum(d.quantity for d in deals if d.deal_type == "SELL")
    sources = [
        f"Bulk deals {days}d: {len(deals)} deals (buy:{buy_qty:,} vs sell:{sell_qty:,} shares)"
    ]

    total = buy_qty + sell_qty
    if total == 0:
        return "NEUTRAL", 0.0, sources

    net_pct = (buy_qty - sell_qty) / total  # -1 to +1
    if net_pct > 0.30:
        return "BULLISH", min(1.0, net_pct), sources
    if net_pct < -0.30:
        return "BEARISH", max(-1.0, net_pct), sources
    return "NEUTRAL", net_pct, sources


def _breadth_signal() -> tuple[str, float, list[str]]:
    """
    Market breadth (advance/decline) as a macro context signal.

    Returns (signal, score, sources_used).
    BROAD_RALLY → BULLISH · BROAD_DECLINE → BEARISH · MIXED → NEUTRAL.
    """
    try:
        breadth = get_market_breadth()
    except Exception:
        return "NEUTRAL", 0.0, []

    if breadth.verdict == "UNAVAILABLE" or breadth.advances == 0:
        return "NEUTRAL", 0.0, []

    sources = [
        f"Breadth: {breadth.advances} adv / {breadth.declines} dec (A/D={breadth.ad_ratio:.2f})"
    ]

    if breadth.verdict == "BROAD_RALLY":
        return "BULLISH", min(1.0, breadth.ad_ratio / 2.0), sources
    if breadth.verdict == "BROAD_DECLINE":
        return "BEARISH", max(-1.0, -1.0 / max(breadth.ad_ratio, 0.1)), sources
    return "NEUTRAL", 0.0, sources


_SENTIMENT_SINGLE_FLIGHT = SingleFlightCache[SentimentSignal](
    soft_ttl=60.0,
    hard_ttl=300.0,
    name="sentiment",
)


def get_sentiment(
    symbol: str,
    exchange: str = "NSE",
    use_cache: bool = True,
    force_refresh: bool = False,
) -> SentimentSignal:
    """
    Aggregate India market sentiment for a symbol (#172).

    Combines four data signals with fixed weights:
      FII/DII flows  30% — net institutional flows over last 5 days
      News sentiment 25% — keyword scoring on last 10 headlines
      Bulk deals     25% — net buy vs sell in bulk/block deals (10 days)
      Market breadth 20% — NSE advance/decline ratio

    Returns a SentimentSignal with BULLISH / NEUTRAL / BEARISH verdict
    and 0-100 confidence.

    Protected by SingleFlightCache with Stale-While-Revalidate (SWR) to prevent
    thundering herd stampedes across concurrent multi-agent persona analysis.
    """
    sym = symbol.upper().replace(".NS", "").replace(".BO", "")

    def _compute() -> SentimentSignal:
        # Gather signals from each component
        fii_signal, fii_score, fii_sources = _fii_dii_signal(days=5)
        news_signal, news_score, news_sources = _news_signal(sym)
        deal_signal, deal_score, deal_sources = _bulk_deals_signal(sym, days=10)
        breadth_signal, breadth_score, breadth_sources = _breadth_signal()

        component_signals = {
            "fii_dii": fii_signal,
            "news": news_signal,
            "bulk_deals": deal_signal,
            "breadth": breadth_signal,
        }
        component_scores = {
            "fii_dii": fii_score,
            "news": news_score,
            "bulk_deals": deal_score,
            "breadth": breadth_score,
        }

        # Weighted total score
        total_score = sum(component_scores[k] * _COMPONENT_WEIGHTS[k] for k in _COMPONENT_WEIGHTS)

        # Overall verdict
        if total_score >= 0.15:
            overall = "BULLISH"
        elif total_score <= -0.15:
            overall = "BEARISH"
        else:
            overall = "NEUTRAL"

        # Confidence: how strongly does the weighted score lean?
        confidence = int(min(100, abs(total_score) / 0.3 * 100))

        # Key driver: highest absolute weighted contribution
        weighted_contribs = {
            k: abs(component_scores[k] * _COMPONENT_WEIGHTS[k]) for k in _COMPONENT_WEIGHTS
        }
        key_driver_key = max(weighted_contribs, key=weighted_contribs.get)
        key_driver_labels = {
            "fii_dii": "FII/DII flows",
            "news": "news sentiment",
            "bulk_deals": "bulk deals",
            "breadth": "market breadth",
        }
        key_driver = f"{key_driver_labels[key_driver_key]} ({component_signals[key_driver_key]})"

        all_sources = fii_sources + news_sources + deal_sources + breadth_sources

        return SentimentSignal(
            symbol=sym,
            overall_signal=overall,
            confidence=confidence,
            breakdown=component_signals,
            key_driver=key_driver,
            sources=all_sources,
            score=round(total_score, 3),
        )

    if not use_cache:
        return _compute()

    cache_key = f"{sym}:{exchange.upper()}"
    return _SENTIMENT_SINGLE_FLIGHT.get_or_fetch_sync(
        cache_key,
        _compute,
        force_refresh=force_refresh,
    )


# ── The "Stand Aside" Discipline & Market Regime Posture ───────


@dataclass
class MarketRegimePosture:
    regime: str  # "TRENDING_EXPANSION" | "CHOP_CONSOLIDATION" | "NORMAL_ROTATION"
    action: str  # "TRADE_DIRECTIONAL" | "STAND_ASIDE" | "HEDGED_ONLY"
    verdict_message: str
    ad_ratio: float
    breadth_verdict: str
    is_stand_aside: bool


def get_market_regime_posture(
    df_5m: Optional[Any] = None,
    spot: Optional[float] = None,
    now_dt: Optional[datetime] = None,
) -> MarketRegimePosture:
    """
    Evaluates institutional market regime confluence:
    Combines NIFTY 500 Market Breadth (A/D ratio) with Intraday Range / Volatility.
    When Market Breadth is mixed (0.80 <= ad_ratio <= 1.25) and price is chopping
    in a tight 1h range (< 0.22%), signals 'STAND_ASIDE' to protect capital.
    """
    from datetime import time as dtime

    mb = get_market_breadth()
    ad = getattr(mb, "ad_ratio", 1.0) or 1.0
    b_verd = getattr(mb, "verdict", "MIXED")

    now_t = (now_dt or datetime.now(IST)).time()
    is_midday = dtime(11, 30) <= now_t <= dtime(14, 0)

    # Check 1-hour range if dataframe provided
    rng_pct = None
    if df_5m is not None and hasattr(df_5m, "iloc") and len(df_5m) >= 6 and spot and spot > 0:
        try:
            col_h = "high" if "high" in df_5m.columns else "High"
            col_l = "low" if "low" in df_5m.columns else "Low"
            recent = df_5m.iloc[-12:] if len(df_5m) >= 12 else df_5m
            rng_pts = float(recent[col_h].max() - recent[col_l].min())
            rng_pct = (rng_pts / spot) * 100.0
        except Exception:
            rng_pct = None

    if (b_verd == "MIXED" or 0.80 <= ad <= 1.25) and (
        (rng_pct is not None and rng_pct < 0.22 and is_midday)
        or (rng_pct is not None and rng_pct < 0.18)
    ):
        return MarketRegimePosture(
            regime="CHOP_CONSOLIDATION",
            action="STAND_ASIDE",
            verdict_message="⏸️ MARKET REGIME: BALANCED ROTATION / NO CLEAR EDGE — STAND ASIDE & PRESERVE CAPITAL",
            ad_ratio=ad,
            breadth_verdict=b_verd,
            is_stand_aside=True,
        )

    if (b_verd in ("BROAD_RALLY", "BROAD_DECLINE") or ad > 1.80 or ad < 0.60) or (
        rng_pct is not None and rng_pct >= 0.50
    ):
        return MarketRegimePosture(
            regime="TRENDING_EXPANSION",
            action="TRADE_DIRECTIONAL",
            verdict_message="⚡ MARKET REGIME: DIRECTIONAL MOMENTUM EXPANSION ACTIVE",
            ad_ratio=ad,
            breadth_verdict=b_verd,
            is_stand_aside=False,
        )

    return MarketRegimePosture(
        regime="NORMAL_ROTATION",
        action="HEDGED_ONLY" if is_midday else "TRADE_DIRECTIONAL",
        verdict_message="🎯 MARKET REGIME: NORMAL MARKET ROTATION (Defined Risk Recommended)",
        ad_ratio=ad,
        breadth_verdict=b_verd,
        is_stand_aside=False,
    )
