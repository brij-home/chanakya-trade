"""
alpha/post_close_bundle.py
──────────────────────────
Atomic post-close snapshot runner and loader for validated, strictly causal,
read-only alpha trackers:
  1. `alpha.vol_managed_core` (DOMESTIC_3 and GLOBAL_4 presets)
  2. `alpha.delivery_panic_scanner` (official NSE UDiFF CM delivery spike / churn veto)
  3. `alpha.uptrend_panic_scanner` (Lab 4 FLUSH_Z3 <= -2.5 & >SMA200 F&O stocks)

Zero broker calls, zero order mutations, zero Telegram dispatches.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from config.constants import IST_ZONE
from config.paths import app_data_path

logger = logging.getLogger("chanakya.alpha.post_close_bundle")

SNAPSHOT_FILENAME = "latest_post_close_alpha.json"
_CACHE_LOCK = threading.Lock()
_CACHE_STATE: dict[str, Any] = {"path": None, "mtime_ns": None, "data": None}
_MAX_DELIVERY_SNAPSHOT_AGE_DAYS = 10


def reset_post_close_cache() -> None:
    """Clear in-memory mtime cache (tests / singleton reset)."""
    with _CACHE_LOCK:
        _CACHE_STATE["path"] = None
        _CACHE_STATE["mtime_ns"] = None
        _CACHE_STATE["data"] = None


def snapshot_path() -> Path:
    return app_data_path("alpha_snapshots", SNAPSHOT_FILENAME)


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError as exc:
                logger.debug("[AlphaBundle] Temp cleanup note: %s", exc)


def refresh_post_close_alpha_snapshots(
    *,
    output_path: Optional[Path] = None,
    eod_db_path: Optional[Path] = None,
    udiff_cm_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Compute and atomically persist all post-close read-only alpha snapshots."""
    from alpha.delivery_panic_scanner import run_delivery_panic_scan
    from alpha.uptrend_panic_scanner import run_uptrend_panic_scan
    from alpha.vol_managed_core import compute_vol_managed_core_snapshot

    now_iso = datetime.now(IST_ZONE).isoformat()
    vol_global = compute_vol_managed_core_snapshot(preset="GLOBAL_4", db_path=eod_db_path)
    vol_domestic = compute_vol_managed_core_snapshot(preset="DOMESTIC_3", db_path=eod_db_path)
    delivery = run_delivery_panic_scan(udiff_cm_dir=udiff_cm_dir, eod_db_path=eod_db_path)
    uptrend = run_uptrend_panic_scan(eod_db_path=eod_db_path, udiff_cm_dir=udiff_cm_dir)

    bundle: dict[str, Any] = {
        "schema_version": 1,
        "generated_at_ist": now_iso,
        "provenance": "RESEARCH_ONLY_READ_ONLY",
        "vol_core": {
            "GLOBAL_4": vol_global.to_dict(),
            "DOMESTIC_3": vol_domestic.to_dict(),
        },
        "delivery_panic": delivery.to_dict(),
        "uptrend_panic": uptrend.to_dict(),
    }
    target = Path(output_path) if output_path else snapshot_path()
    _atomic_write_json(target, bundle)
    logger.info(
        "[AlphaBundle] Refreshed post-close snapshots -> %s (GLOBAL_4=%s, DOMESTIC_3=%s, "
        "delivery=%s, uptrend=%s)",
        target,
        vol_global.status,
        vol_domestic.status,
        delivery.status,
        uptrend.status,
    )
    return bundle


