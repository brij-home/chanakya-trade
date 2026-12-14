"""
analysis/fundamental.py
───────────────────────
Fundamental analysis — fetches data from Screener.in (free, no auth needed)
and scores it against quality thresholds for Indian equities.

Screener.in API:
    GET https://www.screener.in/api/company/{symbol}/
    Returns JSON with financial data (no auth for basic fields).

Main entry points:
  analyse(symbol)           → FundamentalSnapshot  (full report)
  score_fundamentals(symbol)→ FundamentalsScore    (structured per-metric scorer, #171)
"""

from __future__ import annotations

from collections import OrderedDict
import dataclasses
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional


from config.constants import FUNDAMENTAL_INDEX_ALIASES
from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger(__name__)


# Bounded LRU snapshot cache (5-minute TTL) backed by SSOT BoundedTTLCache
_MAX_FUND_CACHE = 512
_FUND_TTL_SECONDS = 300.0
_fund_ttl_cache: BoundedTTLCache = BoundedTTLCache(
    ttl_seconds=_FUND_TTL_SECONDS,
    max_size=_MAX_FUND_CACHE,
    name="fundamental_snapshots",
)
_fund_cache: OrderedDict[str, tuple[float, "FundamentalSnapshot"]] = _fund_ttl_cache._store
_fund_cache_lock = _fund_ttl_cache.lock


def _put_fund_cache(key: str, ts: float, snap: "FundamentalSnapshot") -> None:
    _fund_cache[key] = (ts, snap)
    if hasattr(_fund_cache, "move_to_end"):
        _fund_cache.move_to_end(key)
        while len(_fund_cache) > _MAX_FUND_CACHE:
            _fund_cache.popitem(last=False)


# ── Result dataclass ─────────────────────────────────────────


@dataclass
class FundamentalFlag:
    metric: str
    value: float | str
    verdict: str  # "GOOD" | "WARN" | "BAD"
    detail: str = ""


@dataclass
class FundamentalSnapshot:
    symbol: str
    name: str = ""

    # Valuation
    pe: Optional[float] = None  # Price / Earnings
    pb: Optional[float] = None  # Price / Book
    ev_ebitda: Optional[float] = None

    # Profitability
    roe: Optional[float] = None  # Return on Equity %
    roce: Optional[float] = None  # Return on Capital Employed %
    npm: Optional[float] = None  # Net Profit Margin %

    # Growth (3Y CAGR or TTM)
    sales_growth: Optional[float] = None
    profit_growth: Optional[float] = None

    # Health
    debt_equity: Optional[float] = None
    current_ratio: Optional[float] = None
    interest_coverage: Optional[float] = None  # EBIT / Interest Expense
    free_cash_flow: Optional[float] = None  # in crores
    promoter_holding: Optional[float] = None  # % holding
    institutional_holding: Optional[float] = None  # % FII+DII
    pledged_pct: Optional[float] = None  # % pledged

    # Dividend
    dividend_yield: Optional[float] = None

    # Price context
    market_cap: Optional[float] = None  # in crores
    week52_high: Optional[float] = None
    week52_low: Optional[float] = None
    pct_from_52w_high: Optional[float] = None  # how far below 52w high (negative %)
    avg_50d: Optional[float] = None
    avg_200d: Optional[float] = None
    beta: Optional[float] = None

    # Analyst consensus
    analyst_count: Optional[int] = None
    analyst_rating: Optional[str] = None  # "strong_buy", "buy", "hold", "sell"
    target_price_mean: Optional[float] = None
    target_price_high: Optional[float] = None
    target_price_low: Optional[float] = None
    target_upside_pct: Optional[float] = None  # % upside to mean target

    # Sector & Industry (59a)
    sector: Optional[str] = None  # e.g. "Consumer Cyclical"
    industry: Optional[str] = None  # e.g. "Luxury Goods"

    # Forward estimates (59f)
    forward_pe: Optional[float] = None
    next_earnings_date: Optional[str] = None  # "YYYY-MM-DD"
    earnings_estimate: Optional[float] = None  # consensus EPS

    # EPS Acceleration — Minervini SEPA Screening (59p)
    # Requires: most recent QoQ YoY EPS > 25% AND accelerating vs prior quarter
    eps_q1_growth: Optional[float] = None  # Most recent quarter YoY EPS growth %
    eps_q2_growth: Optional[float] = None  # Prior quarter YoY EPS growth %
    eps_acceleration: Optional[float] = (
        None  # eps_q1_growth - eps_q2_growth (positive = accelerating)
    )
    revenue_q1_growth: Optional[float] = None  # Most recent quarter YoY revenue growth %
    sepa_qualified: bool = (
        False  # True if eps_q1 >= 25% AND eps_acceleration > 0 AND revenue_q1 > 0
    )

    # Governance risk (59e) — ISS scores 1-10 (10 = highest risk)
    overall_risk: Optional[int] = None
    audit_risk: Optional[int] = None
    board_risk: Optional[int] = None

    # Margins (59h)
    operating_margin: Optional[float] = None  # %
    gross_margin: Optional[float] = None  # %
    ebitda_margin: Optional[float] = None  # %

    # Cash & debt (59i)
    total_cash_cr: Optional[float] = None
    total_debt_cr: Optional[float] = None

    # Valuation multiples (59k)
    price_to_sales: Optional[float] = None
    ev_to_revenue: Optional[float] = None

    # Dividend (59j)
    payout_ratio: Optional[float] = None
    five_yr_avg_div_yield: Optional[float] = None

    # Insider transactions (59g)
    insider_transactions: list = field(
        default_factory=list
    )  # [{"date", "insider", "transaction", "shares", "value"}]

    # Quarterly trend (last 4 quarters, most recent first)
    quarterly_revenue: list = field(default_factory=list)

    # Recent corporate announcements
    announcements: list = field(default_factory=list)

    # Score and verdict
    flags: list[FundamentalFlag] = field(default_factory=list)
    score: int = 0
    verdict: str = "NEUTRAL"
    summary: str = ""

    def as_dict(self) -> dict[str, Any]:
        """Convert snapshot to dictionary for persistence and serialization."""
        return dataclasses.asdict(self)


# ── Screener.in fetch ────────────────────────────────────────

SCREENER_URL = "https://www.screener.in/api/company/{}/"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; TradingPlatform/1.0)",
    "Accept": "application/json",
}


def _fetch_screener(symbol: str) -> dict:
    """Fetch raw JSON from Screener.in for a BSE/NSE symbol."""
    from market.http_pool import get_shared_client

    client = get_shared_client()
    url = SCREENER_URL.format(symbol.upper())
    r = client.get(url, headers=HEADERS, timeout=10)
    if r.status_code == 404:
        # Try with consolidated suffix
        r = client.get(
            SCREENER_URL.format(symbol.upper() + "C"),
            headers=HEADERS,
            timeout=10,
        )
    r.raise_for_status()
    return r.json()


def _safe_float(target: Any, *keys: str) -> Optional[float]:
    """Safely convert value or dictionary key lookup to a finite float.

    If keys are provided (or target is a dict), extracts the first matching key.
    If target is a scalar/value and no keys are given, converts target directly.
    Returns None for None, missing keys, non-numeric strings, NaN, or Inf.
    """
    if target is None:
        return None
    val = target
    if keys:
        if not isinstance(target, dict):
            return None
        val = None
        for key in keys:
            if key in target and target[key] is not None:
                val = target[key]
                break
        if val is None:
            return None
    elif isinstance(target, dict):
        return None

    try:
        if isinstance(val, str):
            cleaned = re.sub(r"[^\d.\-]", "", val)
            if not cleaned or cleaned in ("-", ".", "-.", ".-"):
                return None
            f = float(cleaned)
        else:
            f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (ValueError, TypeError):
        return None


