"""Market flow, options GEX, ticker, Fyers status, and onboarding response schemas."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import Field

from web.schemas.common import ExtensibleResponse


class DataDictEnvelopeResponse(ExtensibleResponse):
    status: str
    data: Optional[dict[str, Any]] = None
    error: Optional[str] = None


class DataListEnvelopeResponse(ExtensibleResponse):
    status: str
    count: Optional[int] = None
    data: list[Any] = Field(default_factory=list)
    error: Optional[str] = None


class MarketRegimeGateResponse(ExtensibleResponse):
    status: str
    is_edgeless: Optional[bool] = None
    prefer_spreads: Optional[bool] = None
    banner: Optional[str] = None
    vix: Optional[float] = None
    ad_ratio: Optional[float] = None
    vix_status: Optional[str] = None
    ad_status: Optional[str] = None
    data_quality: Optional[str] = None
    reason: Optional[str] = None
    is_locomotive_polarized: Optional[bool] = None
    locomotive_detail: Optional[str] = None


class TickerSnapshotResponse(ExtensibleResponse):
    status: Optional[str] = None
    as_of: Optional[str] = None
    indian: list[Any] = Field(default_factory=list)
    global_markets: Optional[list[Any]] = Field(default=None, alias="global")
    commodities: list[Any] = Field(default_factory=list)
    tickers: list[Any] = Field(default_factory=list)
    all: list[Any] = Field(default_factory=list)


class OptionsGexResponse(ExtensibleResponse):
    status: str
    underlying: Optional[str] = None
    spot: Optional[float] = None
    lot_size: Optional[int] = None
    expiry: Optional[str] = None
    dte_days: Optional[float] = None
    regime: Optional[str] = None
    gex_assumption: Optional[str] = None
    gex_sign_convention: Optional[str] = None
    skipped_null_greek_strikes: Optional[int] = None
    total_net_gex_cr: Optional[float] = None
    total_call_gex_cr: Optional[float] = None


class FyersKillswitchResponse(ExtensibleResponse):
    status: str
    killswitch_active: Optional[bool] = None
    open_positions: Optional[int] = None
    pending_orders: Optional[int] = None
    message: Optional[str] = None
    raw: Optional[dict[str, Any]] = None


class OnboardingStatusResponse(ExtensibleResponse):
    onboarding_complete: bool
    ai_provider: str = ""
    newsapi_key_set: bool = False
    broker_connected: bool = False
    capital: Optional[str] = None
    risk_pct: Optional[str] = None
    trading_mode: Optional[str] = None


__all__ = [
    "DataDictEnvelopeResponse",
    "DataListEnvelopeResponse",
    "FyersKillswitchResponse",
    "MarketRegimeGateResponse",
    "OnboardingStatusResponse",
    "OptionsGexResponse",
    "TickerSnapshotResponse",
]
