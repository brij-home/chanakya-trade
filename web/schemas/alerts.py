"""Alerts, preferences, destinations, and detector circuit-breaker response schemas."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import Field

from web.schemas.common import ExtensibleResponse


class AutoAlertsListResponse(ExtensibleResponse):
    status: str
    data: list[dict[str, Any]] = Field(default_factory=list)


class AlertPreferencesResponse(ExtensibleResponse):
    status: str
    data: dict[str, Any] = Field(default_factory=dict)


class TelegramDestinationsResponse(ExtensibleResponse):
    status: str
    data: Any = None


class CircuitBreakersStatusResponse(ExtensibleResponse):
    status: str
    detectors: Any = None


class EodSessionScorecardResponse(ExtensibleResponse):
    session_date: Optional[str] = None
    total_alerts: Optional[int] = None
    wins: Optional[int] = None
    losses: Optional[int] = None
    unfulfilled: Optional[int] = None
    active_swings: Optional[int] = None
    win_rate_pct: Optional[float] = None
    profit_factor: Optional[float] = None
    net_realized_r: Optional[float] = None
    winsorized_net_r: Optional[float] = None
    median_r: Optional[float] = None
    avg_win_r: Optional[float] = None
    avg_loss_r: Optional[float] = None
    expectancy_r: Optional[float] = None
    outlier_count_ge_5r: Optional[int] = None
    outlier_alerts: list[Any] = Field(default_factory=list)
    skipped_mock_alerts: Optional[int] = None
    r_provenance: Optional[str] = None


__all__ = [
    "AlertPreferencesResponse",
    "AutoAlertsListResponse",
    "CircuitBreakersStatusResponse",
    "EodSessionScorecardResponse",
    "TelegramDestinationsResponse",
]
