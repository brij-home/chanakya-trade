"""Contract and safety tests for Phase 2 read-only BFF endpoints (/api/market/schedule, /api/orders, broker metadata)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from config.constants import IST
from web.api import app
from web.routers.broker_status_helpers import compute_fyers_token_expiry_meta
from web.services import orders_ledger_service

client = TestClient(app, raise_server_exceptions=False)


def _seed_test_orders_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE orders_ledger (
            order_id TEXT PRIMARY KEY,
            idempotency_key TEXT NOT NULL UNIQUE,
            symbol TEXT NOT NULL,
            exchange TEXT NOT NULL DEFAULT 'NFO',
            segment TEXT NOT NULL DEFAULT 'INDEX_OPTIONS',
            side TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price REAL NOT NULL,
            order_type TEXT NOT NULL,
            product TEXT NOT NULL,
            status TEXT NOT NULL,
            mode TEXT NOT NULL,
            broker_order_id TEXT,
            charges_json TEXT,
            rejection_reason TEXT,
            rejection_code TEXT,
            preview_hash TEXT,
            stop_loss REAL,
            target REAL,
            filled_quantity INTEGER NOT NULL DEFAULT 0,
            average_fill_price REAL,
            protection_status TEXT,
            parent_order_id TEXT,
            account_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    rows = [
        (
            "ORD-1",
            "idem-1",
            "NIFTY26DEC24500CE",
            "NFO",
            "INDEX_OPTIONS",
            "BUY",
            65,
            120.5,
            "LIMIT",
            "NRML",
            "FILLED_PAPER",
            "PAPER",
            "BRK-1",
            json.dumps({"total": 42.15}),
            None,
            None,
            "hash-1",
            95.0,
            180.0,
            65,
            120.25,
            "ACTIVE",
            None,
            "acct-paper",
            "2026-12-21T09:20:00+05:30",
            "2026-12-21T09:20:05+05:30",
        ),
        (
            "ORD-2",
            "idem-2",
            "SENSEX27JAN82000PE",
            "BFO",
            "INDEX_OPTIONS",
            "SELL",
            25,
            310.0,
            "LIMIT",
            "NRML",
            "REJECTED",
            "PAPER",
            None,
            None,
            "=HYPERLINK('evil')",
            "LOCAL_PRETRADE_REJECTED",
            "hash-2",
            None,
            None,
            0,
            None,
            None,
            None,
            "acct-paper",
            "2026-12-21T09:25:00+05:30",
            "2026-12-21T09:25:01+05:30",
        ),
        (
            "ORD-3",
            "idem-3",
            "BANKNIFTY26DEC53000CE",
            "NFO",
            "INDEX_OPTIONS",
            "BUY",
            30,
            245.0,
            "LIMIT",
            "MIS",
            "UNKNOWN_FREEZE",
            "LIVE",
            None,
            None,
            "Timeout awaiting broker ack",
            None,
            "hash-3",
            210.0,
            310.0,
            0,
            None,
            None,
            None,
            "acct-live",
            "2026-12-21T09:30:00+05:30",
            "2026-12-21T09:30:10+05:30",
        ),
    ]
    conn.executemany(
        """
        INSERT INTO orders_ledger VALUES (
            ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
        )
        """,
        rows,
    )
    conn.commit()
    conn.close()


def test_market_schedule_post_dec7_cas_and_mcx_winter():
    res = client.get("/api/market/schedule?as_of=2026-12-21T15:35:00+05:30")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "OK"
    assert data["active_phase"] == "CAS_AUCTION"
    assert data["windows"]["equity_cash_continuous"] == {"open": "09:15", "close": "15:30"}
    assert data["windows"]["fno_stock_cas"]["open"] == "15:30"
    assert data["windows"]["fno_stock_cas"]["close"] == "15:40"
    assert data["windows"]["fno_stock_cas"]["active"] is True
    assert data["windows"]["expiring_index_fno"]["close"] == "15:30"
    assert data["windows"]["expiry_settlement_vwap"]["open"] == "15:00"
    assert data["windows"]["expiry_settlement_vwap"]["close"] == "15:30"
    assert data["windows"]["non_expiring_index_fno"]["close"] == "15:45"
    assert data["windows"]["stock_fno"]["close"] == "15:45"
    assert data["windows"]["mcx"]["close"] == "23:55"
    assert data["cutoffs_ist"]["broker_mis_auto_squareoff"]["fyers"]["derivatives"] == "15:20"
    assert (
        data["cutoffs_ist"]["broker_mis_auto_squareoff"]["internal_bot_buffer"]["derivatives"]
        == "15:15"
    )
    assert data["lot_revisions"]["sensex_current"] == 20
    assert data["lot_revisions"]["sensex_jan2027_plus"] == 25


def test_market_schedule_expiry_vwap_and_summer_mcx():
    # Tuesday 2026-12-22 is NIFTY weekly expiry
    res = client.get("/api/market/schedule?as_of=2026-12-22T15:10:00+05:30")
    assert res.status_code == 200
    data = res.json()
    assert data["expiry_today"]["NIFTY"] is True
    assert data["windows"]["expiry_settlement_vwap"]["active"] is True
    assert data["active_phase"] == "EXPIRY_VWAP"

    res_summer = client.get("/api/market/schedule?as_of=2026-06-15T10:00:00+05:30")
    assert res_summer.status_code == 200
    assert res_summer.json()["windows"]["mcx"]["close"] == "23:30"


def test_orders_ledger_readonly_filters_caps_and_csv_sanitization(tmp_path, monkeypatch):
    db_file = tmp_path / "orders.db"
    _seed_test_orders_db(db_file)
    monkeypatch.setattr(orders_ledger_service, "_resolve_orders_db_path", lambda: db_file)

    res = client.get("/api/orders?limit=2&offset=0")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "OK"
    assert data["total"] == 3
    assert len(data["orders"]) == 2
    assert data["truncated"] is True

    # Filter by status + SQL injection attempt stays safely parameterized
    res_filt = client.get("/api/orders?status=REJECTED&symbol=SENSEX")
    assert res_filt.status_code == 200
    filt = res_filt.json()
    assert filt["total"] == 1
    assert filt["orders"][0]["order_id"] == "ORD-2"

    res_inj = client.get("/api/orders?search=' OR '1'='1")
    assert res_inj.status_code == 200
    assert res_inj.json()["total"] == 0

    # Reject page limit > 500
    assert client.get("/api/orders?limit=501").status_code == 422

    # Summary endpoint counts unknown_freeze
    res_sum = client.get("/api/orders/summary")
    assert res_sum.status_code == 200
    summary = res_sum.json()
    assert summary["total"] == 3
    assert summary["filled"] == 1
    assert summary["rejected"] == 1
    assert summary["unknown_freeze"] == 1

    # CSV export route is NOT shadowed by /api/orders/{order_id} and neutralizes formula injection
    res_csv = client.get("/api/orders/export")
    assert res_csv.status_code == 200
    assert "text/csv" in res_csv.headers["content-type"]
    assert res_csv.headers["x-export-row-count"] == "3"
    assert "'=HYPERLINK('evil')" in res_csv.text


def test_orders_ledger_missing_db_returns_unavailable(tmp_path, monkeypatch):
    missing = tmp_path / "does_not_exist.db"
    monkeypatch.setattr(orders_ledger_service, "_resolve_orders_db_path", lambda: missing)
    res = client.get("/api/orders")
    assert res.status_code == 200
    assert res.json()["status"] == "UNAVAILABLE"
    assert not missing.exists()


def test_fyers_token_expiry_meta(tmp_path):
    tok_path = tmp_path / "fyers.json"
    # Missing file -> honest None fields
    meta_missing = compute_fyers_token_expiry_meta(tok_path)
    assert meta_missing["token_reset_rule_ist"] == "06:30"
    assert meta_missing["token_ttl_seconds"] is None

    # Fresh token issued right now -> non-expired with positive TTL
    now_ts = datetime.now(IST).timestamp()
    tok_path.write_text(json.dumps({"timestamp": now_ts}), encoding="utf-8")
    meta_fresh = compute_fyers_token_expiry_meta(tok_path)
    assert meta_fresh["token_expired"] is False
    assert meta_fresh["token_ttl_seconds"] is not None and meta_fresh["token_ttl_seconds"] >= 0
