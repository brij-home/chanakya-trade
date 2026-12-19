"""Market, Broker, Technical, Options Basics, News & Alert tool registrations."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent.tools import ToolRegistry

logger = logging.getLogger("agent.tools.market")


def _run_signal_ensemble(symbol: str, days: int = 250) -> dict:
    """Fetch OHLCV and run the 5-strategy ensemble for the given symbol."""
    from engine.signal_ensemble import ensemble_signal
    from market.history import get_ohlcv

    df = get_ohlcv(symbol, days=days)
    sig = ensemble_signal(df)
    return {
        "symbol": symbol,
        "verdict": sig.verdict,
        "signal": sig.signal,
        "confidence": sig.confidence,
        "bull_score": sig.bull_score,
        "bear_score": sig.bear_score,
        "hurst": sig.hurst,
        "adx": sig.adx,
        "breakdown": {
            name: {"signal": v.signal, "label": v.label, "detail": v.detail}
            for name, v in sig.breakdown.items()
        },
    }


def register_market_tools(reg: "ToolRegistry") -> None:
    """Register broker, quote, options basics, technical, news, and alert tools."""
    # ── Broker / Account ──────────────────────────────────────
    from brokers.session import get_broker

    reg.register(
        name="get_funds",
        description="Get the user's available cash, used margin, and total account balance.",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: get_broker().get_funds(),
    )

    reg.register(
        name="get_holdings",
        description="Get all long-term delivery holdings with current price and P&L.",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: get_broker().get_holdings(),
    )

    reg.register(
        name="get_positions",
        description="Get all open intraday and F&O positions with current P&L.",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: get_broker().get_positions(),
    )

    reg.register(
        name="get_orders",
        description="Get all orders placed today with their status.",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: get_broker().get_orders(),
    )

    # ── Market Data ───────────────────────────────────────────
    from market.quotes import get_quote
    from market.indices import get_market_snapshot, get_vix, get_sector_snapshot
    from market.options import get_options_chain, get_pcr, get_max_pain

    reg.register(
        name="get_quote",
        description=(
            "Get live market quote(s) for one or more instruments. "
            "Instrument format: 'EXCHANGE:SYMBOL' e.g. ['NSE:RELIANCE', 'NSE:NIFTY 50', 'NSE:INDIA VIX']."
        ),
        parameters={
            "type": "object",
            "properties": {
                "instruments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of instruments like ['NSE:RELIANCE', 'NSE:NIFTY 50']",
                }
            },
            "required": ["instruments"],
        },
        fn=lambda instruments: get_quote(instruments),
    )

    reg.register(
        name="get_market_snapshot",
        description=(
            "Get a full market snapshot: NIFTY 50, BANKNIFTY, India VIX, SENSEX levels, "
            "day change %, and an overall market posture (BULLISH/BEARISH/NEUTRAL/VOLATILE). "
            "Also includes GIFT NIFTY pre-market indicator when available."
        ),
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: get_market_snapshot(),
    )

    from market.gift_nifty import get_gift_nifty

    reg.register(
        name="get_gift_nifty",
        description=(
            "Get GIFT NIFTY (NSE IFSC futures) price — the primary pre-market indicator for NSE. "
            "GIFT NIFTY trades when NSE is closed (evenings, early morning, weekends) and is the "
            "best predictor of gap-up / gap-down opens. Returns LTP, change, and implied gap % "
            "vs NIFTY spot when nifty_spot is provided."
        ),
        parameters={
            "type": "object",
            "properties": {
                "nifty_spot": {
                    "type": "number",
                    "description": "Current NIFTY 50 spot price to compute premium/discount. Optional.",
                },
            },
            "required": [],
        },
        fn=lambda nifty_spot=None: get_gift_nifty(nifty_spot),
    )

    reg.register(
        name="get_vix",
        description="Get current India VIX level. VIX > 20 = danger zone; < 12 = complacent.",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: {"vix": get_vix()},
    )

    reg.register(
        name="get_sector_snapshot",
        description="Get performance of all major NSE sector indices (IT, Pharma, Auto, FMCG, etc.).",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: get_sector_snapshot(),
    )

    # ── Daily Reference Levels & CPR ───────────────────────────
    def _get_daily_levels_tool(symbol: str) -> dict[str, Any]:
        """Fetch daily institutional reference levels: CPR, Camarilla, Classical Pivots, Previous Day H/L/C."""
        from engine.daily_levels import get_daily_levels

        dl = get_daily_levels(symbol)
        if not dl:
            return {"symbol": symbol, "status": "UNAVAILABLE", "error": "Daily levels unavailable"}
        return {
            "symbol": dl.canonical_symbol,
            "session_date": dl.session_date,
            "spot": dl.spot,
            "pdh": dl.pdh,
            "pdl": dl.pdl,
            "pdc": dl.pdc,
            "pdo": dl.pdo,
            "atr_14": dl.atr_14,
            "cpr": dl.cpr,
            "camarilla": dl.camarilla,
            "classic_pivots": dl.classic_pivots,
            "weekly": dl.weekly,
            "pre_open": dl.pre_open,
            "blueprint": dl.blueprint,
        }

    reg.register(
        name="get_daily_reference_levels",
        description=(
            "Get pre-computed daily institutional reference levels including Central Pivot Range (CPR: Pivot, BC, TC, width %, regime), "
            "Camarilla Pivots (H3, H4, H5, L3, L4, L5), Classical Pivots, Previous Day High/Low/Close, and actionable execution blueprint for any Indian stock or index."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "NSE/BSE symbol or index name (e.g. 'NIFTY', 'BANKNIFTY', 'RELIANCE', 'TCS').",
                }
            },
            "required": ["symbol"],
        },
        fn=_get_daily_levels_tool,
        is_read_only=True,
    )

    reg.register(
        name="get_options_chain",
        description=(
            "Get the full options chain for an underlying index or stock. "
            "Returns all strikes with CE/PE prices, OI, OI change, volume, and IV."
        ),
        parameters={
            "type": "object",
            "properties": {
                "underlying": {
                    "type": "string",
                    "description": "e.g. 'NIFTY', 'BANKNIFTY', 'RELIANCE'",
                },
                "expiry": {
                    "type": "string",
                    "description": "Optional. 'YYYY-MM-DD'. Defaults to nearest expiry.",
                },
            },
            "required": ["underlying"],
        },
        fn=lambda underlying, expiry=None: get_options_chain(underlying, expiry),
    )

    reg.register(
        name="get_pcr",
        description=(
            "Get the Put-Call Ratio (by OI) for an underlying. "
            "PCR > 1.2 = bearish sentiment; PCR < 0.8 = bullish."
        ),
        parameters={
            "type": "object",
            "properties": {
                "underlying": {"type": "string"},
                "expiry": {"type": "string", "description": "Optional expiry date YYYY-MM-DD"},
            },
            "required": ["underlying"],
        },
        fn=lambda underlying, expiry=None: {"pcr": get_pcr(underlying, expiry)},
    )

    reg.register(
        name="get_max_pain",
        description=(
            "Get the max pain strike for an underlying — the strike where option buyers lose the most. "
            "Markets often gravitate towards max pain near expiry."
        ),
        parameters={
            "type": "object",
            "properties": {
                "underlying": {"type": "string"},
                "expiry": {"type": "string"},
            },
            "required": ["underlying"],
        },
        fn=lambda underlying, expiry=None: {"max_pain": get_max_pain(underlying, expiry)},
    )

    # ── Analysis ──────────────────────────────────────────────
    from analysis.technical import analyse as tech_analyse
    from analysis.fundamental import analyse as fund_analyse, score_fundamentals
    from analysis.options import (
        compute_greeks,
        payoff as calc_payoff,
        PayoffLeg,
    )

    reg.register(
        name="technical_analyse",
        description=(
            "Full technical analysis for a stock or index: RSI, MACD, EMA20/50, SMA200, "
            "Bollinger Bands, ATR, volume, support/resistance, pivot points. "
            "Returns a verdict (BULLISH/BEARISH/NEUTRAL) and score -100 to +100."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "NSE symbol e.g. 'RELIANCE'"},
                "exchange": {"type": "string", "default": "NSE"},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, exchange="NSE": tech_analyse(symbol, exchange),
    )

    reg.register(
        name="fundamental_analyse",
        description=(
            "Full fundamental analysis: PE, PB, ROE, ROCE, margins, growth, D/E, FCF, "
            "promoter/FII/DII holding (from NSE quarterly filings), pledge status, "
            "analyst consensus (target price, rating), governance risk, insider transactions, "
            "forward PE, earnings date, sector/industry. Score 0-100 and verdict."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "NSE symbol e.g. 'HDFCBANK'"},
                "fast": {
                    "type": "boolean",
                    "description": "If true, skips statement scraping for sub-second quant evaluation",
                    "default": False,
                },
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, fast=False, **kwargs: fund_analyse(symbol, fast=fast),
    )

    reg.register(
        name="score_fundamentals",
        description=(
            "Structured India fundamentals scorer (#171). Returns a per-metric breakdown "
            "using India-adjusted thresholds: ROE (>15% bull, <8% bear, weight 20%), "
            "Net Profit Margin (>15%/>5%, 15%), Revenue Growth 3Y CAGR (>15%/<5%, 15%), "
            "Debt/Equity (<0.5/>1.5, 15%), Promoter Holding (>50%/<25%, 10%), "
            "Pledged % (<10%/>30%, 10%), Dividend Yield (>2%, 5%), PE (<20/>40, 10%). "
            "Overall score -1.0 to +1.0; signal STRONG / NEUTRAL / WEAK."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "NSE symbol e.g. 'RELIANCE'"},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol: score_fundamentals(symbol),
    )

    reg.register(
        name="signal_ensemble",
        description=(
            "Weighted multi-strategy signal ensemble (#167). Runs 5 strategies on OHLCV data: "
            "Trend (EMA+ADX, 25%), Mean Reversion (RSI+Bollinger, 20%), Momentum (1M/3M/6M, 25%), "
            "Volatility regime (ATR, 15%), Statistical (Hurst exponent, 15%). "
            "Returns BULLISH/NEUTRAL/BEARISH with confidence score and per-strategy breakdown."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "NSE symbol e.g. 'NIFTY'"},
                "days": {
                    "type": "integer",
                    "description": "Lookback window in trading days (default 250)",
                    "default": 250,
                },
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, days=250: _run_signal_ensemble(symbol, days),
    )

    reg.register(
        name="compute_greeks",
        description=(
            "Compute Black-Scholes Greeks (delta, gamma, theta, vega) and implied volatility "
            "for a specific options contract."
        ),
        parameters={
            "type": "object",
            "properties": {
                "spot": {"type": "number", "description": "Current spot price"},
                "strike": {"type": "number"},
                "expiry": {"type": "string", "description": "YYYY-MM-DD"},
                "option_type": {"type": "string", "enum": ["CE", "PE"]},
                "ltp": {"type": "number", "description": "Last traded price of option"},
            },
            "required": ["spot", "strike", "expiry", "option_type", "ltp"],
        },
        fn=lambda spot, strike, expiry, option_type, ltp: compute_greeks(
            spot, strike, expiry, option_type, ltp
        ),
    )

    def _get_iv_rank_payload(symbol: str) -> dict[str, Any]:
        from analysis.options import compute_iv_rank_from_history

        rank = compute_iv_rank_from_history(symbol)
        if rank is None:
            return {
                "iv_rank": None,
                "iv_status": "UNAVAILABLE",
                "reason": "Fewer than 20 authentic constant-30D option-IV sessions persisted for this symbol",
                "method": "IV rank requires >=20 historical constant-30D option IV sessions",
            }
        return {
            "iv_rank": round(float(rank), 2),
            "iv_status": "AVAILABLE",
            "method": "Constant-30D persisted option IV surface",
        }

    reg.register(
        name="get_iv_rank",
        description=(
            "Get historical implied-volatility rank from persisted constant-30D option-IV history (>=20 sessions). "
            "Underlying realized volatility is a separate measure and is never returned as IV rank."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
            },
            "required": ["symbol"],
        },
        fn=_get_iv_rank_payload,
    )

    def _compute_rv_rank_payload(symbol: str) -> dict[str, Any]:
        from analysis.options import compute_realized_volatility_rank_from_history

        return {
            "realized_volatility_rank": compute_realized_volatility_rank_from_history(symbol),
            "status": "AVAILABLE_WITH_REALIZED_VOLATILITY_ONLY",
            "method": "30-day rolling annualized historical volatility rank",
        }

    reg.register(
        name="get_realized_volatility_rank",
        description=(
            "Get a 30-day underlying realized-volatility rank from historical prices. "
            "This is not implied volatility and must not be used as an IV rank, IV-crush, "
            "or option-premium valuation signal."
        ),
        parameters={
            "type": "object",
            "properties": {"symbol": {"type": "string"}},
            "required": ["symbol"],
        },
        fn=_compute_rv_rank_payload,
    )

    reg.register(
        name="payoff_calculate",
        description=(
            "Calculate P&L payoff at expiry for a multi-leg options strategy. "
            "Returns max profit, max loss, breakeven points, and full payoff table. "
            "Use this for spreads, condors, straddles etc."
        ),
        parameters={
            "type": "object",
            "properties": {
                "legs": {
                    "type": "array",
                    "description": "List of strategy legs",
                    "items": {
                        "type": "object",
                        "properties": {
                            "option_type": {"type": "string", "enum": ["CE", "PE", "STOCK"]},
                            "transaction": {"type": "string", "enum": ["BUY", "SELL"]},
                            "strike": {"type": "number"},
                            "premium": {"type": "number"},
                            "lot_size": {"type": "integer"},
                            "lots": {"type": "integer", "default": 1},
                        },
                        "required": ["option_type", "transaction", "strike", "premium", "lot_size"],
                    },
                },
                "spot_range": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "Optional [min_spot, max_spot] range for payoff calculation",
                },
            },
            "required": ["legs"],
        },
        fn=lambda legs, spot_range=None: calc_payoff(
            [PayoffLeg(**leg) for leg in legs],
            tuple(spot_range) if spot_range else None,
        ),
    )

    # ── Web Search ────────────────────────────────────────────
    from agent.web_search import web_search as _web_search, available_providers

    def _do_web_search(query: str, n: int = 5, provider: str = "") -> dict:
        provider_arg = provider.lower() if provider else None
        results = _web_search(query, n=n, provider=provider_arg)
        return {
            "query": query,
            "provider_used": results[0].source if results else "none",
            "available_providers": available_providers(),
            "results": [
                {
                    "title": r.title,
                    "url": r.url,
                    "snippet": r.snippet,
                    "published_date": r.published_date,
                }
                for r in results
            ],
        }

    reg.register(
        name="web_search",
        description=(
            "Search the web for live market news, company information, macro events, or "
            "anything requiring up-to-date information. "
            "Uses Exa (neural search) when EXA_API_KEY is set, Tavily when TAVILY_API_KEY is set, "
            "or DuckDuckGo as a free fallback. "
            "Good for: overnight news, recent earnings reports, RBI announcements, "
            "analyst upgrades/downgrades, sector developments."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language search query, e.g. 'HDFC Bank Q4 results 2025'",
                },
                "n": {
                    "type": "integer",
                    "default": 5,
                    "description": "Number of results to return (default 5, max 10)",
                },
                "provider": {
                    "type": "string",
                    "enum": ["exa", "tavily", "duckduckgo", "auto"],
                    "default": "auto",
                    "description": "Force a specific provider. Leave blank for auto-selection.",
                },
            },
            "required": ["query"],
        },
        fn=_do_web_search,
    )

    # ── News & Events ─────────────────────────────────────────
    from market.news import get_market_news, get_stock_news
    from market.events import get_upcoming_events
    from market.sentiment import get_fii_dii_data, get_market_breadth, get_sentiment

    reg.register(
        name="get_market_news",
        description="Get top Indian market headlines from ET, MoneyControl, Business Standard RSS feeds.",
        parameters={
            "type": "object",
            "properties": {
                "n": {"type": "integer", "default": 10, "description": "Number of headlines"},
            },
            "required": [],
        },
        fn=lambda n=10: get_market_news(n),
    )

    reg.register(
        name="get_stock_news",
        description="Get recent news articles for a specific stock symbol.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "n": {"type": "integer", "default": 8},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, n=8: get_stock_news(symbol, n),
    )

    reg.register(
        name="get_upcoming_events",
        description=(
            "Get all upcoming market events: F&O expiry dates, earnings calendar, "
            "RBI MPC meetings. Essential context before placing any trade."
        ),
        parameters={
            "type": "object",
            "properties": {
                "days": {"type": "integer", "default": 14},
            },
            "required": [],
        },
        fn=lambda days=14: get_upcoming_events(days),
    )

    reg.register(
        name="get_fii_dii_data",
        description=(
            "Get FII (Foreign Institutional Investor) and DII (Domestic Institutional Investor) "
            "buy/sell activity in INR crore for the last N trading days. "
            "FII net buying = bullish signal; net selling = bearish."
        ),
        parameters={
            "type": "object",
            "properties": {
                "days": {"type": "integer", "default": 5},
            },
            "required": [],
        },
        fn=lambda days=5: get_fii_dii_data(days),
    )

    reg.register(
        name="get_market_breadth",
        description=(
            "Get advance/decline ratio for NSE (NIFTY 500 universe). "
            "A/D > 2 = broad rally; A/D < 0.5 = broad decline."
        ),
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: get_market_breadth(),
    )

    reg.register(
        name="get_sentiment",
        description=(
            "India market sentiment aggregator for a symbol (#172). Combines four signals: "
            "FII/DII net flows (30%), news sentiment (25%), bulk deals (25%), "
            "market breadth (20%). Returns BULLISH/NEUTRAL/BEARISH with breakdown."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "NSE symbol e.g. 'INFY'"},
                "exchange": {"type": "string", "default": "NSE"},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, exchange="NSE": get_sentiment(symbol, exchange),
    )

    # ── Alerts ─────────────────────────────────────────────────
    from engine.alerts import alert_manager

    reg.register(
        name="set_price_alert",
        description=(
            "Set a price alert for a stock or index. "
            "E.g. alert when NIFTY crosses 22500, or when RELIANCE goes above 2800."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "NSE symbol e.g. 'RELIANCE'"},
                "condition": {"type": "string", "enum": ["ABOVE", "BELOW", "CROSSES"]},
                "threshold": {"type": "number", "description": "Price level"},
                "exchange": {"type": "string", "default": "NSE"},
            },
            "required": ["symbol", "condition", "threshold"],
        },
        fn=lambda symbol, condition, threshold, exchange="NSE": {
            "status": "created",
            "alert": alert_manager.add_price_alert(
                symbol, condition, threshold, exchange
            ).describe(),
        },
    )

    reg.register(
        name="set_technical_alert",
        description=(
            "Set a technical indicator alert. "
            "E.g. alert when RELIANCE RSI goes above 70, or INFY RSI below 30."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "indicator": {"type": "string", "enum": ["RSI", "MACD", "ADX", "ATR"]},
                "condition": {"type": "string", "enum": ["ABOVE", "BELOW"]},
                "threshold": {"type": "number"},
                "exchange": {"type": "string", "default": "NSE"},
            },
            "required": ["symbol", "indicator", "condition", "threshold"],
        },
        fn=lambda symbol, indicator, condition, threshold, exchange="NSE": {
            "status": "created",
            "alert": alert_manager.add_technical_alert(
                symbol, indicator, condition, threshold, exchange
            ).describe(),
        },
    )

    reg.register(
        name="list_alerts",
        description="List all active price and technical alerts.",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: {"alerts": alert_manager.list_alerts()},
    )

    reg.register(
        name="remove_alert",
        description="Remove an alert by its ID.",
        parameters={
            "type": "object",
            "properties": {
                "alert_id": {"type": "string", "description": "Alert ID to remove"},
            },
            "required": ["alert_id"],
        },
        fn=lambda alert_id: {
            "removed": alert_manager.remove_alert(alert_id),
        },
    )

    reg.register(
        name="set_conditional_alert",
        description=(
            "Set a conditional alert with AND logic — triggers only when ALL conditions are met. "
            "E.g. 'Alert when RELIANCE price > 2800 AND RSI > 60'. "
            "Each condition is either PRICE (above/below a price) or TECHNICAL (indicator above/below)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "NSE symbol"},
                "conditions": {
                    "type": "array",
                    "description": "List of conditions (all must be true)",
                    "items": {
                        "type": "object",
                        "properties": {
                            "condition_type": {"type": "string", "enum": ["PRICE", "TECHNICAL"]},
                            "condition": {"type": "string", "enum": ["ABOVE", "BELOW"]},
                            "threshold": {"type": "number"},
                            "indicator": {
                                "type": "string",
                                "description": "For TECHNICAL: RSI, MACD, ADX, ATR",
                            },
                        },
                        "required": ["condition_type", "condition", "threshold"],
                    },
                },
            },
            "required": ["symbol", "conditions"],
        },
        fn=lambda symbol, conditions: {
            "status": "created",
            "alert": alert_manager.add_conditional_alert(symbol, conditions).describe(),
        },
    )
