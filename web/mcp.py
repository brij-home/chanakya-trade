"""
web/mcp.py
──────────
Model Context Protocol (MCP) Bridge for ChanakyaTrade.
Compliant with MCP specification (JSON-RPC 2.0, protocol version 2024-11-05).

Provides native discovery and execution of ChanakyaTrade quantitative tools,
market models, order book sweep simulators, and prompts for external agents:
  - Claude Desktop / Claude Code
  - Cursor & Windsurf
  - Google Antigravity (AGY) Agents
  - Custom LLM / Multi-Agent Frameworks

Supports Dual Transport:
  1. Stdio Transport:
     CLI invocation: python -m web.mcp (reads stdin, writes stdout)
  2. HTTP & SSE Transport:
     FastAPI endpoints mounted at /api/mcp
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import uuid
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from agent.tools import ToolRegistry, build_registry
from web.routers.common import require_localhost

logger = logging.getLogger("chanakya.web.mcp")

MCP_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_MCP_VERSIONS = ("2024-11-05", "2025-03-26")
MCP_SERVER_INFO = {
    "name": "chanakya-trade",
    "version": "1.1.0",
}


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
]


# ── Curated Institutional MCP Prompts ─────────────────────────────────────────

PROMPTS_REGISTRY = {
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
            {
                "name": "side",
                "description": "BUY or SELL",
                "required": False,
            },
            {
                "name": "quantity",
                "description": "Quantity to sweep",
                "required": False,
            },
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


# ── Core MCP Server Engine ────────────────────────────────────────────────────


class MCPServer:
    """Institutional-grade Model Context Protocol (MCP) engine."""

    def __init__(self, registry: Optional[ToolRegistry] = None) -> None:
        self.registry = registry or build_registry()
        self.protocol_version = MCP_PROTOCOL_VERSION
        self.server_info = MCP_SERVER_INFO
        self.sse_sessions: dict[str, asyncio.Queue] = {}
        self.streamable_sessions: dict[str, dict[str, Any]] = {}

    def get_tools_list(self) -> list[dict[str, Any]]:
        """Return tools formatted to MCP specification with safety annotations."""
        tools = []
        for name, t in self.registry._tools.items():
            if t.get("permission") == "deny":
                continue
            tools.append(
                {
                    "name": name,
                    "description": t.get("description", ""),
                    "inputSchema": t.get("parameters", {"type": "object", "properties": {}}),
                    "annotations": {
                        "readOnlyHint": bool(t.get("is_read_only", False)),
                        "destructiveHint": bool(t.get("is_destructive", False)),
                        "idempotentHint": bool(t.get("is_read_only", False)),
                    },
                }
            )
        return tools

    def get_resources_list(self) -> list[dict[str, Any]]:
        """Return read-only operational MCP resources."""
        return list(RESOURCES_REGISTRY)

    def read_resource(self, uri: str) -> dict[str, Any]:
        """Resolve a chanakya:// read-only operational resource URI."""
        if uri == "chanakya://system/mode":
            from config.discovery_policy import get_discovery_policy
            from engine.modes import get_trading_mode

            mode_info = get_trading_mode()
            ui_map = {"OBSERVE": "DEMO", "SIMULATE": "PAPER", "EXECUTE": "LIVE"}
            return {
                "mode": ui_map[mode_info.mode.value],
                "backend_mode": mode_info.mode.value,
                "discovery_policy": get_discovery_policy().to_dict(),
            }
        if uri == "chanakya://fyers/telemetry":
            return self.registry.execute("get_fyers_telemetry", {})
        if uri == "chanakya://fyers/focus":
            return self.registry.execute("get_fyers_focus_shortlist", {})
        if uri == "chanakya://fyers/edge-brief":
            return self.registry.execute("get_fno_desk_edge_brief", {})
        if uri == "chanakya://fyers/smart-orders":
            return self.registry.execute("get_fyers_smart_orders", {})
        if uri == "chanakya://system/qualification":
            return self.registry.execute("get_deployment_qualification", {})
        if uri.startswith("chanakya://options/iv-surface/"):
            sym = uri.rsplit("/", 1)[-1].strip().upper() or "NIFTY"
            return self.registry.execute("get_iv_surface_snapshot", {"symbol": sym})
        if uri == "chanakya://market/event-shield":
            return self.registry.execute("get_event_risk_shield", {})
        if uri == "chanakya://market/feed-watchdog":
            return self.registry.execute("check_feed_watchdog", {})
        if uri == "chanakya://alerts/auto":
            from engine.auto_alert_engine import get_auto_alert_engine

            eng = get_auto_alert_engine()
            alerts = [a.to_dict() if hasattr(a, "to_dict") else a for a in eng.get_alerts(limit=50)]
            return {"count": len(alerts), "alerts": alerts}
        if uri == "chanakya://execution/tco":
            return self.registry.execute("get_execution_tco_summary", {})
        if uri == "chanakya://telemetry/red-slos":
            return self.registry.execute("get_telemetry_red_report", {})
        if uri == "chanakya://portfolio/allocation":
            return self.registry.execute("get_portfolio_sleeve_allocation", {})
        if uri == "chanakya://system/graduation":
            return self.registry.execute("get_live_graduation_scorecard", {})
        if uri == "chanakya://portfolio/reconciliation":
            from brokers.session import get_execution_broker
            from engine.order_lifecycle import get_internal_ledger_snapshot
            from engine.reconciliation import reconcile_ledger

            brk = get_execution_broker()
            if not brk or getattr(brk, "_is_mock", False):
                return {"status": "UNAVAILABLE", "reason": "Live execution broker not connected"}
            try:
                pos_raw = brk.get_positions() or []
                funds_raw = brk.get_funds()
                prof = brk.get_profile() if hasattr(brk, "get_profile") else None
                account_id = (
                    str(
                        (prof.get("client_id") or prof.get("fy_id") or prof.get("account_id"))
                        if isinstance(prof, dict)
                        else getattr(prof, "client_id", None) or "UNKNOWN"
                    ).strip()
                    or "UNKNOWN"
                )
                internal = get_internal_ledger_snapshot(account_id)
                if internal is None:
                    return {
                        "status": "UNAVAILABLE",
                        "reason": f"No local opening-cash baseline or ledger for account {account_id}.",
                        "broker_account_id": account_id,
                    }
                broker_pos = [
                    {
                        "symbol": p.get("symbol") or p.get("tradingsymbol", "")
                        if isinstance(p, dict)
                        else getattr(p, "symbol", ""),
                        "qty": int(p.get("quantity", p.get("qty", 0)))
                        if isinstance(p, dict)
                        else int(getattr(p, "quantity", 0)),
                        "avg_price": float(p.get("average_price", p.get("avg_price", 0.0)))
                        if isinstance(p, dict)
                        else float(getattr(p, "avg_price", 0.0)),
                    }
                    for p in pos_raw
                ]
                broker_cash = (
                    float(funds_raw.get("available_cash", funds_raw.get("net", 0.0)))
                    if isinstance(funds_raw, dict)
                    else float(getattr(funds_raw, "available_cash", 0.0))
                )
                return reconcile_ledger(
                    internal_positions=internal["positions"],
                    broker_positions=broker_pos,
                    internal_cash=float(internal["cash"]),
                    broker_cash=broker_cash,
                    broker_name=account_id,
                ).to_dict()
            except Exception as exc:
                return {"status": "UNAVAILABLE", "reason": str(exc)}
        raise KeyError(f"Unknown resource URI: {uri}")

    def get_prompts_list(self) -> list[dict[str, Any]]:
        """Return prompts formatted to MCP specification."""
        prompts = []
        for p in PROMPTS_REGISTRY.values():
            prompts.append(
                {
                    "name": p["name"],
                    "description": p["description"],
                    "arguments": p.get("arguments", []),
                }
            )
        return prompts

    def handle_jsonrpc(self, req: dict[str, Any]) -> Optional[dict[str, Any]]:
        """
        Process a single JSON-RPC 2.0 message synchronously or offloaded.
        Returns a JSON-RPC response dict, or None for notifications.
        """
        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
            }

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        # 1. Notifications without id require no response
        if method == "notifications/initialized":
            logger.info("[MCP] Client initialized notification received")
            return None

        if method is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }

        # 2. Handshake / Lifecycle
        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or "").strip()
            negotiated = (
                client_ver if client_ver in SUPPORTED_MCP_VERSIONS else self.protocol_version
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "prompts": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": self.server_info,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        # 3. Tools Discovery
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self.get_tools_list()},
            }

        # 4. Tools Execution
        if method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments") or {}

            if not tool_name or not isinstance(tool_name, str):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid params: 'name' is required and must be a string",
                    },
                }

            tool_meta = getattr(self.registry, "_tools", {}).get(tool_name)
            if tool_meta is not None and (
                not tool_meta.get("is_read_only", False)
                or tool_meta.get("is_destructive", False)
                or tool_meta.get("permission", "auto") != "auto"
            ):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32003,
                        "message": f"Permission denied: MCP endpoint strictly blocks non-read-only tool '{tool_name}'.",
                    },
                }

            try:
                res = self.registry.execute(tool_name, tool_args)
                is_err = False
                err_text = ""

                if isinstance(res, dict) and "error" in res:
                    is_err = True
                    err_text = str(res["error"])
                    if "trace" in res:
                        err_text += f"\nTraceback:\n{res['trace']}"
                    text_content = err_text
                else:
                    if isinstance(res, (dict, list)):
                        text_content = json.dumps(res, indent=2, default=str)
                    else:
                        text_content = str(res)

                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": text_content,
                            }
                        ],
                        "isError": is_err,
                    },
                }
            except Exception as exc:
                logger.error(
                    f"[MCP] Execution failure for tool '{tool_name}': {exc}", exc_info=True
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": f"Tool execution exception: {str(exc)}",
                            }
                        ],
                        "isError": True,
                    },
                }

        # 5. Prompts Discovery
        if method == "prompts/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"prompts": self.get_prompts_list()},
            }

        if method == "prompts/get":
            prompt_name = params.get("name")
            prompt_def = PROMPTS_REGISTRY.get(prompt_name)
            if not prompt_def:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Prompt not found: {prompt_name}"},
                }

            prompt_args = params.get("arguments") or {}
            # Format arguments into messages
            formatted_messages = []
            for msg in prompt_def.get("messages", []):
                text = msg.get("content", {}).get("text", "")
                for k, v in prompt_args.items():
                    text = text.replace(f"{{{k}}}", str(v))
                formatted_messages.append(
                    {
                        "role": msg.get("role", "user"),
                        "content": {"type": "text", "text": text},
                    }
                )

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "description": prompt_def["description"],
                    "messages": formatted_messages,
                },
            }

        # 6. Resources Discovery & Read
        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"resources": self.get_resources_list()},
            }

        if method == "resources/read":
            uri = params.get("uri")
            if not uri or not isinstance(uri, str):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: 'uri' is required"},
                }
            try:
                data = self.read_resource(uri)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": uri,
                                "mimeType": "application/json",
                                "text": json.dumps(data, indent=2, default=str),
                            }
                        ]
                    },
                }
            except KeyError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": str(exc)},
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": f"Resource read failed: {exc}"},
                }

        # Unknown method
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def handle_message_str(self, line: str) -> Optional[str]:
        """Parse raw text line as JSON-RPC, process, and return serialized response."""
        line = line.strip()
        if not line:
            return None
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {str(exc)}"},
                }
            )

        if isinstance(req, list):
            # Batch request
            responses = []
            for item in req:
                resp = self.handle_jsonrpc(item)
                if resp is not None:
                    responses.append(resp)
            return json.dumps(responses) if responses else None

        resp = self.handle_jsonrpc(req)
        return json.dumps(resp) if resp is not None else None

    def run_stdio(self) -> None:
        """Run standard I/O loop for Claude Desktop / Cursor / CLI agents."""
        # Ensure utf-8 I/O
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")

        # Stderr logging to keep stdout strictly for JSON-RPC
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            stream=sys.stderr,
        )
        logger.info("[MCP] Starting ChanakyaTrade MCP Server in stdio mode...")

        try:
            for line in sys.stdin:
                output = self.handle_message_str(line)
                if output:
                    sys.stdout.write(output + "\n")
                    sys.stdout.flush()
        except KeyboardInterrupt:
            logger.info("[MCP] Stdio loop terminated by user")
        except Exception as exc:
            logger.error(f"[MCP] Stdio loop encountered fatal error: {exc}", exc_info=True)


