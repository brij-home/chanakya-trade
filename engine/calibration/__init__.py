"""Wave 2 Domain Barrel: Calibration, Meta-Labeling, Shadow Eval & Drift Watchdogs.

Zero-breakage namespace grouping existing canonical modules without breaking
direct imports or monkeypatch targets.
"""

from __future__ import annotations

from engine.cusum_watchdog import CusumWatchdog
from engine.meta_labeler import (
    load_meta_model,
    save_meta_model,
    score_meta_label_and_kelly,
    train_purged_meta_model,
)
from engine.shadow_evaluator import shadow_evaluator

__all__ = [
    "CusumWatchdog",
    "load_meta_model",
    "save_meta_model",
    "score_meta_label_and_kelly",
    "shadow_evaluator",
    "train_purged_meta_model",
]
