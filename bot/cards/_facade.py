"""bot/cards/_facade.py — Facade lookup preserving bot.alert_templates module exports/mocks."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType


def templates_facade() -> ModuleType:
    """Return bot.alert_templates module so monkeypatches and sibling references resolve cleanly."""
    mod = sys.modules.get("bot.alert_templates")
    if mod is not None:
        return mod
    return importlib.import_module("bot.alert_templates")
