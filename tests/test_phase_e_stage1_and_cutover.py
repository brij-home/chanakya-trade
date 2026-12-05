"""Phase E regression tests: Stage-1 1-lot live guard, contract-note reconciler & cutover checker."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from unittest.mock import patch

import engine.order_lifecycle as ol
from engine.charges import calculate_transaction_charges
from engine.contract_note_reconciler import parse_contract_note_csv, reconcile_contract_note_vs_tco
from engine.observability import get_registry
from engine.pretrade import validate_pretrade
from engine.stage1_live_guard import (
    evaluate_stage1_order_limit,
    get_stage1_rollout_status,
    record_stage1_live_session,
)
from market.compliance import ComplianceCheckResult
from scripts.phase_e_cutover_check import main as cutover_cli_main
from scripts.phase_e_cutover_check import run_cutover_readiness_check
from storage.state_db import record_execution_tco, record_reconciliation_log


def test_stage1_guard_enforces_single_lot_single_sleeve_and_ten_session_streak(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_e_guard"))
    monkeypatch.setenv("STAGE1_LIVE_POLICY", "ON")
    monkeypatch.setenv("STAGE1_LIVE_MAX_LOTS", "1")
    monkeypatch.setenv("STAGE1_ALLOWED_SLEEVE", "VRP")
    monkeypatch.setenv("ZERO_FUTURES_POLICY", "ON")

    # 1. Multi-lot derivative entry blocked until 10 consecutive clean sessions
    dec_two_lots = evaluate_stage1_order_limit(
        symbol="NIFTY26DEC24500CE",
        quantity=130,
        lot_size=65,
        segment="OPTIONS",
        side="BUY",
        strategy="VRP",
        account_id="ACC-E1",
    )
    assert dec_two_lots.allowed is False
    assert "STAGE1_MAX_LOTS_EXCEEDED" in dec_two_lots.reason
    assert dec_two_lots.requested_lots == 2

    # 2. Single-lot entry on allowed sleeve passes
    dec_one_lot = evaluate_stage1_order_limit(
        symbol="NIFTY26DEC24500CE",
        quantity=65,
        lot_size=65,
        segment="OPTIONS",
        side="BUY",
        strategy="VRP",
        account_id="ACC-E1",
    )
    assert dec_one_lot.allowed is True
    assert dec_one_lot.requested_lots == 1

    # 3. Alternate sleeve blocked by single-sleeve lock
    dec_other_sleeve = evaluate_stage1_order_limit(
        symbol="NIFTY26DEC24500CE",
        quantity=65,
        lot_size=65,
        segment="OPTIONS",
        side="BUY",
        strategy="DISPERSION",
        account_id="ACC-E1",
    )
    assert dec_other_sleeve.allowed is False
    assert "STAGE1_SINGLE_SLEEVE_LOCK" in dec_other_sleeve.reason

    # 4. Futures entry blocked by ZERO_FUTURES_POLICY
    dec_fut = evaluate_stage1_order_limit(
        symbol="NIFTY26DECFUT",
        quantity=65,
        lot_size=65,
        segment="FUTURES",
        side="BUY",
        strategy="VRP",
        account_id="ACC-E1",
    )
    assert dec_fut.allowed is False
    assert "BLOCKED_ZERO_FUTURES_POLICY" in dec_fut.reason

    # 5. Closing exits and stop-loss orders are ALWAYS exempt
    dec_exit = evaluate_stage1_order_limit(
        symbol="NIFTY26DEC24500CE",
        quantity=130,
        lot_size=65,
        segment="OPTIONS",
        side="SELL",
        held_quantity=130,
        strategy="DISPERSION",
        account_id="ACC-E1",
    )
    assert dec_exit.allowed is True

    # 6. Build 10 consecutive clean sessions -> graduates Stage 1 & unlocks multi-lot
    for day_idx in range(1, 11):
        status = record_stage1_live_session(
            session_date=f"2026-12-{day_idx:02d}",
            account_id="ACC-E1",
            sleeve_id="VRP",
            contract_note_trades=2,
            tco_logged_trades=2,
            is_clean=True,
            verdict="CLEAN",
        )
    assert status["consecutive_clean_sessions"] == 10
    assert status["stage1_graduated"] is True

    dec_unlocked = evaluate_stage1_order_limit(
        symbol="NIFTY26DEC24500CE",
        quantity=130,
        lot_size=65,
        segment="OPTIONS",
        side="BUY",
        strategy="VRP",
        account_id="ACC-E1",
    )
    assert dec_unlocked.allowed is True

    # 7. Any subsequent MISMATCH immediately resets consecutive streak to 0
    after_mismatch = record_stage1_live_session(
        session_date="2026-12-11",
        account_id="ACC-E1",
        sleeve_id="VRP",
        contract_note_trades=2,
        tco_logged_trades=1,
        is_clean=False,
        verdict="MISMATCH",
    )
    assert after_mismatch["consecutive_clean_sessions"] == 0
    assert after_mismatch["stage1_graduated"] is False


def test_pretrade_enforces_stage1_guard_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_e_pretrade"))
    monkeypatch.setenv("STAGE1_LIVE_POLICY", "ON")
    monkeypatch.setenv("STAGE1_LIVE_MAX_LOTS", "1")

    res_blocked = validate_pretrade(
        symbol="NIFTY26DEC24500CE",
        side="BUY",
        quantity=130,
        order_type="LIMIT",
        price=120.0,
        segment="OPT",
        exchange="NFO",
        lot_size=65,
        tick_size=0.05,
        ltp=120.0,
        prev_close=118.0,
        quote_age_seconds=1.0,
        available_cash=200_000.0,
        portfolio_value=500_000.0,
        skip_session_check=True,
        enforce_stage1_lot_cap=True,
    )
    assert res_blocked.is_eligible is False
    assert "stage1_live_guard" in res_blocked.gate_results
    assert res_blocked.gate_results["stage1_live_guard"].passed is False

    res_ok = validate_pretrade(
        symbol="NIFTY26DEC24500CE",
        side="BUY",
        quantity=65,
        order_type="LIMIT",
        price=120.0,
        segment="OPT",
        exchange="NFO",
        lot_size=65,
        tick_size=0.05,
        ltp=120.0,
        prev_close=118.0,
        quote_age_seconds=1.0,
        available_cash=200_000.0,
        portfolio_value=500_000.0,
        skip_session_check=True,
        enforce_stage1_lot_cap=True,
    )
    assert "stage1_live_guard" in res_ok.gate_results
    assert res_ok.gate_results["stage1_live_guard"].passed is True


def test_contract_note_reconciler_excludes_replay_and_tracks_clean_vs_mismatch(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_e_recon"))
    ol.close_orders_db()
    try:
        ol._init_orders_db()
        sess = "2026-12-08"

        # Seed a REPLAY TCO trade that MUST be excluded from live contract-note recon
        record_execution_tco(
            order_id="REPLAY-999",
            account_id="ACC-CN",
            symbol="NIFTY26DEC24500CE",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=100.0,
            fill_price=105.0,
            mode="REPLAY",
            recorded_at=f"{sess}T10:00:00+05:30",
        )

        # No live TCO or contract trades -> NO_LIVE_TRADES, streak stays 0
        idle_res = reconcile_contract_note_vs_tco(
            session_date=sess,
            contract_trades=[],
            account_id="ACC-CN",
        )
        assert idle_res["verdict"] == "NO_LIVE_TRADES"
        assert get_stage1_rollout_status(account_id="ACC-CN")["consecutive_clean_sessions"] == 0

        # Seed 1 live trade matching exact TCO charge/fill
        record_execution_tco(
            order_id="ORD-LIVE-1",
            account_id="ACC-CN",
            symbol="NIFTY26DEC24500CE",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=150.0,
            fill_price=150.05,
            broker="FYERS",
            broker_plan="PRIME",
            mode="LIVE",
            recorded_at=f"{sess}T11:15:00+05:30",
        )
        chg = calculate_transaction_charges(
            price=150.05,
            quantity=65,
            segment="OPTIONS",
            side="BUY",
            exchange="NSE",
            broker="FYERS",
            broker_plan="PRIME",
        )
        csv_payload = (
            "symbol,exchange,segment,side,quantity,fill_price,order_id,brokerage,taxes\n"
            f"NIFTY26DEC24500CE,NFO,OPTIONS,BUY,65,150.05,ORD-LIVE-1,{chg.brokerage},{float(chg.total_charges) - float(chg.brokerage)}\n"
        )
        parsed = parse_contract_note_csv(csv_payload)
        assert len(parsed) == 1

        clean_res = reconcile_contract_note_vs_tco(
            session_date=sess,
            contract_trades=parsed,
            account_id="ACC-CN",
            sleeve_id="VRP",
        )
        assert clean_res["verdict"] == "CLEAN"
        assert clean_res["is_clean"] is True
        assert clean_res["contract_note_trades"] == 1
        assert clean_res["tco_logged_trades"] == 1
        assert clean_res["stage1_status"]["consecutive_clean_sessions"] == 1
        assert (
            tmp_path / "p_e_recon" / "postmortem" / "contract_note_recon_20261208.json"
        ).exists()

        # Discrepancy in brokerage/slippage must emit MISMATCH and reset streak to 0
        mismatch_csv = (
            "symbol,exchange,segment,side,quantity,fill_price,order_id,brokerage,taxes\n"
            "NIFTY26DEC24500CE,NFO,OPTIONS,BUY,65,155.00,ORD-LIVE-1,250.0,100.0\n"
        )
        bad_res = reconcile_contract_note_vs_tco(
            session_date=sess,
            contract_trades=parse_contract_note_csv(mismatch_csv),
            account_id="ACC-CN",
            sleeve_id="VRP",
        )
        assert bad_res["verdict"] == "MISMATCH"
        assert bad_res["is_clean"] is False
        assert bad_res["stage1_status"]["consecutive_clean_sessions"] == 0
    finally:
        ol.close_orders_db()


def test_cutover_readiness_check_blocks_missing_and_never_mutates_live_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "p_e_cutover"))
    monkeypatch.delenv("LIVE_EXECUTION_QUALIFIED", raising=False)
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    monkeypatch.delenv("FYERS_STATIC_IP", raising=False)
    monkeypatch.setenv("FYERS_APP_ID", "DEVAPP-100")

    ol.close_orders_db()
    obs = get_registry()
    obs.clear_metrics()
    try:
        blocked = run_cutover_readiness_check(account_id="ACC-E2", ip_fetcher=lambda: "1.2.3.4")
        assert blocked["verdict"] == "BLOCKED_PREREQUISITES"
        assert blocked["cutover_ready"] is False
        assert len(blocked["blockers"]) >= 2
        assert os.environ.get("LIVE_EXECUTION_QUALIFIED") is None

        # Seed full passing evidence (Static IPv4 proxy match + -200 App ID + >=30 TCO + recon + queues)
        monkeypatch.setenv("FYERS_APP_ID", "PRODALGO-200")
        monkeypatch.setenv("FYERS_STATIC_IP", "203.0.113.42")
        monkeypatch.setenv("FYERS_ORDER_PROXY_URL", "http://mumbai-vm:8888")

        ol._init_orders_db()
        record_reconciliation_log(
            correlation_id="corr-e2-1",
            broker_name="FYERS",
            broker_account_id="ACC-E2",
            status="RECONCILED",
            is_reconciled=True,
            broker_cash=250_000.0,
            internal_cash=250_000.0,
            cash_diff=0.0,
            mismatches_count=0,
            broker_snapshot_at=datetime.now(timezone.utc).isoformat(),
            payload={"ok": True},
        )
        for idx in range(30):
            record_execution_tco(
                order_id=f"SHADOW-E2-{idx}",
                account_id="ACC-E2",
                symbol="NIFTY26DEC24500CE",
                segment="OPTIONS",
                side="BUY",
                quantity=65,
                arrival_price=200.0,
                fill_price=200.05,
                broker="FYERS",
                broker_plan="PRIME",
                mode="SHADOW",
            )
        obs.record_queue_sample("market_event_bus", depth=1, oldest_age_ms=8.0, capacity=16384)

        ok_sebi = [
            ComplianceCheckResult(
                name="SEBI Registered Algo App ID",
                passed=True,
                status="PASS",
                message="Verified *-200",
            ),
            ComplianceCheckResult(
                name="SEBI Whitelisted Static IP",
                passed=True,
                status="PASS",
                message="Matched proxy 203.0.113.42",
            ),
            ComplianceCheckResult(
                name="Daily 2FA Session Readiness",
                passed=True,
                status="PASS",
                message="Active 2FA",
            ),
        ]
        with patch("market.compliance.run_sebi_live_preflight", return_value=ok_sebi):
            ready = run_cutover_readiness_check(
                account_id="ACC-E2",
                ip_fetcher=lambda: "203.0.113.42",
            )

        assert ready["verdict"] == "CUTOVER_READY"
        assert ready["cutover_ready"] is True
        assert ready["owner_env_flags"]["LIVE_EXECUTION_QUALIFIED"] is False
        assert ready["owner_env_flags"]["FYERS_ORDER_PROXY_URL_configured"] is True
        assert ready["stage1_rollout"]["max_allowed_lots"] == 1
        assert os.environ.get("LIVE_EXECUTION_QUALIFIED") is None

        # CLI main(--strict-exit) returns exit code 2 when BLOCKED_PREREQUISITES
        monkeypatch.delenv("FYERS_STATIC_IP", raising=False)
        rc = cutover_cli_main(["--account-id", "ACC-E2", "--strict-exit"])
        assert rc == 2
        assert os.environ.get("LIVE_EXECUTION_QUALIFIED") is None
    finally:
        ol.close_orders_db()
        obs.clear_metrics()
