"""
engine/auto_alert_engine.py
───────────────────────────
Real-Time Autonomous Market Alert Engine with Early-Warning Detection.

Monitors live quotes, options chains, and price structures to deliver
actionable alerts *on or before time* so traders can catch high-asymmetry
movements early rather than chasing extended breakouts.

Key Early-Warning Detectors:
  1. GAMMA_BLAST: Options Expiry Day OI unwinding (negative ΔOI) + Volume/OI
     turnover surge (>= 1.8x) + Spot reclaiming intraday VWAP.
     Detects both "EARLY_WARNING" (coiling) and "IGNITED" (active breakout).
  2. SQUEEZE_BREAKOUT: TTM Squeeze (Bollinger inside Keltner) with price coiled
     within 0.4% - 1.2% of VCP pivot / 20-day high with expanding RVOL.
  3. CIRCUIT_WARNING: Upper Circuit proximity alert (<1.5% below circuit ceiling)
     warning traders before liquidity locks and sellers vanish.
  4. SMC_SWEEP: Previous Day High/Low liquidity sweep with immediate wick rejection
     and Lower Timeframe CHoCH at institutional Order Blocks.
  5. CONFLUENCE_INFLECTION: Top-tier quantitative confluence triggers (Score >= 80).

Multi-Channel Dispatch:
  - Server-Sent Events (SSE) via `web.sse.event_bus` -> React Terminal UI
  - In-memory queryable circular buffer
  - Desktop notifications & optional Telegram push
"""

from __future__ import annotations

from contextlib import contextmanager
import logging
import threading
import time  # noqa: F401
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger("engine.auto_alert_engine")


def _surface_engine_exception(
    exc: BaseException,
    reason_prefix: str = "",
    action_taken: str = "Engine operational fallback",
) -> None:
    """Delegate engine exception handling to deduplicated telemetry (re-raises bugs)."""
    from engine.telemetry import record_throttled_incident

    record_throttled_incident(
        "engine.auto_alert_engine",
        exc,
        action_taken=action_taken,
        reason_prefix=reason_prefix,
    )


from config.constants import (
    FNO_INDEX_ROOTS,
    IST,
)

_UI_SECTOR_CAP = 5
_MULTIBAGGER_INTERVAL = 2700.0  # seconds (45 mins) during active equity sessions (09:15-15:30 IST)

from config.discovery_policy import (  # noqa: F401
    discovery_desk,
    get_discovery_policy,
    get_screener_desk_equities,
    resolve_desk_index_roots,
    resolve_desk_quote_symbols,
)


def _shutdown_executor_nonblocking(executor: Any) -> None:
    """Invoke non-blocking shutdown on pool executors when supported by runtime or mock double."""
    shutdown_fn = getattr(executor, "shutdown", None)
    if callable(shutdown_fn):
        shutdown_fn(wait=False, cancel_futures=True)


def _get_persistent_engine_pool(
    owner: Any, pool_key: str, max_workers: int, thread_name_prefix: str
) -> tuple[Any, bool]:
    """Return (executor, is_persistent), reusing real ThreadPoolExecutors across scan cycles."""
    import concurrent.futures as _cf

    tpe_cls = _cf.ThreadPoolExecutor
    is_real_tpe = (
        getattr(tpe_cls, "__module__", "") == "concurrent.futures.thread"
        and getattr(tpe_cls, "__name__", "") == "ThreadPoolExecutor"
    )
    pools = getattr(owner, "_persistent_scan_pools", None)
    if not isinstance(pools, dict):
        pools = {}
        owner._persistent_scan_pools = pools
    pool_lock = getattr(owner, "_persistent_scan_pools_lock", None)
    if pool_lock is None:
        pool_lock = threading.Lock()
        owner._persistent_scan_pools_lock = pool_lock

    if is_real_tpe:
        with pool_lock:
            entry = pools.get(pool_key)
            if entry is not None:
                cached_exec, cached_cls = entry
                if cached_cls is tpe_cls and not getattr(cached_exec, "_shutdown", False):
                    return cached_exec, True
            executor = tpe_cls(
                max_workers=max(1, int(max_workers)),
                thread_name_prefix=thread_name_prefix,
            )
            pools[pool_key] = (executor, tpe_cls)
            return executor, True

    executor = tpe_cls(
        max_workers=max(1, int(max_workers)),
        thread_name_prefix=thread_name_prefix,
    )
    return executor, False


