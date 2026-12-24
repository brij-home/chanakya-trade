"""Wave 1 Single Capability Registry for read-only Fyers & Desk capabilities.

Declares canonical tool, MCP URI, OpenClaw skill, and REST/skills paths once so
automated contract tests catch any surface parity drift immediately.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CapabilitySpec:
    skill_name: str
    tool_name: str
    skill_path: str
    mcp_uri: str | None = None
    read_only: bool = True


CORE_READ_ONLY_CAPABILITIES: tuple[CapabilitySpec, ...] = (
    CapabilitySpec(
        skill_name="fyers_focus_shortlist",
        tool_name="get_fyers_focus_shortlist",
        skill_path="/skills/fyers_focus_shortlist",
        mcp_uri="chanakya://fyers/focus",
    ),
    CapabilitySpec(
        skill_name="fyers_telemetry",
        tool_name="get_fyers_telemetry",
        skill_path="/skills/fyers_telemetry",
        mcp_uri="chanakya://fyers/telemetry",
    ),
    CapabilitySpec(
        skill_name="fyers_killswitch_status",
        tool_name="get_fyers_killswitch_status",
        skill_path="/skills/fyers_killswitch_status",
        mcp_uri=None,
    ),
    CapabilitySpec(
        skill_name="fyers_smart_orders",
        tool_name="get_fyers_smart_orders",
        skill_path="/skills/fyers_smart_orders",
        mcp_uri="chanakya://fyers/smart-orders",
    ),
    CapabilitySpec(
        skill_name="fyers_tx_audit",
        tool_name="get_fyers_tx_audit",
        skill_path="/skills/fyers_tx_audit",
        mcp_uri="chanakya://fyers/tx-audit",
    ),
    CapabilitySpec(
        skill_name="iv_surface",
        tool_name="get_iv_surface_snapshot",
        skill_path="/skills/iv_surface",
        mcp_uri="chanakya://options/iv-surface/",
    ),
    CapabilitySpec(
        skill_name="fno_edge_brief",
        tool_name="get_fno_desk_edge_brief",
        skill_path="/skills/fno_edge_brief",
        mcp_uri="chanakya://fyers/edge-brief",
    ),
    CapabilitySpec(
        skill_name="deployment_qualification",
        tool_name="get_deployment_qualification",
        skill_path="/skills/deployment_qualification",
        mcp_uri="chanakya://system/qualification",
    ),
    CapabilitySpec(
        skill_name="event_risk_shield",
        tool_name="get_event_risk_shield",
        skill_path="/skills/event_risk_shield",
        mcp_uri="chanakya://market/event-shield",
    ),
    CapabilitySpec(
        skill_name="feed_watchdog",
        tool_name="check_feed_watchdog",
        skill_path="/skills/feed_watchdog",
        mcp_uri="chanakya://market/feed-watchdog",
    ),
)
