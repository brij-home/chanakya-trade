"""Tests for Priority 1 profit-edge truth, tick-rounding, TCO discipline & ML skill-gate fixes."""

from __future__ import annotations

import json
from types import SimpleNamespace

from alpha.meta_model import LGBMPurgedMetaArtifact, is_meta_artifact_skill_qualified
from config.quant_policy import MIN_SPREAD_CREDIT_TO_TCO_RATIO
from engine.cusum_watchdog import CusumWatchdog
from engine.edge_playbook import _load_tournament_tiers
from engine.meta_labeler import PurgedMetaModel, is_meta_model_skill_qualified
from engine.order_lifecycle import record_execution_tco, summarize_execution_tco
from engine.paper_shadow_executor import PaperShadowExecutor
from market.instruments import round_to_tick


def test_round_to_tick_exact_decimal_modes():
    assert round_to_tick(0.1056, 0.05, mode="nearest") == 0.10
    assert round_to_tick(0.1056, 0.05, mode="up") == 0.15
    assert round_to_tick(0.1056, 0.05, mode="down") == 0.10
    assert round_to_tick(0.01, 0.05, mode="down", min_tick=True) == 0.05
    assert round_to_tick(12.32, 0.05, mode="up") == 12.35
    assert round_to_tick(12.32, 0.05, mode="down") == 12.30


def test_record_execution_tco_replay_is_idempotent():
    r1 = record_execution_tco(
        order_id="RPL-TEST-IDEM-001",
        symbol="NSE:NIFTY26D2225500CE",
        segment="OPTIONS",
        side="SELL",
        quantity=65,
        arrival_price=50.0,
        fill_price=49.95,
        mode="REPLAY",
        routing_mode="GG4_5M_REPLAY",
        sleeve_group="GG4_INDEX",
    )
    r2 = record_execution_tco(
        order_id="RPL-TEST-IDEM-001",
        symbol="NSE:NIFTY26D2225500CE",
        segment="OPTIONS",
        side="SELL",
        quantity=65,
        arrival_price=50.0,
        fill_price=49.95,
        mode="REPLAY",
        routing_mode="GG4_5M_REPLAY",
        sleeve_group="GG4_INDEX",
    )
    assert r2.get("deduplicated") is True
    assert r2["tco_id"] == r1["tco_id"]
    rep = summarize_execution_tco(mode="REPLAY", symbol="NSE:NIFTY26D2225500CE", limit=20)
    assert rep["trade_count"] == 1


def test_cusum_watchdog_skips_replay_tco_rows(monkeypatch):
    wd = CusumWatchdog()
    fake_rows = [
        {
            "tco_id": "TCO-REP-1",
            "order_id": "RPL-1",
            "symbol": "NSE:NIFTY26D2225500CE",
            "mode": "REPLAY",
            "routing_mode": "GG4_5M_REPLAY",
            "sleeve_group": "GG4_INDEX",
            "arrival_price": 1.0,
            "quantity": 65,
            "slippage_inr": 50.0,
            "total_tco_bps": 5000.0,
        },
        {
            "tco_id": "TCO-LIVE-1",
            "order_id": "SHADOW-1",
            "symbol": "NSE:NIFTY26D2225500CE",
            "mode": "PAPER",
            "routing_mode": "L2_SHADOW_SPREAD:S4_0DTE_CONDOR_COMB",
            "sleeve_group": "GG4_INDEX",
            "arrival_price": 50.0,
            "quantity": 65,
            "slippage_inr": 3.25,
            "total_tco_bps": 25.0,
        },
    ]
    monkeypatch.setattr(
        "engine.order_lifecycle.summarize_execution_tco",
        lambda **kwargs: {"records": fake_rows},
    )
    ingested = wd.ingest_execution_tco_logs(limit=50)
    assert ingested == 1