def _parse_screener(raw: dict) -> dict:
    """
    Map Screener.in JSON keys to our flat field names.
    Keys vary slightly between companies — we try multiple variants.
    """
    ratios = raw.get("ratios", {})

    return {
        "name": raw.get("name", ""),
        "pe": _safe_float(ratios, "Stock P/E", "PE"),
        "pb": _safe_float(ratios, "Price to Book value", "PB"),
        "roe": _safe_float(ratios, "Return on equity", "ROE"),
        "roce": _safe_float(ratios, "ROCE", "Return on capital employed"),
        "npm": _safe_float(ratios, "Net profit margin", "NPM"),
        "sales_growth": _safe_float(ratios, "Compounded Sales Growth", "Revenue Growth"),
        "profit_growth": _safe_float(ratios, "Compounded Profit Growth"),
        "debt_equity": _safe_float(ratios, "Debt to equity", "D/E"),
        "current_ratio": _safe_float(ratios, "Current ratio"),
        "promoter_holding": _safe_float(ratios, "Promoter holding", "Promoter Holding"),
        "pledged_pct": _safe_float(ratios, "Pledged percentage"),
        "dividend_yield": _safe_float(ratios, "Dividend Yield"),
        "ev_ebitda": _safe_float(ratios, "EV/EBITDA"),
    }


# ── Unavailable fallback ─────────────────────────────────────


def _unavailable(symbol: str) -> dict:
    """Return None values when all real data sources fail.

    Never returns fake numbers — prevents LLM hallucination.
    """
    return dict(
        name=symbol,
        pe=None,
        pb=None,
        roe=None,
        roce=None,
        npm=None,
        sales_growth=None,
        profit_growth=None,
        debt_equity=None,
        current_ratio=None,
        promoter_holding=None,
        pledged_pct=None,
        dividend_yield=None,
        _data_source="UNAVAILABLE — all data sources failed (Screener.in + yfinance)",
    )


# ── Scoring logic ────────────────────────────────────────────


def _score(parsed: dict) -> tuple[int, list[FundamentalFlag]]:
    """
    Score fundamentals 0–100 using quality thresholds for Indian equities.
    Returns (score, flags_list).
    """
    score = 50  # start neutral
    flags: list[FundamentalFlag] = []

    def flag(metric, raw_val, good_cond, bad_cond, good_pts, bad_pts, good_msg, bad_msg):
        nonlocal score
        value = _safe_float(raw_val)
        if value is None:
            return
        if good_cond(value):
            flags.append(FundamentalFlag(metric, round(value, 2), "GOOD", good_msg))
            score += good_pts
        elif bad_cond(value):
            flags.append(FundamentalFlag(metric, round(value, 2), "BAD", bad_msg))
            score -= bad_pts
        else:
            flags.append(
                FundamentalFlag(
                    metric, round(value, 2), "WARN", f"{metric} is acceptable but not strong"
                )
            )

    # PE Ratio (lower is cheaper, but negative = loss-making)
    pe = _safe_float(parsed.get("pe"))
    if pe is not None and pe > 0:
        if pe < 15:
            flags.append(FundamentalFlag("P/E", round(pe, 1), "GOOD", "Undervalued (<15)"))
            score += 10
        elif pe < 25:
            flags.append(FundamentalFlag("P/E", round(pe, 1), "WARN", "Fairly valued (15–25)"))
        elif pe < 40:
            flags.append(FundamentalFlag("P/E", round(pe, 1), "WARN", "Slightly expensive (25–40)"))
            score -= 5
        else:
            flags.append(FundamentalFlag("P/E", round(pe, 1), "BAD", "Expensive (>40)"))
            score -= 10
    elif pe is not None and pe < 0:
        flags.append(
            FundamentalFlag("P/E", round(pe, 1), "BAD", "Negative — company making losses")
        )
        score -= 20
    elif str(parsed.get("pe", "")).lower() in ("infinity", "inf", "-inf"):
        flags.append(
            FundamentalFlag("P/E", "N/A", "BAD", "Infinite P/E — zero or negligible earnings")
        )
        score -= 15

    flag(
        "ROE %",
        parsed.get("roe"),
        lambda v: v >= 15,
        lambda v: v < 8,
        12,
        12,
        "Strong ROE (≥15%)",
        "Weak ROE (<8%)",
    )

    flag(
        "ROCE %",
        parsed.get("roce"),
        lambda v: v >= 15,
        lambda v: v < 10,
        10,
        10,
        "Strong ROCE (≥15%)",
        "Weak ROCE (<10%)",
    )

    flag(
        "Revenue Growth (3Y)",
        parsed.get("sales_growth"),
        lambda v: v >= 10,
        lambda v: v < 0,
        8,
        12,
        "Good revenue growth (≥10% CAGR)",
        "Negative revenue growth",
    )

    flag(
        "Profit Growth (3Y)",
        parsed.get("profit_growth"),
        lambda v: v >= 12,
        lambda v: v < 0,
        10,
        15,
        "Strong profit growth (≥12% CAGR)",
        "Declining profits",
    )

    flag(
        "Debt/Equity",
        parsed.get("debt_equity"),
        lambda v: v <= 0.3,
        lambda v: v > 1.5,
        8,
        12,
        "Low debt (D/E ≤0.3)",
        "High debt (D/E >1.5)",
    )

    flag(
        "Current Ratio",
        parsed.get("current_ratio"),
        lambda v: v >= 1.5,
        lambda v: v < 1.0,
        5,
        8,
        "Healthy liquidity (≥1.5)",
        "Poor liquidity (<1.0)",
    )

    # Promoter holding
    ph = _safe_float(parsed.get("promoter_holding"))
    if ph is not None:
        if ph >= 50:
            flags.append(
                FundamentalFlag(
                    "Promoter Holding", f"{ph:.1f}%", "GOOD", "High promoter confidence"
                )
            )
            score += 8
        elif ph >= 35:
            flags.append(
                FundamentalFlag(
                    "Promoter Holding", f"{ph:.1f}%", "WARN", "Moderate promoter holding"
                )
            )
        else:
            flags.append(
                FundamentalFlag(
                    "Promoter Holding",
                    f"{ph:.1f}%",
                    "WARN",
                    "Low promoter holding (institutional heavy)",
                )
            )

    # Pledged %
    pledged = _safe_float(parsed.get("pledged_pct"))
    if pledged is not None and pledged > 0:
        if pledged > 25:
            flags.append(
                FundamentalFlag(
                    "Pledged %", f"{pledged:.1f}%", "BAD", "High pledge — risk of forced selling"
                )
            )
            score -= 15
        elif pledged > 5:
            flags.append(
                FundamentalFlag(
                    "Pledged %", f"{pledged:.1f}%", "WARN", "Some promoter shares pledged"
                )
            )
            score -= 5

    # ── Governance risk (59e) ────────────────────────────────
    overall_risk = _safe_float(parsed.get("overall_risk"))
    if overall_risk is not None:
        if overall_risk >= 8:
            score -= 5
            flags.append(
                FundamentalFlag(
                    "Governance Risk",
                    f"{overall_risk:.0f}/10",
                    "WARN",
                    f"High governance risk (audit={parsed.get('audit_risk')}, board={parsed.get('board_risk')})",
                )
            )
        elif overall_risk <= 3:
            score += 3
            flags.append(
                FundamentalFlag(
                    "Governance Risk",
                    f"{overall_risk:.0f}/10",
                    "GOOD",
                    "Low governance risk — strong corporate governance",
                )
            )

    # ── Earnings proximity (59f) ──────────────────────────────
    next_earnings = parsed.get("next_earnings_date")
    if next_earnings:
        try:
            from datetime import date as _date

            earn_dt = _date.fromisoformat(str(next_earnings)[:10])
            days_to_earnings = (earn_dt - _date.today()).days
            if 0 <= days_to_earnings <= 7:
                flags.append(
                    FundamentalFlag(
                        "Earnings Soon",
                        f"{days_to_earnings}d away",
                        "WARN" if days_to_earnings <= 3 else "GOOD",
                        f"Earnings on {next_earnings} — expect volatility",
                    )
                )
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

    # ── Payout ratio (59j) ────────────────────────────────────
    payout = parsed.get("payout_ratio")
    if payout is not None:
        if payout > 0.80:
            score -= 3
            flags.append(
                FundamentalFlag(
                    "Payout Ratio",
                    f"{payout * 100:.0f}%",
                    "WARN",
                    "Payout > 80% — may be unsustainable",
                )
            )
        elif 0 < payout < 0.30:
            flags.append(
                FundamentalFlag(
                    "Payout Ratio",
                    f"{payout * 100:.0f}%",
                    "GOOD",
                    "Conservative payout — retains earnings for growth",
                )
            )

    # ── Insider activity (59g) ────────────────────────────────
    insider_net = parsed.get("insider_net_shares", 0)
    if insider_net and insider_net < -100000:
        score -= 3
        flags.append(
            FundamentalFlag(
                "Insider Activity",
                f"Net sell {abs(insider_net):,.0f} shares",
                "WARN",
                parsed.get("insider_summary", "Recent insider selling detected"),
            )
        )

    # ── EPS Acceleration / Minervini SEPA Screening (59p) ────────────────────
    # Rewards recent-quarter EPS acceleration — the #1 leading indicator for
    # Stage 2 multibagger candidates (Minervini SEPA method).
    eps_q1 = parsed.get("eps_q1_growth")  # Most recent quarter YoY EPS %
    eps_q2 = parsed.get("eps_q2_growth")  # Prior quarter YoY EPS %
    rev_q1 = parsed.get("revenue_q1_growth")  # Most recent quarter YoY revenue %

    if eps_q1 is not None:
        eps_acc = (eps_q1 - eps_q2) if eps_q2 is not None else None

        if (
            eps_q1 >= 25.0
            and eps_acc is not None
            and eps_acc > 0
            and (rev_q1 is None or rev_q1 > 0)
        ):
            # SEPA qualified: ≥25% YoY EPS growth + accelerating + revenue positive
            score += 12
            flags.append(
                FundamentalFlag(
                    "EPS Acceleration",
                    f"Q1={eps_q1:.0f}% YoY (acc {eps_acc:+.0f}pp)",
                    "GOOD",
                    f"SEPA qualified: EPS accelerating {eps_q1:.0f}% YoY, ↑{eps_acc:.0f}pp vs prior quarter — Minervini Stage 2 leadership criterion",
                )
            )
        elif eps_q1 >= 25.0:
            # Strong growth but not accelerating
            score += 6
            flags.append(
                FundamentalFlag(
                    "EPS Growth",
                    f"Q1={eps_q1:.0f}% YoY",
                    "GOOD",
                    f"EPS growing strongly ({eps_q1:.0f}% YoY), not yet accelerating",
                )
            )
        elif eps_acc is not None and eps_acc < -10:
            # Decelerating EPS — Stage 3/4 warning
            score -= 8
            flags.append(
                FundamentalFlag(
                    "EPS Deceleration",
                    f"Q1={eps_q1:.0f}% vs Q2={eps_q2:.0f}%",
                    "BAD",
                    f"EPS decelerating sharply ({eps_acc:+.0f}pp QoQ) — distribution/topping risk",
                )
            )

    return max(0, min(100, score)), flags


