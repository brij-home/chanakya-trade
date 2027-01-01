"""Shared base models and canonical API envelopes for web.schemas."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict


class ExtensibleResponse(BaseModel):
    """Base model preserving additive fields consumed by macos-app/, MCP, and OpenClaw."""

    model_config = ConfigDict(extra="allow")


_ExtensibleResponse = ExtensibleResponse


class StandardApiEnvelope(ExtensibleResponse):
    status: str
    canonical_status: str
    as_of: str
    schema_version: str
    data: Any
    provenance: Optional[str] = None
    meta: Optional[dict[str, Any]] = None


class StandardErrorResponse(ExtensibleResponse):
    status: Literal["error"] = "error"
    canonical_status: Literal["ERROR"] = "ERROR"
    error_code: str
    message: str
    detail: Any = None
    incident_id: Optional[str] = None
    correlation_id: Optional[str] = None
    as_of: str
    timestamp: Optional[str] = None
    schema_version: str


class GenericStatusResponse(ExtensibleResponse):
    status: str
    data: Any = None
    message: Optional[str] = None


__all__ = [
    "ExtensibleResponse",
    "_ExtensibleResponse",
    "GenericStatusResponse",
    "StandardApiEnvelope",
    "StandardErrorResponse",
]
