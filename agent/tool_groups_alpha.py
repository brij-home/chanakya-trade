"""Position Sizing, SMC, VPA, Personas, Tax & Fyers Screener tool registrations."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

import brokers.session as _bs

if TYPE_CHECKING:
    from agent.tools import ToolRegistry

logger = logging.getLogger("agent.tools.alpha")


def register_alpha_tools(reg: "ToolRegistry") -> None:
    """Register sizing, SMC, VPA, persona council, tax, and screener tools."""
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
