"""
tests/test_phase1b_hardening.py
────────────────────────────────
Phase 1B deterministic regression & invariant verification suite:
- B6: Optimistic CAS recovery & monotonic OrderSocket transitions
- B9: SEBI <= 8 OPS global limit, EXIT > CANCEL > MODIFY > ENTRY priority, limit-chase
- B12: Single DATA_ROOT guard, zero hot-path DDL, user_version=2 tables, WAL + FK,
       AST static check (zero raw sqlite3.connect & zero INSERT OR REPLACE outside db_pool.py)
- B14: Non-overridable hard risk caps & L1-L5 deterministic circuit breakers
"""

from __future__ import annotations

import ast
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest


# ── B6: Optimistic CAS & Monotonic Order Transitions ───────────────────────────


def test_b6_monotonic_ordersocket_never_regresses_terminal_fill(tmp_path, monkeypatch):
    import engine.order_lifecycle as ol

    db = tmp_path / "orders_b6.db"
    monkeypatch.setattr(ol, "_get_db_path", lambda: db)
    ol.close_orders_db()

    monkeypatch.setattr("engine.paper.PaperBroker._ltp", lambda self, sym: 2500.0)
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")

    # Insert an order manually in FILLED terminal state with broker_order_id
    ol._init_orders_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with ol._get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO orders_ledger (
                order_id, idempotency_key, symbol, exchange, segment, side, quantity,
                price, order_type, product, status, mode, broker_order_id, filled_quantity,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "LIVE-TESTCAS01",
                "IDEMP-CAS-01",
                "RELIANCE",
                "NSE",
                "EQUITY_INTRADAY",
                "BUY",
                10,
                2500.0,
                "LIMIT",
                "MIS",
                "FILLED",
                "EXECUTE",
                "FY-99001",
                10,
                now_iso,
                now_iso,
            ),
        )
        conn.commit()

    # Out-of-order stale OrderSocket update attempts to move FILLED back to OPEN
    res = ol._apply_fyers_stream_order_update_core(
        {
            "orders": {
                "id": "FY-99001",
                "orderTag": "LIVETESTCAS01",
                "status": "OPEN",
                "filledQty": 0,
            }
        }
    )
    assert res["updated"] is False
    assert res["reason"] == "MONOTONIC_STATE_GUARD"

    row = ol.get_order_intent("LIVE-TESTCAS01")
    assert row is not None
    assert row.status == "FILLED"
    ol.close_orders_db()


def test_b6_recovery_worker_cas_skips_when_socket_already_finalized(tmp_path, monkeypatch):
    import engine.order_lifecycle as ol
    from engine.recovery_worker import run_recovery_cycle

    db = tmp_path / "orders_rec.db"
    monkeypatch.setattr(ol, "_get_db_path", lambda: db)
    ol.close_orders_db()
    ol._init_orders_db()

    stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with ol._get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO orders_ledger (
                order_id, idempotency_key, symbol, exchange, segment, side, quantity,
                price, order_type, product, status, mode, broker_order_id, filled_quantity,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "LIVE-REC-01",
                "IDEMP-REC-01",
                "NIFTY26DECFUT",
                "NSE",
                "NFO",
                "BUY",
                65,
                250.0,
                "LIMIT",
                "NRML",
                "UNKNOWN_FREEZE",
                "EXECUTE",
                "FY-REC-99",
                0,
                stale_ts,
                stale_ts,
            ),
        )
        conn.commit()

    class _RaceBroker:
        def get_orders(self):
            # Simulate concurrent OrderSocket push completing the order BEFORE recovery CAS commits
            with ol._get_orders_db() as conn:
                conn.execute(
                    "UPDATE orders_ledger SET status = 'FILLED', filled_quantity = 65 WHERE order_id = ?",
                    ("LIVE-REC-01",),
                )
                conn.commit()
            return [{"order_id": "FY-REC-99", "status": "OPEN", "filled_quantity": 0}]

        def get_trades(self):
            return []

    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: _RaceBroker())
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "fyers")
    res = run_recovery_cycle()
    assert res["stuck_count"] == 1
    assert res["recovered_count"] == 0

    final_row = ol.get_order_intent("LIVE-REC-01")
    assert final_row is not None
    assert final_row.status == "FILLED"
    ol.close_orders_db()


# ── B9: SEBI <= 8 OPS Priority Bucket & Limit Chase ────────────────────────────


