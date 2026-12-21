"""engine/contextual_cb.py — Empirical-Bayes Contextual Circuit Breaker & Counterfactual Shadow Ledger.

Solves global CB starvation: instead of halting a detector across all market conditions
after a chop-week drawdown, tracks outcomes keyed by `(alert_type, regime_bucket, dte_bucket)`
with:
  1. Hierarchical Empirical-Bayes shrinkage toward global detector prior when `n < prior_strength`.
  2. Silent counterfactual shadow ledger (`contextual_cb_shadow.json`) strictly isolated from
     `detector_performance.json` and reconciled broker fills so muted detectors auto-recover.
  3. Exponential forgetting (`BOCPD` fast reset `decay=0.50` vs steady `decay=0.95`).
"""

from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_path
from engine.storage.atomic_json import atomic_write_json
from engine.unified_regime_state import canonical_regime_bucket

logger = logging.getLogger(__name__)
_LOCK = threading.RLock()
_SHADOW_CELLS: dict[str, dict[str, float]] = {}
_LOADED = False


@dataclass(frozen=True)
class ContextualCBDecision:
    cell_key: str
    alert_type: str
    regime_bucket: str
    dte_bucket: str
    local_effective_n: float
    local_mean_r: Optional[float]
    global_mean_r: float
    shrunk_mean_r: float
    local_weight: float
    multiplier: float
    status: str  # HEALTHY | NORMAL | PROBATION | RECOVERING | HALTED
    provenance: str = "COUNTERFACTUAL_SHADOW_SHRINKAGE"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _ledger_path(path: Optional[Path] = None) -> Path:
    return (
        Path(path)
        if path is not None
        else app_data_path("calibration", "contextual_cb_shadow.json")
    )


def _dte_bucket(dte: Optional[int]) -> str:
    if dte is None:
        return "UNKNOWN"
    d = int(dte)
    if d <= 0:
        return "0DTE"
    if d <= 2:
        return "1_2DTE"
    return "3PLUS_DTE"


def _cell_key(alert_type: str, regime_bucket: str, dte_bucket: str) -> str:
    return f"{str(alert_type or '').upper().strip()}::{canonical_regime_bucket(regime_bucket)}::{dte_bucket}"


def _ensure_loaded(path: Optional[Path] = None) -> None:
    global _LOADED
    if _LOADED and path is None:
        return
    p = _ledger_path(path)
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("cells"), dict):
                _SHADOW_CELLS.clear()
                for k, v in raw["cells"].items():
                    if isinstance(v, dict):
                        _SHADOW_CELLS[str(k)] = {
                            "eff_n": float(v.get("eff_n", 0.0) or 0.0),
                            "sum_r": float(v.get("sum_r", 0.0) or 0.0),
                            "wins": float(v.get("wins", 0.0) or 0.0),
                            "losses": float(v.get("losses", 0.0) or 0.0),
                        }
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("[contextual_cb] Failed loading shadow ledger %s: %s", p, exc)
    _LOADED = True


def _persist(path: Optional[Path] = None) -> None:
    p = _ledger_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        p,
        {"updated_at": datetime.now(IST).isoformat(), "cells": _SHADOW_CELLS},
        indent=2,
    )


def reset_all() -> None:
    """Clear in-RAM contextual CB shadow state (test/session reset)."""
    global _LOADED
    with _LOCK:
        _SHADOW_CELLS.clear()
        _LOADED = False