def _cancel_pending_futures(futures: Any, *, owner: Any = None, retire_if_running: int = 2) -> None:
    from engine.scan_scheduler import cancel_and_retire_pending_futures

    cancel_and_retire_pending_futures(
        futures,
        owner=owner,
        shutdown_fn=_shutdown_executor_nonblocking,
        retire_if_running=retire_if_running,
    )


from engine.storage.alert_repository import (  # noqa: F401
    alert_repository,
    get_auto_alerts_file as get_auto_alerts_file,
    AUTO_ALERTS_FILE as AUTO_ALERTS_FILE,
)

from engine.lifecycle.trade_lifecycle_manager import (  # noqa: F401
    trade_lifecycle_manager,
)


# ── Modular Subsystems & Re-exports ─────────────────────────────────────────


from engine.alert_model import ActionableBlueprint, AutoAlert  # noqa: F401

from engine.alert_identity import canonical_alert_symbol, generate_alert_id  # noqa: F401

from engine.alert_expiry import (  # noqa: F401
    classify_expiry_type as classify_expiry_type,
    is_alert_option_premium_level,
)

from market.instruments import format_strike  # noqa: F401

from engine.alert_evaluator import (  # noqa: F401
    evaluate_alert_invalidation,
    evaluate_alert_targets_and_trailing,
)

from engine.detectors import (  # noqa: F401
    detect_circuit_proximity,
    detect_gamma_blast,
    detect_index_call_setup,
    detect_index_put_setup,
    detect_multibagger_breakouts,
    detect_opening_drive,
    detect_afternoon_thrust,
    detect_trend_day_pullback,
    detect_opening_range_breakout,
    detect_pre_inflection_dryup,
    detect_squeeze_breakout,
    get_multibagger_universe,
)


_INDEX_SYMS_SET = FNO_INDEX_ROOTS
DEFAULT_SCAN_INDEX_ROOTS: tuple[str, ...] = (
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "SENSEX",
)


def get_current_ist_session(ref_dt: Optional[datetime] = None) -> dict[str, bool]:
    """

    Evaluates current IST operational session status per institutional schedule & user discipline.

    Respects market trading holidays (Ganesh Chaturthi, Republic Day, etc.), weekends,

    and operational market windows.

    """

    from market.calendar import get_current_ist_session as _cal_get_current_ist_session

    return _cal_get_current_ist_session(ref_dt=ref_dt)


def expected_volume_fraction(
    minutes_from_open: float, total_session_minutes: float = 375.0
) -> float:
    """
    Returns expected cumulative volume fraction (0.03 to 1.0)
    for Indian markets (375m cash / historical NFO; 390m post-Dec 7 2026 NFO/BFO; 855m MCX).
    Models the institutional U-shaped cumulative volume profile proportional to session length.
    """
    sess_mins = max(60.0, float(total_session_minutes or 375.0))
    if minutes_from_open <= 0:
        return 0.03

    if minutes_from_open >= sess_mins:
        return 1.0

    # Normalize elapsed progress onto the canonical 375-minute U-curve so 390m derivatives
    # (09:15-15:45 IST) and extended sessions scale smoothly without premature 1.0 saturation.
    t = (minutes_from_open / sess_mins) * 375.0

    if t <= 15.0:  # Opening discovery
        return 0.03 + (t / 15.0) * 0.09  # 3% -> 12%

    elif t <= 45.0:  # Morning institutional drive
        return 0.12 + ((t - 15.0) / 30.0) * 0.13  # 12% -> 25%

    elif t <= 135.0:  # Morning trend continuation
        return 0.25 + ((t - 45.0) / 90.0) * 0.20  # 25% -> 45%

    elif t <= 255.0:  # Midday lull
        return 0.45 + ((t - 135.0) / 120.0) * 0.18  # 45% -> 63%

    elif t <= 345.0:  # Afternoon expiry & expansion
        return 0.63 + ((t - 255.0) / 90.0) * 0.22  # 63% -> 85%

    else:  # Closing auction / derivative tail acceleration
        return 0.85 + ((t - 345.0) / 30.0) * 0.15  # 85% -> 100%