def test_b9_sebi_8ops_ceiling_and_exit_over_entry_priority():
    from market.fyers_rate_gate import (
        FyersCallCategory,
        OrderActionPriority,
        UnifiedFyersRateGate,
        _mono_epoch,
    )

    gate = UnifiedFyersRateGate(plan="PRIME")
    diag = gate.get_diagnostics()
    assert diag["tx_max_per_sec"] <= 8.0

    # Occupy TX window with recent _mono_epoch() timestamps so all 4 callers queue on _waiters
    gate._tx_max_per_sec = 4.0
    now = _mono_epoch()
    with gate._lock:
        gate._last_tx_dispatch_ts = now
        gate._gcra_tat_tx = now + 0.10
        for _ in range(4):
            gate._sliding_window_tx.append((now - 0.85, FyersCallCategory.ORDER))

    acquired_order: list[str] = []
    order_lock = threading.Lock()
    ready_barrier = threading.Barrier(4)

    def _worker(label: str, prio: OrderActionPriority) -> None:
        ready_barrier.wait()
        if label == "MODIFY":
            time.sleep(0.005)
        elif label == "CANCEL":
            time.sleep(0.010)
        elif label == "EXIT":
            time.sleep(0.015)
        ok = gate.acquire(FyersCallCategory.ORDER, timeout=3.0, action_priority=prio)
        assert ok is True
        with order_lock:
            acquired_order.append(label)

    threads = [
        threading.Thread(target=_worker, args=("ENTRY", OrderActionPriority.ENTRY)),
        threading.Thread(target=_worker, args=("MODIFY", OrderActionPriority.MODIFY)),
        threading.Thread(target=_worker, args=("CANCEL", OrderActionPriority.CANCEL)),
        threading.Thread(target=_worker, args=("EXIT", OrderActionPriority.EXIT)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=6.0)

    # EXIT must preempt ENTRY even though ENTRY started first
    assert len(acquired_order) == 4
    assert acquired_order.index("EXIT") < acquired_order.index("ENTRY")


def test_b9_limit_chase_fill_and_mpp_abort_cancel():
    from engine.smart_order_router import execute_marketable_limit_chase

    # Case 1: Immediate touch fill
    res1 = execute_marketable_limit_chase(
        symbol="NSE:INFY-EQ",
        side="BUY",
        quantity=10,
        ltp=1500.0,
        ask_price=1500.05,
        tick_size=0.05,
        place_fn=lambda px, q: {
            "order_id": "O1",
            "status": "FILLED",
            "filled_quantity": q,
            "average_price": px,
        },
        sleep_fn=lambda _: None,
    )
    assert res1.status == "FILLED"
    assert res1.filled_qty == 10
    assert res1.steps_used == 1

    # Case 2: Never fills -> hits MPP ceiling/max_steps and cancels residual
    cancelled: list[str] = []
    modified: list[float] = []
    res2 = execute_marketable_limit_chase(
        symbol="NSE:INFY-EQ",
        side="BUY",
        quantity=10,
        ltp=1500.0,
        ask_price=1500.0,
        tick_size=0.05,
        max_slippage_bps=10.0,
        step_ticks=10,
        max_steps=4,
        place_fn=lambda px, q: {"order_id": "O2", "status": "OPEN", "filled_quantity": 0},
        modify_fn=lambda oid, px, q: (
            modified.append(px),
            {"order_id": oid, "status": "OPEN", "filled_quantity": 0},
        )[1],
        poll_fn=lambda oid: {"order_id": oid, "status": "OPEN", "filled_quantity": 0},
        cancel_fn=lambda oid: (cancelled.append(oid), True)[1],
        sleep_fn=lambda _: None,
    )
    assert res2.status == "ABORTED"
    assert cancelled == ["O2"]
    assert res2.final_limit_price <= res2.mpp_cap_price


# ── B12: Single DATA_ROOT, WAL, Schema v2 & AST Static Guard ───────────────────


def test_b12_single_data_root_and_zero_hot_path_ddl(tmp_path, monkeypatch):
    import engine.db_pool as db_pool
    import engine.order_lifecycle as ol
    from config.paths import assert_single_data_root
    from storage.state_db import (
        query_recent_daily_mtm_snapshots,
        record_daily_mtm_snapshot,
    )

    data_root = tmp_path / "canonical_data"
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(data_root))

    fake_repo = tmp_path / "repo"
    (fake_repo / "data").mkdir(parents=True)
    assert assert_single_data_root(repo_root=fake_repo, raise_on_shadow=True)["ok"] is True

    # Shadow DB outside canonical DATA_ROOT must fail closed
    (fake_repo / "data" / "orders.db").write_bytes(b"shadow")
    with pytest.raises(RuntimeError, match="Shadow operational databases"):
        assert_single_data_root(repo_root=fake_repo, raise_on_shadow=True)

    # Orders schema v2 migration runs once and caches per path (zero hot-path DDL)
    ol.close_orders_db()
    with patch(
        "engine.db_pool.apply_sqlite_migrations", wraps=db_pool.apply_sqlite_migrations
    ) as spy:
        ol._init_orders_db()
        ol._init_orders_db()
        ol._init_orders_db()
        assert spy.call_count == 1

    with ol._get_orders_db() as conn:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        jmode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert ver == ol.ORDER_SCHEMA_VERSION >= 2
    assert jmode == "wal"
    assert fk == 1
    assert {
        "daily_mtm_snapshots",
        "risk_breaches",
        "reconciliation_logs",
        "execution_tco_logs",
    }.issubset(tables)

    # Monotonic MTM high-water mark via ON CONFLICT
    record_daily_mtm_snapshot(
        session_date="2026-12-05",
        account_id="ACC1",
        realized_pnl=10000.0,
        unrealized_pnl=15000.0,
    )
    snap2 = record_daily_mtm_snapshot(
        session_date="2026-12-05",
        account_id="ACC1",
        realized_pnl=10000.0,
        unrealized_pnl=2000.0,
    )
    assert snap2["high_water_mtm"] == pytest.approx(25000.0)
    assert snap2["drawdown_from_peak"] == pytest.approx(13000.0)
    assert len(query_recent_daily_mtm_snapshots(limit=5)) >= 1
    ol.close_orders_db()