def get_low_delivery_churn_veto_info(
    symbol: str,
    *,
    as_of_date: Optional[str] = None,
    path: Optional[Path] = None,
) -> dict[str, Any]:
    """O(1) mtime-cached lookup for strictly causal prior-session delivery churn veto.

    Fails closed (`available=False`) when snapshot is missing, same-day/future
    relative to `as_of_date` (anti-lookahead), or older than 10 calendar days.
    """
    target = Path(path) if path else snapshot_path()
    clean_sym = str(symbol or "").upper().strip()
    if clean_sym.startswith(("NSE:", "BSE:", "MCX:")):
        clean_sym = clean_sym.split(":", 1)[1]
    clean_sym = clean_sym.replace("-EQ", "").strip()
    if not clean_sym:
        return {"available": False, "would_veto": False, "reason": "EMPTY_SYMBOL"}

    try:
        st = target.stat()
    except OSError:
        return {"available": False, "would_veto": False, "reason": "SNAPSHOT_MISSING"}

    with _CACHE_LOCK:
        if (
            _CACHE_STATE["path"] == str(target)
            and _CACHE_STATE["mtime_ns"] == st.st_mtime_ns
            and isinstance(_CACHE_STATE["data"], dict)
        ):
            bundle = _CACHE_STATE["data"]
        else:
            bundle = load_post_close_alpha_snapshots(path=target)
            _CACHE_STATE["path"] = str(target)
            _CACHE_STATE["mtime_ns"] = st.st_mtime_ns
            _CACHE_STATE["data"] = bundle

    del_sec = bundle.get("delivery_panic") if isinstance(bundle, dict) else None
    if not isinstance(del_sec, dict) or del_sec.get("status") != "OK":
        return {"available": False, "would_veto": False, "reason": "DELIVERY_SECTION_UNAVAILABLE"}

    snap_date_s = str(del_sec.get("latest_session_date") or "")[:10]
    ref_date_s = str(as_of_date or datetime.now(IST_ZONE).strftime("%Y-%m-%d"))[:10]
    try:
        snap_d = date.fromisoformat(snap_date_s)
        ref_d = date.fromisoformat(ref_date_s)
    except ValueError:
        return {"available": False, "would_veto": False, "reason": "INVALID_DATE"}

    if snap_d >= ref_d:
        return {
            "available": False,
            "would_veto": False,
            "session_date": snap_date_s,
            "reason": "SAME_DAY_OR_FUTURE_SNAPSHOT",
        }
    if (ref_d - snap_d).days > _MAX_DELIVERY_SNAPSHOT_AGE_DAYS:
        return {
            "available": False,
            "would_veto": False,
            "session_date": snap_date_s,
            "reason": "STALE_DELIVERY_SNAPSHOT",
        }

    veto_map = del_sec.get("low_delivery_veto_map")
    if isinstance(veto_map, dict):
        if clean_sym in veto_map:
            return {
                "available": True,
                "would_veto": True,
                "shadow_only": True,
                "session_date": snap_date_s,
                "delivery_z": float(veto_map[clean_sym]),
                "drag_ref_5d_bps": -33.2,
            }
        return {
            "available": True,
            "would_veto": False,
            "shadow_only": True,
            "session_date": snap_date_s,
            "delivery_z": None,
        }

    # Backward-compatible fallback for older snapshots lacking low_delivery_veto_map
    for row in del_sec.get("low_delivery_vetoes") or []:
        if isinstance(row, dict) and str(row.get("symbol") or "").upper() == clean_sym:
            return {
                "available": True,
                "would_veto": True,
                "shadow_only": True,
                "session_date": snap_date_s,
                "delivery_z": float(row.get("delivery_z") or -1.5),
                "drag_ref_5d_bps": -33.2,
            }
    return {
        "available": False,
        "would_veto": False,
        "session_date": snap_date_s,
        "reason": "PARTIAL_VETO_MAP_ONLY",
    }


def load_post_close_alpha_snapshots(
    *,
    path: Optional[Path] = None,
) -> dict[str, Any]:
    """Load persisted post-close read-only alpha snapshot bundle without recomputing."""
    target = Path(path) if path else snapshot_path()
    if not target.exists():
        return {
            "status": "UNAVAILABLE",
            "provenance": "RESEARCH_ONLY_READ_ONLY",
            "reason": "Post-close alpha snapshot has not been generated yet.",
        }
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {
                "status": "UNAVAILABLE",
                "provenance": "RESEARCH_ONLY_READ_ONLY",
                "reason": "Snapshot payload is malformed.",
            }
        data.setdefault("status", "OK")
        return data
    except Exception as exc:
        logger.warning("[AlphaBundle] Failed loading %s: %s", target, exc)
        return {
            "status": "UNAVAILABLE",
            "provenance": "RESEARCH_ONLY_READ_ONLY",
            "reason": f"Snapshot read failed: {exc}",
        }
