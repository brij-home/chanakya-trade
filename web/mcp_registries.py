"""
web/mcp_registries.py
─────────────────────
Read-only MCP operational Resources & Prompts registries extracted from ``web/mcp.py``.
"""

from __future__ import annotations

from typing import Any

RESOURCES_REGISTRY: list[dict[str, Any]] = [
    {
        "uri": "chanakya://system/mode",
        "name": "System Operating Mode & Discovery Policy",
        "description": "Authoritative trading mode (DEMO/PAPER/LIVE) and active discovery policy profile (INDEX_GG4_DESK/INDEX_SCREENER_DESK/FNO_ONLY/FNO_PRIORITY/BALANCED).",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://fyers/telemetry",
        "name": "Fyers Prime Telemetry (RateGate, WS & TBT)",
        "description": "Live RateGate DATA/TX quota utilization, WebSocket 5,000-slot usage, and 15-slot 50-level TBT allocation.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://fyers/focus",
        "name": "Fyers Screener v3 Focus Shortlist",
        "description": "Live mission-partitioned F&O/MCX Focus Shortlist (movers, derivatives OI leaders, coils, options flow).",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://fyers/edge-brief",
        "name": "Causal Multi-Layer F&O Edge Brief",
        "description": "Unified F&O confluence brief combining Screener v3, NFO TBT / BFO L2 capability, as-of IV/VRP, session/VIX regime, and active alerts.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://fyers/smart-orders",
        "name": "Fyers Smart Orderbook (Read-Only)",
        "description": "Read-only audit of active Fyers Smart Orders (Step, Limit, Peg, Trail, SIP).",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://system/qualification",
        "name": "Runtime Revision & Venue Qualification Matrix",
        "description": "P4 control-plane snapshot: loaded git revision, safety blocks, and effective-dated broker/venue/order-type qualification.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://options/iv-surface/NIFTY",
        "name": "NIFTY As-Of IV Surface & VRP Envelope",
        "description": "As-of NIFTY option IV surface & VRP guidance from TickWarehouse snapshots (UNAVAILABLE when absent).",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://market/event-shield",
        "name": "Official Exchange Event & Regulatory Risk Shield",
        "description": "NSE F&O Ban/MWPL tier, physical-delivery quarantine, Participant OI, and official exchange/RBI events.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://market/feed-watchdog",
        "name": "Primary vs Standby Cross-Feed Watchdog",
        "description": "Read-only reference-price divergence & outage probe comparing Fyers Primary against authenticated standby.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://alerts/auto",
        "name": "Active Auto-Alerts",
        "description": "Current STALK/PRIMED/IGNITED F&O alerts from AutoAlertEngine.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://portfolio/reconciliation",
        "name": "Broker vs Internal Ledger Reconciliation",
        "description": "Truthful broker-vs-ledger reconciliation status (UNAVAILABLE when disconnected).",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://execution/tco",
        "name": "Execution Implementation Shortfall & TCO Audit",
        "description": "Read-only post-trade slippage bps, Fyers Prime brokerage, and statutory charge attribution.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://telemetry/red-slos",
        "name": "RED Metrics, Queue-Age & SLO Health",
        "description": "Rate/Error/Duration percentiles per journey & provider, queue-age alerts, and readiness probes.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://portfolio/allocation",
        "name": "Multi-Sleeve Portfolio Capital Allocation & MTM Lock",
        "description": "Read-only deterministic sleeve risk-parity weights, ZERO_FUTURES_POLICY guard, and MTM profit-lock status.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://system/graduation",
        "name": "Paper-to-Live Graduation Readiness Scorecard",
        "description": "Read-only quantitative graduation scorecard across OMS, reconciliation, TCO slippage, SEBI preflight, and telemetry.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://analytics/edge-playbook",
        "name": "Empirical Trader Edge Playbook & Tier Governance",
        "description": "Read-only detector tiers (CORE_EDGE/PROBATION/SHADOW_QUARANTINE), midday chop shield status, reverse-payoff warnings, and slippage tax audit.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://alpha/vol-core",
        "name": "Post-Close Vol-Managed ETF Core Weights",
        "description": "Read-only causal vol-managed core allocation snapshots (GLOBAL_4 and DOMESTIC_3).",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://alpha/delivery-panic",
        "name": "Official NSE UDiFF Delivery Panic & Churn Veto Scan",
        "description": "Read-only post-close delivery z-score panic bounce candidates and low-delivery churn vetoes.",
        "mimeType": "application/json",
    },
    {
        "uri": "chanakya://alpha/uptrend-panic",
        "name": "Post-Close F&O Uptrend Panic Reversal Scan",
        "description": "Read-only causal FLUSH_Z3 <= -2.5 above lagged SMA(200) F&O stock setups with compliance tags.",
        "mimeType": "application/json",
    },
]

