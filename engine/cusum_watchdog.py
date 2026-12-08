# -*- coding: utf-8 -*-
"""
engine/cusum_watchdog.py
────────────────────────
Sequential Two-Sided Tabular CUSUM Drift Watchdog (Phase F).

Monitors four orthogonal quantitative quality streams per detector/sleeve and globally:
  1. realized_net_r             — Lower-tail S_t^- alarm on realized Net-R multiple degradation
  2. meta_brier_error           — Upper-tail S_t^+ alarm on meta-model Brier calibration drift
  3. execution_slippage_drag    — Upper-tail S_t^+ alarm on execution_tco_logs slippage drag (bps)
  4. hit_rate_regime_mismatch   — Two-sided S_t^+ / S_t^- alarm on hit-rate / regime-mismatch drift

Two-sided tabular CUSUM equations:
    z_t   = (x_t - mu_0) / max(sigma_0, eps)
    S_t^+ = max(0.0, S_{t-1}^+ + z_t - k)
    S_t^- = max(0.0, S_{t-1}^- - z_t - k)

Explicit detector/sleeve state machine:
    NORMAL -> WARNING -> ALARM_THROTTLED -> COOLDOWN -> NORMAL

Safety invariants:
  - Enforces minimum warmup sample count (default n >= 15) before alarming.
  - Never blocks, demotes, or alters protective exit / invalidation / SL management paths.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from config.constants import IST

logger = logging.getLogger("engine.cusum_watchdog")

STREAM_REALIZED_NET_R = "realized_net_r"
STREAM_META_BRIER_ERROR = "meta_brier_error"
STREAM_EXECUTION_SLIPPAGE_DRAG = "execution_slippage_drag"
STREAM_HIT_RATE_REGIME_MISMATCH = "hit_rate_regime_mismatch"

CANONICAL_CUSUM_STREAMS: tuple[str, ...] = (
    STREAM_REALIZED_NET_R,
    STREAM_META_BRIER_ERROR,
    STREAM_EXECUTION_SLIPPAGE_DRAG,
    STREAM_HIT_RATE_REGIME_MISMATCH,
)

GG4_SLEEVE_SET: frozenset[str] = frozenset(
    {
        "S1_0DTE_BO_EMA",
        "S2_PM_PB_CR",
        "S3_0DTE_GEX_FLY",
        "S4_0DTE_CONDOR_COMB",
        "GG4_INDEX",
    }
)
_INDEX_ROOT_TOKENS: tuple[str, ...] = (
    "MIDCPNIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "NIFTY",
    "SENSEX",
    "BANKEX",
    "INDIAVIX",
)


def classify_cusum_asset_group(
    symbol: str = "", *, sleeve: str = "", routing_mode: str = "", sleeve_group: str = ""
) -> str:
    """Partition drift/slippage telemetry strictly between `GG4_INDEX` and `NON_GG4_STOCK`."""
    sg_u = str(sleeve_group or "").upper().strip()
    if sg_u in ("LEGACY_NON_GG4", "GG4_INDEX", "NON_GG4_STOCK"):
        return sg_u
    slv_u = str(sleeve or "").upper().strip()
    rm_u = str(routing_mode or "").upper().strip()
    if slv_u in GG4_SLEEVE_SET or any(
        g in rm_u for g in ("S1_0DTE", "S2_PM_PB_CR", "S3_0DTE", "S4_0DTE")
    ):
        return "GG4_INDEX"
    sym_u = str(symbol or "").upper().strip()
    if any(tok in sym_u for tok in _INDEX_ROOT_TOKENS) or "-INDEX" in sym_u:
        return "GG4_INDEX"
    return "NON_GG4_STOCK"


VALID_CUSUM_STATES: tuple[str, ...] = (
    "NORMAL",
    "WARNING",
    "ALARM_THROTTLED",
    "COOLDOWN",
)

DEFAULT_STREAM_BASELINES: dict[str, dict[str, Any]] = {
    STREAM_REALIZED_NET_R: {
        "mu_0": 0.35,
        "sigma_0": 1.00,
        "k": 0.5,
        "h": 4.5,
        "warn_ratio": 0.70,
        "min_warmup": 15,
        "tail": "LOWER",
        "cooldown_ticks": 5,
    },
    STREAM_META_BRIER_ERROR: {
        "mu_0": 0.20,
        "sigma_0": 0.08,
        "k": 0.5,
        "h": 4.5,
        "warn_ratio": 0.70,
        "min_warmup": 15,
        "tail": "UPPER",
        "cooldown_ticks": 5,
    },
    STREAM_EXECUTION_SLIPPAGE_DRAG: {
        "mu_0": 8.0,
        "sigma_0": 6.0,
        "k": 0.5,
        "h": 4.5,
        "warn_ratio": 0.70,
        "min_warmup": 15,
        "tail": "UPPER",
        "cooldown_ticks": 5,
    },
    STREAM_HIT_RATE_REGIME_MISMATCH: {
        "mu_0": 0.25,
        "sigma_0": 0.20,
        "k": 0.5,
        "h": 4.5,
        "warn_ratio": 0.70,
        "min_warmup": 15,
        "tail": "TWO_SIDED",
        "cooldown_ticks": 5,
    },
}

_PROTECTIVE_EXIT_ALERT_TYPES = frozenset(
    {
        "EXIT",
        "STOP_LOSS",
        "SL_HIT",
        "TRAILING_STOP",
        "SQUARE_OFF",
        "INTRADAY_SQUAREOFF",
        "CAS_FORCE_EXIT",
        "PROTECTIVE_EXIT",
        "PANIC_EXIT",
        "INVALIDATION",
    }
)


@dataclass
class CusumStreamConfig:
    """Configuration baseline for a detector/sleeve CUSUM stream."""

    mu_0: float
    sigma_0: float
    k: float = 0.5
    h: float = 4.5
    warn_ratio: float = 0.70
    min_warmup: int = 15
    tail: str = "TWO_SIDED"  # UPPER | LOWER | TWO_SIDED
    cooldown_ticks: int = 5


@dataclass
class CusumStreamState:
    """Sequential tabular CUSUM accumulator and state for a single (detector, stream)."""

    detector: str
    stream: str
    mu_0: float
    sigma_0: float
    k: float = 0.5
    h: float = 4.5
    warn_ratio: float = 0.70
    min_warmup: int = 15
    tail: str = "TWO_SIDED"
    cooldown_ticks: int = 5
    s_pos: float = 0.0
    s_neg: float = 0.0
    sample_count: int = 0
    last_z: float = 0.0
    last_value: Optional[float] = None
    state: str = "NORMAL"
    cooldown_remaining: int = 0
    alarm_count: int = 0
    last_alarm_at: Optional[str] = None
    updated_at: Optional[str] = None
    seen_record_ids: list[str] = field(default_factory=list)

    @property
    def warn_threshold(self) -> float:
        return round(float(self.h) * float(self.warn_ratio), 4)

    @property
    def monitored_stat(self) -> float:
        t = str(self.tail).upper()
        if t == "UPPER":
            return float(self.s_pos)
        if t == "LOWER":
            return float(self.s_neg)
        return float(max(self.s_pos, self.s_neg))

    def to_dict(self) -> dict[str, Any]:
        return {
            "detector": self.detector,
            "stream": self.stream,
            "mu_0": round(float(self.mu_0), 4),
            "sigma_0": round(float(self.sigma_0), 4),
            "k": round(float(self.k), 4),
            "h": round(float(self.h), 4),
            "warn_threshold": self.warn_threshold,
            "min_warmup": int(self.min_warmup),
            "tail": self.tail,
            "s_pos": round(float(self.s_pos), 4),
            "s_neg": round(float(self.s_neg), 4),
            "monitored_stat": round(self.monitored_stat, 4),
            "sample_count": int(self.sample_count),
            "warmup_complete": bool(self.sample_count >= self.min_warmup),
            "last_z": round(float(self.last_z), 4),
            "last_value": round(float(self.last_value), 4) if self.last_value is not None else None,
            "state": self.state,
            "cooldown_remaining": int(self.cooldown_remaining),
            "alarm_count": int(self.alarm_count),
            "last_alarm_at": self.last_alarm_at,
            "updated_at": self.updated_at,
        }


def _default_watchdog_path() -> Path:
    from config.paths import app_data_path

    return app_data_path("calibration", "cusum_watchdog.json")


class CusumWatchdog:
    """Thread-safe sequential tabular CUSUM drift monitor and detector throttling controller."""

    def __init__(
        self,
        *,
        persist_path: Optional[Path] = None,
        auto_persist: bool = True,
        default_k: float = 0.5,
        default_h: float = 4.5,
        default_min_warmup: int = 15,
    ) -> None:
        self._lock = threading.RLock()
        self._persist_path = persist_path
        self._auto_persist = auto_persist
        self._default_k = float(default_k)
        self._default_h = float(default_h)
        self._default_min_warmup = max(1, int(default_min_warmup))
        self._configs: dict[tuple[str, str], CusumStreamConfig] = {}
        self._states: dict[tuple[str, str], CusumStreamState] = {}
        self._ingested_tco_ids: set[str] = set()
        self._last_tco_ingest_mono: float = 0.0
        if auto_persist and persist_path is not None:
            self._load()

    @staticmethod
    def _norm_detector(detector: str) -> str:
        return str(detector or "GLOBAL").upper().strip()

    @staticmethod
    def _norm_stream(stream: str) -> str:
        return str(stream or STREAM_REALIZED_NET_R).lower().strip()

    def _resolve_config(self, detector: str, stream: str) -> CusumStreamConfig:
        det_u = self._norm_detector(detector)
        st_l = self._norm_stream(stream)
        if (det_u, st_l) in self._configs:
            return self._configs[(det_u, st_l)]
        if ("GLOBAL", st_l) in self._configs:
            return self._configs[("GLOBAL", st_l)]
        base = DEFAULT_STREAM_BASELINES.get(st_l)
        if base:
            return CusumStreamConfig(
                mu_0=float(base["mu_0"]),
                sigma_0=float(base["sigma_0"]),
                k=float(base.get("k", self._default_k)),
                h=float(base.get("h", self._default_h)),
                warn_ratio=float(base.get("warn_ratio", 0.70)),
                min_warmup=int(base.get("min_warmup", self._default_min_warmup)),
                tail=str(base.get("tail", "TWO_SIDED")),
                cooldown_ticks=int(base.get("cooldown_ticks", 5)),
            )
        return CusumStreamConfig(
            mu_0=0.0,
            sigma_0=1.0,
            k=self._default_k,
            h=self._default_h,
            warn_ratio=0.70,
            min_warmup=self._default_min_warmup,
            tail="TWO_SIDED",
            cooldown_ticks=5,
        )

    def configure_stream(
        self,
        detector: str,
        stream: str,
        *,
        mu_0: float,
        sigma_0: float,
        k: Optional[float] = None,
        h: Optional[float] = None,
        warn_ratio: float = 0.70,
        min_warmup: Optional[int] = None,
        tail: Optional[str] = None,
        cooldown_ticks: int = 5,
    ) -> CusumStreamConfig:
        """Configure baseline (mu_0, sigma_0) and CUSUM bounds for a detector stream."""
        det_u = self._norm_detector(detector)
        st_l = self._norm_stream(stream)
        base = DEFAULT_STREAM_BASELINES.get(st_l, {})
        cfg = CusumStreamConfig(
            mu_0=float(mu_0),
            sigma_0=max(1e-6, float(sigma_0)),
            k=float(k if k is not None else base.get("k", self._default_k)),
            h=float(h if h is not None else base.get("h", self._default_h)),
            warn_ratio=float(warn_ratio),
            min_warmup=int(
                min_warmup
                if min_warmup is not None
                else base.get("min_warmup", self._default_min_warmup)
            ),
            tail=str(tail or base.get("tail", "TWO_SIDED")).upper(),
            cooldown_ticks=max(1, int(cooldown_ticks)),
        )
        with self._lock:
            self._configs[(det_u, st_l)] = cfg
            st = self._states.get((det_u, st_l))
            if st is not None:
                st.mu_0 = cfg.mu_0
                st.sigma_0 = cfg.sigma_0
                st.k = cfg.k
                st.h = cfg.h
                st.warn_ratio = cfg.warn_ratio
                st.min_warmup = cfg.min_warmup
                st.tail = cfg.tail
                st.cooldown_ticks = cfg.cooldown_ticks
            self._maybe_persist()
        return cfg

    def update(
        self,
        detector: str,
        stream: str,
        value: float,
        *,
        as_of: Optional[datetime] = None,
        record_id: Optional[str] = None,
        epsilon: float = 1e-6,
        _persist: bool = True,
    ) -> CusumStreamState:
        """Advance tabular two-sided CUSUM with one causal observation."""
        x_val = float(value)
        if not math.isfinite(x_val):
            raise ValueError(f"CUSUM observation must be finite (got {value!r})")

        det_u = self._norm_detector(detector)
        st_l = self._norm_stream(stream)
        now_iso = (as_of or datetime.now(IST)).isoformat()

        with self._lock:
            key = (det_u, st_l)
            st = self._states.get(key)
            if st is None:
                cfg = self._resolve_config(det_u, st_l)
                st = CusumStreamState(
                    detector=det_u,
                    stream=st_l,
                    mu_0=cfg.mu_0,
                    sigma_0=cfg.sigma_0,
                    k=cfg.k,
                    h=cfg.h,
                    warn_ratio=cfg.warn_ratio,
                    min_warmup=cfg.min_warmup,
                    tail=cfg.tail,
                    cooldown_ticks=cfg.cooldown_ticks,
                )
                self._states[key] = st

            if record_id and record_id in st.seen_record_ids:
                return st

            z_t = (x_val - st.mu_0) / max(float(st.sigma_0), float(epsilon))
            st.s_pos = max(0.0, float(st.s_pos) + z_t - float(st.k))
            st.s_neg = max(0.0, float(st.s_neg) - z_t - float(st.k))
            st.sample_count += 1
            st.last_z = z_t
            st.last_value = x_val
            st.updated_at = now_iso
            if record_id:
                st.seen_record_ids.append(record_id)
                if len(st.seen_record_ids) > 500:
                    st.seen_record_ids = st.seen_record_ids[-500:]

            stat = st.monitored_stat
            warn_thr = st.h * st.warn_ratio

            if st.sample_count < st.min_warmup:
                st.state = "NORMAL"
                st.cooldown_remaining = 0
            elif stat >= st.h:
                if st.state != "ALARM_THROTTLED":
                    st.alarm_count += 1
                    st.last_alarm_at = now_iso
                st.state = "ALARM_THROTTLED"
                st.cooldown_remaining = st.cooldown_ticks
            elif st.state == "ALARM_THROTTLED":
                # Enter COOLDOWN once statistic drops below alarm threshold h
                st.state = "COOLDOWN"
                st.cooldown_remaining = max(0, st.cooldown_ticks - 1)
                if st.cooldown_remaining == 0 and stat < warn_thr:
                    st.state = "NORMAL"
            elif st.state == "COOLDOWN":
                st.cooldown_remaining = max(0, st.cooldown_remaining - 1)
                if st.cooldown_remaining == 0:
                    st.state = "WARNING" if stat >= warn_thr else "NORMAL"
            elif stat >= warn_thr:
                st.state = "WARNING"
            else:
                st.state = "NORMAL"

            if _persist:
                self._maybe_persist()
            return st

    def step_cooldown(
        self, detector: str, stream: str, *, decay_factor: float = 0.75
    ) -> CusumStreamState:
        """Explicitly advance recovery from ALARM_THROTTLED -> COOLDOWN -> NORMAL."""
        det_u = self._norm_detector(detector)
        st_l = self._norm_stream(stream)
        with self._lock:
            st = self._states.get((det_u, st_l))
            if st is None:
                cfg = self._resolve_config(det_u, st_l)
                st = CusumStreamState(
                    detector=det_u,
                    stream=st_l,
                    mu_0=cfg.mu_0,
                    sigma_0=cfg.sigma_0,
                    k=cfg.k,
                    h=cfg.h,
                    warn_ratio=cfg.warn_ratio,
                    min_warmup=cfg.min_warmup,
                    tail=cfg.tail,
                    cooldown_ticks=cfg.cooldown_ticks,
                )
                self._states[(det_u, st_l)] = st
                return st

            factor = max(0.0, min(1.0, float(decay_factor)))
            st.s_pos *= factor
            st.s_neg *= factor
            warn_thr = st.h * st.warn_ratio
            if st.state == "ALARM_THROTTLED":
                st.state = "COOLDOWN"
                st.cooldown_remaining = max(1, st.cooldown_remaining)
            elif st.state == "COOLDOWN":
                st.cooldown_remaining = max(0, st.cooldown_remaining - 1)
                if st.cooldown_remaining == 0 and st.monitored_stat < warn_thr:
                    st.state = "NORMAL"
            elif st.state == "WARNING" and st.monitored_stat < warn_thr:
                st.state = "NORMAL"
            st.updated_at = datetime.now(IST).isoformat()
            self._maybe_persist()
            return st

    def ingest_execution_tco_logs(self, *, limit: int = 200, min_interval_sec: float = 0.0) -> int:
        """Ingest slippage drag (bps) from persisted execution_tco_logs into CUSUM stream."""
        if min_interval_sec > 0.0:
            now_mono = time.monotonic()
            with self._lock:
                if (
                    self._last_tco_ingest_mono > 0.0
                    and (now_mono - self._last_tco_ingest_mono) < min_interval_sec
                ):
                    return 0
                self._last_tco_ingest_mono = now_mono

        try:
            import inspect
            from engine.order_lifecycle import summarize_execution_tco

            # Fetch all live/shadow rows cleanly while remaining compatible with mocked lambdas
            if "exclude_sleeve_groups" in inspect.signature(summarize_execution_tco).parameters:
                summary = summarize_execution_tco(
                    limit=limit,
                    exclude_sleeve_groups=("LEGACY_NON_GG4",),
                )
            else:
                summary = summarize_execution_tco(limit=limit)
            records = list(summary.get("records") or [])
        except Exception as exc_tco:
            logger.debug("[CusumWatchdog] execution_tco_logs ingestion skipped: %s", exc_tco)
            return 0

        ingested = 0
        for row in reversed(records):
            rec_id = str(row.get("tco_id") or f"{row.get('order_id')}:{row.get('recorded_at')}")
            with self._lock:
                if rec_id in self._ingested_tco_ids:
                    continue
                self._ingested_tco_ids.add(rec_id)
                if len(self._ingested_tco_ids) > 2000:
                    self._ingested_tco_ids = set(list(self._ingested_tco_ids)[-1000:])
            det = str(row.get("symbol") or "GLOBAL").upper().strip()
            grp = classify_cusum_asset_group(
                det,
                routing_mode=str(row.get("routing_mode") or ""),
                sleeve_group=str(row.get("sleeve_group") or ""),
            )
            if grp == "LEGACY_NON_GG4":
                continue
            arrival = float(row.get("arrival_price") or 0.0)
            qty = int(row.get("quantity") or 0)
            notional = arrival * qty
            slip_inr = float(row.get("slippage_inr") or 0.0)
            if notional > 0:
                slip_bps = max(0.0, (slip_inr / notional) * 10_000.0)
            else:
                slip_bps = float(row.get("total_tco_bps") or 0.0)
            # Route slippage strictly to asset-class stream (GG4_INDEX vs NON_GG4_STOCK) + symbol,
            # preventing illiquid stock-option slippage from triggering GLOBAL halts on GG4.
            self.update(
                grp,
                STREAM_EXECUTION_SLIPPAGE_DRAG,
                slip_bps,
                record_id=rec_id,
                _persist=False,
            )
            if det and det not in ("GLOBAL", grp):
                self.update(
                    det,
                    STREAM_EXECUTION_SLIPPAGE_DRAG,
                    slip_bps,
                    record_id=rec_id,
                    _persist=False,
                )
            ingested += 1
        if ingested > 0:
            with self._lock:
                self._maybe_persist()
        return ingested

    def get_detector_governance(
        self, detector: str, *, sleeve: Optional[str] = None, symbol: Optional[str] = None
    ) -> dict[str, Any]:
        """Return effective CUSUM state, weight multiplier, and shadow-demotion mandate (partitioned by sleeve/asset group)."""
        det_u = self._norm_detector(detector)
        slv_u = self._norm_detector(sleeve) if sleeve else ""
        grp = classify_cusum_asset_group(str(symbol or det_u), sleeve=slv_u)
        candidates = [det_u, grp, "GLOBAL"]
        if slv_u:
            candidates.insert(1, slv_u)

        rank = {"NORMAL": 0, "WARNING": 1, "COOLDOWN": 2, "ALARM_THROTTLED": 3}
        worst_state = "NORMAL"
        alarmed_streams: list[str] = []
        warning_streams: list[str] = []

        with self._lock:
            for (det_k, st_l), st in self._states.items():
                if det_k not in candidates:
                    continue
                if st.state == "ALARM_THROTTLED":
                    alarmed_streams.append(f"{det_k}:{st_l}")
                elif st.state in ("WARNING", "COOLDOWN"):
                    warning_streams.append(f"{det_k}:{st_l}")
                if rank.get(st.state, 0) > rank.get(worst_state, 0):
                    worst_state = st.state

        if worst_state == "ALARM_THROTTLED":
            weight_mult = 0.25
            demote_shadow = True
        elif worst_state == "COOLDOWN":
            weight_mult = 0.50
            demote_shadow = True
        elif worst_state == "WARNING":
            weight_mult = 0.70
            demote_shadow = False
        else:
            weight_mult = 1.0
            demote_shadow = False

        return {
            "detector": self._norm_detector(detector),
            "state": worst_state,
            "weight_multiplier": weight_mult,
            "demote_to_shadow": demote_shadow,
            "alarmed_streams": sorted(set(alarmed_streams)),
            "warning_streams": sorted(set(warning_streams)),
        }

    def get_status_report(self) -> dict[str, Any]:
        """Return structured CUSUM telemetry summary for drift, ops briefs, and /api/system/telemetry-red."""
        with self._lock:
            states_list = [st.to_dict() for st in self._states.values()]
            alarmed = [s for s in states_list if s["state"] == "ALARM_THROTTLED"]
            cooldown = [s for s in states_list if s["state"] == "COOLDOWN"]
            warnings = [s for s in states_list if s["state"] == "WARNING"]
            overall_state = (
                "ALARM_THROTTLED"
                if alarmed
                else ("COOLDOWN" if cooldown else ("WARNING" if warnings else "NORMAL"))
            )
            return {
                "overall_state": overall_state,
                "streams_monitored": len(states_list),
                "alarmed_count": len(alarmed),
                "cooldown_count": len(cooldown),
                "warning_count": len(warnings),
                "alarmed_detectors": sorted({s["detector"] for s in alarmed}),
                "cooldown_detectors": sorted({s["detector"] for s in cooldown}),
                "warning_detectors": sorted({s["detector"] for s in warnings}),
                "streams": states_list,
                "canonical_streams": list(CANONICAL_CUSUM_STREAMS),
            }

    def reset_stream(self, detector: str, stream: Optional[str] = None) -> int:
        """Reset a single detector/stream (or all streams for a detector) cleanly."""
        det_u = self._norm_detector(detector)
        st_l = self._norm_stream(stream) if stream else None
        removed = 0
        with self._lock:
            keys = [k for k in self._states if k[0] == det_u and (st_l is None or k[1] == st_l)]
            for k in keys:
                self._states.pop(k, None)
                removed += 1
            if removed:
                self._maybe_persist()
        return removed

    def reset(self) -> None:
        with self._lock:
            self._configs.clear()
            self._states.clear()
            self._ingested_tco_ids.clear()
            self._maybe_persist()

    def _maybe_persist(self) -> None:
        if not self._auto_persist:
            return
        target = self._persist_path
        if target is None:
            return
        try:
            from engine.storage.atomic_json import atomic_write_json

            payload = {
                "configs": {
                    f"{det}::{st}": asdict(cfg) for (det, st), cfg in self._configs.items()
                },
                "states": {
                    f"{det}::{st}": {
                        "detector": st_obj.detector,
                        "stream": st_obj.stream,
                        "mu_0": st_obj.mu_0,
                        "sigma_0": st_obj.sigma_0,
                        "k": st_obj.k,
                        "h": st_obj.h,
                        "warn_ratio": st_obj.warn_ratio,
                        "min_warmup": st_obj.min_warmup,
                        "tail": st_obj.tail,
                        "cooldown_ticks": st_obj.cooldown_ticks,
                        "s_pos": st_obj.s_pos,
                        "s_neg": st_obj.s_neg,
                        "sample_count": st_obj.sample_count,
                        "last_z": st_obj.last_z,
                        "last_value": st_obj.last_value,
                        "state": st_obj.state,
                        "cooldown_remaining": st_obj.cooldown_remaining,
                        "alarm_count": st_obj.alarm_count,
                        "last_alarm_at": st_obj.last_alarm_at,
                        "updated_at": st_obj.updated_at,
                        "seen_record_ids": st_obj.seen_record_ids[-100:],
                    }
                    for (det, st), st_obj in self._states.items()
                },
            }
            atomic_write_json(target, payload, indent=2)
        except Exception as exc_save:
            logger.debug("[CusumWatchdog] Persist skipped: %s", exc_save)

    def _load(self) -> None:
        target = self._persist_path
        if target is None or not target.exists():
            return
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            for key_str, cfg_raw in (raw.get("configs") or {}).items():
                if "::" not in key_str or not isinstance(cfg_raw, dict):
                    continue
                det_u, st_l = key_str.split("::", 1)
                self._configs[(det_u, st_l)] = CusumStreamConfig(**cfg_raw)
            for key_str, st_raw in (raw.get("states") or {}).items():
                if "::" not in key_str or not isinstance(st_raw, dict):
                    continue
                det_u, st_l = key_str.split("::", 1)
                self._states[(det_u, st_l)] = CusumStreamState(**st_raw)
        except Exception as exc_load:
            logger.debug("[CusumWatchdog] Load skipped (%s): %s", target, exc_load)


_DEFAULT_WATCHDOG_LOCK = threading.Lock()
_DEFAULT_WATCHDOG: Optional[CusumWatchdog] = None


def get_cusum_watchdog() -> CusumWatchdog:
    """Return process singleton CUSUM watchdog."""
    global _DEFAULT_WATCHDOG
    with _DEFAULT_WATCHDOG_LOCK:
        if _DEFAULT_WATCHDOG is None:
            _DEFAULT_WATCHDOG = CusumWatchdog(persist_path=None, auto_persist=False)
        return _DEFAULT_WATCHDOG


def is_protective_exit_alert(alert: Any) -> bool:
    """Return True if alert represents an exit / invalidation / protective SL management action."""
    if alert is None:
        return False
    atype = str(getattr(alert, "alert_type", "") or "").upper().strip()
    stage = str(getattr(alert, "stage", "") or "").upper().strip()
    if atype in _PROTECTIVE_EXIT_ALERT_TYPES or any(
        tok in atype for tok in ("EXIT", "SQUARE_OFF", "SQUAREOFF", "INVALIDAT", "STOP_LOSS")
    ):
        return True
    if bool(
        getattr(alert, "is_invalidated", False)
        or getattr(alert, "should_trail", False)
        or getattr(alert, "is_exit", False)
        or stage in ("EXIT", "EXITED", "CLOSED", "INVALIDATED")
    ):
        return True
    metrics = getattr(alert, "metrics", {}) or {}
    if isinstance(metrics, dict) and bool(metrics.get("is_exit") or metrics.get("protective_exit")):
        return True
    return False


def apply_cusum_to_candidate_alert(
    alert: Any,
    *,
    watchdog: Optional[CusumWatchdog] = None,
) -> dict[str, Any]:
    """Auto-downweight or demote ALARM_THROTTLED detectors to SHADOW; never touches protective exits."""
    if alert is None:
        return {"state": "NORMAL", "demoted_to_shadow": False, "protective_exit_preserved": False}

    if is_protective_exit_alert(alert):
        return {"state": "NORMAL", "demoted_to_shadow": False, "protective_exit_preserved": True}

    wd = watchdog or get_cusum_watchdog()
    det = str(getattr(alert, "alert_type", "") or getattr(alert, "detector", "") or "GLOBAL")
    metrics = getattr(alert, "metrics", None)
    sleeve = (
        metrics.get("golden_goose_sleeve") or metrics.get("sleeve")
        if isinstance(metrics, dict)
        else None
    )
    gov = wd.get_detector_governance(
        det,
        sleeve=sleeve,
        symbol=str(getattr(alert, "symbol", "") or ""),
    )

    if not isinstance(alert.metrics, dict):
        alert.metrics = {}
    alert.metrics["cusum_state"] = gov["state"]
    alert.metrics["cusum_weight_multiplier"] = gov["weight_multiplier"]

    if gov["weight_multiplier"] < 1.0 and hasattr(alert, "confidence"):
        try:
            cur_conf = float(getattr(alert, "confidence", 0.0) or 0.0)
            if cur_conf > 0:
                alert.confidence = max(1, int(round(cur_conf * gov["weight_multiplier"])))
        except (TypeError, ValueError) as exc_conf:
            logger.debug("[CusumWatchdog] Confidence scaling skipped: %s", exc_conf)

    if gov["demote_to_shadow"]:
        alert.metrics["shadow_only"] = True
        alert.metrics["cusum_demoted_shadow"] = True
        alert.metrics["cusum_alarmed_streams"] = gov["alarmed_streams"]
        try:
            if str(getattr(alert, "environment", "")).upper() != "TEST":
                alert.environment = "SHADOW"
        except Exception as exc_env:
            logger.debug("[CusumWatchdog] Environment shadow tag skipped: %s", exc_env)
        if hasattr(alert, "record_audit"):
            alert.record_audit(
                "CUSUM_SHADOW_DEMOTION",
                f"Detector {det} demoted to SHADOW ({gov['state']}): {gov['alarmed_streams']}",
                actor="CUSUM_WATCHDOG",
                details=gov,
            )

    return {
        "state": gov["state"],
        "weight_multiplier": gov["weight_multiplier"],
        "demoted_to_shadow": bool(gov["demote_to_shadow"]),
        "protective_exit_preserved": False,
        "alarmed_streams": gov["alarmed_streams"],
    }
