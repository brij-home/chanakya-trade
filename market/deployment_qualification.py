"""
market/deployment_qualification.py
──────────────────────────────────
Runtime Loaded Revision, Policy Version & Effective-Dated Broker/Venue/Order-Type
Qualification Matrix (P4 Control Plane).

Single authoritative matrix capturing:
  1. Runtime loaded code provenance (`git_commit`, `git_dirty`, `boot_timestamp`, `is_stale_in_memory`)
     and active signal/risk policy version.
  2. Current owner safety blocks from docs/SAFETY_CONTRACTS.md & docs/FNO_DESK_ROADMAP.md
     (e.g. LIVE_EXECUTION_QUALIFIED gate, live basket / slicing / auto-protection blocks).
  3. Effective-dated broker/venue/segment/order-type constraints (including FYERS BFO GTT Market
     block effective 2026-11-18, Phase 2 CAS 15:36-15:40 Limit-Only rule effective 2027-02-08,
     and owner Zero-Futures policy).
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime
from typing import Any, Optional

from config.constants import IST

logger = logging.getLogger(__name__)

DEPLOYMENT_POLICY_VERSION = "2026.12.01"

_FYERS_BFO_GTT_MARKET_BLOCK_EFFECTIVE = date(2026, 11, 18)


def get_broker_venue_qualification_matrix(
    as_of: Optional[date] = None,
) -> dict[str, Any]:
    """Return effective-dated broker / exchange / segment / order-type qualification matrix."""
    ref_date = as_of or datetime.now(IST).date()
    live_qualified = os.environ.get("LIVE_EXECUTION_QUALIFIED", "").strip() == "1"
    allow_live = os.environ.get("ALLOW_LIVE_TRADING", "").strip() == "1"

    return {
        "as_of_date": ref_date.isoformat(),
        "policy_version": DEPLOYMENT_POLICY_VERSION,
        "global_safety_gates": {
            "allow_live_trading_env": allow_live,
            "live_execution_qualified": live_qualified,
            "live_multi_leg_basket": {
                "qualified": False,
                "reason": "BLOCKED_BY_SAFETY_CONTRACT_DURABLE_LEGS_PENDING",
            },
            "live_freeze_limit_slicing": {
                "qualified": False,
                "reason": "BLOCKED_BY_SAFETY_CONTRACT_CHILD_RECOVERY_PENDING",
            },
            "live_auto_protective_gtt": {
                "qualified": False,
                "reason": "BLOCKED_BY_SAFETY_CONTRACT_PROTECTION_LEDGER_PENDING",
            },
            "zero_futures_domestic": {
                "qualified": False,
                "reason": "BLOCKED_BY_OWNER_ZERO_FUTURES_POLICY",
            },
        },
        "brokers": {
            "FYERS": {
                "role": "PRIMARY",
                "venues": {
                    "NSE:EQ": {
                        "LIMIT": {"qualified": True, "effective_date": "2025-01-01"},
                        "MARKET": {
                            "qualified": True,
                            "notes": "Blocked 15:36-15:40 IST eff. 2027-02-08 Phase 2 CAS",
                        },
                        "SL_LIMIT": {"qualified": True, "effective_date": "2025-01-01"},
                    },
                    "BSE:EQ": {
                        "LIMIT": {"qualified": True, "effective_date": "2025-01-01"},
                        "MARKET": {
                            "qualified": True,
                            "notes": "Blocked 15:36-15:40 IST eff. 2027-02-08 Phase 2 CAS",
                        },
                        "SL_LIMIT": {"qualified": True, "effective_date": "2025-01-01"},
                    },
                    "NFO:OPT": {
                        "LIMIT": {"qualified": True, "effective_date": "2025-01-01"},
                        "SL_LIMIT": {"qualified": True, "effective_date": "2025-01-01"},
                        "MARKET": {
                            "qualified": True,
                            "notes": "Requires verified inside bid-ask depth (Exchange MPP/LPP; retail algo compliance per NSE/INSP/77559)",
                        },
                        "GTT_LIMIT": {"qualified": True, "effective_date": "2025-01-01"},
                        "GTT_MARKET": {"qualified": True, "effective_date": "2025-01-01"},
                    },
                    "BFO:OPT": {
                        "LIMIT": {"qualified": True, "effective_date": "2025-09-01"},
                        "SL_LIMIT": {"qualified": True, "effective_date": "2025-09-01"},
                        "MARKET": {
                            "qualified": True,
                            "notes": "Requires verified inside bid-ask depth (MPP)",
                        },
                        "GTT_LIMIT": {"qualified": True, "effective_date": "2025-09-01"},
                        "GTT_MARKET": {
                            "qualified": ref_date < _FYERS_BFO_GTT_MARKET_BLOCK_EFFECTIVE,
                            "effective_date": _FYERS_BFO_GTT_MARKET_BLOCK_EFFECTIVE.isoformat(),
                            "reason": "FYERS Nov 18 2026 exclusion: GTT Market orders blocked on BFO contracts",
                        },
                    },
                    "NFO:FUT": {
                        "LIMIT": {"qualified": False, "reason": "ZERO_FUTURES_POLICY"},
                        "MARKET": {"qualified": False, "reason": "ZERO_FUTURES_POLICY"},
                    },
                    "BFO:FUT": {
                        "LIMIT": {"qualified": False, "reason": "ZERO_FUTURES_POLICY"},
                        "MARKET": {"qualified": False, "reason": "ZERO_FUTURES_POLICY"},
                    },
                },
            },
            "FLATTRADE": {
                "role": "HOT_STANDBY",
                "venues": {
                    "NSE:EQ": {
                        "LIMIT": {"qualified": True},
                        "MARKET": {"qualified": True},
                        "SL_LIMIT": {"qualified": True},
                    },
                    "NFO:OPT": {
                        "LIMIT": {"qualified": True},
                        "SL_LIMIT": {"qualified": True},
                        "MARKET": {"qualified": True},
                    },
                    "BFO:OPT": {"LIMIT": {"qualified": True}, "SL_LIMIT": {"qualified": True}},
                    "GTT": {"qualified": False, "reason": "PROVIDER_GTT_UNSUPPORTED"},
                },
            },
            "MSTOCK": {
                "role": "DATA_ONLY",
                "venues": {},
                "reason": "MARKET_DATA_AND_TBT_ONLY_NOT_EXECUTION_QUALIFIED",
            },
        },
    }


def is_broker_route_qualified(
    *,
    broker: str,
    exchange: str,
    segment: str,
    order_type: str,
    is_gtt: bool = False,
    as_of: Optional[date] = None,
) -> dict[str, Any]:
    """Validate whether a specific broker + venue + order-type route is qualified as-of date."""
    ref_date = as_of or datetime.now(IST).date()
    matrix = get_broker_venue_qualification_matrix(as_of=ref_date)
    brk_u = str(broker or "").strip().upper()
    exch_u = str(exchange or "").strip().upper()
    seg_u = str(segment or "").strip().upper()
    ord_u = str(order_type or "LIMIT").strip().upper()

    norm_seg = (
        "OPT"
        if seg_u in ("OPT", "OPTIONS", "FNO_INDEX", "FNO_STOCK")
        else (
            "FUT"
            if seg_u in ("FUT", "FUTURES")
            else (
                "EQ" if seg_u in ("EQ", "EQUITY", "EQUITY_INTRADAY", "EQUITY_DELIVERY") else seg_u
            )
        )
    )
    matrix_exch = (
        "NFO"
        if exch_u == "NSE" and norm_seg in ("OPT", "FUT")
        else ("BFO" if exch_u == "BSE" and norm_seg in ("OPT", "FUT") else exch_u)
    )
    venue_key = f"{matrix_exch}:{norm_seg}"
    key = (ord_u if ord_u.startswith("GTT_") else f"GTT_{ord_u}") if is_gtt else ord_u

    brk_entry = matrix["brokers"].get(brk_u)
    if brk_entry is None:
        return {
            "qualified": False,
            "reason": f"UNKNOWN_BROKER:{brk_u}",
            "venue": venue_key,
            "order_type": key,
        }
    if brk_entry.get("role") == "DATA_ONLY":
        return {
            "qualified": False,
            "reason": brk_entry.get("reason", "DATA_ONLY"),
            "venue": venue_key,
            "order_type": key,
        }

    venues = brk_entry.get("venues") or {}
    if (
        is_gtt
        and "GTT" in venues
        and isinstance(venues["GTT"], dict)
        and not venues["GTT"].get("qualified", False)
    ):
        return {
            "qualified": False,
            "reason": venues["GTT"].get("reason", "GTT_UNSUPPORTED"),
            "venue": venue_key,
            "order_type": key,
        }

    venue_spec = venues.get(venue_key)
    if not isinstance(venue_spec, dict):
        return {
            "qualified": False,
            "reason": f"UNQUALIFIED_VENUE:{brk_u}:{venue_key}",
            "venue": venue_key,
            "order_type": key,
        }

    ord_spec = venue_spec.get(key)
    if not isinstance(ord_spec, dict):
        return {
            "qualified": False,
            "reason": f"UNQUALIFIED_ORDER_TYPE:{brk_u}:{venue_key}:{key}",
            "venue": venue_key,
            "order_type": key,
        }

    return {
        "qualified": bool(ord_spec.get("qualified", False)),
        "reason": ord_spec.get("reason")
        or ("QUALIFIED" if ord_spec.get("qualified") else "BLOCKED"),
        "effective_date": ord_spec.get("effective_date"),
        "venue": venue_key,
        "order_type": key,
        "as_of_date": ref_date.isoformat(),
    }


def get_deployment_qualification_snapshot(
    as_of: Optional[date] = None,
) -> dict[str, Any]:
    """Return full P4 deployment readiness snapshot (runtime git revision + policy + matrix)."""
    code_prov: dict[str, Any] = {}
    try:
        from engine.code_provenance import get_code_provenance

        code_prov = get_code_provenance().to_dict()
    except Exception:
        code_prov = {"status": "UNAVAILABLE"}

    policy_ver = DEPLOYMENT_POLICY_VERSION
    try:
        from engine.signal_policy import CURRENT_SIGNAL_POLICY_VERSION

        policy_ver = CURRENT_SIGNAL_POLICY_VERSION
    except Exception as exc:
        logger.debug("[DeploymentQualification] Signal policy version lookup failed: %s", exc)

    mode_str = "OBSERVE"
    try:
        from engine.modes import get_trading_mode

        mode_str = get_trading_mode().mode.name
    except Exception as exc:
        logger.debug("[DeploymentQualification] Active trading mode lookup failed: %s", exc)

    return {
        "runtime_revision": {
            "git_commit": code_prov.get("git_commit", "UNKNOWN"),
            "git_branch": code_prov.get("git_branch", "UNKNOWN"),
            "git_dirty": code_prov.get("git_dirty"),
            "boot_timestamp": code_prov.get("boot_timestamp"),
            "is_stale_in_memory": code_prov.get("is_stale_in_memory"),
            "code_status": code_prov.get("status", "UNKNOWN"),
            "signal_policy_version": policy_ver,
            "deployment_policy_version": DEPLOYMENT_POLICY_VERSION,
        },
        "active_mode": mode_str,
        "discovery_profile": os.environ.get("SESSION_FOCUS_MODE", "FNO_ONLY"),
        "qualification_matrix": get_broker_venue_qualification_matrix(as_of=as_of),
    }
