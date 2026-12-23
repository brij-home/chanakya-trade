"""
engine/detector_circuit_breaker.py
───────────────────────────────────
Institutional Detector Degradation Circuit Breaker & Rolling Kelly Governor.

Continuously tracks the realized empirical performance of each signal detector
(e.g., GAMMA_BLAST, ORB, SQUEEZE_BREAKOUT, PRE_INFLECTION_DRYUP) across forward outcomes.

Mathematical Foundation:
  1. Win Rate: W = wins / total
  2. Payoff Ratio: R = avg_win_R / avg_loss_R
  3. Mathematical Expectancy: E = (W * R) - (1 - W)
  4. Full Kelly: K = W - (1 - W) / R
  5. Half Kelly: HK = max(0.0, 0.5 * K)

Degradation State Machine:
  - HEALTHY (E >= 0.20): Full confidence, optional +5% conviction bonus.
  - NORMAL (0.0 <= E < 0.20): Standard baseline confidence.
  - PROBATION (E < 0.0 or K <= 0.0): Adverse regime detected. 25% confidence discount,
    flagged in actionable plan, auto-ticket execution disabled.
  - HALTED (E < -0.35 or consecutive_losses >= 5): Detector tripped circuit breaker.
    Suppressed from generating noisy or negative-edge alerts until manual reset or regime shift.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Literal, Optional

logger = logging.getLogger("engine.detector_circuit_breaker")

from config.constants import IST
from config.paths import app_data_path

DetectorStatus = Literal["UNCALIBRATED", "HEALTHY", "NORMAL", "PROBATION", "HALTED"]
OutcomeProvenance = Literal[
    "ALERT_FORWARD_PATH_TERMINAL",
    "ALERT_FORWARD_PATH_BLENDED",
    "VERIFIED_BROKER_FILL",
    "TEST",
    "LEGACY_UNVERIFIED",
]
CALIBRATABLE_OUTCOME_PROVENANCE = frozenset(
    {"ALERT_FORWARD_PATH_TERMINAL", "ALERT_FORWARD_PATH_BLENDED", "TEST"}
)
_ALL_LEDGER_CALIBRATABLE_PROVENANCE = CALIBRATABLE_OUTCOME_PROVENANCE | frozenset(
    {"VERIFIED_BROKER_FILL"}
)


def _is_test_runtime() -> bool:
    """Keep synthetic calibration provenance unavailable to normal app runs."""
    return "PYTEST_CURRENT_TEST" in os.environ


def _is_calibratable_record(record: "TradeOutcome") -> bool:
    if record.provenance in ("ALERT_FORWARD_PATH_TERMINAL", "ALERT_FORWARD_PATH_BLENDED"):
        return True
    if record.provenance == "VERIFIED_BROKER_FILL":
        return bool(
            getattr(record, "order_id", None) and getattr(record, "reconciled_digest", None)
        )
    return record.provenance == "TEST" and _is_test_runtime()


def get_performance_ledger_file() -> Path:
    """Canonical path to detector performance outcome ledger."""
    p = app_data_path("detector_performance.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@dataclass
class TradeOutcome:
    """Single terminal forward-path observation or explicitly tagged test record."""

    alert_id: str
    symbol: str
    alert_type: str
    outcome: Literal["WIN", "LOSS", "FLAT"]
    realized_r: float
    # Historical rows without provenance are deliberately retained for audit but
    # excluded from calibration because older code could write assumed milestone R.
    provenance: OutcomeProvenance = "LEGACY_UNVERIFIED"
    timestamp: str = field(
        default_factory=lambda: datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    )
    order_id: Optional[str] = None
    reconciled_digest: Optional[str] = None


@dataclass
class DetectorMetrics:
    """Rolling statistical edge metrics for a single detector."""

    alert_type: str
    sample_count: int
    win_rate: float
    avg_win_r: float
    avg_loss_r: float
    payoff_ratio: float
    expectancy: float
    kelly_fraction: float
    half_kelly: float
    consecutive_losses: int
    status: DetectorStatus
    confidence_multiplier: float
    last_updated: str
    today_consecutive_losses: int = 0
    calibration_status: Literal["UNCALIBRATED", "CALIBRATED"] = "UNCALIBRATED"
    detector_risk_state: Literal["NORMAL", "PROBATION", "HALTED"] = "NORMAL"
    requalification_epoch: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class DetectorCircuitBreaker:
    """
    Thread-safe governor evaluating detector health and applying Kelly circuit breakers.
    """

    def __init__(
        self,
        ledger_file: Optional[Path] = None,
        rolling_window: int = 20,
        min_samples: int = 5,
    ) -> None:
        self.ledger_file = Path(ledger_file) if ledger_file else get_performance_ledger_file()
        self.rolling_window = rolling_window
        self.min_samples = min_samples
        self._lock = threading.RLock()
        self._history: dict[str, deque[TradeOutcome]] = {}
        self._seen_outcomes: dict[str, str] = {}
        self._requalification_epochs: dict[str, dict[str, Any]] = {}
        self._load()

    def record_outcome(
        self,
        alert_id: str,
        symbol: str,
        alert_type: str,
        outcome: Literal["WIN", "LOSS", "FLAT"],
        realized_r: float,
        *,
        provenance: Literal[
            "ALERT_FORWARD_PATH_TERMINAL",
            "ALERT_FORWARD_PATH_BLENDED",
            "VERIFIED_BROKER_FILL",
            "TEST",
        ],
    ) -> DetectorMetrics:
        """
        Records a completed trade outcome and returns recalibrated detector metrics.
        """
        clean_type = alert_type.upper().strip()
        if not alert_id or not clean_type or not symbol or not math.isfinite(float(realized_r)):
            raise ValueError(
                "Outcome requires alert_id, symbol, detector type and finite realized_r."
            )
        if provenance == "VERIFIED_BROKER_FILL":
            raise ValueError(
                "Verified broker outcomes require an account-scoped reconciled fill-ledger "
                "writer; a caller-supplied provenance label is insufficient."
            )
        if provenance == "TEST" and not _is_test_runtime():
            raise ValueError("TEST outcome provenance is only accepted while running pytest.")
        if provenance not in CALIBRATABLE_OUTCOME_PROVENANCE:
            raise ValueError("Outcome provenance is not eligible for detector calibration.")
        normalized_r = float(realized_r)
        if normalized_r > 0.15 and outcome != "WIN":
            raise ValueError("Positive realized_r must be recorded as WIN.")
        if normalized_r < -0.15 and outcome != "LOSS":
            raise ValueError("Negative realized_r must be recorded as LOSS.")
        if normalized_r == 0:
            outcome = "FLAT"
        record = TradeOutcome(
            alert_id=alert_id,
            symbol=symbol.upper().strip(),
            alert_type=clean_type,
            outcome=outcome,
            realized_r=normalized_r,
            provenance=provenance,
        )
        dedup_key = f"{clean_type}:{record.alert_id}"
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "symbol": record.symbol,
                    "outcome": record.outcome,
                    "realized_r": record.realized_r,
                    "provenance": record.provenance,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        with self._lock:
            existing_fingerprint = self._seen_outcomes.get(dedup_key)
            if existing_fingerprint:
                if existing_fingerprint != fingerprint:
                    raise ValueError(
                        f"Conflicting outcome replay for alert {record.alert_id} / {clean_type}."
                    )
                duplicate = True
            else:
                duplicate = False
                self._seen_outcomes[dedup_key] = fingerprint
            if clean_type not in self._history:
                self._history[clean_type] = deque(maxlen=self.rolling_window)
            if not duplicate:
                self._history[clean_type].append(record)
                self._save_unlocked()

        return self.get_metrics(clean_type)

    def has_recorded_outcome(self, alert_id: str, alert_type: str) -> bool:
        """Return True if an outcome has already been recorded for `(alert_type, alert_id)`."""
        clean_type = str(alert_type or "").upper().strip()
        clean_id = str(alert_id or "").strip()
        if not clean_type or not clean_id:
            return False
        with self._lock:
            return f"{clean_type}:{clean_id}" in self._seen_outcomes

    def record_reconciled_fill_outcome(
        self,
        *,
        alert_id: str,
        order_id: str,
        realized_r: float,
        alert_type: str,
        symbol: Optional[str] = None,
        db_path: Optional[Path] = None,
    ) -> DetectorMetrics:
        """Internal ledger writer: verify persisted order & execution fill rows before recording VERIFIED_BROKER_FILL."""
        from engine.db_pool import managed_sqlite_connection

        clean_type = str(alert_type or "").upper().strip()
        clean_alert = str(alert_id or "").strip()
        clean_order = str(order_id or "").strip()
        if (
            not clean_type
            or not clean_alert
            or not clean_order
            or not math.isfinite(float(realized_r))
        ):
            raise ValueError(
                "Reconciled fill calibration requires alert_id, alert_type, order_id, and finite realized_r."
            )

        candidate_dbs = (
            [Path(db_path)]
            if db_path is not None
            else [app_data_path("oms.db"), app_data_path("orders.db")]
        )
        verified_sym: Optional[str] = None
        for p_db in candidate_dbs:
            if not p_db.exists():
                continue
            with managed_sqlite_connection(p_db, timeout_sec=5.0) as conn:
                ord_row = conn.execute(
                    """
                    SELECT symbol, status, filled_quantity, account_id
                    FROM orders_ledger
                    WHERE order_id = ?
                    LIMIT 1
                    """,
                    (clean_order,),
                ).fetchone()
                if not ord_row:
                    continue
                db_sym, db_status, db_qty, db_acct = ord_row
                if str(db_status or "").upper() not in ("FILLED", "FILLED_LIVE", "COMPLETE"):
                    raise ValueError(
                        f"Order {clean_order} status '{db_status}' is not a filled live broker state."
                    )
                if float(db_qty or 0) <= 0 or not str(db_acct or "").strip():
                    raise ValueError(
                        f"Order {clean_order} missing positive filled_quantity or account_id."
                    )
                fill_cnt = conn.execute(
                    "SELECT COUNT(*) FROM execution_fills WHERE order_id = ? AND account_id = ?",
                    (clean_order, str(db_acct)),
                ).fetchone()[0]
                if int(fill_cnt or 0) < 1:
                    raise ValueError(
                        f"Order {clean_order} has no reconciled execution_fills record in {p_db.name}."
                    )
                verified_sym = str(symbol or db_sym or "").upper().strip()
                verified_acct = str(db_acct).strip()
                break

        if not verified_sym:
            raise ValueError(f"Order {clean_order} not found in OMS orders_ledger.")

        normalized_r = float(realized_r)
        outcome: Literal["WIN", "LOSS", "FLAT"] = (
            "WIN" if normalized_r > 0 else ("LOSS" if normalized_r < 0 else "FLAT")
        )
        reconciled_digest = hashlib.sha256(
            f"{clean_order}:{verified_acct}:{clean_alert}:{normalized_r:.6f}".encode("utf-8")
        ).hexdigest()
        record = TradeOutcome(
            alert_id=clean_alert,
            symbol=verified_sym,
            alert_type=clean_type,
            outcome=outcome,
            realized_r=normalized_r,
            provenance="VERIFIED_BROKER_FILL",
            order_id=clean_order,
            reconciled_digest=reconciled_digest,
        )
        dedup_key = f"{clean_type}:{record.alert_id}"
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "symbol": record.symbol,
                    "outcome": record.outcome,
                    "realized_r": record.realized_r,
                    "provenance": record.provenance,
                    "order_id": clean_order,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        with self._lock:
            existing_fp = self._seen_outcomes.get(dedup_key)
            if existing_fp and existing_fp != fingerprint:
                raise ValueError(
                    f"Conflicting reconciled fill replay for alert {record.alert_id} / {clean_type}."
                )
            if not existing_fp:
                self._seen_outcomes[dedup_key] = fingerprint
                if clean_type not in self._history:
                    self._history[clean_type] = deque(maxlen=self.rolling_window)
                self._history[clean_type].append(record)
                self._save_unlocked()

        return self.get_metrics(clean_type)

    def get_metrics(self, alert_type: str) -> DetectorMetrics:
        """
        Calculates rolling mathematical edge metrics for a detector while separating
        calibration status from the protective loss circuit-breaker risk state.
        """
        clean_type = alert_type.upper().strip()
        with self._lock:
            raw_hist = list(self._history.get(clean_type, []))
            epoch_info = dict(self._requalification_epochs.get(clean_type) or {})
            cutoff_ts = str(epoch_info.get("activated_at") or "").strip()
            cutoff_alert_ids = set(epoch_info.get("cutoff_alert_ids") or [])
            cutoff_idx = int(epoch_info.get("cutoff_index", 0) or 0)
            epoch_id = epoch_info.get("epoch_id")
            if epoch_id:
                if "cutoff_alert_ids" in epoch_info:
                    epoch_slice = [r for r in raw_hist if str(r.alert_id) not in cutoff_alert_ids]
                elif cutoff_ts:
                    epoch_slice = [
                        r for r in raw_hist if str(getattr(r, "timestamp", "") or "") > cutoff_ts
                    ]
                elif cutoff_idx < len(raw_hist):
                    epoch_slice = raw_hist[cutoff_idx:]
                else:
                    epoch_slice = []
            else:
                epoch_slice = raw_hist
            records = [record for record in epoch_slice if _is_calibratable_record(record)]

        count = len(records)
        now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        consecutive_losses = 0
        today_consecutive_losses = 0
        today_realized_r = 0.0
        today_loss_count = 0
        for r in records:
            if (r.timestamp or "")[:10] == today_str:
                today_realized_r += float(r.realized_r)
                if r.outcome == "LOSS":
                    today_loss_count += 1
        for r in reversed(records):
            if r.outcome == "LOSS":
                consecutive_losses += 1
                r_day = (r.timestamp or "")[:10]
                if r_day == today_str:
                    today_consecutive_losses += 1
            else:
                break

        wins = [r for r in records if r.outcome == "WIN"]
        losses = [r for r in records if r.outcome == "LOSS"]
        raw_expectancy_under_min = (
            float(sum(r.realized_r for r in records) / count) if count > 0 else 0.0
        )

        def _under_min_risk_state() -> tuple[
            DetectorStatus, Literal["NORMAL", "PROBATION", "HALTED"], float
        ]:
            if (
                today_consecutive_losses >= 5
                or (raw_expectancy_under_min < -0.60 and today_consecutive_losses >= 3)
                or (today_realized_r <= -3.0 and today_loss_count >= 3)
            ):
                return "HALTED", "HALTED", 0.0
            if today_consecutive_losses >= 2 or epoch_id is not None:
                return "PROBATION", "PROBATION", 0.75
            return "UNCALIBRATED", "NORMAL", 1.0

        if count < self.min_samples:
            st_u, risk_u, mult_u = _under_min_risk_state()
            return DetectorMetrics(
                alert_type=clean_type,
                sample_count=count,
                win_rate=0.0,
                avg_win_r=0.0,
                avg_loss_r=0.0,
                payoff_ratio=0.0,
                expectancy=0.0,
                kelly_fraction=0.0,
                half_kelly=0.0,
                consecutive_losses=consecutive_losses,
                status=st_u,
                confidence_multiplier=mult_u,
                last_updated=now_str,
                today_consecutive_losses=today_consecutive_losses,
                calibration_status="UNCALIBRATED",
                detector_risk_state=risk_u,
                requalification_epoch=epoch_id,
            )

        if not wins and not losses:
            st_u, risk_u, mult_u = _under_min_risk_state()
            return DetectorMetrics(
                alert_type=clean_type,
                sample_count=count,
                win_rate=0.0,
                avg_win_r=0.0,
                avg_loss_r=0.0,
                payoff_ratio=0.0,
                expectancy=0.0,
                kelly_fraction=0.0,
                half_kelly=0.0,
                consecutive_losses=0,
                status=st_u,
                confidence_multiplier=mult_u,
                last_updated=now_str,
                today_consecutive_losses=0,
                calibration_status="UNCALIBRATED",
                detector_risk_state=risk_u,
                requalification_epoch=epoch_id,
            )

        if not wins:
            avg_loss_r = float(sum(abs(r.realized_r) for r in losses) / len(losses))
            expectancy = float(sum(r.realized_r for r in records) / count)
            win_rate = 0.0
            avg_win_r = 0.0
            payoff_ratio = 0.0
            kelly = 0.0
            half_kelly = 0.0
            cal_state: Literal["UNCALIBRATED", "CALIBRATED"] = "UNCALIBRATED"
        elif not losses:
            # Wins without any observed losses stay UNCALIBRATED unless a requalification epoch is active.
            st_w: DetectorStatus = "PROBATION" if epoch_id is not None else "UNCALIBRATED"
            risk_w: Literal["NORMAL", "PROBATION", "HALTED"] = (
                "PROBATION" if epoch_id is not None else "NORMAL"
            )
            mult_w = 0.75 if epoch_id is not None else 1.0
            return DetectorMetrics(
                alert_type=clean_type,
                sample_count=count,
                win_rate=0.0,
                avg_win_r=0.0,
                avg_loss_r=0.0,
                payoff_ratio=0.0,
                expectancy=0.0,
                kelly_fraction=0.0,
                half_kelly=0.0,
                consecutive_losses=0,
                status=st_w,
                confidence_multiplier=mult_w,
                last_updated=now_str,
                today_consecutive_losses=0,
                calibration_status="UNCALIBRATED",
                detector_risk_state=risk_w,
                requalification_epoch=epoch_id,
            )
        else:
            win_rate = len(wins) / count
            avg_win_r = float(sum(r.realized_r for r in wins) / len(wins))
            avg_loss_r = float(sum(abs(r.realized_r) for r in losses) / len(losses))
            if avg_loss_r <= 0.01:
                st_u, risk_u, mult_u = _under_min_risk_state()
                return DetectorMetrics(
                    alert_type=clean_type,
                    sample_count=count,
                    win_rate=0.0,
                    avg_win_r=0.0,
                    avg_loss_r=0.0,
                    payoff_ratio=0.0,
                    expectancy=0.0,
                    kelly_fraction=0.0,
                    half_kelly=0.0,
                    consecutive_losses=consecutive_losses,
                    status=st_u,
                    confidence_multiplier=mult_u,
                    last_updated=now_str,
                    today_consecutive_losses=today_consecutive_losses,
                    calibration_status="UNCALIBRATED",
                    detector_risk_state=risk_u,
                    requalification_epoch=epoch_id,
                )
            payoff_ratio = avg_win_r / avg_loss_r
            expectancy = float(sum(r.realized_r for r in records) / count)
            kelly = win_rate - ((1.0 - win_rate) / payoff_ratio) if payoff_ratio > 0 else 0.0
            half_kelly = max(0.0, 0.5 * kelly)
            cal_state = "CALIBRATED"

        has_verified_broker_fills = bool(records) and all(
            record.provenance == "VERIFIED_BROKER_FILL" for record in records
        )
        has_verified_performance_provenance = has_verified_broker_fills or (
            _is_test_runtime()
            and bool(records)
            and all(record.provenance == "TEST" for record in records)
        )
        if not has_verified_performance_provenance:
            kelly = 0.0
            half_kelly = 0.0
            cal_state = "UNCALIBRATED"

        # Distinguish meaningful structural SL losses (<= -0.35R) from minor theta/time-stop scratches
        # so rapid opening scratches trigger PROBATION rather than full-day HALTED lockout.
        _today_recs = [
            _rec
            for _rec in records
            if str(getattr(_rec, "timestamp", "") or "").startswith(today_str)
        ]
        _structural_today_consec = 0
        _last_loss_ts_str = ""
        for _rec in reversed(_today_recs):
            if _rec.outcome == "LOSS":
                if not _last_loss_ts_str:
                    _last_loss_ts_str = str(_rec.timestamp or "")
                if float(_rec.realized_r) <= -0.35:
                    _structural_today_consec += 1
            elif _rec.outcome == "WIN":
                break

        _cooldown_elapsed = False
        if _last_loss_ts_str:
            try:
                _clean_lts = _last_loss_ts_str.replace(" IST", "").strip()
                _lts_dt = datetime.fromisoformat(_clean_lts)
                if _lts_dt.tzinfo is None:
                    _lts_dt = _lts_dt.replace(tzinfo=IST)
                _cooldown_elapsed = (datetime.now(IST) - _lts_dt).total_seconds() >= 5400.0
            except Exception:
                _cooldown_elapsed = False

        _halt_triggered = bool(
            _structural_today_consec >= 5
            or (expectancy < -0.60 and _structural_today_consec >= 3)
            or (today_realized_r <= -3.0 and today_loss_count >= 3)
        )

        # Independent protective risk-state evaluation.
        # 5+ consecutive structural losses or <= -4.5R daily drawdown stay strictly HALTED
        # (never auto-downgraded to PROBATION by an intraday cooldown timer).
        if _halt_triggered and (
            _structural_today_consec >= 5 or not _cooldown_elapsed or today_realized_r <= -4.5
        ):
            status: DetectorStatus = "HALTED"
            risk_state: Literal["NORMAL", "PROBATION", "HALTED"] = "HALTED"
            multiplier = 0.0
        elif _halt_triggered and _cooldown_elapsed:
            status = "PROBATION"
            risk_state = "PROBATION"
            multiplier = 0.65
        elif has_verified_performance_provenance and (
            consecutive_losses >= 3
            or today_consecutive_losses >= 2
            or expectancy < 0.0
            or kelly <= 0.0
            or expectancy < -0.60
        ):
            status = "PROBATION"
            risk_state = "PROBATION"
            multiplier = 0.75
        elif not has_verified_performance_provenance and (
            today_consecutive_losses >= 2
            or (expectancy < -0.55 and count >= 10)
            or (count >= 12 and expectancy < 0.0)
            or (count >= 8 and 0.0 < payoff_ratio < 0.70 and expectancy < 0.20)
        ):
            status = "PROBATION"
            risk_state = "PROBATION"
            multiplier = 0.75
        elif has_verified_performance_provenance and expectancy >= 0.20 and win_rate >= 0.40:
            status = "HEALTHY"
            risk_state = "NORMAL"
            multiplier = 1.05
        else:
            status = "NORMAL"
            risk_state = "NORMAL"
            multiplier = 1.0

        return DetectorMetrics(
            alert_type=clean_type,
            sample_count=count,
            win_rate=round(win_rate, 3),
            avg_win_r=round(avg_win_r, 2),
            avg_loss_r=round(avg_loss_r, 2),
            payoff_ratio=round(payoff_ratio, 2),
            expectancy=round(expectancy, 3),
            kelly_fraction=round(kelly, 3),
            half_kelly=round(half_kelly, 3),
            consecutive_losses=consecutive_losses,
            status=status,
            confidence_multiplier=round(multiplier, 2),
            last_updated=now_str,
            today_consecutive_losses=today_consecutive_losses,
            calibration_status=cal_state,
            detector_risk_state=risk_state,
            requalification_epoch=epoch_id,
        )

    def evaluate_alert_allowed(self, alert_type: str) -> tuple[bool, float, str]:
        """
        Checks if an alert is allowed to fire based on detector degradation.
        Returns: (is_allowed, confidence_multiplier, status_message)
        """
        self._maybe_reload()
        metrics = self.get_metrics(alert_type)
        if metrics.status == "HALTED":
            return (
                False,
                0.0,
                f"Detector '{alert_type}' circuit tripped (E={metrics.expectancy:.2f}, {metrics.consecutive_losses} consecutive losses). Generation halted.",
            )
        if metrics.status == "PROBATION":
            if metrics.requalification_epoch and metrics.sample_count < self.min_samples:
                reason_detail = f"audited requalification epoch {metrics.requalification_epoch}"
            elif metrics.today_consecutive_losses >= 2:
                reason_detail = (
                    f"{metrics.today_consecutive_losses} intraday consecutive losses today"
                )
            else:
                reason_detail = f"E={metrics.expectancy:.2f}"
            prob_mult = float(getattr(metrics, "confidence_multiplier", 0.75) or 0.75)
            discount_pct = int(round((1.0 - prob_mult) * 100))
            return (
                True,
                prob_mult,
                f"Detector '{alert_type}' in probation ({reason_detail}). {discount_pct}% confidence discount applied.",
            )
        if metrics.status == "HEALTHY":
            return (
                True,
                1.05,
                f"Detector '{alert_type}' institutional alpha confirmed (E={metrics.expectancy:.2f}, W={metrics.win_rate * 100:.1f}%).",
            )
        if metrics.status == "UNCALIBRATED":
            return (
                True,
                1.0,
                f"Detector '{alert_type}' is UNCALIBRATED ({metrics.sample_count}/{self.min_samples} "
                "eligible outcomes or missing both wins and losses); no empirical alpha bonus is applied.",
            )
        return (True, 1.0, f"Detector '{alert_type}' operating within normal tolerances.")

    def get_all_metrics(self) -> dict[str, dict[str, Any]]:
        """Returns metrics for all known detectors."""
        self._maybe_reload()
        with self._lock:
            keys = sorted(self._history.keys())
        return {k: self.get_metrics(k).to_dict() for k in keys}

    def has_seen_outcome(self, dedup_key: str) -> bool:
        """Return whether an outcome dedup key has already been recorded."""
        with self._lock:
            return dedup_key in self._seen_outcomes

    def requalify_detector(
        self,
        alert_type: str,
        *,
        reviewer: str = "operator",
        reason: str = "Audited requalification",
    ) -> DetectorMetrics:
        """Advance an audited requalification epoch in PROBATION without erasing history."""
        clean_type = alert_type.upper().strip()
        if not clean_type:
            raise ValueError("alert_type is required for requalification")
        with self._lock:
            hist_list = list(self._history.get(clean_type, []))
            hist_len = len(hist_list)
            epoch_id = f"epoch-{datetime.now(IST).strftime('%Y%m%d%H%M%S')}-{hist_len}"
            self._requalification_epochs[clean_type] = {
                "epoch_id": epoch_id,
                "cutoff_index": hist_len,
                "cutoff_alert_ids": [str(r.alert_id) for r in hist_list],
                "activated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
                "reviewer": str(reviewer or "operator").strip(),
                "reason": str(reason or "Audited requalification").strip(),
            }
            self._save_unlocked()
        return self.get_metrics(clean_type)

    def requalify_all(
        self,
        *,
        reviewer: str = "operator",
        reason: str = "Audited desk requalification",
    ) -> dict[str, dict[str, Any]]:
        """Enter audited PROBATION requalification epochs across known detectors without erasing history."""
        with self._lock:
            keys = sorted(set(self._history.keys()) | set(self._requalification_epochs.keys()))
            for k in keys:
                hist_list = list(self._history.get(k, []))
                hist_len = len(hist_list)
                epoch_id = f"epoch-{datetime.now(IST).strftime('%Y%m%d%H%M%S')}-{hist_len}"
                self._requalification_epochs[k] = {
                    "epoch_id": epoch_id,
                    "cutoff_index": hist_len,
                    "cutoff_alert_ids": [str(r.alert_id) for r in hist_list],
                    "activated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
                    "reviewer": str(reviewer or "operator").strip(),
                    "reason": str(reason or "Audited desk requalification").strip(),
                }
            self._save_unlocked()
        return self.get_all_metrics()

    def reset_detector(self, alert_type: str) -> None:
        """Hermetic reset clearing history for a single detector (for isolated tests/offline admin)."""
        clean_type = alert_type.upper().strip()
        with self._lock:
            self._history.pop(clean_type, None)
            self._requalification_epochs.pop(clean_type, None)
            self._save_unlocked()

    def reset_all(self) -> None:
        """Hermetic reset clearing all detector history and dedup keys (for isolated tests)."""
        with self._lock:
            self._history.clear()
            self._seen_outcomes.clear()
            self._requalification_epochs.clear()
            self._save_unlocked()

    def _maybe_reload(self) -> None:
        """Reloads ledger if external processes updated the file on disk."""
        if not self.ledger_file.exists():
            return
        try:
            mtime = self.ledger_file.stat().st_mtime
            if mtime > getattr(self, "_last_mtime", 0.0):
                self._load()
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.detector_circuit_breaker] Non-fatal exception suppressed: {e_suppressed}"
            )

    def _save_unlocked(self) -> None:
        """Persists trade history to JSON file atomically."""
        from engine.storage.atomic_json import atomic_write_json

        try:
            data = {
                "__schema_version__": 4,
                "__seen_outcomes__": self._seen_outcomes,
                "__requalification_epochs__": self._requalification_epochs,
            }
            for k, deq in self._history.items():
                data[k] = [asdict(r) for r in deq]
            atomic_write_json(self.ledger_file, data, indent=2, ensure_ascii=False, fsync=True)
            if self.ledger_file.exists():
                self._last_mtime = self.ledger_file.stat().st_mtime
        except Exception as e:
            logger.error(f"[DetectorCircuitBreaker] Failed to save ledger: {e}")

    def _load(self) -> None:
        """Loads trade history from JSON file with self-healing recovery on corruption."""
        self._history.clear()
        self._seen_outcomes.clear()
        self._requalification_epochs.clear()
        if not self.ledger_file.exists():
            return
        try:
            self._last_mtime = self.ledger_file.stat().st_mtime
            with open(self.ledger_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._seen_outcomes = dict(data.get("__seen_outcomes__", {}))
            self._requalification_epochs = dict(data.get("__requalification_epochs__", {}))
            detector_data = {
                key: records for key, records in data.items() if not key.startswith("__")
            }
            for k, records in detector_data.items():
                self._history[k] = deque(
                    [TradeOutcome(**r) for r in records], maxlen=self.rolling_window
                )
                for record in self._history[k]:
                    dedup_key = f"{k}:{record.alert_id}"
                    self._seen_outcomes.setdefault(
                        dedup_key,
                        hashlib.sha256(
                            json.dumps(
                                {
                                    "symbol": record.symbol,
                                    "outcome": record.outcome,
                                    "realized_r": record.realized_r,
                                    **(
                                        {}
                                        if record.provenance == "LEGACY_UNVERIFIED"
                                        else {"provenance": record.provenance}
                                    ),
                                },
                                sort_keys=True,
                                separators=(",", ":"),
                            ).encode("utf-8")
                        ).hexdigest(),
                    )
        except json.JSONDecodeError as jde:
            # Self-healing: quarantine corrupted file and reinitialize clean ledger
            corrupted_backup = self.ledger_file.with_suffix(f".corrupted.{int(time.time())}.json")
            try:
                os.replace(self.ledger_file, corrupted_backup)
                logger.warning(
                    f"[DetectorCircuitBreaker] Self-healed corrupted ledger: quarantined {self.ledger_file} to {corrupted_backup} ({jde})"
                )
            except Exception as e_mv:
                logger.error(
                    f"[DetectorCircuitBreaker] Failed quarantining corrupted ledger: {e_mv}"
                )
            self._history.clear()
            self._save_unlocked()
        except Exception as e:
            logger.error(f"[DetectorCircuitBreaker] Failed to load ledger: {e}")


# Singleton instance
detector_circuit_breaker = DetectorCircuitBreaker()