def compute_time_of_day_rvol(
    current_vol: float,
    avg_daily_vol: float,
    ref_dt: Optional[datetime] = None,
    *,
    is_derivative: bool = True,
    exchange: str = "NFO",
) -> float:
    """
    Computes accurate Time-of-Day Relative Volume (TOD-RVOL).
    Derives segment close dynamically from market.rule_schedule so post-Dec 7 2026
    390-minute equity derivatives and MCX sessions normalize accurately.
    """
    if avg_daily_vol <= 0 or current_vol < 0:
        return 0.0

    now_ist = ref_dt or datetime.now(IST)
    if now_ist.tzinfo is None:
        now_ist = now_ist.replace(tzinfo=IST)
    else:
        now_ist = now_ist.astimezone(IST)

    exch_u = (exchange or "NFO").upper()
    open_mins = (9 * 60) if exch_u == "MCX" else (9 * 60 + 15)
    total_session_mins = 855.0 if exch_u == "MCX" else 375.0
    if exch_u != "MCX":
        try:
            from market.rule_schedule import cash_continuous_close, derivative_close

            close_t = (
                derivative_close(now_ist.date())
                if is_derivative or exch_u in ("NFO", "BFO")
                else cash_continuous_close(now_ist.date(), cas_eligible=False)
            )
            total_session_mins = float(max(60, (close_t.hour * 60 + close_t.minute) - open_mins))
        except Exception as e_sched:
            logger.debug(f"[AutoAlertEngine] TOD-RVOL schedule fallback: {e_sched}")

    mins_from_open = (now_ist.hour * 60 + now_ist.minute) - open_mins

    # Outside active market session, compare full day volume (fraction = 1.0)
    if mins_from_open < 0 or mins_from_open >= total_session_mins:
        fraction = 1.0
    else:
        fraction = expected_volume_fraction(
            float(mins_from_open), total_session_minutes=total_session_mins
        )

    expected_vol = max(1.0, avg_daily_vol * fraction)
    return round(float(current_vol) / expected_vol, 2)


class PostMarketDigestResult(list):
    """List of newly generated swing alerts with attached EOD MTM sweep metadata."""

    def __init__(
        self,
        items: Optional[list[AutoAlert]] = None,
        summary: Optional[dict[str, Any]] = None,
    ) -> None:

        super().__init__(items or [])

        self.summary: dict[str, Any] = summary or {
            "alerts_swept": 0,
            "trailing_stops_ratcheted": 0,
            "stagnation_warnings": 0,
            "physical_delivery_risks": 0,
            "fresh_swings": 0,
        }

    def __getitem__(self, key: Any) -> Any:

        if isinstance(key, str):
            return self.summary.get(key)

        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:

        return self.summary.get(key, default)


# ── Auto Alert Engine Core Class ───────────────────────────────────────────

from engine.eod_store import get_cached_ohlcv_batch  # noqa: F401
from engine.pipeline.alert_dispatcher import dispatch_alert  # noqa: F401
from engine.pipeline.gate_evaluator import compute_alert_policy_fingerprint  # noqa: F401
from engine.pipeline.index_directional_scanner import scan_index_directional_setups  # noqa: F401
from engine.pipeline.record_stages import (  # noqa: F401
    evaluate_post_stop_and_quarantine_gates,
    run_pre_scrutiny_record_stages,
)
from engine.pipeline.telegram_gate import evaluate_telegram_apex_gate  # noqa: F401

