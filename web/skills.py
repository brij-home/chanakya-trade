"""
web/skills.py
─────────────
Unified OpenClaw Skills router & backward-compatible re-export barrel.

All route handlers and snapshot services now live in cohesive, focused modules
under ``web/routers/skills_*.py`` and ``web/services/`` (< 800 lines each).
This module mounts every sub-router under ``/skills`` and re-exports historical
public/test symbols to preserve zero-breakage compatibility.
"""

from __future__ import annotations

from fastapi import APIRouter

from config.encoding import fix_windows_console

fix_windows_console()

router = APIRouter(prefix="/skills", tags=["OpenClaw Skills"])

# ── Shared helpers & schemas ───────────────────────────────────
from web.routers.common import (
    VALID_EXCHANGES as _VALID_EXCHANGES,
    normalize_symbol_and_exchange as _normalize_symbol_and_exchange,
    skill_err as _err,
    skill_ok as _ok,
)
from web.schemas import (
    AlertAddRequest as AlertAddRequest,
    AlertInvalidateRequest as AlertInvalidateRequest,
    AlertPreferencesUpdateRequest as AlertPreferencesUpdateRequest,
    AlertRemoveRequest as AlertRemoveRequest,
    AnalyzeRequest as AnalyzeRequest,
    AutoAlertArchiveRequest as AutoAlertArchiveRequest,
    AutoAlertCleanupRequest as AutoAlertCleanupRequest,
    AutoAlertsListRequest as AutoAlertsListRequest,
    AutoAlertTargetTestRequest as AutoAlertTargetTestRequest,
    AutoAlertTestRequest as AutoAlertTestRequest,
    BacktestRequest as BacktestRequest,
    BatchQuotesRequest as BatchQuotesRequest,
    ChatRequest as ChatRequest,
    DashboardSnapshotRequest as DashboardSnapshotRequest,
    DealsRequest as DealsRequest,
    DefinedRiskSpreadRequest as DefinedRiskSpreadRequest,
    EarningsRequest as EarningsRequest,
    FlowsHistoryRequest as FlowsHistoryRequest,
    HintRequest as HintRequest,
    HistoryRequest as HistoryRequest,
    InstrumentBaseRequest as InstrumentBaseRequest,
    MacroRequest as MacroRequest,
    ManualAlertTestRequest as ManualAlertTestRequest,
    PairsRequest as PairsRequest,
    PayoffSimRequest as PayoffSimRequest,
    PortfolioHealthRequest as PortfolioHealthRequest,
    SymbolRequest as SymbolRequest,
    TaxEstimateRequest as TaxEstimateRequest,
)
from web.services.chat_sessions import (
    _ActiveAnalysisHub as _ActiveAnalysisHub,
    _CHAT_SESSION_MAX as _CHAT_SESSION_MAX,
    _CHAT_SESSION_TTL as _CHAT_SESSION_TTL,
    _LRUSessionStore as _LRUSessionStore,
    _active_streams as _active_streams,
    _chat_sessions as _chat_sessions,
    _in_flight_hubs as _in_flight_hubs,
    _in_flight_hubs_lock as _in_flight_hubs_lock,
)
from web.services.dashboard_snapshot import (
    _compute_dashboard_snapshot_sync as _compute_dashboard_snapshot_sync,
    _get_dashboard_snapshot_data as _get_dashboard_snapshot_data,
)

# ── Market quotes, history, payoff, screeners ──────────────────
from web.routers.skills_market_quotes import (
    FyersCandlestickScreenerRequest as FyersCandlestickScreenerRequest,
    FyersTechnicalScreenerRequest as FyersTechnicalScreenerRequest,
    SimulateOrderBookSweepRequest as SimulateOrderBookSweepRequest,
    router as _skills_market_quotes_router,
    skill_fyers_candlestick_screener as skill_fyers_candlestick_screener,
    skill_fyers_market_status as skill_fyers_market_status,
    skill_fyers_technical_screener as skill_fyers_technical_screener,
    skill_history as skill_history,
    skill_payoff as skill_payoff,
    skill_quote as skill_quote,
    skill_quotes_batch as skill_quotes_batch,
    skill_sector_heatmap as skill_sector_heatmap,
    skill_simulate_order_book_sweep as skill_simulate_order_book_sweep,
)

