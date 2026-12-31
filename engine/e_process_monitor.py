"""engine/e_process_monitor.py — Anytime-valid sequential e-process alpha-decay monitor.

Uses a bounded betting-martingale e-process on realized forward-path R observations
(strictly separated from reconciled broker fills; never grants live Kelly bonuses):
    e_t   = 1 + lam * tanh(r_t / scale)    (bounded in [1 - lam, 1 + lam], E[e_t | H0] <= 1)
    logW  = sum(log(max(e_t, 1e-6)))        (supermartingale log-wealth)

Tracks BOTH active AND silent `SHADOW_QUARANTINE` detectors so you can monitor
continuously without peeking-inflated p-values:
  - `DECAY_ALERT`: log-wealth falls below log(alpha_decay) (e.g. -2.996 at alpha=0.05)
  - `CANDIDATE_EDGE`: sample >= min_obs AND log-wealth >= log(1 / alpha_edge)
  - `MONITORING`: otherwise (still accumulating evidence; zero bonus/Kelly)
"""

from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_path

logger = logging.getLogger("engine.e_process_monitor")

DEFAULT_BET_FRACTION: float = 0.25  # Conservative betting fraction lambda in (0, 0.5]
DEFAULT_R_SCALE: float = 2.0  # Smooth saturation scale for R multiples
DEFAULT_ALPHA_DECAY: float = 0.05  # Ville's inequality threshold: log(0.05) ~ -2.996
DEFAULT_ALPHA_EDGE: float = 0.05  # Ville's inequality threshold: log(20) ~ +2.996
DEFAULT_MIN_EDGE_OBS: int = 30  # Never flag CANDIDATE_EDGE below 30 clean observations


@dataclass
class EProcessState:
    detector: str
    sleeve_group: str = "GLOBAL"
    sample_count: int = 0
    log_wealth: float = 0.0
    max_log_wealth: float = 0.0
    min_log_wealth: float = 0.0
    last_r: Optional[float] = None
    state: str = "MONITORING"  # MONITORING | DECAY_ALERT | CANDIDATE_EDGE
    updated_at: Optional[str] = None
    seen_ids: list[str] = field(default_factory=list)

    @property
    def wealth(self) -> float:
        return math.exp(max(-20.0, min(20.0, self.log_wealth)))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("seen_ids", None)
        d["wealth"] = round(self.wealth, 4)
        d["log_wealth"] = round(self.log_wealth, 4)
        d["max_log_wealth"] = round(self.max_log_wealth, 4)
        d["min_log_wealth"] = round(self.min_log_wealth, 4)
        d["last_r"] = round(self.last_r, 4) if self.last_r is not None else None
        return d


def _default_store_path() -> Path:
    return app_data_path("calibration", "e_process_monitor.json")


