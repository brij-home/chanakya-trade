"""24x7 crypto feed, SMC, Deribit options, CVD, and basis response schemas."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import Field

from web.schemas.common import ExtensibleResponse


class CryptoSnapshotResponse(ExtensibleResponse):
    status: str
    count: int = 0
    timestamp: Optional[float] = None
    tickers: list[Any] = Field(default_factory=list)


class CryptoSmcResponse(ExtensibleResponse):
    symbol: str
    ltp: Optional[float] = None
    regime: Optional[str] = None
    structure_score: Optional[int] = None
    setup_type: Optional[str] = None
    setup_confidence: Optional[int] = None
    recent_swings: list[Any] = Field(default_factory=list)
    last_swing_high: Optional[float] = None
    last_swing_low: Optional[float] = None
    active_demand_zones: list[Any] = Field(default_factory=list)
    active_supply_zones: list[Any] = Field(default_factory=list)
    fair_value_gaps: list[Any] = Field(default_factory=list)


class CryptoOptionsResponse(ExtensibleResponse):
    status: str
    currency: Optional[str] = None
    underlying_spot: Optional[float] = None
    contracts_count: Optional[int] = None
    primary_expiry: Optional[str] = None
    prompt_expiry: Optional[str] = None
    prompt_dte_days: Optional[float] = None
    macro_expiry: Optional[str] = None
    macro_max_pain: Optional[float] = None
    max_pain: Optional[float] = None
    max_pain_distance_pct: Optional[float] = None
    pcr_open_interest: Optional[float] = None


class CryptoSqueezeResponse(ExtensibleResponse):
    symbol: Optional[str] = None
    squeeze_signal: Optional[str] = None
    conviction: Optional[int] = None
    recommendation: Optional[str] = None
    futures_metrics: Optional[dict[str, Any]] = None


class CryptoOrderflowResponse(ExtensibleResponse):
    symbol: Optional[str] = None
    interval: Optional[str] = None
    status: Optional[str] = None
    current_price: Optional[float] = None
    current_delta: Optional[float] = None
    current_volume: Optional[float] = None
    delta_ratio: Optional[float] = None
    delta_bias: Optional[str] = None
    cumulative_volume_delta: Optional[float] = None
    cvd_trend: Optional[str] = None
    absorption_signal: Optional[str] = None
    conviction: Optional[int] = None


class CryptoLiquidationsResponse(ExtensibleResponse):
    symbol: Optional[str] = None
    status: Optional[str] = None
    flush_signal: Optional[str] = None
    conviction: Optional[int] = None
    recommendation: Optional[str] = None
    rvol: Optional[float] = None
    atr_14: Optional[float] = None
    stop_loss: Optional[float] = None
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    futures_metrics: Optional[dict[str, Any]] = None


class CryptoBasisResponse(ExtensibleResponse):
    status: str
    pairs_scanned: Optional[int] = None
    timestamp: Optional[float] = None
    best_opportunity: Optional[dict[str, Any]] = None
    matrix: list[Any] = Field(default_factory=list)


__all__ = [
    "CryptoBasisResponse",
    "CryptoLiquidationsResponse",
    "CryptoOptionsResponse",
    "CryptoOrderflowResponse",
    "CryptoSmcResponse",
    "CryptoSnapshotResponse",
    "CryptoSqueezeResponse",
]