router.include_router(_skills_market_quotes_router)

# ── Market data, flows, deals, backtest & pairs ────────────────
from web.routers.skills_market_data import (
    router as _skills_market_data_router,
    skill_backtest as skill_backtest,
    skill_deals as skill_deals,
    skill_earnings as skill_earnings,
    skill_flows as skill_flows,
    skill_flows_history as skill_flows_history,
    skill_macro as skill_macro,
    skill_options_chain as skill_options_chain,
    skill_pairs as skill_pairs,
)

router.include_router(_skills_market_data_router)

# ── Multi-agent analyze, SSE stream, briefs & chat ─────────────
from web.routers.skills_analysis_chat import (
    ChatResetRequest as ChatResetRequest,
    EODReportRequest as EODReportRequest,
    QuickAnalyzeRequest as QuickAnalyzeRequest,
    router as _skills_analysis_chat_router,
    skill_analyze as skill_analyze,
    skill_analyze_hint as skill_analyze_hint,
    skill_analyze_ping as skill_analyze_ping,
    skill_analyze_stream as skill_analyze_stream,
    skill_chat as skill_chat,
    skill_chat_reset as skill_chat_reset,
    skill_deep_analyze as skill_deep_analyze,
    skill_eod_report as skill_eod_report,
    skill_morning_brief as skill_morning_brief,
    skill_premarket_battle_plan as skill_premarket_battle_plan,
    skill_quick_analyze as skill_quick_analyze,
)

router.include_router(_skills_analysis_chat_router)

# ── Settings, provider, PDF export, explain & followup ─────────
from web.routers.skills_settings_export import (
    AnalyzeFollowupRequest as AnalyzeFollowupRequest,
    BacktestReportRequest as BacktestReportRequest,
    ExplainRequest as ExplainRequest,
    ExportPdfRequest as ExportPdfRequest,
    ProviderSwitchRequest as ProviderSwitchRequest,
    SettingsUpdateRequest as SettingsUpdateRequest,
    _SETTINGS_ALLOWED_WRITE as _SETTINGS_ALLOWED_WRITE,
    _SETTINGS_READABLE as _SETTINGS_READABLE,
    analyze_followup as analyze_followup,
    router as _skills_settings_export_router,
    skill_backtest_report as skill_backtest_report,
    skill_explain as skill_explain,
    skill_export_pdf as skill_export_pdf,
    skill_provider as skill_provider,
    skill_provider_switch as skill_provider_switch,
    skill_settings_get as skill_settings_get,
    skill_settings_post as skill_settings_post,
    skill_telegram_status as skill_telegram_status,
)

router.include_router(_skills_settings_export_router)

# ── Existing extracted sub-routers ─────────────────────────────
# ── Alert skills (extracted to skills_alerts_manual.py & skills_alerts_auto.py) ──
from web.routers.skills_alerts_auto import (
    router as _skills_alerts_auto_router,
    skill_alert_preferences_get as skill_alert_preferences_get,
    skill_alert_preferences_post as skill_alert_preferences_post,
    skill_auto_alerts_archive as skill_auto_alerts_archive,
    skill_auto_alerts_archive_all_invalidated as skill_auto_alerts_archive_all_invalidated,
    skill_auto_alerts_check_invalidations as skill_auto_alerts_check_invalidations,
    skill_auto_alerts_check_targets as skill_auto_alerts_check_targets,
    skill_auto_alerts_circuit_breakers_status as skill_auto_alerts_circuit_breakers_status,
    skill_auto_alerts_cleanup as skill_auto_alerts_cleanup,
    skill_auto_alerts_cleanup_expired as skill_auto_alerts_cleanup_expired,
    skill_auto_alerts_clear as skill_auto_alerts_clear,
    skill_auto_alerts_clear_lockouts as skill_auto_alerts_clear_lockouts,
    skill_auto_alerts_clear_test as skill_auto_alerts_clear_test,
    skill_auto_alerts_invalidate as skill_auto_alerts_invalidate,
    skill_auto_alerts_list as skill_auto_alerts_list,
    skill_auto_alerts_post_mortems as skill_auto_alerts_post_mortems,
    skill_auto_alerts_purge_expired as skill_auto_alerts_purge_expired,
    skill_auto_alerts_reset_circuit_breakers as skill_auto_alerts_reset_circuit_breakers,
    skill_auto_alerts_scan_fno_swing as skill_auto_alerts_scan_fno_swing,
    skill_auto_alerts_scan_now as skill_auto_alerts_scan_now,
    skill_auto_alerts_scan_swing as skill_auto_alerts_scan_swing,
    skill_auto_alerts_test as skill_auto_alerts_test,
    skill_auto_alerts_test_target as skill_auto_alerts_test_target,
)
from web.routers.skills_alerts_manual import (
    router as _skills_alerts_manual_router,
    skill_alerts_add as skill_alerts_add,
    skill_alerts_cleanup as skill_alerts_cleanup,
    skill_alerts_invalidate as skill_alerts_invalidate,
    skill_alerts_list as skill_alerts_list,
    skill_alerts_remove as skill_alerts_remove,
    skill_manual_alerts_clear_test as skill_manual_alerts_clear_test,
    skill_manual_alerts_test as skill_manual_alerts_test,
)

