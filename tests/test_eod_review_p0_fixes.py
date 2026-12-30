"""
tests/test_eod_review_p0_fixes.py
─────────────────────────────────
Regression tests for P0/P1 fixes from the 22 Dec 2026 EOD session review:
  1. FreeIndexRouter blocks CANCELLED/VETOED/ARCHIVED & duplicate non-milestone dispatches.
  2. alert_evaluator prevents spot/option SL unit bleed in invalidation text & tightens option ratchet floors.
  3. alert_postmortem_runner computes real holding_duration_mins, day_archetype fallback,
     same-unit option R-multiple, and labels profitable trailing exits as WIN_TRAILING_STOP.
  4. trade_plan allows asymmetric R:R >= 1.5 on MIDCPNIFTY < ₹300 intraday options.
  5. gamma_blast_side skips sub-1.25:1 option R:R setups even when smc_bypass fires.
  6. fyers_tbt_manager suppresses single-frame unattributed (<2.0s) spoof false positives.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from engine.alert_model import AutoAlert


# ── 1. FreeIndexRouter Hard Terminal & Idempotency Guards ────────────────────


def test_free_index_router_blocks_terminal_and_vetoed_entries(monkeypatch):
    from engine.free_index_router import FreeIndexRouter

    router = FreeIndexRouter()
    monkeypatch.setattr(router, "get_chat_id", lambda: "-100999999")

    for stage, status, is_inv, vetoed in [
        ("CANCELLED", "ACTIVE", False, False),
        ("VETOED", "ACTIVE", False, False),
        ("REJECTED", "ACTIVE", False, False),
        ("INVALIDATED", "ACTIVE", False, False),
        ("EXPIRED", "ACTIVE", False, False),
        ("IGNITED", "ARCHIVED", False, False),
        ("IGNITED", "ACTIVE", True, False),
        ("IGNITED", "ACTIVE", False, True),
    ]:
        alert = SimpleNamespace(
            alert_id=f"aa-test-{stage}-{status}-{is_inv}-{vetoed}-20261222",
            symbol="NIFTY",
            stage=stage,
            status=status,
            is_invalidated=is_inv,
            vetoed=vetoed,
            dispatched_channels=[],
        )
        assert router.dispatch(alert, is_milestone=False) is False
        assert router.last_skip_reason.startswith("POLICY_FILTER:TERMINAL_OR_VETOED:")


def test_free_index_router_deduplicates_non_milestone_setup(monkeypatch):
    from engine.free_index_router import FreeIndexRouter

    router = FreeIndexRouter()
    monkeypatch.setattr(router, "get_chat_id", lambda: "-100999999")

    aid = "aa-index-put-setup-nifty-pe-25300-20261222"
    router._dispatched_free_setups.add(aid)

    alert = SimpleNamespace(
        alert_id=aid,
        symbol="NIFTY",
        stage="IGNITED",
        status="ACTIVE",
        is_invalidated=False,
        vetoed=False,
        dispatched_channels=[],
    )
    assert router.dispatch(alert, is_milestone=False) is False
    assert router.last_skip_reason == f"POLICY_FILTER:DUPLICATE_SETUP:{aid}"


# ── 2. alert_evaluator Spot/Option Unit Separation & Tighter Option Floors ──


def test_alert_evaluator_does_not_mix_spot_sl_into_option_invalidation_text():
    from engine.alert_evaluator import evaluate_alert_invalidation

    alert = AutoAlert(
        alert_id="aa-level-armed-trigger-banknifty-ibl-bear-20261222",
        alert_type="LEVEL_ARMED_TRIGGER",
        stage="TRIGGERED",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="BANKNIFTY IBL Bear Put",
        summary="Test",
        ltp=695.8,
        trigger_level=530.4,
        initial_entry_premium=530.4,
        option_premium=695.8,
        stop_loss=698.25,
        initial_stop_loss=62560.03,  # spot-unit contamination
        target_level=784.99,
        option_type="PE",
        contract_symbol="BANKNIFTY26DEC62100PE",
        expiry_date="2026-12-29",
        underlying_spot=62174.45,
        achieved_milestones=["T0_5_ACHIEVED", "BREAKEVEN_LOCKED"],
    )
    # Simulate a legacy persisted DB row loaded directly with spot-unit initial_stop_loss
    alert.initial_stop_loss = 62560.03
    # 675.0 is below trailed stop 698.25 - noise margin
    reason = evaluate_alert_invalidation(alert, current_ltp=675.0)
    assert reason is not None
    assert "original spot SL was ₹62,560.0" in reason
    assert "original initial SL was ₹62,560.0" not in reason


def test_alert_evaluator_tightened_option_ratchet_floors():
    from engine.alert_evaluator import evaluate_alert_targets_and_trailing

    # Entry 100, SL 80 (initial_risk = 20). At 136 (+1.8R), option floor should lock >= +0.85R = 117.0
    alert = AutoAlert(
        alert_id="aa-ratchet-opt-20261222",
        alert_type="OPTIONS_MOMENTUM",
        stage="T1_ACHIEVED",
        target_status="T1_ACHIEVED",
        symbol="SENSEX",
        exchange="BFO",
        direction="BEARISH",
        headline="SENSEX 82500 PE",
        summary="Test",
        ltp=136.0,
        trigger_level=100.0,
        initial_entry_premium=100.0,
        stop_loss=100.0,
        initial_stop_loss=80.0,
        trailing_stop=100.5,
        should_trail=True,
        target_level=140.0,
        option_type="PE",
        contract_symbol="SENSEX26D2482500PE",
        expiry_date="2026-12-24",
        underlying_spot=82500.0,
        achieved_milestones=["BREAKEVEN_LOCKED", "T1_ACHIEVED"],
    )
    res = evaluate_alert_targets_and_trailing(alert, current_ltp=136.0)
    assert res is not None
    assert res.should_trail is True
    assert res.recommended_stop >= 117.0  # >= +0.85R floor


# ── 3. alert_postmortem_runner Unit-Mismatch R-Multiple & Episode Metadata ──


def test_postmortem_runner_fixes_spot_sl_unit_mismatch_and_profitable_trail():
    from engine.alert_postmortem_runner import run_eod_alert_postmortems

    alert = AutoAlert(
        alert_id="aa-level-armed-trigger-banknifty-ibl-bear-20261222",
        alert_type="LEVEL_ARMED_TRIGGER",
        stage="INVALIDATED",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="BANKNIFTY IBL Bear Put",
        summary="Test",
        ltp=695.8,
        trigger_level=530.4,
        initial_entry_premium=530.4,
        option_premium=700.95,
        stop_loss=698.25,
        initial_stop_loss=62560.03,
        target_level=784.99,
        option_type="PE",
        contract_symbol="BANKNIFTY26DEC62100PE",
        expiry_date="2026-12-29",
        underlying_spot=62174.45,
        is_invalidated=True,
        r_multiple=0.0,
        invalidation_reason="Trailing runner stop triggered at ₹695.8 (breached stop ₹698.2). Put Profit secured.",
        created_at="2026-12-22 10:38:30 IST",
        triggered_at="2026-12-22 11:08:08 IST",
        invalidated_at="2026-12-22 11:57:03 IST",
        actionable_plan={"stop_loss": "₹458.85", "target_1": "₹784.99"},
    )
    fake_engine = SimpleNamespace(get_alerts=lambda: [alert])
    recorded_outcomes = []
    recorded_episodes = []
    pm_called = []

    fake_dl = SimpleNamespace(
        day_archetype=None,
        day_high=63053.6,
        day_low=61822.9,
        day_open=62877.5,
        day_close=62739.0,
    )

    with (
        patch(
            "engine.learning_engine.pattern_learning_engine.record_trade_outcome",
            side_effect=lambda **kw: recorded_outcomes.append(kw),
        ),
        patch(
            "engine.learning_engine.pattern_learning_engine.conduct_invalidation_post_mortem",
            side_effect=lambda **kw: pm_called.append(kw),
        ),
        patch(
            "engine.episodic_memory.get_episodic_memory_store",
            return_value=SimpleNamespace(record_episode=lambda ep: recorded_episodes.append(ep)),
        ),
        patch(
            "engine.daily_levels.daily_levels_store.get_levels",
            return_value=fake_dl,
        ),
    ):
        report = run_eod_alert_postmortems(
            auto_engine=fake_engine,
            force=True,
            broadcast=False,
            session_date="2026-12-22",
        )

    assert len(pm_called) == 0, "Profitable trailing exit must not trigger adverse invalidation PM"
    assert len(recorded_outcomes) == 1
    assert recorded_outcomes[0]["outcome"] == "WIN_TRAILING_STOP"
    assert recorded_outcomes[0]["realized_rr"] > 2.0  # (700.95 - 530.4) / (530.4 - 458.85) ~ 2.38R
    assert report["post_mortems_conducted"] == 0

    assert len(recorded_episodes) == 1
    ep = recorded_episodes[0]
    assert ep.holding_duration_mins == pytest.approx(48.9, abs=0.2)
    assert ep.day_archetype in ("NORMAL_VARIATION_DAY", "TREND_DAY", "NORMAL_DAY", "UNAVAILABLE")
    assert ep.r_multiple > 2.0


# ── 4. MIDCPNIFTY Trade Plan Asymmetric R:R Envelope ────────────────────────


def test_midcpnifty_option_plan_allows_asymmetric_rr():
    from engine.trade_plan import calculate_option_execution_plan, calculate_trade_plan

    tp = calculate_trade_plan(
        symbol="MIDCPNIFTY",
        direction="BEARISH",
        spot=14162.95,
        timeframe="INTRADAY",
        exchange="NFO",
        has_active_blast=True,
    )
    opt_plan = calculate_option_execution_plan(
        trade_plan=tp,
        option_type="PE",
        strike=14100.0,
        expiry="2026-12-29",
        option_ltp=98.25,
        lot_size=120,
        contract_symbol="MIDCPNIFTY26DEC14100PE",
    )
    risk = 98.25 - opt_plan["sl_premium"]
    rew_t1 = opt_plan["t1_premium"] - 98.25
    assert risk > 0
    assert rew_t1 / risk >= 1.5, f"MIDCPNIFTY T1 R:R too low: {rew_t1 / risk:.2f}"
    assert opt_plan["t2_premium"] > opt_plan["t1_premium"]


# ── 5. TBT Single-Frame Unattributed Wall Spoof Suppression ──────────────────


def test_tbt_suppresses_short_lived_unattributed_fleeing_wall():
    import time
    from market.fyers_tbt_manager import FyersTbtManager

    mgr = FyersTbtManager()
    sym = "NSE:NIFTY26DECFUT"
    bid_wall = [{"price": 25400.0, "qty": 10000, "distance_pct": 0.05, "strength": "STRONG"}]

    # First snapshot establishes wall (duration = 0.0)
    res1 = mgr._audit_wall_durability(
        sym, 25410.0, bid_wall, [], bids=[{"price": 25405.0, "qty": 500}], asks=[]
    )
    assert res1["fleeing_bid_wall_detected"] is False

    # Immediate disappearance with executed_qty_since_last=None (duration < 2.0s) -> suppressed
    res2 = mgr._audit_wall_durability(
        sym,
        25410.0,
        [],
        [],
        bids=[{"price": 25405.0, "qty": 500}],
        asks=[],
        executed_qty_since_last=None,
    )
    assert res2["fleeing_bid_wall_detected"] is False
    assert res2["spoof_trap_warning"] is None

    # Now establish a wall aged >= 2.5s and withdraw it -> still flagged
    res3 = mgr._audit_wall_durability(
        sym, 25410.0, bid_wall, [], bids=[{"price": 25405.0, "qty": 500}], asks=[]
    )
    assert res3["fleeing_bid_wall_detected"] is False
    rec = mgr._wall_history[sym]["active_walls"]["BID:25400.00"]
    rec["first_seen"] = time.time() - 3.0
    rec["duration"] = 3.0

    res4 = mgr._audit_wall_durability(
        sym,
        25410.0,
        [],
        [],
        bids=[{"price": 25405.0, "qty": 500}],
        asks=[],
        executed_qty_since_last=None,
    )
    assert res4["fleeing_bid_wall_detected"] is True
    assert "BID_SPOOF_RUGPULL_RISK" in str(res4["spoof_trap_warning"])
