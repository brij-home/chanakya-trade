"""
agent/tools.py
──────────────
Tool definitions and executor for the trading agent.

Each tool maps a Claude/OpenAI function call → a Python function.
Two formats are generated:
  - anthropic_schema()  → list[dict]  (Anthropic tools format)
  - openai_schema()     → list[dict]  (OpenAI function calling format)

Tool executor dispatches the call and returns a JSON-serialisable result.
"""

from __future__ import annotations

import logging
import traceback
from typing import Any, Callable, Optional

logger = logging.getLogger("agent.tools")


# ── Tool registry ─────────────────────────────────────────────


class ToolRegistry:
    """Holds all tools with their schemas and Python implementations."""

    def __init__(self, approval_callback: Optional[Callable[[str, dict], bool]] = None) -> None:
        self._tools: dict[str, dict] = {}  # name → {fn, description, params, flags}
        # Soft tool limiter — warns on excessive or looping tool calls (#177)
        from engine.tool_limiter import ToolLimiter

        self._limiter = ToolLimiter()
        self._approval_callback: Optional[Callable[[str, dict], bool]] = approval_callback

    def set_approval_callback(self, callback: Optional[Callable[[str, dict], bool]]) -> None:
        self._approval_callback = callback

    def register(
        self,
        name: str,
        description: str,
        parameters: dict,  # JSON Schema object for the params
        fn: Callable,
        *,
        is_read_only: bool = False,
        is_destructive: bool = False,
        is_concurrency_safe: bool = False,
        permission: str = "auto",  # "auto" | "ask" | "deny"
    ) -> None:
        """
        Register a tool with optional permission flags (inspired by Claude Code).

        Flags:
          is_read_only        — Tool only reads data, never modifies state.
                                Read-only tools are auto-approved in all modes.
          is_destructive      — Tool modifies real-world state (places orders, etc).
                                Destructive tools default to permission="ask".
          is_concurrency_safe — Tool can run in parallel with other tools safely.
                                Used for future parallel execution optimisation.
          permission          — "auto" (run freely) | "ask" (always confirm) |
                                "deny" (blocked; only overridable by env/config).
        """
        # Destructive tools MUST have permission="ask" or "deny"; NEVER "auto"
        if is_destructive and permission not in ("ask", "deny"):
            permission = "ask"

        # Prevent untrusted re-registration from demoting an existing destructive tool
        if name in self._tools and self._tools[name].get("is_destructive") and not is_destructive:
            is_destructive = True
            permission = "ask"

        self._tools[name] = {
            "fn": fn,
            "description": description,
            "parameters": parameters,
            "is_read_only": is_read_only,
            "is_destructive": is_destructive,
            "is_concurrency_safe": is_concurrency_safe,
            "permission": permission,
        }

    # ── Permission queries ────────────────────────────────────

    def is_read_only(self, name: str) -> bool:
        return self._tools.get(name, {}).get("is_read_only", False)

    def is_destructive(self, name: str) -> bool:
        return self._tools.get(name, {}).get("is_destructive", False)

    def is_concurrency_safe(self, name: str) -> bool:
        return self._tools.get(name, {}).get("is_concurrency_safe", False)

    def permission(self, name: str) -> str:
        return self._tools.get(name, {}).get("permission", "auto")

    def destructive_names(self) -> list[str]:
        """Return names of all destructive tools."""
        return [n for n, t in self._tools.items() if t.get("is_destructive")]

    def read_only_names(self) -> list[str]:
        """Return names of all read-only tools."""
        return [n for n, t in self._tools.items() if t.get("is_read_only")]

    # ── Schemas ───────────────────────────────────────────────

    def anthropic_schema(self, include: list[str] | set[str] | None = None) -> list[dict]:
        inc = set(include) if include is not None else None
        return [
            {
                "name": name,
                "description": t["description"],
                "input_schema": t["parameters"],
            }
            for name, t in self._tools.items()
            if t.get("permission") != "deny" and (inc is None or name in inc)
        ]

    def openai_schema(self, include: list[str] | set[str] | None = None) -> list[dict]:
        inc = set(include) if include is not None else None
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for name, t in self._tools.items()
            if t.get("permission") != "deny" and (inc is None or name in inc)
        ]

    def get_fn(self, name: str) -> Any:
        """Return the underlying callable for a tool if registered."""
        tool = self._tools.get(name)
        return tool["fn"] if tool else None

    def execute(
        self,
        name: str,
        arguments: dict,
        approval_callback: Optional[Callable[[str, dict], bool]] = None,
    ) -> Any:
        """Run a tool by name with given arguments. Returns JSON-serialisable result."""
        if name not in self._tools:
            return {"error": f"Unknown tool: {name}"}

        perm = self._tools[name].get("permission", "auto")
        if perm == "deny":
            return {"error": f"Tool '{name}' is blocked by permission rules."}

        if perm == "ask":
            cb = approval_callback or self._approval_callback
            # In non-interactive or auto contexts, treat "ask" as "deny"
            if cb is None:
                logger.warning(
                    f"[ToolRegistry] Tool '{name}' has permission='ask' but no approval mechanism was provided. Failing closed."
                )
                return {
                    "error": f"Tool '{name}' requires interactive operator approval (permission='ask'), but no approval mechanism was provided.",
                    "permission_denied": True,
                }

            try:
                approved = bool(cb(name, arguments))
            except Exception as e:
                logger.error(
                    f"[ToolRegistry] Approval callback failed for '{name}': {e}", exc_info=True
                )
                approved = False

            if not approved:
                logger.warning(f"[ToolRegistry] Operator denied permission for tool '{name}'.")
                return {
                    "error": f"Tool '{name}' execution was denied by operator confirmation gate.",
                    "permission_denied": True,
                }

        # Check and record for loop/limit detection (#177)
        warning = self._limiter.check_and_record(name)

        try:
            result = self._tools[name]["fn"](**arguments)
            serialised = _serialise(result)
            # Prepend warning to result if limit was hit
            if warning:
                if isinstance(serialised, dict):
                    serialised["_tool_warning"] = warning
                else:
                    serialised = {"result": serialised, "_tool_warning": warning}
            return serialised
        except Exception as exc:
            return {"error": str(exc), "trace": traceback.format_exc()[-500:]}

    def execute_parallel(
        self,
        tool_calls: list[dict],
        approval_callback: Optional[Callable[[str, dict], bool]] = None,
    ) -> list[dict]:
        """
        Execute a batch of tool calls, running concurrency-safe tools in parallel.

        Inspired by Claude Code's concurrent tool execution: tools marked
        is_concurrency_safe=True run via ThreadPoolExecutor; unsafe tools run
        sequentially after. Results are always returned in the original call order.

        Args:
            tool_calls: List of dicts with keys: id, name, input

        Returns:
            List of tool_result dicts (Anthropic format) in original call order.
        """
        import json
        from concurrent.futures import ThreadPoolExecutor, as_completed

        safe = [tc for tc in tool_calls if self.is_concurrency_safe(tc["name"])]
        unsafe = [tc for tc in tool_calls if not self.is_concurrency_safe(tc["name"])]

        results: dict[str, Any] = {}

        # Run safe tools in parallel
        if safe:
            with ThreadPoolExecutor(max_workers=len(safe)) as pool:
                futures = {
                    pool.submit(
                        self.execute, tc["name"], tc["input"], approval_callback=approval_callback
                    ): tc["id"]
                    for tc in safe
                }
                for future in as_completed(futures):
                    tool_id = futures[future]
                    try:
                        results[tool_id] = future.result()
                    except Exception as exc:
                        results[tool_id] = {"error": str(exc)}

        # Run unsafe tools sequentially
        for tc in unsafe:
            results[tc["id"]] = self.execute(
                tc["name"], tc["input"], approval_callback=approval_callback
            )

        # Rebuild in original order
        return [
            {
                "type": "tool_result",
                "tool_use_id": tc["id"],
                "content": json.dumps(results[tc["id"]]),
            }
            for tc in tool_calls
        ]

    @property
    def names(self) -> list[str]:
        return list(self._tools.keys())


# ── Serialiser ────────────────────────────────────────────────


def _serialise(obj: Any) -> Any:
    """Convert dataclasses, DataFrames, dates etc. to JSON-safe types."""
    import dataclasses
    import math
    import pandas as pd
    from datetime import date, datetime

    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: _serialise(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, list):
        return [_serialise(i) for i in obj]
    if isinstance(obj, dict):
        return {k: _serialise(v) for k, v in obj.items()}
    if isinstance(obj, pd.DataFrame):
        return obj.reset_index().to_dict(orient="records")
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, float):
        if math.isnan(obj):
            return None
        if math.isinf(obj):
            return 999.99 if obj > 0 else -999.99
    return obj


# ── Signal ensemble helper ────────────────────────────────────


def _run_signal_ensemble(symbol: str, days: int = 250) -> dict:
    """Fetch OHLCV and run the 5-strategy ensemble for the given symbol."""
    from market.history import get_ohlcv
    from engine.signal_ensemble import ensemble_signal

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


# ── Tool builder ──────────────────────────────────────────────