# ── Main entry point ─────────────────────────────────────────


_yf_ttl_cache: BoundedTTLCache = BoundedTTLCache(
    ttl_seconds=7200.0,
    max_size=_MAX_FUND_CACHE,
    name="yfinance_fundamentals",
)
_yf_data_cache: OrderedDict[str, tuple[float, dict]] = _yf_ttl_cache._store
_yf_data_lock = _yf_ttl_cache.lock


def _put_yf_data_cache(sym_clean: str, ts: float, payload: dict) -> None:
    _yf_data_cache[sym_clean] = (ts, payload)
    if hasattr(_yf_data_cache, "move_to_end"):
        _yf_data_cache.move_to_end(sym_clean)
        while len(_yf_data_cache) > _MAX_FUND_CACHE:
            _yf_data_cache.popitem(last=False)


def clear_fundamental_caches() -> int:
    """Evict in-RAM fundamental & yfinance caches for memory_guard trims."""
    cleared = _fund_ttl_cache.clear()
    cleared += _yf_ttl_cache.clear()
    return cleared


def reset_all() -> int:
    """Uniform SSOT cache reset hook for tests and memory guard."""
    return clear_fundamental_caches()


try:
    from engine.memory_guard import register_trim_callback

    register_trim_callback(clear_fundamental_caches)
except Exception as exc_mg:
    logger.debug(f"[analysis.fundamental] memory_guard register skipped: {exc_mg}")


def _get_analysis_cache():
    """Lazy loader for persistent SQLite cache."""
    try:
        from engine.analysis_cache import AnalysisCache

        return AnalysisCache()
    except Exception:
        return None


def _extract_eps_acceleration(
    info: dict, q_inc: Optional[Any] = None
) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float], bool]:
    """
    Extracts YoY EPS/Net Income growth for the latest 2 quarters and computes Minervini SEPA qualification.
    Returns: (eps_q1_growth, eps_q2_growth, eps_acceleration, revenue_q1_growth, sepa_qualified)
    """
    eps_q1 = None
    eps_q2 = None
    rev_q1 = None

    # Try statement first for exact 2-quarter YoY
    if q_inc is not None and not getattr(q_inc, "empty", True):
        try:
            net_row = None
            for cand in ("Net Income", "Net Income Common Stockholders", "Basic EPS"):
                if cand in q_inc.index:
                    net_row = cand
                    break
            rev_row = (
                "Total Revenue"
                if "Total Revenue" in q_inc.index
                else ("Operating Revenue" if "Operating Revenue" in q_inc.index else None)
            )

            cols = list(q_inc.columns)
            if net_row and len(cols) >= 5:
                p0 = float(q_inc.loc[net_row].iloc[0])
                p4 = float(q_inc.loc[net_row].iloc[4])
                if not _is_nan(p0) and not _is_nan(p4) and abs(p4) > 0:
                    eps_q1 = round(((p0 - p4) / abs(p4)) * 100.0, 1)

                if len(cols) >= 6:
                    p1 = float(q_inc.loc[net_row].iloc[1])
                    p5 = float(q_inc.loc[net_row].iloc[5])
                    if not _is_nan(p1) and not _is_nan(p5) and abs(p5) > 0:
                        eps_q2 = round(((p1 - p5) / abs(p5)) * 100.0, 1)

            if rev_row and len(cols) >= 5:
                r0 = float(q_inc.loc[rev_row].iloc[0])
                r4 = float(q_inc.loc[rev_row].iloc[4])
                if not _is_nan(r0) and not _is_nan(r4) and abs(r4) > 0:
                    rev_q1 = round(((r0 - r4) / abs(r4)) * 100.0, 1)
        except Exception as e_suppressed:
            logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

    # Fallback to ticker.info keys if statement was unavailable or lacked 5 quarters
    if eps_q1 is None and info.get("earningsQuarterlyGrowth") is not None:
        try:
            eps_q1 = round(float(info["earningsQuarterlyGrowth"]) * 100.0, 1)
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

    if rev_q1 is None and info.get("revenueQuarterlyGrowth") is not None:
        try:
            rev_q1 = round(float(info["revenueQuarterlyGrowth"]) * 100.0, 1)
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

    eps_acc = (eps_q1 - eps_q2) if (eps_q1 is not None and eps_q2 is not None) else None
    sepa = bool(
        eps_q1 is not None
        and eps_q1 >= 25.0
        and (eps_acc is None or eps_acc > 0)
        and (rev_q1 is None or rev_q1 > 0)
    )

    return eps_q1, eps_q2, eps_acc, rev_q1, sepa