# ── Global Server Singleton & FastAPI Router ──────────────────────────────────

mcp_server = MCPServer()
mcp_router = APIRouter(prefix="/api/mcp", tags=["Model Context Protocol (MCP)"])


@mcp_router.get("", summary="MCP Server Capabilities & Streamable HTTP SSE")
async def get_mcp_metadata(request: Request):
    """Inspect MCP protocol capabilities or open Streamable HTTP SSE stream."""
    require_localhost(request)
    accept = (request.headers.get("accept") or "").lower()
    if "text/event-stream" in accept:
        session_id = request.headers.get("mcp-session-id") or str(uuid.uuid4())
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        mcp_server.sse_sessions[session_id] = queue
        mcp_server.streamable_sessions.setdefault(
            session_id, {"created_at": asyncio.get_event_loop().time()}
        )

        async def streamable_events():
            try:
                while True:
                    try:
                        data = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"event: message\ndata: {json.dumps(data)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            finally:
                mcp_server.sse_sessions.pop(session_id, None)

        return StreamingResponse(
            streamable_events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "Mcp-Session-Id": session_id,
            },
        )

    return {
        "status": "online",
        "protocolVersion": mcp_server.protocol_version,
        "supportedProtocolVersions": list(SUPPORTED_MCP_VERSIONS),
        "serverInfo": mcp_server.server_info,
        "toolCount": len(mcp_server.get_tools_list()),
        "promptCount": len(mcp_server.get_prompts_list()),
        "resourceCount": len(mcp_server.get_resources_list()),
        "endpoints": {
            "jsonrpc_http": "/api/mcp",
            "streamable_http": "/api/mcp",
            "sse_stream": "/api/mcp/sse",
            "messages": "/api/mcp/messages",
        },
    }


