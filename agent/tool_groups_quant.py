"""Portfolio Greeks, Backtests, Institutional Flow, Forensics & Macro tool registrations."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent.tools import ToolRegistry

logger = logging.getLogger("agent.tools.quant")


def register_quant_tools(reg: "ToolRegistry") -> None:
    """Register quant, backtest, flow, RRG, forensic, and macro linkage tools."""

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
    from market.events import get_earnings_calendar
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

    def _get_institutional_catalysts(symbol: str):
        from analysis.institutional_catalysts import get_institutional_catalysts

        return get_institutional_catalysts(symbol).to_dict()

    def _get_delivery_accumulation(symbol: str):
        from analysis.delivery_accumulation import compute_cfai

        return compute_cfai(symbol).to_dict()

    def _get_incubation_radar(horizon=None, cycle_state=None):
        from engine.incubation_radar import get_incubated_candidates

        return [
            c.to_dict()
            for c in get_incubated_candidates(
                horizon_filter=horizon, cycle_state_filter=cycle_state
            )
        ]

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
        fn=_get_institutional_catalysts,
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
        fn=_get_delivery_accumulation,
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
        fn=_get_incubation_radar,
    )

    def _get_oi_profile(underlying: str):
        from market.oi_profile import get_oi_profile

        return get_oi_profile(underlying)

    def _get_gex_analysis(underlying: str):
        from analysis.gex import get_gex_analysis

        return get_gex_analysis(underlying)

    def _scan_options(quick: bool = True):
        from market.options_scanner import scan_options

        return scan_options(quick=quick)

    def _get_bulk_block_deals(symbol=None):
        from market.bulk_deals import get_block_deals, get_bulk_deals

        return {
            "block": [d.__dict__ for d in get_block_deals()],
            "bulk": [d.__dict__ for d in get_bulk_deals(symbol=symbol)],
        }

    def _compute_dcf(symbol: str, growth_rate=None, wacc=None):
        from analysis.dcf import dcf_for_symbol

        return dcf_for_symbol(symbol, growth_rate, wacc)

    def _get_sector_rrg():
        from analysis.sector_rotation import get_sector_rrg_matrix

        return [p.as_dict() for p in get_sector_rrg_matrix()]

    def _get_stock_sector_alignment(symbol: str):
        from analysis.sector_rotation import get_stock_sector_alignment

        return get_stock_sector_alignment(symbol)

    def _audit_forensics(symbol: str):
        from analysis.forensic import audit_forensics

        return audit_forensics(symbol).as_dict()

    def _get_macro_snapshot():
        from market.macro import get_macro_snapshot

        return get_macro_snapshot().__dict__

    def _get_stock_macro_linkages(symbol: str):
        from market.macro import get_stock_macro_linkages

        return get_stock_macro_linkages(symbol)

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
        fn=_get_oi_profile,
    )

    reg.register(
        name="get_gex_analysis",
        description="Gamma Exposure (GEX) analysis — dealer gamma positioning, flip point, regime (POSITIVE=pinning, NEGATIVE=breakout).",
        parameters={
            "type": "object",
            "properties": {"underlying": {"type": "string"}},
            "required": ["underlying"],
        },
        fn=_get_gex_analysis,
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
        fn=_scan_options,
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
        fn=_get_bulk_block_deals,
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
        fn=_compute_dcf,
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
        fn=_get_sector_rrg,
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
        fn=_get_stock_sector_alignment,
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
        fn=_audit_forensics,
    )

    # ── Macro Snapshots & Linkages ────────────────────────────

    reg.register(
        name="get_macro_snapshot",
        description=(
            "Get real-time global macro snapshot: USD/INR forex rate, Brent Crude oil price (USD/bbl), "
            "Gold spot price (USD/oz), US 10-Year Treasury Yield (^TNX), and US Dollar Index (DXY)."
        ),
        parameters={"type": "object", "properties": {}},
        fn=_get_macro_snapshot,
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
        fn=_get_stock_macro_linkages,
    )