def _fetch_yfinance(symbol: str, fast: bool = False) -> dict:
    """
    Fetch comprehensive fundamentals from Yahoo Finance with persistent SQLite caching.
    When fast=True, skips downloading 4 heavy statements and parses metrics directly from info.
    """
    # Indices don't have fundamentals (no P/E, ROE, etc.)
    if symbol.upper() in FUNDAMENTAL_INDEX_ALIASES:
        return {}

    sym_clean = symbol.upper().replace(".NS", "").replace("NSE:", "").strip()
    now = time.time()

    with _yf_data_lock:
        if sym_clean in _yf_data_cache:
            ts, cached_dict = _yf_data_cache[sym_clean]
            if now - ts < 7200.0:
                return cached_dict.copy()

    # Tier 2: Check persistent SQLite cache (24-hour TTL)
    cache = _get_analysis_cache()
    if cache:
        cached_sql = cache.get_macro(f"yf_fund_{sym_clean}")
        if cached_sql and isinstance(cached_sql, dict):
            with _yf_data_lock:
                _put_yf_data_cache(sym_clean, now, cached_sql)
            return cached_sql.copy()

    try:
        import yfinance as yf
        from engine.shared_executors import get_io_executor

        try:
            from market.yfinance_provider import _to_yf_symbol

            yf_sym = _to_yf_symbol(symbol)
        except ImportError:
            yf_sym = f"{symbol.upper()}.NS"

        ticker = yf.Ticker(yf_sym)
        info = ticker.info

        if not info or info.get("regularMarketPrice") is None:
            ticker = yf.Ticker(f"{symbol.upper()}.BO")
            info = ticker.info

        if not info or info.get("regularMarketPrice") is None:
            return {}

        # Map yfinance info keys
        roe_raw = info.get("returnOnEquity")
        npm_raw = info.get("profitMargins")
        rev_growth_raw = info.get("revenueGrowth")
        earn_growth_raw = info.get("earningsGrowth")
        div_yield_raw = info.get("dividendYield")

        ltp = info.get("regularMarketPrice") or info.get("currentPrice") or 0
        w52_high = info.get("fiftyTwoWeekHigh")
        w52_low = info.get("fiftyTwoWeekLow")
        pct_from_high = round((ltp - w52_high) / w52_high * 100, 1) if w52_high and ltp else None
        mcap = info.get("marketCap")
        mcap_cr = round(mcap / 1e7, 0) if mcap else None

        insider_pct = info.get("heldPercentInsiders")
        inst_pct = info.get("heldPercentInstitutions")
        promoter = round(insider_pct * 100, 1) if insider_pct else None
        institutional = round(inst_pct * 100, 1) if inst_pct else None

        analyst_count = info.get("numberOfAnalystOpinions")
        analyst_rating = info.get("recommendationKey")
        target_mean = info.get("targetMeanPrice")
        target_high = info.get("targetHighPrice")
        target_low = info.get("targetLowPrice")
        target_upside = round((target_mean - ltp) / ltp * 100, 1) if target_mean and ltp else None

        if fast:
            # Ultra-fast mode: construct result directly from ticker.info without statement downloads
            res = {
                "name": info.get("longName") or info.get("shortName") or symbol,
                "pe": info.get("trailingPE"),
                "pb": info.get("priceToBook"),
                "roe": round(roe_raw * 100, 1) if roe_raw else None,
                "roce": None,
                "npm": round(npm_raw * 100, 1) if npm_raw else None,
                "sales_growth": round(rev_growth_raw * 100, 1) if rev_growth_raw else None,
                "profit_growth": round(earn_growth_raw * 100, 1) if earn_growth_raw else None,
                "debt_equity": round(info.get("debtToEquity", 0) / 100, 2)
                if info.get("debtToEquity")
                else None,
                "current_ratio": info.get("currentRatio"),
                "interest_coverage": None,
                "free_cash_flow": None,
                "promoter_holding": promoter,
                "institutional_holding": institutional,
                "pledged_pct": None,
                "dividend_yield": round(div_yield_raw * 100, 1) if div_yield_raw else None,
                "ev_ebitda": info.get("enterpriseToEbitda"),
                "market_cap": mcap_cr,
                "week52_high": w52_high,
                "week52_low": w52_low,
                "pct_from_52w_high": pct_from_high,
                "avg_50d": info.get("fiftyDayAverage"),
                "avg_200d": info.get("twoHundredDayAverage"),
                "beta": info.get("beta"),
                "analyst_count": analyst_count,
                "analyst_rating": analyst_rating,
                "target_price_mean": target_mean,
                "target_price_high": target_high,
                "target_price_low": target_low,
                "target_upside_pct": target_upside,
                "sector": info.get("sector"),
                "industry": info.get("industry"),
                "forward_pe": info.get("forwardPE"),
                "next_earnings_date": None,
                "earnings_estimate": None,
                "overall_risk": info.get("overallRisk"),
                "audit_risk": info.get("auditRisk"),
                "board_risk": info.get("boardRisk"),
                "operating_margin": round(info["operatingMargins"] * 100, 1)
                if info.get("operatingMargins")
                else None,
                "gross_margin": round(info["grossMargins"] * 100, 1)
                if info.get("grossMargins")
                else None,
                "ebitda_margin": round(info["ebitdaMargins"] * 100, 1)
                if info.get("ebitdaMargins")
                else None,
                "total_cash_cr": round(info["totalCash"] / 1e7, 0)
                if info.get("totalCash")
                else None,
                "total_debt_cr": round(info["totalDebt"] / 1e7, 0)
                if info.get("totalDebt")
                else None,
                "price_to_sales": info.get("priceToSalesTrailing12Months"),
                "ev_to_revenue": info.get("enterpriseToRevenue"),
                "payout_ratio": info.get("payoutRatio"),
                "shares_outstanding": info.get("sharesOutstanding"),
                "five_yr_avg_div_yield": info.get("fiveYearAvgDividendYield"),
                "insider_transactions": [],
                "quarterly_revenue": [],
                "eps_q1_growth": _extract_eps_acceleration(info, None)[0],
                "eps_q2_growth": _extract_eps_acceleration(info, None)[1],
                "eps_acceleration": _extract_eps_acceleration(info, None)[2],
                "revenue_q1_growth": _extract_eps_acceleration(info, None)[3],
                "sepa_qualified": _extract_eps_acceleration(info, None)[4],
                "_data_source": "yfinance_fast",
            }
            with _yf_data_lock:
                _put_yf_data_cache(sym_clean, now, res)
            if cache:
                cache.save_macro(f"yf_fund_{sym_clean}", res, ttl_minutes=1440)
            return res

        # Fetch financial statements concurrently
        bs, inc, cf, q_inc = None, None, None, None

        def _get_bs():
            try:
                return ticker.balance_sheet
            except Exception:
                return None

        def _get_inc():
            try:
                return ticker.income_stmt
            except Exception:
                return None

        def _get_cf():
            try:
                return ticker.cashflow
            except Exception:
                return None

        def _get_q_inc():
            try:
                return ticker.quarterly_income_stmt
            except Exception:
                return None

        executor = get_io_executor()
        f_bs = executor.submit(_get_bs)
        f_inc = executor.submit(_get_inc)
        f_cf = executor.submit(_get_cf)
        f_q_inc = executor.submit(_get_q_inc)
        bs = f_bs.result()
        inc = f_inc.result()
        cf = f_cf.result()
        q_inc = f_q_inc.result()

        roe_computed = None
        roce_computed = None
        try:
            if bs is not None and inc is not None and not bs.empty and not inc.empty:
                if (
                    "Net Income Common Stockholders" in inc.index
                    and "Stockholders Equity" in bs.index
                ):
                    net_income = inc.loc["Net Income Common Stockholders"].iloc[0]
                    equity = bs.loc["Stockholders Equity"].iloc[0]
                    if equity and equity > 0 and not _is_nan(net_income):
                        roe_computed = round((net_income / equity) * 100, 1)

                ebit = inc.loc["EBIT"].iloc[0] if "EBIT" in inc.index else None
                total_assets = (
                    bs.loc["Total Assets"].iloc[0] if "Total Assets" in bs.index else None
                )
                current_liab = (
                    bs.loc["Current Liabilities"].iloc[0]
                    if "Current Liabilities" in bs.index
                    else None
                )
                current_assets = (
                    bs.loc["Current Assets"].iloc[0] if "Current Assets" in bs.index else None
                )

                if ebit and total_assets and current_liab and not _is_nan(ebit):
                    capital_employed = total_assets - current_liab
                    if capital_employed > 0:
                        roce_computed = round((ebit / capital_employed) * 100, 1)

                if (
                    current_assets
                    and current_liab
                    and not _is_nan(current_assets)
                    and current_liab > 0
                ):
                    current_ratio_computed = round(current_assets / current_liab, 2)

                if ebit and not _is_nan(ebit):
                    for idx_name in inc.index:
                        if (
                            "interest" in str(idx_name).lower()
                            and "expense" in str(idx_name).lower()
                            and "non" not in str(idx_name).lower()
                        ):
                            int_exp = abs(inc.loc[idx_name].iloc[0])
                            if int_exp and not _is_nan(int_exp) and int_exp > 0:
                                interest_coverage_computed = round(ebit / int_exp, 1)
                            break
        except Exception as e_suppressed:
            logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

        roe_final = roe_computed or (round(roe_raw * 100, 1) if roe_raw else None)
        cr = locals().get("current_ratio_computed") or info.get("currentRatio")

        insider_pct = info.get("heldPercentInsiders")
        inst_pct = info.get("heldPercentInstitutions")
        promoter = round(insider_pct * 100, 1) if insider_pct else None
        institutional = round(inst_pct * 100, 1) if inst_pct else None

        ltp = info.get("regularMarketPrice") or info.get("currentPrice") or 0
        w52_high = info.get("fiftyTwoWeekHigh")
        w52_low = info.get("fiftyTwoWeekLow")
        pct_from_high = round((ltp - w52_high) / w52_high * 100, 1) if w52_high and ltp else None
        mcap = info.get("marketCap")
        mcap_cr = round(mcap / 1e7, 0) if mcap else None

        fcf = None
        try:
            if cf is not None and not cf.empty and "Free Cash Flow" in cf.index:
                fcf_raw = cf.loc["Free Cash Flow"].iloc[0]
                if fcf_raw and not _is_nan(fcf_raw):
                    fcf = round(fcf_raw / 1e7, 1)
        except Exception as e_suppressed:
            logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

        analyst_count = info.get("numberOfAnalystOpinions")
        analyst_rating = info.get("recommendationKey")
        target_mean = info.get("targetMeanPrice")
        target_high = info.get("targetHighPrice")
        target_low = info.get("targetLowPrice")
        target_upside = round((target_mean - ltp) / ltp * 100, 1) if target_mean and ltp else None

        quarterly = []
        try:
            if q_inc is not None and not q_inc.empty:
                for col in q_inc.columns[:4]:
                    q_date = str(col)[:10]
                    rev = (
                        q_inc.loc["Total Revenue"].loc[col]
                        if "Total Revenue" in q_inc.index
                        else None
                    )
                    net_p = (
                        q_inc.loc["Net Income"].loc[col] if "Net Income" in q_inc.index else None
                    )
                    entry = {"quarter": q_date}
                    if rev is not None and not _is_nan(rev):
                        entry["revenue_cr"] = round(rev / 1e7, 1)
                    if net_p is not None and not _is_nan(net_p):
                        entry["profit_cr"] = round(net_p / 1e7, 1)
                    if len(entry) > 1:
                        quarterly.append(entry)
        except Exception as e_suppressed:
            logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

        res = {
            "name": info.get("longName") or info.get("shortName") or symbol,
            "pe": info.get("trailingPE"),
            "pb": info.get("priceToBook"),
            "roe": roe_final,
            "roce": roce_computed,
            "npm": round(npm_raw * 100, 1) if npm_raw else None,
            "sales_growth": round(rev_growth_raw * 100, 1) if rev_growth_raw else None,
            "profit_growth": round(earn_growth_raw * 100, 1) if earn_growth_raw else None,
            "debt_equity": round(info.get("debtToEquity", 0) / 100, 2)
            if info.get("debtToEquity")
            else None,
            "current_ratio": cr,
            "interest_coverage": locals().get("interest_coverage_computed"),
            "free_cash_flow": fcf,
            "promoter_holding": promoter,
            "institutional_holding": institutional,
            "pledged_pct": None,
            "dividend_yield": round(div_yield_raw * 100, 1) if div_yield_raw else None,
            "ev_ebitda": info.get("enterpriseToEbitda"),
            # Price context
            "market_cap": mcap_cr,
            "week52_high": w52_high,
            "week52_low": w52_low,
            "pct_from_52w_high": pct_from_high,
            "avg_50d": info.get("fiftyDayAverage"),
            "avg_200d": info.get("twoHundredDayAverage"),
            "beta": info.get("beta"),
            # Analyst consensus
            "analyst_count": analyst_count,
            "analyst_rating": analyst_rating,
            "target_price_mean": target_mean,
            "target_price_high": target_high,
            "target_price_low": target_low,
            "target_upside_pct": target_upside,
            # 59a: Sector/Industry
            "sector": info.get("sector"),
            "industry": info.get("industry"),
            # 59f: Forward estimates
            "forward_pe": info.get("forwardPE"),
            "next_earnings_date": _extract_earnings_date(ticker),
            "earnings_estimate": info.get("earningsAverage") if hasattr(info, "get") else None,
            # 59e: Governance risk (ISS scores 1-10)
            "overall_risk": info.get("overallRisk"),
            "audit_risk": info.get("auditRisk"),
            "board_risk": info.get("boardRisk"),
            # 59h: Margins
            "operating_margin": round(info["operatingMargins"] * 100, 1)
            if info.get("operatingMargins")
            else None,
            "gross_margin": round(info["grossMargins"] * 100, 1)
            if info.get("grossMargins")
            else None,
            "ebitda_margin": round(info["ebitdaMargins"] * 100, 1)
            if info.get("ebitdaMargins")
            else None,
            # 59i: Cash & debt
            "total_cash_cr": round(info["totalCash"] / 1e7, 0) if info.get("totalCash") else None,
            "total_debt_cr": round(info["totalDebt"] / 1e7, 0) if info.get("totalDebt") else None,
            # 59k: Valuation multiples
            "price_to_sales": info.get("priceToSalesTrailing12Months"),
            "ev_to_revenue": info.get("enterpriseToRevenue"),
            # 59j: Dividend
            "payout_ratio": info.get("payoutRatio"),
            "five_yr_avg_div_yield": info.get("fiveYearAvgDividendYield"),
            # 59g: Insider transactions
            "insider_transactions": _extract_insider_txns(ticker),
            # Quarterly trend
            "quarterly_revenue": quarterly,
            "eps_q1_growth": _extract_eps_acceleration(info, q_inc)[0],
            "eps_q2_growth": _extract_eps_acceleration(info, q_inc)[1],
            "eps_acceleration": _extract_eps_acceleration(info, q_inc)[2],
            "revenue_q1_growth": _extract_eps_acceleration(info, q_inc)[3],
            "sepa_qualified": _extract_eps_acceleration(info, q_inc)[4],
            "_data_source": "yfinance",
        }

        with _yf_data_lock:
            _put_yf_data_cache(sym_clean, now, res)

        return res
    except Exception:
        return {}