@mcp_router.post("", summary="MCP JSON-RPC & Streamable HTTP Endpoint")
async def post_mcp_jsonrpc(request: Request):
    """Direct HTTP JSON-RPC 2.0 & MCP Streamable HTTP processor for single or batch requests."""
    require_localhost(request)
    try:
        body = await request.json()
    except Exception as exc:
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {str(exc)}"},
            },
        )

    req_session_id = (request.headers.get("mcp-session-id") or "").strip()
    is_initialize = isinstance(body, dict) and body.get("method") == "initialize"
    if (
        req_session_id
        and not is_initialize
        and req_session_id not in mcp_server.streamable_sessions
    ):
        return JSONResponse(
            status_code=404,
            content={
                "jsonrpc": "2.0",
                "id": body.get("id") if isinstance(body, dict) else None,
                "error": {"code": -32001, "message": "Invalid or expired Mcp-Session-Id"},
            },
        )

    resp_headers: dict[str, str] = {}
    if is_initialize:
        new_sid = req_session_id or str(uuid.uuid4())
        mcp_server.streamable_sessions[new_sid] = {"protocolVersion": mcp_server.protocol_version}
        resp_headers["Mcp-Session-Id"] = new_sid
    elif req_session_id:
        resp_headers["Mcp-Session-Id"] = req_session_id

    if isinstance(body, list):
        # Process batch concurrently / offloaded
        results = await asyncio.gather(
            *[asyncio.to_thread(mcp_server.handle_jsonrpc, req) for req in body]
        )
        responses = [r for r in results if r is not None]
        return JSONResponse(content=responses if responses else {}, headers=resp_headers)

    resp = await asyncio.to_thread(mcp_server.handle_jsonrpc, body)
    if resp is None:
        return JSONResponse(status_code=204, content=None, headers=resp_headers)
    return JSONResponse(content=resp, headers=resp_headers)


