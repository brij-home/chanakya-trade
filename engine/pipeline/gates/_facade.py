"""engine/pipeline/gates/_facade.py — Facade lookup preserving engine.alert_scrutiny mocks."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType


def scrutiny_facade() -> ModuleType:
    """Return engine.alert_scrutiny module so test patches resolve identically inside gates."""
    mod = sys.modules.get("engine.alert_scrutiny")
    if mod is not None:
        return mod
    return importlib.import_module("engine.alert_scrutiny")
