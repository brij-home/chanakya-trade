"""Regression tests for Phase 6 strategy-lab primitives & STALK_PULLBACK badge."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from bot.cards.auto_alert_badges import _aa_render_badges_and_headline
from scripts.strategy_lab_engine import _est_margin, _parse_sym, _quote_px


def test_parse_sym_uses_nse_last_tuesday_and_bse_last_thursday():
    """BANKNIFTY monthly 26DEC is Tuesday 2026-12-29; SENSEX monthly 26DEC is Thursday 2026-12-31."""
    bn = _parse_sym("NSE:BANKNIFTY26DEC55000CE")
    assert bn == ("BANKNIFTY", date(2026, 12, 29), 55000, "CE")
    nf = _parse_sym("NSE:NIFTY26DEC25500PE")
    assert nf == ("NIFTY", date(2026, 12, 29), 25500, "PE")
    sx = _parse_sym("BSE:SENSEX26DEC85000CE")
    assert sx == ("SENSEX", date(2026, 12, 31), 85000, "CE")


def test_quote_px_and_calendar_expiry_margin_revocation():
    assert _quote_px(100.0, 102.0, 101.0, "BUY") == 102.0
    assert _quote_px(100.0, 102.0, 101.0, "SELL") == 100.0
    # Wide/illiquid spread (>25% of mid) rejected cleanly
    assert _quote_px(50.0, 90.0, 70.0, "BUY") is None

    non_exp_cal = _est_margin("CALENDAR_ATM_CE", "NFO", 65, 25500.0, 0.0, 0.0, False, 1)
    exp_cal = _est_margin("CALENDAR_ATM_CE", "NFO", 65, 25500.0, 0.0, 0.0, True, 1)
    assert exp_cal > non_exp_cal * 3.0  # SEBI revokes calendar margin benefit on expiry day


def test_telegram_badge_renders_stalk_for_wide_sl():
    alert = SimpleNamespace(
        symbol="NIFTY",
        direction="BULLISH",
        metrics={
            "alert_economics": {
                "recommended_vehicle": "STALK_PULLBACK",
                "capital_inr": 200_000.0,
                "lot_size": 65,
                "one_r_budget_inr": 2000.0,
                "friction_to_stop_ratio": 0.11,
                "broker_tariff": "STANDARD",
                "viable": False,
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
    assert "[STALK] ₹2.0L:" in state.plan_str
    assert "STALK_PULLBACK" in state.plan_str