def _extract_earnings_date(ticker) -> Optional[str]:
    """Extract next earnings date from yfinance ticker."""
    try:
        cal = ticker.calendar
        if cal and "Earnings Date" in cal:
            dates = cal["Earnings Date"]
            if isinstance(dates, list) and dates:
                return str(dates[0])
            return str(dates) if dates else None
    except Exception as e_suppressed:
        logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")
    return None


def _extract_insider_txns(ticker, limit: int = 5) -> list[dict]:
    """Extract recent insider transactions from yfinance."""
    try:
        ins = ticker.insider_transactions
        if ins is None or ins.empty:
            return []
        results = []
        for _, row in ins.head(limit).iterrows():
            results.append(
                {
                    "insider": str(row.get("Insider", "")),
                    "position": str(row.get("Position", "")),
                    "transaction": str(row.get("Transaction", "")),
                    "shares": int(row.get("Shares", 0)),
                    "value": float(row.get("Value", 0)),
                    "date": str(row.get("Start Date", ""))[:10],
                }
            )
        return results
    except Exception:
        return []


def _is_nan(val) -> bool:
    """Check if a value is NaN (works for float and numpy)."""
    try:
        import math

        return math.isnan(float(val))
    except (TypeError, ValueError):
        return False


def _parse_shareholding_xbrl(xbrl_text: str, quarter: str = "") -> dict:
    """Parse NSE XBRL shareholding XML into a clean dict."""
    import xml.etree.ElementTree as ET

    context_map = {
        "ShareholdingOfPromoterAndPromoterGroup_ContextI": "promoter_pct",
        "InstitutionsForeign_ContextI": "fii_pct",
        "InstitutionsDomestic_ContextI": "dii_pct",
        "NonInstitutions_ContextI": "retail_pct",
        "MutualFundsOrUTI_ContextI": "mutual_funds_pct",
        "InsuranceCompanies_ContextI": "insurance_pct",
        "PublicShareholding_ContextI": "public_pct",
    }

    result = {"quarter": quarter}
    root = ET.fromstring(xbrl_text)

    for elem in root.iter():
        tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
        ctx = elem.get("contextRef", "")

        if tag == "ShareholdingAsAPercentageOfTotalNumberOfShares" and ctx in context_map:
            try:
                result[context_map[ctx]] = round(float(elem.text) * 100, 2)
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}"
                )

        if tag == "WhetherAnySharesHeldByPromotersAreEncumberedUnderPledged" and ctx == "MainI":
            result["pledged"] = elem.text.lower() == "true" if elem.text else False

    result.setdefault("pledged", False)
    return result


