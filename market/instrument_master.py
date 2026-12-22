"""Dated, provider-verified contract metadata for executable derivatives."""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Any, Generator, Optional

from engine.db_pool import SQLiteConnectionPool
from config.paths import app_data_path

# Option symbols conventionally end in a numeric strike followed by CE/PE.
# Requiring the strike avoids misclassifying cash equities such as RELIANCE.
_DERIVATIVE_PATTERN = re.compile(r"\d(?:CE|PE)$", re.IGNORECASE)

_POOL: Optional[SQLiteConnectionPool] = None
_POOL_LOCK = threading.Lock()
_INIT_LOCK = threading.Lock()
_DB_INITIALIZED_PATH: Optional[str] = None


def is_derivative_query(symbol: str) -> bool:
    normalized = (symbol or "").upper()
    return normalized.startswith(("NFO:", "BFO:")) or bool(_DERIVATIVE_PATTERN.search(normalized))


def _db_path() -> Path:
    path = app_data_path("instrument_master.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _get_pool() -> SQLiteConnectionPool:
    global _POOL
    from engine.db_pool import close_sqlite_pool, get_sqlite_pool

    db_p = _db_path()
    raw_path = os.path.abspath(os.fspath(db_p))
    with _POOL_LOCK:
        if _POOL is not None and not _POOL._closed and _POOL.db_path == raw_path:
            return _POOL
        path = Path(raw_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        current_path = str(path.resolve())
        if _POOL is not None and _POOL.db_path != current_path and not _POOL._closed:
            close_sqlite_pool(_POOL.db_path)
        _POOL = get_sqlite_pool(current_path, max_conns=16)
        return _POOL


@contextmanager
def _get_db() -> Generator[sqlite3.Connection, None, None]:
    with _get_pool().acquire() as conn:
        yield conn


def close_db() -> None:
    """Close all pooled connections for instrument master."""
    global _POOL, _DB_INITIALIZED_PATH
    from engine.db_pool import close_sqlite_pool

    with _INIT_LOCK:
        _DB_INITIALIZED_PATH = None
    with _POOL_LOCK:
        if _POOL is not None:
            close_sqlite_pool(_POOL.db_path)
            _POOL = None


def _init_db() -> None:
    global _DB_INITIALIZED_PATH
    if (
        _DB_INITIALIZED_PATH is not None
        and getattr(_db_path, "__module__", "") == __name__
        and str(app_data_path("instrument_master.db")) == _DB_INITIALIZED_PATH
    ):
        return
    db_key = str(_db_path())
    if _DB_INITIALIZED_PATH == db_key:
        return
    with _INIT_LOCK:
        if _DB_INITIALIZED_PATH == db_key:
            return
        with _get_db() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS verified_contracts (
                    lookup_symbol TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    provider_symbol TEXT NOT NULL,
                    provider_token TEXT NOT NULL,
                    exchange TEXT NOT NULL,
                    segment TEXT NOT NULL,
                    lot_size INTEGER NOT NULL,
                    tick_size REAL NOT NULL,
                    expiry_date TEXT,
                    verified_at TEXT NOT NULL,
                    PRIMARY KEY (lookup_symbol, provider)
                )
                """
            )
            vc_cols = conn.execute("PRAGMA table_info(verified_contracts)").fetchall()
            provider_pk = next((int(r[5] or 0) for r in vc_cols if r[1] == "provider"), 0)
            if vc_cols and provider_pk == 0:
                conn.execute(
                    """
                    CREATE TABLE verified_contracts_migrated (
                        lookup_symbol TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        provider_symbol TEXT NOT NULL,
                        provider_token TEXT NOT NULL,
                        exchange TEXT NOT NULL,
                        segment TEXT NOT NULL,
                        lot_size INTEGER NOT NULL,
                        tick_size REAL NOT NULL,
                        expiry_date TEXT,
                        verified_at TEXT NOT NULL,
                        PRIMARY KEY (lookup_symbol, provider)
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO verified_contracts_migrated (
                        lookup_symbol, provider, provider_symbol, provider_token,
                        exchange, segment, lot_size, tick_size, expiry_date, verified_at
                    )
                    SELECT lookup_symbol, provider, provider_symbol, provider_token,
                           exchange, segment, lot_size, tick_size, expiry_date, verified_at
                    FROM verified_contracts
                    """
                )
                conn.execute("DROP TABLE verified_contracts")
                conn.execute("ALTER TABLE verified_contracts_migrated RENAME TO verified_contracts")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_verified_lookup_provider "
                "ON verified_contracts(lookup_symbol, provider)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS master_contracts (
                    master TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    under_sym TEXT NOT NULL,
                    opt_type TEXT NOT NULL,
                    strike_price REAL NOT NULL,
                    expiry_epoch INTEGER NOT NULL,
                    lot_size INTEGER NOT NULL,
                    tick_size REAL NOT NULL,
                    fy_token TEXT NOT NULL,
                    ex_sym_name TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    trade_status INTEGER,
                    qty_freeze INTEGER,
                    PRIMARY KEY (master, symbol)
                )
                """
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(master_contracts)").fetchall()}
            if "trade_status" not in cols:
                conn.execute("ALTER TABLE master_contracts ADD COLUMN trade_status INTEGER")
            if "qty_freeze" not in cols:
                conn.execute("ALTER TABLE master_contracts ADD COLUMN qty_freeze INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_master_under_exp "
                "ON master_contracts(master, under_sym, expiry_epoch, opt_type)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_master_token ON master_contracts(fy_token)"
            )
            conn.commit()
        _DB_INITIALIZED_PATH = db_key


def upsert_verified_contract(
    *,
    lookup_symbol: str,
    provider: str,
    provider_symbol: str,
    provider_token: str,
    exchange: str,
    segment: str,
    lot_size: int,
    tick_size: float,
    expiry_date: Optional[str] = None,
) -> None:
    """Store actual contract terms obtained from a broker instrument response."""
    if not lookup_symbol or not provider_token or lot_size <= 0 or tick_size <= 0:
        raise ValueError(
            "Verified contract requires symbol, token, positive lot size and tick size"
        )
    _init_db()
    with _get_db() as conn:
        conn.execute(
            """
            INSERT INTO verified_contracts(
                lookup_symbol, provider, provider_symbol, provider_token, exchange,
                segment, lot_size, tick_size, expiry_date, verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(lookup_symbol, provider) DO UPDATE SET
                provider_symbol=excluded.provider_symbol,
                provider_token=excluded.provider_token, exchange=excluded.exchange,
                segment=excluded.segment, lot_size=excluded.lot_size,
                tick_size=excluded.tick_size, expiry_date=excluded.expiry_date,
                verified_at=excluded.verified_at
            """,
            (
                lookup_symbol.upper(),
                provider.lower(),
                provider_symbol,
                provider_token,
                exchange.upper(),
                segment.upper(),
                int(lot_size),
                float(tick_size),
                expiry_date,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()


def get_verified_contract(
    symbol: str, *, provider: Optional[str] = None
) -> Optional[dict[str, Any]]:
    """Return recently persisted contract metadata scoped by provider; never synthesize an F&O lot."""
    _init_db()
    sym_u = (symbol or "").upper()
    with _get_db() as conn:
        conn.row_factory = sqlite3.Row
        if provider:
            row = conn.execute(
                "SELECT * FROM verified_contracts WHERE lookup_symbol = ? AND provider = ? LIMIT 1",
                (sym_u, str(provider).strip().lower()),
            ).fetchone()
        else:
            preferred = ""
            try:
                from brokers.session import get_execution_broker_key

                preferred = str(get_execution_broker_key() or "").strip().lower()
            except Exception:
                preferred = ""
            if preferred:
                row = conn.execute(
                    """
                    SELECT * FROM verified_contracts
                    WHERE lookup_symbol = ?
                    ORDER BY CASE WHEN provider = ? THEN 0 ELSE 1 END, verified_at DESC
                    LIMIT 1
                    """,
                    (sym_u, preferred),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM verified_contracts WHERE lookup_symbol = ? ORDER BY verified_at DESC LIMIT 1",
                    (sym_u,),
                ).fetchone()
    return dict(row) if row else None


def upsert_master_contracts(master_name: str, records: dict[str, Any]) -> int:
    """Index downloaded exchange symbol master dicts into SQLite for O(1) queries."""
    if not master_name or not isinstance(records, dict) or not records:
        return 0
    _init_db()
    m_key = str(master_name).upper().strip()
    now_iso = datetime.now(timezone.utc).isoformat()
    rows: list[tuple[Any, ...]] = []
    for sym, rec in records.items():
        if not isinstance(rec, dict):
            continue
        sym_t = str(rec.get("symTicker") or sym or "").strip()
        if not sym_t:
            continue
        under = str(rec.get("underSym") or rec.get("exSymbol") or "").upper().strip()
        opt_t = str(rec.get("optType") or "").upper().strip()
        try:
            stk = float(rec.get("strikePrice", -1.0) or -1.0)
        except (TypeError, ValueError):
            stk = -1.0
        try:
            exp_ep = int(rec.get("expiryDate") or 0)
        except (TypeError, ValueError):
            exp_ep = 0
        try:
            lot_sz = max(1, int(rec.get("minLotSize", 1) or 1))
        except (TypeError, ValueError):
            lot_sz = 1
        try:
            tick_sz = float(rec.get("tickSize", 0.05) or 0.05)
        except (TypeError, ValueError):
            tick_sz = 0.05
        tok = str(rec.get("fyToken") or "")
        ex_name = str(rec.get("exSymName") or rec.get("symDetails") or "")
        t_status = 1 if rec.get("tradeStatus") in (1, "1") else 0
        try:
            q_frz_f = float(rec.get("qtyFreeze"))
            q_frz: Optional[int] = int(q_frz_f) if q_frz_f.is_integer() and q_frz_f > 0 else 0
        except (TypeError, ValueError):
            q_frz = 0
        rows.append(
            (
                m_key,
                sym_t,
                under,
                opt_t,
                stk,
                exp_ep,
                lot_sz,
                tick_sz,
                tok,
                ex_name,
                now_iso,
                t_status,
                q_frz,
            )
        )
    if not rows:
        return 0
    with _get_pool().transaction() as conn:
        conn.execute("DELETE FROM master_contracts WHERE master = ?", (m_key,))
        conn.executemany(
            """
            INSERT INTO master_contracts(
                master, symbol, under_sym, opt_type, strike_price,
                expiry_epoch, lot_size, tick_size, fy_token, ex_sym_name, updated_at, trade_status, qty_freeze
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(master, symbol) DO UPDATE SET
                under_sym = excluded.under_sym,
                opt_type = excluded.opt_type,
                strike_price = excluded.strike_price,
                expiry_epoch = excluded.expiry_epoch,
                lot_size = excluded.lot_size,
                tick_size = excluded.tick_size,
                fy_token = excluded.fy_token,
                ex_sym_name = excluded.ex_sym_name,
                updated_at = excluded.updated_at,
                trade_status = excluded.trade_status,
                qty_freeze = excluded.qty_freeze
            """,
            rows,
        )
    return len(rows)


def query_master_contracts(
    master_name: str,
    *,
    underlying: Optional[str] = None,
    opt_type: Optional[str] = None,
    min_expiry_epoch: Optional[int] = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Query indexed SQLite master_contracts in sub-millisecond latency without JSON scans."""
    _init_db()
    clauses = ["master = ?"]
    params: list[Any] = [str(master_name).upper().strip()]
    if underlying:
        clauses.append("under_sym = ?")
        params.append(str(underlying).upper().strip())
    if opt_type:
        clauses.append("opt_type = ?")
        params.append(str(opt_type).upper().strip())
    if min_expiry_epoch is not None:
        clauses.append("expiry_epoch >= ?")
        params.append(int(min_expiry_epoch))
    sql = (
        "SELECT master, symbol, under_sym, opt_type, strike_price, expiry_epoch, "
        "lot_size, tick_size, fy_token, ex_sym_name "
        f"FROM master_contracts WHERE {' AND '.join(clauses)} "
        "ORDER BY expiry_epoch ASC, strike_price ASC LIMIT ?"
    )
    params.append(max(1, int(limit)))
    with _get_db() as conn:
        conn.row_factory = sqlite3.Row
        fetched = conn.execute(sql, params).fetchall()
    return [dict(r) for r in fetched]


def _row_to_master_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a SQLite master_contracts row into a SymbolMaster-compatible dict."""
    rec: dict[str, Any] = {
        "symTicker": row["symbol"],
        "underSym": row["under_sym"],
        "exSymbol": row["under_sym"],
        "optType": row["opt_type"],
        "strikePrice": float(row["strike_price"]),
        "expiryDate": int(row["expiry_epoch"]),
        "minLotSize": int(row["lot_size"]),
        "tickSize": float(row["tick_size"]),
        "fyToken": row["fy_token"],
        "exSymName": row["ex_sym_name"],
        "_from_sqlite_index": True,
    }
    if row["trade_status"] is not None:
        rec["tradeStatus"] = int(row["trade_status"])
    if row["qty_freeze"] is not None:
        rec["qtyFreeze"] = int(row["qty_freeze"])
    return rec


def get_master_records_for_underlying(
    master_name: str,
    underlying: str,
    *,
    fresh_date_prefix: Optional[str] = None,
    require_trade_status: bool = False,
    limit: int = 12000,
) -> Optional[dict[str, dict[str, Any]]]:
    """Return master-dict-compatible rows from SQLite for one underlying without loading 87MB JSON."""
    if not master_name or not underlying:
        return None
    _init_db()
    m_key = str(master_name).upper().strip()
    u_key = str(underlying).upper().strip()
    sql = (
        "SELECT symbol, under_sym, opt_type, strike_price, expiry_epoch, "
        "lot_size, tick_size, fy_token, ex_sym_name, updated_at, trade_status, qty_freeze "
        "FROM master_contracts WHERE master = ? AND under_sym = ? "
    )
    params: list[Any] = [m_key, u_key]
    if fresh_date_prefix:
        sql += "AND updated_at LIKE ? "
        params.append(f"{fresh_date_prefix}%")
    sql += "ORDER BY expiry_epoch ASC, strike_price ASC LIMIT ?"
    params.append(max(1, int(limit)))
    with _get_db() as conn:
        conn.row_factory = sqlite3.Row
        fetched = conn.execute(sql, params).fetchall()
    if not fetched:
        return None
    out: dict[str, dict[str, Any]] = {}
    for row in fetched:
        sym = str(row["symbol"] or "")
        if not sym:
            continue
        if require_trade_status and row["trade_status"] is None:
            return None
        out[sym] = _row_to_master_dict(row)
    return out or None


def has_fresh_master(
    master_name: str,
    *,
    fresh_date_prefix: Optional[str] = None,
    require_qty_freeze: bool = False,
) -> bool:
    """Return True when SQLite master_contracts already holds rows for master (optionally from today)."""
    if not master_name:
        return False
    _init_db()
    m_key = str(master_name).upper().strip()
    sql = "SELECT 1 FROM master_contracts WHERE master = ? "
    params: list[Any] = [m_key]
    if fresh_date_prefix:
        sql += "AND updated_at LIKE ? "
        params.append(f"{fresh_date_prefix}%")
    if require_qty_freeze:
        sql += "AND qty_freeze IS NOT NULL "
    sql += "LIMIT 1"
    with _get_db() as conn:
        row = conn.execute(sql, params).fetchone()
    return row is not None


def get_master_contract_by_symbol(
    master_name: str,
    symbol_candidates: list[str] | tuple[str, ...],
    *,
    fresh_date_prefix: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Fast primary-key SQLite contract lookup avoiding loading 87+ MB JSON masters."""
    cands = [str(c).strip() for c in symbol_candidates if c]
    if not master_name or not cands:
        return None
    _init_db()
    m_key = str(master_name).upper().strip()
    placeholders = ",".join("?" for _ in cands)
    sql = (
        "SELECT symbol, under_sym, opt_type, strike_price, expiry_epoch, "
        "lot_size, tick_size, fy_token, ex_sym_name, updated_at, trade_status, qty_freeze "
        f"FROM master_contracts WHERE master = ? AND symbol IN ({placeholders}) "
        "LIMIT 1"
    )
    with _get_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(sql, [m_key, *cands]).fetchone()
    if not row:
        return None
    if fresh_date_prefix and not str(row["updated_at"] or "").startswith(fresh_date_prefix):
        return None
    return _row_to_master_dict(row)


def get_master_expiries_and_epochs(
    master_name: str,
    underlying: str,
    *,
    min_expiry_epoch: int = 0,
    fresh_date_prefix: Optional[str] = None,
) -> tuple[list[str], dict[str, str]]:
    """Return sorted ISO expiry dates and epoch map from indexed SQLite master_contracts in <1 ms."""
    if not master_name or not underlying:
        return [], {}
    _init_db()
    m_key = str(master_name).upper().strip()
    u_key = str(underlying).upper().strip()
    sql = (
        "SELECT DISTINCT expiry_epoch FROM master_contracts "
        "WHERE master = ? AND under_sym = ? AND expiry_epoch >= ? "
    )
    params: list[Any] = [m_key, u_key, int(min_expiry_epoch)]
    if fresh_date_prefix:
        sql += "AND updated_at LIKE ? "
        params.append(f"{fresh_date_prefix}%")
    sql += "ORDER BY expiry_epoch ASC"
    with _get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
    if not rows:
        return [], {}
    dates: list[str] = []
    epoch_map: dict[str, str] = {}
    for (ep,) in rows:
        try:
            ep_int = int(ep)
            iso = datetime.fromtimestamp(ep_int, timezone.utc).date().isoformat()
            if iso not in epoch_map:
                epoch_map[iso] = str(ep_int)
                dates.append(iso)
        except (TypeError, ValueError, OSError):
            continue
    return sorted(set(dates)), epoch_map


def get_master_strikes_for_underlying(
    master_name: str,
    underlying: str,
    *,
    fresh_date_prefix: Optional[str] = None,
) -> set[float]:
    """Return distinct positive option strike prices for an underlying directly from SQLite."""
    if not master_name or not underlying:
        return set()
    _init_db()
    m_key = str(master_name).upper().strip()
    u_key = str(underlying).upper().strip()
    sql = (
        "SELECT DISTINCT strike_price FROM master_contracts "
        "WHERE master = ? AND under_sym = ? AND strike_price > 0 "
    )
    params: list[Any] = [m_key, u_key]
    if fresh_date_prefix:
        sql += "AND updated_at LIKE ? "
        params.append(f"{fresh_date_prefix}%")
    with _get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
    out: set[float] = set()
    for (stk,) in rows:
        try:
            val = float(stk)
            if val > 0:
                out.add(val)
        except (TypeError, ValueError):
            continue
    return out


def get_master_lot_sizes_batch(
    master_name: str,
    symbols: list[str] | tuple[str, ...],
    *,
    fresh_date_prefix: Optional[str] = None,
) -> dict[str, int]:
    """Batch-resolve authoritative lot sizes from SQLite in a single query."""
    clean_syms = list(dict.fromkeys(str(s).strip() for s in symbols if s and str(s).strip()))
    if not master_name or not clean_syms:
        return {}
    _init_db()
    m_key = str(master_name).upper().strip()
    out: dict[str, int] = {}
    with _get_db() as conn:
        for i in range(0, len(clean_syms), 400):
            chunk = clean_syms[i : i + 400]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                f"SELECT symbol, lot_size, updated_at FROM master_contracts "
                f"WHERE master = ? AND symbol IN ({placeholders})"
            )
            for sym, lot_sz, upd_at in conn.execute(sql, [m_key, *chunk]).fetchall():
                if fresh_date_prefix and not str(upd_at or "").startswith(fresh_date_prefix):
                    continue
                if lot_sz and int(lot_sz) > 0:
                    out[str(sym)] = int(lot_sz)
    return out
