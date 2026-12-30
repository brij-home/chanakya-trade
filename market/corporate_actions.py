"""market/corporate_actions.py — Effective-dated SSOT for NSE symbol renames & corporate actions.

Reads versioned registry from ``data/universes/symbol_renames.json`` so ticker transitions
and verified split/bonus metadata stay auditable data diffs rather than scattered Python literals.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("market.corporate_actions")

_REGISTRY_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "universes" / "symbol_renames.json"
)
_CACHE: dict[str, Any] | None = None


@dataclass(frozen=True)
class SymbolRename:
    old_symbol: str
    canonical_symbol: str
    effective_date: str
    source: str
    notes: str = ""


def load_corporate_action_registry(*, force_reload: bool = False) -> dict[str, Any]:
    """Load and cache the versioned corporate-action & symbol-rename registry."""
    global _CACHE
    if _CACHE is not None and not force_reload:
        return _CACHE
    if not _REGISTRY_PATH.exists():
        logger.warning("[corporate_actions] Registry missing at %s", _REGISTRY_PATH)
        _CACHE = {"renames": {}, "demerger_entities": {}, "verified_corporate_actions_2026": []}
        return _CACHE
    try:
        data = json.loads(_REGISTRY_PATH.read_text(encoding="utf-8"))
        _CACHE = data if isinstance(data, dict) else {"renames": {}}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[corporate_actions] Failed loading registry: %s", exc)
        _CACHE = {"renames": {}, "demerger_entities": {}, "verified_corporate_actions_2026": []}
    return _CACHE


def get_symbol_renames() -> dict[str, SymbolRename]:
    """Return mapping of legacy NSE symbol -> ``SymbolRename`` metadata."""
    raw = load_corporate_action_registry().get("renames") or {}
    out: dict[str, SymbolRename] = {}
    for old_sym, meta in raw.items():
        if not isinstance(meta, dict):
            continue
        canon = str(meta.get("canonical") or "").upper().strip()
        if not canon:
            continue
        out[str(old_sym).upper().strip()] = SymbolRename(
            old_symbol=str(old_sym).upper().strip(),
            canonical_symbol=canon,
            effective_date=str(meta.get("effective_date") or ""),
            source=str(meta.get("source") or ""),
            notes=str(meta.get("notes") or ""),
        )
    return out


def resolve_canonical_symbol(symbol: str, *, as_of_date: str | None = None) -> str:
    """Resolve a legacy/renamed ticker to its canonical trading symbol (respecting effective_date)."""
    sym = str(symbol or "").upper().strip()
    if not sym:
        return ""
    renames = get_symbol_renames()
    visited: set[str] = set()
    while sym in renames and sym not in visited:
        visited.add(sym)
        entry = renames[sym]
        if as_of_date and entry.effective_date and as_of_date[:10] < entry.effective_date:
            break
        sym = entry.canonical_symbol
    return sym


def get_legacy_aliases(canonical_symbol: str) -> list[str]:
    """Return legacy aliases known to have transitioned into ``canonical_symbol``."""
    target = str(canonical_symbol or "").upper().strip()
    return [old for old, meta in get_symbol_renames().items() if meta.canonical_symbol == target]


def get_verified_corporate_actions(symbol: str | None = None) -> list[dict[str, Any]]:
    """Return documented corporate actions (optionally filtered by symbol)."""
    items = list(load_corporate_action_registry().get("verified_corporate_actions_2026") or [])
    if not symbol:
        return items
    sym = resolve_canonical_symbol(symbol)
    return [it for it in items if str(it.get("symbol") or "").upper() == sym]


def compute_adjusted_close_series(df: Any, symbol: str) -> Any:
    """Return a copy of ``df`` with backward-adjusted ``close`` (and OHLC) for verified actions.

    Does NOT mutate raw ``ohlcv_daily`` rows; dates strictly before each ``ex_date``
    are multiplied by ``observed_ratio`` so split/bonus cliffs are smoothed for backtests.
    """
    import pandas as pd

    if df is None or getattr(df, "empty", True):
        return df
    actions = [
        a
        for a in get_verified_corporate_actions(symbol)
        if a.get("ex_date") and a.get("observed_ratio")
    ]
    if not actions:
        return df.copy()
    out = df.copy()
    idx_dates = pd.to_datetime(out.index).strftime("%Y-%m-%d")
    factor = pd.Series(1.0, index=out.index, dtype="float64")
    for act in sorted(actions, key=lambda x: str(x["ex_date"])):
        ratio = float(act["observed_ratio"])
        if 0.0 < ratio < 100.0 and ratio != 1.0:
            mask = idx_dates < str(act["ex_date"])[:10]
            factor.loc[mask] *= ratio
    for col in ("open", "high", "low", "close"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce") * factor
    if "volume" in out.columns:
        out["volume"] = pd.to_numeric(out["volume"], errors="coerce") / factor
    out["corp_action_factor"] = factor
    return out


def reset_all() -> None:
    """Reset in-memory registry cache (for hermetic pytest isolation)."""
    global _CACHE
    _CACHE = None