def _fetch_nse_shareholding(symbol: str) -> dict:
    """
    Fetch quarterly shareholding pattern from NSE XBRL filings.

    Returns dict with: promoter_pct, fii_pct, dii_pct, retail_pct,
    pledged (bool), mutual_funds_pct, insurance_pct, quarter.
    Empty dict on failure.
    """
    try:
        from market.http_pool import get_nse_client

        session = get_nse_client()
        # Get XBRL URL from master list
        r = session.get(
            f"https://www.nseindia.com/api/corporate-share-holdings-master?index=equities&symbol={symbol.upper()}",
            timeout=8,
        )
        if r.status_code != 200:
            return {}

        master = r.json()
        if not isinstance(master, list) or not master:
            return {}

        latest = master[0]
        xbrl_url = latest.get("xbrl", "")
        quarter = latest.get("date", "")
        if not xbrl_url:
            return {}

        # Fetch and parse XBRL
        r2 = session.get(xbrl_url, timeout=10)
        if r2.status_code != 200:
            return {}

        return _parse_shareholding_xbrl(r2.text, quarter)

    except Exception:
        return {}


def _fetch_nse_announcements(symbol: str, limit: int = 5) -> list[dict]:
    """Fetch recent corporate announcements from NSE."""
    try:
        from market.http_pool import get_nse_client

        session = get_nse_client()
        r = session.get(
            f"https://www.nseindia.com/api/corporate-announcements?index=equities&symbol={symbol.upper()}",
            timeout=8,
        )
        r.raise_for_status()
        data = r.json()
        results = []
        if isinstance(data, list):
            for item in data[:limit]:
                results.append(
                    {
                        "date": item.get("an_dt", "")[:20],
                        "desc": item.get("desc", ""),
                        "subject": item.get("attchmntText", item.get("desc", ""))[:100],
                    }
                )
        return results
    except Exception:
        return []


def _snapshot_to_dict(snap: FundamentalSnapshot) -> dict:
    d = {k: getattr(snap, k) for k in snap.__dataclass_fields__}
    d["flags"] = [
        {"metric": f.metric, "value": f.value, "verdict": f.verdict, "detail": f.detail}
        for f in snap.flags
    ]
    return d


def _snapshot_from_dict(d: dict) -> FundamentalSnapshot:
    data = d.copy()
    data["flags"] = [FundamentalFlag(**f) for f in data.get("flags", [])]
    # Filter only known fields
    known_fields = set(FundamentalSnapshot.__dataclass_fields__.keys())
    filtered = {k: v for k, v in data.items() if k in known_fields}
    return FundamentalSnapshot(**filtered)