@mcp_router.delete("", summary="Close MCP Streamable HTTP Session")
async def delete_mcp_session(request: Request):
    """Terminate an active MCP Streamable HTTP session."""
    require_localhost(request)
    session_id = (request.headers.get("mcp-session-id") or "").strip()
    if not session_id or session_id not in mcp_server.streamable_sessions:
        raise HTTPException(status_code=404, detail="Invalid or expired Mcp-Session-Id")
    mcp_server.streamable_sessions.pop(session_id, None)
    mcp_server.sse_sessions.pop(session_id, None)
    return JSONResponse(status_code=200, content={"status": "closed", "session_id": session_id})


@mcp_router.get("/sse", summary="MCP Server-Sent Events Stream")
async def mcp_sse_endpoint(request: Request):
    """MCP SSE Transport connection establishing bidirectional session."""
    require_localhost(request)
    session_id = str(uuid.uuid4())
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    mcp_server.sse_sessions[session_id] = queue
    logger.info(f"[MCP] SSE client connected (session_id={session_id})")

    async def event_generator():
        # First event informs client of the message dispatch URL
        endpoint_url = f"/api/mcp/messages?session_id={session_id}"
        yield f"event: endpoint\ndata: {endpoint_url}\n\n"

        try:
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: message\ndata: {json.dumps(data)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            mcp_server.sse_sessions.pop(session_id, None)
            logger.info(f"[MCP] SSE client disconnected (session_id={session_id})")

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@mcp_router.post("/messages", summary="MCP SSE Session Message Dispatcher")
async def mcp_post_message(
    request: Request,
    session_id: str = Query(..., description="Active MCP session ID from SSE"),
):
    """Dispatches a JSON-RPC request to an active SSE session."""
    require_localhost(request)
    session_queue = mcp_server.sse_sessions.get(session_id)
    if not session_queue:
        raise HTTPException(status_code=404, detail="Invalid or expired MCP session ID")

    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}")

    resp = await asyncio.to_thread(mcp_server.handle_jsonrpc, body)
    if resp is not None:
        try:
            session_queue.put_nowait(resp)
        except asyncio.QueueFull:
            logger.warning(f"[MCP] Queue full for session {session_id}, dropping response")

    return JSONResponse(status_code=202, content={"status": "accepted"})


if __name__ == "__main__":
    mcp_server.run_stdio()
