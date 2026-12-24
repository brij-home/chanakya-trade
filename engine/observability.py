"""
engine/observability.py
────────────────────────
P3-A: Structured Observability, Correlation IDs, and SLO Metrics Engine.

Provides:
- Request/Job/Order correlation ID generation and propagation
- SLO (Service Level Objective) metric tracking per journey
- Data source freshness and stale-rate tracking per provider
- Health check aggregation (liveness + readiness + dependency health)
- Error budget tracking against SLO targets
- Structured log event emission with correlation context

Design principles:
- Thread-safe, non-blocking — observability NEVER crashes the caller
- All state is bounded (LRU + TTL) — no unbounded memory growth
- Every metric traces back to a correlation ID for root-cause analysis
"""

from __future__ import annotations
import logging

logger = logging.getLogger("engine.observability")


import contextvars
import logging
import time
import threading
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Iterator, Optional


# ── Correlation Context (contextvars) ────────────────────────────────────────

_CORRELATION_ID_VAR: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "correlation_id", default=None
)
_CORRELATION_SYMBOL_VAR: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "correlation_symbol", default=None
)


def set_correlation_context(
    correlation_id: Optional[str] = None, symbol: Optional[str] = None
) -> tuple[
    Optional[contextvars.Token[Optional[str]]],
    Optional[contextvars.Token[Optional[str]]],
]:
    """Set the correlation context and return reset tokens for try/finally cleanup."""
    tok_cid = _CORRELATION_ID_VAR.set(correlation_id) if correlation_id is not None else None
    tok_sym = _CORRELATION_SYMBOL_VAR.set(symbol) if symbol is not None else None
    return (tok_cid, tok_sym)


def reset_correlation_context(
    tokens: Optional[
        tuple[
            Optional[contextvars.Token[Optional[str]]],
            Optional[contextvars.Token[Optional[str]]],
        ]
    ] = None,
) -> None:
    """Restore previous correlation context from tokens (or clear if tokens is None)."""
    if tokens is None:
        clear_correlation_context()
        return
    tok_cid, tok_sym = tokens
    if tok_cid is not None:
        _CORRELATION_ID_VAR.reset(tok_cid)
    if tok_sym is not None:
        _CORRELATION_SYMBOL_VAR.reset(tok_sym)


def get_current_correlation_id() -> Optional[str]:
    """Retrieve current correlation ID from contextvars."""
    return _CORRELATION_ID_VAR.get()


def get_current_correlation_symbol() -> Optional[str]:
    """Retrieve current symbol from contextvars."""
    return _CORRELATION_SYMBOL_VAR.get()


def clear_correlation_context() -> None:
    """Clear the correlation context."""
    _CORRELATION_ID_VAR.set(None)
    _CORRELATION_SYMBOL_VAR.set(None)


