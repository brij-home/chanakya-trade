"""
engine/iv_surface.py
────────────────────
Backward-compatible facade for Constant-Tenor Implied Volatility Surface,
Carry-Adjusted Forward IV Extraction, 25-Delta Skew & Authentic IV Rank Engine.

Decomposed into:
  - ``engine.iv_surface_core``: Core math, carry-adjusted forward, RV & snapshots.
  - ``engine.iv_surface_store``: SQLite/Parquet DuckDB lake persistence, SABR fit & OCM synthesis.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from config.constants import IST
from engine.iv_surface_core import (
    IVSurfaceSnapshot,
    build_iv_surface_snapshot,
    calculate_25delta_skew,
    compute_carry_adjusted_forward,
    compute_iv_rank_and_percentile,
    compute_realized_volatility_yang_zhang,
    compute_symbol_realized_vol_20d,
    extract_surface_inputs_from_chain,
    interpolate_constant_30d_variance,
    interpolate_constant_tenor_variance,
)
from engine.iv_surface_store import (
    _build_iv_surface_from_ocm_ram,
    _ensure_iv_surface_columns,
    _get_iv_db_path,
    _load_today_iv_surface_from_db,
    build_iv_surface_from_warehouse,
    classify_vrp_strategy_envelope,
    fit_sabr_smile_for_surface,
    load_historical_30d_ivs,
)
from engine.iv_surface_store import record_iv_observation as _record_iv_observation_impl
from market.single_flight_cache import SingleFlightCache

_IV_SURFACE_CACHE: SingleFlightCache[Any] = SingleFlightCache(
    soft_ttl=900.0,
    hard_ttl=3600.0,
    max_size=256,
    name="iv_surface",
    negative_ttl=120.0,
)


def record_iv_observation(
    snapshot: IVSurfaceSnapshot,
    session_date: str | None = None,
    *,
    overwrite_existing: bool = True,
) -> bool:
    """Persist one daily constant-tenor IV/skew/VRP observation and update RAM cache."""
    return _record_iv_observation_impl(
        snapshot,
        session_date=session_date,
        overwrite_existing=overwrite_existing,
        surface_cache=_IV_SURFACE_CACHE,
    )


def get_cached_iv_surface(
    symbol: str,
    *,
    non_blocking: bool = True,
    persist: bool = False,
    force_refresh: bool = False,
) -> IVSurfaceSnapshot:
    """
    RAM-First + SWR cached IV surface lookup (soft=900s, hard=3600s, negative_ttl=120s).

    Resolution order on cache miss:
      1. OCManager in-memory option chain (0 TickWarehouse Parquet scans)
      2. Today's already-persisted `iv_daily_surface` SQLite row (<1ms)
      3. TickWarehouse fallback (`build_iv_surface_from_warehouse`)
    """
    from engine.alert_identity import canonical_alert_symbol

    clean = canonical_alert_symbol(symbol).upper().strip()
    if not clean:
        return IVSurfaceSnapshot(
            symbol="",
            as_of=datetime.now(IST).isoformat(),
            status="UNAVAILABLE",
            unavailability_reason="Empty symbol.",
        )

    def _fetch() -> IVSurfaceSnapshot:
        ram_snap = _build_iv_surface_from_ocm_ram(clean)
        if ram_snap is not None:
            return ram_snap
        today_iso = datetime.now(IST).strftime("%Y-%m-%d")
        db_snap = _load_today_iv_surface_from_db(clean, today_iso)
        if db_snap is not None:
            return db_snap
        if non_blocking:
            return IVSurfaceSnapshot(
                symbol=clean,
                as_of=datetime.now(IST).isoformat(),
                status="UNAVAILABLE",
                unavailability_reason=f"No OCM RAM chain or today IV archive ready for {clean}.",
            )
        return build_iv_surface_from_warehouse(clean, persist=persist)

    return _IV_SURFACE_CACHE.get_or_fetch_sync(clean, _fetch, force_refresh=force_refresh)


def reset_all() -> None:
    """Clear in-memory IV surface cache cleanly for test isolation."""
    _IV_SURFACE_CACHE.invalidate(None)


__all__ = [
    "IVSurfaceSnapshot",
    "_IV_SURFACE_CACHE",
    "_build_iv_surface_from_ocm_ram",
    "_ensure_iv_surface_columns",
    "_get_iv_db_path",
    "_load_today_iv_surface_from_db",
    "build_iv_surface_from_warehouse",
    "build_iv_surface_snapshot",
    "calculate_25delta_skew",
    "classify_vrp_strategy_envelope",
    "compute_carry_adjusted_forward",
    "compute_iv_rank_and_percentile",
    "compute_realized_volatility_yang_zhang",
    "compute_symbol_realized_vol_20d",
    "extract_surface_inputs_from_chain",
    "fit_sabr_smile_for_surface",
    "get_cached_iv_surface",
    "interpolate_constant_30d_variance",
    "interpolate_constant_tenor_variance",
    "load_historical_30d_ivs",
    "record_iv_observation",
    "reset_all",
]
