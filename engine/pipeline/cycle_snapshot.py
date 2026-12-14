"""
engine/pipeline/cycle_snapshot.py
─────────────────────────────────
Immutable cycle-level market snapshot shared across detectors, Tier-1 gates,
and dispatch stages so index benchmark quotes, VIX, and regime metadata are
fetched once per cycle outside engine locks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import time
from typing import Any, Optional

from config.constants import IST


@dataclass(frozen=True, slots=True)
class CycleSnapshot:
    """Immutable snapshot of market benchmark and session state for one scan/eval cycle."""

    cycle_id: str
    captured_at_mono: float
    captured_at_ist: datetime
    nifty_ltp: float = 0.0
    nifty_vwap: float = 0.0
    nifty_change_pct: Optional[float] = None
    vix_level: Optional[float] = None
    market_regime: str = "UNKNOWN"
    quotes_by_symbol: dict[str, Any] = field(default_factory=dict)
    index_bars_5m: dict[str, Any] = field(default_factory=dict)
    option_chains: dict[str, Any] = field(default_factory=dict)
    sector_rs_map: dict[str, float] = field(default_factory=dict)

    @property
    def age_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.captured_at_mono)

    def has_nifty_snapshot(self) -> bool:
        return self.nifty_ltp > 0.0


def build_cycle_snapshot(
    cycle_id: str,
    *,
    quotes_by_symbol: Optional[dict[str, Any]] = None,
    index_bars_5m: Optional[dict[str, Any]] = None,
    option_chains: Optional[dict[str, Any]] = None,
    sector_rs_map: Optional[dict[str, float]] = None,
    nifty_ltp: float = 0.0,
    nifty_vwap: float = 0.0,
    nifty_change_pct: Optional[float] = None,
    vix_level: Optional[float] = None,
    market_regime: str = "UNKNOWN",
) -> CycleSnapshot:
    """Construct a CycleSnapshot reusing pre-fetched cycle maps without blocking I/O."""
    q_map = dict(quotes_by_symbol) if quotes_by_symbol else {}
    if nifty_ltp <= 0.0 and q_map:
        for key in ("NSE:NIFTY 50", "NSE:NIFTY50-INDEX", "NIFTY 50", "NIFTY"):
            q_obj = q_map.get(key)
            if q_obj is not None:
                nifty_ltp = float(
                    getattr(q_obj, "last_price", 0.0) or getattr(q_obj, "ltp", 0.0) or 0.0
                )
                nifty_vwap = float(getattr(q_obj, "vwap", 0.0) or nifty_vwap or 0.0)
                raw_chg = getattr(q_obj, "change_pct", None)
                if raw_chg is not None and nifty_change_pct is None:
                    nifty_change_pct = float(raw_chg)
                break

    return CycleSnapshot(
        cycle_id=cycle_id,
        captured_at_mono=time.monotonic(),
        captured_at_ist=datetime.now(IST),
        nifty_ltp=float(nifty_ltp or 0.0),
        nifty_vwap=float(nifty_vwap or 0.0),
        nifty_change_pct=nifty_change_pct,
        vix_level=vix_level,
        market_regime=market_regime,
        quotes_by_symbol=q_map,
        index_bars_5m=dict(index_bars_5m) if index_bars_5m else {},
        option_chains=dict(option_chains) if option_chains else {},
        sector_rs_map=dict(sector_rs_map) if sector_rs_map else {},
    )
