"""
Regression tests for the 2026-12-21 Deep Audit Remediation Plan (Phases 1-3):
1. Server-authoritative `build_alert_view_model()` handles uncontracted BEARISH index spot,
   genuine option buy/sell, and detects `LEG_EXPIRY_MISMATCH`.
2. `defined_risk_spreads.build_defined_risk_spread()` computes actual per-leg DTE from resolved
   leg expiry instead of blindly echoing requested `dte`.
3. `scrutiny_fallbacks.generate_quantitative_fallback()` returns `QUANT_VERIFIED` (not `APPROVED`).
4. `engine.signal_enrichment` monotonically upgrades `tbt_verified=True` when `tbt_depth_audit` is LIVE.
5. `engine.outbox_worker` terminates pre-dispatch gate holds as `SUPPRESSED_BY_GATE` (no retry churn).
6. `scripts.audit_alerts_sanity.scan_alert_dict()` catches all P0/WARN anomalies accurately.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

from config.constants import IST
from engine.alert_model import AutoAlert
from engine.alert_scrutiny import ScrutinyResult
from engine.alert_view_model import build_alert_view_model
from engine.defined_risk_spreads import build_defined_risk_spread
from engine.outbox_worker import OutboxWorker
from engine.pipeline.scrutiny_fallbacks import generate_quantitative_fallback
from scripts.audit_alerts_sanity import scan_alert_dict


def test_desktop_vm_uncontracted_bearish_banknifty_and_leg_mismatch() -> None:
    alert = AutoAlert(
        alert_id="aa-level-armed-trigger-banknifty-cam-l4-bear-20261221",
        alert_type="LEVEL_ARMED_TRIGGER",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="BANKNIFTY breakdown",
        summary="Test",
        ltp=63121.55,
        underlying_spot=63113.5,
        trigger_level=63130.84,
        stop_loss=63294.94,
        target_level=62769.82,
        confidence=84,
        created_at="2026-12-21 13:30:17 IST",
        triggered_at="2026-12-21 13:30:24 IST",
        metrics={
            "target_2": 62500.0,
            "target_3": 62000.0,
            "scrutiny": {
                "status": "QUANT_VERIFIED",
                "score": 76,
                "auditor_model": "QUANT_FALLBACK",
            },
            "tbt_depth_audit": {"obi_50": -0.1732, "tbt_status": "LIVE"},
        },
        order_book_depth_imbalance=0.3548,
    )
    vm = build_alert_view_model(alert)
    assert vm["is_derivative"] is False
    assert vm["is_option_sell"] is False
    assert vm["payoff_direction"] == "DOWN"
    assert vm["is_t1_hit"] is False
    assert vm["is_t2_hit"] is False
    assert vm["is_t3_hit"] is False
    assert vm["auditor_badge"] == "QNT"
    assert vm["depth_source"] == "TBT_50"
    assert vm["depth_imbalance"] == -0.1732
    assert vm["tbt_verified"] is True
    assert "UNCONTRACTED_FNO_EXCHANGE" in vm["data_warnings"]

    # Positional spread with mismatched leg expiry is flagged
    spread_alert = {
        "alert_id": "aa-index-positional-spread-sensex-20261215",
        "alert_type": "INDEX_POSITIONAL_SPREAD",
        "symbol": "SENSEX",
        "exchange": "BFO",
        "direction": "BEARISH",
        "expiry_date": "2026-12-31",
        "hedged_spread": {
            "strategy_name": "BEAR_PUT_SPREAD",
            "flow_type": "NET_DEBIT",
            "legs": [
                {
                    "symbol": "BSE:SENSEX26D1784500PE",
                    "expiry": "2026-12-17",
                    "side": "BUY",
                    "strike": 84500,
                },
                {
                    "symbol": "BSE:SENSEX26D1783500PE",
                    "expiry": "2026-12-17",
                    "side": "SELL",
                    "strike": 83500,
                },
            ],
        },
    }
    vm_s = build_alert_view_model(spread_alert)
    assert vm_s["leg_expiry_mismatch"] is True
    assert "LEG_EXPIRY_MISMATCH" in vm_s["data_warnings"]


def test_spread_builder_computes_actual_leg_dte_from_resolved_expiry() -> None:
    today = datetime.now(IST).date()
    exp_2d = (today + timedelta(days=2)).isoformat()
    chain = [
        SimpleNamespace(
            symbol="BSE:SENSEX26TEST84500PE",
            strike=84500.0,
            option_type="PE",
            expiry=exp_2d,
            ltp=320.0,
            bid=318.0,
            ask=322.0,
        ),
        SimpleNamespace(
            symbol="BSE:SENSEX26TEST83500PE",
            strike=83500.0,
            option_type="PE",
            expiry=exp_2d,
            ltp=70.0,
            bid=68.0,
            ask=72.0,
        ),
    ]
    spread = build_defined_risk_spread(
        underlying="SENSEX",
        spot_price=84460.0,
        strategy="BEAR_PUT_SPREAD",
        dte=16,  # caller wrongly asked for 16 DTE
        primary_strike=84500.0,
        short_strike=83500.0,
        expiry_date=exp_2d,
        chain_contracts=chain,
    )
    assert len(spread.legs) == 2
    assert all(lg.dte == 2 for lg in spread.legs)


def test_quant_fallback_returns_quant_verified_not_approved() -> None:
    alert = AutoAlert(
        alert_id="aa-test-fb",
        alert_type="SQUEEZE_BREAKOUT",
        stage="PRIMED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="RELIANCE breakout",
        summary="Test",
        ltp=1500.0,
        trigger_level=1500.0,
        stop_loss=1480.0,
        target_level=1560.0,
        confidence=78,
        created_at="2026-12-21 13:00:00 IST",
    )
    res = generate_quantitative_fallback(alert, {"rr_valid": True}, result_cls=ScrutinyResult)
    assert res.status == "QUANT_VERIFIED"
    assert res.auditor_model == "QUANT_FALLBACK"


def test_outbox_worker_marks_gate_hold_suppressed_by_gate() -> None:
    store = MagicMock()
    store.claim_pending_outbox_entries.return_value = [
        {"outbox_id": "ob-1", "channel": "TELEGRAM", "payload": {"alert_id": "a-1"}}
    ]
    worker = OutboxWorker(store=store, worker_id="w-test")
    worker.dispatch_channel_entry = MagicMock(
        side_effect=RuntimeError(
            "Pre-dispatch revalidation held TELEGRAM outbox entry a-1: no-chase breached"
        )
    )
    worker.process_outbox_batch(limit=1)
    store.mark_outbox_failed.assert_called_once()
    _, kwargs = store.mark_outbox_failed.call_args
    assert kwargs.get("terminal_status") == "SUPPRESSED_BY_GATE"


def test_audit_alerts_sanity_flags_p0_defects() -> None:
    bad = {
        "symbol": "SENSEX",
        "exchange": "BFO",
        "direction": "BEARISH",
        "expiry_date": "2027-01-28",
        "lot_size": 20,
        "hedged_spread": {"legs": [{"expiry": "2026-12-17"}]},
        "metrics": {
            "scrutiny": {"status": "APPROVED", "auditor_model": "QUANT_FALLBACK"},
            "tbt_depth_audit": {"tbt_status": "LIVE", "obi_50": -0.3},
        },
        "order_book_depth_imbalance": 0.4,
    }
    issues = scan_alert_dict(bad, session_date="20261221")
    assert "SENSEX_JAN2027_WRONG_LOT_20" in issues
    assert "LEG_EXPIRY_MISMATCH" in issues
    assert "QUANT_FALLBACK_STATUS_APPROVED" in issues
    assert "OBI_SIGN_CONFLICT" in issues


def test_desktop_vm_trailed_sl_uses_initial_sl_for_risk_and_rr() -> None:
    """When SL is trailed in profit above entry, sl_risk_pct and t1_rr use initial_stop_loss."""
    trailed = {
        "alert_id": "aa-smt-sweep-midcpnifty-pe-20261221",
        "alert_type": "SMT_SWEEP",
        "stage": "TRAILING_UPDATE",
        "symbol": "MIDCPNIFTY",
        "exchange": "NFO",
        "segment": "FNO_INDEX",
        "direction": "BEARISH",
        "contract_symbol": "NSE:MIDCPNIFTY26DEC14550PE",
        "strike": 14550.0,
        "option_type": "PE",
        "option_premium": 184.55,
        "underlying_spot": 14424.4,
        "ltp": 184.55,
        "trigger_level": 111.0,
        "initial_entry_premium": 111.0,
        "initial_stop_loss": 91.0,  # 20 pts risk = 18.02%
        "stop_loss": 152.09,  # trailed +41.09 pts in profit!
        "target_level": 151.0,  # 40 pts reward -> 2.0R
        "expiry_date": "2026-12-29",
        "triggered_at": "2026-12-21 11:00:00 IST",
        "metrics": {},
    }
    vm = build_alert_view_model(trailed)
    assert vm["is_trailed_in_profit"] is True
    assert vm["sl_risk_pct"] == 18.02
    assert vm["t1_rr"] == 2.0
    assert vm["locked_r"] == 2.05


def test_scrutiny_timeout_zero_does_not_poison_ttl_cache() -> None:
    """timeout=0.0 skipped-LLM fallback must NOT block follow-up async FAST_LLM scrutiny."""
    from unittest.mock import patch
    from engine.alert_scrutiny import AlertScrutinyAuditor

    auditor = AlertScrutinyAuditor()
    alert = AutoAlert(
        alert_id="aa-cache-poison-test",
        alert_type="SQUEEZE_BREAKOUT",
        stage="PRIMED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="RELIANCE breakout",
        summary="Test",
        ltp=1500.0,
        trigger_level=1500.0,
        stop_loss=1480.0,
        target_level=1560.0,
        confidence=78,
        created_at="2026-12-21 13:00:00 IST",
    )
    with patch.object(auditor, "verify_tier1_sanity", return_value=(True, "", {"rr_valid": True})):
        res_sync = auditor.scrutinize_alert(alert, timeout=0.0)
        assert res_sync.auditor_model == "QUANT_FALLBACK"
        assert res_sync.status == "QUANT_VERIFIED"

        fake_llm = ScrutinyResult(
            status="APPROVED",
            score=82,
            logic_confirmation="LLM verified",
            trap_risk_warning="Overhead supply",
            actionable_guidance="Enter on retest",
            auditor_model="FAST_LLM",
        )
        with patch.object(auditor, "_execute_fast_llm_scrutiny", return_value=fake_llm) as mock_llm:
            res_async = auditor.scrutinize_alert(alert, timeout=6.0)
            assert mock_llm.call_count == 1
            assert res_async.auditor_model == "FAST_LLM"
            assert res_async.status == "APPROVED"


def test_position_sizer_get_lot_size_expiry_aware_jan_2027() -> None:
    """position_sizer.get_lot_size honors Jan 2027+ SENSEX and NSE stock revisions."""
    from engine.position_sizer import get_lot_size

    assert get_lot_size("SENSEX", expiry_date="2026-12-31") == 20
    assert get_lot_size("SENSEX", expiry_date="2027-01-07") == 25
    assert get_lot_size("HDFCBANK", expiry_date="2027-01-28") == 750
    assert get_lot_size("INFY", expiry_date="2027-01-28") == 500


def test_episodic_memory_excludes_corrupted_trailed_sl_rows(tmp_path) -> None:
    """query_analogous_episodes ignores CORRUPTED_TRAILED_SL outliers."""
    from engine.episodic_memory import EpisodicTradeMemoryStore, TradeEpisode

    store = EpisodicTradeMemoryStore(db_path=tmp_path / "ep.db")
    store.record_episode(
        TradeEpisode(
            episode_id="bad-1",
            session_date="2026-11-25",
            symbol="COLPAL",
            direction="BULLISH",
            entry_price=70.65,
            exit_price=68.15,
            stop_loss=70.79,
            target_1=95.3,
            pnl_pts=-2.5,
            pnl_pct=-3.54,
            r_multiple=-17.86,
            mfe_r=0.0,
            mae_r=0.0,
            execution_efficiency=0.0,
            vix_regime="NORMAL_VIX",
            day_archetype="TREND",
            vpin_regime="LOW_TOXICITY",
            holding_duration_mins=15.0,
            exit_reason="STOPPED_OUT",
            win_loss="LOSS",
            narrative="corrupted",
            provenance="CORRUPTED_TRAILED_SL",
        )
    )
    res = store.query_analogous_episodes("COLPAL", "BULLISH")
    assert res.sample_size == 0
