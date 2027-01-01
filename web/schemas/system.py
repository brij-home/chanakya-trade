"""System health, mode, observability, and market-schedule response schemas."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import Field

from web.schemas.common import ExtensibleResponse


class HealthProbeResponse(ExtensibleResponse):
    status: str
    timestamp: str
    uptime_seconds: Optional[float] = None
    checks: Optional[dict[str, Any]] = None


class ModeContractResponse(ExtensibleResponse):
    mode: Literal["DEMO", "PAPER", "LIVE"]
    backend_mode: Literal["OBSERVE", "SIMULATE", "EXECUTE"]
    allowed_modes: list[str] = Field(default_factory=lambda: ["DEMO", "PAPER", "LIVE"])
    description: str
    discovery_policy: Optional[dict[str, Any]] = None


class ModeMutationResponse(ExtensibleResponse):
    status: str
    mode: Literal["DEMO", "PAPER", "LIVE"]
    backend_mode: Literal["OBSERVE", "SIMULATE", "EXECUTE"]
    description: str
    discovery_policy: Optional[dict[str, Any]] = None


class DiscoveryPolicyMutationResponse(ExtensibleResponse):
    status: str
    discovery_policy: dict[str, Any]


class IntegrityIssueSchema(ExtensibleResponse):
    code: str
    severity: Literal["P0", "P1", "P2", "P3"]
    layer: str
    message: str
    count: int = 0
    details: dict[str, Any] = Field(default_factory=dict)


class FoundationIntegrityResponse(ExtensibleResponse):
    status: Literal["OK", "WARN", "FAIL"]
    verdict: Literal["HEALTHY", "DEGRADED", "CRITICAL"]
    as_of_ist: str
    timestamp: str
    data_root: str
    checks_ok: int
    checks_total: int
    issue_counts: dict[str, int]
    issues: list[IntegrityIssueSchema]
    checks: dict[str, Any]


class HealthSummaryResponse(ExtensibleResponse):
    status: Optional[str] = None
    mode: Optional[Literal["DEMO", "PAPER", "LIVE"]] = None
    backend_mode: Optional[str] = None
    provider_overall: Optional[str] = None
    providers: dict[str, Any] = Field(default_factory=dict)
    fyers_configured: Optional[bool] = None
    fyers_authenticated: Optional[bool] = None
    fyers_cb_tripped: Optional[bool] = None
    cusum: Optional[dict[str, Any]] = None
    e_process: Optional[dict[str, Any]] = None


class TelemetryHealthResponse(ExtensibleResponse):
    status: str
    timestamp: str
    memory: dict[str, Any]
    quotes: dict[str, Any]
    streams: dict[str, Any]
    brokers: dict[str, Any]
    trading_mode: dict[str, Any]


class FyersBudgetResponse(ExtensibleResponse):
    status: str
    timestamp: str
    rate_gate: dict[str, Any]
    circuit_breaker: dict[str, Any]
    websocket_subscriptions: dict[str, Any]
    vwap_session_cache: dict[str, Any]


class MarketScheduleResponse(ExtensibleResponse):
    status: str
    as_of_ist: str
    date_ist: str
    is_weekday: bool
    active_phase: str
    windows: dict[str, Any]
    cutoffs_ist: dict[str, Any]
    expiry_today: dict[str, bool]
    any_index_expiry_today: bool
    lot_revisions: dict[str, Any]


class ProviderHealthResponse(ExtensibleResponse):
    overall_health: Optional[str] = None
    providers: Optional[dict[str, Any]] = None
    telemetry_source: Optional[str] = None
    as_of: Optional[str] = None


class DiagnosticsReportResponse(ExtensibleResponse):
    status: str
    mode: Optional[str] = None
    memory: Optional[dict[str, Any]] = None
    storage: Optional[dict[str, Any]] = None
    telemetry: Optional[dict[str, Any]] = None
    preflight: Optional[dict[str, Any]] = None


class GraduationScorecardResponse(ExtensibleResponse):
    evaluated_at: Optional[str] = None
    owner_live_flag_set: Optional[bool] = None
    owner_allow_live_env: Optional[bool] = None
    zero_futures_policy_active: Optional[bool] = None
    can_unlock_live_options: Optional[bool] = None
    can_unlock_futures: Optional[bool] = None
    overall_qualified: Optional[bool] = None
    blockers: list[Any] = Field(default_factory=list)
    checks: list[Any] = Field(default_factory=list)


class TelemetryRedResponse(ExtensibleResponse):
    red: Optional[dict[str, Any]] = None
    slos: Optional[dict[str, Any]] = None
    readiness: Optional[dict[str, Any]] = None
    memory_pressure: Optional[dict[str, Any]] = None
    runtime_profile: Optional[dict[str, Any]] = None
    cusum_drift: Optional[dict[str, Any]] = None


class HealthHubResponse(ExtensibleResponse):
    overall_status: Optional[str] = None
    overall_status_reasons: list[Any] = Field(default_factory=list)
    status_diagnostics: list[Any] = Field(default_factory=list)
    incident_counts: Optional[dict[str, Any]] = None
    active_incident_counts: Optional[dict[str, Any]] = None
    circuit_breaker: Optional[dict[str, Any]] = None
    rate_gate: Optional[dict[str, Any]] = None
    provider_health: Optional[dict[str, Any]] = None
    slo_report: Optional[dict[str, Any]] = None
    incidents: list[Any] = Field(default_factory=list)


class CodeProvenanceResponse(ExtensibleResponse):
    boot_timestamp: Optional[str] = None
    uptime_seconds: Optional[float] = None
    pid: Optional[int] = None
    python_version: Optional[str] = None
    git_commit: Optional[str] = None
    git_branch: Optional[str] = None
    git_dirty: Optional[bool] = None
    is_stale_in_memory: Optional[bool] = None
    stale_files_count: Optional[int] = None
    stale_files: list[Any] = Field(default_factory=list)
    reload_required: Optional[bool] = None
    status: Optional[str] = None


class DeploymentQualificationResponse(ExtensibleResponse):
    runtime_revision: Optional[dict[str, Any]] = None
    active_mode: Optional[str] = None
    discovery_profile: Optional[str] = None
    qualification_matrix: Optional[dict[str, Any]] = None


class ShadowAttributionResponse(ExtensibleResponse):
    status: str
    as_of: Optional[str] = None
    by_veto_gate_and_regime: Optional[dict[str, Any]] = None
    by_directional_regime: Optional[dict[str, Any]] = None
    over_vetoed_pairs: list[Any] = Field(default_factory=list)
    suppressor_ablation: Optional[dict[str, Any]] = None


class MarketRegimeResponse(ExtensibleResponse):
    regime: Optional[str] = None
    vix: Optional[float] = None
    is_orb_trapped: Optional[bool] = None
    is_expiry_session: Optional[bool] = None
    min_scrutiny_score: Optional[int] = None
    dominant_bias: Optional[str] = None
    guidance: Optional[str] = None
    classified_at: Optional[str] = None
    data_status: Optional[str] = None
    regime_confidence: Optional[float] = None
    directional_regime: Optional[str] = None
    adaptive_size_multiplier: Optional[float] = None
    recommended_vehicle: Optional[str] = None
    status: Optional[str] = None
    as_of: Optional[str] = None


class MarketDynamicsResponse(ExtensibleResponse):
    status: str
    current_phase: Optional[str] = None
    volatility_regime: Optional[str] = None
    india_vix: Optional[float] = None
    cached_calibrations: Optional[int] = None
    cache_ttl_seconds: Optional[float] = None
    target_symbol: Optional[str] = None
    calibration: Optional[dict[str, Any]] = None


class PreflightResponse(ExtensibleResponse):
    healthy: Optional[bool] = None
    mode: Optional[str] = None
    checks: list[Any] = Field(default_factory=list)
    masked_env: Optional[dict[str, Any]] = None


class EodQualityResponse(ExtensibleResponse):
    status: str
    expected_date: Optional[str] = None
    total_rows: Optional[int] = None
    total_symbols: Optional[int] = None
    envelope_violations: Optional[int] = None
    has_provenance_columns: Optional[bool] = None
    nifty500_fresh: Optional[int] = None
    nifty500_total: Optional[int] = None
    nifty500_fresh_pct: Optional[float] = None
    quarantined_rows: Optional[int] = None


class SyncRunsResponse(ExtensibleResponse):
    count: int = 0
    runs: list[dict[str, Any]] = Field(default_factory=list)


class CorrelationIdsResponse(ExtensibleResponse):
    correlation_ids: list[str]


class SloReportResponse(ExtensibleResponse):
    journeys: Optional[dict[str, Any]] = None
    slos: Optional[Any] = None


__all__ = [
    "CodeProvenanceResponse",
    "CorrelationIdsResponse",
    "DeploymentQualificationResponse",
    "DiagnosticsReportResponse",
    "DiscoveryPolicyMutationResponse",
    "EodQualityResponse",
    "FoundationIntegrityResponse",
    "FyersBudgetResponse",
    "GraduationScorecardResponse",
    "HealthHubResponse",
    "HealthProbeResponse",
    "HealthSummaryResponse",
    "IntegrityIssueSchema",
    "MarketDynamicsResponse",
    "MarketRegimeResponse",
    "MarketScheduleResponse",
    "ModeContractResponse",
    "ModeMutationResponse",
    "PreflightResponse",
    "ProviderHealthResponse",
    "ShadowAttributionResponse",
    "SloReportResponse",
    "SyncRunsResponse",
    "TelemetryHealthResponse",
    "TelemetryRedResponse",
]
