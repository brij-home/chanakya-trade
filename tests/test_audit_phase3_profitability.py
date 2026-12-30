"""Regression tests for Phase 3 data-driven profitability hardening (Dec 24, 2026)."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from bot.cards.auto_alert_badges import _aa_render_badges_and_headline
from engine.alert_economics import evaluate_option_vehicle_economics
from scripts.profitability_pulse import run_pulse


def test_penny_option_under_25_blocked_even_off_expiry():
    verdict = evaluate_option_vehicle_economics(
        "NIFTY",
        option_premium=18.5,
        option_sl_pts=4.0,
        horizon="INTRADAY",
        expiry_date=date(2026, 12, 29),
        trade_date=date(2026, 12, 24),
        dte=5,
        vix=13.5,
        capital_inr=200_000.0,
    )
    assert verdict.viable is False
    assert verdict.recommended_vehicle == "NO_TRADE_ECONOMICS"
    assert "INR 25" in verdict.reason


def test_telegram_badge_renders_2l_alert_economics():
    alert = SimpleNamespace(
        symbol="NIFTY",
        direction="BULLISH",
        metrics={
            "alert_economics": {
                "recommended_vehicle": "DEFINED_RISK_SPREAD",
                "capital_inr": 200_000.0,
                "lot_size": 65,
                "one_r_budget_inr": 2000.0,
                "friction_to_stop_ratio": 0.082,
                "broker_tariff": "STANDARD",
                "viable": True,
            }
        },
        actionable_plan={},
        preferred_vehicle="",
    )
    state = SimpleNamespace(
        alert=alert,
        actionable_plan={},
        canonical_alert_symbol=lambda s: s,
        free_roll_data=None,
        is_crypto=False,
        plan_str="",
        pref_veh="",
        sl_val=0.0,
        headline="NIFTY Bullish",
        title="",
        option_type="CE",
    )
    _aa_render_badges_and_headline(state)
    assert "[PLAN] ₹2.0L:" in state.plan_str
    assert "DEFINED_RISK_SPREAD" in state.plan_str
    assert "Cost <code>8.2%</code> SL (STANDARD)" in state.plan_str


def test_profitability_pulse_read_only_report(monkeypatch, tmp_path: Path):
    db = tmp_path / "alerts.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE trade_episodes (
            session_date TEXT, symbol TEXT, entry_price REAL, stop_loss REAL,
            r_multiple REAL, mfe_r REAL, exit_reason TEXT, provenance TEXT
        )
        """
    )
    conn.executemany(
        "INSERT INTO trade_episodes VALUES (?,?,?,?,?,?,?,?)",
        [
            ("2026-12-22", "NIFTY", 100.0, 92.0, 1.8, 2.1, "T1_HIT", "ALERT_FORWARD_PATH"),
            ("2026-12-22", "SENSEX", 150.0, 140.0, 0.32, 1.5, "T1_HIT", "ALERT_FORWARD_PATH"),
            ("2026-12-22", "HDFCBANK", 12.0, 10.0, -1.5, 0.0, "STOPPED_OUT", "ALERT_FORWARD_PATH"),
            ("2026-12-22", "INFY", 80.0, 70.0, 0.02, 0.4, "BREAKEVEN_EXIT", "ALERT_FORWARD_PATH"),
        ],
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr("scripts.profitability_pulse.app_data_path", lambda name: tmp_path / name)
    monkeypatch.setattr("scripts.profitability_pulse.app_data_dir", lambda: tmp_path)
    rep = run_pulse(cost_pts=2.0)
    assert rep["status"] == "OK"
    assert rep["raw"]["all"]["n"] == 4
    assert rep["raw"]["prem_lt25"]["n"] == 1
    assert rep["exit_leaks"]["choked_winners_count"] == 1
    assert rep["exit_leaks"]["breakeven_exit_count"] == 1
    assert rep["net_cost_adjusted"]["index_sl_lt10pct"]["n"] == 2