def analyse(symbol: str, fast: bool = False, **_kwargs) -> FundamentalSnapshot:
    """
    Full fundamental analysis for a stock symbol with fast in-memory & persistent caching.

    Data cascade (real data only, no mocks):
      1. In-memory & SQLite cache (instant 0.01ms)
      2. yfinance fast extraction (when fast=True, ~1.5s)
      3. Screener.in + deep yfinance (when fast=False)
      4. None values if both fail (prevents hallucinated analysis)

    Args:
        symbol:   NSE/BSE trading symbol e.g. "RELIANCE", "HDFCBANK"
        fast:     If True, skips scraping 4 statements and uses fast ticker info
    """
    sym_upper = symbol.upper().strip()
    now_ts = time.time()

    # Tier 1: In-memory cache (0.01ms)
    with _fund_cache_lock:
        if sym_upper in _fund_cache:
            ts, snap = _fund_cache[sym_upper]
            if now_ts - ts < _FUND_TTL_SECONDS:
                if hasattr(_fund_cache, "move_to_end"):
                    _fund_cache.move_to_end(sym_upper)
                return snap

    # Tier 2: Persistent eod_store company_fundamentals (30-day TTL)
    try:
        from engine.eod_store import get_cached_fundamentals

        cached_eod = get_cached_fundamentals(sym_upper, max_age_days=30)
        if (
            cached_eod
            and isinstance(cached_eod, dict)
            and (cached_eod.get("pe") is not None or cached_eod.get("roe") is not None)
        ):
            snap = _snapshot_from_dict(cached_eod)
            with _fund_cache_lock:
                _put_fund_cache(sym_upper, now_ts, snap)
            return snap
    except Exception as e_suppressed:
        logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

    # Tier 3: Persistent SQLite analysis_cache (24-hour TTL)
    cache = _get_analysis_cache()
    if cache:
        cached_sql = cache.get_macro(f"fund_snap_{sym_upper}")
        if cached_sql and isinstance(cached_sql, dict):
            try:
                snap = _snapshot_from_dict(cached_sql)
                with _fund_cache_lock:
                    _put_fund_cache(sym_upper, now_ts, snap)
                return snap
            except Exception as e_suppressed:
                logger.debug(
                    f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}"
                )

    parsed = None

    if fast:
        # Fast path for Stage 1 quant screening
        yf_data = _fetch_yfinance(symbol, fast=True)
        parsed = yf_data or _unavailable(symbol)
    else:
        # 1. Screener.in (best: PE, PB, ROE, ROCE, promoter holding, pledging)
        try:
            raw = _fetch_screener(symbol)
            parsed = _parse_screener(raw)
        except Exception as e_suppressed:
            logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

        # 2. yfinance — either primary source or supplement for missing Screener fields
        yf_data = _fetch_yfinance(symbol, fast=False)

        if not parsed:
            # Screener.in failed entirely — use yfinance as primary
            parsed = yf_data or _unavailable(symbol)
        elif yf_data:
            # Screener.in worked but may have gaps — fill from yfinance
            for key, val in yf_data.items():
                if key.startswith("_"):
                    continue  # skip _data_source etc.
                if val is not None and parsed.get(key) is None:
                    parsed[key] = val

    # 3. No fake data — return None values so LLM knows data is unavailable
    if not parsed:
        parsed = _unavailable(symbol)

    score, flags = _score(parsed)

    if score >= 75:
        verdict = "STRONG"
    elif score >= 60:
        verdict = "GOOD"
    elif score >= 45:
        verdict = "NEUTRAL"
    elif score >= 30:
        verdict = "WEAK"
    else:
        verdict = "AVOID"

    # ── Analyst consensus scoring ────────────────────────────
    analyst_rating = parsed.get("analyst_rating")
    target_upside = parsed.get("target_upside_pct")
    if analyst_rating in ("strong_buy", "buy") and target_upside and target_upside > 20:
        score += 8
        flags.append(
            FundamentalFlag(
                "Analyst Consensus",
                f"{analyst_rating} (↑{target_upside:.0f}%)",
                "GOOD",
                f"{parsed.get('analyst_count', '?')} analysts, target upside {target_upside:.0f}%",
            )
        )
    elif analyst_rating in ("sell", "strong_sell"):
        score -= 8
        flags.append(
            FundamentalFlag(
                "Analyst Consensus", analyst_rating, "BAD", "Analysts recommend selling"
            )
        )

    # ── Free cash flow scoring ────────────────────────────────
    fcf = parsed.get("free_cash_flow")
    if fcf is not None:
        if fcf > 0:
            score += 5
            flags.append(
                FundamentalFlag(
                    "Free Cash Flow",
                    f"₹{fcf:.0f} Cr",
                    "GOOD",
                    "Positive FCF — earnings are real, not just accounting",
                )
            )
        elif fcf < 0:
            score -= 5
            flags.append(
                FundamentalFlag(
                    "Free Cash Flow",
                    f"₹{fcf:.0f} Cr",
                    "WARN",
                    "Negative FCF — burning cash despite reported profits",
                )
            )

    # Note: governance, earnings, payout, insider scoring is now in _score()

    # ── Fetch NSE shareholding (supplements yfinance promoter/FII data) ──
    shareholding = _fetch_nse_shareholding(symbol)
    if shareholding:
        # NSE data is more detailed — override yfinance values
        if shareholding.get("promoter_pct"):
            parsed["promoter_holding"] = shareholding["promoter_pct"]
        if shareholding.get("fii_pct"):
            parsed["fii_holding"] = shareholding["fii_pct"]
        if shareholding.get("dii_pct"):
            parsed["dii_holding"] = shareholding["dii_pct"]
        if shareholding.get("mutual_funds_pct"):
            parsed["mutual_funds_holding"] = shareholding["mutual_funds_pct"]
        if shareholding.get("retail_pct"):
            parsed["retail_holding"] = shareholding["retail_pct"]
        if shareholding.get("pledged") is not None:
            parsed["pledged_pct"] = (
                0.0 if not shareholding["pledged"] else parsed.get("pledged_pct")
            )
        parsed["shareholding_quarter"] = shareholding.get("quarter", "")

    # ── Fetch announcements (best-effort, non-blocking) ──────
    announcements = _fetch_nse_announcements(symbol)

    good_count = sum(1 for f in flags if f.verdict == "GOOD")
    bad_count = sum(1 for f in flags if f.verdict == "BAD")
    summary = (
        f"{good_count} positives / {bad_count} concerns | "
        f"Score: {score}/100 | "
        f"PE={parsed.get('pe') or 'N/A'} | "
        f"ROE={parsed.get('roe') or 'N/A'}%"
    )
    if analyst_rating:
        summary += f" | Analysts: {analyst_rating}"
    if target_upside:
        summary += f" (↑{target_upside:.0f}%)"
    snapshot = FundamentalSnapshot(
        symbol=symbol.upper(),
        name=parsed.get("name", symbol),
        pe=parsed.get("pe"),
        pb=parsed.get("pb"),
        roe=parsed.get("roe"),
        roce=parsed.get("roce"),
        npm=parsed.get("npm"),
        sales_growth=parsed.get("sales_growth"),
        profit_growth=parsed.get("profit_growth"),
        debt_equity=parsed.get("debt_equity"),
        current_ratio=parsed.get("current_ratio"),
        interest_coverage=parsed.get("interest_coverage"),
        free_cash_flow=parsed.get("free_cash_flow"),
        promoter_holding=parsed.get("promoter_holding"),
        institutional_holding=parsed.get("institutional_holding"),
        pledged_pct=parsed.get("pledged_pct"),
        dividend_yield=parsed.get("dividend_yield"),
        ev_ebitda=parsed.get("ev_ebitda"),
        # Price context
        market_cap=parsed.get("market_cap"),
        week52_high=parsed.get("week52_high"),
        week52_low=parsed.get("week52_low"),
        pct_from_52w_high=parsed.get("pct_from_52w_high"),
        avg_50d=parsed.get("avg_50d"),
        avg_200d=parsed.get("avg_200d"),
        beta=parsed.get("beta"),
        # Analyst consensus
        analyst_count=parsed.get("analyst_count"),
        analyst_rating=analyst_rating,
        target_price_mean=parsed.get("target_price_mean"),
        target_price_high=parsed.get("target_price_high"),
        target_price_low=parsed.get("target_price_low"),
        target_upside_pct=target_upside,
        # 59a: Sector/Industry
        sector=parsed.get("sector"),
        industry=parsed.get("industry"),
        # 59f: Forward estimates
        forward_pe=parsed.get("forward_pe"),
        next_earnings_date=parsed.get("next_earnings_date"),
        earnings_estimate=parsed.get("earnings_estimate"),
        # 59e: Governance
        overall_risk=parsed.get("overall_risk"),
        audit_risk=parsed.get("audit_risk"),
        board_risk=parsed.get("board_risk"),
        # 59h: Margins
        operating_margin=parsed.get("operating_margin"),
        gross_margin=parsed.get("gross_margin"),
        ebitda_margin=parsed.get("ebitda_margin"),
        # 59i: Cash/Debt
        total_cash_cr=parsed.get("total_cash_cr"),
        total_debt_cr=parsed.get("total_debt_cr"),
        # 59k: Valuation multiples
        price_to_sales=parsed.get("price_to_sales"),
        ev_to_revenue=parsed.get("ev_to_revenue"),
        # 59j: Dividend
        payout_ratio=parsed.get("payout_ratio"),
        five_yr_avg_div_yield=parsed.get("five_yr_avg_div_yield"),
        # EPS Acceleration — Minervini SEPA Screening (59p)
        eps_q1_growth=parsed.get("eps_q1_growth"),
        eps_q2_growth=parsed.get("eps_q2_growth"),
        eps_acceleration=parsed.get("eps_acceleration"),
        revenue_q1_growth=parsed.get("revenue_q1_growth"),
        sepa_qualified=bool(
            parsed.get("sepa_qualified")
            or (
                parsed.get("eps_q1_growth") is not None
                and parsed.get("eps_q1_growth") >= 25.0
                and (parsed.get("eps_acceleration") is None or parsed.get("eps_acceleration") > 0)
                and (parsed.get("revenue_q1_growth") is None or parsed.get("revenue_q1_growth") > 0)
            )
        ),
        # 59g: Insider transactions
        insider_transactions=parsed.get("insider_transactions", []),
        # Quarterly + announcements
        quarterly_revenue=parsed.get("quarterly_revenue", []),
        announcements=announcements,
        flags=flags,
        score=score,
        verdict=verdict,
        summary=summary,
    )

    with _fund_cache_lock:
        _put_fund_cache(sym_upper, now_ts, snapshot)

    if cache:
        try:
            cache.save_macro(
                f"fund_snap_{sym_upper}", _snapshot_to_dict(snapshot), ttl_minutes=1440
            )
        except Exception as e_suppressed:
            logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

    try:
        from engine.eod_store import save_fundamentals

        save_fundamentals(sym_upper, _snapshot_to_dict(snapshot))
    except Exception as e_suppressed:
        logger.debug(f"[analysis.fundamental] Non-fatal exception suppressed: {e_suppressed}")

    return snapshot


# ── Structured Fundamentals Scorer (#171) ────────────────────────


@dataclass
class MetricResult:
    """Score for a single fundamental metric."""

    metric: str
    value: Optional[float]  # raw value (None if unavailable)
    weight: float  # contribution to overall score (0–1)
    threshold_met: str  # "BULLISH" | "NEUTRAL" | "BEARISH" | "N/A"
    score: float  # weighted contribution: weight * (+1 / 0 / -1)
    label: str  # human-readable value e.g. "22.5%" or "N/A"
    detail: str = ""  # threshold description