router.include_router(_skills_alerts_manual_router)
router.include_router(_skills_alerts_auto_router)

# ── Broker account, market data & quant/risk skills (extracted to web/routers/) ──
from web.routers.skills_broker_market import (
    GreeksRequest as GreeksRequest,
    OIProfileRequest as OIProfileRequest,
    PatternsRequest as PatternsRequest,
    ScanRequest as ScanRequest,
    _DEMO_FUNDS as _DEMO_FUNDS,
    _DEMO_PROFILE as _DEMO_PROFILE,
    router as _skills_broker_market_router,
    skill_alerts_check as skill_alerts_check,
    skill_funds as skill_funds,
    skill_greeks as skill_greeks,
    skill_holdings as skill_holdings,
    skill_oi_profile as skill_oi_profile,
    skill_orders as skill_orders,
    skill_patterns as skill_patterns,
    skill_positions as skill_positions,
    skill_profile as skill_profile,
    skill_scan as skill_scan,
)
from web.routers.skills_quant_risk import (
    AuditRequest as AuditRequest,
    GEXRequest as GEXRequest,
    IVSmileRequest as IVSmileRequest,
    MemoryQueryRequest as MemoryQueryRequest,
    ReconcileRequest as ReconcileRequest,
    StrategyRequest as StrategyRequest,
    WalkForwardRequest as WalkForwardRequest,
    WhatIfRequest as WhatIfRequest,
    router as _skills_quant_risk_router,
    skill_audit as skill_audit,
    skill_delta_hedge as skill_delta_hedge,
    skill_drift as skill_drift,
    skill_gex as skill_gex,
    skill_iv_smile as skill_iv_smile,
    skill_memory as skill_memory,
    skill_memory_query as skill_memory_query,
    skill_reconcile as skill_reconcile,
    skill_risk_report as skill_risk_report,
    skill_strategy as skill_strategy,
    skill_walkforward as skill_walkforward,
    skill_whatif as skill_whatif,
)

router.include_router(_skills_broker_market_router)
router.include_router(_skills_quant_risk_router)


# ── Research, sizing, funnel, SMC & VPA skills (extracted to skills_research.py) ──
from web.routers.skills_research import (
    ForensicSkillRequest as ForensicSkillRequest,
    FunnelSkillRequest as FunnelSkillRequest,
    MarketStructureSkillRequest as MarketStructureSkillRequest,
    PositionSizeSkillRequest as PositionSizeSkillRequest,
    RRGSkillRequest as RRGSkillRequest,
    VolumeProfileSkillRequest as VolumeProfileSkillRequest,
    router as _skills_research_router,
    skill_forensic as skill_forensic,
    skill_funnel as skill_funnel,
    skill_market_structure as skill_market_structure,
    skill_position_size as skill_position_size,
    skill_rrg as skill_rrg,
    skill_volume_profile as skill_volume_profile,
)

router.include_router(_skills_research_router)


