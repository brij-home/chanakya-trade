"""
engine/stage1_live_guard.py
───────────────────────────
Phase E Stage-1 Minimum-Lot Live Rollout Guard & 10-Session Consecutive Graduation Tracker.

Enforces owner-gated rollout discipline even after `LIVE_EXECUTION_QUALIFIED=1`:
  * Caps derivative entries strictly to `STAGE1_LIVE_MAX_LOTS` (default `1` minimum lot)
    and optional single approved sleeve (`STAGE1_ALLOWED_SLEEVE`) until `10` consecutive
    clean `16:00 IST` contract-note vs `execution_tco_logs` sessions are persisted.
  * Never blocks closing exits, hedges, or protective stop-loss unwinds (`is_closing_or_sl`).
  * Preserves strict `ZERO_FUTURES_POLICY=ON` unless explicitly relaxed by owner policy.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Optional

from engine.db_pool import get_sqlite_pool

logger = logging.getLogger("engine.stage1_live_guard")

STAGE1_REQUIRED_CLEAN_SESSIONS = 10
_STAGE1_INIT_LOCK = threading.Lock()
_STAGE1_INIT_PATHS: set[str] = set()


def _stage1_db_path() -> Path:
    from storage.consolidated_topology import resolve_store_path

    return resolve_store_path("alerts", "stage1_rollout.db")


@contextmanager
def _stage1_tx() -> Generator[Any, None, None]:
    db_path = _init_stage1_db()
    with get_sqlite_pool(db_path, max_conns=4, timeout=15.0).transaction() as conn:
        yield conn


def _init_stage1_db() -> Path:
    db_path = _stage1_db_path()
    resolved = str(db_path.resolve())
    if resolved in _STAGE1_INIT_PATHS:
        return db_path
    with _STAGE1_INIT_LOCK:
        if resolved in _STAGE1_INIT_PATHS:
            return db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with get_sqlite_pool(db_path, max_conns=4, timeout=15.0).transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stage1_live_sessions (
                    session_date TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL DEFAULT '',
                    sleeve_id TEXT NOT NULL DEFAULT '',
                    max_lots_used INTEGER NOT NULL DEFAULT 1,
                    slippage_diff_bps REAL NOT NULL DEFAULT 0.0,
                    charges_diff_inr REAL NOT NULL DEFAULT 0.0,
                    contract_note_trades INTEGER NOT NULL DEFAULT 0,
                    tco_logged_trades INTEGER NOT NULL DEFAULT 0,
                    is_clean INTEGER NOT NULL DEFAULT 0,
                    verdict TEXT NOT NULL DEFAULT 'PENDING',
                    recorded_at TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_stage1_acct_date ON stage1_live_sessions(account_id, session_date)"
            )
        _STAGE1_INIT_PATHS.add(resolved)
    return db_path


def record_stage1_live_session(
    *,
    session_date: str,
    account_id: str = "",
    sleeve_id: str = "",
    max_lots_used: int = 1,
    slippage_diff_bps: float = 0.0,
    charges_diff_inr: float = 0.0,
    contract_note_trades: int = 0,
    tco_logged_trades: int = 0,
    is_clean: bool = False,
    verdict: str = "CLEAN",
    details: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Persist daily Stage-1 live EOD contract-note reconciliation verdict idempotently by session_date."""
    db_path = _init_stage1_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    sess_str = str(session_date).strip()[:10]
    det_json = json.dumps(details or {}, sort_keys=True, default=str)
    with get_sqlite_pool(db_path, max_conns=4, timeout=15.0).transaction() as conn:
        conn.execute(
            """
            INSERT INTO stage1_live_sessions (
                session_date, account_id, sleeve_id, max_lots_used, slippage_diff_bps,
                charges_diff_inr, contract_note_trades, tco_logged_trades, is_clean,
                verdict, recorded_at, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_date) DO UPDATE SET
                account_id = excluded.account_id,
                sleeve_id = excluded.sleeve_id,
                max_lots_used = excluded.max_lots_used,
                slippage_diff_bps = excluded.slippage_diff_bps,
                charges_diff_inr = excluded.charges_diff_inr,
                contract_note_trades = excluded.contract_note_trades,
                tco_logged_trades = excluded.tco_logged_trades,
                is_clean = excluded.is_clean,
                verdict = excluded.verdict,
                recorded_at = excluded.recorded_at,
                details_json = excluded.details_json
            """,
            (
                sess_str,
                str(account_id or "").strip(),
                str(sleeve_id or "").strip().upper(),
                int(max_lots_used),
                float(slippage_diff_bps),
                float(charges_diff_inr),
                int(contract_note_trades),
                int(tco_logged_trades),
                1 if is_clean else 0,
                str(verdict or "PENDING").upper().strip(),
                now_iso,
                det_json,
            ),
        )
    return get_stage1_rollout_status(account_id=account_id)