@dataclass
class FundamentalsScore:
    """
    Structured per-metric fundamentals score for an India-listed stock (#171).

    overall_score: -1.0 to +1.0 (sum of weighted metric scores)
    signal:        "STRONG" | "NEUTRAL" | "WEAK"
    metrics:       per-metric breakdown
    """

    symbol: str
    overall_score: float  # -1.0 (all bearish) to +1.0 (all bullish)
    signal: str  # "STRONG" | "NEUTRAL" | "WEAK"
    metrics: dict[str, MetricResult]
    data_quality: str  # "screener" | "yfinance" | "unavailable"
    quarter: str = ""  # e.g. "Q3 FY25" (from shareholding data if available)

    def as_text(self) -> str:
        """Compact text for CLI or LLM consumption."""
        lines = [
            f"Fundamentals Score: {self.symbol}",
            f"Signal: {self.signal}  |  Score: {self.overall_score:+.2f}  |  "
            f"Data: {self.data_quality}",
            "",
        ]
        for name, m in self.metrics.items():
            icon = {"BULLISH": "▲", "BEARISH": "▼", "NEUTRAL": "◆", "N/A": "—"}[m.threshold_met]
            lines.append(f"  {icon} {name:<28} {m.label:<12} {m.threshold_met} ({m.detail})")
        return "\n".join(lines)


# India-adjusted rubric from #171
_RUBRIC: list[tuple[str, str, float, float, float, str, str, str]] = [
    # (display_name, parsed_key, weight, bull_threshold, bear_threshold,
    #  unit, bull_msg, bear_msg)
    (
        "ROE",
        "roe",
        0.20,
        15.0,
        8.0,
        "%",
        ">15% — strong return on equity",
        "<8% — weak equity returns",
    ),
    (
        "Net Profit Margin",
        "npm",
        0.15,
        15.0,
        5.0,
        "%",
        ">15% — healthy margins",
        "<5% — thin margins",
    ),
    (
        "Revenue Growth (3Y)",
        "sales_growth",
        0.15,
        15.0,
        5.0,
        "%",
        ">15% CAGR — strong growth",
        "<5% — slow/declining revenue",
    ),
    (
        "Debt/Equity",
        "debt_equity",
        0.15,
        None,  # lower is better → inverted logic
        None,
        "x",
        "<0.5 — low leverage",
        ">1.5 — high leverage",
    ),
    (
        "Promoter Holding",
        "promoter_holding",
        0.10,
        50.0,
        25.0,
        "%",
        ">50% — high promoter confidence",
        "<25% — low promoter stake",
    ),
    (
        "Pledged %",
        "pledged_pct",
        0.10,
        None,
        None,
        "%",
        "<10% — low pledging risk",
        ">30% — high pledging risk",
    ),
    (
        "Dividend Yield",
        "dividend_yield",
        0.05,
        2.0,
        0.0,
        "%",
        ">2% — income generating",
        "No dividend — growth or distress",
    ),
    (
        "P/E Ratio",
        "pe",
        0.10,
        None,
        None,
        "x",
        "<20 — undervalued",
        ">40 — expensive",
    ),
]


def _score_metric(key: str, value: Optional[float]) -> tuple[str, float, str, str]:
    """
    Apply India rubric for a given metric key.

    Returns: (threshold_met, weighted_contribution, label, detail)
    Debt/Equity, Pledged%, and P/E use inverted (lower=better) logic.
    """
    if value is None:
        return "N/A", 0.0, "N/A", "data unavailable"

    # ── Inverted metrics (lower = better) ────────────────────
    if key == "debt_equity":
        if value <= 0.5:
            return "BULLISH", 1.0, f"{value:.2f}x", "<0.5 — low leverage"
        if value > 1.5:
            return "BEARISH", -1.0, f"{value:.2f}x", ">1.5 — high leverage"
        return "NEUTRAL", 0.0, f"{value:.2f}x", "moderate leverage (0.5–1.5)"

    if key == "pledged_pct":
        if value < 10.0:
            return "BULLISH", 1.0, f"{value:.1f}%", "<10% pledging risk"
        if value > 30.0:
            return "BEARISH", -1.0, f"{value:.1f}%", ">30% pledging risk"
        return "NEUTRAL", 0.0, f"{value:.1f}%", "moderate pledging (10–30%)"

    if key == "pe":
        if value <= 0:
            return "BEARISH", -1.0, f"{value:.1f}x", "negative PE — loss-making"
        if value < 20:
            return "BULLISH", 1.0, f"{value:.1f}x", "<20 — undervalued"
        if value > 40:
            return "BEARISH", -1.0, f"{value:.1f}x", ">40 — expensive"
        return "NEUTRAL", 0.0, f"{value:.1f}x", "fairly valued (20–40)"

    # ── Standard metrics (higher = better) ───────────────────
    # Find thresholds from rubric
    bull_thresh, bear_thresh, unit = None, None, "%"
    detail_bull, detail_bear = "", ""
    for _name, rkey, _w, bt, brt, u, db, dbr in _RUBRIC:
        if rkey == key:
            bull_thresh, bear_thresh = bt, brt
            unit = u
            detail_bull, detail_bear = db, dbr
            break

    if bull_thresh is None:
        return "NEUTRAL", 0.0, f"{value:.1f}{unit}", "no threshold defined"

    if value >= bull_thresh:
        return "BULLISH", 1.0, f"{value:.1f}{unit}", detail_bull
    if value < bear_thresh:
        return "BEARISH", -1.0, f"{value:.1f}{unit}", detail_bear
    return "NEUTRAL", 0.0, f"{value:.1f}{unit}", f"between {bear_thresh}–{bull_thresh}{unit}"


def score_fundamentals(symbol: str) -> FundamentalsScore:
    """
    Score an India-listed stock on the structured 8-metric rubric (#171).

    Uses the same data cascade as analyse() (Screener.in → yfinance).
    Returns a FundamentalsScore with per-metric breakdown and an
    overall signal: STRONG (+0.30 to +1.0) | NEUTRAL | WEAK (-1.0 to -0.30).

    Args:
        symbol: NSE/BSE trading symbol e.g. "RELIANCE", "HDFCBANK"
    """
    snap = analyse(symbol)

    # Map FundamentalSnapshot fields to parsed dict for rubric
    parsed = {
        "roe": snap.roe,
        "npm": snap.npm,
        "sales_growth": snap.sales_growth,
        "debt_equity": snap.debt_equity,
        "promoter_holding": snap.promoter_holding,
        "pledged_pct": snap.pledged_pct,
        "dividend_yield": snap.dividend_yield,
        "pe": snap.pe,
    }

    metrics: dict[str, MetricResult] = {}
    total_score = 0.0

    for display_name, key, weight, *_ in _RUBRIC:
        value = parsed.get(key)
        threshold_met, contrib, label, detail = _score_metric(key, value)
        weighted = contrib * weight
        total_score += weighted
        metrics[display_name] = MetricResult(
            metric=display_name,
            value=value,
            weight=weight,
            threshold_met=threshold_met,
            score=weighted,
            label=label,
            detail=detail,
        )

    # Signal thresholds
    if total_score >= 0.20:
        signal = "STRONG"
    elif total_score <= -0.20:
        signal = "WEAK"
    else:
        signal = "NEUTRAL"

    # Data quality tag
    if snap.roe is not None and snap.roce is not None:
        data_quality = "screener"
    elif snap.roe is not None or snap.pe is not None:
        data_quality = "yfinance"
    else:
        data_quality = "unavailable"

    quarter = getattr(snap, "shareholding_quarter", "") or ""

    return FundamentalsScore(
        symbol=snap.symbol,
        overall_score=round(total_score, 3),
        signal=signal,
        metrics=metrics,
        data_quality=data_quality,
        quarter=quarter,
    )


def get_fundamental_snapshot(symbol: str, fast: bool = True) -> Optional[dict[str, Any]]:
    """Fetch fundamental analysis for symbol and return as a clean dictionary for storage/caching."""
    try:
        snap = analyse(symbol, fast=fast)
        if snap:
            if hasattr(snap, "as_dict"):
                return snap.as_dict()
            return dataclasses.asdict(snap)
    except Exception as e:
        logger.warning(f"[fundamental] Failed to get fundamental snapshot for {symbol}: {e}")
    return None