# ── Extracted Wave 8 Skill Routers (re-exported for backward compatibility) ──
from web.routers.skills_multibagger import (
    MultibaggerScanSkillRequest as MultibaggerScanSkillRequest,
    MultibaggerSkillRequest as MultibaggerSkillRequest,
    router as _skills_multibagger_router,
    skill_accumulation_radar as skill_accumulation_radar,
    skill_block_deals as skill_block_deals,
    skill_capex_inflections as skill_capex_inflections,
    skill_insider_radar as skill_insider_radar,
    skill_institutional_edge_radar as skill_institutional_edge_radar,
    skill_multibagger as skill_multibagger,
    skill_multibagger_alerts as skill_multibagger_alerts,
    skill_multibagger_scan as skill_multibagger_scan,
    skill_multibagger_universes as skill_multibagger_universes,
    skill_order_inflows as skill_order_inflows,
    skill_rrg_orderbook_convergence as skill_rrg_orderbook_convergence,
)

router.include_router(_skills_multibagger_router)

from web.routers.skills_inflection import (
    InflectionChatSkillRequest as InflectionChatSkillRequest,
    InflectionDecisionSkillRequest as InflectionDecisionSkillRequest,
    InflectionPrecomputeSkillRequest as InflectionPrecomputeSkillRequest,
    InflectionScanSkillRequest as InflectionScanSkillRequest,
    InflectionSyncSkillRequest as InflectionSyncSkillRequest,
    _in_flight_inflection_lock as _in_flight_inflection_lock,
    _in_flight_inflection_scans as _in_flight_inflection_scans,
    router as _skills_inflection_router,
    skill_eod_store_status as skill_eod_store_status,
    skill_inflection_chat as skill_inflection_chat,
    skill_inflection_decision as skill_inflection_decision,
    skill_inflection_precompute as skill_inflection_precompute,
    skill_inflection_scan as skill_inflection_scan,
    skill_inflection_sync as skill_inflection_sync,
    skill_inflection_universes as skill_inflection_universes,
)

router.include_router(_skills_inflection_router)

from web.routers.skills_incubation_compounders import (
    CenturyCompounderSkillRequest as CenturyCompounderSkillRequest,
    CenturySyncMarketSkillRequest as CenturySyncMarketSkillRequest,
    IncubationAddSkillRequest as IncubationAddSkillRequest,
    IncubationPipelineSkillRequest as IncubationPipelineSkillRequest,
    IncubationRemoveSkillRequest as IncubationRemoveSkillRequest,
    InstitutionalCatalystSkillRequest as InstitutionalCatalystSkillRequest,
    PreInflectionEarlyWarningRequest as PreInflectionEarlyWarningRequest,
    router as _skills_incubation_router,
    skill_century_compounders as skill_century_compounders,
    skill_century_sync_market as skill_century_sync_market,
    skill_incubation_add as skill_incubation_add,
    skill_incubation_evaluate as skill_incubation_evaluate,
    skill_incubation_pipeline as skill_incubation_pipeline,
    skill_incubation_remove as skill_incubation_remove,
    skill_institutional_catalysts as skill_institutional_catalysts,
    skill_pre_inflection_early_warning as skill_pre_inflection_early_warning,
    skill_smt_divergences as skill_smt_divergences,
)

router.include_router(_skills_incubation_router)

from web.routers.skills_discovery_lifecycle import (
    BigMoveSkillRequest as BigMoveSkillRequest,
    ExecutionGateSkillRequest as ExecutionGateSkillRequest,
    LifecycleSkillRequest as LifecycleSkillRequest,
    MagicTrendSkillRequest as MagicTrendSkillRequest,
    RatchetTrailSkillRequest as RatchetTrailSkillRequest,
    ScanAlertSkillRequest as ScanAlertSkillRequest,
    SectorDrilldownSkillRequest as SectorDrilldownSkillRequest,
    SendOpportunityTelegramRequest as SendOpportunityTelegramRequest,
    ThematicBasketScanSkillRequest as ThematicBasketScanSkillRequest,
    TopConvictionSkillRequest as TopConvictionSkillRequest,
    TrendingSkillRequest as TrendingSkillRequest,
    router as _skills_discovery_router,
    skill_big_move as skill_big_move,
    skill_execution_gate as skill_execution_gate,
    skill_lifecycle as skill_lifecycle,
    skill_lifecycle_ratchet_trail as skill_lifecycle_ratchet_trail,
    skill_magic_trend as skill_magic_trend,
    skill_portfolio_doctor as skill_portfolio_doctor,
    skill_prompts_proven as skill_prompts_proven,
    skill_scan_and_alert as skill_scan_and_alert,
    skill_sector_drilldown as skill_sector_drilldown,
    skill_send_opportunity_telegram as skill_send_opportunity_telegram,
    skill_thematic_baskets_list as skill_thematic_baskets_list,
    skill_thematic_baskets_scan as skill_thematic_baskets_scan,
    skill_top_conviction as skill_top_conviction,
    skill_trending as skill_trending,
    skill_universe_categories as skill_universe_categories,
)