class InstitutionalCorrelationFilter(logging.Filter):
    """
    Standard Python logging.Filter that enriches LogRecord with correlation attributes.
    Enables log formatters to output %(correlation_id)s and %(symbol)s automatically.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        cid = getattr(record, "correlation_id", None)
        if not cid or cid == "-":
            cid = get_current_correlation_id()
        sym = getattr(record, "symbol", None)
        if not sym or sym == "-":
            sym = get_current_correlation_symbol()
        record.correlation_id = cid or "-"
        record.symbol = sym or "-"
        return True


def install_institutional_correlation_filter(logger_name: Optional[str] = None) -> None:
    """
    Attach InstitutionalCorrelationFilter to the specified logger (or root if None).
    Guarantees idempotency so the filter is never attached more than once.
    """
    target = logging.getLogger(logger_name)
    for f in target.filters:
        if isinstance(f, InstitutionalCorrelationFilter):
            return
    target.addFilter(InstitutionalCorrelationFilter())


# ── Constants ────────────────────────────────────────────────────────────────

MAX_METRIC_HISTORY = 1000  # Rolling window of metric events
MAX_CORRELATION_IDS = 500  # Recent correlation IDs to retain for tracing
STALE_THRESHOLD_SECONDS = 120.0  # Consistent with options_chain_integrity


# ── Correlation ID ────────────────────────────────────────────────────────────


def new_correlation_id(prefix: str = "req") -> str:
    """
    Generate a new, globally unique correlation ID for request/job/order tracing.

    Format: {prefix}-{timestamp_ms}-{uuid8}
    Example: req-1725180000123-a3f7b2c1
    """
    ts_ms = int(time.time() * 1000)
    uid = uuid.uuid4().hex[:8]
    return f"{prefix}-{ts_ms}-{uid}"


# ── SLO Target Definitions ────────────────────────────────────────────────────


@dataclass
class SLOTarget:
    """Service Level Objective target for a critical user journey."""

    journey_id: str
    description: str
    # Latency SLO
    p95_latency_ms: float = 2000.0  # 95th-percentile target in ms
    p99_latency_ms: float = 5000.0  # 99th-percentile target in ms
    # Availability SLO
    availability_pct: float = 99.5  # % of requests that must succeed
    # Error budget: percentage of requests that may fail per rolling window
    error_budget_pct: float = 0.5


# P3-A defined SLO targets for critical ChanakyaTrade journeys
CRITICAL_JOURNEY_SLOS: dict[str, SLOTarget] = {
    "quote_fetch": SLOTarget(
        journey_id="quote_fetch",
        description="Live quote retrieval for a single instrument",
        p95_latency_ms=1000.0,
        p99_latency_ms=2500.0,
        availability_pct=98.0,
        error_budget_pct=2.0,
    ),
    "options_chain": SLOTarget(
        journey_id="options_chain",
        description="Options chain fetch and validation",
        p95_latency_ms=6000.0,
        p99_latency_ms=10000.0,
        availability_pct=98.0,
        error_budget_pct=2.0,
    ),
    "multi_agent_analyze": SLOTarget(
        journey_id="multi_agent_analyze",
        description="Full multi-agent debate and synthesis",
        p95_latency_ms=18000.0,
        p99_latency_ms=30000.0,
        availability_pct=95.0,
        error_budget_pct=5.0,
    ),
    "paper_order_submit": SLOTarget(
        journey_id="paper_order_submit",
        description="Paper order creation and state transition",
        p95_latency_ms=300.0,
        p99_latency_ms=800.0,
        availability_pct=99.9,
        error_budget_pct=0.1,
    ),
    "backtest_run": SLOTarget(
        journey_id="backtest_run",
        description="Strategy backtest execution",
        p95_latency_ms=30000.0,
        p99_latency_ms=120000.0,
        availability_pct=98.0,
        error_budget_pct=2.0,
    ),
}


# ── Metric Event ─────────────────────────────────────────────────────────────


@dataclass
class MetricEvent:
    """A single measured performance/availability event for a journey."""

    journey_id: str
    correlation_id: str
    latency_ms: float
    success: bool
    error_type: Optional[str] = None
    provider: Optional[str] = None
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp_epoch: Optional[float] = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("timestamp_epoch", None)
        return d


# ── Data Source Freshness Tracker ────────────────────────────────────────────


@dataclass
class ProviderFreshnessRecord:
    """Per-provider freshness tracking."""

    provider: str
    last_success_at: Optional[float] = None  # epoch seconds
    last_failure_at: Optional[float] = None  # epoch seconds
    last_tick_at: Optional[float] = None  # epoch seconds (WS streaming liveness)
    total_requests: int = 0
    total_ticks: int = 0
    stale_count: int = 0
    error_count: int = 0
    consecutive_errors: int = 0

    @property
    def age_seconds(self) -> Optional[float]:
        if self.last_success_at is None:
            return None
        return time.time() - self.last_success_at

    @property
    def is_stale(self) -> bool:
        """
        Check if the provider is returning or experiencing stale data.

        Institutional provenance semantics:
        1. If no success has occurred, it is only stale if requests were attempted and failed.
        2. If last_success_at is within STALE_THRESHOLD_SECONDS, it is fresh (not stale).
        3. If last_success_at exceeds STALE_THRESHOLD_SECONDS:
           - If Indian markets are closed (weekends, off-market hours), quotes do not update
             continuously, so elapsed time does not indicate staleness.
           - If the provider is an auxiliary/fallback source (e.g. yfinance, secondary broker)
             rather than the active primary data broker, elapsed time does not indicate staleness
             unless it actively experienced consecutive errors or explicit stale responses.
           - If the provider is the active primary data broker during open market hours and no
             quote has arrived in >120s, it is genuinely stale.
        """
        if self.last_success_at is None:
            return self.total_requests > 0 and self.error_count == self.total_requests

        age = self.age_seconds
        if age is None or age <= STALE_THRESHOLD_SECONDS:
            return False

        # If age > STALE_THRESHOLD_SECONDS, verify market hours across Indian segments and active primary role
        try:
            from market.calendar import is_market_open

            if not (is_market_open("NSE") or is_market_open("BSE") or is_market_open("MCX")):
                return False
        except Exception as e_suppressed:
            logger.debug(f"[engine.observability] Non-fatal exception suppressed: {e_suppressed}")

        try:
            from brokers.session import get_data_broker_key

            primary = (get_data_broker_key() or "").lower()
            prov_lower = self.provider.lower()
            if primary and prov_lower != primary and prov_lower != "primary":
                return self.consecutive_errors > 0 and self.stale_count > 0
        except Exception as e_suppressed:
            logger.debug(f"[engine.observability] Non-fatal exception suppressed: {e_suppressed}")

        return True

    @property
    def stale_rate_pct(self) -> float:
        if self.total_requests == 0:
            return 0.0
        return round(self.stale_count / self.total_requests * 100, 2)

    @property
    def error_rate_pct(self) -> float:
        if self.total_requests == 0:
            return 0.0
        return round(self.error_count / self.total_requests * 100, 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "last_success_at": datetime.fromtimestamp(
                self.last_success_at, tz=timezone.utc
            ).isoformat()
            if self.last_success_at
            else None,
            "age_seconds": self.age_seconds,
            "is_stale": self.is_stale,
            "total_requests": self.total_requests,
            "total_ticks": self.total_ticks,
            "stale_count": self.stale_count,
            "stale_rate_pct": self.stale_rate_pct,
            "error_count": self.error_count,
            "error_rate_pct": self.error_rate_pct,
            "consecutive_errors": self.consecutive_errors,
            "health": "HEALTHY"
            if not self.is_stale and self.consecutive_errors == 0
            else "DEGRADED"
            if self.consecutive_errors < 3
            else "UNHEALTHY",
        }


# ── Observability Registry (singleton) ───────────────────────────────────────


class ObservabilityRegistry:
    """
    Thread-safe singleton registry for correlation IDs, SLO metrics, and provider health.

    All public methods are non-blocking and exception-safe.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._metrics: deque[MetricEvent] = deque(maxlen=MAX_METRIC_HISTORY)
        self._journey_metrics: dict[str, deque[MetricEvent]] = defaultdict(
            lambda: deque(maxlen=MAX_METRIC_HISTORY)
        )
        self._correlation_ids: deque[str] = deque(maxlen=MAX_CORRELATION_IDS)
        self._provider_freshness: dict[str, ProviderFreshnessRecord] = {}
        self._queue_samples: dict[str, dict[str, Any]] = {}
        self._startup_time = time.time()

    # ── Correlation ───────────────────────────────────────────────────────────

    def register_correlation_id(self, cid: str) -> None:
        """Register a correlation ID for traceability."""
        try:
            with self._lock:
                self._correlation_ids.append(cid)
        except Exception as e_suppressed:
            logger.debug(f"[engine.observability] Non-fatal exception suppressed: {e_suppressed}")

    def recent_correlation_ids(self, limit: int = 20) -> list[str]:
        try:
            with self._lock:
                ids = list(self._correlation_ids)
            return list(reversed(ids))[:limit]
        except Exception:
            return []

    # ── SLO Metrics ───────────────────────────────────────────────────────────

    def record_metric(
        self,
        journey_id: str,
        latency_ms: float,
        success: bool,
        correlation_id: Optional[str] = None,
        error_type: Optional[str] = None,
        provider: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        """Record a single journey measurement for SLO tracking."""
        try:
            cid = correlation_id or new_correlation_id("metric")
            event = MetricEvent(
                journey_id=journey_id,
                correlation_id=cid,
                latency_ms=latency_ms,
                success=success,
                error_type=error_type,
                provider=provider,
                metadata=metadata or {},
                timestamp_epoch=time.time(),
            )
            with self._lock:
                self._metrics.append(event)
                self._journey_metrics[journey_id].append(event)
        except Exception as e_suppressed:
            logger.debug(f"[engine.observability] Non-fatal exception suppressed: {e_suppressed}")

    def _collect_metrics_locked(self) -> list[MetricEvent]:
        """Collect per-journey metrics plus any legacy direct _metrics entries without duplicates."""
        collected: list[MetricEvent] = []
        seen_ids: set[int] = set()
        for q in self._journey_metrics.values():
            for ev in q:
                ev_id = id(ev)
                if ev_id not in seen_ids:
                    seen_ids.add(ev_id)
                    collected.append(ev)
        for ev in self._metrics:
            ev_id = id(ev)
            if ev_id not in seen_ids:
                seen_ids.add(ev_id)
                collected.append(ev)
        return collected

    def clear_metrics(self) -> None:
        """Clear recorded journey metrics, queue samples, and provider freshness state."""
        with self._lock:
            self._metrics.clear()
            self._journey_metrics.clear()
            self._queue_samples.clear()
            self._provider_freshness.clear()

    @contextmanager
    def trace_span(
        self,
        journey_id: str,
        *,
        correlation_id: Optional[str] = None,
        symbol: Optional[str] = None,
        provider: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Iterator[str]:
        """Measure journey latency, bind correlation contextvars, and emit RED metrics."""
        cid = correlation_id or get_current_correlation_id() or new_correlation_id(journey_id[:6])
        self.register_correlation_id(cid)
        tok_cid = _CORRELATION_ID_VAR.set(cid)
        tok_sym = _CORRELATION_SYMBOL_VAR.set(symbol) if symbol is not None else None
        t0 = time.perf_counter()
        ok = False
        err_type: Optional[str] = None
        try:
            yield cid
            ok = True
        except BaseException as exc:
            err_type = type(exc).__name__
            raise
        finally:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            self.record_metric(
                journey_id=journey_id,
                latency_ms=elapsed_ms,
                success=ok,
                correlation_id=cid,
                error_type=err_type,
                provider=provider,
                metadata=metadata,
            )
            _CORRELATION_ID_VAR.reset(tok_cid)
            if tok_sym is not None:
                _CORRELATION_SYMBOL_VAR.reset(tok_sym)

    def record_queue_sample(
        self,
        queue_name: str,
        *,
        depth: int,
        oldest_age_ms: float = 0.0,
        capacity: int = 0,
        warn_age_ms: float = 5000.0,
    ) -> dict[str, Any]:
        """Record bounded queue saturation & oldest-item age telemetry (Finding F10)."""
        q_key = str(queue_name or "default").strip()
        q_depth = max(0, int(depth))
        q_age = max(0.0, float(oldest_age_ms))
        q_cap = max(0, int(capacity))
        util_pct = round((q_depth / q_cap) * 100.0, 2) if q_cap > 0 else None
        breach = q_age > float(warn_age_ms) or (util_pct is not None and util_pct >= 90.0)
        sample = {
            "queue_name": q_key,
            "depth": q_depth,
            "oldest_age_ms": round(q_age, 2),
            "capacity": q_cap,
            "utilization_pct": util_pct,
            "warn_age_ms": float(warn_age_ms),
            "queue_age_breach": bool(breach),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._queue_samples[q_key] = sample
        return sample

    def get_red_metrics_report(self, *, window_seconds: float = 900.0) -> dict[str, Any]:
        """Compute Rate, Error, Duration (RED) percentiles per journey/provider + Queue-Age."""
        win = max(1.0, float(window_seconds))
        cutoff = time.time() - win
        with self._lock:
            metrics = self._collect_metrics_locked()
            queues = dict(self._queue_samples)

        filtered: list[MetricEvent] = []
        for m in metrics:
            ts = m.timestamp_epoch
            if ts is None:
                try:
                    ts = datetime.fromisoformat(m.timestamp).timestamp()
                    m.timestamp_epoch = ts
                except ValueError:
                    filtered.append(m)
                    continue
            if ts >= cutoff:
                filtered.append(m)

        def _summarize(ev_list: list[MetricEvent]) -> dict[str, Any]:
            n = len(ev_list)
            errs = sum(1 for e in ev_list if not e.success)
            lats = sorted(float(e.latency_ms) for e in ev_list)

            def _pct(q: float) -> Optional[float]:
                if not lats:
                    return None
                idx = min(n - 1, max(0, int((n - 1) * q)))
                return round(lats[idx], 3)

            return {
                "count": n,
                "rate_per_sec": round(n / win, 4),
                "error_count": errs,
                "error_rate_pct": round((errs / n) * 100.0, 2) if n > 0 else 0.0,
                "p50_ms": _pct(0.50),
                "p95_ms": _pct(0.95),
                "p99_ms": _pct(0.99),
            }

        by_journey: dict[str, list[MetricEvent]] = defaultdict(list)
        by_provider: dict[str, list[MetricEvent]] = defaultdict(list)
        for ev in filtered:
            by_journey[ev.journey_id].append(ev)
            by_provider[ev.provider or "internal"].append(ev)

        queue_alerts = [q for q in queues.values() if bool(q.get("queue_age_breach"))]
        return {
            "as_of": datetime.now(timezone.utc).isoformat(),
            "window_seconds": win,
            "total_events": len(filtered),
            "by_journey": {k: _summarize(v) for k, v in sorted(by_journey.items())},
            "by_provider": {k: _summarize(v) for k, v in sorted(by_provider.items())},
            "queues": queues,
            "queue_age_alerts": queue_alerts,
            "overall_status": "DEGRADED" if queue_alerts else "HEALTHY",
        }

    def get_metrics_snapshot(self) -> list[MetricEvent]:
        """Return a shallow thread-safe copy of recorded journey metrics."""
        with self._lock:
            return self._collect_metrics_locked()

    def get_slo_report(
        self,
        journey_id: Optional[str] = None,
        window_seconds: Optional[float] = 900.0,
    ) -> dict[str, Any]:
        """
        Compute SLO compliance report for one or all journeys.

        Returns per-journey: availability, p95/p99 latency vs targets,
        error budget consumption, and SLO breach status.
        Evaluates a rolling time window (default 900s = 15m) and excludes
        off-market queries from triggering live SLO breaches.
        """
        try:
            with self._lock:
                if journey_id and journey_id in self._journey_metrics:
                    j_ids = {id(ev) for ev in self._journey_metrics[journey_id]}
                    metrics = list(self._journey_metrics[journey_id])
                    for ev in self._metrics:
                        if ev.journey_id == journey_id and id(ev) not in j_ids:
                            metrics.append(ev)
                else:
                    metrics = self._collect_metrics_locked()

            now_ts = time.time()
            if window_seconds is not None:
                cutoff_ts = now_ts - window_seconds
                filtered_metrics = []
                for m in metrics:
                    ts = m.timestamp_epoch
                    if ts is None:
                        try:
                            ts = datetime.fromisoformat(m.timestamp).timestamp()
                            m.timestamp_epoch = ts
                        except Exception:
                            filtered_metrics.append(m)
                            continue
                    if ts >= cutoff_ts:
                        filtered_metrics.append(m)
                metrics = filtered_metrics

            if journey_id:
                metrics = [m for m in metrics if m.journey_id == journey_id]

            # Group by journey_id
            by_journey: dict[str, list[MetricEvent]] = defaultdict(list)
            for m in metrics:
                by_journey[m.journey_id].append(m)

            reports: dict[str, dict[str, Any]] = {}
            for jid, events in by_journey.items():
                slo = CRITICAL_JOURNEY_SLOS.get(jid)
                total = len(events)
                successes = sum(1 for e in events if e.success)
                latencies = sorted(e.latency_ms for e in events)

                availability_actual = (successes / total * 100) if total > 0 else 100.0
                p95 = latencies[int(total * 0.95) - 1] if total >= 20 else None
                p99 = latencies[int(total * 0.99) - 1] if total >= 100 else None

                all_off_market = len(events) > 0 and all(
                    bool(e.metadata.get("off_market", False)) for e in events
                )

                error_budget_consumed: Optional[float] = None
                slo_breach = False
                if slo:
                    error_budget_consumed = round(
                        max(
                            0.0,
                            (slo.availability_pct - availability_actual)
                            / slo.error_budget_pct
                            * 100,
                        ),
                        1,
                    )
                    if not all_off_market:
                        failures = total - successes
                        availability_breached = availability_actual < slo.availability_pct and (
                            failures >= 3 or total >= 100
                        )
                        # Require statistically significant sample size (>= 50 measurements) before declaring latency breach
                        latency_breached = bool(
                            total >= 50 and p95 is not None and p95 > slo.p95_latency_ms
                        )
                        slo_breach = availability_breached or latency_breached

                reports[jid] = {
                    "journey_id": jid,
                    "description": slo.description if slo else jid,
                    "total_measurements": total,
                    "availability_pct": round(availability_actual, 3),
                    "slo_availability_target": slo.availability_pct if slo else None,
                    "p95_latency_ms": p95,
                    "p99_latency_ms": p99,
                    "slo_p95_target_ms": slo.p95_latency_ms if slo else None,
                    "slo_p99_target_ms": slo.p99_latency_ms if slo else None,
                    "error_budget_consumed_pct": error_budget_consumed,
                    "slo_breach": slo_breach,
                    "status": "BREACHED" if slo_breach else "OK",
                }

            return {
                "as_of": datetime.now(timezone.utc).isoformat(),
                "uptime_seconds": round(time.time() - self._startup_time, 1),
                "journeys": reports,
                "overall_status": "BREACHED"
                if any(r.get("slo_breach") for r in reports.values())
                else "OK",
            }
        except Exception as exc:
            return {"error": str(exc), "status": "ERROR"}

    # ── Provider Freshness ────────────────────────────────────────────────────

    def record_provider_tick(self, provider: str) -> None:
        """Record a live WebSocket tick without inflating REST total_requests/error_rate_pct."""
        try:
            now_ts = time.time()
            with self._lock:
                rec = self._provider_freshness.setdefault(
                    provider, ProviderFreshnessRecord(provider=provider)
                )
                rec.last_success_at = now_ts
                rec.last_tick_at = now_ts
                rec.total_ticks += 1
        except Exception as e_suppressed:
            logger.debug(f"[engine.observability] Non-fatal exception suppressed: {e_suppressed}")

    def record_provider_success(self, provider: str) -> None:
        """Record a successful data fetch from a provider."""
        try:
            with self._lock:
                rec = self._provider_freshness.setdefault(
                    provider, ProviderFreshnessRecord(provider=provider)
                )
                rec.last_success_at = time.time()
                rec.total_requests += 1
                rec.consecutive_errors = 0
        except Exception as e_suppressed:
            logger.debug(f"[engine.observability] Non-fatal exception suppressed: {e_suppressed}")

    def record_provider_error(self, provider: str, is_stale: bool = False) -> None:
        """Record a provider fetch error or stale response."""
        try:
            with self._lock:
                rec = self._provider_freshness.setdefault(
                    provider, ProviderFreshnessRecord(provider=provider)
                )
                rec.last_failure_at = time.time()
                rec.total_requests += 1
                rec.error_count += 1
                rec.consecutive_errors += 1
                if is_stale:
                    rec.stale_count += 1
        except Exception as e_suppressed:
            logger.debug(f"[engine.observability] Non-fatal exception suppressed: {e_suppressed}")

    def get_provider_health(self) -> dict[str, Any]:
        """Return freshness and health status for all tracked providers."""
        try:
            with self._lock:
                records = {k: v.to_dict() for k, v in self._provider_freshness.items()}

            if not records:
                overall_health = "HEALTHY"
            else:
                try:
                    from brokers.session import get_data_broker_key

                    primary_key = (get_data_broker_key() or "").lower()
                except Exception:
                    primary_key = ""

                primary_rec = None
                if primary_key and primary_key in records:
                    primary_rec = records[primary_key]
                elif "fyers" in records:
                    primary_rec = records["fyers"]

                if primary_rec:
                    # Primary broker authority: primary data feed determines operational health
                    if primary_rec.get("health") == "UNHEALTHY":
                        overall_health = "UNHEALTHY"
                    elif primary_rec.get("health") == "DEGRADED":
                        overall_health = "DEGRADED"
                    else:
                        overall_health = "HEALTHY"
                elif all(r.get("health") == "UNHEALTHY" for r in records.values()):
                    overall_health = "UNHEALTHY"
                elif any(r.get("health") in ("DEGRADED", "UNHEALTHY") for r in records.values()):
                    overall_health = "DEGRADED"
                else:
                    overall_health = "HEALTHY"

            return {
                "as_of": datetime.now(timezone.utc).isoformat(),
                "providers": records,
                "overall_health": overall_health,
            }
        except Exception as exc:
            return {"error": str(exc), "overall_health": "UNKNOWN"}

    # ── Liveness / Readiness ─────────────────────────────────────────────────

    def get_liveness(self) -> dict[str, Any]:
        """
        Liveness probe: is the process alive and functioning?
        Kubernetes/load-balancer compatible — returns 200 if alive.
        """
        return {
            "status": "alive",
            "uptime_seconds": round(time.time() - self._startup_time, 1),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def get_readiness(self) -> dict[str, Any]:
        """
        Readiness probe: is the service ready to serve traffic?
        Checks provider health, Fyers circuit breaker/rate gate, and emergency lockouts.
        """
        try:
            with self._lock:
                provider_items = list(self._provider_freshness.items())
            provider_health = {k: v.to_dict() for k, v in provider_items}

            unhealthy_providers = [
                p for p, h in provider_health.items() if h.get("health") == "UNHEALTHY"
            ]
            degraded_providers = [
                p for p, h in provider_health.items() if h.get("health") == "DEGRADED"
            ]

            open_breakers: list[str] = []
            try:
                from market.fyers_circuit_breaker import get_fyers_circuit_breaker

                cb_diag = get_fyers_circuit_breaker().get_diagnostics() or {}
                if cb_diag.get("is_tripped"):
                    open_breakers = list(cb_diag.get("open_planes") or ["FYERS"])
            except Exception as e_suppressed:
                logger.debug(f"[observability] Non-fatal exception suppressed: {e_suppressed}")

            rate_exhausted = False
            try:
                from market.fyers_rate_gate import get_fyers_rate_gate

                rg_stat = get_fyers_rate_gate().get_diagnostics() or {}
                rate_exhausted = bool(rg_stat.get("daily_quota_exhausted"))
            except Exception as e_suppressed:
                logger.debug(f"[observability] Non-fatal exception suppressed: {e_suppressed}")

            emergency_lockout = False
            try:
                from engine.order_lifecycle import is_emergency_lockout_active

                locked_res = is_emergency_lockout_active()
                emergency_lockout = bool(
                    locked_res[0] if isinstance(locked_res, tuple) else locked_res
                )
            except Exception as e_suppressed:
                logger.debug(f"[observability] Non-fatal exception suppressed: {e_suppressed}")

            ready = (
                len(unhealthy_providers) == 0
                and len(open_breakers) == 0
                and not rate_exhausted
                and not emergency_lockout
            )
            return {
                "status": "ready" if ready else "not_ready",
                "checks": {
                    "provider_health": "pass"
                    if (not unhealthy_providers and not degraded_providers)
                    else ("degraded" if not unhealthy_providers else "unhealthy"),
                    "unhealthy_providers": unhealthy_providers,
                    "degraded_providers": degraded_providers,
                    "open_circuit_breakers": open_breakers,
                    "rate_quota_exhausted": rate_exhausted,
                    "emergency_lockout": emergency_lockout,
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        except Exception as exc:
            return {"status": "error", "error": str(exc)}


# ── Module-Level Singleton ────────────────────────────────────────────────────

_registry: Optional[ObservabilityRegistry] = None
_registry_lock = threading.Lock()


def get_registry() -> ObservabilityRegistry:
    """Get or create the global ObservabilityRegistry singleton."""
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = ObservabilityRegistry()
    return _registry


@contextmanager
def trace_span(
    journey_id: str,
    *,
    correlation_id: Optional[str] = None,
    symbol: Optional[str] = None,
    provider: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> Iterator[str]:
    """Module-level helper wrapping `get_registry().trace_span(...)`."""
    with get_registry().trace_span(
        journey_id,
        correlation_id=correlation_id,
        symbol=symbol,
        provider=provider,
        metadata=metadata,
    ) as cid:
        yield cid