def get_stage1_rollout_status(*, account_id: Optional[str] = None) -> dict[str, Any]:
    """Return consecutive clean Stage-1 live sessions count and active lot/sleeve limits."""
    db_path = _init_stage1_db()
    with get_sqlite_pool(db_path, max_conns=4, timeout=15.0).acquire() as conn:
        if account_id and account_id.strip():
            rows = conn.execute(
                "SELECT * FROM stage1_live_sessions WHERE account_id = ? ORDER BY session_date DESC LIMIT 30",
                (account_id.strip(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM stage1_live_sessions ORDER BY session_date DESC LIMIT 30"
            ).fetchall()

    records = [dict(r) for r in rows]
    consecutive_clean = 0
    for rec in records:
        if int(rec.get("is_clean") or 0) == 1 and int(rec.get("contract_note_trades") or 0) > 0:
            consecutive_clean += 1
        else:
            break

    graduated = consecutive_clean >= STAGE1_REQUIRED_CLEAN_SESSIONS
    configured_max_lots = max(1, int(os.environ.get("STAGE1_LIVE_MAX_LOTS", "1") or 1))
    allowed_sleeve = os.environ.get("STAGE1_ALLOWED_SLEEVE", "").strip().upper() or None
    live_qualified = os.environ.get("LIVE_EXECUTION_QUALIFIED", "").strip() == "1"
    zero_futures = os.environ.get("ZERO_FUTURES_POLICY", "ON").strip().upper() != "OFF"

    return {
        "consecutive_clean_sessions": consecutive_clean,
        "required_clean_sessions": STAGE1_REQUIRED_CLEAN_SESSIONS,
        "stage1_graduated": graduated,
        "max_allowed_lots": None if graduated else configured_max_lots,
        "allowed_sleeve": None if graduated else allowed_sleeve,
        "live_execution_qualified": live_qualified,
        "zero_futures_policy_active": zero_futures,
        "recent_sessions": records[:10],
    }


@dataclass(frozen=True)
class Stage1GateDecision:
    allowed: bool
    reason: str
    consecutive_clean_sessions: int
    max_lots_ceiling: Optional[int]
    requested_lots: int


def is_stage1_policy_enforced() -> bool:
    """Return True when Stage-1 rollout caps should be enforced on live derivative entries."""
    raw = os.environ.get("STAGE1_LIVE_POLICY", "ON").strip().upper()
    return raw not in ("0", "FALSE", "OFF", "NO")


def evaluate_stage1_order_limit(
    *,
    symbol: str,
    quantity: int,
    lot_size: int,
    segment: str,
    side: str,
    held_quantity: Optional[int] = None,
    order_type: str = "LIMIT",
    strategy: Optional[str] = None,
    account_id: Optional[str] = None,
) -> Stage1GateDecision:
    """
    Validate live entry against Stage-1 minimum-lot & single-sleeve rollout rules.

    Closing positions, hedges, and stop-loss exits always bypass Stage-1 entry caps.
    """
    status = get_stage1_rollout_status(account_id=account_id)
    consec = int(status["consecutive_clean_sessions"])
    eff_lot = max(1, int(lot_size or 1))
    req_lots = max(1, int(quantity or 0) // eff_lot) if eff_lot > 1 else 1

    if not is_stage1_policy_enforced() or status["stage1_graduated"]:
        return Stage1GateDecision(
            allowed=True,
            reason="Stage-1 cap graduated or disabled",
            consecutive_clean_sessions=consec,
            max_lots_ceiling=None,
            requested_lots=req_lots,
        )

    # Never block position reductions / emergency exits / stop losses
    held_int = int(held_quantity or 0)
    side_u = str(side or "").upper().strip()
    ot_u = str(order_type or "").upper().strip()
    is_exit = (
        (side_u == "SELL" and held_int >= quantity and quantity > 0)
        or (side_u == "BUY" and held_int < 0)
        or ot_u in ("SL", "SL-M", "SL_LIMIT", "SL_MARKET")
    )
    if is_exit:
        return Stage1GateDecision(
            allowed=True,
            reason="Exit/SL order exempt from Stage-1 entry cap",
            consecutive_clean_sessions=consec,
            max_lots_ceiling=status["max_allowed_lots"],
            requested_lots=req_lots,
        )

    seg_u = str(segment or "").upper().strip()
    if seg_u in ("FUT", "FUTURES", "FNO_FUTURES") and status["zero_futures_policy_active"]:
        return Stage1GateDecision(
            allowed=False,
            reason="BLOCKED_ZERO_FUTURES_POLICY: Futures entries blocked during Stage-1 options rollout.",
            consecutive_clean_sessions=consec,
            max_lots_ceiling=status["max_allowed_lots"],
            requested_lots=req_lots,
        )

    allowed_sleeve = status.get("allowed_sleeve")
    if allowed_sleeve and strategy and str(strategy).upper().strip() != allowed_sleeve:
        return Stage1GateDecision(
            allowed=False,
            reason=(
                f"STAGE1_SINGLE_SLEEVE_LOCK: '{strategy}' blocked; only '{allowed_sleeve}' "
                f"permitted until {STAGE1_REQUIRED_CLEAN_SESSIONS} clean live sessions ({consec}/10)."
            ),
            consecutive_clean_sessions=consec,
            max_lots_ceiling=status["max_allowed_lots"],
            requested_lots=req_lots,
        )

    # Enforce 1-minimum-lot cap on derivatives (contracts where lot_size > 1)
    max_lots = status["max_allowed_lots"]
    if eff_lot > 1 and max_lots is not None and req_lots > max_lots:
        return Stage1GateDecision(
            allowed=False,
            reason=(
                f"STAGE1_MAX_LOTS_EXCEEDED: {symbol} requested {req_lots} lot(s) ({quantity} qty) > "
                f"Stage-1 limit {max_lots} lot until {STAGE1_REQUIRED_CLEAN_SESSIONS} clean live "
                f"sessions ({consec}/10)."
            ),
            consecutive_clean_sessions=consec,
            max_lots_ceiling=max_lots,
            requested_lots=req_lots,
        )

    return Stage1GateDecision(
        allowed=True,
        reason="STAGE1_MINIMUM_LOT_OK",
        consecutive_clean_sessions=consec,
        max_lots_ceiling=max_lots,
        requested_lots=req_lots,
    )