from engine.pipeline.engine_parts.admission_cluster import EngineAdmissionClusterMixin
from engine.pipeline.engine_parts.admission_commit import EngineAdmissionCommitMixin
from engine.pipeline.engine_parts.admission_dedup_consolidation import (
    EngineAdmissionDedupConsolidationMixin,
)
from engine.pipeline.engine_parts.admission_dedup_cooldowns import (
    EngineAdmissionDedupCooldownsMixin,
)
from engine.pipeline.engine_parts.admission_dedup_id import EngineAdmissionDedupIdMixin
from engine.pipeline.engine_parts.admission_dedup_lockout import EngineAdmissionDedupLockoutMixin
from engine.pipeline.engine_parts.admission_dedup_pacing import EngineAdmissionDedupPacingMixin
from engine.pipeline.engine_parts.admission_dispatch import EngineAdmissionDispatchMixin
from engine.pipeline.engine_parts.admission_prefilter import EngineAdmissionPrefilterMixin
from engine.pipeline.engine_parts.admission_scrutiny import EngineAdmissionScrutinyMixin
from engine.pipeline.engine_parts.alerts_query import EngineAlertsQueryMixin
from engine.pipeline.engine_parts.cycle_pools_and_ram import EngineCyclePoolsMixin
from engine.pipeline.engine_parts.cycle_quotes_ohlcv import EngineCycleQuotesOhlcvMixin
from engine.pipeline.engine_parts.decay_monitor import EngineDecayMonitorMixin
from engine.pipeline.engine_parts.early_warning_commit import EngineEarlyWarningCommitMixin
from engine.pipeline.engine_parts.early_warning_triggers import EngineEarlyWarningTriggersMixin
from engine.pipeline.engine_parts.enrichment import EngineEnrichmentMixin
from engine.pipeline.engine_parts.exit_execution import EngineExitExecutionMixin
from engine.pipeline.engine_parts.exit_handlers import EngineExitHandlersMixin
from engine.pipeline.engine_parts.exit_invalidation import EngineExitInvalidationMixin
from engine.pipeline.engine_parts.exit_quotes import EngineExitQuotesMixin
from engine.pipeline.engine_parts.main_loop import EngineMainLoopMixin
from engine.pipeline.engine_parts.milestone_tracker import EngineMilestoneTrackerMixin
from engine.pipeline.engine_parts.pre_dispatch_gates import EnginePreDispatchGatesMixin
from engine.pipeline.engine_parts.scan_afternoon_trend import EngineScanAfternoonTrendMixin
from engine.pipeline.engine_parts.scan_asymmetric_dryup import EngineScanAsymmetricDryupMixin
from engine.pipeline.engine_parts.scan_breakouts_a import EngineScanBreakoutsAMixin
from engine.pipeline.engine_parts.scan_gamma import EngineScanGammaMixin
from engine.pipeline.engine_parts.scan_index_suites import EngineScanIndexSuitesMixin
from engine.pipeline.engine_parts.scan_neutral_and_spark import EngineScanNeutralSparkMixin
from engine.pipeline.engine_parts.scan_nfo_prep import EngineScanNfoPrepMixin
from engine.pipeline.engine_parts.scan_nfo_runner import EngineScanNfoRunnerMixin
from engine.pipeline.engine_parts.scan_options_and_drives import EngineScanOptionsDrivesMixin
from engine.pipeline.engine_parts.scan_predator_orderflow import EngineScanPredatorOrderflowMixin
from engine.pipeline.engine_parts.scan_preopen_and_orb import EngineScanPreopenOrbMixin
from engine.pipeline.engine_parts.scan_scalp_and_darvas import EngineScanScalpDarvasMixin
from engine.pipeline.engine_parts.scan_session_radars import EngineScanSessionRadarsMixin
from engine.pipeline.engine_parts.scan_smc_retest import EngineScanSmcRetestMixin
from engine.pipeline.engine_parts.scan_swing_and_multibagger import EngineScanSwingMixin
from engine.pipeline.engine_parts.scanner_loops import EngineScannerLoopsMixin
from engine.pipeline.engine_parts.session_closing import EngineSessionClosingMixin
from engine.pipeline.engine_parts.session_rollover import EngineSessionRolloverMixin
from engine.pipeline.engine_parts.storage_init import EngineStorageInitMixin
from engine.pipeline.engine_parts.storage_persist import EngineStoragePersistMixin
from engine.pipeline.engine_parts.stream_crypto_and_registry import EngineStreamCryptoRegistryMixin
from engine.pipeline.engine_parts.stream_domestic import EngineStreamDomesticMixin
from engine.pipeline.engine_parts.target_prioritizer import EngineTargetPrioritizerMixin
from engine.pipeline.engine_parts.target_selection import EngineTargetSelectionMixin
from engine.pipeline.engine_parts.test_fixtures import EngineTestFixturesMixin