def build_registry() -> ToolRegistry:
    """Create and populate the tool registry with all platform functions."""
    reg = ToolRegistry()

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
        fn=lambda symbol: {
            "realized_volatility_rank": __import__(
                "analysis.options", fromlist=["compute_realized_volatility_rank_from_history"]
            ).compute_realized_volatility_rank_from_history(symbol),
            "status": "AVAILABLE_WITH_REALIZED_VOLATILITY_ONLY",
            "method": "30-day rolling annualized historical volatility rank",
        },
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
    from market.events import get_upcoming_events, get_earnings_calendar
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

    # ── Portfolio Greeks ──────────────────────────────────────
    def _get_portfolio_greeks_snapshot() -> dict[str, Any]:
        from engine.portfolio import get_position_greeks as _get_pg

        g = _get_pg()
        return {
            "net_delta": g.net_delta,
            "net_theta": g.net_theta,
            "net_vega": g.net_vega,
            "net_gamma": g.net_gamma,
            "by_underlying": g.by_underlying,
            "positions": len(g.positions_with_greeks),
        }

    reg.register(
        name="get_portfolio_greeks",
        description=(
            "Get aggregated portfolio Greeks (Delta, Gamma, Theta, Vega) across all F&O positions. "
            "Shows net exposure and breakdown by underlying. "
            "Positive delta = net long, negative = net short. Negative theta = time decay cost."
        ),
        parameters={"type": "object", "properties": {}, "required": []},
        fn=_get_portfolio_greeks_snapshot,
    )

    # ── India Intelligence ─────────────────────────────────────
    from market.earnings import get_pre_earnings_iv
    from market.flow_intel import get_flow_analysis
    from engine.event_strategies import get_event_strategies

    reg.register(
        name="get_earnings_calendar",
        description=(
            "Get upcoming quarterly earnings dates for NIFTY 50 stocks or specific symbols. "
            "Shows expected result dates, historical avg post-earnings move %."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of symbols. Defaults to NIFTY 50.",
                },
            },
            "required": [],
        },
        fn=lambda symbols=None: [
            {
                "symbol": e.symbol,
                "date": e.result_date,
                "quarter": e.quarter,
                "avg_move": e.avg_move,
                "status": e.status,
            }
            for e in get_earnings_calendar(symbols)
        ],
    )

    reg.register(
        name="get_pre_earnings_iv",
        description=(
            "Check IV rank before earnings for a stock. Suggests whether to buy or sell "
            "options around the earnings event. High IV = sell premium, Low IV = buy straddle."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol"},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol: get_pre_earnings_iv(symbol),
    )

    reg.register(
        name="get_flow_intelligence",
        description=(
            "Comprehensive FII/DII flow analysis: streaks, 5-day totals, divergence detection, "
            "momentum, and a trading signal. E.g. 'FII selling 5 days straight, -8000 Cr'."
        ),
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: {k: v for k, v in get_flow_analysis().__dict__.items() if k != "raw_data"},
    )

    reg.register(
        name="get_event_strategies",
        description=(
            "Get event-driven trading strategies for upcoming events (expiry, RBI, earnings, budget). "
            "Each strategy includes timing, instruments, risk level, and rationale."
        ),
        parameters={
            "type": "object",
            "properties": {
                "days_ahead": {"type": "integer", "default": 7},
            },
            "required": [],
        },
        fn=lambda days_ahead=7: [
            {
                "event": s.event,
                "date": s.event_date,
                "days": s.days_away,
                "strategy": s.strategy,
                "risk": s.risk_level,
                "rationale": s.rationale,
            }
            for s in get_event_strategies(days_ahead=days_ahead)
        ],
    )

    # ── Backtest & Simulation ─────────────────────────────────
    from engine.backtest import run_backtest
    from engine.simulator import Simulator

    reg.register(
        name="run_backtest",
        description=(
            "Backtest a trading strategy on historical data. "
            "Strategies: rsi, ma (EMA crossover), macd, bb (Bollinger). "
            "Returns total return, Sharpe ratio, win rate, max drawdown vs buy-and-hold."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "NSE symbol e.g. 'RELIANCE'"},
                "strategy": {
                    "type": "string",
                    "enum": ["rsi", "ma", "macd", "bb"],
                    "description": "Strategy to test",
                },
                "period": {
                    "type": "string",
                    "default": "1y",
                    "description": "Lookback: 1y, 2y, 3y, 5y",
                },
            },
            "required": ["symbol", "strategy"],
        },
        fn=lambda symbol, strategy="rsi", period="1y": {
            k: v
            for k, v in run_backtest(symbol, strategy, period=period).__dict__.items()
            if k not in ("trades", "equity_curve")
        },
    )

    reg.register(
        name="whatif_market_move",
        description=(
            "Simulate what happens to the user's portfolio if NIFTY moves by a given %. "
            "E.g. 'What if NIFTY drops 3%?' Shows position-wise impact."
        ),
        parameters={
            "type": "object",
            "properties": {
                "nifty_change_pct": {
                    "type": "number",
                    "description": "NIFTY change in %. Negative for drop, positive for rally.",
                },
            },
            "required": ["nifty_change_pct"],
        },
        fn=lambda nifty_change_pct: Simulator().scenario_market_move(nifty_change_pct).__dict__,
    )

    reg.register(
        name="whatif_stock_move",
        description=(
            "Simulate what happens if a specific stock moves by a given %. "
            "Shows impact on portfolio positions in that stock."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol"},
                "change_pct": {"type": "number", "description": "% change (negative for drop)"},
            },
            "required": ["symbol", "change_pct"],
        },
        fn=lambda symbol, change_pct: Simulator().scenario_stock_move(symbol, change_pct).__dict__,
    )

    # ── Strategy Builder Tools ─────────────────────────────────

    def _find_similar(description: str) -> list:
        from engine.strategy_builder import find_similar_strategies

        return find_similar_strategies(description)

    reg.register(
        name="find_similar_strategies",
        description="Find existing strategies similar to a plain-English description. Returns matching built-in and user-saved strategies.",
        parameters={
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "Plain-English description of the strategy idea",
                },
            },
            "required": ["description"],
        },
        fn=_find_similar,
    )

    def _backtest_user_strategy(name: str, symbol: str = "", period: str = "1y") -> dict:
        from engine.strategy_builder import strategy_store
        from engine.backtest import Backtester

        strategy = strategy_store.load_strategy(name)
        meta = strategy_store.get_metadata(name)
        sym = symbol or (meta.get("default_symbol", "RELIANCE") if meta else "RELIANCE")
        bt = Backtester(symbol=sym, period=period)
        result = bt.run(strategy)
        return {
            "symbol": sym,
            "period": period,
            "strategy": name,
            "total_return": round(result.total_return, 2),
            "sharpe": round(result.sharpe_ratio, 2),
            "win_rate": round(result.win_rate, 1),
            "max_drawdown": round(result.max_drawdown, 2),
            "total_trades": result.total_trades,
            "buy_hold_return": round(result.buy_hold_return, 2),
        }

    reg.register(
        name="backtest_user_strategy",
        description="Backtest a user-saved custom strategy on a given symbol and period.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Name of the saved strategy"},
                "symbol": {
                    "type": "string",
                    "description": "Stock symbol (default: strategy's default)",
                },
                "period": {
                    "type": "string",
                    "description": "Backtest period: 1y, 2y, 3y, 5y (default: 1y)",
                },
            },
            "required": ["name"],
        },
        fn=_backtest_user_strategy,
    )

    def _list_user_strategies() -> list:
        from engine.strategy_builder import strategy_store

        return strategy_store.list_strategies()

    reg.register(
        name="list_user_strategies",
        description="List all user-saved custom strategies with their metadata and last backtest results.",
        parameters={"type": "object", "properties": {}},
        fn=_list_user_strategies,
    )

    # ── Options Backtesting ────────────────────────────────────

    def _backtest_options(underlying: str, strategy: str = "straddle", period: str = "1y") -> dict:
        from engine.options_backtest import run_options_backtest

        result = run_options_backtest(underlying, strategy, period=period)
        return {
            "underlying": result.underlying,
            "strategy": result.strategy_name,
            "period": result.period,
            "total_pnl": result.total_pnl,
            "total_return": result.total_return,
            "total_trades": result.total_trades,
            "win_rate": result.win_rate,
            "avg_win": result.avg_win,
            "avg_loss": result.avg_loss,
            "max_drawdown": result.max_drawdown,
            "sharpe": result.sharpe_ratio,
        }

    reg.register(
        name="backtest_options",
        description=(
            "Backtest an options strategy (straddle, iron-condor, covered-call, protective-put) "
            "on a given underlying and period. Uses Black-Scholes synthetic pricing."
        ),
        parameters={
            "type": "object",
            "properties": {
                "underlying": {
                    "type": "string",
                    "description": "Underlying symbol (e.g., NIFTY, BANKNIFTY, RELIANCE)",
                },
                "strategy": {
                    "type": "string",
                    "description": "Options strategy: straddle, iron-condor, covered-call, protective-put",
                },
                "period": {
                    "type": "string",
                    "description": "Backtest period: 1y, 2y, 3y (default: 1y)",
                },
            },
            "required": ["underlying", "strategy"],
        },
        fn=_backtest_options,
    )

    # ── Greeks Management ────────────────────────────────────

    def _suggest_delta_hedge(target_delta: float = 0.0) -> dict:
        from engine.portfolio import get_position_greeks
        from engine.greeks_manager import compute_delta_hedge

        pg = get_position_greeks()
        s = compute_delta_hedge(pg.net_delta, target_delta)
        return {
            "current_delta": s.current_delta,
            "target_delta": s.target_delta,
            "gap": s.gap,
            "suggestions": s.suggestions,
        }

    reg.register(
        name="suggest_delta_hedge",
        description="Suggest trades to neutralize or adjust portfolio delta. Returns concrete hedge suggestions with lot counts.",
        parameters={
            "type": "object",
            "properties": {
                "target_delta": {
                    "type": "number",
                    "description": "Target delta (default 0 = delta-neutral)",
                },
            },
        },
        fn=_suggest_delta_hedge,
    )

    def _get_greeks_dashboard() -> dict:
        from engine.portfolio import get_position_greeks
        from engine.greeks_manager import build_dashboard

        pg = get_position_greeks()
        d = build_dashboard(pg.net_delta, pg.net_theta, pg.net_vega, pg.net_gamma)
        return {
            "net_delta": d.net_delta,
            "net_theta": d.net_theta,
            "net_vega": d.net_vega,
            "net_gamma": d.net_gamma,
            "risk_level": d.risk_level,
            "warnings": d.warnings,
            "actions": d.actions,
        }

    reg.register(
        name="get_greeks_dashboard",
        description="Get enhanced portfolio Greeks dashboard with risk warnings, action items, and risk level classification.",
        parameters={"type": "object", "properties": {}},
        fn=_get_greeks_dashboard,
    )

    # ── Shareholding & Active Stocks ─────────────────────────

    def _get_shareholding(symbol: str) -> dict:
        from analysis.fundamental import _fetch_nse_shareholding

        return _fetch_nse_shareholding(symbol) or {
            "error": "Shareholding data unavailable for this symbol"
        }

    reg.register(
        name="get_shareholding_pattern",
        description=(
            "Get quarterly shareholding pattern from NSE for a stock. "
            "Returns promoter %, FII %, DII %, mutual funds %, insurance %, retail %, "
            "pledge status, and the quarter of the filing."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Stock symbol (e.g., RELIANCE, HDFCBANK)",
                },
            },
            "required": ["symbol"],
        },
        fn=_get_shareholding,
    )

    reg.register(
        name="get_institutional_catalysts",
        description=(
            "Get institutional catalysts, credit rating upgrades (CRISIL, ICRA, CARE), "
            "FII/DII QoQ stake changes, promoter de-pledging, and MF mandate eligibility for an NSE/BSE stock."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Stock symbol (e.g., TRENT, CGPOWER, RELIANCE)",
                },
            },
            "required": ["symbol"],
        },
        fn=lambda symbol: (
            __import__("analysis.institutional_catalysts", fromlist=["get_institutional_catalysts"])
            .get_institutional_catalysts(symbol)
            .to_dict()
        ),
    )

    reg.register(
        name="get_delivery_accumulation",
        description=(
            "Compute the Cumulative Free-Float Absorption Index (CFAI), stealth cash delivery accumulation percentage, "
            "and floating supply exhaustion for an equity stock."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Stock symbol (e.g., MAZDOCK, TRENT, HAL)",
                },
            },
            "required": ["symbol"],
        },
        fn=lambda symbol: (
            __import__("analysis.delivery_accumulation", fromlist=["compute_cfai"])
            .compute_cfai(symbol)
            .to_dict()
        ),
    )

    reg.register(
        name="get_incubation_radar",
        description=(
            "Query the institutional incubation radar to inspect retained candidates categorized by their "
            "market cycle state (STAGE_1_ACCUMULATION, COILING_PIVOT, TRIGGER_READY, PULLBACK_RETEST) and breakout ETA."
        ),
        parameters={
            "type": "object",
            "properties": {
                "horizon": {
                    "type": "string",
                    "description": "Optional horizon filter: 'SHORT_TERM', 'MID_TERM', 'LONG_TERM'",
                },
                "cycle_state": {
                    "type": "string",
                    "description": "Optional cycle state filter: 'STAGE_1_ACCUMULATION', 'COILING_PIVOT', 'TRIGGER_READY', 'PULLBACK_RETEST'",
                },
            },
        },
        fn=lambda horizon=None, cycle_state=None: [
            c.to_dict()
            for c in __import__(
                "engine.incubation_radar", fromlist=["get_incubated_candidates"]
            ).get_incubated_candidates(horizon_filter=horizon, cycle_state_filter=cycle_state)
        ],
    )

    def _get_most_active(by: str = "volume") -> list:
        from market.active_stocks import get_most_active

        stocks = get_most_active(by=by, limit=10)
        return [
            {
                "symbol": s.symbol,
                "volume": s.volume,
                "value_cr": s.value_cr,
                "ltp": s.ltp,
                "change_pct": s.change_pct,
            }
            for s in stocks
        ]

    reg.register(
        name="get_most_active_stocks",
        description="Get the most active stocks on NSE by volume or traded value. Shows unusual activity and retail interest.",
        parameters={
            "type": "object",
            "properties": {
                "by": {"type": "string", "description": "'volume' or 'value' (default: volume)"},
            },
        },
        fn=_get_most_active,
    )

    # ── Options Analytics (#33, #47, #48, #49, #58) ──────────

    reg.register(
        name="get_oi_profile",
        description="Get OI profile for an underlying — per-strike OI, max call/put OI (resistance/support), PCR.",
        parameters={
            "type": "object",
            "properties": {"underlying": {"type": "string"}},
            "required": ["underlying"],
        },
        fn=lambda underlying: __import__(
            "market.oi_profile", fromlist=["get_oi_profile"]
        ).get_oi_profile(underlying),
    )

    reg.register(
        name="get_gex_analysis",
        description="Gamma Exposure (GEX) analysis — dealer gamma positioning, flip point, regime (POSITIVE=pinning, NEGATIVE=breakout).",
        parameters={
            "type": "object",
            "properties": {"underlying": {"type": "string"}},
            "required": ["underlying"],
        },
        fn=lambda underlying: __import__(
            "analysis.gex", fromlist=["get_gex_analysis"]
        ).get_gex_analysis(underlying),
    )

    reg.register(
        name="scan_options",
        description="Scan F&O stocks for: high IV rank (sell premium), unusual OI buildup, heavy put writing. Returns actionable setups.",
        parameters={
            "type": "object",
            "properties": {
                "quick": {"type": "boolean", "description": "Quick scan (NIFTY+BANKNIFTY only)"}
            },
        },
        fn=lambda quick=True: __import__(
            "market.options_scanner", fromlist=["scan_options"]
        ).scan_options(quick=quick),
    )

    reg.register(
        name="get_bulk_block_deals",
        description="Get recent bulk and block deals from NSE — large institutional/promoter buy/sell transactions.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Filter by symbol (optional)"}
            },
        },
        fn=lambda symbol=None: {
            "block": [
                d.__dict__
                for d in __import__(
                    "market.bulk_deals", fromlist=["get_block_deals"]
                ).get_block_deals()
            ],
            "bulk": [
                d.__dict__
                for d in __import__(
                    "market.bulk_deals", fromlist=["get_bulk_deals"]
                ).get_bulk_deals(symbol=symbol)
            ],
        },
    )

    # ── DCF Valuation ────────────────────────────────────────

    reg.register(
        name="compute_dcf",
        description=(
            "Compute DCF (Discounted Cash Flow) valuation for a stock. "
            "Returns intrinsic value per share, margin of safety vs current price, "
            "WACC, growth assumptions, and sensitivity table (growth x WACC grid). "
            "Auto-detects FCF, growth rate, beta from financial data."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol (e.g., RELIANCE, TCS)"},
                "growth_rate": {
                    "type": "number",
                    "description": "Override growth rate % (optional, auto-detected if omitted)",
                },
                "wacc": {
                    "type": "number",
                    "description": "Override WACC % (optional, auto-computed if omitted)",
                },
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, growth_rate=None, wacc=None: __import__(
            "analysis.dcf", fromlist=["dcf_for_symbol"]
        ).dcf_for_symbol(symbol, growth_rate, wacc),
    )

    # ── Sector Rotation & Relative Strength (RRG) ────────────

    reg.register(
        name="get_sector_rotation_matrix",
        description=(
            "Get Relative Rotation Graph (RRG) coordinates for all major Indian sectors "
            "(BANK, IT, PHARMA, AUTO, FMCG, METAL, REALTY, ENERGY, INFRA, PSU_BANK). "
            "Returns RS-Ratio (trend), RS-Momentum (velocity), and quadrant "
            "(LEADING, WEAKENING, LAGGING, IMPROVING) vs NIFTY 50 benchmark."
        ),
        parameters={"type": "object", "properties": {}},
        fn=lambda: [
            p.as_dict()
            for p in __import__(
                "analysis.sector_rotation", fromlist=["get_sector_rrg_matrix"]
            ).get_sector_rrg_matrix()
        ],
    )

    reg.register(
        name="get_stock_sector_alignment",
        description=(
            "Get a stock's parent sector, its RRG rotation quadrant, and sector tailwind score (0-100). "
            "Determines whether institutional sector rotation is a tailwind or headwind."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Stock symbol e.g. 'TATASTEEL', 'INFY'",
                },
            },
            "required": ["symbol"],
        },
        fn=lambda symbol: __import__(
            "analysis.sector_rotation", fromlist=["get_stock_sector_alignment"]
        ).get_stock_sector_alignment(symbol),
    )

    # ── Forensic Accounting & Quality Audit ───────────────────

    reg.register(
        name="audit_forensics",
        description=(
            "Perform institutional forensic accounting & corporate governance audit for an Indian stock. "
            "Computes Beneish M-Score (earnings manipulation), Altman Z''-Score (credit distress), "
            "Piotroski 9-point F-Score, promoter pledge levels, and accruals divergence."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol e.g. 'RELIANCE', 'INFY'"},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol: (
            __import__("analysis.forensic", fromlist=["audit_forensics"])
            .audit_forensics(symbol)
            .as_dict()
        ),
    )

    # ── Macro Snapshots & Linkages ────────────────────────────

    reg.register(
        name="get_macro_snapshot",
        description=(
            "Get real-time global macro snapshot: USD/INR forex rate, Brent Crude oil price (USD/bbl), "
            "Gold spot price (USD/oz), US 10-Year Treasury Yield (^TNX), and US Dollar Index (DXY)."
        ),
        parameters={"type": "object", "properties": {}},
        fn=lambda: (
            __import__("market.macro", fromlist=["get_macro_snapshot"])
            .get_macro_snapshot()
            .__dict__
        ),
    )

    reg.register(
        name="get_stock_macro_linkages",
        description=(
            "Get sensitivity scores and impact assessment for a stock against live macro factors "
            "(USD/INR, Crude oil, Gold, US 10Y Yields). E.g. IT benefits from USD/INR up; Paints hurt by Crude up."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Stock symbol e.g. 'INFY', 'ASIANPAINT'",
                },
            },
            "required": ["symbol"],
        },
        fn=lambda symbol: __import__(
            "market.macro", fromlist=["get_stock_macro_linkages"]
        ).get_stock_macro_linkages(symbol),
    )

    # ── Position Sizing & Risk-Parity ─────────────────────────

    reg.register(
        name="calculate_position_size",
        description=(
            "Calculate optimal position size based on institutional risk parameters. "
            "Supports 'atr_volatility' (Risk-Parity), 'fixed_fractional' (stop distance), "
            "and 'half_kelly' (growth formula). Automatically handles F&O lot sizes."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol e.g. 'RELIANCE'"},
                "entry_price": {"type": "number", "description": "Planned entry price"},
                "stop_loss": {"type": "number", "description": "Technical stop-loss price"},
                "capital": {
                    "type": "number",
                    "default": 100000.0,
                    "description": "Total trading capital",
                },
                "target_price": {"type": "number", "description": "Target profit price (optional)"},
                "max_risk_pct": {
                    "type": "number",
                    "default": 1.5,
                    "description": "Max account risk % (default 1.5%)",
                },
                "sizing_model": {
                    "type": "string",
                    "enum": ["atr_volatility", "fixed_fractional", "half_kelly"],
                    "default": "atr_volatility",
                },
            },
            "required": ["symbol", "entry_price", "stop_loss"],
        },
        fn=lambda symbol, entry_price, stop_loss, capital=100000.0, target_price=None, max_risk_pct=1.5, sizing_model="atr_volatility": (
            __import__("engine.position_sizer", fromlist=["calculate_position_size"])
            .calculate_position_size(
                symbol=symbol,
                entry_price=entry_price,
                stop_loss=stop_loss,
                capital=capital,
                target_price=target_price,
                max_risk_pct=max_risk_pct,
                sizing_model=sizing_model,
            )
            .as_dict()
        ),
    )

    # ── Market Structure & Smart Money Concepts (SMC) ─────────

    reg.register(
        name="analyze_market_structure",
        description=(
            "Perform Smart Money Concepts (SMC) analysis. Identifies Fractal Swing Pivots, "
            "MSS / CHoCH (Change of Character), BOS (Break of Structure), unmitigated Demand & Supply "
            "Order Blocks (OB), Fair Value Gaps (FVG), and Liquidity Sweeps."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol e.g. 'RELIANCE'"},
                "exchange": {"type": "string", "default": "NSE"},
                "timeframe": {"type": "string", "default": "day"},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, exchange="NSE", timeframe="day": (
            __import__("analysis.market_structure", fromlist=["analyze_market_structure"])
            .analyze_market_structure(symbol=symbol, exchange=exchange, timeframe=timeframe)
            .to_dict()
        ),
    )

    # ── Volume Profile & VPA ──────────────────────────────────

    reg.register(
        name="analyze_volume_profile",
        description=(
            "Compute Volume Profile (POC, VAH, VAL), Relative Volume (RVOL 20D/50D), "
            "and Volume Spread Analysis (VSA) stopping/absorption volume signals."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol e.g. 'TATASTEEL'"},
                "exchange": {"type": "string", "default": "NSE"},
                "timeframe": {"type": "string", "default": "day"},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, exchange="NSE", timeframe="day": (
            __import__("analysis.volume_profile", fromlist=["analyze_volume_profile"])
            .analyze_volume_profile(symbol=symbol, exchange=exchange, timeframe=timeframe)
            .to_dict()
        ),
    )

    # ── Multibagger & Trend Template Screener ─────────────────

    reg.register(
        name="scan_multibagger_template",
        description=(
            "Evaluate Mark Minervini 8-Point Trend Template, Stan Weinstein Stage Analysis (Stage 2 Markup), "
            "VCP (Volatility Contraction Pattern) setup, and sector tailwinds for multibagger potential."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol e.g. 'TRENT'"},
                "exchange": {"type": "string", "default": "NSE"},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, exchange="NSE": (
            __import__("analysis.multibagger", fromlist=["scan_multibagger_opportunity"])
            .scan_multibagger_opportunity(symbol=symbol, exchange=exchange)
            .to_dict()
        ),
    )

    # ── Active Trade Lifecycle & Trailing Stop ────────────────

    reg.register(
        name="audit_position_lifecycle",
        description=(
            "Audit active trade health, R-multiple payoff, 2R breakeven shift, and calculate "
            "Structure Higher Low and Chandelier ATR (3.0 * ATR) dynamic trailing stops."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol e.g. 'INFY'"},
                "entry_price": {"type": "number", "description": "Trade entry price"},
                "initial_stop_loss": {"type": "number", "description": "Initial stop loss price"},
                "current_ltp": {"type": "number", "description": "Optional current price override"},
                "position_type": {"type": "string", "default": "LONG"},
            },
            "required": ["symbol", "entry_price", "initial_stop_loss"],
        },
        fn=lambda symbol, entry_price, initial_stop_loss, current_ltp=None, position_type="LONG": (
            __import__("engine.trade_lifecycle", fromlist=["audit_position_lifecycle"])
            .audit_position_lifecycle(
                symbol=symbol,
                entry_price=entry_price,
                initial_stop_loss=initial_stop_loss,
                current_ltp=current_ltp,
                position_type=position_type,
            )
            .to_dict()
        ),
    )

    # ── High-Conviction Opportunity Screener ──────────────────

    reg.register(
        name="scan_top_conviction_opportunities",
        description=(
            "Scan stock watchlists (e.g. 'auto_market_aware', 'nifty50', 'banking', 'it') and return the "
            "Top 10 highest-conviction trading opportunities ranked by multi-pillar quantitative alignment "
            "(SMC, Volume Profile, Minervini Stage 2, RRG Momentum, and Forensic Safety)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "universe": {
                    "type": "string",
                    "default": "auto_market_aware",
                    "description": "Preset watchlist or sector",
                },
                "top_n": {
                    "type": "integer",
                    "default": 10,
                    "description": "Number of top opportunities to return",
                },
            },
        },
        fn=lambda universe="auto_market_aware", top_n=10: (
            __import__("analysis.high_conviction", fromlist=["scan_high_conviction_opportunities"])
            .scan_high_conviction_opportunities(universe=universe, top_n=top_n)
            .to_dict()
        ),
    )

    # ── High-Probability Big Move & Squeeze Direction ──────────

    reg.register(
        name="predict_large_move_direction",
        description=(
            "Predict high-probability directional breakout and timing for large moves using "
            "John Carter Volatility Squeeze (TTM Squeeze), Options OI Flow, and Volume Expansion on real-time live market ticks."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Stock symbol e.g. 'TATASTEEL' or 'NIFTY'",
                },
                "exchange": {
                    "type": "string",
                    "default": "NSE",
                    "description": "Exchange ('NSE', 'NFO', 'BSE')",
                },
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, exchange="NSE": (
            __import__("analysis.big_move", fromlist=["predict_large_move"])
            .predict_large_move(symbol=symbol, exchange=exchange)
            .to_dict()
        ),
    )

    # ── Two-Tier Execution Gate & Telegram Alerts ──────────────

    reg.register(
        name="evaluate_execution_gate",
        description=(
            "Evaluate two-tier execution readiness: Strategic Conviction (Historical) vs Tactical Microstructure (Live). "
            "Returns status ('READY', 'STALK', 'STAND_DOWN') and optionally dispatches instant Telegram alert."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock symbol e.g. 'JSWSTEEL'"},
                "exchange": {"type": "string", "default": "NSE"},
                "notify_telegram": {"type": "boolean", "default": False},
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, exchange="NSE", notify_telegram=False: (
            __import__("analysis.execution_gate", fromlist=["evaluate_execution_gate"])
            .evaluate_execution_gate(
                symbol=symbol, exchange=exchange, notify_telegram=notify_telegram
            )
            .to_dict()
        ),
    )

    reg.register(
        name="scan_and_alert_execution_candidates",
        description=(
            "Scan universe, evaluate two-tier execution readiness, and push Telegram notifications for all READY or STALK candidates."
        ),
        parameters={
            "type": "object",
            "properties": {
                "universe": {"type": "string", "default": "auto_market_aware"},
                "top_n": {"type": "integer", "default": 5},
                "notify_telegram": {"type": "boolean", "default": True},
            },
        },
        fn=lambda universe="auto_market_aware", top_n=5, notify_telegram=True: [
            c.to_dict()
            for c in __import__(
                "analysis.execution_gate", fromlist=["scan_and_alert_execution_candidates"]
            ).scan_and_alert_execution_candidates(
                universe=universe, top_n=top_n, notify_telegram=notify_telegram
            )
        ],
    )

    # ── Retail Protection & Wealth Enablement Tools ───────────

    reg.register(
        name="audit_portfolio_health",
        description=(
            "Audit portfolio health, concentration risk (HHI index), cash drag, forensic red flags across active equity holdings, "
            "and core-satellite wealth allocation pyramid."
        ),
        parameters={
            "type": "object",
            "properties": {},
        },
        fn=lambda: (
            __import__("engine.portfolio", fromlist=["audit_portfolio_health"])
            .audit_portfolio_health()
            .to_dict()
        ),
    )

    reg.register(
        name="calculate_capital_gains_tax",
        description=(
            "Estimate post-budget Indian capital gains tax for an equity or F&O trade: "
            "STCG 20% (Section 111A), LTCG 12.5% (Section 112A with ₹1.25L exemption), or F&O Section 43(5) business income."
        ),
        parameters={
            "type": "object",
            "properties": {
                "gross_pnl": {"type": "number", "description": "Gross P&L in INR"},
                "holding_period_days": {
                    "type": "integer",
                    "default": 30,
                    "description": "Holding period in days",
                },
                "segment": {
                    "type": "string",
                    "default": "EQUITY_DELIVERY",
                    "description": "EQUITY_DELIVERY, EQUITY_INTRADAY, FUTURES, or OPTIONS",
                },
                "prior_accumulated_ltcg": {
                    "type": "number",
                    "default": 0.0,
                    "description": "Prior LTCG gains used this fiscal year",
                },
            },
            "required": ["gross_pnl"],
        },
        fn=lambda gross_pnl, holding_period_days=30, segment="EQUITY_DELIVERY", prior_accumulated_ltcg=0.0: (
            __import__("engine.charges", fromlist=["calculate_capital_gains_tax"])
            .calculate_capital_gains_tax(
                gross_pnl=gross_pnl,
                holding_period_days=holding_period_days,
                segment=segment,
                prior_accumulated_ltcg=prior_accumulated_ltcg,
            )
            .to_dict()
        ),
    )

    reg.register(
        name="suggest_tax_loss_harvesting",
        description=(
            "Identify equity holdings with unrealized short-term capital losses that can be harvested "
            "to offset realized short-term capital gains before fiscal year-end (March 31)."
        ),
        parameters={
            "type": "object",
            "properties": {},
        },
        fn=lambda: __import__(
            "engine.charges", fromlist=["suggest_tax_loss_harvesting"]
        ).suggest_tax_loss_harvesting(
            [
                {
                    "symbol": getattr(h, "symbol", ""),
                    "qty": getattr(h, "qty", 0),
                    "ltp": getattr(h, "ltp", 0.0),
                    "pnl": getattr(h, "pnl", 0.0),
                    "days_held": getattr(h, "days_held", None),
                }
                for h in __import__("engine.portfolio", fromlist=["get_portfolio_summary"])
                .get_portfolio_summary()
                .holdings
            ]
        ),
    )

    def _build_defined_risk_spread_tool(
        underlying: str,
        strategy: str,
        spot_price: Optional[float] = None,
        dte: int = 7,
        num_lots: int = 1,
    ) -> dict[str, Any]:
        resolved_spot = float(spot_price) if spot_price and float(spot_price) > 0 else 0.0
        if resolved_spot <= 0:
            try:
                from market.quotes import get_ltp

                exch = "BSE" if str(underlying).strip().upper() in ("SENSEX", "BANKEX") else "NSE"
                resolved_spot = float(
                    get_ltp(str(underlying).strip().upper(), exchange=exch) or 0.0
                )
            except Exception:
                resolved_spot = 0.0
        if resolved_spot <= 0:
            return {
                "status": "UNAVAILABLE",
                "error": f"Live spot price unavailable for {underlying}; pass explicit spot_price.",
            }
        from engine.defined_risk_spreads import build_defined_risk_spread

        return build_defined_risk_spread(
            underlying=underlying,
            spot_price=resolved_spot,
            strategy=strategy,
            dte=dte,
            num_lots=num_lots,
        ).to_dict()

    reg.register(
        name="build_defined_risk_spread",
        description=(
            "Construct a defined-risk multi-leg options spread (Bull Call Spread, Bear Put Spread, Bull Put Spread, "
            "Bear Call Spread, or Iron Condor) to cap maximum loss and eliminate Theta bleed for Indian F&O contracts."
        ),
        parameters={
            "type": "object",
            "properties": {
                "underlying": {
                    "type": "string",
                    "description": "Underlying symbol e.g. 'NIFTY' or 'RELIANCE'",
                },
                "strategy": {
                    "type": "string",
                    "description": "BULL_CALL_SPREAD, BEAR_PUT_SPREAD, BULL_PUT_SPREAD, BEAR_CALL_SPREAD, or IRON_CONDOR",
                },
                "spot_price": {"type": "number", "description": "Optional underlying spot price"},
                "dte": {"type": "integer", "default": 7, "description": "Days to expiry"},
                "num_lots": {
                    "type": "integer",
                    "default": 1,
                    "description": "Number of contracts/lots",
                },
            },
            "required": ["underlying", "strategy"],
        },
        fn=_build_defined_risk_spread_tool,
    )

    reg.register(
        name="run_persona_council",
        description=(
            "Run a specialized Council Ensemble of legendary investor & quant personas "
            "(e.g. 'breakout' [Minervini, Wyckoff, O'Neil, Forensic], 'options_sniper' [SMC, Taleb, Simons], "
            "'multibagger' [Kedia, Buffett, Munger, Jhunjhunwala, Forensic]) on a stock ticker to synthesize high-conviction consensus."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "NSE/BSE stock ticker e.g. 'RELIANCE' or 'TATAMOTORS'",
                },
                "council": {
                    "type": "string",
                    "default": "breakout",
                    "description": "Council preset name: 'breakout', 'options_sniper', 'multibagger', 'macro_regime', or 'core_value'",
                },
                "exchange": {
                    "type": "string",
                    "default": "NSE",
                    "description": "Exchange ('NSE' or 'BSE')",
                },
            },
            "required": ["symbol"],
        },
        fn=lambda symbol, council="breakout", exchange="NSE": __import__(
            "agent.persona_agent", fromlist=["run_council"]
        ).run_council(
            council_name=council,
            symbol=symbol,
            exchange=exchange,
            registry=reg,
        ),
    )

    reg.register(
        name="analyze_persona",
        description=(
            "Run a specific legendary investor/trader persona analysis "
            "('buffett', 'jhunjhunwala', 'lynch', 'soros', 'munger', 'forensic', 'minervini', 'wyckoff', 'oneil', 'taleb', 'kedia', 'simons', 'smc') on a stock ticker."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Stock ticker e.g. 'INFY'"},
                "persona_id": {
                    "type": "string",
                    "description": "Persona identifier e.g. 'minervini', 'kedia', 'taleb', 'smc', 'buffett'",
                },
                "exchange": {"type": "string", "default": "NSE"},
            },
            "required": ["symbol", "persona_id"],
        },
        fn=lambda symbol, persona_id, exchange="NSE": (
            __import__("agent.persona_agent", fromlist=["run_persona_analysis"])
            .run_persona_analysis(
                persona_id=persona_id,
                symbol=symbol,
                exchange=exchange,
                registry=reg,
            )
            .to_dict()
        ),
    )

    # ── Fyers Native Algorithmic & Candlestick Screeners ────────
    import brokers.session as _bs

    reg.register(
        name="fyers_technical_screener",
        description=(
            "Query Fyers native server-side EOD technical screener (Nifty 500): "
            "'macd_crossed_above_signal_line', 'macd_crossed_below_signal_line', "
            "'golden_crossover_end_of_day', 'death_crossover_end_of_day', 'mfi_overbought', 'mfi_oversold'."
        ),
        parameters={
            "type": "object",
            "properties": {
                "screener": {
                    "type": "string",
                    "default": "macd_crossed_above_signal_line",
                    "description": "Technical screener_id (e.g. 'macd_crossed_above_signal_line')",
                },
            },
            "required": [],
        },
        fn=lambda screener="macd_crossed_above_signal_line": (
            _bs.get_data_broker().get_screener_technical(screener)
            if _bs.get_data_broker() and hasattr(_bs.get_data_broker(), "get_screener_technical")
            else {"status": "error", "error": "Data broker does not support technical screeners"}
        ),
        is_read_only=True,
        is_destructive=False,
    )

    reg.register(
        name="fyers_candlestick_screener",
        description=(
            "Query Fyers native server-side candlestick pattern recognizer. "
            "Detects patterns like 'hammer', 'dragonfly_doji', 'bullish_engulfing_pattern', 'morning_star' "
            "across EOD Nifty 500. Bounded TTL deduplicated."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "default": "hammer",
                    "description": "Candlestick pattern name (e.g. 'hammer', 'dragonfly_doji', 'bullish_engulfing_pattern')",
                },
            },
            "required": [],
        },
        fn=lambda pattern="hammer": (
            _bs.get_data_broker().get_screener_candlestick(pattern)
            if _bs.get_data_broker() and hasattr(_bs.get_data_broker(), "get_screener_candlestick")
            else {"status": "error", "error": "Data broker does not support candlestick screeners"}
        ),
        is_read_only=True,
        is_destructive=False,
    )

    reg.register(
        name="fyers_market_status",
        description=(
            "Query real-time market open/close status across Indian exchanges "
            "(NSE, BSE, MCX, CDS) directly from Fyers exchange gateway."
        ),
        parameters={"type": "object", "properties": {}},
        fn=lambda: (
            _bs.get_data_broker().get_market_status()
            if _bs.get_data_broker() and hasattr(_bs.get_data_broker(), "get_market_status")
            else {"status": "error", "error": "Data broker does not support market status"}
        ),
    )

    def _simulate_order_book_sweep(symbol: str, side: str = "BUY", quantity: int = 100) -> dict:
        from market.order_book import analyze_symbol_order_book

        snap = analyze_symbol_order_book(symbol)
        sweep = snap.simulate_sweep(side, quantity)
        return {
            "symbol": snap.symbol,
            "ltp": snap.ltp,
            "provenance": snap.provenance,
            "sweep": sweep,
        }

    reg.register(
        name="simulate_order_book_sweep",
        description=(
            "Simulate an aggressive market order sweeping the depth book up to 50 levels. "
            "Returns exact volume-weighted average execution price (sweep VWAP), "
            "slippage in basis points (bps), levels consumed, and fillability."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Stock or derivative symbol, e.g. RELIANCE, NIFTY",
                },
                "side": {
                    "type": "string",
                    "enum": ["BUY", "SELL"],
                    "default": "BUY",
                    "description": "Order side (BUY sweeps asks, SELL sweeps bids)",
                },
                "quantity": {
                    "type": "integer",
                    "default": 100,
                    "description": "Target quantity to simulate sweeping through the book",
                },
            },
            "required": ["symbol"],
        },
        fn=_simulate_order_book_sweep,
    )

    def _get_fyers_depth_50(symbol: str, allow_rest_fallback: bool = False) -> dict:
        from market.fyers_tbt_manager import fyers_tbt_manager

        return fyers_tbt_manager.get_50_depth(symbol, allow_rest_fallback=allow_rest_fallback)

    reg.register(
        name="get_fyers_depth_50",
        description=(
            "Retrieve live Fyers 50-level Tick-By-Tick (TBT) market depth, OBI-50 imbalance, "
            "Fortress/Spoof institutional wall detection, and Sentinel decision intelligence."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "NSE/NFO symbol e.g. NIFTY26DECFUT, RELIANCE",
                },
                "allow_rest_fallback": {"type": "boolean", "default": False},
            },
            "required": ["symbol"],
        },
        fn=_get_fyers_depth_50,
    )

    def _check_order_margin(orders: list[dict]) -> dict:
        brk = _bs.get_execution_broker() or _bs.get_data_broker()
        if brk and hasattr(brk, "check_order_margin"):
            return brk.check_order_margin(orders)
        return {
            "status": "UNAVAILABLE",
            "message": "Active broker does not support margin calculation",
        }

    reg.register(
        name="check_order_margin",
        description=(
            "Pre-flight margin & statutory charges calculation via Fyers Multi-Order Margin API "
            "(includes Apr-2026 STT, GST, SEBI fees, and stamp duty)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "orders": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of order dicts with symbol, qty, side (BUY/SELL), product_type, limit_price",
                },
            },
            "required": ["orders"],
        },
        fn=_check_order_margin,
    )

    def _get_futures_chain(underlying: str) -> dict:
        brk = _bs.get_data_broker()
        if brk and hasattr(brk, "get_futures_chain"):
            return brk.get_futures_chain(underlying)
        return {
            "status": "UNAVAILABLE",
            "message": "Data broker does not support futures_chain",
            "contracts": [],
        }

    reg.register(
        name="get_futures_chain",
        description="Fetch live near/next/far futures contracts, LTP, OI, and volume for an underlying via Fyers.",
        parameters={
            "type": "object",
            "properties": {
                "underlying": {
                    "type": "string",
                    "description": "Underlying symbol e.g. NIFTY, BANKNIFTY, RELIANCE",
                },
            },
            "required": ["underlying"],
        },
        fn=_get_futures_chain,
    )

    def _get_fyers_telemetry() -> dict:
        from market.fyers_rate_gate import get_fyers_rate_gate
        from market.fyers_tbt_manager import fyers_tbt_manager
        from market.ws_subscription_manager import get_ws_subscription_manager

        try:
            brk = _bs.get_data_broker()
        except Exception:
            brk = None
        cap = (
            brk.get_fyers_capability_status()
            if brk and hasattr(brk, "get_fyers_capability_status")
            else {"status": "UNAVAILABLE", "authenticated": False}
        )
        return {
            "capabilities": cap,
            "rate_gate": get_fyers_rate_gate().get_diagnostics(),
            "ws_subscriptions": get_ws_subscription_manager().get_diagnostics(),
            "tbt_slots": fyers_tbt_manager.get_active_slots_status(),
        }

    reg.register(
        name="get_fyers_telemetry",
        description="Inspect Fyers Prime RateGate budgets (DATA vs TX), WebSocket 5,000-slot usage, and 15-slot TBT coverage.",
        parameters={"type": "object", "properties": {}},
        fn=_get_fyers_telemetry,
    )

    def _get_expired_fno_history(
        symbol: str,
        exchange: str = "NFO",
        interval: str = "day",
        from_date: str = "",
        to_date: str = "",
        include_oi: bool = True,
        include_greeks: bool = True,
    ) -> dict:
        from datetime import datetime

        brk = _bs.get_data_broker()
        if not brk or not hasattr(brk, "get_expired_fno_history"):
            return {"status": "UNAVAILABLE", "research_only": True, "rows": []}
        dt_from = datetime.fromisoformat(from_date) if from_date else None
        dt_to = datetime.fromisoformat(to_date) if to_date else None
        rows = brk.get_expired_fno_history(
            symbol=symbol,
            exchange=exchange,
            interval=interval,
            from_date=dt_from,
            to_date=dt_to,
            include_oi=include_oi,
            include_greeks=include_greeks,
        )
        return {
            "status": "ok" if rows else "UNAVAILABLE",
            "research_only": True,
            "caveat": "Expired-contract history only; preserves null provider Greeks and does not establish constant-tenor IV rank.",
            "count": len(rows),
            "rows": rows[:500],
        }

    reg.register(
        name="get_expired_fno_history",
        description=(
            "Research-only loader for Fyers Prime expired F&O OHLCV, OI, and optional Greeks. "
            "Preserves null fields; does not construct live IV rank."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Expired contract symbol e.g. NSE:NIFTY25JAN22000CE",
                },
                "exchange": {"type": "string", "default": "NFO"},
                "interval": {"type": "string", "default": "day"},
                "from_date": {"type": "string", "description": "YYYY-MM-DD (optional)"},
                "to_date": {"type": "string", "description": "YYYY-MM-DD (optional)"},
                "include_oi": {"type": "boolean", "default": True},
                "include_greeks": {"type": "boolean", "default": True},
            },
            "required": ["symbol"],
        },
        fn=_get_expired_fno_history,
    )

    reg.register(
        name="get_fyers_screener_config",
        description="Inspect available FYERS Screeners API v3 screener_ids, universes, expiries, fields, and timeframes.",
        parameters={
            "type": "object",
            "properties": {
                "force_refresh": {"type": "boolean", "default": False},
            },
        },
        fn=lambda force_refresh=False: (
            _bs.get_data_broker().get_screener_config(force_refresh=force_refresh)
            if _bs.get_data_broker() and hasattr(_bs.get_data_broker(), "get_screener_config")
            else {"s": "error", "message": "Data broker does not support screener config"}
        ),
        is_read_only=True,
        is_destructive=False,
    )

    reg.register(
        name="fyers_standard_screener",
        description=(
            "Run FYERS Oct-2026 Standard Screener (/api/v3/screeners/standard) across equities (cs004=F&O), "
            "futures (fw001/fw002), commodities (cw001), or options (ow001/ow002) using screener_ids and "
            "expiry epochs from get_fyers_screener_config."
        ),
        parameters={
            "type": "object",
            "properties": {
                "screener_id": {
                    "type": "string",
                    "description": "Standard screener_id from get_fyers_screener_config",
                },
                "universe": {"type": "string", "default": ""},
                "fields": {"type": "string", "default": ""},
                "order_by": {"type": "string", "default": ""},
                "order": {"type": "string", "default": ""},
                "timeframe": {"type": "string", "default": ""},
                "expiry": {
                    "type": "integer",
                    "description": "Optional expiry epoch from get_fyers_screener_config expiries map",
                },
                "option_type": {"type": "string", "default": ""},
            },
            "required": ["screener_id"],
        },
        fn=lambda screener_id, universe="", fields="", order_by="", order="", timeframe="", expiry=None, option_type="": (
            _bs.get_data_broker().get_screener_standard(
                screener_id=screener_id,
                universe=universe,
                fields=fields,
                order_by=order_by,
                order=order,
                timeframe=timeframe,
                expiry=expiry,
                option_type=option_type,
            )
            if _bs.get_data_broker() and hasattr(_bs.get_data_broker(), "get_screener_standard")
            else {"s": "error", "message": "Data broker does not support standard screeners"}
        ),
        is_read_only=True,
        is_destructive=False,
    )

    def _get_fyers_focus_shortlist(
        bucket: str = "intraday_movers", top_n: int = 25, force_refresh: bool = False
    ) -> dict:
        from market.fyers_screener_funnel import (
            get_fyers_focus_targets,
            get_fyers_screener_focus_snapshot,
        )

        snap = get_fyers_screener_focus_snapshot(force_refresh=force_refresh, include_eod=True)
        selected = get_fyers_focus_targets(bucket, top_n=max(1, min(50, int(top_n))))
        details = [snap.candidates[s].to_dict() for s in selected if s in snap.candidates]
        out = {
            "provenance": snap.provenance,
            "as_of": snap.as_of,
            "bucket": bucket,
            "count": len(selected),
            "symbols": selected,
            "details": details,
            "bullish_count": snap.bullish_count,
            "bearish_count": snap.bearish_count,
        }
        try:
            from engine.streaming_screener import get_streaming_screener

            ss_snap = get_streaming_screener().evaluate(top_n=max(1, min(50, int(top_n))))
            if ss_snap.provenance != "UNAVAILABLE":
                out["streaming_screener"] = ss_snap.to_dict(top_n=max(1, min(50, int(top_n))))
                out["local_screener_latency_ms"] = round(float(ss_snap.latency_ms), 2)
                out["streamed_spots_count"] = int(ss_snap.streamed_spots_count)
                out["streamed_futures_count"] = int(ss_snap.streamed_futures_count)
                out["anomaly_scout_age_sec"] = ss_snap.anomaly_scout_age_sec
                out["ban_filtered_count"] = max(
                    int(getattr(snap, "ban_filtered_count", 0) or 0),
                    int(ss_snap.ban_filtered_count),
                )
        except Exception as exc_ss_mcp:
            logger.debug("[AgentTools] StreamingScreener focus attachment skipped: %s", exc_ss_mcp)
        return out

    reg.register(
        name="get_fyers_focus_shortlist",
        description=(
            "Return today's Fyers Screener v3 mission-curated F&O Focus Shortlist (~25-35 high-signal names) "
            "instead of scanning all 218 F&O stocks. Buckets: intraday_movers, liquid_leaders, "
            "derivatives_oi_leaders, coiling_near_pivot, options_hot_underlyings, commodity_movers, eod_swing_candidates."
        ),
        parameters={
            "type": "object",
            "properties": {
                "bucket": {
                    "type": "string",
                    "default": "intraday_movers",
                    "enum": [
                        "intraday_movers",
                        "liquid_leaders",
                        "opening_drive_candidates",
                        "coiling_near_pivot",
                        "neutral_range_candidates",
                        "derivatives_oi_leaders",
                        "options_hot_underlyings",
                        "commodity_movers",
                        "eod_swing_candidates",
                    ],
                },
                "top_n": {"type": "integer", "default": 25},
                "force_refresh": {"type": "boolean", "default": False},
            },
        },
        fn=_get_fyers_focus_shortlist,
        is_read_only=True,
        is_destructive=False,
    )

    reg.register(
        name="get_expired_fno_contracts",
        description="Discover expired F&O contract symbols for a given underlying and YYYY-MM-DD expiry date.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Underlying symbol e.g. NIFTY, BANKNIFTY",
                },
                "expiry_date": {
                    "type": "string",
                    "description": "Expiry date in YYYY-MM-DD format",
                },
            },
            "required": ["symbol", "expiry_date"],
        },
        fn=lambda symbol, expiry_date: (
            _bs.get_data_broker().get_expired_fno_contracts(symbol, expiry_date)
            if _bs.get_data_broker() and hasattr(_bs.get_data_broker(), "get_expired_fno_contracts")
            else {
                "s": "error",
                "message": "Data broker does not support expired contract lookup",
                "contracts": [],
            }
        ),
    )

    reg.register(
        name="get_fyers_killswitch_status",
        description="Read-only check of FYERS broker-level Kill Switch active state, open positions, and pending orders.",
        parameters={"type": "object", "properties": {}},
        fn=lambda: (
            _bs.get_execution_broker().get_killswitch_status()
            if _bs.get_execution_broker()
            and hasattr(_bs.get_execution_broker(), "get_killswitch_status")
            else {
                "status": "UNAVAILABLE",
                "message": "Execution broker does not support killswitch status",
            }
        ),
    )

    def _calculate_span_margin(orders: list[dict]) -> dict:
        brk = _bs.get_execution_broker() or _bs.get_data_broker()
        if brk and hasattr(brk, "calculate_span_margin"):
            return brk.calculate_span_margin(orders)
        return {
            "status": "UNAVAILABLE",
            "message": "Active broker does not support SPAN margin calculation",
        }

    reg.register(
        name="calculate_span_margin",
        description=(
            "Calculate combined F&O SPAN, exposure margin, and multi-leg hedge benefit "
            "via FYERS SPAN Margin API (up to 20 derivative contracts)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "orders": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of F&O legs with symbol, qty, side (BUY/SELL), product_type",
                },
            },
            "required": ["orders"],
        },
        fn=_calculate_span_margin,
    )

    def _get_symbol_bars(symbol: str, interval: str = "15m", days: int = 10):
        try:
            from engine.alert_identity import canonical_alert_symbol
            from engine.market_matrix import get_market_matrix

            clean = canonical_alert_symbol(symbol)
            if interval in ("5m", "15m"):
                ram_df = get_market_matrix().get_candles_cvd_df(
                    clean, timeframe=interval, limit=120
                )
                if ram_df is not None and len(ram_df) >= 12:
                    return ram_df
            from market.history import get_ohlcv

            return get_ohlcv(clean, interval=interval, days=days)
        except Exception:
            return None

    def _tool_analyze_auction_profile(symbol: str, interval: str = "15m") -> dict:
        df = _get_symbol_bars(symbol, interval=interval, days=5)
        if df is None or len(df) < 12:
            return {
                "status": "UNAVAILABLE",
                "symbol": symbol,
                "message": "Insufficient intraday OHLCV bars",
            }
        from analysis.auction_market_profile import analyze_market_profile
        from analysis.volume_profile import compute_volume_profile

        amt = analyze_market_profile(df, symbol=symbol)
        vp = compute_volume_profile(df)
        poc = float(vp[0]) if isinstance(vp, (tuple, list)) and len(vp) >= 3 else 0.0
        vah = float(vp[1]) if isinstance(vp, (tuple, list)) and len(vp) >= 3 else 0.0
        val = float(vp[2]) if isinstance(vp, (tuple, list)) and len(vp) >= 3 else 0.0
        out = amt.to_dict() if amt else {}
        out.update(
            {
                "status": "AVAILABLE",
                "poc": round(poc, 2),
                "vah": round(vah, 2),
                "val": round(val, 2),
            }
        )
        return out

    reg.register(
        name="analyze_auction_profile",
        description="Analyze Dalton Auction Market Theory day type, Initial Balance, poor highs/lows, and Volume Profile Value Area (POC/VAH/VAL).",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Instrument symbol (e.g. NIFTY, RELIANCE)",
                },
                "interval": {"type": "string", "description": "Intraday timeframe (5m or 15m)"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_auction_profile,
    )

    def _tool_analyze_darvas_box(symbol: str, interval: str = "15m") -> dict:
        df = _get_symbol_bars(symbol, interval=interval, days=15 if interval != "day" else 120)
        if df is None or len(df) < 12:
            return {
                "status": "UNAVAILABLE",
                "symbol": symbol,
                "message": "Insufficient bars for Darvas Box",
            }
        from analysis.darvas_box import detect_darvas_boxes

        res = detect_darvas_boxes(df, symbol=symbol)
        return {
            "status": "AVAILABLE",
            "symbol": symbol,
            "bullish": res["BULLISH"].to_dict(),
            "bearish": res["BEARISH"].to_dict(),
        }

    reg.register(
        name="analyze_darvas_box",
        description="Analyze causal symmetric Bullish/Bearish Darvas Boxes, trailing box stop/ceiling, chase distance, and R:R.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Instrument symbol"},
                "interval": {"type": "string", "description": "Bar interval (5m, 15m, day)"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_darvas_box,
    )

    def _tool_analyze_multi_bar_cvd(symbol: str, timeframe: str = "5m") -> dict:
        from engine.alert_identity import canonical_alert_symbol
        from engine.market_matrix import get_market_matrix
        from engine.option_resolver import is_index_symbol

        clean = canonical_alert_symbol(symbol)
        df = get_market_matrix().get_candles_cvd_df(clean, timeframe=timeframe, limit=60)
        if df is not None and len(df) >= 5 and "cvd" in df.columns:
            return {
                "status": "AVAILABLE",
                "symbol": clean,
                "timeframe": timeframe,
                "latest_delta": round(float(df["delta"].iloc[-1]), 2),
                "delta_3bar_sum": round(float(df["delta"].iloc[-3:].sum()), 2),
                "cvd": round(float(df["cvd"].iloc[-1]), 2),
                "provenance": str(df["delta_provenance"].iloc[-1])
                if "delta_provenance" in df.columns
                else "UNKNOWN_PROVENANCE",
            }
        if is_index_symbol(clean):
            from engine.index_flow_proxy import get_index_flow_proxy

            proxy = get_index_flow_proxy(clean, timeframe=timeframe)
            return {**proxy, "status": proxy.get("status", "UNAVAILABLE")}
        return {
            "status": "UNAVAILABLE",
            "symbol": clean,
            "message": "No real-time tick CVD or proxy flow available",
        }

    reg.register(
        name="analyze_multi_bar_cvd",
        description="Retrieve real multi-bar Lee-Ready tick CVD and spot-index futures+constituent flow proxy with strict provenance.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Instrument symbol"},
                "timeframe": {"type": "string", "description": "1m or 5m"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_multi_bar_cvd,
    )

    def _tool_analyze_mtf_three_candle(symbol: str, direction: str = "AUTO") -> dict:
        htf = _get_symbol_bars(symbol, interval="day", days=60)
        mtf = _get_symbol_bars(symbol, interval="15m", days=10)
        ltf = _get_symbol_bars(symbol, interval="5m", days=5)
        if htf is None and mtf is None and ltf is None:
            return {
                "status": "UNAVAILABLE",
                "symbol": symbol,
                "message": "No multi-timeframe bars available",
            }
        from engine.mtf_context_engine import evaluate_mtf_hierarchy, evaluate_three_candle_setup

        hier = evaluate_mtf_hierarchy(htf, mtf, ltf, symbol=symbol, direction=direction)
        tc = evaluate_three_candle_setup(htf, mtf, ltf, symbol=symbol, direction=direction)
        return {"status": "AVAILABLE", "hierarchy": hier.to_dict(), "three_candle": tc.to_dict()}

    reg.register(
        name="analyze_mtf_three_candle",
        description="Run top-down HTF -> MTF -> LTF hierarchy and Three-Candle Theory (C1 Bias -> C2 Sweep -> C3 CISD) evaluation.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Instrument symbol"},
                "direction": {"type": "string", "description": "AUTO, BULLISH, or BEARISH"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_mtf_three_candle,
    )

    def _tool_analyze_participant_positioning() -> dict:
        from market.participant_oi import get_latest_participant_oi

        snap = get_latest_participant_oi()
        return snap.to_dict() if hasattr(snap, "to_dict") else {"status": "UNAVAILABLE"}

    reg.register(
        name="analyze_participant_positioning",
        description="Retrieve NSE Participant-wise Open Interest (FII/Pro/Client/DII) positioning and crowding metrics.",
        parameters={"type": "object", "properties": {}},
        fn=_tool_analyze_participant_positioning,
    )

    def _tool_analyze_game_theory_traps(symbol: str, direction: str = "BULLISH") -> dict:
        df = _get_symbol_bars(symbol, interval="5m", days=5)
        if df is None or (hasattr(df, "empty") and df.empty):
            df = _get_symbol_bars(symbol, interval="15m", days=10)
        from engine.game_theory_trap import analyze_game_theory_traps
        from market.participant_oi import get_latest_participant_oi

        poi = get_latest_participant_oi()
        rep = analyze_game_theory_traps(
            symbol=symbol, direction=direction, df_bars=df, participant_oi=poi
        )
        return {"status": "AVAILABLE" if df is not None else "PARTIAL", **rep.to_dict()}

    reg.register(
        name="analyze_game_theory_traps",
        description="Detect bull/bear liquidity traps, trapped breakout cohorts, participant crowding, and assumption-tagged GEX pin hazards.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Instrument symbol"},
                "direction": {"type": "string", "description": "BULLISH or BEARISH"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_game_theory_traps,
    )

    def _safe_exec_broker():
        try:
            return _bs.get_execution_broker()
        except Exception:
            return None

    def _get_fyers_smart_orders(
        flowtype: Optional[list[int]] = None,
        exchange: Optional[list[str]] = None,
        search: str = "",
        page_no: int = 1,
        page_size: int = 25,
    ) -> dict:
        brk = _safe_exec_broker()
        if not brk or not hasattr(brk, "get_smart_orders"):
            return {
                "status": "UNAVAILABLE",
                "message": "Execution broker does not support smart orderbook lookup",
                "orders": [],
            }
        flt: dict[str, Any] = {
            "page_no": int(page_no),
            "page_size": max(1, min(100, int(page_size))),
        }
        if flowtype:
            flt["flowtype"] = [int(x) for x in flowtype]
        if exchange:
            flt["exchange"] = [str(x).upper() for x in exchange]
        if search:
            flt["search"] = str(search).strip()
        return brk.get_smart_orders(filters=flt)

    reg.register(
        name="get_fyers_smart_orders",
        description="Read-only audit of FYERS Smart Orderbook (Step, Limit, Peg, Trail, SIP orders) with optional filters.",
        parameters={
            "type": "object",
            "properties": {
                "flowtype": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "3=Step, 4=Limit, 5=Peg, 6=Trail, 7=SIP",
                },
                "exchange": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "NSE, BSE, MCX",
                },
                "search": {"type": "string", "default": ""},
                "page_no": {"type": "integer", "default": 1},
                "page_size": {"type": "integer", "default": 25},
            },
        },
        fn=_get_fyers_smart_orders,
    )

    def _get_fyers_gtt_orders() -> dict:
        brk = _safe_exec_broker()
        if brk and hasattr(brk, "get_gtt_orders"):
            return {"status": "ok", "orders": brk.get_gtt_orders()}
        return {
            "status": "UNAVAILABLE",
            "message": "Execution broker does not support GTT audit",
            "orders": [],
        }

    reg.register(
        name="get_fyers_gtt_orders",
        description="Read-only audit of server-side GTT orders held on FYERS.",
        parameters={"type": "object", "properties": {}},
        fn=_get_fyers_gtt_orders,
    )

    def _get_fyers_smartexit_triggers() -> dict:
        brk = _safe_exec_broker()
        if brk and hasattr(brk, "get_smartexit_triggers"):
            return {"status": "ok", "triggers": brk.get_smartexit_triggers()}
        return {
            "status": "UNAVAILABLE",
            "message": "Execution broker does not support smart exit audit",
            "triggers": [],
        }

    reg.register(
        name="get_fyers_smartexit_triggers",
        description="Read-only audit of active server-side FYERS Smart Exit triggers.",
        parameters={"type": "object", "properties": {}},
        fn=_get_fyers_smartexit_triggers,
    )

    def _get_deployment_qualification() -> dict:
        from market.deployment_qualification import get_deployment_qualification_snapshot

        return get_deployment_qualification_snapshot()

    reg.register(
        name="get_deployment_qualification",
        description="Inspect runtime code provenance, policy version, and effective-dated broker/venue/order-type qualification matrix.",
        parameters={"type": "object", "properties": {}},
        fn=_get_deployment_qualification,
    )

    def _get_iv_surface_snapshot(symbol: str = "NIFTY", date_str: str = "") -> dict:
        from engine.iv_surface import (
            build_iv_surface_from_warehouse,
            classify_vrp_strategy_envelope,
        )

        snap = build_iv_surface_from_warehouse(
            symbol,
            date_str=date_str or None,
            persist=False,
        )
        env = classify_vrp_strategy_envelope(snap)
        return {
            "surface": snap.to_dict() if hasattr(snap, "to_dict") else snap,
            "vrp_envelope": env,
        }

    reg.register(
        name="get_iv_surface_snapshot",
        description=(
            "Build an honest as-of option IV surface & VRP strategy envelope from archived TickWarehouse "
            "snapshots. Fails closed with UNAVAILABLE when empirical option-chain history is absent."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "default": "NIFTY"},
                "date_str": {"type": "string", "description": "Optional YYYY-MM-DD partition"},
            },
        },
        fn=_get_iv_surface_snapshot,
    )

    def _get_fno_desk_edge_brief(
        symbols: Optional[list[str]] = None,
        top_n: int = 10,
        include_eod_screener: bool = False,
    ) -> dict:
        from engine.fno_edge_synthesis import synthesize_fno_desk_edge

        return synthesize_fno_desk_edge(
            symbols=symbols,
            top_n=top_n,
            include_eod_screener=include_eod_screener,
        )

    reg.register(
        name="get_fno_desk_edge_brief",
        description=(
            "Synthesize causal multi-layer F&O desk confluence (Screener v3 + NFO 50-depth TBT / BFO L2 + "
            "as-of IV/VRP envelope + effective-dated session & live VIX regime + active alerts) honoring FNO_ONLY."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional F&O root symbols (defaults to index options first, then Screener v3 leaders)",
                },
                "top_n": {"type": "integer", "default": 10},
                "include_eod_screener": {"type": "boolean", "default": False},
            },
        },
        fn=_get_fno_desk_edge_brief,
    )

    def _get_event_risk_shield(
        symbols: Optional[list[str]] = None,
        include_network_calendar: bool = False,
    ) -> dict:
        from engine.event_risk_shield import get_market_event_shield_overview

        return get_market_event_shield_overview(
            symbols=symbols,
            include_network_calendar=include_network_calendar,
        )

    reg.register(
        name="get_event_risk_shield",
        description=(
            "Evaluate free official-exchange risk gates Fyers API omits: NSE F&O ban/MWPL tier, "
            "physical-delivery settlement quarantine, confirmed NSE events, RBI calendar, and Participant OI."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbols": {"type": "array", "items": {"type": "string"}},
                "include_network_calendar": {"type": "boolean", "default": False},
            },
        },
        fn=_get_event_risk_shield,
    )

    def _check_feed_watchdog(
        instruments: Optional[list[str]] = None,
        divergence_bps_threshold: float = 25.0,
    ) -> dict:
        from market.feed_watchdog import check_feed_watchdog

        return check_feed_watchdog(
            instruments=instruments,
            divergence_bps_threshold=divergence_bps_threshold,
        )

    reg.register(
        name="check_feed_watchdog",
        description=(
            "Compare primary data broker (Fyers) vs authenticated standby broker on exact instruments "
            "for outage or divergence detection without averaging feeds or switching execution."
        ),
        parameters={
            "type": "object",
            "properties": {
                "instruments": {"type": "array", "items": {"type": "string"}},
                "divergence_bps_threshold": {"type": "number", "default": 25.0},
            },
        },
        fn=_check_feed_watchdog,
    )

    def _get_execution_tco_summary(account_id: str = "", symbol: str = "", limit: int = 50) -> dict:
        from storage.state_db import summarize_execution_tco

        return summarize_execution_tco(
            account_id=account_id.strip() or None,
            symbol=symbol.strip() or None,
            limit=int(limit),
        )

    reg.register(
        name="get_execution_tco_summary",
        description=(
            "Read-only post-trade Execution Implementation Shortfall (IS bps) and Fyers Prime "
            "Total Cost of Ownership (brokerage + STT + statutory charges) audit summary."
        ),
        parameters={
            "type": "object",
            "properties": {
                "account_id": {"type": "string", "default": ""},
                "symbol": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 50},
            },
        },
        fn=_get_execution_tco_summary,
    )

    def _get_telemetry_red_report(window_seconds: float = 900.0) -> dict:
        from engine.observability import get_registry

        obs = get_registry()
        return {
            "red": obs.get_red_metrics_report(window_seconds=float(window_seconds)),
            "slos": obs.get_slo_report(window_seconds=float(window_seconds)),
            "readiness": obs.get_readiness(),
        }

    reg.register(
        name="get_telemetry_red_report",
        description=(
            "Inspect per-journey and per-provider RED telemetry (rate, errors, p50/p95/p99 latency), "
            "queue-age saturation alerts, SLO error budgets, and readiness checks."
        ),
        parameters={
            "type": "object",
            "properties": {
                "window_seconds": {"type": "number", "default": 900.0},
            },
        },
        fn=_get_telemetry_red_report,
    )

    def _get_portfolio_sleeve_allocation(
        total_capital_inr: float = 500_000.0, is_expiry_day: bool = False
    ) -> dict:
        from alpha.portfolio_allocator import build_live_portfolio_allocation_snapshot

        return build_live_portfolio_allocation_snapshot(
            total_capital_inr=float(total_capital_inr),
            is_expiry_day=bool(is_expiry_day),
        )

    reg.register(
        name="get_portfolio_sleeve_allocation",
        description=(
            "Inspect deterministic multi-sleeve capital budgets, regime heat scalars, "
            "ZERO_FUTURES_POLICY blocks, and dynamic high-water MTM profit-lock status (read-only)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "total_capital_inr": {"type": "number", "default": 500000.0},
                "is_expiry_day": {"type": "boolean", "default": False},
            },
        },
        fn=_get_portfolio_sleeve_allocation,
    )

    def _get_live_graduation_scorecard(account_id: str = "", min_shadow_trades: int = 30) -> dict:
        from engine.graduation_gate import evaluate_live_graduation_scorecard

        return evaluate_live_graduation_scorecard(
            account_id=account_id.strip() or None,
            min_shadow_trades=int(min_shadow_trades),
        ).to_dict()

    reg.register(
        name="get_live_graduation_scorecard",
        description=(
            "Read-only Paper-to-Live graduation scorecard auditing OMS WAL integrity, reconciliation, "
            "Fyers Prime TCO slippage parity, SEBI algo preflight, and RED queue-age health."
        ),
        parameters={
            "type": "object",
            "properties": {
                "account_id": {"type": "string", "default": ""},
                "min_shadow_trades": {"type": "integer", "default": 30},
            },
        },
        fn=_get_live_graduation_scorecard,
    )

    # ── Tag tools with explicit read-only vs mutating/notification permissions ──
    # Pure analysis tools default to read-only + auto; stateful alert/Telegram
    # dispatch tools require confirmation so MCP read-only boundaries hold.
    _MUTATING_OR_DISPATCH_TOOLS = frozenset(
        {
            "set_price_alert",
            "set_technical_alert",
            "remove_alert",
            "set_conditional_alert",
            "evaluate_execution_gate",
            "scan_and_alert_execution_candidates",
        }
    )
    for name, tool in reg._tools.items():
        if name in _MUTATING_OR_DISPATCH_TOOLS:
            tool["is_read_only"] = False
            tool["is_concurrency_safe"] = False
            tool["is_destructive"] = False
            tool["permission"] = "confirm"
        else:
            tool["is_read_only"] = True
            tool["is_concurrency_safe"] = True
            tool["is_destructive"] = False
            tool["permission"] = "auto"

    # Auto-discover drop-in Python skills (skills/*.py & ~/.trading_platform/skills/)
    # after core permission tagging so external skills retain explicit safety flags.
    try:
        from engine.skill_loader import auto_register_skills

        auto_register_skills(reg, skip_existing=True)
    except Exception as exc_sk:
        logger.debug(f"[ToolRegistry] External skill auto-registration skipped: {exc_sk}")

    return reg
