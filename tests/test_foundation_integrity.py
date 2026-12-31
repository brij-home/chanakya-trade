"""tests/test_foundation_integrity.py — Bedrock Foundation, Write-Guard, AST & Boundary Invariants.

Verifies:
  1. Foundation Integrity Sentinel detects every L1–L6 defect cleanly and reports HEALTHY when clean.
  2. Remediation helper fails closed without offline_confirmed=True and archives/quarantines non-destructively.
  3. Write-boundary guards on iv_surface_store, episodic_memory, and oms_core.ops_metrics reject corrupt inputs.
  4. Property-based boundary invariants for Apr-2026 STT, Jan-2027 SENSEX lot transition, and Dec-2026 CAS 2.0.
  5. AST guard preventing regrowth of hardcoded time(15, 30) / dtime(15, 30) outside rule_schedule/calendar.
"""

from __future__ import annotations

import ast
import json
import math
import sqlite3
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from config.constants import IST
from engine.charges import calculate_transaction_charges
from engine.episodic_memory import EpisodicTradeMemoryStore, TradeEpisode
from engine.foundation_integrity import (
    apply_foundation_remediation,
    plan_foundation_remediation,
    run_foundation_integrity_audit,
)
from engine.iv_surface_store import record_iv_observation
from market.instruments import get_fno_lot_size
from market.rule_schedule import (
    cash_continuous_close,
    closing_vwap_window,
    derivative_close,
    intraday_squareoff_cutoff,
    is_cas_full_window,
    is_cas_window,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _mk_clean_data_root(tmp_path: Path) -> Path:
    """Create minimal clean consolidated DBs with CHECK constraints matching production locks."""
    iv_db = tmp_path / "iv_history.db"
    conn = sqlite3.connect(iv_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE iv_daily_surface (
            symbol TEXT NOT NULL,
            session_date TEXT NOT NULL,
            atm_iv_30d REAL NOT NULL CHECK (atm_iv_30d > 0.0 AND atm_iv_30d <= 200.0),
            skew_25d REAL,
            near_dte INTEGER CHECK (near_dte IS NULL OR near_dte >= 0),
            next_dte INTEGER CHECK (next_dte IS NULL OR next_dte >= 0),
            atm_iv_7d REAL CHECK (atm_iv_7d IS NULL OR (atm_iv_7d > 0.0 AND atm_iv_7d <= 200.0)),
            term_structure_slope REAL,
            realized_vol_20d REAL CHECK (realized_vol_20d IS NULL OR realized_vol_20d >= 0.0),
            vrp REAL,
            near_expiry TEXT,
            next_expiry TEXT,
            source_provenance TEXT NOT NULL CHECK (length(trim(source_provenance)) > 0),
            updated_at TEXT NOT NULL,
            CHECK (next_dte IS NULL OR near_dte IS NULL OR next_dte >= near_dte),
            PRIMARY KEY (symbol, session_date)
        )
        """
    )
    conn.execute(
        "INSERT INTO iv_daily_surface VALUES "
        "('NIFTY', '2026-12-23', 14.2, 1.1, 6, 13, 13.8, 0.4, 12.1, 2.1, "
        "'2026-12-29', '2027-01-05', 'LIVE_CHAIN', '2026-12-23T14:00:00+05:30')"
    )
    conn.commit()
    conn.close()

    alerts_db = tmp_path / "alerts.db"
    conn = sqlite3.connect(alerts_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE _schema_migrations (component TEXT PRIMARY KEY, version INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE alerts (alert_id TEXT PRIMARY KEY CHECK (length(alert_id) > 0), "
        "payload_json TEXT, payload_z BLOB)"
    )
    conn.execute(
        "CREATE TABLE pattern_outcomes (id INTEGER PRIMARY KEY, "
        "provenance TEXT NOT NULL CHECK (length(trim(provenance)) > 0))"
    )
    conn.execute(
        "INSERT INTO pattern_outcomes (id, provenance) VALUES (1, 'ALERT_MILESTONE_OBSERVATION')"
    )
    conn.execute(
        """
        CREATE TABLE trade_episodes (
            episode_id TEXT PRIMARY KEY,
            session_date TEXT NOT NULL,
            symbol TEXT NOT NULL CHECK (length(trim(symbol)) > 0),
            direction TEXT NOT NULL,
            entry_price REAL NOT NULL CHECK (entry_price > 0.0),
            exit_price REAL NOT NULL CHECK (exit_price > 0.0),
            stop_loss REAL NOT NULL CHECK (stop_loss > 0.0),
            target_1 REAL NOT NULL CHECK (target_1 >= 0.0),
            pnl_pts REAL NOT NULL,
            pnl_pct REAL NOT NULL,
            r_multiple REAL NOT NULL CHECK (ABS(r_multiple) <= 10.0),
            mfe_r REAL NOT NULL CHECK (mfe_r >= 0.0),
            mae_r REAL NOT NULL CHECK (mae_r >= 0.0),
            execution_efficiency REAL NOT NULL,
            vix_regime TEXT NOT NULL,
            day_archetype TEXT NOT NULL,
            vpin_regime TEXT NOT NULL,
            holding_duration_mins REAL NOT NULL CHECK (holding_duration_mins >= 0.0),
            exit_reason TEXT NOT NULL,
            win_loss TEXT NOT NULL CHECK (win_loss IN ('WIN', 'LOSS', 'BREAKEVEN')),
            narrative TEXT,
            provenance TEXT NOT NULL CHECK (length(trim(provenance)) > 0),
            order_id TEXT,
            reconciled_digest TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO trade_episodes VALUES "
        "('ep1','2026-12-23','NIFTY','LONG',24000,24100,23950,24100,100,0.4,2.0,2.2,0.2,0.9,"
        "'NORMAL_IV','TREND_DAY','LOW_TOXICITY',30,'T1_HIT','WIN','ok','ALERT_FORWARD_PATH',NULL,NULL,'2026-12-23')"
    )
    conn.commit()
    conn.close()

    oms_db = tmp_path / "oms.db"
    conn = sqlite3.connect(oms_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE _schema_migrations (component TEXT PRIMARY KEY, version INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE orders_ledger (order_id TEXT PRIMARY KEY CHECK (length(order_id) > 0))"
    )
    conn.execute(
        """
        CREATE TABLE execution_tco_logs (
            tco_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            segment TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            arrival_price REAL NOT NULL CHECK (arrival_price > 0.0),
            fill_price REAL NOT NULL CHECK (fill_price > 0.0),
            slippage_bps REAL NOT NULL,
            total_tco_bps REAL NOT NULL,
            mode TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO execution_tco_logs VALUES "
        "('t1','o1','NIFTY26DEC24000CE','OPTIONS','BUY',65,120.0,120.2,16.7,32.0,'PAPER')"
    )
    conn.commit()
    conn.close()

    cal_dir = tmp_path / "calibration"
    cal_dir.mkdir()
    (cal_dir / "aci_state.json").write_text(
        json.dumps({"target_alpha": 0.2, "alpha_by_regime": {"S1|TREND": 0.19}}),
        encoding="utf-8",
    )
    return tmp_path


def test_sentinel_reports_healthy_on_clean_foundation(tmp_path: Path) -> None:
    root = _mk_clean_data_root(tmp_path)
    report = run_foundation_integrity_audit(root)
    assert report["verdict"] == "HEALTHY", report["issues"]
    assert report["issue_counts"] == {"P0": 0, "P1": 0, "P2": 0}


def test_sentinel_detects_defects_and_remediation_archives_without_deleting(tmp_path: Path) -> None:
    # Seed legacy un-constrained tables with corrupt rows, split-brain DB, orphan sidecar, pinned ACI
    iv_db = tmp_path / "iv_history.db"
    c = sqlite3.connect(iv_db)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute(
        "CREATE TABLE iv_daily_surface (symbol TEXT, session_date TEXT, atm_iv_30d REAL, "
        "skew_25d REAL, near_dte INT, next_dte INT, atm_iv_7d REAL, term_structure_slope REAL, "
        "realized_vol_20d REAL, vrp REAL, near_expiry TEXT, next_expiry TEXT, "
        "source_provenance TEXT, updated_at TEXT, PRIMARY KEY(symbol, session_date))"
    )
    c.execute(
        "INSERT INTO iv_daily_surface VALUES "
        "('NIFTY','2026-12-20',250.0,0,5,12,14.0,0,12,2,'a','b','LIVE_CHAIN','t'),"
        "('BANKNIFTY','2026-11-26',14.5,0,5,12,14.0,0,12,2,'a','b',NULL,'t'),"
        "('SENSEX','2026-12-23',15.0,0,5,12,14.0,0,12,2,'a','b','LIVE_CHAIN','t')"
    )
    c.commit()
    c.close()

    alerts_db = tmp_path / "alerts.db"
    c = sqlite3.connect(alerts_db)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE pattern_outcomes (id INTEGER PRIMARY KEY, provenance TEXT)")
    c.execute(
        "INSERT INTO pattern_outcomes VALUES (1,'LEGACY_UNVERIFIED'),(2,'ALERT_MILESTONE_OBSERVATION')"
    )
    c.execute(
        "CREATE TABLE trade_episodes (episode_id TEXT PRIMARY KEY, r_multiple REAL, "
        "provenance TEXT, vix_regime TEXT, day_archetype TEXT)"
    )
    for idx in range(32):
        c.execute(
            "INSERT INTO trade_episodes VALUES (?,?,?,?,?)",
            (f"ok-{idx}", 0.5, "ALERT_FORWARD_PATH", "NORMAL_IV", "NORMAL_DAY"),
        )
    c.execute(
        "INSERT INTO trade_episodes VALUES ('bad-1',-15.0,'CORRUPTED_TRAILED_SL','NORMAL_IV','NORMAL_DAY')"
    )
    c.commit()
    c.close()

    # Split-brain legacy DB (non-empty) + orphan sidecar + pinned ACI
    legacy = tmp_path / "learning_memory.db"
    lc = sqlite3.connect(legacy)
    lc.execute("CREATE TABLE t (id INT)")
    lc.commit()
    lc.close()
    (tmp_path / "orders.db-shm").write_bytes(b"stale")
    (tmp_path / "calibration").mkdir()
    (tmp_path / "calibration" / "aci_state.json").write_text(
        json.dumps({"target_alpha": 0.2, "alpha_by_regime": {"GLOBAL": 0.04}}),
        encoding="utf-8",
    )

    rep = run_foundation_integrity_audit(tmp_path)
    codes = {i["code"] for i in rep["issues"]}
    assert rep["verdict"] == "CRITICAL"
    assert {
        "IV_OUT_OF_RANGE",
        "IV_NULL_PROVENANCE",
        "CORRUPTED_TRADE_EPISODES",
        "LEGACY_UNVERIFIED_OUTCOMES",
        "FLAT_REGIME_COLLAPSE",
        "LEGACY_DB_SPLIT_BRAIN",
        "ORPHAN_DB_SIDECARS",
        "ACI_ALPHA_PINNED_AT_BOUND",
    }.issubset(codes)

    plan = plan_foundation_remediation(tmp_path)
    assert plan["actions"]["archive_corrupted_trade_episodes"] == 1
    assert plan["actions"]["archive_legacy_unverified_pattern_outcomes"] == 1
    assert plan["actions"]["quarantine_iv_out_of_range_or_bad_dte"] == 1
    assert plan["actions"]["quarantine_iv_null_provenance"] == 1
    assert plan["actions"]["remove_orphan_db_sidecars"] == ["orders.db-shm"]

    # Fail-closed guard: refuses without offline_confirmed=True
    with pytest.raises(RuntimeError, match="offline_confirmed"):
        apply_foundation_remediation(tmp_path, offline_confirmed=False, create_backup=False)

    res = apply_foundation_remediation(tmp_path, offline_confirmed=True, create_backup=False)
    assert res["archived_trade_episodes"] == 1
    assert res["archived_pattern_outcomes"] == 1
    assert res["quarantined_iv_rows"] == 2
    assert res["removed_orphan_sidecars"] == ["orders.db-shm"]
    assert not (tmp_path / "orders.db-shm").exists()

    # Verify history was archived, never destroyed
    c = sqlite3.connect(alerts_db)
    assert c.execute("SELECT COUNT(*) FROM trade_episodes_archive").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM pattern_outcomes_archive").fetchone()[0] == 1
    c.close()

    c = sqlite3.connect(iv_db)
    assert c.execute("SELECT COUNT(*) FROM iv_daily_surface").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM iv_daily_surface_quarantine").fetchone()[0] == 2
    c.close()


def test_iv_surface_write_guard_rejects_bad_rows(tmp_path: Path) -> None:
    db_file = tmp_path / "iv_test.db"
    base_kwargs = dict(
        symbol="NIFTY",
        status="AVAILABLE",
        atm_iv_30d=14.5,
        skew_25d=1.0,
        near_dte=5,
        next_dte=12,
        atm_iv_7d=13.5,
        term_structure_slope=1.0,
        realized_vol_20d=12.0,
        vrp=2.5,
        near_expiry="2026-12-29",
        next_expiry="2027-01-05",
        source_provenance="LIVE_CHAIN",
        as_of="2026-12-23T14:00:00+05:30",
    )
    with (
        patch("engine.iv_surface_store._get_iv_db_path", return_value=db_file),
        patch("engine.iv_surface._get_iv_db_path", return_value=db_file),
        patch("engine.iv_surface_store._sync_iv_row_to_parquet"),
    ):
        for bad_override in (
            {"atm_iv_30d": 0.0},
            {"atm_iv_30d": -5.0},
            {"atm_iv_30d": 250.0},
            {"atm_iv_30d": float("nan")},
            {"atm_iv_7d": 250.0},
            {"near_dte": -1},
            {"near_dte": 15, "next_dte": 5},
            {"source_provenance": ""},
            {"source_provenance": None},
        ):
            snap = SimpleNamespace(**{**base_kwargs, **bad_override})
            assert record_iv_observation(snap, session_date="2026-12-23") is False

        ok_snap = SimpleNamespace(**base_kwargs)
        assert record_iv_observation(ok_snap, session_date="2026-12-23") is True
        # DB-layer CHECK constraint also blocks direct bad SQL inserts
        c = sqlite3.connect(db_file)
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                "INSERT INTO iv_daily_surface (symbol, session_date, atm_iv_30d, source_provenance, updated_at) "
                "VALUES ('BAD', '2026-12-23', 999.0, 'LIVE_CHAIN', 't')"
            )
        c.close()


def test_episodic_memory_write_guard_and_unavailable_defaults(tmp_path: Path) -> None:
    store = EpisodicTradeMemoryStore(db_path=tmp_path / "episodes.db")

    def _mk_ep(**overrides: object) -> TradeEpisode:
        defaults = dict(
            episode_id="ep-ok",
            session_date="2026-12-23",
            symbol="NIFTY",
            direction="LONG",
            entry_price=24000.0,
            exit_price=24100.0,
            stop_loss=23950.0,
            target_1=24100.0,
            pnl_pts=100.0,
            pnl_pct=0.42,
            r_multiple=2.0,
            mfe_r=2.1,
            mae_r=0.2,
            execution_efficiency=0.95,
            vix_regime="UNAVAILABLE",
            day_archetype="UNAVAILABLE",
            vpin_regime="UNAVAILABLE",
            holding_duration_mins=25.0,
            exit_reason="T1_HIT",
            win_loss="WIN",
            provenance="ALERT_FORWARD_PATH",
        )
        defaults.update(overrides)
        return TradeEpisode(**defaults)  # type: ignore[arg-type]

    assert store.record_episode(_mk_ep(episode_id="b1", provenance="CORRUPTED_TRAILED_SL")) is False
    assert store.record_episode(_mk_ep(episode_id="b2", r_multiple=-12.0)) is False
    assert store.record_episode(_mk_ep(episode_id="b3", stop_loss=24000.0)) is False
    assert store.record_episode(_mk_ep(episode_id="b4", entry_price=-10.0)) is False
    assert store.record_episode(_mk_ep(episode_id="b5", mfe_r=-1.0)) is False
    assert store.record_episode(_mk_ep(episode_id="b6", provenance="")) is False
    assert store.record_episode(_mk_ep(episode_id="b7", win_loss="MAYBE")) is False
    assert store.record_episode(_mk_ep(episode_id="ok-1")) is True

    # UNAVAILABLE must NOT earn similarity points matching another UNAVAILABLE row:
    # same symbol (35) + same direction (20) = 55; with opposite dir = 35; other symbol+dir = 0.
    res = store.query_analogous_episodes(symbol="TCS", direction="SHORT", min_similarity_score=1.0)
    assert res.sample_size == 0


def test_tco_summary_isolates_penny_legs_and_rejects_bad_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from engine.oms_core import ops_metrics

    db_path = tmp_path / "oms_tco.db"
    monkeypatch.setenv("CHANAKYA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHANAKYA_USE_CONSOLIDATED_DBS", "1")
    from engine import order_lifecycle

    with (
        patch.object(order_lifecycle, "_get_orders_db", side_effect=lambda: _open_tco_db(db_path)),
        patch.object(order_lifecycle, "_init_orders_db", side_effect=lambda: _init_tco_db(db_path)),
    ):
        with pytest.raises(ValueError):
            ops_metrics.record_execution_tco(
                order_id="o0",
                symbol="NIFTY",
                segment="OPTIONS",
                side="BUY",
                quantity=65,
                arrival_price=float("nan"),
                fill_price=10.0,
            )
        ops_metrics.record_execution_tco(
            order_id="o1",
            symbol="NIFTY26DEC24000CE",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=100.0,
            fill_price=100.2,
            mode="PAPER",
        )
        ops_metrics.record_execution_tco(
            order_id="o2",
            symbol="NIFTY26DEC25500CE",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=0.5,
            fill_price=0.6,
            mode="PAPER",
        )
        summ = ops_metrics.summarize_execution_tco(mode="PAPER")
        assert summ["trade_count"] == 2
        assert summ["penny_leg_count"] == 1
        assert summ["clean_trade_count"] == 1
        assert summ["clean_avg_slippage_bps"] is not None
        assert summ["avg_total_tco_bps"] > summ["clean_avg_total_tco_bps"]
        assert summ["median_slippage_bps"] >= 0.0


def _init_tco_db(db_path: Path) -> None:
    from engine.oms_core.migrations import _migrate_orders_v3

    c = sqlite3.connect(db_path)
    _migrate_orders_v3(c)
    c.commit()
    c.close()


def _open_tco_db(db_path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    return c


@pytest.mark.parametrize(
    ("trade_date", "expected_opt_stt_rate"),
    [
        (date(2026, 3, 31), 0.0010),  # Pre-Apr 2026: 0.10%
        (date(2026, 4, 1), 0.0015),  # Post-Apr 2026: 0.15%
    ],
)
def test_charges_stt_boundary_and_monotonicity(
    trade_date: date, expected_opt_stt_rate: float
) -> None:
    prev_total = -1.0
    for qty in (65, 130, 325):
        px = 150.0
        chg = calculate_transaction_charges(
            price=px,
            quantity=qty,
            segment="OPTIONS",
            side="SELL",
            exchange="NFO",
            broker="FYERS",
            broker_plan="PRIME",
            trade_date=trade_date,
        )
        assert math.isfinite(chg.total_charges) and chg.total_charges >= prev_total
        assert abs(chg.stt - round(px * qty * expected_opt_stt_rate)) <= 1.0
        prev_total = chg.total_charges


def test_effective_dated_lot_and_cas2_session_boundaries() -> None:
    assert get_fno_lot_size("SENSEX", expiry_date=date(2026, 12, 31)) == 20
    assert get_fno_lot_size("SENSEX", expiry_date=date(2027, 1, 1)) == 25
    assert get_fno_lot_size("NIFTY", expiry_date=date(2026, 12, 29)) == 65
    assert get_fno_lot_size("BANKNIFTY", expiry_date=date(2026, 12, 29)) == 30
    assert get_fno_lot_size("FINNIFTY", expiry_date=date(2026, 12, 29)) == 60
    assert get_fno_lot_size("MIDCPNIFTY", expiry_date=date(2026, 12, 29)) == 120
    assert get_fno_lot_size("BANKEX", expiry_date=date(2026, 12, 31)) == 30

    assert derivative_close(date(2026, 12, 6), expiring_index=False) == time(15, 40)
    assert derivative_close(date(2026, 12, 7), expiring_index=False) == time(15, 45)
    assert derivative_close(date(2026, 12, 7), expiring_index=True) == time(15, 30)
    assert cash_continuous_close(date(2026, 12, 6), cas_eligible=True) == time(15, 15)
    assert cash_continuous_close(date(2026, 12, 7), cas_eligible=True) == time(15, 30)
    assert intraday_squareoff_cutoff(date(2026, 12, 7), is_derivative=True) == time(15, 30)
    assert is_cas_window(datetime(2026, 12, 7, 15, 35, tzinfo=IST)) is True
    assert is_cas_full_window(datetime(2026, 12, 7, 15, 42, tzinfo=IST)) is True
    assert closing_vwap_window(datetime(2026, 12, 8, 15, 15, tzinfo=IST), is_expiry=True) is True


def test_ast_no_new_hardcoded_1530_clock_calls() -> None:
    """Prevent hardcoded time(15, 30|15) regression outside rule_schedule/calendar."""
    # Exact audited baseline: MCX EU transition (2) + remaining legacy sites pending cleanup (4)
    allowlist_max: dict[str, int] = {
        "engine/commodity_adaptive_regime.py": 1,  # MCX European pre-open transition
        "engine/market_dynamics_governor.py": 1,  # MCX European pre-open transition
        "engine/smart_order_router.py": 1,  # Bin-label filter `"15:30"` guard line 77
        "engine/pipeline/gates/benchmark_macro_index.py": 1,
        "engine/quality_gate.py": 2,
    }
    found: dict[str, int] = {}
    for d in ("engine", "market", "analysis", "web"):
        for p in sorted((REPO_ROOT / d).rglob("*.py")):
            rel = p.relative_to(REPO_ROOT).as_posix()
            if rel in ("market/rule_schedule.py", "market/calendar.py"):
                continue
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
            cnt = 0
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = (
                        node.func.id
                        if isinstance(node.func, ast.Name)
                        else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
                    )
                    if fn in ("time", "dtime") and len(node.args) >= 2:
                        a0, a1 = node.args[0], node.args[1]
                        if (
                            isinstance(a0, ast.Constant)
                            and isinstance(a1, ast.Constant)
                            and (a0.value, a1.value) in ((15, 30), (15, 15))
                        ):
                            cnt += 1
            if cnt:
                found[rel] = cnt
    regressions = {
        rel: (cnt, allowlist_max.get(rel, 0))
        for rel, cnt in found.items()
        if cnt > allowlist_max.get(rel, 0)
    }
    assert not regressions, f"New hardcoded time(15,30|15) calls detected: {regressions}"


def test_scrutiny_result_never_allows_fallback_approved() -> None:
    from engine.alert_scrutiny import ScrutinyResult

    fb = ScrutinyResult(
        status="APPROVED",
        score=82,
        logic_confirmation="fallback",
        trap_risk_warning="none",
        actionable_guidance="hold",
        auditor_model="QUANT_FALLBACK",
    )
    assert fb.status == "QUANT_VERIFIED"

    llm = ScrutinyResult(
        status="APPROVED",
        score=82,
        logic_confirmation="ok",
        trap_risk_warning="none",
        actionable_guidance="go",
        auditor_model="FAST_LLM",
    )
    assert llm.status == "APPROVED"


def test_aci_compound_sleeve_regime_bucketing_and_corruption_filter(tmp_path: Path) -> None:
    from engine.meta_labeler import (
        load_aci_state,
        normalize_conformal_regime_bucket,
        update_aci_coverage,
    )
    from engine.statistical_governance import sync_aci_from_recent_outcomes

    assert normalize_conformal_regime_bucket("S1_0DTE_BO_EMA|HIGH_VOL") == "S1_0DTE_BO_EMA|VOLATILE"
    assert normalize_conformal_regime_bucket("NORMAL_DAY") == "CHOP"
    assert normalize_conformal_regime_bucket("NORMAL_IV") == "BALANCED"

    aci_p = tmp_path / "aci.json"
    update_aci_coverage(False, regime="TREND_DAY", sleeve="S1_0DTE_BO_EMA", path=aci_p)
    st = load_aci_state(aci_p)
    assert "S1_0DTE_BO_EMA|TREND" in st.alpha_by_regime
    assert st.updates_by_regime["S1_0DTE_BO_EMA|TREND"] == 1

    alerts_db = tmp_path / "alerts.db"
    c = sqlite3.connect(alerts_db)
    # 1) Legacy trade_episodes WITHOUT conformal_p_lower/conformal_p_upper must be safely skipped
    #    (never feed raw WIN/LOSS into ACI — Gibbs & Candes 2021 tracks interval coverage!).
    c.execute(
        "CREATE TABLE trade_episodes (episode_id TEXT PRIMARY KEY, win_loss TEXT, "
        "r_multiple REAL, vix_regime TEXT, day_archetype TEXT, provenance TEXT, created_at TEXT)"
    )
    c.execute(
        "INSERT INTO trade_episodes VALUES ('good','WIN',1.5,'ELEVATED','TREND_DAY','ALERT_FORWARD_PATH','2026-12-23T10:00:00')"
    )
    c.commit()
    c.close()
    assert (
        sync_aci_from_recent_outcomes(
            alerts_db_path=alerts_db, aci_state_path=tmp_path / "aci_skip.json"
        )
        == 0
    )

    # 2) Table WITH explicit conformal interval bounds updates ACI cleanly on coverage I(y in [p_lo, p_hi])
    c = sqlite3.connect(alerts_db)
    c.execute(
        "CREATE TABLE conformal_predictions (obs_id TEXT PRIMARY KEY, y_obs REAL, "
        "p_lower REAL, p_upper REAL, regime TEXT, sleeve TEXT, recorded_at TEXT)"
    )
    c.execute(
        "INSERT INTO conformal_predictions VALUES ('cp-1', 0.5, 0.3, 0.7, 'VOLATILE|TREND', 'S1_0DTE_BO_EMA', '2026-12-23T10:05:00')"
    )
    c.execute(
        "INSERT INTO conformal_predictions VALUES ('cp-bad', 0.9, 0.1, 0.4, 'VOLATILE|TREND', 'S1_0DTE_BO_EMA', '2026-12-23T10:06:00')"
    )
    c.commit()
    c.close()

    applied = sync_aci_from_recent_outcomes(
        alerts_db_path=alerts_db, aci_state_path=tmp_path / "aci2.json"
    )
    assert applied == 2
    st2 = load_aci_state(tmp_path / "aci2.json")
    assert "S1_0DTE_BO_EMA|VOLATILE|TREND" in st2.alpha_by_regime


def test_offline_schema_rebuild_enforces_check_constraints(tmp_path: Path) -> None:
    from engine.foundation_schema_rebuild import rebuild_tables_with_check_constraints

    iv_db = tmp_path / "iv_history.db"
    c = sqlite3.connect(iv_db)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute(
        "CREATE TABLE iv_daily_surface (symbol TEXT, session_date TEXT, atm_iv_30d REAL, "
        "near_dte INT, next_dte INT, source_provenance TEXT, updated_at TEXT, "
        "PRIMARY KEY(symbol, session_date))"
    )
    c.execute("CREATE INDEX idx_iv_sd ON iv_daily_surface(session_date)")
    c.execute(
        "INSERT INTO iv_daily_surface VALUES ('NIFTY','2026-12-23',14.5,6,13,'LIVE_CHAIN','t')"
    )
    c.commit()
    c.close()

    with pytest.raises(RuntimeError, match="offline_confirmed"):
        rebuild_tables_with_check_constraints(
            tmp_path, offline_confirmed=False, create_backup=False
        )

    res = rebuild_tables_with_check_constraints(
        tmp_path, offline_confirmed=True, create_backup=False
    )
    assert res["tables"]["iv_history.db.iv_daily_surface"] == "REBUILT(1)"

    c = sqlite3.connect(iv_db)
    assert c.execute("SELECT COUNT(*) FROM iv_daily_surface").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT INTO iv_daily_surface VALUES ('BAD','2026-12-24',999.0,5,10,'LIVE_CHAIN','t')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO iv_daily_surface VALUES ('BAD2','2026-12-24',14.0,5,10,'','t')")
    idx_names = {r[1] for r in c.execute("PRAGMA index_list(iv_daily_surface)").fetchall()}
    assert "idx_iv_sd" in idx_names
    c.close()


def test_wave3_central_regime_and_payoff_wiring() -> None:
    from engine.pipeline.record_stages import hydrate_session_regime_and_cpr
    from engine.unified_regime_state import reset_all as reset_ur

    reset_ur()
    alert = SimpleNamespace(
        alert_type="INDEX_PUT_SETUP",
        symbol="NIFTY",
        direction="BEARISH",
        ltp=24000.0,
        trigger_level=24000.0,
        underlying_spot=24000.0,
        metrics={"india_vix": 18.5, "cpr_type": "WIDE", "adx_14": 14.0, "dte": 4},
        bypass_regime_veto=True,
    )
    with (
        patch("engine.session_regime_sentinel.check_alert_session_regime", return_value=None),
        patch("engine.daily_levels.get_daily_levels", return_value=None),
    ):
        ok = hydrate_session_regime_and_cpr(
            alert, clean_target="NIFTY", underlying_sym="NIFTY", is_sim=True
        )
    assert ok is True
    assert alert.metrics["unified_regime_state"] == "BALANCE"
    assert alert.metrics["prefer_defined_risk_spread"] is True
    payoff = alert.metrics["optimal_index_payoff"]
    assert payoff["structure"] == "BEAR_PUT_SPREAD"
    assert payoff["dte_provenance"] == "EXPLICIT"
    assert payoff["spread_payload"] is None  # No BS latency/synthetic legs on advisory hook
    reset_ur()


def test_wave3_circuit_breaker_demotes_reverse_payoff_forward_path() -> None:
    from engine.detector_circuit_breaker import DetectorCircuitBreaker

    cb = DetectorCircuitBreaker()
    cb.reset_all()
    try:
        # 8 small wins (+0.30R) + 2 oversized losses (-1.55R) -> 80% WR, PR=0.19, E=-0.07R
        for i in range(8):
            cb.record_outcome(
                alert_id=f"rp-w-{i}",
                symbol="NIFTY",
                alert_type="REVERSE_PAYOFF_DEMO",
                outcome="WIN",
                realized_r=0.30,
                provenance="ALERT_FORWARD_PATH_TERMINAL",
            )
        for i in range(2):
            cb.record_outcome(
                alert_id=f"rp-l-{i}",
                symbol="NIFTY",
                alert_type="REVERSE_PAYOFF_DEMO",
                outcome="LOSS",
                realized_r=-1.55,
                provenance="ALERT_FORWARD_PATH_TERMINAL",
            )
        dm = cb.get_metrics("REVERSE_PAYOFF_DEMO")
        assert dm.status == "PROBATION"
        assert dm.confidence_multiplier == 0.75
        assert dm.payoff_ratio < 0.70
    finally:
        cb.reset_all()


def test_wave4_foundation_integrity_api_endpoint_read_only(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from web.api import app

    root = _mk_clean_data_root(tmp_path)
    clean_report = run_foundation_integrity_audit(root)
    client = TestClient(app)
    with patch(
        "engine.foundation_integrity.run_foundation_integrity_audit", return_value=clean_report
    ):
        resp = client.get("/api/system/foundation-integrity?refresh=1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["verdict"] == "HEALTHY"
    assert body["issue_counts"] == {"P0": 0, "P1": 0, "P2": 0}
    assert body["checks"]["market_rule_boundaries"]["sensex_lot_2027_01_01"] == 25


def test_wave5_no_fake_average_cpr_and_live_vix_dte_hydration() -> None:
    from engine.pipeline.record_stages import hydrate_session_regime_and_cpr
    from engine.session_regime_sentinel import calculate_cpr
    from engine.unified_regime_state import reset_all as reset_ur

    # Missing or flat prior range MUST yield UNAVAILABLE, never synthetic AVERAGE
    assert calculate_cpr(0.0, 0.0, 0.0, is_index=True, symbol="NIFTY").cpr_type == "UNAVAILABLE"
    assert (
        calculate_cpr(25000.0, 25000.0, 25000.0, is_index=True, symbol="NIFTY").cpr_type
        == "UNAVAILABLE"
    )

    # Dict-shaped legacy session_regime unpacks cleanly; live VIX & expiry-derived DTE populate SSOT fields
    reset_ur()
    alert = SimpleNamespace(
        alert_type="INDEX_PUT_SETUP",
        symbol="SENSEX",
        direction="BEARISH",
        ltp=200.0,
        trigger_level=200.0,
        underlying_spot=82700.0,
        expiry_date=date.today().isoformat(),
        metrics={
            "session_regime": {"regime": "TREND_EXPANSION"},
            "cpr_type": "NARROW",
            "adx_14": 28.5,
        },
        bypass_regime_veto=True,
    )
    with (
        patch("engine.session_regime_sentinel.check_alert_session_regime", return_value=None),
        patch("engine.daily_levels.get_daily_levels", return_value=None),
        patch("market.indices.get_cached_live_vix", return_value=13.14),
    ):
        ok = hydrate_session_regime_and_cpr(
            alert, clean_target="SENSEX", underlying_sym="SENSEX", is_sim=True
        )
    assert ok is True
    assert alert.metrics["india_vix"] == 13.14
    assert alert.metrics["vix_regime"] is not None
    assert alert.metrics["dte"] == 0
    assert alert.metrics["unified_regime_state"] == "TREND"
    assert alert.metrics["optimal_index_payoff"]["dte_provenance"] == "EXPLICIT"
    reset_ur()


def test_wave6_session_regime_reuses_canonical_daily_levels_cpr() -> None:
    from engine.session_regime_sentinel import (
        check_alert_session_regime,
        evaluate_symbol_session_regime,
    )

    # Zero ADR must NOT fabricate 50.0% exhaustion
    zero_adr_res = evaluate_symbol_session_regime(
        symbol="NIFTY",
        current_high=25000.0,
        current_low=25000.0,
        current_ltp=25000.0,
        prev_high=25000.0,
        prev_low=25000.0,
        prev_close=25000.0,
        adr_5d=0.0,
    )
    assert zero_adr_res.adr_exhaustion_pct == 0.0
    assert zero_adr_res.cpr.cpr_type == "UNAVAILABLE"

    # Existing canonical daily_levels CPR dict must win so alert never carries NARROW + AVERAGE
    alert = SimpleNamespace(
        alert_id="live-cpr-ssot-1",
        symbol="SENSEX",
        is_live=True,
        environment="LIVE",
        underlying_ltp=82738.0,
        metrics={
            "high": 83100.0,
            "low": 82544.0,
            "prev_high": 83500.0,
            "prev_low": 82600.0,
            "prev_close": 82900.0,
            "adr_5d": 680.0,
            "cpr_type": "NARROW",
            "cpr": {
                "pivot": 82969.66,
                "tc": 82884.76,
                "bc": 83054.56,
                "width_pct": 0.2047,
                "is_narrow": True,
                "is_wide": False,
            },
        },
    )
    res = check_alert_session_regime(alert)
    assert res is not None
    assert res.cpr.pivot == 82969.66
    assert res.cpr.cpr_type == "NARROW"
    assert res.cpr.bottom_central == 82884.76
    assert res.cpr.top_central == 83054.56


def test_phase2_eagle_regime_no_synthetic_chop_adx_and_non_expiry_adr_veto() -> None:
    from engine.index_adaptive_regime import evaluate_eagle_regime
    from engine.market_dynamics_governor import get_intraday_phase, get_market_dynamics_governor

    # Missing OHLCV bars MUST yield None / UNAVAILABLE, never synthetic chop=50 / adx=22
    with (
        patch(
            "engine.index_adaptive_regime.evaluate_heavyweight_confluence",
            return_value=("NEUTRAL", "", {}),
        ),
        patch("market.indices.get_vix", return_value=13.14),
    ):
        eg = evaluate_eagle_regime("NIFTY", spot=25000.0, ohlcv_5m=None)
    assert eg.chop_index is None
    assert eg.chop_status == "UNAVAILABLE"
    assert eg.adx_14 is None
    assert eg.adx_status == "UNAVAILABLE"

    # Non-expiry Wednesday 14:55 IST MUST NOT be labeled EXPIRY_0DTE_GAMMA_UNPIN
    # and MUST keep the ADR exhaustion veto active!
    wed_dt = datetime(2026, 12, 23, 14, 55, tzinfo=IST)
    assert get_intraday_phase(wed_dt) == "LATE_SESSION_EXTENSION"
    assert get_intraday_phase(wed_dt, is_expiry_session=True) == "EXPIRY_0DTE_GAMMA_UNPIN"
    dyn = get_market_dynamics_governor().get_calibration(
        "NIFTY",
        as_of_time=wed_dt,
        vix_override=14.0,
        adr_exhaustion_pct=92.0,
    )
    assert dyn.phase == "LATE_SESSION_EXTENSION"
    assert dyn.is_breakout_allowed is False


def test_phase2_cache_only_vix_feature_bus_no_fake_rsi_and_sensex_lot_expiry() -> None:
    import numpy as np
    import pandas as pd

    from engine.defined_risk_spreads import _get_lot_size
    from engine.feature_bus import compute_shared_features
    from engine.pipeline.record_stages import capture_quant_snapshot_and_noise_floor
    from engine.position_sizer import calculate_position_size
    from market.instruments import get_fno_lot_size

    # 1. capture_quant_snapshot_and_noise_floor must be strictly cache-only (never call get_vix)
    alert = SimpleNamespace(
        alert_type="INDEX_CALL_SETUP",
        symbol="SENSEX",
        ltp=0.0,
        trigger_level=0.0,
        stop_loss=0.0,
        target_level=0.0,
        quant_snapshot=None,
        order_flow_signals={"provenance": "LIVE_FEED"},
        metrics={},
        expiry_date="2027-01-07",
    )
    with (
        patch("market.indices.get_cached_live_vix", return_value=13.25) as mock_cached,
        patch("market.indices.get_vix", side_effect=AssertionError("blocking get_vix forbidden")),
    ):
        capture_quant_snapshot_and_noise_floor(alert)
    mock_cached.assert_called_once()
    assert alert.quant_snapshot["vix"] == 13.25
    assert alert.metrics["india_vix"] == 13.25

    # 2. feature_bus must emit rsi_14=None when rsi_array yields NaN (never synthetic 50.0)
    idx = pd.date_range("2026-12-23 09:15", periods=20, freq="5min")
    df = pd.DataFrame(
        {
            "open": [25000.0] * 20,
            "high": [25010.0] * 20,
            "low": [24990.0] * 20,
            "close": [25000.0] * 20,
            "volume": [1000.0] * 20,
        },
        index=idx,
    )
    with patch("analysis.technical.rsi_array", return_value=np.full(20, np.nan)):
        feats = compute_shared_features("NIFTY", df, timeframe="5m", use_cache=False)
    assert feats["status"] == "AVAILABLE"
    assert feats["rsi_14"] is None

    # 3. SENSEX lot size honours expiry_date as str or date (Dec 2026=20, Jan 2027+=25)
    assert get_fno_lot_size("SENSEX", expiry_date="2026-12-31") == 20
    assert get_fno_lot_size("SENSEX", expiry_date="2027-01-07") == 25
    assert get_fno_lot_size("SENSEX", expiry_date=date(2027, 1, 7)) == 25
    assert _get_lot_size("SENSEX", expiry_date="2026-12-31") == 20
    assert _get_lot_size("SENSEX", expiry_date="2027-01-07") == 25

    pos_dec = calculate_position_size(
        symbol="SENSEX",
        entry_price=200.0,
        stop_loss=150.0,
        capital=500000.0,
        is_fno=True,
        expiry_date="2026-12-31",
    )
    pos_jan = calculate_position_size(
        symbol="SENSEX",
        entry_price=200.0,
        stop_loss=150.0,
        capital=500000.0,
        is_fno=True,
        expiry_date="2027-01-07",
    )
    assert pos_dec.lot_size == 20
    assert pos_jan.lot_size == 25


def test_wave5_warehouse_lock_exclusion_and_remaining_lot_callers(tmp_path: Path) -> None:
    from engine.dynamic_risk import resolve_segment_profile
    from engine.foundation_integrity import WAREHOUSE_FILE_WARN_COUNT
    from engine.strategy import _default_lot

    # 1. Persistent compact.lock sidecars must NOT inflate WAREHOUSE_SMALL_FILE_BLOAT parquet counts
    root = _mk_clean_data_root(tmp_path)
    wh = root / "warehouse" / "5m"
    wh.mkdir(parents=True, exist_ok=True)
    for i in range(WAREHOUSE_FILE_WARN_COUNT):
        (wh / f"sym_{i}.lock").write_bytes(b"")
    (wh / "NIFTY.parquet").write_bytes(b"PAR1")
    report = run_foundation_integrity_audit(root)
    assert not any(i["code"] == "WAREHOUSE_SMALL_FILE_BLOAT" for i in report["issues"])

    # 2. Remaining sizing/strategy helpers honour Jan-2027 SENSEX lot transition (20 -> 25)
    assert resolve_segment_profile("SENSEX", expiry_date="2026-12-31")[1] == 20
    assert resolve_segment_profile("SENSEX", expiry_date="2027-01-07")[1] == 25
    assert _default_lot("SENSEX", expiry_date="2026-12-31") == 20
    assert _default_lot("SENSEX", expiry_date="2027-01-07") == 25