def test_b12_static_ast_no_raw_sqlite_connect_or_insert_or_replace():
    repo_root = Path(__file__).resolve().parent.parent
    runtime_dirs = (
        "agent",
        "app",
        "analysis",
        "bot",
        "brokers",
        "config",
        "engine",
        "market",
        "scripts",
        "storage",
        "ui",
        "web",
    )
    raw_connect_sites: list[str] = []
    insert_replace_sites: list[str] = []

    for rdir in runtime_dirs:
        base = repo_root / rdir
        if not base.exists():
            continue
        for py_file in base.rglob("*.py"):
            rel = py_file.relative_to(repo_root).as_posix()
            text = py_file.read_text(encoding="utf-8", errors="ignore")
            if "INSERT OR REPLACE" in text.upper():
                insert_replace_sites.append(rel)
            if rel == "engine/db_pool.py" or "sqlite3" not in text:
                continue
            tree = ast.parse(text, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "connect" and isinstance(node.func.value, ast.Name):
                        if "sqlite3" in node.func.value.id:
                            raw_connect_sites.append(f"{rel}:{node.lineno}")

    assert raw_connect_sites == [], f"Raw sqlite3.connect outside db_pool.py: {raw_connect_sites}"
    assert insert_replace_sites == [], f"INSERT OR REPLACE prohibited: {insert_replace_sites}"


# ── B14: Non-Overridable Hard Risk Caps & 5-Tier Circuit Breakers ──────────────


def test_b14_hard_caps_non_overridable_and_five_tier_breakers(tmp_path, monkeypatch):
    import engine.order_lifecycle as ol
    from engine.kill_switch import (
        CircuitBreakerConfig,
        KillSwitchLevel,
        KillSwitchRegistry,
        PortfolioCircuitBreaker,
    )
    from engine.risk_limits import RiskLimitError, RiskLimits

    data_root = tmp_path / "b14_data"
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(data_root))
    monkeypatch.setenv("RISK_DB_PATH", str(tmp_path / "risk_b14.db"))
    ol.close_orders_db()

    reg = KillSwitchRegistry(data_dir=tmp_path / "oms_ks")
    cfg = CircuitBreakerConfig(
        account_max_daily_loss_inr=10000.0,
        profit_lock_activation_inr=10000.0,
        profit_lock_retain_ratio=0.60,
        strategy_max_daily_loss_inr=3000.0,
        strategy_max_consecutive_losses=2,
        multi_leg_combined_sl_pct=25.0,
        multi_leg_trail_activate_pct=30.0,
        multi_leg_trail_giveback_pct=10.0,
        max_ws_stale_seconds=10.0,
        max_slippage_bps=30.0,
        max_broker_errors=3,
    )
    pcb = PortfolioCircuitBreaker(config=cfg, registry=reg)

    # L1: Per-trade hard SL & time-stop
    l1_sl = pcb.evaluate_l1_position(
        trade_id="T1",
        symbol="NIFTY",
        side="BUY",
        entry_price=100.0,
        current_price=88.0,
        quantity=65,
        stop_loss=90.0,
    )
    assert l1_sl.triggered is True and l1_sl.action == "EXIT_TRADE"

    now_dt = datetime.now(timezone.utc)
    l1_ts = pcb.evaluate_l1_position(
        trade_id="T2",
        symbol="NIFTY",
        side="BUY",
        entry_price=100.0,
        current_price=101.0,
        quantity=65,
        opened_at=now_dt - timedelta(minutes=25),
        max_hold_minutes=20.0,
        now=now_dt,
    )
    assert l1_ts.triggered is True and l1_ts.rule_code == "L1_TIME_STOP"

    # L2: Strategy disarm on daily loss
    l2 = pcb.evaluate_l2_strategy(strategy_name="ORBv2", realized_pnl=-3500.0)
    assert l2.triggered is True and l2.action == "DISARM_STRATEGY"
    blocked, _ = reg.is_blocked(strategy="ORBv2")
    assert blocked is True

    # L3: Multi-leg combined premium trailing profit stop
    legs = [
        {"symbol": "NIFTY25000CE", "side": "BUY", "quantity": 100, "entry_price": 100.0},
        {"symbol": "NIFTY25200CE", "side": "SELL", "quantity": 100, "entry_price": 40.0},
    ]
    # Net entry abs = 14000; push up +35% (+4900 -> diff 49/share) then pull back > 10%
    res_l3_up = pcb.evaluate_l3_multi_leg(
        spread_id="SPREAD-1",
        legs=legs,
        current_quotes={"NIFTY25000CE": 159.0, "NIFTY25200CE": 50.0},
    )
    assert res_l3_up.triggered is False
    res_l3_drop = pcb.evaluate_l3_multi_leg(
        spread_id="SPREAD-1",
        legs=legs,
        current_quotes={"NIFTY25000CE": 120.0, "NIFTY25200CE": 30.0},
    )
    assert res_l3_drop.triggered is True and res_l3_drop.rule_code == "L3_TRAILING_LOCK"

    # L4: High-water MTM profit lock -> FLATTEN_AND_DISARM + non-overridable block
    flattened_calls: list[str] = []
    pcb.evaluate_l4_portfolio_mtm(
        account_id="ACC_MAIN",
        realized_pnl=10000.0,
        unrealized_pnl=10000.0,  # HWM = 20000 (>= 10000 activation)
        session_date="2026-12-05",
        flatten_fn=lambda **kw: flattened_calls.append(kw["reason"]),
    )
    assert flattened_calls == []
    l4_trig = pcb.evaluate_l4_portfolio_mtm(
        account_id="ACC_MAIN",
        realized_pnl=10000.0,
        unrealized_pnl=1000.0,  # MTM drops to 11000 <= 20000 * 0.60 (12000)
        session_date="2026-12-05",
        flatten_fn=lambda **kw: flattened_calls.append(kw["reason"]),
    )
    assert l4_trig.triggered is True and l4_trig.action == "FLATTEN_AND_DISARM"
    assert len(flattened_calls) == 1
    assert reg.get_status()["system_halted"] is True

    # L5: Infra stale WebSocket guard
    l5 = pcb.evaluate_l5_infra(ws_age_seconds=22.5)
    assert l5.triggered is True and l5.rule_code == "L5_STALE_WEBSOCKET"

    # Hard cap in EXECUTE mode is strictly non-overridable even with allow_override=True
    rl = RiskLimits()
    rl.reset_all()
    monkeypatch.setenv("MAX_DAILY_LOSS", "5000")
    rl.record_trade("INFY", "BUY", 10, 1500.0, pnl=-6000.0, mode="EXECUTE")
    with pytest.raises(RiskLimitError, match="HARD"):
        rl.check(
            "INFY",
            "BUY",
            1,
            1500.0,
            allow_override=True,
            execution_mode="EXECUTE",
        )

    # HARD_MAX_DAILY_LOSS cannot be overridden in any mode
    monkeypatch.setenv("HARD_MAX_DAILY_LOSS", "5500")
    with pytest.raises(RiskLimitError, match="HARD"):
        rl.check("INFY", "BUY", 1, 1500.0, allow_override=True)

    # Clear active system kill-switch to keep environment clean
    reg.deactivate(KillSwitchLevel.SYSTEM, "ALL", "TEST", "cleanup")
    ol.close_orders_db()