def record_counterfactual_outcome(
    *,
    alert_type: str,
    regime: Optional[str],
    dte: Optional[int],
    realized_r: float,
    decay: float = 0.95,
    persist: bool = True,
    path: Optional[Path] = None,
) -> ContextualCBDecision:
    """Record a shadow/counterfactual observation using exponential forgetting (isolated from fills)."""
    if not math.isfinite(float(realized_r)):
        raise ValueError("realized_r must be finite")
    r_val = float(realized_r)
    lam = max(0.25, min(1.0, float(decay)))
    reg_b = canonical_regime_bucket(regime)
    dte_b = _dte_bucket(dte)
    key = _cell_key(alert_type, reg_b, dte_b)

    with _LOCK:
        _ensure_loaded(path)
        cell = _SHADOW_CELLS.get(key) or {"eff_n": 0.0, "sum_r": 0.0, "wins": 0.0, "losses": 0.0}
        cell["eff_n"] = cell["eff_n"] * lam + 1.0
        cell["sum_r"] = cell["sum_r"] * lam + r_val
        cell["wins"] = cell["wins"] * lam + (1.0 if r_val > 0 else 0.0)
        cell["losses"] = cell["losses"] * lam + (1.0 if r_val < 0 else 0.0)
        _SHADOW_CELLS[key] = cell
        if persist:
            _persist(path)

    return evaluate_contextual_confidence(
        alert_type=alert_type, regime=reg_b, dte=dte, global_mean_r=0.0, path=path
    )


def apply_bocpd_forgetting(
    *,
    regime: Optional[str] = None,
    reset_decay: float = 0.50,
    persist: bool = True,
    path: Optional[Path] = None,
) -> int:
    """Discount stale rolling contextual counts quickly when BOCPD detects a structural shift."""
    lam = max(0.10, min(0.95, float(reset_decay)))
    target_reg = canonical_regime_bucket(regime) if regime else None
    updated = 0
    with _LOCK:
        _ensure_loaded(path)
        for key, cell in _SHADOW_CELLS.items():
            if target_reg and f"::{target_reg}::" not in key:
                continue
            for field in ("eff_n", "sum_r", "wins", "losses"):
                cell[field] = float(cell.get(field, 0.0)) * lam
            updated += 1
        if updated and persist:
            _persist(path)
    return updated


def evaluate_contextual_confidence(
    *,
    alert_type: str,
    regime: Optional[str],
    dte: Optional[int] = None,
    global_mean_r: float = 0.0,
    prior_strength: float = 10.0,
    path: Optional[Path] = None,
) -> ContextualCBDecision:
    """Compute Empirical-Bayes shrunk expectancy & multiplier for `(detector, regime, dte)`."""
    reg_b = canonical_regime_bucket(regime)
    dte_b = _dte_bucket(dte)
    key = _cell_key(alert_type, reg_b, dte_b)

    with _LOCK:
        _ensure_loaded(path)
        cell = _SHADOW_CELLS.get(key)
        eff_n = float(cell["eff_n"]) if cell else 0.0
        sum_r = float(cell["sum_r"]) if cell else 0.0

    local_mean = (sum_r / eff_n) if eff_n > 1e-6 else None
    w_local = eff_n / (eff_n + max(1.0, float(prior_strength)))
    shrunk = (
        (w_local * local_mean + (1.0 - w_local) * float(global_mean_r))
        if local_mean is not None
        else float(global_mean_r)
    )

    if eff_n >= 8.0 and local_mean is not None and local_mean <= -0.35:
        status, mult = "HALTED", 0.0
    elif shrunk <= -0.10:
        status, mult = "PROBATION", 0.75
    elif eff_n >= 5.0 and local_mean is not None and local_mean >= 0.15 and global_mean_r < 0.0:
        # Auto-recovery signal: detector is winning in the active regime despite global slump
        status, mult = "RECOVERING", 0.90
    elif shrunk >= 0.20:
        status, mult = "HEALTHY", 1.05
    else:
        status, mult = "NORMAL", 1.0

    return ContextualCBDecision(
        cell_key=key,
        alert_type=str(alert_type or "").upper().strip(),
        regime_bucket=reg_b,
        dte_bucket=dte_b,
        local_effective_n=round(eff_n, 2),
        local_mean_r=round(local_mean, 4) if local_mean is not None else None,
        global_mean_r=round(float(global_mean_r), 4),
        shrunk_mean_r=round(shrunk, 4),
        local_weight=round(w_local, 4),
        multiplier=mult,
        status=status,
    )