def test_paper_shadow_blocks_penny_wing_low_credit_to_tco_condor(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    exec_obj = PaperShadowExecutor(state_path=tmp_path / "ps.json")
    legs = [
        {"symbol": "NSE:NIFTY26D2225550CE", "side": "SELL", "quantity": 65, "premium": 6.0},
        {"symbol": "NSE:NIFTY26D2225600CE", "side": "BUY", "quantity": 65, "premium": 4.0},
        {"symbol": "NSE:NIFTY26D2225350PE", "side": "SELL", "quantity": 65, "premium": 6.0},
        {"symbol": "NSE:NIFTY26D2225300PE", "side": "BUY", "quantity": 65, "premium": 4.0},
    ]
    qmap = {
        leg["symbol"]: SimpleNamespace(
            last_price=leg["premium"], bid=leg["premium"] - 0.05, ask=leg["premium"] + 0.05
        )
        for leg in legs
    }
    alert = SimpleNamespace(
        alert_id="aa-condor-penny-test",
        symbol="NIFTY",
        exchange="NFO",
        stage="IGNITED",
        is_invalidated=False,
        is_expired=False,
        environment="LIVE",
        is_live=True,
        confidence=85,
        direction="NEUTRAL",
        stop_loss=0.0,
        target_level=0.0,
        lot_size=65,
        actionable_plan={
            "golden_goose_sleeve": "S4_0DTE_CONDOR_COMB",
            "hedged_spread": {
                "flow_type": "NET_CREDIT",
                "pricing_provenance": "LIVE_CHAIN",
                "golden_goose_sleeve": "S4_0DTE_CONDOR_COMB",
                "legs": legs,
            },
        },
        metrics={"golden_goose_sleeve": "S4_0DTE_CONDOR_COMB"},
    )
    assert MIN_SPREAD_CREDIT_TO_TCO_RATIO >= 8.0
    # Credit = (6-4 + 6-4)*65 = ~Rs 260 (even worse after tick spread), while 8-order RT TCO > Rs 160 -> < 2x!
    res = exec_obj.maybe_execute_entry(alert, quotes_map=qmap)
    assert res is None
    assert len(exec_obj._open_positions) == 0


def test_meta_model_and_alpha_artifact_skill_gates():
    bad_model = PurgedMetaModel(
        weights=[0.0],
        bias=0.0,
        means=[0.0],
        stds=[1.0],
        sample_count=19121,
        win_count=5830,
        loss_count=13291,
        avg_win_r=1.15,
        avg_loss_r=-1.13,
        mae_p50_r=0.86,
        mfe_p50_r=0.77,
        oos_brier_score=0.2142,
        status="CALIBRATED",
        trained_at="2026-12-21T09:16:29+05:30",
        oos_folds_evaluated=3,
    )
    ok, why = is_meta_model_skill_qualified(bad_model)
    assert not ok
    assert "Brier skill" in why

    good_model = PurgedMetaModel(
        weights=[0.0],
        bias=0.0,
        means=[0.0],
        stds=[1.0],
        sample_count=400,
        win_count=200,
        loss_count=200,
        avg_win_r=1.8,
        avg_loss_r=-1.0,
        mae_p50_r=0.5,
        mfe_p50_r=1.5,
        oos_brier_score=0.21,
        status="CALIBRATED",
        trained_at="2026-12-24T00:00:00+05:30",
        oos_folds_evaluated=4,
    )
    ok_g, _ = is_meta_model_skill_qualified(good_model)
    assert ok_g

    bad_art = LGBMPurgedMetaArtifact(
        status="CALIBRATED",
        sample_count=355,
        win_count=196,
        loss_count=159,
        avg_win_r=1.39,
        avg_loss_r=-1.26,
        oos_folds_evaluated=5,
        oos_brier_lgbm=0.2516,
        oos_brier_baseline=0.2540,
        beats_baseline=True,
        brier_skill_score=-0.0129,
        brier_skill_score_causal=0.0092,
        expected_calibration_error=0.0725,
    )
    ok_a, why_a = is_meta_artifact_skill_qualified(bad_art)
    assert not ok_a
    assert "base rate" in why_a or "ECE" in why_a


def test_edge_playbook_dsr_aware_tiering(tmp_path, monkeypatch):
    cal_dir = tmp_path / "calibration"
    cal_dir.mkdir(parents=True)
    report = {
        "provenance": "TEST",
        "generated_at": "2026-12-24",
        "symbols_evaluated": ["NIFTY"],
        "detectors": {
            "POS_UNPROVEN": {
                "governance": "NEUTRAL_HOLD",
                "net_expectancy_r": 0.14,
                "trades": 62,
                "deflated_sharpe_z": -0.11,
            },
            "POS_PROVEN": {
                "governance": "NEUTRAL_HOLD",
                "net_expectancy_r": 0.25,
                "trades": 180,
                "deflated_sharpe_z": 1.85,
            },
            "NEG_BLEEDER": {
                "governance": "PROBATION",
                "net_expectancy_r": -0.117,
                "trades": 857,
                "deflated_sharpe_z": -4.68,
            },
        },
    }
    (cal_dir / "tournament_report.json").write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path))
    entries, meta = _load_tournament_tiers()
    assert meta["status"] == "AVAILABLE"
    by_name = {e["detector"]: e for e in entries}
    assert by_name["POS_UNPROVEN"]["tier"] == "PROBATION"
    assert by_name["POS_PROVEN"]["tier"] == "CORE_EDGE"
    assert by_name["NEG_BLEEDER"]["tier"] == "SHADOW_QUARANTINE"
    assert by_name["NEG_BLEEDER"]["size_multiplier"] == 0.0
