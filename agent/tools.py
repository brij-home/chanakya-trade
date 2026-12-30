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
                "description": self._tools[name]["description"],
                "input_schema": self._tools[name]["parameters"],
            }
            for name in sorted(self._tools)
            if self._tools[name].get("permission") != "deny" and (inc is None or name in inc)
        ]

    def openai_schema(self, include: list[str] | set[str] | None = None) -> list[dict]:
        inc = set(include) if include is not None else None
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": self._tools[name]["description"],
                    "parameters": self._tools[name]["parameters"],
                },
            }
            for name in sorted(self._tools)
            if self._tools[name].get("permission") != "deny" and (inc is None or name in inc)
        ]

    def search_tools(
        self,
        query: str,
        *,
        limit: int = 8,
        include_schema: bool = False,
        read_only_only: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Progressive tool discovery: rank matching tools without injecting all schemas
        into every LLM turn. Full ``parameters`` schema is returned only when requested.
        """
        import re as _re

        q_raw = str(query or "").strip().lower()
        tokens = [tok for tok in _re.split(r"[^a-z0-9_]+", q_raw) if tok]
        max_items = max(1, min(25, int(limit or 8)))
        ranked: list[tuple[int, str, dict[str, Any]]] = []

        for name in sorted(self._tools):
            meta = self._tools[name]
            if meta.get("permission") == "deny":
                continue
            if read_only_only and not meta.get("is_read_only", False):
                continue
            name_l = name.lower()
            desc_l = str(meta.get("description") or "").lower()
            score = 0
            if not tokens:
                score = 1
            else:
                if q_raw == name_l:
                    score += 100
                elif q_raw and q_raw in name_l:
                    score += 40
                for tok in tokens:
                    if tok in name_l:
                        score += 12
                    elif tok in desc_l:
                        score += 4
            if score <= 0:
                continue
            desc_raw = str(meta.get("description") or "").strip()
            entry: dict[str, Any] = {
                "name": name,
                "description": (desc_raw[:120] + "...") if len(desc_raw) > 123 else desc_raw,
                "is_read_only": bool(meta.get("is_read_only", False)),
                "permission": meta.get("permission", "auto"),
            }
            if include_schema:
                entry["parameters"] = meta.get("parameters", {})
            ranked.append((score, name, entry))

        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [item[2] for item in ranked[:max_items]]

    def invoke_tool(
        self,
        name: str,
        arguments: dict | None = None,
        approval_callback: Optional[Callable[[str, dict], bool]] = None,
    ) -> Any:
        """Execute a tool discovered via ``search_tools`` through the standard permission gate."""
        return self.execute(name, arguments or {}, approval_callback=approval_callback)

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

        if perm in ("ask", "confirm"):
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
        from concurrent.futures import as_completed
        from engine.shared_executors import get_io_executor

        safe = [tc for tc in tool_calls if self.is_concurrency_safe(tc["name"])]
        unsafe = [tc for tc in tool_calls if not self.is_concurrency_safe(tc["name"])]

        results: dict[str, Any] = {}

        # Run safe tools in parallel
        if safe:
            pool = get_io_executor()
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

        from agent.token_efficiency import compact_json_dumps

        # Rebuild in original order with compact JSON (orjson when available).
        return [
            {
                "type": "tool_result",
                "tool_use_id": tc["id"],
                "content": compact_json_dumps(results[tc["id"]]),
            }
            for tc in tool_calls
        ]

    @property
    def names(self) -> list[str]:
        return list(self._tools.keys())

    def scoped_names(self, domain: str) -> list[str]:
        """Return registered tool names belonging to a bounded domain scope (<= 25 tools)."""
        from agent.token_efficiency import DOMAIN_TOOL_SCOPES

        allowed = DOMAIN_TOOL_SCOPES.get(str(domain or "").lower().strip())
        if not allowed:
            return self.names[:25]
        return [name for name in self._tools if name in allowed]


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


# ── Signal ensemble helper (SSOT in agent.tool_groups_market) ────
from agent.tool_groups_market import _run_signal_ensemble  # noqa: E402,F401


# ── Tool builder ──────────────────────────────────────────────


def build_registry() -> ToolRegistry:
    """Create and populate the tool registry with all platform functions."""
    reg = ToolRegistry()

    from agent.tool_groups_alpha import register_alpha_tools
    from agent.tool_groups_execution import register_execution_tools
    from agent.tool_groups_fyers_ops import register_fyers_ops_tools
    from agent.tool_groups_market import register_market_tools
    from agent.tool_groups_quant import register_quant_tools

    register_market_tools(reg)
    register_quant_tools(reg)
    register_alpha_tools(reg)
    register_fyers_ops_tools(reg)
    register_execution_tools(reg)

    # Reversible observation memo reader (read-only, bounded LRU slice lookup).
    def _read_tool_memo(memo_id: str, offset: int = 0, max_chars: int = 4000) -> dict[str, Any]:
        from agent.token_efficiency import get_observation_memo_store

        return get_observation_memo_store().get(memo_id, offset=offset, max_chars=max_chars)

    reg.register(
        name="read_tool_memo",
        description=(
            "Read a slice of a previously compacted verbose tool output using its memo_id "
            "(e.g. memo_0001) without bloating earlier conversation turns."
        ),
        parameters={
            "type": "object",
            "properties": {
                "memo_id": {"type": "string", "description": "Memo handle such as memo_0001"},
                "offset": {
                    "type": "integer",
                    "description": "Start character offset",
                    "default": 0,
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Slice size (200-16000)",
                    "default": 4000,
                },
            },
            "required": ["memo_id"],
        },
        fn=_read_tool_memo,
        is_read_only=True,
        is_destructive=False,
        is_concurrency_safe=True,
        permission="auto",
    )

    def _discover_tools(
        query: str, limit: int = 8, include_schema: bool = False
    ) -> list[dict[str, Any]]:
        return reg.search_tools(
            query,
            limit=limit,
            include_schema=include_schema,
            read_only_only=False,
        )

    reg.register(
        name="discover_tools",
        description=(
            "Search registered tools by intent/keyword for progressive schema disclosure "
            "instead of loading all tool schemas on every turn."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keyword or intent (e.g. 'options gamma')",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max tools to return (1-25)",
                    "default": 8,
                },
                "include_schema": {
                    "type": "boolean",
                    "description": "Include parameter schema",
                    "default": False,
                },
            },
            "required": ["query"],
        },
        fn=_discover_tools,
        is_read_only=True,
        is_destructive=False,
        is_concurrency_safe=True,
        permission="auto",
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
    # Explicit default-deny allowlist: only verified read-only core tools are
    # auto-approved and exposed over read-only MCP unless explicitly registered
    # with is_read_only=True (and never is_destructive=True / permission="ask").
    _VERIFIED_READ_ONLY_TOOLS = frozenset(
        {
            "analyze_auction_profile",
            "analyze_darvas_box",
            "analyze_game_theory_traps",
            "analyze_market_structure",
            "analyze_mtf_three_candle",
            "analyze_multi_bar_cvd",
            "analyze_participant_positioning",
            "analyze_persona",
            "analyze_volume_profile",
            "audit_forensics",
            "audit_portfolio_health",
            "audit_position_lifecycle",
            "backtest_options",
            "backtest_user_strategy",
            "build_defined_risk_spread",
            "calculate_capital_gains_tax",
            "calculate_position_size",
            "calculate_span_margin",
            "check_feed_watchdog",
            "check_order_margin",
            "compute_dcf",
            "compute_greeks",
            "discover_tools",
            "find_similar_strategies",
            "fundamental_analyse",
            "fyers_market_status",
            "fyers_standard_screener",
            "get_bulk_block_deals",
            "get_daily_reference_levels",
            "get_delivery_accumulation",
            "get_deployment_qualification",
            "get_earnings_calendar",
            "get_event_risk_shield",
            "get_event_strategies",
            "get_execution_tco_summary",
            "get_expired_fno_contracts",
            "get_expired_fno_history",
            "get_fii_dii_data",
            "get_flow_intelligence",
            "get_fno_desk_edge_brief",
            "get_funds",
            "get_futures_chain",
            "get_fyers_depth_50",
            "get_fyers_focus_shortlist",
            "get_fyers_gtt_orders",
            "get_fyers_killswitch_status",
            "get_fyers_screener_config",
            "get_fyers_smart_orders",
            "get_fyers_tx_audit",
            "get_fyers_smartexit_triggers",
            "get_fyers_telemetry",
            "get_gex_analysis",
            "get_gift_nifty",
            "get_greeks_dashboard",
            "get_holdings",
            "get_incubation_radar",
            "get_institutional_catalysts",
            "get_iv_rank",
            "get_iv_surface_snapshot",
            "get_live_graduation_scorecard",
            "get_macro_snapshot",
            "get_market_breadth",
            "get_market_news",
            "get_market_snapshot",
            "get_max_pain",
            "get_most_active_stocks",
            "get_oi_profile",
            "get_options_chain",
            "get_orders",
            "get_pcr",
            "get_portfolio_greeks",
            "get_portfolio_sleeve_allocation",
            "get_positions",
            "get_pre_earnings_iv",
            "get_quote",
            "get_realized_volatility_rank",
            "get_sector_rotation_matrix",
            "get_sector_snapshot",
            "get_sentiment",
            "get_shareholding_pattern",
            "get_stock_macro_linkages",
            "get_stock_news",
            "get_stock_sector_alignment",
            "get_telemetry_red_report",
            "get_upcoming_events",
            "get_vix",
            "list_alerts",
            "list_user_strategies",
            "payoff_calculate",
            "predict_large_move_direction",
            "read_tool_memo",
            "run_backtest",
            "run_persona_council",
            "scan_multibagger_template",
            "scan_options",
            "scan_top_conviction_opportunities",
            "score_fundamentals",
            "signal_ensemble",
            "simulate_order_book_sweep",
            "suggest_delta_hedge",
            "suggest_tax_loss_harvesting",
            "technical_analyse",
            "web_search",
            "whatif_market_move",
            "whatif_stock_move",
        }
    )
    for name, tool in reg._tools.items():
        if name in _MUTATING_OR_DISPATCH_TOOLS:
            tool["is_read_only"] = False
            tool["is_concurrency_safe"] = False
            tool["is_destructive"] = bool(tool.get("is_destructive", False))
            tool["permission"] = "ask"
        elif tool.get("is_destructive") is True or tool.get("permission") == "ask":
            tool["is_read_only"] = False
            tool["is_concurrency_safe"] = False
            tool["permission"] = "ask"
        elif tool.get("is_read_only") is True or name in _VERIFIED_READ_ONLY_TOOLS:
            tool["is_read_only"] = True
            tool["is_concurrency_safe"] = True
            tool["is_destructive"] = False
            tool["permission"] = "auto"
        else:
            # Unknown/new tool without explicit read-only opt-in fails closed.
            tool["is_read_only"] = False
            tool["is_concurrency_safe"] = False
            tool["permission"] = "ask"

    # Auto-discover drop-in Python skills (skills/*.py & ~/.trading_platform/skills/)
    # after core permission tagging so external skills retain explicit safety flags.
    try:
        from engine.skill_loader import auto_register_skills

        auto_register_skills(reg, skip_existing=True)
    except Exception as exc_sk:
        logger.debug(f"[ToolRegistry] External skill auto-registration skipped: {exc_sk}")

    return reg


import threading as _threading

_SHARED_REGISTRY_LOCK = _threading.Lock()
_SHARED_REGISTRY: Optional[ToolRegistry] = None


def get_shared_tool_registry(*, refresh: bool = False) -> ToolRegistry:
    """Return process-wide cached ToolRegistry instance without rebuilding schemas per request."""
    global _SHARED_REGISTRY
    with _SHARED_REGISTRY_LOCK:
        if refresh or _SHARED_REGISTRY is None:
            _SHARED_REGISTRY = build_registry()
        return _SHARED_REGISTRY
