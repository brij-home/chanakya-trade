"""
web/openclaw.py
───────────────
OpenClaw skill manifest for chanakya-trade.

Served at /.well-known/openclaw.json — OpenClaw agents read this to
discover available skills, their input schemas, and descriptions.

How an OpenClaw agent uses this:
  1. Agent fetches /.well-known/openclaw.json to discover skills
  2. Reads the input_schema for the skill it wants to call
  3. POSTs to /skills/<skill_name> with a JSON body matching the schema
  4. Gets back { "status": "ok", "data": { ... } }
"""

MANIFEST: dict = {
    "name": "chanakya-trade",
    "description": (
        "India stock market analysis platform. "
        "Provides live quotes, multi-agent AI analysis, FII/DII flows, "
        "options chain, backtesting, pair trading, macro data, and more — "
        "all focused on NSE/BSE listed instruments."
    ),
    "version": "1.0.0",
    "base_url": "",  # filled in at runtime from request host
    "auth": {
        "type": "sidecar_token_or_session",
        "header": "X-Sidecar-Token",
        "note": "Local mode requires X-Sidecar-Token on mutating POST endpoints; self-hosted mode requires an authenticated session cookie.",
    },
    "skills": [
        {
            "name": "quote",
            "path": "/skills/quote",
            "method": "POST",
            "description": "Get live price, OHLCV, and change% for an NSE/BSE symbol.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Stock symbol, e.g. RELIANCE or NSE:RELIANCE",
                    },
                    "exchange": {
                        "type": "string",
                        "description": "Exchange: NSE (default) or BSE",
                        "default": "NSE",
                    },
                },
                "required": ["symbol"],
            },
            "output_description": "Quote with last_price, open, high, low, close, volume, change, change_pct.",
        },
        {
            "name": "options_chain",
            "path": "/skills/options_chain",
            "method": "POST",
            "description": "Full options chain for an underlying (all strikes, all expiries).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Underlying symbol, e.g. NIFTY or RELIANCE",
                    },
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": ["symbol"],
            },
            "output_description": "List of OptionsContract with strike, expiry, CE/PE, IV, OI, volume, Greeks.",
        },
        {
            "name": "flows",
            "path": "/skills/flows",
            "method": "POST",
            "description": "FII and DII institutional flow data with buy/sell signals.",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": "FlowAnalysis with fii_buy, fii_sell, dii_buy, dii_sell, net flows, signal, streak.",
        },
        {
            "name": "earnings",
            "path": "/skills/earnings",
            "method": "POST",
            "description": "Upcoming quarterly earnings calendar for NSE stocks.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbols": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of symbols to filter. Omit for full calendar.",
                    },
                },
                "required": [],
            },
            "output_description": "List of EarningsEntry with symbol, company, expected_date, quarter, estimate.",
        },
        {
            "name": "macro",
            "path": "/skills/macro",
            "method": "POST",
            "description": "Macro snapshot: USD/INR, crude oil, gold, US 10Y yield.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Optional stock symbol to get macro linkage context.",
                    },
                },
                "required": [],
            },
            "output_description": "MacroSnapshot with usd_inr, crude_oil, gold, us_10y and their change_pct.",
        },
        {
            "name": "deals",
            "path": "/skills/deals",
            "method": "POST",
            "description": "Bulk and block deals from NSE. Large institutional trades.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Optional stock symbol to filter deals.",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Number of days to look back (default: 5)",
                        "default": 5,
                    },
                },
                "required": [],
            },
            "output_description": "List of Deal with symbol, client, quantity, price, deal_type (BULK/BLOCK), entity_type.",
        },
        {
            "name": "fyers_technical_screener",
            "path": "/skills/fyers_technical_screener",
            "method": "POST",
            "description": "Fyers native server-side EOD technical screener for MACD/Golden/Death crossovers and MFI.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "screener": {
                        "type": "string",
                        "description": "Technical screener_id (default 'macd_crossed_above_signal_line')",
                        "default": "macd_crossed_above_signal_line",
                    },
                },
                "required": [],
            },
            "output_description": "List of stocks matching Fyers server technical screener criteria.",
        },
        {
            "name": "fyers_candlestick_screener",
            "path": "/skills/fyers_candlestick_screener",
            "method": "POST",
            "description": "Fyers native server-side candlestick pattern recognizer (hammer, doji, morning star, engulfing).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Candlestick pattern name (default 'hammer')",
                        "default": "hammer",
                    },
                },
                "required": [],
            },
            "output_description": "List of stocks with detected candlestick patterns.",
        },
        {
            "name": "fyers_market_status",
            "path": "/skills/fyers_market_status",
            "method": "POST",
            "description": "Real-time exchange status across Indian markets (NSE, BSE, MCX, CDS) from Fyers exchange gateway.",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": "Market status with exchange, segment, and status (OPEN/CLOSED/HOLIDAY).",
        },
        {
            "name": "simulate_order_book_sweep",
            "path": "/skills/simulate_order_book_sweep",
            "method": "POST",
            "description": "Pre-trade market sweep simulation across depth: computes exact sweep VWAP, slippage in bps, and consumed levels.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Stock symbol, e.g. RELIANCE, NIFTY",
                    },
                    "side": {
                        "type": "string",
                        "enum": ["BUY", "SELL"],
                        "default": "BUY",
                        "description": "Order side",
                    },
                    "quantity": {
                        "type": "integer",
                        "default": 100,
                        "description": "Number of shares/units to sweep",
                    },
                },
                "required": ["symbol"],
            },
            "output_description": "Sweep simulation with sweep_vwap, slippage_bps, levels_swept, and is_fully_fillable.",
        },
        {
            "name": "backtest",
            "path": "/skills/backtest",
            "method": "POST",
            "description": "Backtest a trading strategy on historical NSE data.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock symbol, e.g. INFY"},
                    "strategy": {
                        "type": "string",
                        "description": "Strategy name: rsi, ma, macd, or bb (Bollinger Bands)",
                        "enum": ["rsi", "ma", "macd", "bb"],
                        "default": "rsi",
                    },
                    "period": {
                        "type": "string",
                        "description": "History period: 6mo, 1y, 2y, 5y",
                        "default": "1y",
                    },
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": ["symbol"],
            },
            "output_description": "BacktestResult with total_return, sharpe_ratio, max_drawdown, win_rate, total_trades.",
        },
        {
            "name": "pairs",
            "path": "/skills/pairs",
            "method": "POST",
            "description": "Pair trading analysis: correlation, spread, mean reversion signals between two stocks.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "stock_a": {
                        "type": "string",
                        "description": "First stock symbol, e.g. HDFCBANK",
                    },
                    "stock_b": {
                        "type": "string",
                        "description": "Second stock symbol, e.g. ICICIBANK",
                    },
                },
                "required": ["stock_a", "stock_b"],
            },
            "output_description": "PairAnalysis with correlation, spread_zscore, half_life, signal (LONG_A/LONG_B/NEUTRAL).",
        },
        {
            "name": "analyze",
            "path": "/skills/analyze",
            "method": "POST",
            "description": (
                "Full multi-agent analysis: 7 analysts (Technical, Fundamental, Options, "
                "News/Macro, Sentiment, Sector Rotation, Risk) debate in parallel, "
                "followed by bull/bear researcher debate and fund manager synthesis. "
                "Returns full text report + 3 trade plans (aggressive/neutral/conservative). "
                "NOTE: 8 LLM calls — expect 30–90 seconds."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock symbol, e.g. RELIANCE"},
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": ["symbol"],
            },
            "output_description": "report (full text), trade_plans (aggressive/neutral/conservative with entry/stop/target).",
        },
        {
            "name": "deep_analyze",
            "path": "/skills/deep_analyze",
            "method": "POST",
            "description": (
                "Deep analysis — every analyst uses AI (not rule-based Python). "
                "More thorough than analyze but significantly slower. "
                "NOTE: 11+ LLM calls — expect 3–8 minutes."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock symbol, e.g. INFY"},
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": ["symbol"],
            },
            "output_description": "report (full text with all analyst perspectives and synthesis).",
        },
        {
            "name": "chat",
            "path": "/skills/chat",
            "method": "POST",
            "description": (
                "Multi-turn AI chat with the trading agent. "
                "The agent has access to all market tools (quotes, technicals, fundamentals, "
                "options chain, FII/DII flows, news, portfolio) and calls them autonomously. "
                "Sessions are maintained by session_id — reuse the same ID to keep context."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "Your message or question to the trading agent.",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Session identifier for multi-turn context (default: 'default')",
                        "default": "default",
                    },
                },
                "required": ["message"],
            },
            "output_description": "response (agent reply text), session_id, history_length.",
        },
        {
            "name": "alerts_add",
            "path": "/skills/alerts/add",
            "method": "POST",
            "description": (
                "Create a price, technical, or conditional alert. "
                "Supply a webhook_url to get a POST callback when the alert fires — "
                "no polling needed. Alerts persist across server restarts."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock symbol, e.g. RELIANCE"},
                    "exchange": {"type": "string", "default": "NSE"},
                    "condition": {
                        "type": "string",
                        "description": "ABOVE | BELOW | CROSSES (price/technical alerts)",
                        "enum": ["ABOVE", "BELOW", "CROSSES"],
                    },
                    "threshold": {
                        "type": "number",
                        "description": "Price or indicator level to trigger at",
                    },
                    "indicator": {
                        "type": "string",
                        "description": "Technical indicator: RSI, MACD, ADX, ATR, SCORE (omit for price alert)",
                    },
                    "conditions": {
                        "type": "array",
                        "description": "List of conditions for AND logic (conditional alert)",
                        "items": {"type": "object"},
                    },
                    "webhook_url": {
                        "type": "string",
                        "description": "Optional URL to POST when alert triggers",
                    },
                },
                "required": ["symbol"],
            },
            "output_description": "Created Alert with id, alert_type, description, created_at.",
        },
        {
            "name": "alerts_list",
            "path": "/skills/alerts/list",
            "method": "POST",
            "description": "List all active (not yet triggered) alerts.",
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "output_description": "List of active Alert objects with id, type, symbol, condition, threshold.",
        },
        {
            "name": "alerts_remove",
            "path": "/skills/alerts/remove",
            "method": "POST",
            "description": "Remove an alert by its ID.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "alert_id": {
                        "type": "string",
                        "description": "Alert ID returned when the alert was created",
                    },
                },
                "required": ["alert_id"],
            },
            "output_description": "removed: true if the alert was found and deleted.",
        },
        {
            "name": "alerts_check",
            "path": "/skills/alerts/check",
            "method": "POST",
            "description": (
                "Manually evaluate all active alerts right now. "
                "Returns alerts that triggered during this call. "
                "Use this for polling-based agents. Prefer webhook_url for push-based agents."
            ),
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "output_description": "triggered (list of fired alerts), active_remaining (count still watching).",
        },
        {
            "name": "alerts_auto_list",
            "path": "/skills/alerts/auto/list",
            "method": "POST",
            "description": "List auto-detected real-time alerts (Gamma Blasts, Squeeze Breakouts, Circuit Warnings, SMC).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Max alerts to return (default 50)",
                    },
                    "alert_type": {
                        "type": "string",
                        "description": "Filter by GAMMA_BLAST, SQUEEZE_BREAKOUT, CIRCUIT_WARNING",
                    },
                    "stage": {
                        "type": "string",
                        "description": "Filter by EARLY_WARNING or IGNITED",
                    },
                    "segment": {
                        "type": "string",
                        "description": "Filter by FNO_INDEX, FNO_STOCK, EQUITY, COMMODITY, CURRENCY, or CRYPTO",
                    },
                    "vehicle": {
                        "type": "string",
                        "description": "Filter by NAKED_CALL, NAKED_PUT, HEDGED_SPREAD, RATIO_SPREAD, FUTURES, SPOT_CASH, or CRYPTO_SPOT",
                    },
                },
            },
            "output_description": "List of AutoAlert objects with quantitative proof metrics and actionable trade plans.",
        },
        {
            "name": "alerts_auto_scan",
            "path": "/skills/alerts/auto/scan_now",
            "method": "POST",
            "description": "Trigger an immediate diagnostic scan across all detectors and return fresh early-warning alerts.",
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "output_description": "newly_detected alerts, all_recent alerts, and total count.",
        },
        {
            "name": "chat_reset",
            "path": "/skills/chat/reset",
            "method": "POST",
            "description": "Clear the conversation history for a session and start fresh.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "default": "default"},
                },
                "required": [],
            },
            "output_description": "cleared: true when session history has been wiped.",
        },
        {
            "name": "morning_brief",
            "path": "/skills/morning_brief",
            "method": "POST",
            "description": (
                "Daily market brief: NIFTY/BANKNIFTY snapshot, FII/DII flows, "
                "top 5 news, market breadth (advance/decline), upcoming events. "
                "Fast — no LLM calls, pure data."
            ),
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": (
                "market_snapshot, institutional_flows, top_news, "
                "market_breadth, upcoming_events — all as structured JSON."
            ),
        },
        # ── Skills added post v1.0 (#125) ─────────────────────────────
        {
            "name": "iv_smile",
            "path": "/skills/iv_smile",
            "method": "POST",
            "description": (
                "Implied volatility smile curve across all strikes for a given expiry. "
                "Shows how IV varies by strike (skew). "
                "Fast — uses live options chain data, no LLM calls."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Underlying symbol, e.g. NIFTY or RELIANCE",
                    },
                    "expiry": {
                        "type": "string",
                        "description": "Expiry date in YYYY-MM-DD format. Omit for nearest expiry.",
                    },
                },
                "required": ["symbol"],
            },
            "output_description": (
                "rows: list of {strike, call_iv, put_iv, mid_iv} sorted by strike. "
                "symbol, expiry echoed back."
            ),
        },
        {
            "name": "gex",
            "path": "/skills/gex",
            "method": "POST",
            "description": (
                "Gamma Exposure (GEX) heatmap for an underlying (NIFTY, BANKNIFTY, or stocks). "
                "GEX shows where market makers must buy/sell to stay delta-neutral — "
                "high positive GEX = price magnet / dampener; high negative GEX = accelerant. "
                "Fast — no LLM calls."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Underlying symbol, e.g. NIFTY or BANKNIFTY",
                    },
                    "expiry": {
                        "type": "string",
                        "description": "Expiry date YYYY-MM-DD. Omit for nearest expiry.",
                    },
                },
                "required": ["symbol"],
            },
            "output_description": (
                "flip_point (price where GEX changes sign), "
                "gex_by_strike (list of {strike, gex}), "
                "total_gex, largest_call_wall, largest_put_wall."
            ),
        },
        {
            "name": "risk_report",
            "path": "/skills/risk_report",
            "method": "POST",
            "description": (
                "Full portfolio risk report: VaR (Value at Risk), volatility, "
                "concentration risk, sector exposure, and risk score. "
                "Requires a connected broker. Returns demo data if no broker connected."
            ),
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": (
                "var_1d (1-day Value at Risk), var_5d, portfolio_volatility, "
                "concentration_score, sector_weights, risk_score (0-100), "
                "recommendations list."
            ),
        },
        {
            "name": "strategy",
            "path": "/skills/strategy",
            "method": "POST",
            "description": (
                "Recommend ranked options strategies for a symbol and directional view. "
                "Returns strategies ranked by risk/reward, with entry, cost, max profit/loss. "
                "Requires live spot price — broker connection recommended."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Stock or index symbol, e.g. RELIANCE or NIFTY",
                    },
                    "view": {
                        "type": "string",
                        "description": "Directional view: BULLISH, BEARISH, or NEUTRAL",
                        "enum": ["BULLISH", "BEARISH", "NEUTRAL"],
                    },
                    "dte": {
                        "type": "integer",
                        "description": "Days to expiry preference (default: 30)",
                        "default": 30,
                    },
                    "capital": {
                        "type": "number",
                        "description": "Available capital in INR for sizing (optional)",
                    },
                },
                "required": ["symbol", "view"],
            },
            "output_description": (
                "strategies: list of {name, legs, max_profit, max_loss, breakeven, "
                "risk_reward, recommendation_score}. Sorted best-fit first."
            ),
        },
        {
            "name": "whatif",
            "path": "/skills/whatif",
            "method": "POST",
            "description": (
                "What-if scenario analysis on your live portfolio. "
                "Shows P&L impact of hypothetical market moves. "
                "Requires connected broker. Returns demo zeros if no broker."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "scenario": {
                        "type": "string",
                        "description": "Scenario type: 'market' (NIFTY move), 'stock' (single stock), 'custom' (multi-stock)",
                        "enum": ["market", "stock", "custom"],
                        "default": "market",
                    },
                    "symbol": {
                        "type": "string",
                        "description": "Stock symbol for 'stock' scenario",
                    },
                    "nifty_change": {
                        "type": "number",
                        "description": "NIFTY % change for 'market' scenario, e.g. -5.0",
                    },
                    "stock_change": {
                        "type": "number",
                        "description": "Stock % change for 'stock' scenario",
                    },
                    "custom_moves": {
                        "type": "object",
                        "description": "Dict of {SYMBOL: change_pct} for 'custom' scenario",
                    },
                },
                "required": [],
            },
            "output_description": (
                "For single scenario: pnl_impact, pct_change, positions_affected. "
                "If no scenario params, returns 3 standard scenarios: -5%, 0%, +5% NIFTY."
            ),
        },
        {
            "name": "greeks",
            "path": "/skills/greeks",
            "method": "POST",
            "description": (
                "Aggregated portfolio Greeks from live options positions: "
                "net delta, theta, vega, gamma — plus per-position breakdown. "
                "Requires broker connection. Returns zeros in demo mode."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Filter to a specific underlying (optional)",
                    },
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": [],
            },
            "output_description": (
                "net: {delta, theta, vega, gamma}, "
                "positions_with_greeks: per-position breakdown, "
                "by_underlying: aggregated by index/stock."
            ),
        },
        {
            "name": "oi",
            "path": "/skills/oi_profile",
            "method": "POST",
            "description": (
                "Open Interest profile for an underlying: per-strike call/put OI, "
                "PCR (Put-Call Ratio), max pain strike, resistance (max call OI), "
                "support (max put OI). Fast — no LLM calls."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Underlying symbol, e.g. NIFTY or BANKNIFTY",
                    },
                },
                "required": ["symbol"],
            },
            "output_description": (
                "pcr, max_pain, resistance_level, support_level, "
                "strikes: list of {strike, call_oi, put_oi, call_oi_change, put_oi_change}."
            ),
        },
        {
            "name": "scan",
            "path": "/skills/scan",
            "method": "POST",
            "description": (
                "Options market scanner across the F&O universe. "
                "Returns: high_iv stocks (IV rank > 60), unusual_oi strikes (OI change > 100%), "
                "high_put_writing stocks (PCR > 1.0). "
                "Pass filters.quick=true for faster scan on a smaller universe."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "scan_type": {
                        "type": "string",
                        "description": "Scan type — currently 'options' is supported",
                        "default": "options",
                    },
                    "filters": {
                        "type": "object",
                        "description": "Optional filters: {symbols: [...], quick: true}",
                    },
                },
                "required": [],
            },
            "output_description": (
                "high_iv: list of {symbol, iv_rank, iv_pct}, "
                "unusual_oi: list of {symbol, strike, oi_change_pct}, "
                "high_put_writing: list of {symbol, pcr}, "
                "summary: plain-text summary."
            ),
        },
        {
            "name": "patterns",
            "path": "/skills/patterns",
            "method": "POST",
            "description": (
                "Active India-specific market patterns (seasonal, calendar, event-driven). "
                "Each pattern has name, impact (BULLISH/BEARISH/VOLATILE/NEUTRAL), "
                "confidence %, description, and suggested action. No LLM calls."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Reserved for future per-symbol filtering (optional)",
                    },
                },
                "required": [],
            },
            "output_description": (
                "List of Pattern with name, impact, confidence, description, "
                "action, start_date, end_date (if seasonal)."
            ),
        },
        {
            "name": "delta_hedge",
            "path": "/skills/delta_hedge",
            "method": "POST",
            "description": (
                "Delta hedging suggestions for the current portfolio. "
                "Computes net portfolio delta and recommends futures/options positions "
                "to bring delta to neutral (zero). "
                "Requires broker connection."
            ),
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": (
                "current_delta, target_delta, gap, "
                "suggestions: list of {action, instrument, quantity, rationale}."
            ),
        },
        {
            "name": "drift",
            "path": "/skills/drift",
            "method": "POST",
            "description": (
                "Detect analyst accuracy drift over time from trade memory. "
                "Shows which analysts have been consistently right or wrong recently "
                "vs their historical average — useful for detecting when market regime changes."
            ),
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": (
                "overall_drift_score, analyst_drift: dict of {analyst_name: drift_pct}, "
                "regime_shift_detected (bool), recommendations."
            ),
        },
        {
            "name": "memory",
            "path": "/skills/memory",
            "method": "POST",
            "description": (
                "Trade memory stats and recent analyses. "
                "Shows all past analyses stored by the platform: symbol, verdict, "
                "confidence, outcome (if tracked), P&L."
            ),
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": (
                "stats: {total_analyses, win_rate, avg_confidence, by_verdict}, "
                "records: list of TradeRecord (symbol, verdict, confidence, outcome, pnl, timestamp)."
            ),
        },
        {
            "name": "memory_query",
            "path": "/skills/memory/query",
            "method": "POST",
            "description": (
                "Query trade memory with filters. "
                "Filter by symbol, verdict (BUY/SELL/HOLD), days_back, or limit. "
                "Useful for retrieving past analyses before making a new decision."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Filter to a specific symbol, e.g. INFY",
                    },
                    "verdict": {
                        "type": "string",
                        "description": "Filter by verdict: BUY, SELL, HOLD, STRONG_BUY, STRONG_SELL",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max records to return (default: 20)",
                        "default": 20,
                    },
                    "days_back": {
                        "type": "integer",
                        "description": "Only return analyses from the last N days",
                    },
                },
                "required": [],
            },
            "output_description": ("records: list of TradeRecord filtered by the given criteria."),
        },
        # ── Persona skills (#166) ──────────────────────────────────
        {
            "name": "persona",
            "path": "/skills/persona",
            "method": "POST",
            "description": (
                "Run a single named investor/quant persona analysis on a stock. "
                "Supports all 13 canonical personas plus F&O desk lenses. "
                "Uses deterministic rule-based fallback if no LLM is configured."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "persona_id": {
                        "type": "string",
                        "description": "Canonical Persona ID",
                        "enum": [
                            "buffett",
                            "munger",
                            "lynch",
                            "jhunjhunwala",
                            "kedia",
                            "minervini",
                            "wyckoff",
                            "oneil",
                            "taleb",
                            "simons",
                            "smc",
                            "forensic",
                            "soros",
                        ],
                    },
                    "symbol": {
                        "type": "string",
                        "description": "Stock symbol, e.g. RELIANCE or INFY",
                    },
                    "exchange": {
                        "type": "string",
                        "description": "Exchange: NSE (default) or BSE",
                        "default": "NSE",
                    },
                },
                "required": ["persona_id", "symbol"],
            },
            "output_description": (
                "PersonaSignal with: persona, verdict (STRONG_BUY/BUY/HOLD/SELL/STRONG_SELL), "
                "confidence (0-100), rationale (list of analysis points), key_metrics (dict)."
            ),
        },
        {
            "name": "debate",
            "path": "/skills/debate",
            "method": "POST",
            "description": (
                "Run all 13 named investor/quant personas on a stock and return consensus. "
                "Returns individual signals + consensus verdict + dissent summary. "
                "Uses deterministic fallback if no LLM configured."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Stock symbol, e.g. RELIANCE or INFY",
                    },
                    "exchange": {
                        "type": "string",
                        "description": "Exchange: NSE (default) or BSE",
                        "default": "NSE",
                    },
                },
                "required": ["symbol"],
            },
            "output_description": (
                "signals: list of PersonaSignal (one per persona), "
                "consensus: {verdict, buy_count, sell_count, hold_count, total, "
                "buy_personas, sell_personas, hold_personas}."
            ),
        },
        {
            "name": "portfolio_health",
            "path": "/skills/portfolio/health",
            "method": "POST",
            "description": "Audit portfolio health, concentration risk (HHI index), cash drag, and forensic accounting flags.",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": "PortfolioHealthAudit with total_net_worth, concentration_risk, HHI, allocation_pyramid, forensic_warnings, and recommendations.",
        },
        {
            "name": "tax_estimate",
            "path": "/skills/tax/estimate",
            "method": "POST",
            "description": "Estimate post-budget Indian capital gains tax (STCG 20%, LTCG 12.5% u/s 112A with ₹1.25L exemption, F&O business income).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "gross_pnl": {"type": "number", "description": "Gross P&L in INR"},
                    "holding_period_days": {"type": "integer", "default": 30},
                    "segment": {"type": "string", "default": "EQUITY_DELIVERY"},
                    "prior_accumulated_ltcg": {"type": "number", "default": 0.0},
                },
                "required": ["gross_pnl"],
            },
            "output_description": "CapitalGainsEstimate with gross_pnl, tax_type, estimated_tax, net_post_tax_pnl, and rules_applied.",
        },
        {
            "name": "tax_harvesting",
            "path": "/skills/tax/harvesting",
            "method": "POST",
            "description": "Identify tax-loss harvesting candidates across holdings to offset realized STCG before fiscal year-end.",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": "List of harvestable holdings with unrealized_loss, potential_stcg_tax_saved, and actionable recommendations.",
        },
        {
            "name": "defined_risk_spreads",
            "path": "/skills/options/defined_risk_spreads",
            "method": "POST",
            "description": "Construct defined-risk hedged options spreads (Bull Call Spread, Bear Put Spread, Bull Put Spread, Iron Condor).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "underlying": {
                        "type": "string",
                        "description": "Symbol e.g. NIFTY or RELIANCE",
                    },
                    "strategy": {
                        "type": "string",
                        "description": "BULL_CALL_SPREAD, BEAR_PUT_SPREAD, BULL_PUT_SPREAD, BEAR_CALL_SPREAD, or IRON_CONDOR",
                    },
                    "spot_price": {"type": "number"},
                    "iv": {"type": "number", "default": 0.15},
                    "dte": {"type": "integer", "default": 7},
                    "num_lots": {"type": "integer", "default": 1},
                },
                "required": ["underlying", "strategy"],
            },
            "output_description": "DefinedRiskSpread with legs, net_cashflow, max_profit, max_loss, risk_reward_ratio, breakevens, and margin required.",
        },
        {
            "name": "persona_council",
            "path": "/skills/persona/council",
            "method": "POST",
            "description": "Run a specialized council of research-framework lenses (Breakout, Options Sniper, Multibagger, Macro Regime) on a stock symbol.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock ticker e.g. 'RELIANCE'"},
                    "council": {
                        "type": "string",
                        "default": "breakout",
                        "description": "Council preset ('fno_desk', 'breakout', 'options_sniper', 'multibagger', 'macro_regime', 'core_value', 'commodity_macro', 'currency_macro')",
                    },
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": ["symbol"],
            },
            "output_description": "Consensus verdict, conviction score (0-100), and individual persona signals from the council.",
        },
        {
            "name": "persona_analyze",
            "path": "/skills/persona/analyze",
            "method": "POST",
            "description": "Analyze a stock through a selected research-framework lens (value, momentum, macro, forensic, quantitative, or market-structure).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock ticker e.g. 'TCS'"},
                    "persona_id": {
                        "type": "string",
                        "description": "Persona ID (buffett, forensic, jhunjhunwala, kedia, lynch, minervini, munger, oneil, simons, smc, soros, taleb, wyckoff)",
                        "enum": [
                            "buffett",
                            "forensic",
                            "jhunjhunwala",
                            "kedia",
                            "lynch",
                            "minervini",
                            "munger",
                            "oneil",
                            "simons",
                            "smc",
                            "soros",
                            "taleb",
                            "wyckoff",
                        ],
                    },
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": ["symbol", "persona_id"],
            },
            "output_description": "PersonaSignal with verdict, confidence, rationale checklist, and key metrics.",
        },
        {
            "name": "security_360",
            "path": "/skills/security_360",
            "method": "POST",
            "description": "Truthful multi-lens Security 360 snapshot (live quote, forensic accounting status, and deterministic methodology lenses without fabricated multiples).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "Instrument ticker e.g. RELIANCE or NIFTY",
                    },
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": ["symbol"],
            },
            "output_description": "Status-tagged quote, forensic_status, methodology_lenses, and decision.",
        },
        {
            "name": "gex_snapshot",
            "path": "/skills/gex_snapshot",
            "method": "POST",
            "description": "Live dealer Gamma Exposure (GEX), zero-gamma flip level, call/put OI walls, and net gamma regime snapshot.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "default": "NIFTY",
                        "description": "Underlying symbol",
                    },
                    "expiry": {"type": "string", "description": "Optional expiry YYYY-MM-DD"},
                },
                "required": [],
            },
            "output_description": "Net GEX, zero_gamma_level, major call/put walls, and availability status.",
        },
        {
            "name": "conviction_score",
            "path": "/skills/conviction_score",
            "method": "POST",
            "description": "Quantitative confluence conviction score and directional alignment for an underlying or contract.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock or index symbol"},
                    "direction": {"type": "string", "default": "BULLISH"},
                },
                "required": ["symbol"],
            },
            "output_description": "Total conviction score, qualification flag, and per-factor breakdown.",
        },
        {
            "name": "trade_plan",
            "path": "/skills/trade_plan",
            "method": "POST",
            "description": "Actionable trade blueprint with entry zone, invalidation SL, +2R/+4R targets, and no-chase boundary.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock or index symbol"},
                    "direction": {"type": "string", "default": "BULLISH"},
                },
                "required": ["symbol"],
            },
            "output_description": "Actionable trade blueprint with exact levels and risk-reward ratios.",
        },
        {
            "name": "whale_flows",
            "path": "/skills/whale_flows",
            "method": "POST",
            "description": "Track institutional block/bulk deals and high-conviction derivative flow anomalies.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Optional ticker filter"},
                },
                "required": [],
            },
            "output_description": "Institutional flow snapshot and anomalous size activity.",
        },
        {
            "name": "terminal_target_setup",
            "path": "/skills/terminal/target_setup",
            "method": "POST",
            "description": "ChartStudio sidecar target setup with Smart Money market structure and Volume Profile levels.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "default": "NIFTY"},
                    "timeframe": {"type": "string", "default": "15m"},
                },
                "required": [],
            },
            "output_description": "Market structure levels, POC/VAH/VAL volume profile, and live quote context.",
        },
        {
            "name": "market_structure",
            "path": "/skills/market_structure",
            "method": "POST",
            "description": "Smart Money Concepts (SMC) analysis: Break of Structure (BOS), CHoCH, Order Blocks, Fair Value Gaps, and Liquidity Sweeps.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock or index symbol"},
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": ["symbol"],
            },
            "output_description": "MarketStructureReport with active OBs, FVGs, liquidity pools, and directional bias.",
        },
        {
            "name": "volume_profile",
            "path": "/skills/volume_profile",
            "method": "POST",
            "description": "Volume Profile & Auction Market Theory levels: POC, Value Area High/Low (VAH/VAL), and HVN/LVN nodes.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Stock or index symbol"},
                    "exchange": {"type": "string", "default": "NSE"},
                },
                "required": ["symbol"],
            },
            "output_description": "POC, VAH, VAL, distribution shape, and LVN acceleration zones.",
        },
        {
            "name": "institutional_edge_radar",
            "path": "/skills/multibagger/institutional_edge_radar",
            "method": "POST",
            "description": "Institutional Edge Radar scanning high-conviction breakouts, VCP, sector tailwind, and F&O/delivery accumulation.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Optional specific ticker filter"},
                },
                "required": [],
            },
            "output_description": "Ranked institutional setups with forensic/RS confluence scores.",
        },
        {
            "name": "reconcile",
            "path": "/skills/reconcile",
            "method": "POST",
            "description": "Reconcile persisted internal execution ledger against live broker positions and funds (strict fail-honest contract).",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
            "output_description": "Reconciliation status (COMPLETE, PARTIAL, DISPUTED, or UNAVAILABLE) with discrepancies and audit hash.",
        },
        {
            "name": "execution_gate",
            "path": "/skills/execution_gate",
            "method": "POST",
            "description": "Evaluate an actionable alert or setup against pre-trade institutional execution gates and F&O option contract resolver.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Underlying symbol"},
                    "direction": {"type": "string", "default": "BULLISH"},
                },
                "required": ["symbol"],
            },
            "output_description": "Execution gate verdict, block/pass reasons, and resolved derivative blueprint.",
        },
        {
            "name": "scan_and_alert",
            "path": "/skills/scan_and_alert",
            "method": "POST",
            "description": "Run a targeted quantitative scan across candidate symbols and register qualifying institutional alerts.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbols": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional target tickers",
                    },
                },
                "required": [],
            },
            "output_description": "Evaluated candidates and newly registered alert IDs.",
        },
        {
            "name": "fyers_margin_check",
            "path": "/skills/fyers/margin-check",
            "method": "POST",
            "description": "Pre-flight SPAN/exposure margin and Apr-2026 statutory charges calculation via Fyers Multi-Order Margin API.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "orders": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Orders with symbol, qty, side, product_type, limit_price",
                    },
                },
                "required": ["orders"],
            },
            "output_description": "Required margin, available margin, shortfall, and statutory charges breakdown.",
        },
        {
            "name": "fyers_tbt_audit",
            "path": "/skills/fyers/tbt-audit",
            "method": "POST",
            "description": "Audit 50-level TBT order book liquidity, OBI-50, Fortress/Spoof walls, and sweep slippage for a contract.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {
                        "type": "string",
                        "description": "NSE/NFO symbol e.g. NIFTY26DECFUT",
                    },
                    "side": {"type": "string", "enum": ["BUY", "SELL"], "default": "BUY"},
                    "lot_size": {"type": "integer", "default": 65},
                },
                "required": ["symbol"],
            },
            "output_description": "50-depth liquidity audit, OBI-50, wall intel, and slippage verdict.",
        },
        {
            "name": "fyers_focus_shortlist",
            "path": "/skills/fyers_focus_shortlist",
            "method": "POST",
            "description": "Mission-partitioned Fyers Screener v3 F&O Focus Shortlist honoring active discovery policy.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "bucket": {"type": "string", "default": "intraday_movers"},
                    "top_n": {"type": "integer", "default": 25},
                    "force_refresh": {"type": "boolean", "default": False},
                },
                "required": [],
            },
            "output_description": "Provenance-tagged Screener v3 focus candidates and metrics.",
        },
        {
            "name": "fyers_telemetry",
            "path": "/skills/fyers_telemetry",
            "method": "POST",
            "description": "Fyers Prime RateGate budgets, 5-socket WS arbiter, 5,000-slot WS usage, and 15-slot TBT allocation.",
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "output_description": "Fyers capability readiness, quota headroom, and TBT slot status.",
        },
        {
            "name": "fyers_killswitch_status",
            "path": "/skills/fyers_killswitch_status",
            "method": "POST",
            "description": "Read-only check of Fyers account kill-switch status, open positions, and pending orders.",
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "output_description": "Read-only killswitch and account exposure diagnostic.",
        },
        {
            "name": "fyers_smart_orders",
            "path": "/skills/fyers_smart_orders",
            "method": "POST",
            "description": "Read-only audit of Fyers Smart Orderbook (Step, Limit, Peg, Trail, SIP orders).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "search": {"type": "string", "default": ""},
                    "page_no": {"type": "integer", "default": 1},
                    "page_size": {"type": "integer", "default": 25},
                },
                "required": [],
            },
            "output_description": "Filtered list of Fyers Smart Orders.",
        },
        {
            "name": "fyers_tx_audit",
            "path": "/skills/fyers_tx_audit",
            "method": "POST",
            "description": "Read-only Fyers Prime TX_AUX historical order and trade execution audit lookup (zero mutations).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "from_date": {"type": "string", "default": ""},
                    "to_date": {"type": "string", "default": ""},
                    "symbol": {"type": "string", "default": ""},
                    "page_no": {"type": "integer", "default": 1},
                    "page_size": {"type": "integer", "default": 100},
                },
                "required": [],
            },
            "output_description": "Read-only Fyers historical order and trade audit records.",
        },
        {
            "name": "iv_surface",
            "path": "/skills/iv_surface",
            "method": "POST",
            "description": "As-of option IV surface & VRP strategy envelope from TickWarehouse option-chain snapshots.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "default": "NIFTY"},
                    "date_str": {"type": "string", "default": ""},
                },
                "required": [],
            },
            "output_description": "Constant-tenor IV surface, VRP regime, and honest UNAVAILABLE status when absent.",
        },
        {
            "name": "fno_edge_brief",
            "path": "/skills/fno_edge_brief",
            "method": "POST",
            "description": "Causal multi-layer F&O desk confluence brief (Screener v3 + NFO TBT / BFO L2 + IV/VRP + Regime + Alerts).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"}},
                    "top_n": {"type": "integer", "default": 10},
                    "include_eod_screener": {"type": "boolean", "default": False},
                },
                "required": [],
            },
            "output_description": "Index-first F&O confluence brief with field-level provenance.",
        },
        {
            "name": "deployment_qualification",
            "path": "/skills/deployment_qualification",
            "method": "POST",
            "description": "Runtime git provenance, policy version, and effective-dated broker/venue qualification matrix.",
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "output_description": "Runtime revision and safety/venue qualification gates.",
        },
        {
            "name": "event_risk_shield",
            "path": "/skills/event_risk_shield",
            "method": "POST",
            "description": "Official-exchange compliance & event shield (NSE F&O ban/MWPL tier, settlement quarantine, Participant OI, RBI/NSE filings).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"}},
                    "include_network_calendar": {"type": "boolean", "default": False},
                },
                "required": [],
            },
            "output_description": "Per-symbol risk shield levels and market positioning context.",
        },
        {
            "name": "feed_watchdog",
            "path": "/skills/feed_watchdog",
            "method": "POST",
            "description": "Cross-feed outage & reference-price divergence check (Fyers Primary vs authenticated standby, never averaging or auto-switching).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "instruments": {"type": "array", "items": {"type": "string"}},
                    "divergence_bps_threshold": {"type": "number", "default": 25.0},
                },
                "required": [],
            },
            "output_description": "Per-instrument primary/standby prices, timestamps, and bps divergence.",
        },
    ],
}