PROMPTS_REGISTRY: dict[str, dict[str, Any]] = {
    "market_morning_briefing": {
        "name": "market_morning_briefing",
        "description": (
            "Comprehensive morning quant market briefing on Indian benchmark indices "
            "(Nifty 50, Bank Nifty, Sensex), GIFT Nifty sentiment, and institutional FII/DII flows."
        ),
        "arguments": [],
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": (
                        "Generate a pre-market institutional briefing for Indian markets. "
                        "Query live benchmark quotes, GIFT Nifty premium/discount, institutional FII/DII "
                        "net flows, and sector rotation momentum. Formulate key support/resistance zones "
                        "and actionable trading blueprints."
                    ),
                },
            }
        ],
    },
    "simulate_order_book_sweep": {
        "name": "simulate_order_book_sweep",
        "description": (
            "Simulate aggressive market sweep through 50-depth L3 order book, calculating "
            "exact sweep VWAP, basis-point slippage, consumed levels, and market impact."
        ),
        "arguments": [
            {
                "name": "symbol",
                "description": "Stock or derivative ticker, e.g. RELIANCE, NIFTY",
                "required": True,
            },
            {"name": "side", "description": "BUY or SELL", "required": False},
            {"name": "quantity", "description": "Quantity to sweep", "required": False},
        ],
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": (
                        "Audit order book depth up to 50 levels for {symbol}. "
                        "Simulate a {side} sweep of {quantity} units and determine whether "
                        "slippage exceeds institutional tolerance."
                    ),
                },
            }
        ],
    },
    "forensic_accounting_audit": {
        "name": "forensic_accounting_audit",
        "description": (
            "Deep forensic accounting and bankruptcy solvency audit using Beneish M-Score, "
            "Altman Z-Score, and Piotroski F-Score."
        ),
        "arguments": [
            {
                "name": "symbol",
                "description": "NSE listed stock ticker, e.g. TRENT, INFY",
                "required": True,
            }
        ],
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": (
                        "Execute an institutional forensic audit on {symbol}. Calculate Beneish M-Score "
                        "for earnings manipulation risk, Altman Z-Score for bankruptcy distress, and "
                        "Piotroski F-Score for financial health."
                    ),
                },
            }
        ],
    },
    "supercharge_strategy": {
        "name": "supercharge_strategy",
        "description": (
            "Multi-agent 12-seat specialist strategist council review of backtested strategy, "
            "evaluating Sharpe, Sortino, max drawdown, and applying anti-overfitting vetoes."
        ),
        "arguments": [
            {
                "name": "strategy_name",
                "description": "Strategy identifier or baseline name",
                "required": True,
            }
        ],
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": (
                        "Convene the 12-seat strategist council to analyze strategy '{strategy_name}'. "
                        "Evaluate performance, risk parameters, execution friction, and run the 4 binding "
                        "veto gates against ruin risk."
                    ),
                },
            }
        ],
    },
    "fno_edge_confluence_brief": {
        "name": "fno_edge_confluence_brief",
        "description": (
            "Synthesize an institutional NSE/BSE F&O desk confluence brief combining Screener v3, "
            "50-depth TBT / BFO L2 capability, as-of IV/VRP envelope, live VIX regime, and active alerts."
        ),
        "arguments": [
            {
                "name": "symbol",
                "description": "Optional F&O root symbol, e.g. NIFTY, BANKNIFTY, SENSEX, RELIANCE",
                "required": False,
            }
        ],
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": (
                        "Run `get_fno_desk_edge_brief` (and `get_fyers_telemetry` / `get_deployment_qualification` "
                        "if needed) for {symbol}. Report exact provenance per layer (LIVE vs UNAVAILABLE), "
                        "never invent VIX or IV rank, and prioritize NSE/BSE index options first."
                    ),
                },
            }
        ],
    },
    "index_options_regime_audit": {
        "name": "index_options_regime_audit",
        "description": (
            "Audit index-options regime, live VIX availability, as-of IV surface / VRP bias, "
            "and SPAN margin for a proposed defined-risk option spread."
        ),
        "arguments": [
            {
                "name": "symbol",
                "description": "Index symbol, e.g. NIFTY, BANKNIFTY, SENSEX",
                "required": True,
            }
        ],
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": (
                        "Inspect `get_iv_surface_snapshot`, `get_options_chain`, `get_fyers_depth_50` "
                        "(for NSE/NFO only), and `get_deployment_qualification` for {symbol}. "
                        "Summarize whether evidence supports directional or spread structures."
                    ),
                },
            }
        ],
    },
}
