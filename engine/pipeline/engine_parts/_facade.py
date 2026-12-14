"""engine/pipeline/engine_parts/_facade.py — Facade lookup preserving engine.auto_alert_engine mocks."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType


def aae_facade() -> ModuleType:
    """Return engine.auto_alert_engine module so monkeypatches resolve identically."""
    mod = sys.modules.get("engine.auto_alert_engine")
    if mod is not None:
        return mod
    return importlib.import_module("engine.auto_alert_engine")
