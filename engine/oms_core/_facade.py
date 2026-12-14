"""engine/oms_core/_facade.py — Dynamic facade proxy for engine.order_lifecycle test monkeypatching."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType
from typing import Any


def ol_facade() -> ModuleType:
    """Return engine.order_lifecycle module so monkeypatches resolve identically across submodules."""
    mod = sys.modules.get("engine.order_lifecycle")
    if mod is not None:
        return mod
    return importlib.import_module("engine.order_lifecycle")


def ol_paper_broker() -> Any:
    """Resolve PaperBroker respecting monkeypatches on engine.order_lifecycle or engine.paper."""
    mod = ol_facade()
    cls = getattr(mod, "PaperBroker", None)
    if cls is not None:
        return cls
    from engine.paper import PaperBroker

    return PaperBroker
