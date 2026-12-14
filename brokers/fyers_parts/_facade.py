"""Runtime facade bridge so monkeypatches on `brokers.fyers.*` apply across all submodules."""

from __future__ import annotations

import logging
import sys
from typing import Any

FYERS_LOGGER = logging.getLogger("brokers.fyers")


def get_fyers_facade() -> Any:
    """Return the active `brokers.fyers` module object when loaded."""
    return sys.modules.get("brokers.fyers")
