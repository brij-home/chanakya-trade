"""Market intelligence, options, and analytics response schemas."""

from __future__ import annotations

from typing import Any, Optional

from web.schemas.common import ExtensibleResponse


class ExpectancyReportResponse(ExtensibleResponse):
    status: str
    data: dict[str, Any]


class MarketRrgResponse(ExtensibleResponse):
    status: Optional[str] = None
    sectors: list[Any] = []
    leading_sectors: list[str] = []
    improving_sectors: list[str] = []
    lagging_sectors: list[str] = []
    weakening_sectors: list[str] = []
    directional_constituents: Optional[dict[str, Any]] = None


class EdgePlaybookResponse(ExtensibleResponse):
    status: Optional[str] = None
    data: Optional[dict[str, Any]] = None


class IndexInternalsResponse(ExtensibleResponse):
    status: str
    data: Optional[dict[str, Any]] = None


class CoilingSqueezesResponse(ExtensibleResponse):
    status: str
    total_coiling: int = 0
    candidates: list[Any] = []
    generated_at: Optional[str] = None


class CalibrationMetricsResponse(ExtensibleResponse):
    status: str
    version: Optional[str] = None
    generated_at: Optional[str] = None
    provenance: Optional[str] = None
    indices: Optional[dict[str, Any]] = None
    fno_stock_count: Optional[int] = None
    coiling_squeezes_count: Optional[int] = None
    message: Optional[str] = None


class CalibrationStatusResponse(ExtensibleResponse):
    status: str
    data: Optional[dict[str, Any]] = None
    is_stale: Optional[bool] = None


class PortfolioSnapshotResponse(ExtensibleResponse):
    brokers: list[Any] = []
    source: Optional[str] = None
    has_paper: Optional[bool] = None
    funds: Optional[dict[str, Any]] = None
    holdings: list[Any] = []
    positions: list[Any] = []
    total_pnl: Optional[float] = None
    holding_count: Optional[int] = None
    position_count: Optional[int] = None


class BrokerStatusSummaryResponse(ExtensibleResponse):
    brokers: Optional[dict[str, Any]] = None
    authenticated_count: Optional[int] = None


class CacheStatsResponse(ExtensibleResponse):
    entries: Optional[int] = None
    size_bytes: Optional[int] = None


class WarehouseStatsResponse(ExtensibleResponse):
    status: Optional[str] = None
    total_files: Optional[int] = None
    total_mb: Optional[float] = None


class SmtDivergencesResponse(ExtensibleResponse):
    status: Optional[str] = None
    divergences: Optional[Any] = None


class SymbolConfluenceResponse(ExtensibleResponse):
    status: str
    symbol: Optional[str] = None
    direction: Optional[str] = None
    total_score: Optional[float] = None
    is_qualified: Optional[bool] = None
    headline: Optional[str] = None
    summary: Optional[str] = None
    pullback_plan: Optional[dict[str, Any]] = None
    factors: list[Any] = []


class HierarchicalMarketContextResponse(ExtensibleResponse):
    status: str
    symbol: Optional[str] = None
    exchange: Optional[str] = None
    market_context_3cs: Optional[dict[str, Any]] = None


class PortfolioGreeksResponse(ExtensibleResponse):
    net_delta_nifty_eq: Optional[float] = None
    net_gamma: Optional[float] = None
    net_theta_daily_inr: Optional[float] = None
    net_vega_inr: Optional[float] = None
    total_capital_deployed_inr: Optional[float] = None
    positions_count: Optional[int] = None
    delta_posture: Optional[str] = None
    theta_status: Optional[str] = None
    stress_tests: Optional[dict[str, Any]] = None
    hedging_recommendation: Optional[Any] = None
    positions: list[Any] = []
    vix_used: Optional[float] = None


class EodReportResponse(ExtensibleResponse):
    status: str
    data: Optional[dict[str, Any]] = None
    markdown_path: Optional[str] = None


class CalibrationRunResponse(ExtensibleResponse):
    status: str
    message: Optional[str] = None
    timestamp: Optional[str] = None


__all__ = [
    "BrokerStatusSummaryResponse",
    "CacheStatsResponse",
    "CalibrationMetricsResponse",
    "CalibrationRunResponse",
    "CalibrationStatusResponse",
    "CoilingSqueezesResponse",
    "EdgePlaybookResponse",
    "EodReportResponse",
    "ExpectancyReportResponse",
    "HierarchicalMarketContextResponse",
    "IndexInternalsResponse",
    "MarketRrgResponse",
    "PortfolioGreeksResponse",
    "PortfolioSnapshotResponse",
    "SmtDivergencesResponse",
    "SymbolConfluenceResponse",
    "WarehouseStatsResponse",
]
