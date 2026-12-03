"""
market/active_stocks.py
───────────────────────
NSE Most Active Stocks — proxy for retail/institutional interest.

A stock appearing in most-active with unusual volume is a signal
worth feeding into sentiment analysis.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from rich.console import Console
from rich.table import Table

console = Console()


@dataclass
class ActiveStock:
    symbol: str
    volume: int
    value_cr: float  # traded value in crores
    ltp: float
    change_pct: float


def _get_most_active_via_fyers_screener(by: str = "volume", limit: int = 20) -> list[ActiveStock]:
    """Query Fyers Screener v3 (TX_AUX bucket) for active institutional leaders without scraping."""
    try:
        from brokers.session import get_data_broker
        from config.discovery_policy import get_discovery_policy
        from market.fyers_screener_funnel import (
            _extract_candidate_rows,
            _extract_symbol_clean,
            _safe_float,
        )

        broker = get_data_broker()
        if broker is None or getattr(broker, "_is_mock", False):
            return []
        get_std = getattr(broker, "get_screener_standard", None)
        if not callable(get_std):
            return []

        policy = get_discovery_policy()
        universe = "iw010" if policy.profile == "BALANCED" else "cs004"
        if by in ("value", "turnover"):
            from market.fyers_screener_funnel import _EQUITY_DAILY_FIELDS

            res = get_std(
                screener_id="most_active_by_value",
                universe=universe,
                fields=_EQUITY_DAILY_FIELDS,
            )
        else:
            res = get_std(
                screener_id="most_active_by_value",
                universe=universe,
                fields="symbolticker,t0_close_ltp,t0_per_change,t0_volume,ttv",
                order_by="t0_volume",
                order="desc",
            )
        rows = _extract_candidate_rows(res)
        if not rows:
            return []

        out: list[ActiveStock] = []
        seen: set[str] = set()
        for row in rows:
            sym = _extract_symbol_clean(row)
            if not sym or sym in seen:
                continue
            seen.add(sym)
            ltp = _safe_float(row.get("t0_close_ltp") or row.get("ltp"))
            vol = int(_safe_float(row.get("t0_volume")))
            ttv = _safe_float(row.get("ttv"))
            value_cr = round(ttv / 1e7, 1) if ttv > 0 else round((ltp * vol) / 1e7, 1)
            out.append(
                ActiveStock(
                    symbol=sym,
                    volume=vol,
                    value_cr=value_cr,
                    ltp=ltp,
                    change_pct=round(_safe_float(row.get("t0_per_change")), 2),
                )
            )
            if len(out) >= limit:
                break
        return out
    except Exception:
        return []


def get_most_active(by: str = "volume", limit: int = 20) -> list[ActiveStock]:
    """
    Fetch most active stocks — Fyers Screener v3 TX_AUX primary, NSE India HTTP fallback.

    Args:
        by: "volume" or "value"
        limit: max results

    Returns:
        List of ActiveStock, sorted by activity. Empty list on failure.
    """
    fyers_rows = _get_most_active_via_fyers_screener(by=by, limit=limit)
    if fyers_rows:
        return fyers_rows

    try:
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
            "Referer": "https://www.nseindia.com",
        }
        with httpx.Client(follow_redirects=True) as session:
            session.get("https://www.nseindia.com", headers=headers, timeout=5)

            url = f"https://www.nseindia.com/api/live-analysis-most-active-securities?index={by}"
            r = session.get(url, headers=headers, timeout=8)
            r.raise_for_status()
            data = r.json()

        results = []
        for item in data.get("data", [])[:limit]:
            try:
                # NSE uses totalTradedValue (in rupees) and lastPrice
                traded_val = float(
                    item.get("totalTradedValue", 0) or item.get("turnoverInLakhs", 0) or 0
                )
                value_cr = (
                    round(traded_val / 1e7, 1) if traded_val > 1e6 else round(traded_val / 100, 1)
                )
                results.append(
                    ActiveStock(
                        symbol=item.get("symbol", ""),
                        volume=int(
                            item.get("quantityTraded", 0) or item.get("totalTradedVolume", 0) or 0
                        ),
                        value_cr=value_cr,
                        ltp=float(item.get("lastPrice", 0) or item.get("ltp", 0) or 0),
                        change_pct=float(item.get("pChange", 0)),
                    )
                )
            except (ValueError, TypeError):
                continue
        return results

    except Exception:
        return []


def print_most_active(by: str = "volume", limit: int = 15) -> None:
    """Display most active stocks as a Rich table."""
    stocks = get_most_active(by=by, limit=limit)
    if not stocks:
        console.print("[dim]Could not fetch most active stocks from NSE.[/dim]")
        return

    table = Table(title=f"Most Active Stocks (by {by})")
    table.add_column("Symbol", style="cyan bold")
    table.add_column("LTP", justify="right")
    table.add_column("Change", justify="right")
    table.add_column("Volume", justify="right")
    table.add_column("Value (Cr)", justify="right")

    for s in stocks:
        chg_style = "green" if s.change_pct >= 0 else "red"
        table.add_row(
            s.symbol,
            f"₹{s.ltp:,.2f}" if s.ltp else "—",
            f"[{chg_style}]{s.change_pct:+.1f}%[/{chg_style}]",
            f"{s.volume:,}",
            f"₹{s.value_cr:,.0f}",
        )

    console.print(table)
