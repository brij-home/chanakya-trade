"""
engine/storage/commands_queue.py
────────────────────────────────
Durable SQLite WAL control-plane -> compute-plane command queue.
Replaces the lossy wipe-before-execute ``compute_commands.json`` queue so a
mid-batch crash never drops ``alert_invalidate``, ``alert_disqualify``,
``tbt_evict``, ``fyers_recalibrate``, or ``alert_rescrutiny`` commands.

Semantics: PENDING -> CLAIMED -> DONE | RETRY (bounded) -> DLQ.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from engine.db_pool import get_sqlite_pool
from storage.consolidated_topology import resolve_store_path

logger = logging.getLogger("engine.storage.commands_queue")

_DB_NAME = "chanakya_ledger.db"
_MAX_ATTEMPTS = 3


def _get_pool():
    return get_sqlite_pool(resolve_store_path("alerts", _DB_NAME))


def ensure_commands_table() -> None:
    with _get_pool().transaction() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS compute_commands (
                command_id TEXT PRIMARY KEY,
                command_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                last_error TEXT,
                lease_expires_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_compute_cmd_status ON compute_commands(status, created_at)"
        )


def enqueue_command(
    command_type: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    max_attempts: int = _MAX_ATTEMPTS,
) -> str:
    """Persist a new compute command atomically in SQLite WAL."""
    ensure_commands_table()
    cmd_id = f"cmd-{uuid.uuid4().hex[:16]}"
    now_iso = datetime.now(timezone.utc).isoformat()
    body = json.dumps(payload or {}, sort_keys=True, default=str)
    with _get_pool().transaction() as conn:
        conn.execute(
            """
            INSERT INTO compute_commands (
                command_id, command_type, payload_json, status, attempts, max_attempts, created_at, updated_at
            ) VALUES (?, ?, ?, 'PENDING', 0, ?, ?, ?)
            """,
            (cmd_id, str(command_type).strip(), body, max(1, int(max_attempts)), now_iso, now_iso),
        )
    return cmd_id


def claim_pending_commands(limit: int = 32, lease_seconds: float = 30.0) -> list[dict[str, Any]]:
    """Atomically claim PENDING/RETRY commands (and reclaim expired CLAIMED leases)."""
    ensure_commands_table()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    lease_iso = (now_dt + timedelta(seconds=max(5.0, float(lease_seconds)))).isoformat()
    claimed: list[dict[str, Any]] = []
    with _get_pool().transaction() as conn:
        rows = conn.execute(
            """
            SELECT command_id, command_type, payload_json, attempts, max_attempts
            FROM compute_commands
            WHERE (status IN ('PENDING', 'RETRY'))
               OR (status = 'CLAIMED' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?)
            ORDER BY created_at ASC
            LIMIT ?
            """,
            (now_iso, max(1, int(limit))),
        ).fetchall()
        for r in rows:
            cid = str(r["command_id"])
            attempts = int(r["attempts"] or 0) + 1
            conn.execute(
                """
                UPDATE compute_commands
                SET status = 'CLAIMED', attempts = ?, lease_expires_at = ?, updated_at = ?
                WHERE command_id = ?
                """,
                (attempts, lease_iso, now_iso, cid),
            )
            try:
                parsed = json.loads(r["payload_json"])
            except (json.JSONDecodeError, TypeError):
                parsed = {}
            claimed.append(
                {
                    "command_id": cid,
                    "command_type": str(r["command_type"]),
                    "payload": parsed if isinstance(parsed, dict) else {},
                    "attempts": attempts,
                    "max_attempts": int(r["max_attempts"] or _MAX_ATTEMPTS),
                }
            )
    return claimed


def ack_command(command_id: str) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_pool().transaction() as conn:
        conn.execute(
            "UPDATE compute_commands SET status = 'DONE', lease_expires_at = NULL, updated_at = ? WHERE command_id = ?",
            (now_iso, command_id),
        )


def fail_command(command_id: str, error: str, *, attempts: int, max_attempts: int) -> None:
    next_status = "DLQ" if attempts >= max_attempts else "RETRY"
    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_pool().transaction() as conn:
        conn.execute(
            """
            UPDATE compute_commands
            SET status = ?, last_error = ?, lease_expires_at = NULL, updated_at = ?
            WHERE command_id = ?
            """,
            (next_status, str(error)[:500], now_iso, command_id),
        )


def drain_commands(
    handler: Callable[[str, dict[str, Any]], None],
    *,
    limit: int = 32,
) -> dict[str, int]:
    """Claim and execute commands with at-least-once durability & DLQ escalation."""
    stats = {"claimed": 0, "done": 0, "retried": 0, "dlq": 0}
    items = claim_pending_commands(limit=limit)
    stats["claimed"] = len(items)
    for item in items:
        cid = item["command_id"]
        try:
            handler(item["command_type"], item["payload"])
            ack_command(cid)
            stats["done"] += 1
        except Exception as exc:
            logger.warning(
                "[commands_queue] Command %s (%s) failed (attempt %d/%d): %s",
                cid,
                item["command_type"],
                item["attempts"],
                item["max_attempts"],
                exc,
            )
            fail_command(
                cid,
                str(exc),
                attempts=item["attempts"],
                max_attempts=item["max_attempts"],
            )
            if item["attempts"] >= item["max_attempts"]:
                stats["dlq"] += 1
            else:
                stats["retried"] += 1
    return stats
