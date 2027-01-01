"""
engine/shadow_evaluator.py
──────────────────────────
Shadow Candidate Evaluator, Episode Deduplication & Suppressor Ablation Engine.

Institutional Mandates (S02 & S03):
1. Measure Missed Opportunities Alongside Prevented Noise (S02):
   - Records shadow candidates that pass non-negotiable safety gates but are blocked
     by empirical strategy filters (Learning lockouts, RSI exhaustion, VWAP trend conflict,
     Time-of-day theta trap).
   - Deduplicates underlying episodes so multiple option strikes or detectors on the
     same move do not multiply one market event into separate instances.
   - Evaluates forward price action to measure:
     * Avoided Adverse Move: Price hit stop loss (suppressor saved capital).
     * Missed Favorable Move: Price reached target without hitting stop (suppressor missed move).
   - Produces ablation analytics to assess whether each suppressor has positive expectancy.

2. Three-Stage Lifecycle & Latency SLA (S03):
   - Enforces clean separation of preparation (STALK), trigger (PRIMED), and tradeability (IGNITED).
   - Tracks granular timestamps: first_evidence_ts, trigger_ts, eval_ts, enrichment_ts, dispatch_ts.
   - Computes p50/p95/p99 latency by stage.
   - Enforces Entry-Validity Budget: If current price exceeds max acceptable entry
     (no_chase_boundary) or queue age is stale, candidate is downgraded with explicit NO CHASE.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import numpy as np

from config.constants import IST
from config.paths import app_data_path
from engine.alert_identity import canonical_alert_symbol

logger = logging.getLogger("engine.shadow_evaluator")


def get_shadow_candidates_file() -> Path:
    return app_data_path("shadow_candidates.json")


@dataclass
class ShadowCandidate:
    """Immutable record of an alert candidate suppressed by empirical strategy filters."""

    candidate_id: str
    symbol: str
    canonical_symbol: str
    direction: str  # "BULLISH" | "BEARISH"
    alert_type: str
    entry_level: float
    stop_loss: float
    target_level: float
    underlying_spot: float
    suppressed_by_gate: str
    suppression_reason: str
    session_id: str
    recorded_at: str
    recorded_ts: float
    episode_id: str
    feature_snapshot: dict[str, Any] = field(default_factory=dict)
    # Forward Outcome Evaluation
    evaluated: bool = False
    forward_high: Optional[float] = None
    forward_low: Optional[float] = None
    avoided_adverse_move: Optional[bool] = None  # True if hit SL
    missed_favorable_move: Optional[bool] = None  # True if hit target without SL
    net_outcome_r: Optional[float] = None
    evaluation_notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LatencyTelemetrySnapshot:
    """Granular latency measurements across the candidate interception funnel."""

    candidate_id: str
    first_evidence_ts: float
    trigger_ts: float
    eval_ts: float
    enrichment_ts: float
    dispatch_ts: float
    entry_validity_budget_seconds: float = 60.0

    @property
    def detection_latency_ms(self) -> Optional[float]:
        """Time from trigger event to policy decision. Returns None if ordering invalid."""
        if self.eval_ts >= self.trigger_ts > 0:
            return round((self.eval_ts - self.trigger_ts) * 1000.0, 2)
        return None

    @property
    def enrichment_latency_ms(self) -> Optional[float]:
        """Time to resolve active contract, option chain snapshot & Greeks."""
        if self.enrichment_ts >= self.eval_ts > 0:
            return round((self.enrichment_ts - self.eval_ts) * 1000.0, 2)
        return None

    @property
    def dispatch_latency_ms(self) -> Optional[float]:
        """Time from enrichment to SSE broadcast & channel outbox."""
        if self.dispatch_ts >= self.enrichment_ts > 0:
            return round((self.dispatch_ts - self.enrichment_ts) * 1000.0, 2)
        return None

    @property
    def total_pipeline_latency_ms(self) -> Optional[float]:
        """Total elapsed duration from trigger to channel dispatch."""
        if self.dispatch_ts >= self.trigger_ts > 0:
            return round((self.dispatch_ts - self.trigger_ts) * 1000.0, 2)
        return None

    @property
    def is_within_entry_validity_budget(self) -> Optional[bool]:
        """Determines if the candidate reached execution queue within valid entry window."""
        if self.dispatch_ts < self.trigger_ts or self.trigger_ts <= 0:
            return None
        elapsed = self.dispatch_ts - self.trigger_ts
        return elapsed <= self.entry_validity_budget_seconds


def _is_long_premium_candidate(cand: ShadowCandidate) -> bool:
    """Detect long CE/PE premium barriers stored on a BEARISH/BULLISH underlying candidate."""
    pt = str((cand.feature_snapshot or {}).get("payoff_type") or "").upper()
    if pt in ("LONG_OPTION", "LONG_CALL", "LONG_PUT", "OPTION_BUY"):
        return True
    if (
        cand.underlying_spot > 0
        and cand.entry_level > 0
        and cand.underlying_spot > (4.0 * cand.entry_level)
        and cand.stop_loss < cand.entry_level < cand.target_level
    ):
        return True
    return False


_NON_DIRECTIONAL_ALERT_TYPES: frozenset[str] = frozenset(
    {
        "DEFINED_RISK_NEUTRAL",
        "IRON_CONDOR",
        "IRON_FLY",
        "CALENDAR_SPREAD",
        "RATIO_BACKSPREAD",
        "STRANGLE",
        "STRADDLE",
    }
)

_NON_DIRECTIONAL_PAYOFF_TYPES: frozenset[str] = frozenset(
    {
        "IRON_CONDOR",
        "IRON_FLY",
        "CALENDAR_SPREAD",
        "RATIO_BACKSPREAD",
        "STRANGLE",
        "STRADDLE",
        "CREDIT_SPREAD",
        "DEBIT_SPREAD",
        "BULL_PUT_SPREAD",
        "BEAR_CALL_SPREAD",
        "BULL_CALL_SPREAD",
        "BEAR_PUT_SPREAD",
        "MULTI_LEG",
        "DEFINED_RISK_NEUTRAL",
        "NEUTRAL_SPREAD",
    }
)


def _is_non_directional_or_multi_leg_candidate(cand: ShadowCandidate) -> bool:
    """True for neutral/multi-leg spread structures that cannot be scored as a single underlying path."""
    dir_u = str(cand.direction or "").upper().strip()
    atype_u = str(cand.alert_type or "").upper().strip()
    pt_u = str((cand.feature_snapshot or {}).get("payoff_type") or "").upper().strip()
    if dir_u in ("NEUTRAL", "UNKNOWN", ""):
        return True
    if atype_u in _NON_DIRECTIONAL_ALERT_TYPES:
        return True
    if pt_u in _NON_DIRECTIONAL_PAYOFF_TYPES:
        return True
    return False


def _has_mismatched_barrier_scale(cand: ShadowCandidate) -> bool:
    """Reject candidates where entry_level and stop/target sit on incompatible scales (e.g. spot 25,149 vs spread credit 67)."""
    entry = float(cand.entry_level or 0.0)
    sl = float(cand.stop_loss or 0.0)
    tgt = float(cand.target_level or 0.0)
    if entry <= 0.0 or sl <= 0.0 or tgt <= 0.0:
        return False
    if _is_long_premium_candidate(cand):
        # Long option targets can legitimately be >4x entry premium; only reject impossible SL or spot-scale barriers
        return sl >= entry or (
            cand.underlying_spot > 0
            and max(cand.underlying_spot / entry, entry / cand.underlying_spot) < 1.2
            and tgt / entry < 0.05
        )
    ratio_sl = max(entry / sl, sl / entry)
    ratio_tgt = max(entry / tgt, tgt / entry)
    return ratio_sl >= 4.0 or ratio_tgt >= 4.0


def _is_unit_mismatched_bars(cand: ShadowCandidate, first_hl: tuple[float, float]) -> bool:
    """Reject option-premium barriers compared against underlying-spot bars (e.g. 536 vs 62,170)."""
    entry = float(cand.entry_level or 0.0)
    hi, lo = float(first_hl[0] or 0.0), float(first_hl[1] or 0.0)
    mid = 0.5 * (hi + lo)
    if entry <= 0.0 or mid <= 0.0:
        return True
    ratio = max(mid / entry, entry / mid)
    return ratio >= 2.5


def _is_legacy_corrupted_option_eval(cand: ShadowCandidate) -> bool:
    """Identify pre-fix rows where option-premium or neutral-spread levels were evaluated against spot-scale bars."""
    if not cand.evaluated:
        return False
    if _is_non_directional_or_multi_leg_candidate(cand) or _has_mismatched_barrier_scale(cand):
        return True
    pt = (cand.feature_snapshot or {}).get("payoff_type")
    return bool(
        pt is None
        and cand.underlying_spot > 0
        and cand.entry_level > 0
        and cand.underlying_spot > (4.0 * cand.entry_level)
        and cand.stop_loss < cand.entry_level < cand.target_level
    )


def _resolve_candidate_is_long(cand: ShadowCandidate) -> bool:
    from engine.position_sizer import resolve_payoff_orientation

    if _is_long_premium_candidate(cand):
        return True
    coord = resolve_payoff_orientation(
        payoff_type=(cand.feature_snapshot or {}).get("payoff_type", "LONG_ASSET"),
        direction=cand.direction,
        symbol=cand.symbol,
    )
    return coord == "LONG"


class ShadowCandidateEvaluator:
    """
    Central recorder and ablation evaluator for empirical strategy filters.
    Prevents silent opportunity leakage and quantifies gate efficacy.
    """

    def __init__(self, storage_path: Optional[Path] = None) -> None:
        self._storage_path = storage_path or get_shadow_candidates_file()
        self._candidates: list[ShadowCandidate] = []
        self._seen_episodes: set[str] = set()
        self._latency_records: list[LatencyTelemetrySnapshot] = []
        self._lock = threading.RLock()
        self._loaded_file_sig: Optional[tuple[int, int]] = None
        self._load()

    def _load(self) -> None:
        if self._storage_path.exists():
            try:
                st = self._storage_path.stat()
                sig = (st.st_mtime_ns, st.st_size)
                data = json.loads(self._storage_path.read_text(encoding="utf-8"))
                with self._lock:
                    self._candidates = [ShadowCandidate(**d) for d in data if isinstance(d, dict)]
                    self._seen_episodes = {c.episode_id for c in self._candidates if c.episode_id}
                    self._loaded_file_sig = sig
            except Exception as e:
                logger.debug(f"[ShadowCandidateEvaluator] Load error: {e}")
                self._candidates = []

    def reload_if_changed_on_disk(self) -> bool:
        """Refresh in-memory candidates when Compute writes shadow_candidates.json on disk."""
        if not self._storage_path.exists():
            return False
        try:
            st = self._storage_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return False
        if sig == getattr(self, "_loaded_file_sig", None):
            return False
        self._load()
        return True

    def _save(self) -> None:
        from engine.storage.atomic_json import atomic_write_json

        try:
            with self._lock:
                data = [c.to_dict() for c in self._candidates[-500:]]  # Retain last 500
            atomic_write_json(self._storage_path, data, indent=2, fsync=False)
            with self._lock:
                st = self._storage_path.stat()
                self._loaded_file_sig = (st.st_mtime_ns, st.st_size)
        except Exception as e:
            logger.debug(f"[ShadowCandidateEvaluator] Save error: {e}")

    @staticmethod
    def generate_episode_id(
        canonical_symbol: str,
        direction: str,
        session_id: str,
        dt: Optional[datetime] = None,
        bucket_minutes: int = 15,
    ) -> str:
        """
        Deduplicates underlying market events into 15-minute episode clusters.
        Prevents multiple option strikes or detectors from artificially multiplying counts.
        """
        ref = dt or datetime.now(IST)
        hour = ref.hour
        b_idx = ref.minute // bucket_minutes
        return f"{canonical_symbol}:{direction.upper()}:{session_id}:{hour:02d}_{b_idx:02d}"

    def record_shadow_candidate(
        self,
        symbol: Optional[str] = None,
        direction: Optional[str] = None,
        alert_type: Optional[str] = None,
        entry_level: Optional[float] = None,
        stop_loss: Optional[float] = None,
        target_level: Optional[float] = None,
        underlying_spot: Optional[float] = None,
        suppressed_by_gate: Optional[str] = None,
        suppression_reason: Optional[str] = None,
        session_id: Optional[str] = None,
        feature_snapshot: Optional[dict[str, Any]] = None,
        ref_dt: Optional[datetime] = None,
        alert: Optional[Any] = None,
        **kwargs: Any,
    ) -> ShadowCandidate:
        """
        Records a candidate that was suppressed by an empirical filter for later ablation.
        Supports both raw parameter signature and (alert=..., feature_vector=...) signature.
        """
        if alert is not None:
            symbol = symbol or getattr(alert, "symbol", "")
            direction = direction or getattr(alert, "direction", "BULLISH")
            alert_type = alert_type or getattr(alert, "alert_type", "GENERIC")
            entry_level = (
                entry_level
                if entry_level is not None
                else float(
                    getattr(alert, "trigger_level", None) or getattr(alert, "ltp", 0.0) or 0.0
                )
            )
            stop_loss = (
                stop_loss
                if stop_loss is not None
                else float(getattr(alert, "stop_loss", 0.0) or 0.0)
            )
            target_level = (
                target_level
                if target_level is not None
                else float(getattr(alert, "target_level", 0.0) or 0.0)
            )
            underlying_spot = (
                underlying_spot
                if underlying_spot is not None
                else float(
                    getattr(alert, "underlying_spot", None) or getattr(alert, "ltp", 0.0) or 0.0
                )
            )
            suppressed_by_gate = (
                suppressed_by_gate or kwargs.get("suppressed_by_gate") or "POLICY_HOLD"
            )
            suppression_reason = (
                suppression_reason
                or kwargs.get("notes")
                or kwargs.get("suppression_reason")
                or "Policy hold"
            )
            session_id = session_id or datetime.now(IST).strftime("%Y%m%d")
            snap = dict(feature_snapshot) if isinstance(feature_snapshot, dict) else {}
            if not snap.get("payoff_type") and alert is not None:
                _csym = str(getattr(alert, "contract_symbol", "") or "").upper()
                _otype = str(getattr(alert, "option_type", "") or "").upper()
                if _otype in ("CE", "PE") or _csym.endswith(("CE", "PE")):
                    snap["payoff_type"] = "LONG_OPTION"
                    if _csym:
                        snap.setdefault("contract_symbol", _csym)
            feature_snapshot = snap

        symbol = symbol or ""
        direction = direction or "BULLISH"
        alert_type = alert_type or "GENERIC"
        entry_level = float(entry_level or 0.0)
        stop_loss = float(stop_loss or 0.0)
        target_level = float(target_level or 0.0)
        underlying_spot = float(underlying_spot or 0.0)
        suppressed_by_gate = suppressed_by_gate or "UNKNOWN_GATE"
        suppression_reason = suppression_reason or "Empirical filter suppression"
        session_id = session_id or datetime.now(IST).strftime("%Y%m%d")

        clean_sym = canonical_alert_symbol(symbol).upper()
        now_dt = ref_dt or datetime.now(IST)
        now_ts = now_dt.timestamp()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
        episode_id = self.generate_episode_id(clean_sym, direction, session_id, dt=now_dt)

        snap = dict(feature_snapshot) if isinstance(feature_snapshot, dict) else {}
        if not snap.get("directional_regime"):
            try:
                from analysis.regime_governor import classify_market_regime

                reg_cls = classify_market_regime()
                if getattr(reg_cls, "data_status", "UNAVAILABLE") == "AVAILABLE":
                    if getattr(reg_cls, "directional_regime", "UNAVAILABLE") != "UNAVAILABLE":
                        snap["directional_regime"] = reg_cls.directional_regime
                    if getattr(reg_cls, "regime", "UNAVAILABLE") != "UNAVAILABLE":
                        snap.setdefault("market_regime", reg_cls.regime)
            except Exception as exc_reg:
                logger.debug(f"[ShadowCandidateEvaluator] Regime tag skipped: {exc_reg}")

        cid = f"sc-{clean_sym}-{direction.lower()}-{int(now_ts)}"

        cand = ShadowCandidate(
            candidate_id=cid,
            symbol=symbol,
            canonical_symbol=clean_sym,
            direction=direction.upper(),
            alert_type=alert_type,
            entry_level=float(entry_level),
            stop_loss=float(stop_loss),
            target_level=float(target_level),
            underlying_spot=float(underlying_spot),
            suppressed_by_gate=suppressed_by_gate,
            suppression_reason=suppression_reason,
            session_id=session_id,
            recorded_at=now_str,
            recorded_ts=now_ts,
            episode_id=episode_id,
            feature_snapshot=snap,
        )

        with self._lock:
            self._candidates.append(cand)
            if len(self._candidates) > 2000:
                self._candidates = self._candidates[-2000:]
            self._seen_episodes.add(episode_id)
            if not (
                os.environ.get("PYTEST_CURRENT_TEST")
                and self is globals().get("shadow_candidate_evaluator")
            ):
                self._save()

        logger.info(
            f"[ShadowEvaluator] 👁️ Recorded Shadow Candidate for {clean_sym} ({direction}) "
            f"suppressed by {suppressed_by_gate} | Episode: {episode_id}"
        )
        return cand

    def record_suppressed_candidate_once(
        self,
        *,
        alert: Any = None,
        suppressed_by_gate: str,
        suppression_reason: str,
        feature_snapshot: Optional[dict[str, Any]] = None,
        ref_dt: Optional[datetime] = None,
        **kwargs: Any,
    ) -> Optional[ShadowCandidate]:
        """Idempotently capture a suppressed/abstained setup at most once per (episode_id, gate)."""
        sym = kwargs.get("symbol") or (getattr(alert, "symbol", "") if alert is not None else "")
        direction = kwargs.get("direction") or (
            getattr(alert, "direction", "BULLISH") if alert is not None else "BULLISH"
        )
        session_id = kwargs.pop("session_id", None) or (ref_dt or datetime.now(IST)).strftime(
            "%Y%m%d"
        )
        clean_sym = canonical_alert_symbol(str(sym or "")).upper()
        ep_id = self.generate_episode_id(clean_sym, str(direction), str(session_id), dt=ref_dt)
        gate_u = str(suppressed_by_gate or "UNKNOWN_GATE")
        with self._lock:
            for existing in self._candidates:
                if existing.episode_id == ep_id and existing.suppressed_by_gate == gate_u:
                    return None
        return self.record_shadow_candidate(
            alert=alert,
            suppressed_by_gate=gate_u,
            suppression_reason=suppression_reason,
            session_id=session_id,
            feature_snapshot=feature_snapshot,
            ref_dt=ref_dt,
            **kwargs,
        )

    def evaluate_pending_from_bars(
        self,
        bars_by_symbol: dict[str, list[dict[str, Any]]],
        *,
        max_horizon_bars: int = 75,
    ) -> list[ShadowCandidate]:
        """Evaluate unevaluated shadow candidates against strictly causal forward bars (ts > recorded_ts)."""
        paths: dict[str, list[tuple[float, float]]] = {}
        with self._lock:
            pending = [c for c in self._candidates if not c.evaluated]
        for cand in pending:
            if _is_non_directional_or_multi_leg_candidate(cand) or _has_mismatched_barrier_scale(
                cand
            ):
                continue
            if (
                float(cand.entry_level or 0.0) <= 0.0
                or float(cand.stop_loss or 0.0) <= 0.0
                or float(cand.target_level or 0.0) <= 0.0
                or abs(float(cand.entry_level or 0.0) - float(cand.stop_loss or 0.0)) <= 0.0
                or abs(float(cand.target_level or 0.0) - float(cand.entry_level or 0.0)) <= 0.0
            ):
                continue
            key_candidates = (cand.canonical_symbol, cand.symbol)
            bars = None
            for k in key_candidates:
                if k in bars_by_symbol and bars_by_symbol[k]:
                    bars = bars_by_symbol[k]
                    break
            if not bars:
                continue
            fwd_hl: list[tuple[float, float]] = []
            for bar in bars:
                ts_val = bar.get("ts") or bar.get("timestamp")
                bar_ts = float(ts_val) if isinstance(ts_val, (int, float)) else None
                if bar_ts is not None and bar_ts <= float(cand.recorded_ts):
                    continue
                hi = float(bar.get("high", 0.0) or 0.0)
                lo = float(bar.get("low", 0.0) or 0.0)
                if hi > 0 and lo > 0:
                    fwd_hl.append((hi, lo))
            if fwd_hl:
                paths[cand.candidate_id] = fwd_hl
        if not paths:
            return []
        return self.evaluate_shadow_outcomes(paths, max_horizon_bars=max_horizon_bars)

    def record_latency_telemetry(
        self,
        candidate_id: str,
        first_evidence_ts: float,
        trigger_ts: float,
        eval_ts: float,
        enrichment_ts: float,
        dispatch_ts: float,
        entry_validity_budget_seconds: float = 60.0,
    ) -> LatencyTelemetrySnapshot:
        """Records granular pipeline stage timing for latency SLA monitoring."""
        snapshot = LatencyTelemetrySnapshot(
            candidate_id=candidate_id,
            first_evidence_ts=first_evidence_ts,
            trigger_ts=trigger_ts,
            eval_ts=eval_ts,
            enrichment_ts=enrichment_ts,
            dispatch_ts=dispatch_ts,
            entry_validity_budget_seconds=entry_validity_budget_seconds,
        )
        with self._lock:
            self._latency_records.append(snapshot)
            if len(self._latency_records) > 1000:
                self._latency_records = self._latency_records[-1000:]
        return snapshot

    def compute_pipeline_latency_stats(self) -> dict[str, Any]:
        """Calculates p50, p95, p99 latency percentiles across the pipeline."""
        with self._lock:
            valid_totals = [
                r.total_pipeline_latency_ms
                for r in self._latency_records
                if r.total_pipeline_latency_ms is not None
            ]
            valid_on_time = [
                r.is_within_entry_validity_budget
                for r in self._latency_records
                if r.is_within_entry_validity_budget is not None
            ]

            if not valid_totals:
                return {
                    "sample_count": 0,
                    "p50_total_ms": None,
                    "p95_total_ms": None,
                    "p99_total_ms": None,
                    "on_time_ratio_pct": None,
                }

            return {
                "sample_count": len(valid_totals),
                "p50_total_ms": round(float(np.percentile(valid_totals, 50)), 2),
                "p95_total_ms": round(float(np.percentile(valid_totals, 95)), 2),
                "p99_total_ms": round(float(np.percentile(valid_totals, 99)), 2),
                "on_time_ratio_pct": round((sum(valid_on_time) / len(valid_on_time)) * 100.0, 1)
                if valid_on_time
                else None,
            }

    def evaluate_shadow_outcomes(
        self,
        forward_price_paths: dict[str, list[tuple[float, float]]],  # cid -> list of (high, low)
        max_horizon_bars: int = 75,
    ) -> list[ShadowCandidate]:
        """
        Evaluates forward price action using payoff-aware coordinates, adverse first-touch
        resolution, and explicit horizon censoring (missing/unfinished paths are CENSORED).
        """
        evaluated_records = []
        with self._lock:
            for cand in self._candidates:
                if cand.evaluated or cand.candidate_id not in forward_price_paths:
                    continue
                bars = forward_price_paths[cand.candidate_id]
                if not bars:
                    continue

                # Non-directional / multi-leg spreads and mismatched barrier scales cannot be scored as a single price path
                if _is_non_directional_or_multi_leg_candidate(cand):
                    cand.evaluated = False
                    cand.avoided_adverse_move = None
                    cand.missed_favorable_move = None
                    cand.net_outcome_r = None
                    cand.evaluation_notes = (
                        "NON_DIRECTIONAL_MULTI_LEG_SKIPPED: neutral/multi-leg payoff cannot be "
                        "evaluated as a single underlying price path."
                    )
                    continue
                if _has_mismatched_barrier_scale(cand):
                    cand.evaluated = False
                    cand.avoided_adverse_move = None
                    cand.missed_favorable_move = None
                    cand.net_outcome_r = None
                    cand.evaluation_notes = (
                        "UNIT_MISMATCH_SKIPPED: entry_level and stop/target barriers sit on "
                        "incompatible unit scales (e.g. spot index vs spread premium points)."
                    )
                    continue

                # Truncate bars to qualified evaluation horizon
                horizon_bars = bars[:max_horizon_bars]
                if _is_unit_mismatched_bars(cand, horizon_bars[0]):
                    cand.evaluated = False
                    cand.avoided_adverse_move = None
                    cand.missed_favorable_move = None
                    cand.net_outcome_r = None
                    cand.evaluation_notes = (
                        "UNIT_MISMATCH_SKIPPED: barrier scale does not match forward bar scale "
                        "(e.g. option premium vs underlying spot)."
                    )
                    continue

                is_long_coord = _resolve_candidate_is_long(cand)

                stop_dist = abs(float(cand.entry_level or 0.0) - float(cand.stop_loss or 0.0))
                t1_dist = abs(float(cand.target_level or 0.0) - float(cand.entry_level or 0.0))
                if (
                    float(cand.entry_level or 0.0) <= 0.0
                    or float(cand.stop_loss or 0.0) <= 0.0
                    or float(cand.target_level or 0.0) <= 0.0
                    or stop_dist <= 0.0
                    or t1_dist <= 0.0
                ):
                    cand.evaluated = False
                    cand.avoided_adverse_move = False
                    cand.missed_favorable_move = False
                    cand.net_outcome_r = None
                    cand.evaluation_notes = (
                        "Unanchored: missing positive entry/stop/target barriers (skipped)."
                    )
                    continue

                hit_sl = False
                hit_target = False

                for high, low in horizon_bars:
                    if is_long_coord:
                        bar_sl = low <= cand.stop_loss
                        bar_tgt = high >= cand.target_level
                    else:  # SHORT
                        bar_sl = high >= cand.stop_loss
                        bar_tgt = low <= cand.target_level

                    # First-touch ambiguity: if both hit in same bar, assume worst-case (SL)
                    if bar_sl and bar_tgt:
                        hit_sl = True
                        break
                    elif bar_sl:
                        hit_sl = True
                        break
                    elif bar_tgt:
                        hit_target = True
                        break

                cand.evaluated = True
                if hit_sl:
                    cand.avoided_adverse_move = True
                    cand.missed_favorable_move = False
                    cand.net_outcome_r = -1.0
                    cand.evaluation_notes = "Veto successful: Avoided stop-loss liquidation."
                elif hit_target:
                    cand.avoided_adverse_move = False
                    cand.missed_favorable_move = True
                    r_val = round(t1_dist / stop_dist, 2) if stop_dist > 0 else 1.0
                    cand.net_outcome_r = r_val
                    cand.evaluation_notes = (
                        f"Missed opportunity: Setup achieved target (+{r_val:.1f}R)."
                    )
                else:
                    # Explicit horizon censoring: unfinished price path is CENSORED, not flat 0R
                    cand.avoided_adverse_move = False
                    cand.missed_favorable_move = False
                    cand.net_outcome_r = None
                    cand.evaluation_notes = f"Censored: Horizon limit ({len(horizon_bars)} bars) reached without barrier touch."

                evaluated_records.append(cand)

            if evaluated_records:
                self._save()

        return evaluated_records

    def get_suppressor_ablation_summary(self) -> dict[str, Any]:
        """
        Generates suppressor efficacy analytics.
        Compares avoided adverse moves against missed favorable moves per gate.
        """
        self.reload_if_changed_on_disk()
        with self._lock:
            by_gate: dict[str, dict[str, Any]] = {}
            for cand in self._candidates:
                g = cand.suppressed_by_gate
                if g not in by_gate:
                    by_gate[g] = {
                        "total_suppressed": 0,
                        "unique_episodes": set(),
                        "evaluated_count": 0,
                        "avoided_adverse_moves": 0,
                        "missed_favorable_moves": 0,
                        "net_r_saved": 0.0,
                    }

                entry = by_gate[g]
                entry["total_suppressed"] += 1
                entry["unique_episodes"].add(cand.episode_id)

                if cand.evaluated:
                    if _is_legacy_corrupted_option_eval(cand):
                        entry["excluded_unit_mismatch"] = entry.get("excluded_unit_mismatch", 0) + 1
                        continue
                    entry["evaluated_count"] += 1
                    if cand.avoided_adverse_move:
                        entry["avoided_adverse_moves"] += 1
                        entry["net_r_saved"] += 1.0  # +1R preserved
                    elif cand.missed_favorable_move:
                        entry["missed_favorable_moves"] += 1
                        entry["net_r_saved"] -= float(cand.net_outcome_r or 1.0)  # Opportunity cost

            # Format final stats
            summary: dict[str, Any] = {}
            for gate_name, stats in by_gate.items():
                ev_count = stats["evaluated_count"]
                avoided = stats["avoided_adverse_moves"]
                missed = stats["missed_favorable_moves"]
                precision = (
                    round((avoided / (avoided + missed)) * 100.0, 1)
                    if (avoided + missed) > 0
                    else None
                )

                summary[gate_name] = {
                    "total_suppressed": stats["total_suppressed"],
                    "unique_episodes": len(stats["unique_episodes"]),
                    "evaluated_count": ev_count,
                    "excluded_unit_mismatch": stats.get("excluded_unit_mismatch", 0),
                    "avoided_adverse_moves": avoided,
                    "missed_favorable_moves": missed,
                    "gate_precision_pct": precision,
                    "net_r_saved": round(stats["net_r_saved"], 2),
                }

            return summary

    def recommend_gate_adjustments(self, min_evaluated: int = 20) -> list[dict[str, Any]]:
        """Identify counterproductive gates (excess opportunity cost) vs high-precision protectors."""
        summary = self.get_suppressor_ablation_summary()
        recommendations: list[dict[str, Any]] = []
        for gate_name, stats in sorted(summary.items()):
            ev = int(stats.get("evaluated_count", 0) or 0)
            if ev < int(min_evaluated):
                continue
            avoided = int(stats.get("avoided_adverse_moves", 0) or 0)
            missed = int(stats.get("missed_favorable_moves", 0) or 0)
            net_r = float(stats.get("net_r_saved", 0.0) or 0.0)
            prec = stats.get("gate_precision_pct")
            if net_r < 0.0 and missed > avoided:
                recommendations.append(
                    {
                        "gate": gate_name,
                        "action": "RELAX_OR_MORPH_PAYOFF",
                        "evaluated_count": ev,
                        "avoided_adverse_moves": avoided,
                        "missed_favorable_moves": missed,
                        "gate_precision_pct": prec,
                        "net_r_saved": net_r,
                        "rationale": (
                            f"{gate_name} cost {abs(net_r):.2f}R net opportunity "
                            f"({missed} winners missed vs {avoided} losers avoided); prefer conformal uncertainty sizing or credit spread morphing."
                        ),
                    }
                )
            elif net_r > 0.0 and (prec is None or float(prec) >= 55.0):
                recommendations.append(
                    {
                        "gate": gate_name,
                        "action": "RETAIN_GATE",
                        "evaluated_count": ev,
                        "avoided_adverse_moves": avoided,
                        "missed_favorable_moves": missed,
                        "gate_precision_pct": prec,
                        "net_r_saved": net_r,
                        "rationale": f"{gate_name} preserved +{net_r:.2f}R ({prec}% precision).",
                    }
                )
        return recommendations

    def get_shadow_regime_attribution(self) -> dict[str, Any]:
        """Attribute suppressed-candidate MFE/MAE outcomes by (veto_gate, 6-state directional_regime)."""
        self.reload_if_changed_on_disk()
        with self._lock:
            by_pair: dict[tuple[str, str], dict[str, Any]] = {}
            by_regime: dict[str, dict[str, Any]] = {}

            def _empty_bucket() -> dict[str, Any]:
                return {
                    "total_suppressed": 0,
                    "evaluated_count": 0,
                    "avoided_adverse_moves": 0,
                    "missed_favorable_moves": 0,
                    "censored_count": 0,
                    "net_r_saved": 0.0,
                    "_outcomes_r": [],
                }

            for cand in self._candidates:
                gate = str(cand.suppressed_by_gate or "UNKNOWN").upper()
                fs = cand.feature_snapshot if isinstance(cand.feature_snapshot, dict) else {}
                regime = str(
                    fs.get("directional_regime") or fs.get("regime") or "UNCLASSIFIED"
                ).upper()

                pair_k = (gate, regime)
                if pair_k not in by_pair:
                    by_pair[pair_k] = _empty_bucket()
                if regime not in by_regime:
                    by_regime[regime] = _empty_bucket()

                for b in (by_pair[pair_k], by_regime[regime]):
                    b["total_suppressed"] += 1
                    if cand.evaluated:
                        if _is_legacy_corrupted_option_eval(cand):
                            b["excluded_unit_mismatch"] = b.get("excluded_unit_mismatch", 0) + 1
                            continue
                        b["evaluated_count"] += 1
                        if cand.avoided_adverse_move:
                            b["avoided_adverse_moves"] += 1
                            b["net_r_saved"] += 1.0
                            b["_outcomes_r"].append(1.0)
                        elif cand.missed_favorable_move:
                            missed_r = float(cand.net_outcome_r or 1.0)
                            b["missed_favorable_moves"] += 1
                            b["net_r_saved"] -= missed_r
                            b["_outcomes_r"].append(-missed_r)
                        else:
                            b["censored_count"] += 1

            def _finalize(b: dict[str, Any]) -> dict[str, Any]:
                avoided = b["avoided_adverse_moves"]
                missed = b["missed_favorable_moves"]
                prec = (
                    round((avoided / (avoided + missed)) * 100.0, 1)
                    if (avoided + missed) > 0
                    else None
                )
                outs = b.pop("_outcomes_r")
                avg_r = round(sum(outs) / len(outs), 3) if outs else None
                b["gate_precision_pct"] = prec
                b["avg_outcome_r"] = avg_r
                b["net_r_saved"] = round(b["net_r_saved"], 2)
                return b

            nested_pairs: dict[str, dict[str, Any]] = {}
            over_vetoed: list[dict[str, Any]] = []
            for (g, r), bucket in sorted(by_pair.items()):
                fin = _finalize(bucket)
                nested_pairs.setdefault(g, {})[r] = fin
                if (
                    fin["evaluated_count"] >= 2
                    and fin["net_r_saved"] < 0
                    and fin["missed_favorable_moves"] > fin["avoided_adverse_moves"]
                ):
                    over_vetoed.append({"gate": g, "regime": r, **fin})

            final_regimes = {r: _finalize(b) for r, b in sorted(by_regime.items())}
            return {
                "by_veto_gate_and_regime": nested_pairs,
                "by_directional_regime": final_regimes,
                "over_vetoed_pairs": over_vetoed,
            }

    def get_pending_symbols(self) -> list[str]:
        """Thread-safe snapshot of unique unevaluated candidate symbols."""
        with self._lock:
            return sorted(
                {
                    str(c.symbol).upper()
                    for c in (self._candidates or [])
                    if not getattr(c, "evaluated", False) and getattr(c, "symbol", None)
                }
            )


# Global singleton evaluator
def evaluate_shadow_outcomes(
    candidates: list[ShadowCandidate],
    forward_price_paths: dict[str, list[tuple[float, float]]],
    max_horizon_bars: int = 75,
) -> list[dict[str, Any]]:
    """Evaluates candidates functionally against forward price paths."""
    results = []
    for cand in candidates:
        if _is_non_directional_or_multi_leg_candidate(cand):
            cand.evaluated = False
            cand.avoided_adverse_move = None
            cand.missed_favorable_move = None
            cand.net_outcome_r = None
            cand.evaluation_notes = (
                "NON_DIRECTIONAL_MULTI_LEG_SKIPPED: neutral/multi-leg payoff cannot be "
                "evaluated as a single underlying price path."
            )
            results.append(cand.to_dict())
            continue
        if _has_mismatched_barrier_scale(cand):
            cand.evaluated = False
            cand.avoided_adverse_move = None
            cand.missed_favorable_move = None
            cand.net_outcome_r = None
            cand.evaluation_notes = (
                "UNIT_MISMATCH_SKIPPED: entry_level and stop/target barriers sit on "
                "incompatible unit scales."
            )
            results.append(cand.to_dict())
            continue
        bars = forward_price_paths.get(cand.candidate_id, [])
        horizon_bars = bars[:max_horizon_bars]
        if _is_unit_mismatched_bars(cand, horizon_bars[0]) if horizon_bars else False:
            cand.evaluated = False
            cand.avoided_adverse_move = None
            cand.missed_favorable_move = None
            cand.net_outcome_r = None
            cand.evaluation_notes = (
                "UNIT_MISMATCH_SKIPPED: barrier scale does not match forward bar scale."
            )
            results.append(cand.to_dict())
            continue
        is_long_coord = _resolve_candidate_is_long(cand)
        stop_dist = abs(cand.entry_level - cand.stop_loss)
        t1_dist = abs(cand.target_level - cand.entry_level)

        hit_sl = False
        hit_target = False

        for high, low in horizon_bars:
            if is_long_coord:
                bar_sl = low <= cand.stop_loss
                bar_tgt = high >= cand.target_level
            else:
                bar_sl = high >= cand.stop_loss
                bar_tgt = low <= cand.target_level

            if bar_sl and bar_tgt:
                hit_sl = True
                break
            elif bar_sl:
                hit_sl = True
                break
            elif bar_tgt:
                hit_target = True
                break

        if hit_sl:
            cand.evaluated = True
            cand.avoided_adverse_move = True
            cand.missed_favorable_move = False
            cand.net_outcome_r = -1.0
            cand.evaluation_notes = "Veto successful: Avoided stop-loss liquidation."
        elif hit_target:
            cand.evaluated = True
            cand.avoided_adverse_move = False
            cand.missed_favorable_move = True
            cand.net_outcome_r = round(t1_dist / max(0.01, stop_dist), 2)
            cand.evaluation_notes = (
                f"Missed opportunity: Setup achieved target (+{cand.net_outcome_r:.1f}R)."
            )
        else:
            cand.evaluated = True
            cand.avoided_adverse_move = False
            cand.missed_favorable_move = False
            cand.net_outcome_r = None
            cand.evaluation_notes = (
                f"Censored: Horizon limit ({len(horizon_bars)} bars) reached without barrier touch."
            )

        results.append(cand.to_dict())

    return results


shadow_candidate_evaluator = ShadowCandidateEvaluator()
shadow_evaluator = shadow_candidate_evaluator