class EProcessMonitor:
    """Thread-safe anytime-valid sequential monitor across active and shadow detectors."""

    def __init__(
        self,
        *,
        persist_path: Optional[Path] = None,
        auto_persist: bool = True,
        bet_fraction: float = DEFAULT_BET_FRACTION,
        r_scale: float = DEFAULT_R_SCALE,
        alpha_decay: float = DEFAULT_ALPHA_DECAY,
        alpha_edge: float = DEFAULT_ALPHA_EDGE,
        min_edge_obs: int = DEFAULT_MIN_EDGE_OBS,
    ) -> None:
        self._lock = threading.RLock()
        self._persist_path = persist_path
        self._auto_persist = auto_persist
        self._lam = max(0.05, min(0.5, float(bet_fraction)))
        self._scale = max(0.25, float(r_scale))
        self._decay_thr = math.log(max(1e-6, min(0.5, float(alpha_decay))))
        self._edge_thr = math.log(1.0 / max(1e-6, min(0.5, float(alpha_edge))))
        self._min_edge_obs = max(1, int(min_edge_obs))
        self._states: dict[str, EProcessState] = {}
        if auto_persist and persist_path is not None:
            self._load()

    def _load(self) -> None:
        p = self._persist_path
        if p is None or not p.exists():
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            for key, rec in (raw.get("detectors") or {}).items():
                if not isinstance(rec, dict):
                    continue
                self._states[str(key)] = EProcessState(
                    detector=str(rec.get("detector") or key),
                    sleeve_group=str(rec.get("sleeve_group") or "GLOBAL"),
                    sample_count=int(rec.get("sample_count") or 0),
                    log_wealth=float(rec.get("log_wealth") or 0.0),
                    max_log_wealth=float(rec.get("max_log_wealth") or 0.0),
                    min_log_wealth=float(rec.get("min_log_wealth") or 0.0),
                    last_r=float(rec["last_r"]) if rec.get("last_r") is not None else None,
                    state=str(rec.get("state") or "MONITORING"),
                    updated_at=rec.get("updated_at"),
                    seen_ids=list(rec.get("seen_ids") or [])[-500:],
                )
        except Exception as exc:
            logger.warning("[EProcessMonitor] Could not load %s: %s", p, exc)

    def _persist(self) -> None:
        if not self._auto_persist or self._persist_path is None:
            return
        try:
            from engine.storage.atomic_json import atomic_write_json

            payload = {
                "updated_at": datetime.now(IST).isoformat(),
                "detectors": {
                    k: {**st.to_dict(), "seen_ids": st.seen_ids[-500:]}
                    for k, st in self._states.items()
                },
            }
            atomic_write_json(self._persist_path, payload, compact=True, fsync=False)
        except Exception as exc:
            logger.warning("[EProcessMonitor] Persist failed: %s", exc)

    def record_observation(
        self,
        detector: str,
        realized_r: float,
        *,
        record_id: Optional[str] = None,
        sleeve_group: str = "GLOBAL",
        as_of: Optional[datetime] = None,
    ) -> EProcessState:
        """Update anytime-valid betting martingale with one closed forward-path R outcome."""
        r_val = float(realized_r)
        if not math.isfinite(r_val):
            raise ValueError(f"realized_r must be finite (got {realized_r!r})")
        det_u = str(detector or "UNKNOWN").upper().strip()
        if not det_u:
            det_u = "UNKNOWN"
        now_iso = (as_of or datetime.now(IST)).isoformat()

        with self._lock:
            st = self._states.get(det_u)
            if st is None:
                st = EProcessState(detector=det_u, sleeve_group=str(sleeve_group or "GLOBAL"))
                self._states[det_u] = st
            if record_id and record_id in st.seen_ids:
                return st

            # Linear bounded payoff preserves E[e_t | H0: E[R] <= 0] <= 1 even under skewed R-multiples
            # (unlike nonlinear tanh(), which yields negative drift on 0-EV +2R/-1R and positive drift on 0-EV +0.5R/-2R).
            payoff = max(-1.0, min(1.0, r_val / self._scale))
            e_t = max(1e-6, 1.0 + self._lam * payoff)
            st.log_wealth = max(-20.0, min(20.0, st.log_wealth + math.log(e_t)))
            st.max_log_wealth = max(st.max_log_wealth, st.log_wealth)
            st.min_log_wealth = min(st.min_log_wealth, st.log_wealth)
            st.sample_count += 1
            st.last_r = r_val
            st.updated_at = now_iso
            if record_id:
                st.seen_ids.append(str(record_id))
                if len(st.seen_ids) > 2000:
                    st.seen_ids = st.seen_ids[-2000:]

            if st.log_wealth <= self._decay_thr:
                st.state = "DECAY_ALERT"
            elif st.sample_count >= self._min_edge_obs and st.log_wealth >= self._edge_thr:
                st.state = "CANDIDATE_EDGE"
            else:
                st.state = "MONITORING"

            self._persist()
            return st

    def get_summary(self) -> dict[str, Any]:
        """Return compact anytime-valid monitor summary for health-summary & tournament review."""
        with self._lock:
            rows = [st.to_dict() for st in self._states.values()]
        decay = sorted(r["detector"] for r in rows if r["state"] == "DECAY_ALERT")
        cand = sorted(r["detector"] for r in rows if r["state"] == "CANDIDATE_EDGE")
        return {
            "detectors_tracked": len(rows),
            "decay_alert_count": len(decay),
            "decay_alert_detectors": decay,
            "candidate_edge_count": len(cand),
            "candidate_edge_detectors": cand,
            "provenance": "FORWARD_PATH_OBSERVATION_ONLY",
        }

    def reset(self) -> None:
        with self._lock:
            self._states.clear()


_MONITOR_LOCK = threading.Lock()
_MONITOR_INSTANCE: Optional[EProcessMonitor] = None


def get_e_process_monitor() -> EProcessMonitor:
    import os

    global _MONITOR_INSTANCE
    if _MONITOR_INSTANCE is None:
        with _MONITOR_LOCK:
            if _MONITOR_INSTANCE is None:
                in_test = bool(
                    os.environ.get("CHANAKYA_TESTING") == "1"
                    or os.environ.get("DEPLOY_MODE") == "test"
                    or "PYTEST_CURRENT_TEST" in os.environ
                )
                _MONITOR_INSTANCE = EProcessMonitor(
                    persist_path=None if in_test else _default_store_path(),
                    auto_persist=not in_test,
                )
    return _MONITOR_INSTANCE


def reset_all() -> None:
    """Uniform SSOT reset hook for EProcessMonitor singleton."""
    global _MONITOR_INSTANCE
    with _MONITOR_LOCK:
        if _MONITOR_INSTANCE is not None:
            _MONITOR_INSTANCE.reset()
        _MONITOR_INSTANCE = None