_EQUITY_NFO_POOL_NAME = "equity_nfo_main_pool"


# ── Auto Alert Engine Core Class ───────────────────────────────────────────


class AutoAlertEngine(
    EngineStorageInitMixin,
    EngineStoragePersistMixin,
    EngineAlertsQueryMixin,
    EngineTargetSelectionMixin,
    EnginePreDispatchGatesMixin,
    EngineEnrichmentMixin,
    EngineAdmissionPrefilterMixin,
    EngineAdmissionClusterMixin,
    EngineAdmissionDedupIdMixin,
    EngineAdmissionDedupConsolidationMixin,
    EngineAdmissionDedupLockoutMixin,
    EngineAdmissionDedupCooldownsMixin,
    EngineAdmissionDedupPacingMixin,
    EngineAdmissionScrutinyMixin,
    EngineAdmissionCommitMixin,
    EngineAdmissionDispatchMixin,
    EngineExitQuotesMixin,
    EngineExitHandlersMixin,
    EngineExitExecutionMixin,
    EngineExitInvalidationMixin,
    EngineEarlyWarningTriggersMixin,
    EngineEarlyWarningCommitMixin,
    EngineSessionRolloverMixin,
    EngineSessionClosingMixin,
    EngineMilestoneTrackerMixin,
    EngineDecayMonitorMixin,
    EngineTestFixturesMixin,
    EngineCycleQuotesOhlcvMixin,
    EngineTargetPrioritizerMixin,
    EngineCyclePoolsMixin,
    EngineScanGammaMixin,
    EngineScanBreakoutsAMixin,
    EngineScanSmcRetestMixin,
    EngineScanScalpDarvasMixin,
    EngineScanPredatorOrderflowMixin,
    EngineScanNeutralSparkMixin,
    EngineScanAsymmetricDryupMixin,
    EngineScanSwingMixin,
    EngineScanSessionRadarsMixin,
    EngineScanOptionsDrivesMixin,
    EngineScanAfternoonTrendMixin,
    EngineScanPreopenOrbMixin,
    EngineScanIndexSuitesMixin,
    EngineScanNfoPrepMixin,
    EngineScanNfoRunnerMixin,
    EngineStreamDomesticMixin,
    EngineStreamCryptoRegistryMixin,
    EngineScannerLoopsMixin,
    EngineMainLoopMixin,
):
    """Autonomous background monitoring, scrutiny, admission, exit, and dispatch engine (facade)."""

    @contextmanager
    def lock_guard(self):
        """Public re-entrant lock context manager for extracted pipeline collaborators."""
        with self._lock:
            yield

    def __init__(
        self,
        max_buffer: int = 1000,
        repository: Any = None,
        lifecycle: Any = None,
    ) -> None:
        self._init_engine_state(
            max_buffer=max_buffer,
            repository=repository,
            lifecycle=lifecycle,
        )

    def _fetch_index_5m_bars(self, _isym: str, _ex: str) -> Any:
        return self._get_cached_index_ohlcv(_isym, interval="5minute", exchange=_ex)

    def record_alert(self, alert: AutoAlert) -> bool:
        """

        Public entrypoint for recording alerts.

        Enforces multithreaded concurrency guard to prevent simultaneous opposing

        evaluations and duplicate in-flight processing for the same underlying asset.



        Breakout detectors evaluated under strict gates:

        - STAGE_1_TO_2_EXPANSION

        - PATTERN_COILING

        - ORB_PRIMED

        - INDEX_MICRO_SCALP

        - ORB_BREAKDOWN

        """

        clean_target = self._clean_sym(alert.symbol)

        # Pre-enrich F&O contracts for any eligible underlying so that options execution details
        # are attached and FNO_ONLY policy correctly recognizes them as derivative setups.
        from engine.option_resolver import is_index_symbol
        from engine.position_sizer import is_fno_symbol

        atype = str(getattr(alert, "alert_type", "") or "")
        stage = str(getattr(alert, "stage", "") or "")
        is_underlying_fno = is_index_symbol(clean_target) or is_fno_symbol(clean_target)
        is_cash_only_radar = atype in (
            "PRECURSOR_RADAR",
            "ASYMMETRIC_RADAR",
            "MULTIBAGGER",
            "STAGE_1_TO_2_EXPANSION",
            "RRG_SECTOR_ROTATION",
            "DCF_UNDERVALUED",
            "FORENSIC_GEM",
        )
        # Preserve F&O eligibility for EARLY_WARNING/STALK alerts on F&O/Index underlyings
        is_cash_desk_setup = is_cash_only_radar or (
            stage == "EARLY_WARNING" and not is_underlying_fno
        )

        is_fno_eligible = not is_cash_desk_setup and is_underlying_fno
        env_early = str(getattr(alert, "environment", "") or "").upper()
        aid_early = str(getattr(alert, "alert_id", "") or "")
        prov_early = str(
            (getattr(alert, "metrics", None) or {}).get("data_provenance", "")
            if isinstance(getattr(alert, "metrics", None), dict)
            else ""
        ).upper()
        is_sim_early = (
            env_early in ("TEST", "SIMULATION")
            or aid_early.startswith(("test-", "sim-"))
            or prov_early in ("SYNTHETIC", "MOCK", "TEST")
        )

        # Fast zero-REST gates BEFORE expensive F&O chain enrichment / TBT / OCM calls:
        # 1. Data integrity invariant
        if hasattr(alert, "validate_data_integrity") and callable(
            getattr(alert, "validate_data_integrity")
        ):
            try:
                res_int = alert.validate_data_integrity()
                if isinstance(res_int, (tuple, list)) and len(res_int) >= 2 and not res_int[0]:
                    logger.warning(
                        f"[AutoAlertEngine] 🛑 Data Integrity Veto for {clean_target} ({atype}): {res_int[1]}"
                    )
                    return False
            except Exception as e_int:
                logger.debug(f"[AutoAlertEngine] Early integrity check note: {e_int}")

        # 2. Discovery policy early rejection (cash-only under FNO_ONLY; stock F&O under INDEX_GG4_DESK)
        early_policy = get_discovery_policy()
        if early_policy.fno_only:
            ex_early = str(getattr(alert, "exchange", "") or "").upper()
            seg_early = str(getattr(alert, "segment", "") or "").upper()
            if (
                early_policy.index_gg4_desk
                and ex_early in ("NSE", "BSE", "NFO", "BFO", "")
                and not is_index_symbol(clean_target)
            ):
                if hasattr(alert, "record_audit"):
                    alert.record_audit(
                        "FOCUS_FILTERED",
                        f"Non-index alert ({clean_target}, seg={seg_early or 'UNKNOWN'}) excluded under INDEX_GG4_DESK policy",
                        actor="DISCOVERY_POLICY",
                    )
                return False
            if ex_early in ("NSE", "BSE"):
                has_contract_early = bool(
                    getattr(alert, "contract_symbol", None)
                    or getattr(alert, "option_type", None)
                    or getattr(alert, "derivative_type", None)
                )
                if not (
                    has_contract_early
                    or seg_early in ("FNO", "FNO_INDEX", "FNO_STOCK")
                    or is_fno_eligible
                ):
                    if hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "FOCUS_FILTERED",
                            f"Alert excluded under FNO_ONLY focus policy: exchange={ex_early}",
                            actor="DISCOVERY_POLICY",
                        )
                    return False

        # 3. In-flight duplicate/opposing evaluation lock check before calling broker REST
        now_early = time.time()
        with getattr(self, "_evaluating_symbols_lock", threading.Lock()):
            in_flight_early = getattr(self, "_evaluating_symbols", {}).get(clean_target)
            if in_flight_early:
                if in_flight_early.get("direction") != getattr(alert, "direction", ""):
                    logger.info(
                        f"[AutoAlertEngine] 🛑 In-flight opposing evaluation blocked for {clean_target}: "
                        f"{in_flight_early.get('direction')} already in flight ({in_flight_early.get('alert_type')}). "
                        f"Incoming opposing {getattr(alert, 'direction', '')} alert ({atype}) strictly blocked."
                    )
                    return False
                elif (now_early - float(in_flight_early.get("ts", 0))) < 5.0:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Duplicate evaluation in flight for {clean_target} ({atype}). Suppressed."
                    )
                    return False

        # 4. Detector degradation circuit breaker before option enrichment
        if not is_sim_early:
            try:
                from engine.detector_circuit_breaker import detector_circuit_breaker

                cb_ok, _, cb_reason = detector_circuit_breaker.evaluate_alert_allowed(atype)
                if not cb_ok:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Detector Circuit Breaker HALTED for {clean_target} ({atype}): {cb_reason}"
                    )
                    return False
            except Exception as e_cb_early:
                logger.warning(
                    f"[AutoAlertEngine] Early circuit breaker check failed closed for {clean_target} ({atype}): {e_cb_early}"
                )
                return False

        if is_fno_eligible and not getattr(alert, "contract_symbol", None):
            self._enrich_fno_contract_if_applicable(alert)

        # Dynamic Level-3 TBT Promotion (15-Slot 50-Depth Matrix):
        # Promote high-conviction F&O candidate to Fyers 15-slot TBT stream for sub-second microstructure validation
        if is_fno_eligible:
            try:
                from market.fyers_tbt_manager import (
                    fyers_tbt_manager,
                    resolve_tradable_tbt_symbol,
                )

                if getattr(fyers_tbt_manager, "is_connected", False):
                    target_tbt_sym = (
                        getattr(alert, "contract_symbol", None)
                        or resolve_tradable_tbt_symbol(alert.symbol)
                        or resolve_tradable_tbt_symbol(clean_target)
                    )
                    if target_tbt_sym:
                        fyers_tbt_manager.promote_jit_scout(
                            target_tbt_sym,
                            duration_sec=120.0,
                            reason=str(getattr(alert, "alert_type", "PRIMED_SETUP")),
                        )
            except Exception as _tbt_prom_err:
                logger.debug(f"[AutoAlertEngine] TBT JIT promotion non-fatal: {_tbt_prom_err}")

        # Proactively keep active F&O options chain warm in OptionsChainManager
        if is_fno_eligible:
            try:
                from market.oc_manager import get_oc_manager

                get_oc_manager().subscribe(clean_target)
            except Exception as _ocm_err:
                logger.debug(f"[AutoAlertEngine] OCM subscription note: {_ocm_err}")

        # Dynamic Market Calibration Enrichment (MarketDynamicsGovernor)
        if is_fno_eligible:
            try:
                from engine.market_dynamics_governor import get_market_dynamics_governor

                gov = get_market_dynamics_governor()
                cpr_t = (
                    alert.metrics.get("cpr_type")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
                adr_p = (
                    alert.metrics.get("adr_exhaustion_pct")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
                calib = gov.get_calibration(
                    clean_target or alert.symbol,
                    strategy=str(getattr(alert, "alert_type", "DEFAULT")),
                    cpr_type=cpr_t,
                    adr_exhaustion_pct=adr_p,
                )
                if alert.metrics is None or not isinstance(alert.metrics, dict):
                    alert.metrics = {}
                alert.metrics["dynamic_calibration"] = calib.to_dict()
                if not getattr(alert, "recommended_vehicle", None):
                    alert.recommended_vehicle = calib.preferred_vehicle
            except Exception as _calib_err:
                logger.debug(f"[AutoAlertEngine] Calibration enrichment non-fatal: {_calib_err}")

        policy = get_discovery_policy()

        if policy.fno_only:
            is_fno = False

            ex = str(getattr(alert, "exchange", "") or "").upper()

            if ex in ("NFO", "BFO"):
                is_fno = True

            elif ex in ("NSE", "BSE"):
                has_contract = bool(
                    getattr(alert, "contract_symbol", None)
                    or getattr(alert, "option_type", None)
                    or getattr(alert, "derivative_type", None)
                )

                seg = str(getattr(alert, "segment", "") or "").upper()

                if has_contract or seg in ("FNO", "FNO_INDEX", "FNO_STOCK") or is_fno_eligible:
                    is_fno = True
                    if not seg or seg == "EQUITY":
                        alert.segment = (
                            "FNO_INDEX" if is_index_symbol(clean_target) else "FNO_STOCK"
                        )

            if not is_fno or (
                policy.index_gg4_desk
                and ex in ("NSE", "BSE", "NFO", "BFO", "")
                and not is_index_symbol(clean_target)
            ):
                if hasattr(alert, "record_audit"):
                    alert.record_audit(
                        "FOCUS_FILTERED",
                        f"Alert excluded under {policy.profile} focus policy: exchange={ex}, symbol={clean_target}",
                        actor="DISCOVERY_POLICY",
                    )

                logger.debug(
                    "[AutoAlertEngine] Alert %s excluded by discovery policy %s",
                    getattr(alert, "alert_id", "unknown"),
                    policy.profile,
                )

                return False

        now = time.time()

        with getattr(self, "_evaluating_symbols_lock", threading.Lock()):
            in_flight = getattr(self, "_evaluating_symbols", {}).get(clean_target)

            if in_flight:
                if in_flight.get("direction") != alert.direction:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 In-flight opposing evaluation blocked for {clean_target}: "
                        f"{in_flight.get('direction')} already in flight ({in_flight.get('alert_type')}). "
                        f"Incoming opposing {alert.direction} alert ({alert.alert_type}) strictly blocked."
                    )

                    return False

                elif (now - float(in_flight.get("ts", 0))) < 5.0:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Duplicate evaluation in flight for {clean_target} ({alert.alert_type}). Suppressed."
                    )

                    return False

            if hasattr(self, "_evaluating_symbols"):
                self._evaluating_symbols[clean_target] = {
                    "direction": alert.direction,
                    "ts": now,
                    "alert_type": alert.alert_type,
                }

        try:
            return self._record_alert_impl(alert)

        finally:
            with getattr(self, "_evaluating_symbols_lock", threading.Lock()):
                if hasattr(self, "_evaluating_symbols"):
                    self._evaluating_symbols.pop(clean_target, None)


auto_alert_engine = AutoAlertEngine()


def get_auto_alert_engine() -> AutoAlertEngine:
    return auto_alert_engine