router.include_router(_skills_discovery_router)


from web.routers.macro_telemetry_api import (
    GlobalMacroRequest,
    TelemetryEventsRequest,
    _compute_global_macro_sync,
    _compute_live_tickers_sync,
    _compute_market_overview_sync,
    _in_flight_snapshots,
    _in_flight_snapshots_lock,
    router as _macro_telemetry_router,
    skill_dashboard_snapshot,
    skill_fii_flow,
    skill_global_macro,
    skill_live_tickers,
    skill_market_overview,
    skill_portfolio_health,
    skill_tax_calculate,
    skill_tax_estimate,
    skill_tax_harvesting,
    skill_telemetry_clear,
    skill_telemetry_events,
    skill_telemetry_summary,
)

router.include_router(_macro_telemetry_router)


# ── Adversarial Debate Snapshot (extracted to web/routers/skills_debate.py) ──
from web.routers.skills_debate import (
    DebateSnapshotRequest as DebateSnapshotRequest,
    _debate_snapshot_sync as _debate_snapshot_sync,
    router as _skills_debate_router,
    skill_debate_snapshot as skill_debate_snapshot,
)

router.include_router(_skills_debate_router)


from web.routers.options_desk_api import (
    BlastTelegramRequest,
    ConvictionScoreRequest,
    GEXSnapshotRequest,
    TradePlanRequest,
    _CONVICTION_BG_TASKS,
    _fetch_options_and_spot,
    router as _options_desk_router,
    skill_conviction_score,
    skill_defined_risk_spreads,
    skill_gex_snapshot,
    skill_telegram_blast,
    skill_trade_plan,
)

router.include_router(_options_desk_router)


# FII flow, Telemetry, Portfolio Health, and Tax routes extracted to web/routers/macro_telemetry_api.py


# Options spread construction extracted to web/routers/options_desk_api.py


from web.routers.intelligence_api import (
    ChainIntegrityRequest,
    CouncilRequest,
    InstrumentResolveRequest,
    JournalAddRequest,
    MarketSessionRequest,
    ModelManifestRequest,
    PatternMatchSkillRequest,
    PersonaAnalyzeRequest,
    PersonaTrackRecordRequest,
    PostMortemRequest,
    RegisterExplosiveMoveRequest,
    Security360Request,
    StrategyManifestRequest,
    WhaleFlowsRequest,
    _persona_analyze_sync,
    _persona_council_sync,
    router as _intelligence_router,
    skill_evaluate_pattern_match,
    skill_get_learned_patterns,
    skill_instruments_resolve,
    skill_journal_add,
    skill_journal_list,
    skill_journal_stats,
    skill_market_session,
    skill_models_list,
    skill_models_manifest,
    skill_options_chain_integrity,
    skill_persona_analyze,
    skill_persona_council,
    skill_persona_post_mortem,
    skill_persona_track_records,
    skill_register_explosive_move,
    skill_security_360,
    skill_strategy_manifest,
    skill_terminal_target_setup,
    skill_whale_flows,
)

router.include_router(_intelligence_router)


# ── Fyers Prime, IV Surface & Causal F&O Edge Parity Skills (extracted) ──
from web.routers.skills_fyers_edge import (
    router as _skills_fyers_edge_router,
    skill_deployment_qualification as skill_deployment_qualification,
    skill_event_risk_shield as skill_event_risk_shield,
    skill_feed_watchdog as skill_feed_watchdog,
    skill_fno_edge_brief as skill_fno_edge_brief,
    skill_fyers_focus_shortlist as skill_fyers_focus_shortlist,
    skill_fyers_killswitch_status as skill_fyers_killswitch_status,
    skill_fyers_smart_orders as skill_fyers_smart_orders,
    skill_fyers_tx_audit as skill_fyers_tx_audit,
    skill_fyers_telemetry as skill_fyers_telemetry,
    skill_iv_surface as skill_iv_surface,
)

router.include_router(_skills_fyers_edge_router)
