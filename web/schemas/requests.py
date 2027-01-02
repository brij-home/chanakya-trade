"""Pydantic ingress request schemas for Web API and OpenClaw skills."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class InstrumentBaseRequest(BaseModel):
    """Canonical SSOT request model normalizing (symbol, exchange) at API ingress."""

    symbol: str
    exchange: str = "NSE"

    @model_validator(mode="before")
    @classmethod
    def _normalize_instrument(cls, data: Any) -> Any:
        if isinstance(data, dict):
            sym = data.get("symbol")
            exch = data.get("exchange")
            if sym:
                from analysis.universe import normalize_symbol_exchange

                clean_sym, clean_exch = normalize_symbol_exchange(sym, exch)
                data["symbol"] = clean_sym
                data["exchange"] = clean_exch
        return data


class SymbolRequest(InstrumentBaseRequest):
    pass


class BacktestRequest(InstrumentBaseRequest):
    strategy: str = "rsi"
    period: str = "1y"
    capital: Optional[float] = None
    initial_capital: Optional[float] = None
    timeframe: Optional[str] = "1d"
    risk_pct: Optional[float] = 1.0
    fast: bool = False  # True -> vectorized engine (<1s, no slippage sim)


class ModeSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    mode: str


class SetDiscoveryPolicyRequest(BaseModel):
    """Typed request body for POST /api/discovery-policy."""

    model_config = ConfigDict(extra="ignore")
    profile: Optional[str] = None
    focus_mode: Optional[str] = None


class PairsRequest(BaseModel):
    stock_a: str
    stock_b: str


class EarningsRequest(BaseModel):
    symbols: Optional[list[str]] = None


class BatchQuotesRequest(BaseModel):
    symbols: list[str] = Field(default_factory=list, description="List of symbols or instruments")
    exchange: Optional[str] = Field("NSE", description="Default exchange prefix if not provided")


class MacroRequest(BaseModel):
    symbol: Optional[str] = None


class DealsRequest(BaseModel):
    symbol: Optional[str] = None
    days: int = 5


class AnalyzeRequest(InstrumentBaseRequest):
    channel: str = "api"  # cli | electron | api | whatsapp (#179)
    force: bool = False  # True -> bypass cache and force fresh LLM run


class ChatRequest(BaseModel):
    message: str
    session_id: str = "default"  # use different IDs for separate conversations


class AlertAddRequest(InstrumentBaseRequest):
    condition: Optional[str] = None  # ABOVE | BELOW | CROSSES
    threshold: Optional[float] = None
    indicator: Optional[str] = None  # RSI | MACD | ADX | ATR | SCORE
    conditions: Optional[list[dict]] = None
    webhook_url: Optional[str] = None
    invalidation_threshold: Optional[float] = None


class AlertRemoveRequest(BaseModel):
    alert_id: str


class AlertInvalidateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    alert_id: str
    reason: Optional[str] = "Manually invalidated by user"


class AutoAlertsListRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    limit: int = 50
    alert_type: Optional[str] = None
    stage: Optional[str] = None
    environment: Optional[str] = None
    is_invalidated: Optional[bool] = None
    target_status: Optional[str] = None
    view_mode: Optional[str] = None  # "ACTIVE" | "ARCHIVED" | "ALL"
    is_archived: Optional[bool] = None
    segment: Optional[Any] = None  # str or list[str]
    horizon: Optional[str] = None
    vehicle: Optional[Any] = None  # str or list[str]


class AlertPreferencesUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    allowed_segments: Optional[Any] = None
    telegram: Optional[Any] = None
    ui: Optional[Any] = None
    desktop: Optional[Any] = None
    sound: Optional[Any] = None
    pause_disabled_scanners: Optional[bool] = None
    fno_chat_id: Optional[str] = None
    fno_index_chat_id: Optional[str] = None
    free_index_chat_id: Optional[str] = None
    free_index_enabled: Optional[bool] = None
    mcx_chat_id: Optional[str] = None
    equity_chat_id: Optional[str] = None


class AutoAlertArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    alert_id: str
    archive: bool = True
    reason: Optional[str] = None


class AutoAlertCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    max_age_days: int = 3


class AutoAlertTestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    alert_type: str = "GAMMA_BLAST"
    stage: str = "EARLY_WARNING"
    symbol: str = "RELIANCE"
    is_invalidation: bool = False


class AutoAlertTargetTestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    milestone: str = "T1"  # "T1" | "FINAL" | "TRAIL"
    should_trail: bool = True
    symbol: str = "RELIANCE"


class ManualAlertTestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    symbol: str = "INFY"
    condition: str = "ABOVE"
    threshold: float = 1850.0
    is_invalidation: bool = False


class HintRequest(BaseModel):
    """Mid-stream context injection (#113)."""

    stream_id: str
    hint: str


class HistoryRequest(InstrumentBaseRequest):
    interval: str = "day"  # day, 1h, 15m, 5m, 1m
    days: int = 180
    include_live: bool = True  # Include active live candle on charts


class OptionLegItem(BaseModel):
    action: str = "BUY"  # BUY | SELL
    option_type: str = "CE"  # CE | PE | STOCK
    strike: float
    premium: float
    lot_size: int = 65  # Active NIFTY canonical lot; resolve contract-specific lot server-side
    lots: int = 1


class PayoffSimRequest(BaseModel):
    symbol: str = "NIFTY"
    spot_price: float = 24000.0
    dte: int = 7
    iv: float = 14.0  # %
    iv_shock: float = 0.0  # %
    target_dte: int = 0  # 0 = expiry, > 0 = days remaining at evaluation
    legs: list[OptionLegItem]


class FlowsHistoryRequest(BaseModel):
    days: int = 15


class SectorHeatmapRequest(BaseModel):
    exchange: str = "NSE"


class DashboardSnapshotRequest(InstrumentBaseRequest):
    symbol: str = "NIFTY"
    exchange: str = "NSE"
    timeframe: Optional[str] = "15m"
    force_refresh: bool = False


class PortfolioHealthRequest(BaseModel):
    portfolio: Optional[dict] = None


class TaxEstimateRequest(BaseModel):
    gross_pnl: float
    holding_period_days: int = 180
    segment: str = "EQUITY_DELIVERY"  # EQUITY_DELIVERY | EQUITY_INTRADAY | FUTURES | OPTIONS
    prior_accumulated_ltcg: float = 0.0


class DefinedRiskSpreadRequest(BaseModel):
    underlying: str = "NIFTY"
    spot_price: float = 24000.0
    strategy: str = "BULL_CALL_SPREAD"
    iv: float = 0.15
    dte: int = 7
    num_lots: int = 1


class RiskCompressionEvent(BaseModel):
    """Event model dispatched when an active alert stop loss is dynamically compressed."""

    model_config = ConfigDict(extra="ignore")
    alert_id: str
    symbol: str
    milestone: str
    original_stop: float
    new_stop: float
    risk_reduction_pct: float
    current_ltp: float
    r_multiple: float
    pnl_pct: float
    rationale: str


class AlertRescrutinizeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    alert_id: str


class CircuitBreakerResetRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    alert_type: Optional[str] = None
    reviewer: str = "operator"
    reason: str = "Audited API requalification"


class MoverAutopsyRunRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    top_n: int = 10
    date: Optional[str] = None
    segment: Optional[str] = None


class AsymmetricScanRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    top_n: int = 8
    segment: Optional[str] = None
    setup_type: Optional[str] = None


__all__ = [
    "AlertAddRequest",
    "AlertInvalidateRequest",
    "AlertPreferencesUpdateRequest",
    "AlertRemoveRequest",
    "AlertRescrutinizeRequest",
    "AnalyzeRequest",
    "AsymmetricScanRequest",
    "AutoAlertArchiveRequest",
    "AutoAlertCleanupRequest",
    "AutoAlertTargetTestRequest",
    "AutoAlertTestRequest",
    "AutoAlertsListRequest",
    "BacktestRequest",
    "BatchQuotesRequest",
    "ChatRequest",
    "CircuitBreakerResetRequest",
    "DashboardSnapshotRequest",
    "DealsRequest",
    "DefinedRiskSpreadRequest",
    "EarningsRequest",
    "FlowsHistoryRequest",
    "HintRequest",
    "HistoryRequest",
    "InstrumentBaseRequest",
    "MacroRequest",
    "ManualAlertTestRequest",
    "ModeSwitchRequest",
    "MoverAutopsyRunRequest",
    "OptionLegItem",
    "PairsRequest",
    "PayoffSimRequest",
    "PortfolioHealthRequest",
    "RiskCompressionEvent",
    "SectorHeatmapRequest",
    "SetDiscoveryPolicyRequest",
    "SymbolRequest",
    "TaxEstimateRequest",
]
