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
        import json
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
            tool["permission"] = "ask"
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
