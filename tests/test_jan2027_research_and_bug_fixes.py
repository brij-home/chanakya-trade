"""Targeted regression tests for the 2027-01-01 data & measurement integrity fixes.

Covers:
  1. DEFINED_RISK_NEUTRAL / NEUTRAL / multi-leg and mismatched barrier-scale exclusion in
     engine.shadow_evaluator (method, module function, pending bar eval, and ablation summary).
  2. Separation of generic tournament calibration (alpha_tournament_calibration.json) from
     multi-sleeve GG4 replay calibration (alpha_oos_calibration.json).
  3. Audit-logged repair_power_of_10_split_glitches() in engine.eod_quarantine.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from alpha.meta_model import (
    default_calibration_artifact_path,
    default_tournament_calibration_artifact_path,
    save_calibration_artifact,
)
from alpha.meta_model_trainer import LGBMPurgedMetaArtifact
from engine.eod_quarantine import repair_power_of_10_split_glitches
from engine.shadow_evaluator import (
    ShadowCandidate,
    ShadowCandidateEvaluator,
    evaluate_shadow_outcomes,
)


def _make_cand(
    cid: str,
    *,
    direction: str = "NEUTRAL",
    alert_type: str = "DEFINED_RISK_NEUTRAL",
    entry: float = 25149.75,
    sl: float = 67.0,
    tgt: float = 16.5,
    spot: float = 25149.75,
    payoff_type: str | None = None,
    evaluated: bool = False,
    missed: bool | None = None,
    avoided: bool | None = None,
    net_r: float | None = None,
) -> ShadowCandidate:
    snap = {"payoff_type": payoff_type} if payoff_type is not None else {}
    return ShadowCandidate(
        candidate_id=cid,
        symbol="NIFTY",
        canonical_symbol="NIFTY",
        direction=direction,
        alert_type=alert_type,
        entry_level=entry,
        stop_loss=sl,
        target_level=tgt,
        underlying_spot=spot,
        suppressed_by_gate="SIGNAL_POLICY:TIER1_SANITY_GATE",
        suppression_reason="unit test",
        session_id="20270101",
        recorded_at="2027-01-01 10:00:00 IST",
        recorded_ts=1_798_780_000.0,
        episode_id=f"NIFTY:{direction}:20270101:{cid}",
        feature_snapshot=snap,
        evaluated=evaluated,
        missed_favorable_move=missed,
        avoided_adverse_move=avoided,
        net_outcome_r=net_r,
    )


def test_shadow_evaluator_skips_defined_risk_neutral_and_mismatched_scales(tmp_path: Path) -> None:
    store = tmp_path / "shadow.json"
    ev = ShadowCandidateEvaluator(storage_path=store)

    neutral = _make_cand("c-neutral")
    mismatched_dir = _make_cand(
        "c-mismatch-dir",
        direction="BULLISH",
        alert_type="LEVEL_ARMED_TRIGGER",
        entry=25150.0,
        sl=65.0,
        tgt=140.0,
        spot=25150.0,
    )
    valid_bull = _make_cand(
        "c-bull",
        direction="BULLISH",
        alert_type="LEVEL_ARMED_TRIGGER",
        entry=25100.0,
        sl=25040.0,
        tgt=25220.0,
        spot=25100.0,
    )
    valid_bear = _make_cand(
        "c-bear",
        direction="BEARISH",
        alert_type="LEVEL_ARMED_TRIGGER",
        entry=25100.0,
        sl=25160.0,
        tgt=24980.0,
        spot=25100.0,
    )
    valid_long_opt_high_rr = _make_cand(
        "c-opt-rr",
        direction="BEARISH",
        alert_type="VWAP_PULLBACK",
        entry=100.0,
        sl=60.0,
        tgt=500.0,  # legitimate >4x long option target
        spot=25100.0,
        payoff_type="LONG_OPTION",
    )

    ev._candidates = [neutral, mismatched_dir, valid_bull, valid_bear, valid_long_opt_high_rr]

    paths = {
        "c-neutral": [(25200.0, 25100.0)],
        "c-mismatch-dir": [(25200.0, 25100.0)],
        "c-bull": [(25230.0, 25090.0)],
        "c-bear": [(25170.0, 25090.0)],
        "c-opt-rr": [(120.0, 95.0), (260.0, 115.0), (520.0, 240.0)],
    }
    evaluated = ev.evaluate_shadow_outcomes(paths)
    eval_ids = {c.candidate_id for c in evaluated}
    assert eval_ids == {"c-bull", "c-bear", "c-opt-rr"}
    assert neutral.evaluated is False
    assert "NON_DIRECTIONAL_MULTI_LEG_SKIPPED" in neutral.evaluation_notes
    assert mismatched_dir.evaluated is False
    assert "UNIT_MISMATCH_SKIPPED" in mismatched_dir.evaluation_notes
    assert valid_bull.missed_favorable_move is True
    assert valid_bull.net_outcome_r == 2.0
    assert valid_bear.avoided_adverse_move is True
    assert valid_bear.net_outcome_r == -1.0
    assert valid_long_opt_high_rr.missed_favorable_move is True
    assert valid_long_opt_high_rr.net_outcome_r == 10.0

    # Module-level helper matches the exact same contract
    fn_neutral = _make_cand("c-fn-neutral")
    out = evaluate_shadow_outcomes([fn_neutral], {"c-fn-neutral": [(25200.0, 25100.0)]})
    assert out[0]["evaluated"] is False
    assert "NON_DIRECTIONAL_MULTI_LEG_SKIPPED" in out[0]["evaluation_notes"]


def test_shadow_ablation_excludes_legacy_neutral_false_positives(tmp_path: Path) -> None:
    store = tmp_path / "shadow.json"
    legacy_neutral = _make_cand(
        "legacy-n1",
        evaluated=True,
        missed=True,
        avoided=False,
        net_r=1.0,
    )
    real_avoided = _make_cand(
        "real-b1",
        direction="BEARISH",
        alert_type="LEVEL_ARMED_TRIGGER",
        entry=25100.0,
        sl=25160.0,
        tgt=24980.0,
        spot=25100.0,
        evaluated=True,
        missed=False,
        avoided=True,
        net_r=-1.0,
    )
    store.write_text(
        json.dumps([legacy_neutral.to_dict(), real_avoided.to_dict()]), encoding="utf-8"
    )
    ev = ShadowCandidateEvaluator(storage_path=store)
    summary = ev.get_suppressor_ablation_summary()["SIGNAL_POLICY:TIER1_SANITY_GATE"]
    assert summary["excluded_unit_mismatch"] == 1
    assert summary["evaluated_count"] == 1
    assert summary["avoided_adverse_moves"] == 1
    assert summary["missed_favorable_moves"] == 0
    assert summary["net_r_saved"] == 1.0


def test_tournament_calibration_path_isolated_from_gg4_artifact(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    gg4_path = default_calibration_artifact_path()
    tourn_path = default_tournament_calibration_artifact_path()
    assert gg4_path.name == "alpha_oos_calibration.json"
    assert tourn_path.name == "alpha_tournament_calibration.json"
    assert gg4_path != tourn_path

    gg4_art = LGBMPurgedMetaArtifact(
        status="CALIBRATED",
        sample_count=372,
        win_count=216,
        loss_count=156,
        avg_win_r=1.2,
        avg_loss_r=-0.99,
        oos_folds_evaluated=5,
        oos_brier_lgbm=0.2501,
        oos_brier_baseline=0.2510,
        beats_baseline=True,
        profit_factor_after_tco=2.01,
        max_drawdown_pct=3.78,
        sharpe=4.8,
        promoted_sleeves=("S1_0DTE_BO_EMA",),
        parked_sleeves=(),
        sleeve_summary={"S1_0DTE_BO_EMA": {"trades": 94}},
        trained_at="2026-12-08T16:00:00+05:30",
        provenance="GG4_REPLAY",
    )
    tourn_art = LGBMPurgedMetaArtifact(
        status="UNQUALIFIED_NO_EDGE",
        sample_count=4729,
        win_count=1482,
        loss_count=3247,
        avg_win_r=1.15,
        avg_loss_r=-1.11,
        oos_folds_evaluated=4,
        oos_brier_lgbm=0.2143,
        oos_brier_baseline=0.2143,
        beats_baseline=False,
        trained_at="2027-01-01T18:02:00+05:30",
        provenance="RESEARCH_ONLY_LGBM_PURGED_WF",
    )
    save_calibration_artifact(gg4_art, path=gg4_path)
    save_calibration_artifact(tourn_art, path=tourn_path)

    raw_gg4 = json.loads(gg4_path.read_text(encoding="utf-8"))
    raw_tourn = json.loads(tourn_path.read_text(encoding="utf-8"))
    assert raw_gg4["provenance"] == "GG4_REPLAY"
    assert raw_gg4["profit_factor_after_tco"] == 2.01
    assert raw_tourn["status"] == "UNQUALIFIED_NO_EDGE"


def test_repair_power_of_10_split_glitches_dry_run_and_apply(tmp_path: Path) -> None:
    db = tmp_path / "eod_test.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE ohlcv_daily (
            symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER,
            PRIMARY KEY (symbol, date)
        )
        """
    )
    rows = [
        # 2-day 10x double-adjusted glitch (like NIFTYBEES 2019-12-19/20)
        ("NIFTYBEES", "2019-12-18", 129.0, 129.5, 128.2, 129.25, 220000),
        ("NIFTYBEES", "2019-12-19", 12.92, 13.03, 12.90, 13.02, 2715930),
        ("NIFTYBEES", "2019-12-20", 13.49, 13.50, 12.98, 13.03, 2466900),
        ("NIFTYBEES", "2019-12-23", 131.2, 131.3, 129.3, 129.93, 318322),
        # Real 20% crash (must NOT be touched)
        ("REALCRASH", "2020-03-20", 100.0, 101.0, 98.0, 99.0, 100000),
        ("REALCRASH", "2020-03-23", 82.0, 83.0, 78.0, 79.0, 500000),
        ("REALCRASH", "2020-03-24", 84.0, 88.0, 82.0, 87.0, 300000),
    ]
    conn.executemany("INSERT INTO ohlcv_daily VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()

    dry = repair_power_of_10_split_glitches(db_path=db, dry_run=True)
    assert dry["status"] == "DRY_RUN"
    assert dry["matched_count"] == 2
    assert dry["repaired_count"] == 0

    applied = repair_power_of_10_split_glitches(db_path=db, dry_run=False)
    assert applied["status"] == "OK"
    assert applied["repaired_count"] == 2

    conn = sqlite3.connect(db)
    repaired = conn.execute(
        "SELECT date, close, volume FROM ohlcv_daily WHERE symbol='NIFTYBEES' ORDER BY date"
    ).fetchall()
    assert repaired[1][1] == 130.2
    assert repaired[1][2] == 271593
    assert repaired[2][1] == 130.3
    assert repaired[2][2] == 246690
    q_cnt = conn.execute(
        "SELECT COUNT(*) FROM eod_data_quality_quarantine WHERE reason='SPLIT_DOUBLE_ADJUST_GLITCH'"
    ).fetchone()[0]
    assert q_cnt == 2
    # Idempotent: re-running finds 0 remaining glitches
    rerun = repair_power_of_10_split_glitches(db_path=db, dry_run=True)
    assert rerun["matched_count"] == 0
    conn.close()
